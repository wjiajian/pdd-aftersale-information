"""ego-browser 常驻 Bridge 客户端、滑块验证码与多模态点选模块。"""

from .client import EgoBridgeClient, EgoBridgeError
from .slider import SliderSolver, TrackPoint
from .vision import ClickPoint, VisionClickError, VisionClickSolver

__all__ = [
    "EgoBridgeClient",
    "EgoBridgeError",
    "SliderSolver",
    "TrackPoint",
    "ClickPoint",
    "VisionClickError",
    "VisionClickSolver",
]
