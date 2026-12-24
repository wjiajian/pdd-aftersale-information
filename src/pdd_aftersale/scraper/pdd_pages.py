"""拼多多商家后台混合抓取器：售后详情 SSR 直取 + 订单页严格元素校验与精准提取。"""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass
from typing import Any

from loguru import logger

from pdd_aftersale.browser import EgoBridgeClient
from pdd_aftersale.config import ShopConfig
from pdd_aftersale.db.repository import AftersaleTaskRow, ScrapedAftersaleData
from pdd_aftersale.scraper.captcha import CaptchaFailedError, CaptchaHandler
from pdd_aftersale.scraper.login import (
    PddLoginManager,
    ShopLoginExpiredError,
    is_login_url,
)
from pdd_aftersale.scraper.overlays import dismiss_non_captcha_overlays

AFTERSALE_DETAIL_PATH_TPL = "/aftersales-ssr/detail?id={aftersale_id}&orderSn={order_id}"
ORDER_LIST_URL = "https://mms.pinduoduo.com/orders/list?tab=0"
OLD_ORDER_LIST_URL = "https://mms.pinduoduo.com/orders/list/old"
ORDER_SEARCH_INPUT = 'css=input[placeholder="请输入完整订单编号"]'

_NEXT_DATA_RE = re.compile(r'<script\s+id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)


class PageElementCheckError(RuntimeError):
    """关键页面元素缺失、数据校验不通过或悬浮框未出现（拒绝静默写空）。"""


class SilentRateLimitError(PageElementCheckError):
    """服务端静默频控（aftersaleDetail=null 且页面未弹验证码），适合退避冷却后自动续跑。"""


@dataclass(frozen=True)
class AftersaleDetailResult:
    """从售后详情 SSR JSON 提取的售后说明、全部凭证/聊天图片与兜底商品名称。"""

    aftersale_information: str
    aftersale_images: list[str]
    goods_name: str = ""
    found: bool = True


@dataclass(frozen=True)
class OrderProductResult:
    """从订单查询页提取的商品名称、规格编码与货号。"""

    product_name: str
    product_id: str
    item_id: str
    found: bool = True


def _is_login_url(url: str) -> bool:
    return is_login_url(url)


def parse_hover_codes(tooltip_text: str) -> tuple[str, str]:
    """解析订单页悬浮框中的规格编码（product_id）与完整商品编码/货号（item_id，保留多货号空格）。"""
    sku_match = re.search(r"规格编码\s*[:：]\s*([^\r\n]+)", tooltip_text)
    item_match = re.search(r"商品编码\s*[:：]\s*([^\r\n]+)", tooltip_text)
    sku_code = sku_match.group(1).strip() if sku_match else ""
    item_code = item_match.group(1).strip() if item_match else ""
    if sku_code in ("-", "--"):
        sku_code = ""
    if item_code in ("-", "--"):
        item_code = ""
    return sku_code, item_code


def clean_aftersale_text(raw: str | None) -> str:
    """规范化售后申请说明文本，将无意义的占位符统一为空字符串。"""
    if not raw:
        return ""
    text = raw.strip()
    if text in ("-", "--", "无", "暂无"):
        return ""
    return text


def filter_aftersale_images(urls: list[str]) -> list[str]:
    """过滤非买家上传的静态图标/Logo，按原始顺序去重。"""
    ignored_fragments = (
        "/mms_static/",
        "mms-shell-search-icon",
        "/mms-trusteeship/",
        "/promo/msfe-img/",
        "/upload/tool/",
        "/mms-goods-image/",
        "/goods_mms/",
        "funimg.pddpic.com/",
    )
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in urls:
        url = (raw or "").strip()
        if not url or not url.startswith(("http://", "https://")):
            continue
        if any(frag in url for frag in ignored_fragments):
            continue
        if url not in seen:
            seen.add(url)
            cleaned.append(url)
    return cleaned


def parse_aftersale_mms_node_data(
    mms_node: dict[str, Any],
    expected_aftersale_id: str | None = None,
    expected_order_id: str | None = None,
) -> AftersaleDetailResult:
    """从 mmsNodeData（SSR __NEXT_DATA__ 或浏览器端 React/CSR 状态）严格解析售后信息。"""
    detail = mms_node.get("aftersaleDetail")
    images_node = mms_node.get("aftersaleImages") or {}

    if not isinstance(detail, dict) or not detail:
        raise PageElementCheckError(
            f"售后详情 SSR 响应缺少 aftersaleDetail 数据 (expected_aftersale_id={expected_aftersale_id})"
        )

    actual_aftersale_id = str(detail.get("id") or "").strip()
    actual_order_sn = str(detail.get("orderSn") or "").strip()
    if expected_aftersale_id and actual_aftersale_id != expected_aftersale_id:
        raise PageElementCheckError(
            f"售后详情单号校验不匹配: expected={expected_aftersale_id}, actual={actual_aftersale_id}"
        )
    if expected_order_id and actual_order_sn and actual_order_sn != expected_order_id:
        raise PageElementCheckError(
            f"售后详情订单号校验不匹配: expected={expected_order_id}, actual={actual_order_sn}"
        )

    # 1. 售后申请说明：优先取 questionRemarks，其次取买家申请节点 info["问题描述为"]
    explanation = clean_aftersale_text(detail.get("questionRemarks"))
    flows = detail.get("afterSalesFlows") or []
    if not explanation and isinstance(flows, list):
        for flow in flows:
            if not isinstance(flow, dict):
                continue
            if flow.get("operateType") == 0:
                info = flow.get("info") or {}
                if isinstance(info, dict):
                    explanation = clean_aftersale_text(info.get("问题描述为"))
                    if explanation:
                        break

    # 2. 收集全部买家凭证图片与聊天图片（去重保序）
    raw_imgs: list[str] = []

    def _extend_urls(val: Any) -> None:
        if isinstance(val, list):
            for item in val:
                if isinstance(item, str):
                    raw_imgs.append(item)
                elif isinstance(item, dict):
                    url = item.get("url") or item.get("imageUrl") or item.get("src")
                    if isinstance(url, str):
                        raw_imgs.append(url)

    _extend_urls(detail.get("images"))
    if isinstance(flows, list):
        for flow in flows:
            if not isinstance(flow, dict):
                continue
            if flow.get("operateType") == 0 or flow.get("operatorRole") == 1:
                _extend_urls(flow.get("images"))

    if isinstance(images_node, dict):
        _extend_urls(images_node.get("afsApplyImages"))
        _extend_urls(images_node.get("chatImages"))
        _extend_urls(images_node.get("flowImages"))

    cleaned_imgs = filter_aftersale_images(raw_imgs)
    goods_name = str(detail.get("goodsName") or "").strip()

    return AftersaleDetailResult(
        aftersale_information=explanation,
        aftersale_images=cleaned_imgs,
        goods_name=goods_name,
        found=True,
    )


def parse_aftersale_ssr_html(
    html: str,
    expected_aftersale_id: str | None = None,
    expected_order_id: str | None = None,
) -> AftersaleDetailResult:
    """从 /aftersales-ssr/detail 返回的 SSR HTML 中严格解析 __NEXT_DATA__ 结构化售后信息。"""
    match = _NEXT_DATA_RE.search(html)
    if not match:
        raise PageElementCheckError("售后详情 SSR 响应中未找到 __NEXT_DATA__ 数据块（可能触发风控或页面改版）")

    payload = json.loads(match.group(1))
    mms_node = payload.get("props", {}).get("pageProps", {}).get("mmsNodeData", {})
    if not isinstance(mms_node, dict):
        mms_node = {}
    return parse_aftersale_mms_node_data(
        mms_node,
        expected_aftersale_id=expected_aftersale_id,
        expected_order_id=expected_order_id,
    )


def parse_aftersale_tab_dom_payload(
    payload: dict[str, Any],
    expected_aftersale_id: str,
    expected_order_id: str = "",
) -> AftersaleDetailResult:
    """从已渲染完成的临时浏览器页 DOM 快照中严格校验并提取售后数据。"""
    if not isinstance(payload, dict) or not payload.get("ready"):
        raise PageElementCheckError(
            f"临时售后页未渲染完成 (expected_aftersale_id={expected_aftersale_id})"
        )

    actual_aftersale_id = str(payload.get("aftersaleId") or "").strip()
    if actual_aftersale_id and actual_aftersale_id != expected_aftersale_id:
        raise PageElementCheckError(
            f"临时售后页单号校验不匹配: expected={expected_aftersale_id}, actual={actual_aftersale_id}"
        )
    if not actual_aftersale_id and not payload.get("hasExpectedId"):
        raise PageElementCheckError(
            f"临时售后页未匹配到目标售后编码 (expected_aftersale_id={expected_aftersale_id})"
        )

    actual_order_id = str(payload.get("orderId") or "").strip()
    if expected_order_id and actual_order_id and actual_order_id != expected_order_id:
        raise PageElementCheckError(
            f"临时售后页订单号校验不匹配: expected={expected_order_id}, actual={actual_order_id}"
        )

    explanation = clean_aftersale_text(str(payload.get("explanation") or ""))
    raw_imgs = payload.get("images") or []
    cleaned_imgs = filter_aftersale_images([str(u) for u in raw_imgs if isinstance(u, str)])
    goods_name = str(payload.get("goodsName") or "").strip()

    return AftersaleDetailResult(
        aftersale_information=explanation,
        aftersale_images=cleaned_imgs,
        goods_name=goods_name,
        found=True,
    )


class PddShopScraper:
    """单个店铺的持久化抓取会话（全关键元素严格校验，失败即报异常绝不静默写空）。"""

    def __init__(
        self,
        client: EgoBridgeClient,
        shop: ShopConfig,
        captcha_handler: CaptchaHandler | None = None,
        debug: bool = False,
        initial_sku_cache: dict[tuple[str, str], tuple[str, str, str]] | None = None,
        watchdog_interval: float = 1.0,
        enable_watchdog: bool = True,
        login_manager: PddLoginManager | None = None,
        max_relogin_attempts: int = 2,
    ) -> None:
        self._client = client
        self._shop = shop
        self._captcha = captcha_handler or CaptchaHandler(debug=debug)
        self._login_manager = login_manager or PddLoginManager(
            captcha_handler=self._captcha,
            debug=debug,
        )
        self._max_relogin_attempts = max(0, int(max_relogin_attempts))
        self._relogin_attempts = 0
        self._debug = debug
        self._space_name = shop.space_name
        self._order_page = "p1"
        self._opened = False
        self._watchdog_interval = max(0.02, float(watchdog_interval))
        self._enable_watchdog = enable_watchdog
        self._page_lock = asyncio.Lock()
        self._active_pages: list[str] = []
        self._captcha_error: CaptchaFailedError | None = None
        self._captcha_solved_events: dict[str, int] = {}
        self._watchdog_task: asyncio.Task[None] | None = None
        self._order_cache: dict[tuple[str, str], OrderProductResult] = {}
        self._sku_cache: dict[tuple[str, str], OrderProductResult] = {
            k: OrderProductResult(product_name=v[0], product_id=v[1], item_id=v[2], found=True)
            for k, v in (initial_sku_cache or {}).items()
        }
        self.sku_cache_hits: int = 0
        self.order_page_queries: int = 0

    @property
    def shop(self) -> ShopConfig:
        return self._shop

    @property
    def space_name(self) -> str:
        return self._space_name

    def raise_if_captcha_failed(self) -> None:
        """若后台验证码守卫已遭遇不可恢复的过检失败，立即向主流程抛出以触发店铺熔断。"""
        if self._captcha_error is not None:
            raise self._captcha_error

    def _start_watchdog(self) -> None:
        if not self._enable_watchdog:
            return
        if self._watchdog_task is not None and not self._watchdog_task.done():
            return
        self._watchdog_task = asyncio.create_task(
            self._captcha_watchdog_loop(),
            name=f"captcha-watchdog-{self._shop.shop_id}",
        )

    async def _stop_watchdog(self) -> None:
        task = self._watchdog_task
        self._watchdog_task = None
        if task is None:
            return
        if not task.done():
            task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

    async def _check_captcha_on_page(self, page_label: str, context_tag: str) -> bool:
        """在互斥锁保护下检测并求解指定页面的验证码，避免与后台守卫或主流程键鼠操作冲突。"""
        self.raise_if_captcha_failed()
        async with self._page_lock:
            self.raise_if_captcha_failed()
            solved = await self._captcha.handle_if_present(
                self._client,
                self._space_name,
                page_label,
                context_tag,
                shop_name=self._shop.shop_name,
            )
            if solved:
                self._captcha_solved_events[page_label] = (
                    self._captcha_solved_events.get(page_label, 0) + 1
                )
            return solved

    async def _captcha_watchdog_loop(self) -> None:
        """每店铺独立的后台异步验证码守卫：定时轻量巡检所有活跃页面，发现验证码后持锁过检。"""
        try:
            while self._opened and self._captcha_error is None:
                await asyncio.sleep(self._watchdog_interval)
                if not self._opened or self._captcha_error is not None:
                    break

                pages = list(self._active_pages)
                for page_label in pages:
                    if not self._opened or self._captcha_error is not None:
                        break
                    # 主流程或上一轮正在持锁操作页面/求解验证码时跳过本拍，避免排队干扰
                    if self._page_lock.locked():
                        break
                    try:
                        async with self._page_lock:
                            if not self._opened or page_label not in self._active_pages:
                                continue
                            has_captcha = True
                            quick_fn = getattr(self._captcha, "quick_has_captcha", None)
                            if callable(quick_fn):
                                has_captcha = bool(
                                    await quick_fn(self._client, self._space_name, page_label)
                                )
                            if not has_captcha:
                                continue
                            solved = await self._captcha.handle_if_present(
                                self._client,
                                self._space_name,
                                page_label,
                                f"{self._shop.shop_id}_watchdog_{page_label}",
                                shop_name=self._shop.shop_name,
                            )
                            if solved:
                                self._captcha_solved_events[page_label] = (
                                    self._captcha_solved_events.get(page_label, 0) + 1
                                )
                                if not self._debug:
                                    try:
                                        await self._client.minimize_window(
                                            self._space_name, page=self._order_page
                                        )
                                    except Exception:
                                        pass
                    except asyncio.CancelledError:
                        raise
                    except CaptchaFailedError as exc:
                        self._captcha_error = exc
                        return
                    except Exception as exc:
                        logger.debug(
                            "[{}] 后台验证码守卫巡检忽略瞬时异常 ({}): {}",
                            self._shop.shop_name,
                            page_label,
                            exc,
                        )
        except asyncio.CancelledError:
            raise

    async def open(self) -> None:
        """初始化店铺专属 TaskSpace，并打开唯一的常驻订单查询页 p1，同时启动后台验证码守卫。"""
        await self._client.ensure_space(
            self._space_name,
            profile_id=self._shop.profile_id,
            minimize=(not self._debug),
        )
        self._opened = True
        self._captcha_error = None
        self._captcha_solved_events.clear()
        self._active_pages = [self._order_page]

        await self._client.deny_permissions(self._space_name, origin="https://mms.pinduoduo.com")

        tabs = await self._client.call("tabs", {"space": self._space_name})
        for tab in tabs:
            lbl = tab.get("label")
            if lbl and lbl != self._order_page:
                try:
                    await self._client.close_page(self._space_name, lbl)
                except Exception:
                    pass

        await self._client.goto(
            self._space_name,
            ORDER_LIST_URL,
            page=self._order_page,
            options={"waitUntil": "domcontentloaded", "timeout": 30000},
        )
        await self._ensure_logged_in(self._order_page, allow_relogin=True, wait_order_ready=False)
        self._start_watchdog()
        await self._check_captcha_on_page(self._order_page, f"{self._shop.shop_id}_init_order")
        await self._wait_for_order_page_ready(timeout=20.0)
        async with self._page_lock:
            await self._dismiss_non_captcha_overlays()

        if not self._debug:
            try:
                await self._client.minimize_window(self._space_name, page=self._order_page)
            except Exception:
                pass

        (logger.info if self._debug else logger.debug)(
            "[{}] 单页常驻初始化完成 (profile={}, debug={}, order_page={})",
            self._shop.shop_name,
            self._shop.profile_id,
            self._debug,
            self._order_page,
        )

    async def close(self) -> None:
        """停止后台验证码守卫并关闭本店铺的 TaskSpace。"""
        if not self._opened and self._watchdog_task is None:
            return
        self._opened = False
        await self._stop_watchdog()
        self._active_pages.clear()
        try:
            await self._client.finish_space(self._space_name, keep=[])
        except Exception as exc:
            logger.warning("[{}] 关闭 TaskSpace 失败: {}", self._shop.shop_name, exc)

    async def _relogin_and_restore_order_page(
        self, reason: str, *, wait_order_ready: bool = False
    ) -> None:
        """在配置了店铺账号密码时执行自动重登，并恢复常驻订单查询页。"""
        if not self._shop.has_login_credentials:
            raise ShopLoginExpiredError(reason)
        if self._relogin_attempts >= self._max_relogin_attempts:
            raise ShopLoginExpiredError(
                f"{reason}（本轮自动重登已达上限 {self._max_relogin_attempts} 次）"
            )

        self._relogin_attempts += 1
        logger.warning(
            "[{}] 检测到登录态失效，尝试使用 config/shops.yaml 凭据自动登录 ({}/{}): {}",
            self._shop.shop_name,
            self._relogin_attempts,
            self._max_relogin_attempts,
            reason,
        )
        async with self._page_lock:
            await self._login_manager.login(
                self._client,
                self._space_name,
                self._shop,
                page_label=self._order_page,
                force=True,
            )
            await self._client.goto(
                self._space_name,
                ORDER_LIST_URL,
                page=self._order_page,
                options={"waitUntil": "domcontentloaded", "timeout": 30000},
            )
            restored_url = await self._client.url(self._space_name, page=self._order_page)
            if _is_login_url(restored_url):
                raise ShopLoginExpiredError(
                    f"店铺 {self._shop.shop_name}({self._shop.shop_id}) 自动登录后访问订单页仍被重定向至登录页: {restored_url}"
                )
            if not self._debug:
                try:
                    await self._client.minimize_window(self._space_name, page=self._order_page)
                except Exception:
                    pass

        if wait_order_ready:
            await self._wait_for_order_page_ready(timeout=20.0)
            async with self._page_lock:
                await self._dismiss_non_captcha_overlays()

    async def _ensure_logged_in(
        self,
        page_label: str,
        *,
        allow_relogin: bool = False,
        wait_order_ready: bool = False,
    ) -> bool:
        """校验指定页面未跳回登录页；必要且已配置凭据时自动登录并恢复订单页。

        Returns:
            True 表示触发并完成了自动重登；False 表示原本即处于有效登录态。
        """
        current_url = await self._client.url(self._space_name, page=page_label)
        if _is_login_url(current_url):
            reason = (
                f"店铺 {self._shop.shop_name}({self._shop.shop_id}) 登录已失效，当前页: {current_url}"
            )
            if allow_relogin and self._shop.has_login_credentials:
                await self._relogin_and_restore_order_page(
                    reason, wait_order_ready=wait_order_ready
                )
                return True
            raise ShopLoginExpiredError(reason)
        return False

    async def _wait_for_order_page_ready(self, timeout: float = 20.0) -> None:
        """严格校验订单编号输入框与查询按钮均已渲染就绪。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            await self._check_captcha_on_page(self._order_page, f"{self._shop.shop_id}_init_order")
            async with self._page_lock:
                ready = await self._client.evaluate(
                    self._space_name,
                    """(() => {
                        const inp = document.querySelector('input[placeholder="请输入完整订单编号"]');
                        const btn = [...document.querySelectorAll('button')].find(
                            b => (b.innerText || '').trim() === '查询'
                        );
                        return Boolean(inp && btn);
                    })()""",
                    page=self._order_page,
                )
            if ready:
                return
            await self._ensure_logged_in(self._order_page)
            await asyncio.sleep(0.3)
        raise PageElementCheckError("订单页初始化校验失败：未找到订单编号输入框或查询按钮")

    async def scrape_row(self, row: AftersaleTaskRow) -> ScrapedAftersaleData:
        """针对单条售后记录，严格校验并提取全部 5 个字段。"""
        self.raise_if_captcha_failed()
        aftersale_res = await self.fetch_aftersale_detail(
            aftersale_id=row.aftersale_id,
            order_id=row.order_id,
        )
        if not row.order_id:
            raise PageElementCheckError(
                f"数据库记录缺少 order_id，无法抓取商品信息 (row_id={row.row_id}, aftersale={row.aftersale_id})"
            )

        order_res = await self.fetch_order_product_info(
            order_id=row.order_id,
            goods_id=row.goods_id,
            sku_info=row.sku_info,
        )
        self.raise_if_captcha_failed()

        product_name = order_res.product_name or aftersale_res.goods_name
        if not product_name:
            raise PageElementCheckError(
                f"商品名称提取为空 (aftersale={row.aftersale_id}, order={row.order_id})"
            )

        return ScrapedAftersaleData(
            aftersale_information=aftersale_res.aftersale_information,
            aftersale_images=aftersale_res.aftersale_images,
            product_name=product_name,
            product_id=order_res.product_id,
            item_id=order_res.item_id,
        )

    async def fetch_aftersale_detail(self, aftersale_id: str, order_id: str = "") -> AftersaleDetailResult:
        """通过 page.fetch() 直取售后详情 SSR 页面；若 SSR 缺少 aftersaleDetail（触发验证码或 CSR 降级），
        自动临时打开真实详情页过检并在页面正常渲染时直接提取数据，避免误报静默频控且绝不静默写空。"""
        if not order_id:
            raise PageElementCheckError(f"缺少 order_id，无法直取售后详情 SSR (aftersale={aftersale_id})")

        dom_fallback_result: AftersaleDetailResult | None = None
        relogin_tried = False
        attempt = 0
        while attempt < 2:
            self.raise_if_captcha_failed()
            # 若后台守卫正在解验证码，等待解完再发起 SSR fetch
            async with self._page_lock:
                self.raise_if_captcha_failed()
            path = AFTERSALE_DETAIL_PATH_TPL.format(aftersale_id=aftersale_id, order_id=order_id)
            resp = await self._client.page_fetch(
                self._space_name,
                path,
                {"method": "GET", "timeout": 15000},
                page=self._order_page,
            )
            final_url = str(resp.get("url") or "")
            status = int(resp.get("status") or 0)
            body = str(resp.get("body") or "")

            if status in (401, 403) or _is_login_url(final_url):
                reason = (
                    f"店铺 {self._shop.shop_name}({self._shop.shop_id}) 拉取售后详情登录已失效 "
                    f"(status={status}, url={final_url})"
                )
                if not relogin_tried and self._shop.has_login_credentials:
                    relogin_tried = True
                    await self._relogin_and_restore_order_page(reason, wait_order_ready=True)
                    continue
                raise ShopLoginExpiredError(reason)
            if status != 200:
                raise PageElementCheckError(
                    f"拉取售后详情 SSR 返回异常状态码 status={status} (aftersale={aftersale_id})"
                )

            try:
                return parse_aftersale_ssr_html(
                    body,
                    expected_aftersale_id=aftersale_id,
                    expected_order_id=order_id,
                )
            except PageElementCheckError as exc:
                if "缺少 aftersaleDetail" in str(exc):
                    if attempt == 0:
                        (logger.warning if self._debug else logger.debug)(
                            "[{}] 售后详情 SSR 缺少 aftersaleDetail ({}), 自动打开临时页探测验证码或 CSR 渲染...",
                            self._shop.shop_name,
                            aftersale_id,
                        )
                        tab_ok, structured_res, dom_res = await self._probe_aftersale_via_tab(
                            aftersale_id, order_id
                        )
                        # 若临时页已拿到完整的结构化 aftersaleDetail（__NEXT_DATA__ 或 React Fiber），直接返回
                        if structured_res is not None:
                            (logger.info if self._debug else logger.debug)(
                                "[{}] 临时页已获取完整结构化售后详情 ({}), 跳过二次 SSR fetch",
                                self._shop.shop_name,
                                aftersale_id,
                            )
                            return structured_res
                        dom_fallback_result = dom_res
                        if tab_ok:
                            await asyncio.sleep(0.8)
                            attempt += 1
                            continue
                    # 二次 page_fetch 仍被 SSR 降级，但临时浏览器页已正常渲染并校单通过 -> 复用临时页 DOM 提取结果
                    if dom_fallback_result is not None:
                        (logger.info if self._debug else logger.debug)(
                            "[{}] SSR fetch 降级无 aftersaleDetail，已回退使用临时页 CSR 渲染结果 ({})",
                            self._shop.shop_name,
                            aftersale_id,
                        )
                        return dom_fallback_result
                    # 临时页既未弹出验证码也未正常渲染 -> 判定为服务端静默频控，交由上层退避冷却
                    raise SilentRateLimitError(
                        f"售后详情触发服务端静默频控 (aftersale={aftersale_id})"
                    ) from exc
                raise
            attempt += 1

        if dom_fallback_result is not None:
            return dom_fallback_result
        raise SilentRateLimitError(f"售后详情自愈后仍处于频控冷却期 (aftersale={aftersale_id})")

    async def _extract_aftersale_from_tab(
        self,
        temp_label: str,
        aftersale_id: str,
        order_id: str,
    ) -> tuple[AftersaleDetailResult | None, AftersaleDetailResult | None]:
        """从已渲染的临时售后页提取数据，返回 (结构化结果, DOM 兜底结果)。"""
        aftersale_js = json.dumps(aftersale_id)
        order_js = json.dumps(order_id)
        extracted = await self._client.evaluate(
            self._space_name,
            f"""(() => {{
                const targetId = {aftersale_js};
                const targetOrderId = {order_js};

                // 仅按白名单投影 JSON 安全基本类型，防止 React Fiber 中循环引用/函数/DOM 导致 CDP 报 Object couldn't be returned by value
                const toUrlList = (val) => {{
                    if (!Array.isArray(val)) return [];
                    const out = [];
                    for (const item of val) {{
                        if (typeof item === 'string' && item) {{
                            out.push(item);
                        }} else if (item && typeof item === 'object') {{
                            const u = item.url || item.imageUrl || item.src;
                            if (typeof u === 'string' && u) out.push(u);
                        }}
                    }}
                    return out;
                }};
                const projectMmsNode = (node) => {{
                    const d = node && typeof node.aftersaleDetail === 'object' ? node.aftersaleDetail : null;
                    if (!d) return null;
                    const imgs = node && typeof node.aftersaleImages === 'object' && node.aftersaleImages ? node.aftersaleImages : {{}};
                    const rawFlows = Array.isArray(d.afterSalesFlows) ? d.afterSalesFlows : [];
                    const flows = [];
                    for (const f of rawFlows) {{
                        if (!f || typeof f !== 'object') continue;
                        const infoObj = f.info && typeof f.info === 'object' ? f.info : null;
                        const desc = infoObj && typeof infoObj['问题描述为'] === 'string' ? infoObj['问题描述为'] : '';
                        flows.push({{
                            operateType: typeof f.operateType === 'number' ? f.operateType : null,
                            operatorRole: typeof f.operatorRole === 'number' ? f.operatorRole : null,
                            images: toUrlList(f.images),
                            info: desc ? {{ '问题描述为': desc }} : {{}},
                        }});
                    }}
                    return {{
                        aftersaleDetail: {{
                            id: d.id !== undefined && d.id !== null ? String(d.id) : '',
                            orderSn: d.orderSn !== undefined && d.orderSn !== null ? String(d.orderSn) : '',
                            goodsName: typeof d.goodsName === 'string' ? d.goodsName : '',
                            questionRemarks: typeof d.questionRemarks === 'string' ? d.questionRemarks : '',
                            images: toUrlList(d.images),
                            afterSalesFlows: flows,
                        }},
                        aftersaleImages: {{
                            afsApplyImages: toUrlList(imgs.afsApplyImages),
                            chatImages: toUrlList(imgs.chatImages),
                            flowImages: toUrlList(imgs.flowImages),
                        }},
                    }};
                }};

                // 1. 优先读取页面挂载的 window.__NEXT_DATA__ 结构化数据（排除空对象）
                const nextNode = window.__NEXT_DATA__?.props?.pageProps?.mmsNodeData || null;
                if (
                    nextNode &&
                    nextNode.aftersaleDetail &&
                    typeof nextNode.aftersaleDetail === 'object' &&
                    Object.keys(nextNode.aftersaleDetail).length > 0 &&
                    nextNode.aftersaleDetail.id
                ) {{
                    const safeNext = projectMmsNode(nextNode);
                    if (safeNext) return {{ source: 'next_data', mmsNode: safeNext }};
                }}

                // 2. 其次扫描 React Fiber 中由前端 CSR 异步拉取的 aftersaleDetail / aftersaleImages 状态
                const findInFiber = () => {{
                    const roots = [
                        document.getElementById('__next'),
                        document.querySelector('main'),
                        document.body,
                    ].filter(Boolean);
                    const visited = new Set();
                    const queue = [];
                    for (const el of roots) {{
                        const fk = Object.keys(el).find(
                            k => k.startsWith('__reactFiber$') || k.startsWith('__reactInternalInstance$')
                        );
                        if (fk && el[fk]) queue.push(el[fk]);
                    }}
                    let steps = 0;
                    let foundDetail = null;
                    let foundImages = null;
                    const inspectObj = (obj, depth) => {{
                        if (!obj || typeof obj !== 'object' || depth > 3) return;
                        if (obj.aftersaleDetail && typeof obj.aftersaleDetail === 'object' && obj.aftersaleDetail.id) {{
                            foundDetail = obj.aftersaleDetail;
                            if (obj.aftersaleImages && typeof obj.aftersaleImages === 'object') {{
                                foundImages = obj.aftersaleImages;
                            }}
                            return;
                        }}
                        if (
                            obj.id !== undefined &&
                            String(obj.id).trim() === targetId &&
                            ('questionRemarks' in obj || 'afterSalesFlows' in obj || 'orderSn' in obj)
                        ) {{
                            foundDetail = obj;
                            return;
                        }}
                        if (
                            !foundImages &&
                            ('chatImages' in obj || 'afsApplyImages' in obj || 'flowImages' in obj)
                        ) {{
                            foundImages = obj;
                        }}
                    }};
                    while (queue.length > 0 && steps < 400 && !foundDetail) {{
                        const fib = queue.shift();
                        if (!fib || visited.has(fib)) continue;
                        visited.add(fib);
                        steps += 1;
                        inspectObj(fib.memoizedProps, 0);
                        let st = fib.memoizedState;
                        let sCount = 0;
                        while (st && sCount < 12 && !foundDetail) {{
                            inspectObj(st.memoizedState, 0);
                            if (st.memoizedState && typeof st.memoizedState === 'object') {{
                                inspectObj(st.memoizedState.current, 1);
                            }}
                            st = st.next;
                            sCount += 1;
                        }}
                        if (fib.child) queue.push(fib.child);
                        if (fib.sibling) queue.push(fib.sibling);
                    }}
                    if (foundDetail) {{
                        return {{ aftersaleDetail: foundDetail, aftersaleImages: foundImages || {{}} }};
                    }}
                    return null;
                }};
                const fiberNode = findInFiber();
                if (fiberNode) {{
                    const safeFiber = projectMmsNode(fiberNode);
                    if (safeFiber) return {{ source: 'react_fiber', mmsNode: safeFiber }};
                }}

                // 3. 兜底：从已渲染的页面 DOM 文本与图片节点严格提取
                const bodyText = document.body.innerText || '';
                const mType = bodyText.match(/售后类型[：:]\\s*([^\\r\\n]+)/);
                const aftersaleType = mType ? mType[1].trim() : '';
                const invalidTypePrefixes = ['申请原因', '发货物流', '发货快递', '订单编号', '售后状态'];
                const ready = Boolean(
                    aftersaleType &&
                    aftersaleType !== '-' &&
                    aftersaleType !== '--' &&
                    !invalidTypePrefixes.some(p => aftersaleType.startsWith(p))
                );
                const mId = bodyText.match(/售后编码[：:]\\s*(\\d+)/);
                const mOrder = bodyText.match(/订单编号[：:]\\s*([0-9-]+)/);

                let explanation = '';
                const labelRes = [
                    /问题描述为[：:]\\s*([^\\r\\n]+)/,
                    /(?:售后说明|申请说明|问题描述|退款说明)[：:]\\s*([^\\r\\n]+)/,
                ];
                const invalidDescPrefixes = ['发货物流', '发货快递', '消费者与商家', '订单编号', '申请原因', '售后类型'];
                for (const re of labelRes) {{
                    const m = bodyText.match(re);
                    if (m) {{
                        const cand = m[1].trim();
                        if (cand && !invalidDescPrefixes.some(p => cand.startsWith(p))) {{
                            explanation = cand;
                            break;
                        }}
                    }}
                }}

                const images = [...document.querySelectorAll('img')]
                    .map(img => img.currentSrc || img.src || '')
                    .filter(Boolean);

                return {{
                    source: 'dom',
                    dom: {{
                        ready,
                        aftersaleType,
                        aftersaleId: mId ? mId[1].trim() : '',
                        hasExpectedId: bodyText.includes(targetId),
                        orderId: mOrder ? mOrder[1].trim() : '',
                        explanation,
                        images,
                        goodsName: '',
                    }},
                }};
            }})()""",
            page=temp_label,
        )

        if not isinstance(extracted, dict):
            return None, None

        source = extracted.get("source")
        if source in ("next_data", "react_fiber") and isinstance(extracted.get("mmsNode"), dict):
            try:
                structured = parse_aftersale_mms_node_data(
                    extracted["mmsNode"],
                    expected_aftersale_id=aftersale_id,
                    expected_order_id=order_id,
                )
                return structured, None
            except PageElementCheckError as exc:
                logger.debug(
                    "[{}] 临时页 {} 结构化解析未通过，降级检查 DOM: {}",
                    self._shop.shop_name,
                    source,
                    exc,
                )

        if source == "dom" and isinstance(extracted.get("dom"), dict):
            try:
                dom_res = parse_aftersale_tab_dom_payload(
                    extracted["dom"],
                    expected_aftersale_id=aftersale_id,
                    expected_order_id=order_id,
                )
                return None, dom_res
            except PageElementCheckError as exc:
                logger.debug(
                    "[{}] 临时页 DOM 兜底校验未通过: {}", self._shop.shop_name, exc
                )
        return None, None

    async def _probe_aftersale_via_tab(
        self, aftersale_id: str, order_id: str
    ) -> tuple[bool, AftersaleDetailResult | None, AftersaleDetailResult | None]:
        """临时打开售后详情页：探测并求解验证码，或等待任意售后类型正常渲染后提取数据。

        Returns:
            (tab_ok, structured_result, dom_fallback_result)
        """
        detail_url = f"https://mms.pinduoduo.com{AFTERSALE_DETAIL_PATH_TPL.format(aftersale_id=aftersale_id, order_id=order_id)}"
        async with self._page_lock:
            self.raise_if_captcha_failed()
            tab = await self._client.new_page(self._space_name)
            temp_label = str(tab["label"])
        aftersale_js = json.dumps(aftersale_id)
        try:
            await self._client.goto(
                self._space_name,
                detail_url,
                page=temp_label,
                options={"waitUntil": "domcontentloaded", "timeout": 30000},
            )
            relogged = await self._ensure_logged_in(
                temp_label, allow_relogin=True, wait_order_ready=False
            )
            if relogged:
                await self._client.goto(
                    self._space_name,
                    detail_url,
                    page=temp_label,
                    options={"waitUntil": "domcontentloaded", "timeout": 30000},
                )
                await self._ensure_logged_in(temp_label, allow_relogin=False)
            async with self._page_lock:
                if temp_label not in self._active_pages:
                    self._active_pages.insert(0, temp_label)
                solved_baseline = self._captcha_solved_events.get(temp_label, 0)

            # 等待验证码弹窗或正常售后详情渲染出现（最多 12 秒，兼顾延迟弹出的验证码）
            deadline = time.monotonic() + 12.0
            captcha_solved = False
            captcha_grace_deadline: float | None = None
            while time.monotonic() < deadline:
                solved_here = await self._check_captcha_on_page(
                    temp_label, f"{self._shop.shop_id}_as_captcha_{aftersale_id}"
                )
                current_solved_count = self._captcha_solved_events.get(temp_label, 0)
                if solved_here or current_solved_count > solved_baseline:
                    solved_baseline = current_solved_count
                    captcha_solved = True
                    # 验证码通过后给页面最多 4.0 秒完成 CSR 渲染，避免求解耗时耗尽原 deadline；
                    # 若期间再弹出二级点选验证码，下一轮循环与后台守卫仍会继续检测处理。
                    captcha_grace_deadline = time.monotonic() + 4.0
                    deadline = max(deadline, captcha_grace_deadline)
                    await asyncio.sleep(0.5)

                async with self._page_lock:
                    ready = await self._client.evaluate(
                        self._space_name,
                        f"""(() => {{
                            const targetId = {aftersale_js};
                            const nextDetail = window.__NEXT_DATA__?.props?.pageProps?.mmsNodeData?.aftersaleDetail;
                            if (nextDetail && typeof nextDetail === 'object' && String(nextDetail.id || '').trim() === targetId) {{
                                return true;
                            }}
                            const t = document.body.innerText || '';
                            const mType = t.match(/售后类型[：:]\\s*([^\\r\\n]+)/);
                            const aftersaleType = mType ? mType[1].trim() : '';
                            const invalidPrefixes = ['申请原因', '发货物流', '发货快递', '订单编号', '售后状态'];
                            const hasValidType = Boolean(
                                aftersaleType &&
                                aftersaleType !== '-' &&
                                aftersaleType !== '--' &&
                                !invalidPrefixes.some(p => aftersaleType.startsWith(p))
                            );
                            return hasValidType && t.includes(targetId);
                        }})()""",
                        page=temp_label,
                    )
                if ready:
                    # 稍等片刻让协商详情/聊天图等异步子区块稳定后再读取
                    await asyncio.sleep(0.3)
                    async with self._page_lock:
                        structured_res, dom_res = await self._extract_aftersale_from_tab(
                            temp_label, aftersale_id, order_id
                        )
                    return True, structured_res, dom_res
                if captcha_solved and captcha_grace_deadline is not None and time.monotonic() >= captcha_grace_deadline:
                    return True, None, None
                await asyncio.sleep(0.4)
            return captcha_solved, None, None
        finally:
            async with self._page_lock:
                if temp_label in self._active_pages:
                    self._active_pages.remove(temp_label)
                try:
                    await self._client.close_page(self._space_name, temp_label)
                except Exception as exc:
                    logger.debug("[{}] 关闭临时售后页失败: {}", self._shop.shop_name, exc)
                if not self._debug:
                    try:
                        await self._client.minimize_window(self._space_name, page=self._order_page)
                    except Exception:
                        pass

    async def _solve_aftersale_captcha_via_tab(self, aftersale_id: str, order_id: str) -> bool:
        """向后兼容封装：仅返回临时页是否过检或正常渲染。"""
        ok, _, _ = await self._probe_aftersale_via_tab(aftersale_id, order_id)
        return ok

    async def fetch_order_product_info(
        self,
        order_id: str,
        goods_id: str | None = None,
        sku_info: str | None = None,
    ) -> OrderProductResult:
        """优先命中 SKU 缓存与同单缓存；未命中时在常驻订单查询页严格校验并提取。"""
        sku_key: tuple[str, str] | None = None
        if goods_id and sku_info:
            sku_key = (goods_id.strip(), sku_info.strip())
            if sku_key in self._sku_cache:
                self.sku_cache_hits += 1
                return self._sku_cache[sku_key]

        cache_key = (order_id, goods_id or "")
        if cache_key in self._order_cache:
            self.sku_cache_hits += 1
            return self._order_cache[cache_key]

        self.order_page_queries += 1
        self.raise_if_captcha_failed()
        await self._ensure_logged_in(self._order_page, allow_relogin=True, wait_order_ready=True)
        await self._check_captcha_on_page(self._order_page, f"{self._shop.shop_id}_order_{order_id}")

        # 确保每次查询从默认「全部订单(近3个月)」视图开始（防止上次切回异常残留旧视图）
        current_url = await self._client.url(self._space_name, page=self._order_page)
        if self._is_old_order_list_url(current_url):
            await self._switch_order_list_view(
                old_orders=False,
                context_tag=f"{self._shop.shop_id}_ensure_recent_{order_id}",
            )

        # 先移开鼠标收起可能残留的悬浮框
        async with self._page_lock:
            await self._move_mouse_cdp(self._order_page, 5.0, 5.0)

        # 1~2. 先在近 3 个月订单页查询；若未查到则自动切到「3个月前订单」兜底查询，完成后切回默认视图
        status = await self._search_order_on_current_view(order_id)
        switched_to_old = False
        try:
            if status == "empty":
                (logger.info if self._debug else logger.debug)(
                    "[{}] 近3个月订单页未查到订单 {}，切换至「3个月前订单」兜底查询...",
                    self._shop.shop_name,
                    order_id,
                )
                await self._switch_order_list_view(
                    old_orders=True,
                    context_tag=f"{self._shop.shop_id}_old_order_{order_id}",
                )
                switched_to_old = True
                async with self._page_lock:
                    await self._move_mouse_cdp(self._order_page, 5.0, 5.0)
                status = await self._search_order_on_current_view(order_id)
                if status == "empty":
                    raise PageElementCheckError(
                        f"订单查询页未查到订单 {order_id}（近3个月与3个月前订单均未找到，可能店铺不匹配或订单不存在）"
                    )
                logger.info(
                    "[{}] 已通过「3个月前订单」兜底查到历史订单 {}",
                    self._shop.shop_name,
                    order_id,
                )

            # 3. 严格校验 DOM 节点 + 直接读取订单行 React Fiber 原始记录
            parsed = await self._extract_order_row_from_page(order_id=order_id, goods_id=goods_id)

            if not parsed or not parsed.get("hasNameEl"):
                raise PageElementCheckError(
                    f"订单 {order_id} 已加载但未找到商品标题元素 (a._list-goodsName)"
                )

            product_name = str(parsed.get("fiberGoodsName") or parsed.get("productName") or "").strip()
            if not product_name:
                raise PageElementCheckError(f"订单 {order_id} 商品标题元素内容为空")

            has_sku_el = bool(parsed.get("hasSkuEl"))
            dom_sku_code = str(parsed.get("domSkuCode") or "").strip()
            product_id = dom_sku_code
            item_id = ""

            # 优先使用已校验 order_sn 一致的 React Fiber 精确数据（彻底规避后台最小化 hover 漏弹）
            if parsed.get("fiberMatched") and parsed.get("fiberHasOutGoodsKey"):
                fiber_sku = str(parsed.get("fiberOutSkuSn") or "").strip()
                fiber_item = str(parsed.get("fiberOutGoodsSn") or "").strip()
                if fiber_sku and fiber_sku not in ("-", "--"):
                    product_id = fiber_sku
                item_id = "" if fiber_item in ("-", "--") else fiber_item

                # 若页面存在规格编码元素且提取后依然为空，视为异常
                if has_sku_el and not product_id:
                    raise PageElementCheckError(f"订单 {order_id} 存在规格编码节点但提取为空")
            else:
                # 兜底：严格通过 page.hover() 触发悬浮框提取货号；若存在规格编码但未出现悬浮框，直接抛异常！
                if not has_sku_el:
                    raise PageElementCheckError(
                        f"订单 {order_id} 既无法读取 React 订单对象，也未找到「规格编码」元素"
                    )
                tooltip_text = await self._hover_sku_and_read_tooltip(order_id, parsed.get("skuRect"))
                if not tooltip_text:
                    raise PageElementCheckError(
                        f"订单 {order_id} 悬停「规格编码」后未弹出悬浮框（拒绝静默写空）"
                    )
                hover_sku, hover_item = parse_hover_codes(tooltip_text)
                if hover_sku:
                    product_id = hover_sku
                if not hover_item and "商品编码" in tooltip_text:
                    raise PageElementCheckError(
                        f"订单 {order_id} 悬浮框包含「商品编码」但解析为空: {tooltip_text!r}"
                    )
                item_id = hover_item
        finally:
            if switched_to_old:
                try:
                    await self._switch_order_list_view(
                        old_orders=False,
                        context_tag=f"{self._shop.shop_id}_restore_recent_{order_id}",
                    )
                except Exception as restore_exc:
                    logger.warning(
                        "[{}] 切回「全部订单(近3个月)」视图失败（将在下次查询前自动恢复）: {}",
                        self._shop.shop_name,
                        restore_exc,
                    )

        res = OrderProductResult(
            product_name=product_name,
            product_id=product_id,
            item_id=item_id,
            found=True,
        )
        self._order_cache[cache_key] = res
        # 仅将完整有效的三元组写入 SKU 缓存，避免空值扩散
        if sku_key is not None and product_name and product_id and item_id:
            self._sku_cache[sku_key] = res
        return res

    @staticmethod
    def _is_old_order_list_url(url: str) -> bool:
        return "/orders/list/old" in (url or "").lower()

    async def _is_order_list_currently_empty(self) -> bool:
        """检测当前订单列表是否已处于“0 个订单 / 暂无数据”空态，用于避免二次查询前误读旧空态。"""
        async with self._page_lock:
            result = await self._client.evaluate(
                self._space_name,
                """(() => {
                    const body = document.body.innerText || '';
                    const tablesText = [...document.querySelectorAll('table')]
                        .map(t => t.innerText || '')
                        .join('\\n');
                    return (
                        body.includes('共查询到 0 个订单') ||
                        body.includes('共查询到0个订单') ||
                        tablesText.includes('暂无数据')
                    );
                })()""",
                page=self._order_page,
            )
        return bool(result)

    async def _search_order_on_current_view(self, order_id: str) -> str:
        """在当前订单列表视图中填入订单号、点击查询并等待列表结果。"""
        was_empty = await self._is_order_list_currently_empty()
        await self._fill_and_verify_order_input(order_id)
        await self._click_query_button(order_id)
        return await self._wait_order_list_ready(
            order_id,
            empty_grace_sec=1.8 if was_empty else 0.0,
        )

    async def _switch_order_list_view(self, *, old_orders: bool, context_tag: str) -> None:
        """在「全部订单(近3个月)」与「3个月前订单」视图间切换，优先 SPA 点击 Tab，失败时直跳路由。"""
        target_url = OLD_ORDER_LIST_URL if old_orders else ORDER_LIST_URL

        def _matches_target(url: str) -> bool:
            low = (url or "").lower()
            if old_orders:
                return "/orders/list/old" in low
            return "/orders/list" in low and "/orders/list/old" not in low

        current_url = await self._client.url(self._space_name, page=self._order_page)
        if _matches_target(current_url):
            await self._wait_for_order_page_ready(timeout=20.0)
            return

        # 1. 优先尝试点击顶部 Tab 进行无刷新 SPA 切换
        tab_match_expr = (
            "t === '3个月前订单'"
            if old_orders
            else "(t.startsWith('全部订单(近3个月)') || t === '全部订单')"
        )
        async with self._page_lock:
            clicked = await self._client.evaluate(
                self._space_name,
                f"""(() => {{
                    const isMatch = (el) => {{
                        const t = (el.innerText || '').trim();
                        return {tab_match_expr};
                    }};
                    const isVisible = (el) => {{
                        const r = el.getBoundingClientRect();
                        return r.width > 0 && r.height > 0;
                    }};
                    // 优先在 Tab 组件内定位，避免命中侧边栏或弹窗里的同名文本
                    const tabCandidates = [...document.querySelectorAll('[class*="TAB_tabItem"], [role="tab"]')]
                        .filter(el => isMatch(el) && isVisible(el));
                    if (tabCandidates.length > 0) {{
                        tabCandidates[0].click();
                        return true;
                    }}
                    const fallback = [...document.querySelectorAll('div, span, li, a, button')]
                        .filter(el => isMatch(el) && isVisible(el));
                    fallback.sort((a, b) => a.querySelectorAll('*').length - b.querySelectorAll('*').length);
                    if (fallback.length > 0) {{
                        fallback[0].click();
                        return true;
                    }}
                    return false;
                }})()""",
                page=self._order_page,
            )

        switched = False
        if clicked:
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                await self._check_captcha_on_page(self._order_page, context_tag)
                cur = await self._client.url(self._space_name, page=self._order_page)
                if _matches_target(cur):
                    switched = True
                    break
                await asyncio.sleep(0.2)

        # 2. 若点击 Tab 未生效，兜底直接跳转对应路由
        if not switched:
            await self._client.goto(
                self._space_name,
                target_url,
                page=self._order_page,
                options={"waitUntil": "domcontentloaded", "timeout": 30000},
            )

        relogged = await self._ensure_logged_in(
            self._order_page, allow_relogin=True, wait_order_ready=False
        )
        if relogged and old_orders:
            await self._client.goto(
                self._space_name,
                OLD_ORDER_LIST_URL,
                page=self._order_page,
                options={"waitUntil": "domcontentloaded", "timeout": 30000},
            )
            await self._ensure_logged_in(self._order_page, allow_relogin=False)

        await self._wait_for_order_page_ready(timeout=20.0)
        async with self._page_lock:
            await self._dismiss_non_captcha_overlays()
            if not self._debug:
                try:
                    await self._client.minimize_window(self._space_name, page=self._order_page)
                except Exception:
                    pass

    async def _extract_order_row_from_page(
        self,
        *,
        order_id: str,
        goods_id: str | None = None,
    ) -> dict[str, Any]:
        """从当前订单查询页 DOM 与 React Fiber 提取目标订单的商品名称、规格编码与货号。"""
        goods_id_js = json.dumps(goods_id or "")
        order_id_js = json.dumps(order_id)
        return await self._client.evaluate(
            self._space_name,
            f"""(() => {{
                const targetOrderId = {order_id_js};
                const targetGoodsId = {goods_id_js};
                const nameLinks = [...document.querySelectorAll('table a._list-goodsName')];
                if (nameLinks.length === 0) {{
                    return {{ hasNameEl: false }};
                }}

                // 若一笔订单有多个商品，按 goods_id 精准定位对应商品项
                let chosenIdx = 0;
                if (targetGoodsId && nameLinks.length > 1) {{
                    const foundIdx = nameLinks.findIndex(a => {{
                        const cell = a.closest('td, tr');
                        return cell && (cell.innerText || '').includes(targetGoodsId);
                    }});
                    if (foundIdx >= 0) chosenIdx = foundIdx;
                }}

                const nameEl = nameLinks[chosenIdx];
                const productName = (nameEl.innerText || '').trim();
                const container = nameEl.closest('td') || nameEl.closest('tr') || document;

                const skuEl = [...container.querySelectorAll('span, div')].find(el => {{
                    const t = (el.innerText || '').trim();
                    return t.startsWith('规格编码') && t.length < 120 && el.children.length <= 1;
                }}) || null;

                let domSkuCode = '';
                let skuRect = null;
                if (skuEl) {{
                    const m = (skuEl.innerText || '').match(/规格编码\\s*[:：]\\s*([^\\r\\n]+)/);
                    domSkuCode = m ? m[1].trim() : '';
                    if (domSkuCode === '-' || domSkuCode === '--') domSkuCode = '';
                    skuEl.scrollIntoView({{ block: 'center', inline: 'center' }});
                    skuRect = skuEl.getBoundingClientRect().toJSON();
                }}

                // 从订单行 React Fiber 读取精确的原始订单数据（order_sn / out_sku_sn / out_goods_sn）
                let fiberMatched = false;
                let fiberOrderSn = '';
                let fiberGoodsName = '';
                let fiberOutSkuSn = null;
                let fiberOutGoodsSn = null;
                let fiberHasOutGoodsKey = false;

                let cur = skuEl || nameEl;
                for (let d = 0; d < 14 && cur && !fiberMatched; d++) {{
                    const fk = Object.keys(cur).find(
                        k => k.startsWith('__reactFiber$') || k.startsWith('__reactInternalInstance$')
                    );
                    if (fk) {{
                        let fib = cur[fk];
                        for (let s = 0; s < 35 && fib; s++) {{
                            const p = fib.memoizedProps || {{}};
                            const rec = p.record || p.order || p.item || p.goods;
                            if (rec && typeof rec === 'object' && ('out_sku_sn' in rec || 'out_goods_sn' in rec)) {{
                                const recOrderSn = String(rec.order_sn || rec.orderSn || '').trim();
                                const recGoodsId = String(rec.goods_id || rec.goodsId || '').trim();
                                if (recOrderSn && recOrderSn !== targetOrderId) {{
                                    fib = fib.return;
                                    continue;
                                }}
                                if (targetGoodsId && recGoodsId && recGoodsId !== targetGoodsId && nameLinks.length > 1) {{
                                    fib = fib.return;
                                    continue;
                                }}
                                fiberMatched = true;
                                fiberOrderSn = recOrderSn;
                                fiberGoodsName = String(rec.goods_name || rec.goodsName || '').trim();
                                const rawSku = rec.out_sku_sn ?? rec.outSkuSn ?? null;
                                const rawGoods = rec.out_goods_sn ?? rec.outGoodsSn ?? null;
                                fiberOutSkuSn = rawSku !== null ? String(rawSku) : null;
                                fiberHasOutGoodsKey = ('out_goods_sn' in rec) || ('outGoodsSn' in rec);
                                fiberOutGoodsSn = rawGoods !== null ? String(rawGoods) : null;
                                break;
                            }}
                            fib = fib.return;
                        }}
                    }}
                    cur = cur.parentElement;
                }}

                return {{
                    hasNameEl: true,
                    productName,
                    hasSkuEl: Boolean(skuEl),
                    domSkuCode,
                    skuRect,
                    fiberMatched,
                    fiberOrderSn,
                    fiberGoodsName,
                    fiberOutSkuSn,
                    fiberHasOutGoodsKey,
                    fiberOutGoodsSn
                }};
            }})()""",
            page=self._order_page,
        )

    async def _fill_and_verify_order_input(self, order_id: str) -> None:
        """填写订单编号并严格验证输入框值与目标一致。"""
        actual: Any = ""
        for attempt in range(2):
            self.raise_if_captcha_failed()
            try:
                async with self._page_lock:
                    await self._client.fill(
                        self._space_name,
                        ORDER_SEARCH_INPUT,
                        order_id,
                        page=self._order_page,
                        options={"clearFirst": True},
                    )
                    actual = await self._client.evaluate(
                        self._space_name,
                        """(document.querySelector('input[placeholder="请输入完整订单编号"]')?.value || '').trim()""",
                        page=self._order_page,
                    )
            except Exception as exc:
                if attempt == 0 and self._is_pointer_intercept_error(exc):
                    (logger.warning if self._debug else logger.debug)(
                        "[{}] 订单输入框被页面浮层遮挡 ({})，清理非验证码浮层后重试...",
                        self._shop.shop_name,
                        order_id,
                    )
                    await self._check_captcha_on_page(
                        self._order_page, f"{self._shop.shop_id}_order_fill_{order_id}"
                    )
                    async with self._page_lock:
                        await self._dismiss_non_captcha_overlays()
                    continue
                raise
            if str(actual) == order_id:
                return
            if attempt == 0:
                await asyncio.sleep(0.2)
        raise PageElementCheckError(
            f"订单编号输入框校验失败: expected={order_id}, actual={actual!r}"
        )

    @staticmethod
    def _is_pointer_intercept_error(exc: Exception) -> bool:
        msg = str(exc).lower()
        return "intercepts pointer events" in msg or "none can receive input" in msg

    async def _dismiss_non_captcha_overlays(self, page_label: str | None = None) -> dict[str, Any]:
        """清理非验证码公告弹窗、新手引导、全屏遮罩及角落悬浮窗（严格保护验证码与规格编码 Tooltip）。"""
        target_page = page_label or self._order_page
        report = await dismiss_non_captcha_overlays(
            self._client,
            self._space_name,
            page_label=target_page,
            shop_name=self._shop.shop_name,
            debug=self._debug,
            target_selectors=('input[placeholder="请输入完整订单编号"]',),
            target_button_texts=("查询",),
        )
        return report.to_dict()

    async def _click_query_button(self, order_id: str) -> None:
        """点击订单列表页「查询」按钮；遇到消息浮层遮挡时自动清理并重试，必要时回退 DOM click。"""
        query_selector = 'css=button:has-text("查询") >> nth=0'
        self.raise_if_captcha_failed()
        try:
            async with self._page_lock:
                await self._client.click(
                    self._space_name,
                    query_selector,
                    page=self._order_page,
                )
            return
        except Exception as exc:
            if not self._is_pointer_intercept_error(exc):
                raise
            (logger.warning if self._debug else logger.debug)(
                "[{}] 点击「查询」按钮被浮层遮挡 ({})，排查验证码并清理非验证码浮层后重试: {}",
                self._shop.shop_name,
                order_id,
                exc,
            )

        # 先确认不是新弹出的验证码弹窗
        await self._check_captcha_on_page(
            self._order_page, f"{self._shop.shop_id}_order_click_{order_id}"
        )
        async with self._page_lock:
            await self._dismiss_non_captcha_overlays()

        try:
            async with self._page_lock:
                await self._client.click(
                    self._space_name,
                    query_selector,
                    page=self._order_page,
                )
            return
        except Exception as exc:
            if not self._is_pointer_intercept_error(exc):
                raise
            (logger.warning if self._debug else logger.debug)(
                "[{}] 清理浮层后仍被遮挡 ({})，回退至页面内 DOM 点击「查询」按钮: {}",
                self._shop.shop_name,
                order_id,
                exc,
            )

        # 最终兜底：仅在确认无验证码时直接触发可见「查询」按钮的 DOM click
        await self._check_captcha_on_page(
            self._order_page, f"{self._shop.shop_id}_order_domclick_{order_id}"
        )
        async with self._page_lock:
            clicked = await self._client.evaluate(
                self._space_name,
                r"""(() => {
                    const btn = [...document.querySelectorAll('button')].find(el => {
                        const t = (el.innerText || '').trim();
                        if (t !== '查询' && !t.includes('查询')) return false;
                        const r = el.getBoundingClientRect();
                        return r.width > 0 && r.height > 0 && !el.disabled;
                    });
                    if (!btn) return false;
                    btn.scrollIntoView({ block: 'center', inline: 'center' });
                    btn.click();
                    return true;
                })()""",
                page=self._order_page,
            )
        if not clicked:
            raise PageElementCheckError(f"无法定位可点击的「查询」按钮: order_id={order_id}")

    async def _hover_sku_and_read_tooltip(
        self, order_id: str, sku_rect: dict[str, Any] | None
    ) -> str:
        """严格悬停「规格编码」节点并读取悬浮框；先尝试原生 page.hover()，再尝试 CDP 坐标悬停。"""
        async with self._page_lock:
            try:
                await self._client.hover(
                    self._space_name,
                    'css=table span:has-text("规格编码") >> nth=0',
                    page=self._order_page,
                )
                tooltip_text = await self._wait_hover_tooltip(self._order_page, timeout=2.5)
                if tooltip_text:
                    await self._move_mouse_cdp(self._order_page, 5.0, 5.0)
                    return tooltip_text
            except Exception as exc:
                logger.debug("[{}] page.hover 兜底异常 ({}): {}", self._shop.shop_name, order_id, exc)

            if sku_rect and sku_rect.get("width", 0) > 0:
                cx = float(sku_rect["x"]) + float(sku_rect["width"]) / 2.0
                cy = float(sku_rect["y"]) + float(sku_rect["height"]) / 2.0
                await self._move_mouse_cdp(self._order_page, cx, cy)
                tooltip_text = await self._wait_hover_tooltip(self._order_page, timeout=2.5)
                await self._move_mouse_cdp(self._order_page, 5.0, 5.0)
                return tooltip_text

        return ""

    async def _wait_order_list_ready(
        self,
        order_id: str,
        timeout: float = 12.0,
        *,
        empty_grace_sec: float = 0.0,
    ) -> str:
        now = time.monotonic()
        deadline = now + timeout
        empty_grace_deadline = now + max(0.0, empty_grace_sec)
        while time.monotonic() < deadline:
            await self._check_captcha_on_page(
                self._order_page, f"{self._shop.shop_id}_order_{order_id}"
            )
            async with self._page_lock:
                state = await self._client.evaluate(
                    self._space_name,
                    f"""(() => {{
                        const body = document.body.innerText || '';
                        const tablesText = [...document.querySelectorAll('table')]
                            .map(t => t.innerText || '')
                            .join('\\n');
                        const empty = body.includes('共查询到 0 个订单') || body.includes('共查询到0个订单') || tablesText.includes('暂无数据');
                        const matched = tablesText.includes({order_id!r});
                        return {{ empty, matched }};
                    }})()""",
                    page=self._order_page,
                )
            if state.get("matched"):
                return "ready"
            if state.get("empty") and time.monotonic() >= empty_grace_deadline:
                return "empty"
            await asyncio.sleep(0.2)
        raise PageElementCheckError(f"订单列表搜索超时未出现订单号: order_id={order_id}")

    async def _move_mouse_cdp(self, page_label: str, x: float, y: float) -> None:
        await self._client.call(
            "cdp",
            {
                "space": self._space_name,
                "page": page_label,
                "method": "Input.dispatchMouseEvent",
                "params": {"type": "mouseMoved", "x": x, "y": y},
            },
        )

    async def _wait_hover_tooltip(self, page_label: str, timeout: float = 3.0) -> str:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            text_found = await self._client.evaluate(
                self._space_name,
                """(() => {
                    const popups = [...document.querySelectorAll(
                        '[role="tooltip"], [class*="Tooltip_tooltipMain"], [class*="Tooltip_outerWrapper"], [class*="PT_portalMain"]'
                    )].filter(el => {
                        const r = el.getBoundingClientRect();
                        return r.width > 0 && r.height > 0;
                    });
                    for (const el of popups) {
                        const t = (el.innerText || '').trim();
                        if (t.includes('商品编码') || t.includes('规格编码')) {
                            return t;
                        }
                    }
                    return '';
                })()""",
                page=page_label,
            )
            if text_found:
                return str(text_found)
            await asyncio.sleep(0.15)
        return ""
