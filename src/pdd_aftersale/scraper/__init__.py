"""拼多多售后与订单抓取业务模块。"""

from .captcha import CaptchaFailedError, CaptchaHandler
from .login import (
    PDD_HOME_URL,
    PDD_LOGIN_URL,
    LoginResult,
    PddLoginFailedError,
    PddLoginManager,
    ShopLoginExpiredError,
    is_authenticated_pdd_url,
    is_login_url,
)
from .overlays import (
    OverlayDismissReport,
    build_dismiss_overlays_js,
    dismiss_non_captcha_overlays,
)
from .pdd_pages import (
    AftersaleDetailResult,
    OrderProductResult,
    PageElementCheckError,
    PddShopScraper,
    SilentRateLimitError,
)
from .runner import BatchRunReport, ShopRunStats, run_daily_batch

__all__ = [
    "AftersaleDetailResult",
    "BatchRunReport",
    "CaptchaFailedError",
    "CaptchaHandler",
    "LoginResult",
    "OrderProductResult",
    "OverlayDismissReport",
    "PDD_HOME_URL",
    "PDD_LOGIN_URL",
    "PageElementCheckError",
    "PddLoginFailedError",
    "PddLoginManager",
    "PddShopScraper",
    "ShopLoginExpiredError",
    "SilentRateLimitError",
    "build_dismiss_overlays_js",
    "dismiss_non_captcha_overlays",
    "is_authenticated_pdd_url",
    "is_login_url",
    "run_daily_batch",
]
