"""拼多多登录模块、配置凭据脱敏、自动重登集成与 CLI login 子命令离线单元测试。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import pdd_aftersale.cli as cli_mod
import pdd_aftersale.scraper.login as login_mod
import pdd_aftersale.scraper.pdd_pages as pages_mod
from pdd_aftersale.config import ShopConfig, load_shops_config
from pdd_aftersale.scraper.captcha import CaptchaFailedError
from pdd_aftersale.scraper.login import (
    ACCOUNT_TAB_SELECTOR,
    LOGIN_BUTTON_SELECTOR,
    PASSWORD_INPUT_SELECTOR,
    PDD_HOME_URL,
    PDD_LOGIN_URL,
    USERNAME_INPUT_SELECTOR,
    LoginResult,
    PddLoginFailedError,
    PddLoginManager,
    ShopLoginExpiredError,
    is_authenticated_pdd_url,
    is_login_url,
)
from pdd_aftersale.scraper.pdd_pages import ORDER_LIST_URL, PddShopScraper


def test_shop_config_credentials_normalization_and_repr_redaction(tmp_path: Path) -> None:
    empty_shop = ShopConfig(shop_id="1001", shop_name="测试店", profile_id="Profile 2")
    assert empty_shop.username == ""
    assert empty_shop.password == ""
    assert empty_shop.has_login_credentials is False

    blank_pwd = ShopConfig(
        shop_id="1001", shop_name="测试店", profile_id="Profile 2", username="13800138000", password="   "
    )
    assert blank_pwd.has_login_credentials is False

    # YAML 中未加引号的纯数字手机号/密码应能自动规范化为字符串，且 repr 不得暴露密码
    yaml_file = tmp_path / "shops.yaml"
    yaml_file.write_text(
        """
shops:
  - shop_id: "663599807"
    shop_name: "官方店"
    profile_id: "Profile 2"
    username: 13800138000
    password: "SuperSecretPassword!99"
    enabled: true
