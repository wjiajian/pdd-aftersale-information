"""拼多多售后与订单抓取业务模块。"""

from .captcha import CaptchaFailedError, CaptchaHandler
from .pdd_pages import (
    AftersaleDetailResult,
    OrderProductResult,
    PageElementCheckError,
    PddShopScraper,
    ShopLoginExpiredError,
    SilentRateLimitError,
)
from .runner import BatchRunReport, ShopRunStats, run_daily_batch

__all__ = [
    "AftersaleDetailResult",
    "BatchRunReport",
    "CaptchaFailedError",
    "CaptchaHandler",
    "OrderProductResult",
    "PageElementCheckError",
    "PddShopScraper",
    "ShopLoginExpiredError",
    "SilentRateLimitError",
    "run_daily_batch",
]
