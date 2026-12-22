"""拼多多商家后台账号密码自动登录模块（隔离 DOM/CDP 通道，绝不触碰系统剪贴板）。"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from loguru import logger

from pdd_aftersale.browser import EgoBridgeClient
from pdd_aftersale.config import ShopConfig
from pdd_aftersale.scraper.captcha import CaptchaHandler
from pdd_aftersale.scraper.overlays import dismiss_non_captcha_overlays

PDD_LOGIN_URL = "https://mms.pinduoduo.com/login"
PDD_HOME_URL = "https://mms.pinduoduo.com/home"

ACCOUNT_TAB_SELECTOR = 'css=[data-tracking-click-viewid="password_log"]'
USERNAME_INPUT_SELECTOR = "css=#usernameId"
PASSWORD_INPUT_SELECTOR = "css=#passwordId"
LOGIN_BUTTON_SELECTOR = 'css=button[data-testid="beast-core-button"]:has-text("登录")'


class ShopLoginExpiredError(RuntimeError):
    """店铺登录态失效（页面或接口被重定向至登录页）。"""


class PddLoginFailedError(ShopLoginExpiredError):
    """拼多多商家后台自动登录失败（凭据缺失、密码错误、二次验证或超时）。"""


@dataclass(frozen=True)
class LoginResult:
    """单次登录检测/执行结果。"""

    logged_in: bool
    already_logged_in: bool
    final_url: str
    captcha_solved: int = 0
    elapsed_sec: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "logged_in": self.logged_in,
            "already_logged_in": self.already_logged_in,
            "final_url": self.final_url,
            "captcha_solved": self.captcha_solved,
            "elapsed_sec": self.elapsed_sec,
        }


def is_login_url(url: str) -> bool:
    """判断 URL 是否处于拼多多登录/鉴权页面。"""
    lower = (url or "").strip().lower()
    return any(kw in lower for kw in ("/login", "passport.", "signin"))


def is_authenticated_pdd_url(url: str) -> bool:
    """判断 URL 是否已处于拼多多商家后台有效业务页面（排除空白页与登录页）。"""
    lower = (url or "").strip().lower()
    return (
        lower.startswith(("http://", "https://"))
        and "pinduoduo.com" in lower
        and not is_login_url(lower)
    )


_DETECT_LOGIN_FORM_JS = r"""(() => {
    const isVisible = (el) => {
        if (!el) return false;
        const st = window.getComputedStyle(el);
        if (st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0) {
            return false;
        }
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
    };
    const u = document.querySelector('#usernameId');
    const p = document.querySelector('#passwordId');
    const tabByAttr = document.querySelector('[data-tracking-click-viewid="password_log"]');
    const tabByText = [...document.querySelectorAll('div, span, li, a, button')].find(el => {
        if (!isVisible(el) || el.children.length > 0) return false;
        return (el.innerText || '').trim() === '账号登录';
    });
    const loginBtn = [...document.querySelectorAll('button')].find(btn => {
        return isVisible(btn) && (btn.innerText || '').trim() === '登录';
    });
    return {
        usernameVisible: isVisible(u),
        passwordVisible: isVisible(p),
        hasAccountTab: isVisible(tabByAttr) || Boolean(tabByText),
        hasLoginButton: Boolean(loginBtn),
    };
})()"""


_CLICK_ACCOUNT_TAB_JS = r"""(() => {
    const isVisible = (el) => {
        if (!el) return false;
        const st = window.getComputedStyle(el);
        if (st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0) {
            return false;
        }
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
    };
    const direct = document.querySelector('[data-tracking-click-viewid="password_log"]');
    if (isVisible(direct)) {
        direct.click();
        return true;
    }
    const candidates = [...document.querySelectorAll('div, span, li, a, button')].filter(el => {
        return isVisible(el) && (el.innerText || '').trim() === '账号登录';
    });
    if (candidates.length === 0) return false;
    candidates.sort((a, b) => {
        const ra = a.getBoundingClientRect();
        const rb = b.getBoundingClientRect();
        return (ra.width * ra.height) - (rb.width * rb.height);
    });
    candidates[0].click();
    return true;
})()"""


_CLICK_LOGIN_BUTTON_JS = r"""(() => {
    const isVisible = (el) => {
        if (!el) return false;
        const st = window.getComputedStyle(el);
        if (st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0) {
            return false;
        }
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
    };
    const btn = [...document.querySelectorAll('button[data-testid="beast-core-button"], button')].find(el => {
        return isVisible(el) && !el.disabled && (el.innerText || '').trim() === '登录';
    });
    if (!btn) return false;
    btn.scrollIntoView({ block: 'center', inline: 'center' });
    btn.click();
    return true;
})()"""


_INSPECT_POST_SUBMIT_JS = r"""(() => {
    const isVisible = (el) => {
        if (!el) return false;
        const st = window.getComputedStyle(el);
        if (st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0) {
            return false;
        }
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
    };

    // 1. 优先读取拼多多登录页明确的内联错误提示 (.info-error-text)
    const directErrors = [...document.querySelectorAll('.info-error-text')]
        .filter(isVisible)
        .map(el => (el.innerText || '').trim())
        .filter(Boolean);
    if (directErrors.length > 0) {
        return { errorText: directErrors[0], needManualVerify: false, verifyDetail: '' };
    }

    // 2. 检测短信/二次身份验证（排除初始“扫码登录”页签）
    const extraInputs = [...document.querySelectorAll('input')].filter(el => {
        if (!isVisible(el)) return false;
        if (el.id === 'usernameId' || el.id === 'passwordId') return false;
        const ph = (el.placeholder || '').trim();
        return /验证码|短信|动态码|校验码/.test(ph);
    });
    if (extraInputs.length > 0) {
        const ph = (extraInputs[0].placeholder || '').trim();
        return { errorText: '', needManualVerify: true, verifyDetail: `出现验证码输入框(${ph})` };
    }

    const smsBtn = [...document.querySelectorAll('button, a, span, div')].find(el => {
        if (!isVisible(el) || el.children.length > 0) return false;
        const txt = (el.innerText || '').trim();
        return /^(?:获取|发送|重新获取|重新发送)(?:短信)?验证码$/.test(txt);
    });
    if (smsBtn) {
        return {
            errorText: '',
            needManualVerify: true,
            verifyDetail: `页面要求短信验证(${(smsBtn.innerText || '').trim()})`,
        };
    }

    const dialogs = [...document.querySelectorAll('[role="dialog"], [class*="Modal"], [class*="modal"], [class*="Dialog"], [class*="dialog"]')]
        .filter(isVisible);
    const verifyRe = /短信验证|手机验证码|输入验证码|登录保护|身份验证|安全校验|新设备登录|扫码验证/;
    for (const dlg of dialogs) {
        const txt = (dlg.innerText || '').trim();
        if (verifyRe.test(txt)) {
            return {
                errorText: '',
                needManualVerify: true,
                verifyDetail: txt.replace(/\s+/g, ' ').slice(0, 120),
            };
        }
    }

    // 3. 检测 Toast / Message / Error 容器中的服务端拒绝提示
    const errorRe = /(?:账号|用户名|手机号|密码).*(?:错误|不正确|不存在|为空|无效|不一致)|(?:请输入|请填写)(?:账号|手机号|密码)|(?:冻结|禁用|锁定|封禁|限制登录|尝试次数过多|操作过于频繁|登录失败|系统异常|网络异常)/;
    const alertEls = [...document.querySelectorAll(
        '[role="alert"], [class*="error"], [class*="Error"], [class*="toast"], [class*="Toast"], [class*="Message"], [class*="message"]'
    )].filter(isVisible);
    for (const el of alertEls) {
        const txt = (el.innerText || '').trim();
        if (txt.length >= 2 && txt.length <= 160 && errorRe.test(txt)) {
            return { errorText: txt.replace(/\s+/g, ' '), needManualVerify: false, verifyDetail: '' };
        }
    }

    return { errorText: '', needManualVerify: false, verifyDetail: '' };
})()"""


class PddLoginManager:
    """负责拼多多商家后台登录态探测与账号密码自动登录。"""

    def __init__(
        self,
        captcha_handler: CaptchaHandler | None = None,
        *,
        debug: bool = False,
        form_timeout: float = 15.0,
        login_timeout: float = 30.0,
        screenshot_dir: Path | None = None,
    ) -> None:
        self._captcha = captcha_handler or CaptchaHandler(debug=debug)
        self._debug = debug
        self._form_timeout = max(2.0, float(form_timeout))
        self._login_timeout = max(5.0, float(login_timeout))
        self._screenshot_dir = screenshot_dir or Path("screenshots")

    async def ensure_shop_logged_in(
        self,
        client: EgoBridgeClient,
        space_name: str,
        shop: ShopConfig,
        *,
        page_label: str = "p1",
        force: bool = False,
        check_url: str = PDD_HOME_URL,
    ) -> LoginResult:
        """检查目标店铺是否已登录；若未登录（或 force=True），则执行账号密码自动登录。"""
        started = time.perf_counter()
        target_url = PDD_LOGIN_URL if force else check_url
        await client.goto(
            space_name,
            target_url,
            page=page_label,
            options={"waitUntil": "domcontentloaded", "timeout": 30000},
        )
        # 给前端路由/SSO 跳转留出短暂稳定时间，避免在重定向完成前误判
        await asyncio.sleep(1.0)
        current_url = await client.url(space_name, page=page_label)
        if not force and is_authenticated_pdd_url(current_url):
            return LoginResult(
                logged_in=True,
                already_logged_in=True,
                final_url=current_url,
                elapsed_sec=round(time.perf_counter() - started, 2),
            )
        return await self.login(
            client,
            space_name,
            shop,
            page_label=page_label,
            force=force,
        )

    async def login(
        self,
        client: EgoBridgeClient,
        space_name: str,
        shop: ShopConfig,
        *,
        page_label: str = "p1",
        force: bool = False,
    ) -> LoginResult:
        """在指定页面上使用 config/shops.yaml 中的账号密码完成拼多多商家后台登录。"""
        started = time.perf_counter()
        current_url = await client.url(space_name, page=page_label)
        if not force and is_authenticated_pdd_url(current_url):
            return LoginResult(
                logged_in=True,
                already_logged_in=True,
                final_url=current_url,
                elapsed_sec=round(time.perf_counter() - started, 2),
            )

        if not shop.has_login_credentials:
            raise PddLoginFailedError(
                f"店铺 {shop.shop_name}({shop.shop_id}) 未配置登录账号或密码，"
                "请在 config/shops.yaml 中填写 username 和 password"
            )

        if not is_login_url(current_url):
            await client.goto(
                space_name,
                PDD_LOGIN_URL,
                page=page_label,
                options={"waitUntil": "domcontentloaded", "timeout": 30000},
            )

        logger.info("[{}] 开始执行拼多多商家后台账号密码登录...", shop.shop_name)

        # 1. 等待登录表单或页签渲染就绪（若 Cookie 有效自动跳走则直接判定已登录）
        form_state = await self._wait_for_login_page_ready(client, space_name, page_label)
        if form_state.get("alreadyLoggedIn"):
            final_url = str(form_state.get("url") or "")
            logger.info("[{}] 检测到登录页已自动跳转回商家后台，无需重复登录", shop.shop_name)
            return LoginResult(
                logged_in=True,
                already_logged_in=True,
                final_url=final_url,
                elapsed_sec=round(time.perf_counter() - started, 2),
            )

        # 清理登录页上的客服浮标或活动宣传弹窗（严格保护登录卡片、验证码与二次验证弹窗）
        await dismiss_non_captcha_overlays(
            client,
            space_name,
            page_label=page_label,
            shop_name=shop.shop_name,
            debug=self._debug,
            target_selectors=(
                "#usernameId",
                "#passwordId",
                '[data-tracking-click-viewid="password_log"]',
            ),
            target_button_texts=("登录",),
        )

        # 2. 若当前停留在「扫码登录」，切换至「账号登录」页签
        if not (form_state.get("usernameVisible") and form_state.get("passwordVisible")):
            await self._switch_to_account_tab(client, space_name, shop, page_label)

        # 3. 填写账号与密码（走隔离 DOM/CDP fill，不触碰系统剪贴板，且日志绝不打印密码）
        await self._fill_credentials(client, space_name, shop, page_label)

        # 4. 点击「登录」按钮
        await self._click_login_button(client, space_name, shop, page_label)

        # 5. 轮询等待登录成功跳转、自动过验证码，或快速识别报错/二次验证
        captcha_solved = 0
        deadline = time.monotonic() + self._login_timeout
        while time.monotonic() < deadline:
            cur_url = await client.url(space_name, page=page_label)
            if is_authenticated_pdd_url(cur_url):
                await asyncio.sleep(0.5)
                confirm_url = await client.url(space_name, page=page_label)
                if is_authenticated_pdd_url(confirm_url):
                    # 登录后自动清理首页可能立即弹出的公告弹窗、新手引导或悬浮挂件
                    await dismiss_non_captcha_overlays(
                        client,
                        space_name,
                        page_label=page_label,
                        shop_name=shop.shop_name,
                        debug=self._debug,
                        target_button_texts=(),
                    )
                    elapsed = round(time.perf_counter() - started, 2)
                    logger.info(
                        "[{}] 拼多多商家后台自动登录成功 (captcha_solved={}, elapsed={}s)",
                        shop.shop_name,
                        captcha_solved,
                        elapsed,
                    )
                    return LoginResult(
                        logged_in=True,
                        already_logged_in=False,
                        final_url=confirm_url,
                        captcha_solved=captcha_solved,
                        elapsed_sec=elapsed,
                    )

            solved = await self._captcha.handle_if_present(
                client,
                space_name,
                page_label,
                f"{shop.shop_id}_login",
                shop_name=shop.shop_name,
            )
            if solved:
                captcha_solved += 1
                # 验证码通过后延长等待窗口，给服务端登录校验与跳转留足时间
                deadline = max(deadline, time.monotonic() + 12.0)
                await asyncio.sleep(1.0)
                continue

            post_state = await client.evaluate(
                space_name, _INSPECT_POST_SUBMIT_JS, page=page_label
            )
            if isinstance(post_state, dict):
                if post_state.get("needManualVerify"):
                    detail = str(post_state.get("verifyDetail") or "触发二次验证")
                    await self._save_failure_shot(client, space_name, page_label, f"{shop.shop_id}_login_2fa")
                    raise PddLoginFailedError(
                        f"店铺 {shop.shop_name}({shop.shop_id}) 登录触发二次验证（需人工介入）: {detail}"
                    )
                error_text = str(post_state.get("errorText") or "").strip()
                if error_text:
                    raise PddLoginFailedError(
                        f"店铺 {shop.shop_name}({shop.shop_id}) 账号密码登录失败: {error_text}"
                    )

            await asyncio.sleep(0.4)

        final_url = await client.url(space_name, page=page_label)
        await self._save_failure_shot(client, space_name, page_label, f"{shop.shop_id}_login_timeout")
        raise PddLoginFailedError(
            f"店铺 {shop.shop_name}({shop.shop_id}) 自动登录超时未离开登录页 (url={final_url})"
        )

    async def _wait_for_login_page_ready(
        self, client: EgoBridgeClient, space_name: str, page_label: str
    ) -> dict[str, Any]:
        deadline = time.monotonic() + self._form_timeout
        while time.monotonic() < deadline:
            cur_url = await client.url(space_name, page=page_label)
            if is_authenticated_pdd_url(cur_url):
                return {"alreadyLoggedIn": True, "url": cur_url}

            state = await client.evaluate(space_name, _DETECT_LOGIN_FORM_JS, page=page_label)
            if isinstance(state, dict) and (
                (state.get("usernameVisible") and state.get("passwordVisible"))
                or state.get("hasAccountTab")
            ):
                return state
            await asyncio.sleep(0.3)

        raise PddLoginFailedError("拼多多登录页加载超时：未找到「账号登录」页签或账号密码输入框")

    async def _switch_to_account_tab(
        self,
        client: EgoBridgeClient,
        space_name: str,
        shop: ShopConfig,
        page_label: str,
    ) -> None:
        try:
            await client.click(space_name, ACCOUNT_TAB_SELECTOR, page=page_label)
        except Exception as exc:
            logger.debug("[{}] 主选择器点击「账号登录」失败，回退 DOM 点击: {}", shop.shop_name, exc)
            clicked = await client.evaluate(space_name, _CLICK_ACCOUNT_TAB_JS, page=page_label)
            if not clicked:
                raise PddLoginFailedError(
                    f"店铺 {shop.shop_name}({shop.shop_id}) 登录页未找到「账号登录」切换页签"
                ) from exc

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            state = await client.evaluate(space_name, _DETECT_LOGIN_FORM_JS, page=page_label)
            if isinstance(state, dict) and state.get("usernameVisible") and state.get("passwordVisible"):
                return
            await asyncio.sleep(0.2)

        await self._save_failure_shot(client, space_name, page_label, f"{shop.shop_id}_login_tab")
        raise PddLoginFailedError(
            f"店铺 {shop.shop_name}({shop.shop_id}) 切换「账号登录」后未出现账号密码输入框"
        )

    async def _fill_credentials(
        self,
        client: EgoBridgeClient,
        space_name: str,
        shop: ShopConfig,
        page_label: str,
    ) -> None:
        expected_user_js = json.dumps(shop.username)
        expected_pass_len = len(shop.password)
        for attempt in range(2):
            await client.fill(
                space_name,
                USERNAME_INPUT_SELECTOR,
                shop.username,
                page=page_label,
                options={"clearFirst": True},
            )
            await client.fill(
                space_name,
                PASSWORD_INPUT_SELECTOR,
                shop.password,
                page=page_label,
                options={"clearFirst": True},
            )
            # 仅校验用户名一致与密码长度一致，不在 JS 返回值或日志中回传密码明文
            check = await client.evaluate(
                space_name,
                f"""(() => {{
                    const u = document.querySelector('#usernameId');
                    const p = document.querySelector('#passwordId');
                    return {{
                        usernameOk: Boolean(u && u.value === {expected_user_js}),
                        passwordOk: Boolean(p && p.value.length === {expected_pass_len}),
                    }};
                }})()""",
                page=page_label,
            )
            if isinstance(check, dict) and check.get("usernameOk") and check.get("passwordOk"):
                return
            if attempt == 0:
                await asyncio.sleep(0.25)

        raise PddLoginFailedError(
            f"店铺 {shop.shop_name}({shop.shop_id}) 账号或密码输入框填充校验失败"
        )

    async def _click_login_button(
        self,
        client: EgoBridgeClient,
        space_name: str,
        shop: ShopConfig,
        page_label: str,
    ) -> None:
        try:
            await client.click(space_name, LOGIN_BUTTON_SELECTOR, page=page_label)
            return
        except Exception as exc:
            logger.debug("[{}] 主选择器点击「登录」按钮失败，回退 DOM 点击: {}", shop.shop_name, exc)

        clicked = await client.evaluate(space_name, _CLICK_LOGIN_BUTTON_JS, page=page_label)
        if not clicked:
            raise PddLoginFailedError(
                f"店铺 {shop.shop_name}({shop.shop_id}) 未找到可点击的「登录」按钮"
            )

    async def _save_failure_shot(
        self, client: EgoBridgeClient, space_name: str, page_label: str, tag: str
    ) -> None:
        try:
            self._screenshot_dir.mkdir(parents=True, exist_ok=True)
            safe_tag = "".join(c if c.isalnum() or c in "-_" else "_" for c in tag)
            path = self._screenshot_dir / f"login_{safe_tag}_{int(time.time())}.png"
            await client.screenshot(space_name, path, page=page_label)
            logger.warning("已保存登录异常截图: {}", path)
        except Exception as exc:
            logger.debug("保存登录异常截图失败（忽略）: {}", exc)
