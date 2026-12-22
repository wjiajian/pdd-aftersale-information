"""滑块缺口识别（OpenCV Alpha 轮廓+Y条带多线索匹配 / ddddocr 兜底）与拟人化拖动轨迹生成。"""

from __future__ import annotations

import io
import math
import random
from dataclasses import asdict, dataclass

import cv2
import ddddocr
import numpy as np
from PIL import Image


@dataclass(frozen=True)
class TrackPoint:
    """单个鼠标轨迹点（CSS 像素绝对坐标 + 步间停顿毫秒）。"""

    x: float
    y: float
    delay_ms: int

    def to_dict(self) -> dict[str, float | int]:
        return asdict(self)


def _alpha_content_bbox(alpha: Image.Image, threshold: int = 24) -> tuple[int, int, int, int] | None:
    """对 Alpha 通道按阈值二值化后求内容外接框，防止 1~10 的微弱边缘透明噪点破坏裁剪。"""
    mask = alpha.point(lambda p: 255 if p > threshold else 0)
    bbox = mask.getbbox()
    if bbox is not None:
        return bbox
    return alpha.getbbox()


def _normalize_score_map(score: np.ndarray) -> np.ndarray:
    """将二维响应图线性归一化到 [0, 1]，用于多线索融合。"""
    arr = np.asarray(score, dtype=np.float32)
    min_v = float(arr.min())
    max_v = float(arr.max())
    if not math.isfinite(min_v) or not math.isfinite(max_v) or max_v - min_v < 1e-6:
        return np.zeros_like(arr, dtype=np.float32)
    return (arr - min_v) / (max_v - min_v)