""",
        encoding="utf-8",
    )
    shops = load_shops_config(yaml_file)
    assert len(shops) == 1
    shop = shops[0]
    assert shop.username == "13800138000"
    assert shop.password == "SuperSecretPassword!99"
    assert shop.has_login_credentials is True
    assert "SuperSecretPassword!99" not in repr(shop)


def test_login_url_helpers() -> None:
    assert is_login_url("https://mms.pinduoduo.com/login") is True
    assert is_login_url("https://mms.pinduoduo.com/login/?redirectUrl=%2Forders%2Flist") is True
    assert is_login_url("https://passport.pinduoduo.com/auth") is True
    assert is_login_url("https://mms.pinduoduo.com/orders/list?tab=0") is False

    assert is_authenticated_pdd_url("https://mms.pinduoduo.com/home") is True
    assert is_authenticated_pdd_url("https://mms.pinduoduo.com/orders/list?tab=0") is True
    assert is_authenticated_pdd_url("https://mms.pinduoduo.com/login/") is False
    assert is_authenticated_pdd_url("about:blank") is False
    assert is_authenticated_pdd_url("") is False


class _StubCaptchaHandler:
    def __init__(self, responses: list[bool | Exception] | None = None) -> None:
        self._responses = list(responses or [])
        self.calls: list[str] = []

    async def handle_if_present(
        self, client: Any, space_name: str, page_label: str, context_tag: str = "", *, shop_name: str = ""
    ) -> bool:
        self.calls.append(context_tag)
        if not self._responses:
            return False
        nxt = self._responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


class _FakeLoginClient:
    """模拟 ego-browser Bridge 的登录页状态机。"""

    def __init__(
        self,
        *,
        initial_url: str = "https://mms.pinduoduo.com/login/",
        start_on_qr_tab: bool = True,
        post_submit_urls: list[str] | None = None,
        post_submit_state: dict[str, Any] | None = None,
        redirect_on_home_to_login: bool = False,
    ) -> None:
        self.current_url = initial_url
        self.on_account_tab = not start_on_qr_tab
        self.post_submit_urls = list(post_submit_urls or [])
        self.post_submit_state = post_submit_state or {
            "errorText": "",
            "needManualVerify": False,
            "verifyDetail": "",
        }
        self.redirect_on_home_to_login = redirect_on_home_to_login
        self.submitted = False
        self.filled: dict[str, str] = {}
        self.clicked: list[str] = []
        self.goto_urls: list[str] = []
        self.screenshots: list[str] = []

    async def goto(self, space: str, url: str, page: str = "p1", options: dict[str, Any] | None = None) -> dict:
        self.goto_urls.append(url)
        if url == PDD_HOME_URL and self.redirect_on_home_to_login:
            self.current_url = "https://mms.pinduoduo.com/login/?redirectUrl=%2Fhome"
        else:
            self.current_url = url
        return {"url": self.current_url}

    async def url(self, space: str, page: str = "p1") -> str:
        if self.submitted and self.post_submit_urls:
            self.current_url = self.post_submit_urls.pop(0)
        return self.current_url

    async def click(self, space: str, selector: str, page: str = "p1", options: dict[str, Any] | None = None) -> dict:
        self.clicked.append(selector)
        if selector == ACCOUNT_TAB_SELECTOR:
            self.on_account_tab = True
        elif selector == LOGIN_BUTTON_SELECTOR:
            self.submitted = True
        return {"ok": True}

    async def fill(
        self, space: str, selector: str, value: str, page: str = "p1", options: dict[str, Any] | None = None
    ) -> dict:
        self.filled[selector] = value
        return {"ok": True}

    async def evaluate(self, space: str, expression: str, arg: Any = None, page: str = "p1") -> Any:
        if "usernameVisible" in expression:
            return {
                "usernameVisible": self.on_account_tab,
                "passwordVisible": self.on_account_tab,
                "hasAccountTab": True,
                "hasLoginButton": self.on_account_tab,
            }
        if "usernameOk" in expression:
            return {
                "usernameOk": bool(self.filled.get(USERNAME_INPUT_SELECTOR)),
                "passwordOk": bool(self.filled.get(PASSWORD_INPUT_SELECTOR)),
            }
        if "info-error-text" in expression:
            return self.post_submit_state
        return None

    async def screenshot(self, space: str, path: str | Path, page: str = "p1") -> str:
        self.screenshots.append(str(path))
        return str(path)


@pytest.mark.asyncio
async def test_login_manager_full_flow_with_tab_switch_and_captcha(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def fake_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(login_mod.asyncio, "sleep", fake_sleep)

    shop = ShopConfig(
        shop_id="663599807",
        shop_name="官方店",
        profile_id="Profile 2",
        username="shop_user",
        password="secret_pwd_123",
    )
    client = _FakeLoginClient(
        initial_url="https://mms.pinduoduo.com/login/",
        start_on_qr_tab=True,
        post_submit_urls=[
            "https://mms.pinduoduo.com/login/",  # 第一次轮询弹出验证码
            "https://mms.pinduoduo.com/home/",  # 验证码通过后跳转首页
            "https://mms.pinduoduo.com/home/",  # 二次确认已登录
        ],
    )
    captcha = _StubCaptchaHandler(responses=[True, False])
    manager = PddLoginManager(captcha_handler=captcha, screenshot_dir=tmp_path)  # type: ignore[arg-type]

    res = await manager.login(client, "space-1", shop)  # type: ignore[arg-type]
    assert res.logged_in is True
    assert res.already_logged_in is False
    assert res.final_url == "https://mms.pinduoduo.com/home/"
    assert res.captcha_solved == 1
    assert client.clicked == [ACCOUNT_TAB_SELECTOR, LOGIN_BUTTON_SELECTOR]
    assert client.filled == {
        USERNAME_INPUT_SELECTOR: "shop_user",
        PASSWORD_INPUT_SELECTOR: "secret_pwd_123",
    }


@pytest.mark.asyncio
async def test_login_manager_fails_fast_on_missing_creds_error_and_2fa(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def fake_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(login_mod.asyncio, "sleep", fake_sleep)

    # 1. 未配置账号密码直接报错
    no_cred_shop = ShopConfig(shop_id="1", shop_name="无凭据店", profile_id="Profile 2")
    client0 = _FakeLoginClient()
    manager = PddLoginManager(captcha_handler=_StubCaptchaHandler(), screenshot_dir=tmp_path)  # type: ignore[arg-type]
    with pytest.raises(PddLoginFailedError, match="未配置登录账号或密码"):
        await manager.login(client0, "space-0", no_cred_shop)  # type: ignore[arg-type]
    assert client0.clicked == []

    # 2. 服务端返回密码错误 -> 快速失败且异常信息不含明文密码
    shop = ShopConfig(
        shop_id="2",
        shop_name="错误密码店",
        profile_id="Profile 3",
        username="u1",
        password="TOP_SECRET_PASSWORD",
    )
    client1 = _FakeLoginClient(
        start_on_qr_tab=False,
        post_submit_state={
            "errorText": "账号或密码错误",
            "needManualVerify": False,
            "verifyDetail": "",
        },
    )
    with pytest.raises(PddLoginFailedError, match="账号或密码错误") as exc_info:
        await manager.login(client1, "space-1", shop)  # type: ignore[arg-type]
    assert "TOP_SECRET_PASSWORD" not in str(exc_info.value)

    # 3. 触发短信/二次验证 -> 明确提示人工介入并留存截图
    client2 = _FakeLoginClient(
        start_on_qr_tab=False,
        post_submit_state={
            "errorText": "",
            "needManualVerify": True,
            "verifyDetail": "页面要求短信验证(获取验证码)",
        },
    )
    with pytest.raises(PddLoginFailedError, match="二次验证"):
        await manager.login(client2, "space-2", shop)  # type: ignore[arg-type]
    assert len(client2.screenshots) == 1

    # 4. 验证码连续失败 -> 原样抛出 CaptchaFailedError 供 runner 独立告警
    client3 = _FakeLoginClient(start_on_qr_tab=False)
    manager_cap_fail = PddLoginManager(
        captcha_handler=_StubCaptchaHandler(responses=[CaptchaFailedError("slider failed")]),  # type: ignore[arg-type]
        screenshot_dir=tmp_path,
    )
    with pytest.raises(CaptchaFailedError, match="slider failed"):
        await manager_cap_fail.login(client3, "space-3", shop)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_ensure_shop_logged_in_skips_when_already_authenticated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(login_mod.asyncio, "sleep", fake_sleep)

    shop = ShopConfig(
        shop_id="663599807",
        shop_name="官方店",
        profile_id="Profile 2",
        username="u",
        password="p",
    )
    client = _FakeLoginClient(initial_url=PDD_HOME_URL, redirect_on_home_to_login=False)
    manager = PddLoginManager(captcha_handler=_StubCaptchaHandler())  # type: ignore[arg-type]

    res = await manager.ensure_shop_logged_in(client, "space-1", shop)  # type: ignore[arg-type]
    assert res.logged_in is True
    assert res.already_logged_in is True
    assert client.goto_urls == [PDD_HOME_URL]
    assert client.clicked == []


@pytest.mark.asyncio
async def test_scraper_auto_login_on_open_and_midrun_401(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(pages_mod.asyncio, "sleep", fake_sleep)

    full_next_data = {
        "props": {
            "pageProps": {
                "mmsNodeData": {
                    "aftersaleDetail": {
                        "id": 24613264432898,
                        "orderSn": "261212-614025193800282",
                        "goodsName": "KK树儿童帽子",
                        "questionRemarks": "尺码偏小",
                        "images": [],
                        "afterSalesFlows": [],
                    },
                    "aftersaleImages": {},
                }
            }
        }
    }
    ok_ssr_html = (
        '<html><script id="__NEXT_DATA__" type="application/json">'
        f"{json.dumps(full_next_data, ensure_ascii=False)}"
        "</script></html>"
    )

    class _StubLoginManager:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, bool]] = []

        async def login(
            self,
            client: Any,
            space_name: str,
            shop: ShopConfig,
            *,
            page_label: str = "p1",
            force: bool = False,
        ) -> LoginResult:
            self.calls.append((space_name, page_label, force))
            client.logged_in = True
            client.current_url = PDD_HOME_URL
            return LoginResult(logged_in=True, already_logged_in=False, final_url=PDD_HOME_URL)

    class _SessionExpiryClient:
        def __init__(self) -> None:
            self.logged_in = False
            self.current_url = "about:blank"
            self.fetch_calls = 0

        async def ensure_space(self, name: str, profile_id: str | None = None, minimize: bool = False) -> dict:
            return {"name": name}

        async def deny_permissions(self, space: str, origin: str = "") -> list:
            return []

        async def call(self, method: str, params: dict[str, Any] | None = None) -> Any:
            if method == "tabs":
                return [{"label": "p1"}]
            return {}

        async def goto(self, space: str, url: str, page: str = "p1", options: dict[str, Any] | None = None) -> dict:
            if not self.logged_in and url == ORDER_LIST_URL:
                self.current_url = "https://mms.pinduoduo.com/login/?redirectUrl=%2Forders%2Flist"
            else:
                self.current_url = url
            return {"url": self.current_url}

        async def url(self, space: str, page: str = "p1") -> str:
            return self.current_url

        async def evaluate(self, space: str, expression: str, arg: Any = None, page: str = "p1") -> Any:
            if "请输入完整订单编号" in expression:
                return True
            if "clearedCount" in expression:
                return {"clearedCount": 0, "cleared": []}
            return None

        async def minimize_window(self, space: str, page: str = "p1") -> dict:
            return {"minimized": True}

        async def page_fetch(self, space: str, path: str, options: dict[str, Any] | None = None, page: str = "p1") -> dict:
            self.fetch_calls += 1
            if self.fetch_calls == 1:
                self.logged_in = False
                return {"status": 401, "url": "https://mms.pinduoduo.com/login/", "body": ""}
            return {"status": 200, "url": f"https://mms.pinduoduo.com{path}", "body": ok_ssr_html}

        async def finish_space(self, name: str, keep: list[str] | None = None) -> dict:
            return {"finished": True}

    shop = ShopConfig(
        shop_id="663599807",
        shop_name="官方店",
        profile_id="Profile 2",
        username="u1",
        password="p1",
    )
    client = _SessionExpiryClient()
    login_mgr = _StubLoginManager()
    scraper = PddShopScraper(
        client=client,  # type: ignore[arg-type]
        shop=shop,
        captcha_handler=_StubCaptchaHandler(),  # type: ignore[arg-type]
        enable_watchdog=False,
        login_manager=login_mgr,  # type: ignore[arg-type]
        max_relogin_attempts=2,
    )

    # 1. open() 遇登录页自动登录并回到订单页
    await scraper.open()
    assert len(login_mgr.calls) == 1
    assert login_mgr.calls[0] == (shop.space_name, "p1", True)
    assert client.current_url == ORDER_LIST_URL

    # 2. 中途 fetch_aftersale_detail 收到 401 时触发第 2 次自动重登并重试成功
    detail = await scraper.fetch_aftersale_detail("24613264432898", "261212-614025193800282")
    assert detail.aftersale_information == "尺码偏小"
    assert len(login_mgr.calls) == 2
    assert client.fetch_calls == 2

    # 3. 达到 max_relogin_attempts 上限后再失效直接抛 ShopLoginExpiredError，避免死循环
    client.current_url = "https://mms.pinduoduo.com/login/"
    with pytest.raises(ShopLoginExpiredError, match="上限"):
        await scraper._ensure_logged_in("p1", allow_relogin=True)

    await scraper.close()


@pytest.mark.asyncio
async def test_scraper_without_credentials_raises_login_expired() -> None:
    shop = ShopConfig(shop_id="663599807", shop_name="无密码店", profile_id="Profile 2")

    class _ExpiredClient:
        async def url(self, space: str, page: str = "p1") -> str:
            return "https://mms.pinduoduo.com/login/"

    scraper = PddShopScraper(
        client=_ExpiredClient(),  # type: ignore[arg-type]
        shop=shop,
        captcha_handler=_StubCaptchaHandler(),  # type: ignore[arg-type]
        enable_watchdog=False,
    )
    with pytest.raises(ShopLoginExpiredError, match="登录已失效"):
        await scraper._ensure_logged_in("p1", allow_relogin=True)


def test_cli_login_subcommand_args_and_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    async def fake_cmd_login(settings: Any, **kwargs: Any) -> int:
        captured.update(kwargs)
        return 0

    monkeypatch.setattr(cli_mod, "_setup_logging", lambda settings, debug=False: None)
    monkeypatch.setattr(cli_mod, "_cmd_login", fake_cmd_login)

    rc = cli_mod.main(["login", "--shop-id", "663599807", "--force", "--debug"])
    assert rc == 0
    assert captured == {
        "shop_ids": ["663599807"],
        "force": True,
        "debug": True,
    }
