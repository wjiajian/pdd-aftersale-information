"""基于 ddddocr 的基础滑块缺口识别与拟人化拖动轨迹生成。"""

from __future__ import annotations

import io
import math
import random
from dataclasses import asdict, dataclass

import ddddocr
from PIL import Image


@dataclass(frozen=True)
class TrackPoint:
    """单个鼠标轨迹点（CSS 像素绝对坐标 + 步间停顿毫秒）。"""

    x: float
    y: float
    delay_ms: int

    def to_dict(self) -> dict[str, float | int]:
        return asdict(self)


class SliderSolver:
    """封装 ddddocr 滑块缺口匹配、CSS 缩放换算与拟人化轨迹计算。"""

    def __init__(self) -> None:
        self._ocr = ddddocr.DdddOcr(det=False, ocr=False, show_ad=False)

    def match_offset(
        self,
        slider_bytes: bytes,
        background_bytes: bytes,
        rendered_bg_width: float | None = None,
        simple_target: bool = False,
    ) -> float:
        """计算滑块需要向右拖动的水平距离（支持透明竖条滑块同水平条带裁剪抗假缺口干扰）。"""
        with Image.open(io.BytesIO(background_bytes)) as bg_img:
            bg_rgb = bg_img.convert("RGB")
            natural_bg_w, natural_bg_h = bg_rgb.size

        with Image.open(io.BytesIO(slider_bytes)) as slider_raw:
            crop_left = 0
            slider_for_match = slider_bytes
            bg_for_match = background_bytes
            matched_slider_w = slider_raw.width

            # 若滑块是与背景等高（或接近等高）的透明 RGBA 竖条，先裁剪透明边距并按同一 Y 轴条带裁剪背景，
            # 物理排除不同高度的假干扰缺口（如拼多多双缺口滑块）。
            if "A" in slider_raw.getbands():
                alpha = slider_raw.getchannel("A")
                bbox = alpha.getbbox()
                if bbox is not None:
                    left, top, right, bottom = bbox
                    is_vertical_strip = slider_raw.height >= natural_bg_h * 0.8 and (
                        (bottom - top) < slider_raw.height * 0.75
                    )
                    if is_vertical_strip:
                        crop_left = left
                        cropped_slider = slider_raw.crop(bbox)
                        matched_slider_w = cropped_slider.width
                        s_buf = io.BytesIO()
                        cropped_slider.save(s_buf, format="PNG")
                        slider_for_match = s_buf.getvalue()

                        # 背景图按同一 Y 轴条带（上下各留 4px 容错）裁剪，直接切掉异高度假缺口
                        y1 = max(0, top - 4)
                        y2 = min(natural_bg_h, bottom + 4)
                        if y2 - y1 >= matched_slider_w * 0.5:
                            cropped_bg = bg_rgb.crop((0, y1, natural_bg_w, y2))
                            b_buf = io.BytesIO()
                            cropped_bg.save(b_buf, format="PNG")
                            bg_for_match = b_buf.getvalue()

        result = self._ocr.slide_match(
            slider_for_match,
            bg_for_match,
            simple_target=simple_target,
        )
        target = result["target"]

        # 兼容 ddddocr 1.6.x（返回中心点 [cx, cy]）与旧版（返回边界框 [x1, y1, x2, y2]）
        if len(target) == 2:
            raw_left_x = float(target[0] - matched_slider_w // 2)
        else:
            raw_left_x = float(target[0])

        # 扣除竖条滑块图左侧自带的透明留白偏移
        delta_natural = max(0.0, raw_left_x - crop_left)
        if rendered_bg_width is None or natural_bg_w <= 0:
            return delta_natural

        return delta_natural * (rendered_bg_width / float(natural_bg_w))

    @staticmethod
    def build_human_track(
        start_x: float,
        start_y: float,
        distance_x: float,
        steps: int | None = None,
    ) -> list[TrackPoint]:
        """生成带加速-减速曲线、微小 Y 轴抖动与轻微过冲回拉的拟人拖动轨迹。"""
        if distance_x <= 0:
            return [TrackPoint(x=round(start_x, 2), y=round(start_y, 2), delay_ms=20)]

        total_steps = steps or max(18, min(42, int(distance_x / 8) + random.randint(8, 14)))
        overshoot = random.uniform(2.0, 6.0) if distance_x > 30 else 0.0
        target_peak = distance_x + overshoot

        points: list[TrackPoint] = []
        y_drift = 0.0

        for idx in range(1, total_steps + 1):
            t = idx / total_steps
            # Ease-out cubic 缓动：前段快、后段慢
            eased = 1.0 - math.pow(1.0 - t, 3)
            cur_x = start_x + target_peak * eased
            y_drift = max(-3.5, min(3.5, y_drift + random.uniform(-0.8, 0.8)))
            cur_y = start_y + y_drift

            # 中段停顿短、收尾略微放慢
            delay = random.randint(8, 16) if t < 0.75 else random.randint(15, 32)
            points.append(TrackPoint(x=round(cur_x, 2), y=round(cur_y, 2), delay_ms=delay))

        # 轻微过冲后回拉到精确位置
        if overshoot > 0:
            back_steps = random.randint(2, 4)
            final_x = start_x + distance_x
            for idx in range(1, back_steps + 1):
                ratio = idx / back_steps
                cur_x = start_x + target_peak - overshoot * ratio
                cur_y = start_y + y_drift * (1.0 - ratio * 0.5)
                points.append(
                    TrackPoint(x=round(cur_x, 2), y=round(cur_y, 2), delay_ms=random.randint(18, 35))
                )
            points.append(TrackPoint(x=round(final_x, 2), y=round(start_y, 2), delay_ms=25))

        return points