class SliderSolver:
    """封装滑块缺口匹配、精确 Y 条带抗干扰裁剪、CSS 缩放换算与拟人化轨迹计算。"""

    def __init__(self) -> None:
        self._ocr = ddddocr.DdddOcr(det=False, ocr=False, show_ad=False)

    def match_offset(
        self,
        slider_bytes: bytes,
        background_bytes: bytes,
        rendered_bg_width: float | None = None,
        simple_target: bool = False,
        *,
        rendered_bg_height: float | None = None,
        rendered_slider_width: float | None = None,
        rendered_slider_height: float | None = None,
        slider_x_offset_css: float | None = None,
        slider_y_offset_css: float | None = None,
        strategy: str = "auto",
    ) -> float:
        """计算滑块需要向右拖动的水平距离（支持同 Y 轴条带裁剪、透明轮廓匹配与左侧禁区过滤）。

        Args:
            slider_bytes: 滑块图片原始字节。
            background_bytes: 背景图片原始字节。
            rendered_bg_width: 背景图在页面中的 CSS 渲染宽度（传入后返回 CSS 像素偏移）。
            simple_target: 兼容旧参数；为 True 且 strategy=="auto" 时强制走模板匹配。
            rendered_bg_height: 背景图在页面中的 CSS 渲染高度。
            rendered_slider_width: 滑块图在页面中的 CSS 渲染宽度（用于自动校正自然分辨率缩放比）。
            rendered_slider_height: 滑块图在页面中的 CSS 渲染高度（用于小图滑块定位精确 Y 条带）。
            slider_x_offset_css: 滑块相对背景左边缘的初始 CSS 水平偏移。
            slider_y_offset_css: 滑块相对背景顶边缘的初始 CSS 垂直偏移。
            strategy: 匹配策略，"auto" | "contour" | "canny" | "template"。
        """
        resolved_strategy = "template" if (simple_target and strategy == "auto") else strategy

        with Image.open(io.BytesIO(background_bytes)) as bg_img:
            bg_rgb = bg_img.convert("RGB")
            natural_bg_w, natural_bg_h = bg_rgb.size

        with Image.open(io.BytesIO(slider_bytes)) as slider_opened:
            slider_raw = slider_opened.copy()

        # 若滑块图与背景图的自然分辨率/CSS 缩放比例不一致，先将滑块图对齐到背景图的自然像素坐标系
        if (
            rendered_bg_width
            and rendered_bg_width > 0
            and rendered_slider_width
            and rendered_slider_width > 0
            and slider_raw.width > 0
        ):
            bg_px_per_css_x = natural_bg_w / float(rendered_bg_width)
            expected_slider_w = max(8, int(round(float(rendered_slider_width) * bg_px_per_css_x)))
            if rendered_bg_height and rendered_bg_height > 0 and rendered_slider_height and rendered_slider_height > 0:
                bg_px_per_css_y = natural_bg_h / float(rendered_bg_height)
                expected_slider_h = max(8, int(round(float(rendered_slider_height) * bg_px_per_css_y)))
            else:
                expected_slider_h = max(
                    8, int(round(slider_raw.height * (expected_slider_w / float(slider_raw.width))))
                )
            if abs(slider_raw.width - expected_slider_w) > 2 or abs(slider_raw.height - expected_slider_h) > 2:
                slider_raw = slider_raw.resize(
                    (expected_slider_w, expected_slider_h), Image.Resampling.LANCZOS
                )

        has_alpha = "A" in slider_raw.getbands()
        crop_left = 0
        crop_top = 0
        slider_crop = slider_raw
        alpha_mask: np.ndarray | None = None
        is_vertical_strip = False

        if has_alpha:
            alpha_channel = slider_raw.getchannel("A")
            bbox = _alpha_content_bbox(alpha_channel, threshold=24)
            if bbox is not None:
                left, top, right, bottom = bbox
                is_vertical_strip = slider_raw.height >= natural_bg_h * 0.8 and (
                    (bottom - top) < slider_raw.height * 0.75
                )
                # 无论整高竖条还是带透明边距的小滑块，只要存在有效透明边距都裁紧到实体轮廓框
                if is_vertical_strip or left > 0 or top > 0 or right < slider_raw.width or bottom < slider_raw.height:
                    crop_left = left
                    crop_top = top
                    slider_crop = slider_raw.crop(bbox)
            crop_alpha = np.array(slider_crop.getchannel("A"), dtype=np.uint8)
            binary_mask = (crop_alpha > 24).astype(np.uint8) * 255
            opaque_ratio = float(np.count_nonzero(binary_mask)) / float(binary_mask.size or 1)
            # 存在明确透明边界（非全不透明矩形）才视为有效拼图轮廓掩码
            if 0.08 < opaque_ratio < 0.96:
                alpha_mask = binary_mask

        matched_slider_w, matched_slider_h = slider_crop.size

        # 确定与滑块同高度的精确 Y 轴裁剪带，物理排除异高度假缺口干扰
        band_y1 = 0
        band_y2 = natural_bg_h
        if is_vertical_strip:
            scale_y = natural_bg_h / float(slider_raw.height or natural_bg_h)
            y1 = max(0, int(round(crop_top * scale_y)) - 5)
            y2 = min(natural_bg_h, int(round((crop_top + matched_slider_h) * scale_y)) + 5)
            if y2 - y1 >= matched_slider_h:
                band_y1, band_y2 = y1, y2
        elif (
            slider_y_offset_css is not None
            and rendered_bg_height
            and rendered_bg_height > 0
            and rendered_slider_height
            and rendered_slider_height > 0
        ):
            bg_px_per_css_y = natural_bg_h / float(rendered_bg_height)
            dom_top_nat = float(slider_y_offset_css) * bg_px_per_css_y + crop_top
            dom_bottom_nat = dom_top_nat + matched_slider_h
            y1 = max(0, int(math.floor(dom_top_nat)) - 6)
            y2 = min(natural_bg_h, int(math.ceil(dom_bottom_nat)) + 6)
            if y2 - y1 >= matched_slider_h:
                band_y1, band_y2 = y1, y2

        # 计算水平搜索左边界（排除滑块初始占位区，杜绝 offset=11px 这类最左侧误匹配）
        initial_left_nat = 0
        if slider_x_offset_css is not None and rendered_bg_width and rendered_bg_width > 0:
            initial_left_nat = max(
                0, int(round(float(slider_x_offset_css) * (natural_bg_w / float(rendered_bg_width))))
            )
        min_search_x = 0
        if (
            slider_x_offset_css is not None
            or is_vertical_strip
            or alpha_mask is not None
        ):
            candidate_min_x = initial_left_nat + crop_left + int(round(matched_slider_w * 0.55))
            # 确保右侧至少保留完整滑块宽度 + 8px 搜索余量
            if candidate_min_x + matched_slider_w + 8 < natural_bg_w:
                min_search_x = max(0, candidate_min_x)

        bg_roi = bg_rgb.crop((min_search_x, band_y1, natural_bg_w, band_y2))

        raw_left_x: float | None = None
        if (
            resolved_strategy in ("auto", "contour")
            and alpha_mask is not None
            and bg_roi.width >= matched_slider_w
            and bg_roi.height >= matched_slider_h
        ):
            matched_x_in_roi = self._match_alpha_contour(
                slider_crop=slider_crop,
                alpha_mask=alpha_mask,
                bg_roi=bg_roi,
            )
            if matched_x_in_roi is not None:
                raw_left_x = float(min_search_x + matched_x_in_roi)

        if raw_left_x is None:
            s_buf = io.BytesIO()
            slider_crop.save(s_buf, format="PNG")
            b_buf = io.BytesIO()
            bg_roi.save(b_buf, format="PNG")
            result = self._ocr.slide_match(
                s_buf.getvalue(),
                b_buf.getvalue(),
                simple_target=(resolved_strategy == "template" or simple_target),
            )
            target = result["target"]
            # 兼容 ddddocr 1.6.x（返回中心点 [cx, cy]）与旧版（返回边界框 [x1, y1, x2, y2]）
            if len(target) == 2:
                x_in_roi = float(target[0] - matched_slider_w // 2)
            else:
                x_in_roi = float(target[0])
            raw_left_x = float(min_search_x) + max(0.0, x_in_roi)

        # 扣除竖条/透明留白滑块图左侧自带的透明偏移
        delta_natural = max(0.0, raw_left_x - crop_left)
        if rendered_bg_width is None or natural_bg_w <= 0:
            return delta_natural

        return delta_natural * (rendered_bg_width / float(natural_bg_w))

    @staticmethod
    def _match_alpha_contour(
        slider_crop: Image.Image,
        alpha_mask: np.ndarray,
        bg_roi: Image.Image,
    ) -> float | None:
        """基于拼图 Alpha 轮廓环梯度匹配 + 内部边缘 + 缺口暗度对比的多线索定位。

        拼多多等双缺口滑块的真缺口具有以下稳定特征：
        1. 缺口边缘与滑块 Alpha 外轮廓完全一致（忽略拼图内部自然风景纹理的杂波）；
        2. 真缺口内部叠加半透明暗色遮罩，相对紧邻外圈存在稳定的亮度落差。
        """
        bg_np = np.array(bg_roi.convert("RGB"), dtype=np.uint8)
        bg_gray = cv2.cvtColor(bg_np, cv2.COLOR_RGB2GRAY)

        slider_rgb = np.array(slider_crop.convert("RGB"), dtype=np.uint8)
        slider_gray = cv2.cvtColor(slider_rgb, cv2.COLOR_RGB2GRAY)

        # 1. 轮廓环梯度相关性（主信号）：先四周补 2px 透明边再提取 3px 轮廓环，确保贴边的平直拼图边也不丢失
        kernel_3 = np.ones((3, 3), np.uint8)
        padded_mask = cv2.copyMakeBorder(alpha_mask, 2, 2, 2, 2, cv2.BORDER_CONSTANT, value=0)
        contour_ring = cv2.morphologyEx(padded_mask, cv2.MORPH_GRADIENT, kernel_3)[2:-2, 2:-2]
        contour_tpl = cv2.GaussianBlur(contour_ring.astype(np.float32), (3, 3), 0)

        gx = cv2.Sobel(bg_gray, cv2.CV_32F, 1, 0, ksize=3)
        gy = cv2.Sobel(bg_gray, cv2.CV_32F, 0, 1, ksize=3)
        bg_grad = cv2.magnitude(gx, gy)
        # 温和截断超强反光边缘，避免单个高亮物体主导相关系数
        p95 = float(np.percentile(bg_grad, 95))
        if p95 > 1.0:
            bg_grad = np.clip(bg_grad, 0.0, p95 * 1.5)
        bg_grad = cv2.GaussianBlur(bg_grad, (3, 3), 0)

        res_contour = cv2.matchTemplate(bg_grad, contour_tpl, cv2.TM_CCOEFF_NORMED)

        # 2. Canny 边缘相关性（辅助信号）：将滑块透明区涂零后比对边缘
        masked_slider = slider_gray.copy()
        masked_slider[alpha_mask == 0] = 0
        slider_edges = cv2.Canny(masked_slider, 50, 150).astype(np.float32)
        bg_edges = cv2.GaussianBlur(cv2.Canny(bg_gray, 50, 150).astype(np.float32), (3, 3), 0)
        res_edges = cv2.matchTemplate(bg_edges, slider_edges, cv2.TM_CCOEFF_NORMED)

        # 3. 缺口暗度对比（轻量决胜信号）：外圈亮度 - 内部亮度，真缺口暗罩得分显著高于普通亮背景
        outer_ring = cv2.subtract(
            cv2.dilate(padded_mask, np.ones((5, 5), np.uint8)), padded_mask
        )[2:-2, 2:-2]
        inner_core = cv2.erode(padded_mask, kernel_3)[2:-2, 2:-2]
        inner_cnt = int(np.count_nonzero(inner_core))
        outer_cnt = int(np.count_nonzero(outer_ring))
        if inner_cnt > 16 and outer_cnt > 16:
            contrast_tpl = np.zeros_like(alpha_mask, dtype=np.float32)
            contrast_tpl[outer_ring > 0] = 1.0 / float(outer_cnt)
            contrast_tpl[inner_core > 0] = -1.0 / float(inner_cnt)
            res_dark = cv2.matchTemplate(bg_gray.astype(np.float32), contrast_tpl, cv2.TM_CCORR)
            # 仅正向奖励“内暗外亮”的真缺口，不对偏亮干扰块加负惩罚以免反伤暗背景图
            res_dark = np.maximum(res_dark, 0.0)
            fused = (
                0.65 * _normalize_score_map(res_contour)
                + 0.20 * _normalize_score_map(res_edges)
                + 0.15 * _normalize_score_map(res_dark)
            )
        else:
            fused = 0.75 * _normalize_score_map(res_contour) + 0.25 * _normalize_score_map(res_edges)

        if fused.size == 0:
            return None
        _, _, _, max_loc = cv2.minMaxLoc(fused)
        return float(max_loc[0])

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
