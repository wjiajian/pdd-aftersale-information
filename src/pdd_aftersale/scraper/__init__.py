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
    "PDD_HOME_URL",
    "PDD_LOGIN_URL",
    "PageElementCheckError",
    "PddLoginFailedError",
    "PddLoginManager",
    "PddShopScraper",
    "ShopLoginExpiredError",
    "SilentRateLimitError",
    "is_authenticated_pdd_url",
    "is_login_url",
    "run_daily_batch",
]
