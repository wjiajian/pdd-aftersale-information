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
from pdd_aftersale.scraper.captcha import CaptchaHandler

AFTERSALE_DETAIL_PATH_TPL = "/aftersales-ssr/detail?id={aftersale_id}&orderSn={order_id}"
ORDER_LIST_URL = "https://mms.pinduoduo.com/orders/list?tab=0"
ORDER_SEARCH_INPUT = 'css=input[placeholder="请输入完整订单编号"]'

_NEXT_DATA_RE = re.compile(r'<script\s+id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)


class ShopLoginExpiredError(RuntimeError):
    """店铺登录态失效（页面或接口被重定向至登录页）。"""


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
    lower = url.lower()
    return any(kw in lower for kw in ("/login", "passport.", "signin"))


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


class PddShopScraper:
    """单个店铺的持久化抓取会话（全关键元素严格校验，失败即报异常绝不静默写空）。"""

    def __init__(
        self,
        client: EgoBridgeClient,
        shop: ShopConfig,
        captcha_handler: CaptchaHandler | None = None,
        debug: bool = False,
        initial_sku_cache: dict[tuple[str, str], tuple[str, str, str]] | None = None,
    ) -> None:
        self._client = client
        self._shop = shop
        self._captcha = captcha_handler or CaptchaHandler()
        self._debug = debug
        self._space_name = shop.space_name
        self._order_page = "p1"
        self._opened = False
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

    async def open(self) -> None:
        """初始化店铺专属 TaskSpace，并打开唯一的常驻订单查询页 p1。"""
        await self._client.ensure_space(
            self._space_name,
            profile_id=self._shop.profile_id,
            minimize=(not self._debug),
        )
        self._opened = True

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
        await self._ensure_logged_in(self._order_page)
        await self._captcha.handle_if_present(
            self._client, self._space_name, self._order_page, f"{self._shop.shop_id}_init_order"
        )
        await self._wait_for_order_page_ready(timeout=20.0)
        await self._dismiss_non_captcha_overlays()

        if not self._debug:
            try:
                await self._client.minimize_window(self._space_name, page=self._order_page)
            except Exception:
                pass

        logger.info(
            "[{}] 单页常驻初始化完成 (profile={}, debug={}, order_page={})",
            self._shop.shop_name,
            self._shop.profile_id,
            self._debug,
            self._order_page,
        )

    async def close(self) -> None:
        """结束并关闭本店铺的 TaskSpace。"""
        if not self._opened:
            return
        self._opened = False
        try:
            await self._client.finish_space(self._space_name, keep=[])
        except Exception as exc:
            logger.warning("[{}] 关闭 TaskSpace 失败: {}", self._shop.shop_name, exc)

    async def _ensure_logged_in(self, page_label: str) -> None:
        current_url = await self._client.url(self._space_name, page=page_label)
        if _is_login_url(current_url):
            raise ShopLoginExpiredError(
                f"店铺 {self._shop.shop_name}({self._shop.shop_id}) 登录已失效，当前页: {current_url}"
            )

    async def _wait_for_order_page_ready(self, timeout: float = 20.0) -> None:
        """严格校验订单编号输入框与查询按钮均已渲染就绪。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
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
        """通过 page.fetch() 直取售后详情 SSR 页面；若触发滑块风控（aftersaleDetail=null），
        自动临时打开详情页过掉滑块后再重试拉取，绝不静默写空。"""
        if not order_id:
            raise PageElementCheckError(f"缺少 order_id，无法直取售后详情 SSR (aftersale={aftersale_id})")

        for attempt in range(2):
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
                raise ShopLoginExpiredError(
                    f"店铺 {self._shop.shop_name}({self._shop.shop_id}) 拉取售后详情登录已失效 (status={status}, url={final_url})"
                )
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
                        logger.warning(
                            "[{}] 售后详情 SSR 触发风控/滑块 ({}), 自动打开临时页探测滑块或静默频控...",
                            self._shop.shop_name,
                            aftersale_id,
                        )
                        solved = await self._solve_aftersale_captcha_via_tab(aftersale_id, order_id)
                        if solved:
                            await asyncio.sleep(0.8)
                            continue
                    # 临时页既未弹出需人工处理的验证码也未自动恢复 -> 判定为服务端静默频控，交由上层退避冷却
                    raise SilentRateLimitError(
                        f"售后详情触发服务端静默频控 (aftersale={aftersale_id})"
                    ) from exc
                raise

        raise SilentRateLimitError(f"售后详情滑块自愈后仍处于频控冷却期 (aftersale={aftersale_id})")

    async def _solve_aftersale_captcha_via_tab(self, aftersale_id: str, order_id: str) -> bool:
        """临时打开售后详情页触发拼多多真实滑块弹窗，通过 ddddocr 自动过检后关闭临时页。"""
        detail_url = f"https://mms.pinduoduo.com{AFTERSALE_DETAIL_PATH_TPL.format(aftersale_id=aftersale_id, order_id=order_id)}"
        tab = await self._client.new_page(self._space_name)
        temp_label = str(tab["label"])
        try:
            await self._client.goto(
                self._space_name,
                detail_url,
                page=temp_label,
                options={"waitUntil": "domcontentloaded", "timeout": 30000},
            )
            await self._ensure_logged_in(temp_label)

            # 等待滑块弹窗或正常售后类型数据出现（最多 8 秒）
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                solved = await self._captcha.handle_if_present(
                    self._client,
                    self._space_name,
                    temp_label,
                    f"{self._shop.shop_id}_as_captcha_{aftersale_id}",
                )
                if solved:
                    return True
                # 若页面已自动渲染出售后类型（说明风控已自行解除）
                ready = await self._client.evaluate(
                    self._space_name,
                    r"""(() => {
                        const t = document.body.innerText || '';
                        return t.includes('售后类型：\n退') || t.includes('售后类型：退');
                    })()""",
                    page=temp_label,
                )
                if ready:
                    return True
                await asyncio.sleep(0.4)
            return False
        finally:
            try:
                await self._client.close_page(self._space_name, temp_label)
            except Exception as exc:
                logger.debug("[{}] 关闭临时滑块页失败: {}", self._shop.shop_name, exc)
            if not self._debug:
                try:
                    await self._client.minimize_window(self._space_name, page=self._order_page)
                except Exception:
                    pass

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
        await self._ensure_logged_in(self._order_page)
        await self._captcha.handle_if_present(
            self._client, self._space_name, self._order_page, f"{self._shop.shop_id}_order_{order_id}"
        )

        # 先移开鼠标收起可能残留的悬浮框
        await self._move_mouse_cdp(self._order_page, 5.0, 5.0)

        # 1. 填入订单号并严格校验输入框值已生效
        await self._fill_and_verify_order_input(order_id)
        await self._click_query_button(order_id)

        # 2. 等待订单行真正渲染出目标 order_id
        status = await self._wait_order_list_ready(order_id)
        if status == "empty":
            raise PageElementCheckError(
                f"订单查询页未查到订单 {order_id}（可能超出页面默认时间范围或店铺不匹配）"
            )

        # 3. 严格校验 DOM 节点 + 直接读取订单行 React Fiber 原始记录
        goods_id_js = json.dumps(goods_id or "")
        order_id_js = json.dumps(order_id)
        parsed = await self._client.evaluate(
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
                                fiberOutSkuSn = rec.out_sku_sn ?? rec.outSkuSn ?? null;
                                fiberHasOutGoodsKey = ('out_goods_sn' in rec) || ('outGoodsSn' in rec);
                                fiberOutGoodsSn = rec.out_goods_sn ?? rec.outGoodsSn ?? null;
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

    async def _fill_and_verify_order_input(self, order_id: str) -> None:
        """填写订单编号并严格验证输入框值与目标一致。"""
        actual: Any = ""
        for attempt in range(2):
            try:
                await self._client.fill(
                    self._space_name,
                    ORDER_SEARCH_INPUT,
                    order_id,
                    page=self._order_page,
                    options={"clearFirst": True},
                )
            except Exception as exc:
                if attempt == 0 and self._is_pointer_intercept_error(exc):
                    logger.warning(
                        "[{}] 订单输入框被页面浮层遮挡 ({})，清理非验证码浮层后重试...",
                        self._shop.shop_name,
                        order_id,
                    )
                    await self._captcha.handle_if_present(
                        self._client,
                        self._space_name,
                        self._order_page,
                        f"{self._shop.shop_id}_order_fill_{order_id}",
                    )
                    await self._dismiss_non_captcha_overlays()
                    continue
                raise
            actual = await self._client.evaluate(
                self._space_name,
                """(document.querySelector('input[placeholder="请输入完整订单编号"]')?.value || '').trim()""",
                page=self._order_page,
            )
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

    async def _dismiss_non_captcha_overlays(self) -> dict[str, Any]:
        """清理遮挡「查询」按钮或页面交互的非验证码浮层（如「新消息(10)」通知条及透明遮罩）。

        严格保护验证码容器与包含「查询」按钮的主布局祖先节点，绝不误伤验证码弹窗。
        """
        try:
            result = await self._client.evaluate(
                self._space_name,
                r"""(() => {
                    const captchaRe = /请(?:依次|按顺序)?点击|安全验证|人机验证|请向右滑块|拖动滑块/;
                    const isCaptcha = (el) => {
                        if (!el) return false;
                        if (el.closest && el.closest('.captcha-wrapper, .captcha-wrapper__slider, [class*="captcha"], [class*="Captcha"]')) {
                            return true;
                        }
                        const cls = String(el.className || '').toLowerCase();
                        if (cls.includes('captcha') || cls.includes('slider-item') || cls.includes('verify')) {
                            return true;
                        }
                        const txt = (el.innerText || '').slice(0, 200);
                        return captchaRe.test(txt);
                    };

                    const queryBtn = [...document.querySelectorAll('button')].find(btn => {
                        const t = (btn.innerText || '').trim();
                        if (t !== '查询' && !t.includes('查询')) return false;
                        const r = btn.getBoundingClientRect();
                        return r.width > 0 && r.height > 0;
                    }) || null;

                    const cleared = [];
                    const neutralize = (el, reason) => {
                        if (!el || el === document.body || el === document.documentElement) return false;
                        if (queryBtn && (el === queryBtn || el.contains(queryBtn))) return false;
                        if (isCaptcha(el)) return false;
                        // 优先点浮层自带的关闭/收起图标
                        const closeBtn = [...el.querySelectorAll(
                            '[class*="close"], [class*="Close"], [aria-label*="关闭"], [title*="关闭"]'
                        )].find(c => {
                            const r = c.getBoundingClientRect();
                            return r.width > 4 && r.height > 4 && r.width <= 48 && r.height <= 48;
                        });
                        if (closeBtn) {
                            try { closeBtn.click(); } catch {}
                        }
                        el.style.pointerEvents = 'none';
                        cleared.push({ reason, tag: el.tagName, cls: String(el.className || '').slice(0, 80) });
                        return true;
                    };

                    // 1. 直接检测「查询」按钮中心点是否被上层元素遮挡，逐层消除遮挡节点（最多 5 层）
                    if (queryBtn) {
                        const r = queryBtn.getBoundingClientRect();
                        const cx = r.left + r.width / 2;
                        const cy = r.top + r.height / 2;
                        for (let i = 0; i < 5; i++) {
                            const hit = document.elementFromPoint(cx, cy);
                            if (!hit || hit === queryBtn || queryBtn.contains(hit)) break;
                            if (isCaptcha(hit)) break;
                            // 向上找到最外层但不包含 queryBtn 的浮层/遮罩容器
                            let target = hit;
                            while (
                                target.parentElement &&
                                target.parentElement !== document.body &&
                                target.parentElement !== document.documentElement &&
                                !target.parentElement.contains(queryBtn) &&
                                !isCaptcha(target.parentElement)
                            ) {
                                const st = window.getComputedStyle(target.parentElement);
                                if (st.position === 'fixed' || st.position === 'absolute' || Number(st.zIndex) > 0) {
                                    target = target.parentElement;
                                } else {
                                    break;
                                }
                            }
                            if (!neutralize(target, 'blocking_query_btn')) break;
                        }
                    }

                    // 2. 主动将常见常驻「新消息」浮层设为不拦截鼠标事件
                    const noticeEls = [...document.querySelectorAll('div, section, aside')].filter(el => {
                        if (queryBtn && (el === queryBtn || el.contains(queryBtn))) return false;
                        if (isCaptcha(el)) return false;
                        const st = window.getComputedStyle(el);
                        if (st.position !== 'fixed' && st.position !== 'sticky') return false;
                        if (st.display === 'none' || st.visibility === 'hidden' || st.pointerEvents === 'none') return false;
                        const txt = (el.innerText || '').trim();
                        return /新消息\s*[（(]?\s*\d*/.test(txt) && txt.length < 120;
                    });
                    for (const el of noticeEls) {
                        neutralize(el, 'new_message_notice');
                    }

                    return { clearedCount: cleared.length, cleared };
                })()""",
                page=self._order_page,
            )
            if isinstance(result, dict) and result.get("clearedCount"):
                logger.info(
                    "[{}] 已清理 {} 个遮挡页面的非验证码浮层: {}",
                    self._shop.shop_name,
                    result["clearedCount"],
                    result.get("cleared"),
                )
            return result if isinstance(result, dict) else {"clearedCount": 0, "cleared": []}
        except Exception as exc:
            logger.debug("[{}] 清理页面非验证码浮层时忽略异常: {}", self._shop.shop_name, exc)
            return {"clearedCount": 0, "cleared": []}

    async def _click_query_button(self, order_id: str) -> None:
        """点击订单列表页「查询」按钮；遇到消息浮层遮挡时自动清理并重试，必要时回退 DOM click。"""
        query_selector = 'css=button:has-text("查询") >> nth=0'
        try:
            await self._client.click(
                self._space_name,
                query_selector,
                page=self._order_page,
            )
            return
        except Exception as exc:
            if not self._is_pointer_intercept_error(exc):
                raise
            logger.warning(
                "[{}] 点击「查询」按钮被浮层遮挡 ({})，排查验证码并清理非验证码浮层后重试: {}",
                self._shop.shop_name,
                order_id,
                exc,
            )

        # 先确认不是新弹出的验证码弹窗
        await self._captcha.handle_if_present(
            self._client,
            self._space_name,
            self._order_page,
            f"{self._shop.shop_id}_order_click_{order_id}",
        )
        await self._dismiss_non_captcha_overlays()

        try:
            await self._client.click(
                self._space_name,
                query_selector,
                page=self._order_page,
            )
            return
        except Exception as exc:
            if not self._is_pointer_intercept_error(exc):
                raise
            logger.warning(
                "[{}] 清理浮层后仍被遮挡 ({})，回退至页面内 DOM 点击「查询」按钮: {}",
                self._shop.shop_name,
                order_id,
                exc,
            )

        # 最终兜底：仅在确认无验证码时直接触发可见「查询」按钮的 DOM click
        await self._captcha.handle_if_present(
            self._client,
            self._space_name,
            self._order_page,
            f"{self._shop.shop_id}_order_domclick_{order_id}",
        )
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

    async def _wait_order_list_ready(self, order_id: str, timeout: float = 12.0) -> str:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            await self._captcha.handle_if_present(
                self._client, self._space_name, self._order_page, f"{self._shop.shop_id}_order_{order_id}"
            )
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
            if state.get("empty"):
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
