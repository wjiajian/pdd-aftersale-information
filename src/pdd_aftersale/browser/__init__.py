"""ego-browser 常驻 Bridge 客户端与滑块验证码模块。"""

from .client import EgoBridgeClient, EgoBridgeError
from .slider import SliderSolver, TrackPoint

__all__ = ["EgoBridgeClient", "EgoBridgeError", "SliderSolver", "TrackPoint"]
