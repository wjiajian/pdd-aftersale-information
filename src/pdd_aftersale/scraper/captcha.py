"""基础滑块验证码检测与自动过检处理（基于 ddddocr + ego-browser 后台鼠标事件）。"""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path
from typing import Any

import httpx
from loguru import logger

from pdd_aftersale.browser import EgoBridgeClient, SliderSolver


class CaptchaFailedError(RuntimeError):
    """滑块验证码连续多次尝试仍未能通过。"""


_DETECT_SLIDER_JS = r"""(() => {
    const keywords = ['请向右滑块完成拼图', '向右滑动', '拖动滑块', '完成拼图', '安全验证', '人机验证'];
    const isVisible = (el) => {
        if (!el) return false;
        const style = window.getComputedStyle(el);
        if (style.display === 'none' || style.visibility === 'hidden' || Number(style.opacity) === 0) {
            return false;
        }
        const r = el.getBoundingClientRect();
        return r.width > 5 && r.height > 5;
    };

    const extractMedia = (el) => {
        if (!el || !isVisible(el)) return null;
        const r = el.getBoundingClientRect();
        let src = null;
        if (el.tagName === 'IMG') {
            src = el.currentSrc || el.src || null;
        } else if (el.tagName === 'CANVAS') {
            try { src = el.toDataURL('image/png'); } catch { src = null; }
        }
        if (!src) return null;
        return { tag: el.tagName, src, width: r.width, height: r.height, x: r.x, y: r.y, area: r.width * r.height };
    };

    // 1. 优先精准匹配拼多多官方滑块组件 (.captcha-wrapper__slider)
    const pddBox = document.querySelector('.captcha-wrapper__slider, .captcha-wrapper');
    if (pddBox && isVisible(pddBox)) {
        const bgEl = pddBox.querySelector('img.slider-img-bg');
        const sliderEl = pddBox.querySelector('img.slider-item');
        const handleEl = pddBox.querySelector('#slide-button, .slide-button');
        const refreshEl = pddBox.querySelector('.captcha-refresh img, .captcha-refresh');
        const bg = extractMedia(bgEl);
        const sliderImg = extractMedia(sliderEl);
        const handleRect = handleEl && isVisible(handleEl) ? handleEl.getBoundingClientRect().toJSON() : null;
        const refreshRect = refreshEl && isVisible(refreshEl) ? refreshEl.getBoundingClientRect().toJSON() : null;
        return {
            present: true,
            kind: 'pdd_slider',
            bg,
            sliderImg,
            handleRect,
            refreshRect,
            boxText: (pddBox.innerText || '').slice(0, 200)
        };
    }

    // 2. 通用滑块验证码容器兜底
    const containers = [...document.querySelectorAll(
        '[class*="captcha"], [class*="Captcha"], [class*="verify"], [class*="Verify"], [class*="slider"], [class*="Slider"], [role="dialog"]'
    )].filter(el => {
        if (!isVisible(el)) return false;
        const txt = (el.innerText || '').trim();
        const imgs = el.querySelectorAll('img, canvas');
        return imgs.length >= 2 || keywords.some(k => txt.includes(k));
    });

    if (containers.length === 0) {
        return { present: false };
    }

    containers.sort((a, b) => {
        const ra = a.getBoundingClientRect();
        const rb = b.getBoundingClientRect();
        return (ra.width * ra.height) - (rb.width * rb.height);
    });
    const box = containers[0];

    const mediaNodes = [...box.querySelectorAll('img, canvas')]
        .map(extractMedia)
        .filter(m => m && m.width >= 20 && m.height >= 20);

    mediaNodes.sort((a, b) => b.area - a.area);
    const bg = mediaNodes[0] || null;
    const sliderImg = mediaNodes.find(m => m !== bg && m.width < (bg ? bg.width * 0.6 : 999)) || mediaNodes[1] || null;

    const handleCandidates = [...box.querySelectorAll(
        '#slide-button, .slide-button, [class*="slider-btn"], [class*="slide-btn"], [class*="handle"], [class*="thumb"], [class*="drag"], button, div'
    )].filter(el => {
        if (!isVisible(el)) return false;
        const r = el.getBoundingClientRect();
        const cls = String(el.className || '').toLowerCase();
        return r.width >= 24 && r.width <= 80 && r.height >= 24 && r.height <= 80 && (
            el.id === 'slide-button' || cls.includes('slider') || cls.includes('slide') || cls.includes('drag') || cls.includes('handle') || cls.includes('btn')
        );
    });
    handleCandidates.sort((a, b) => a.getBoundingClientRect().x - b.getBoundingClientRect().x);
    const handleEl = handleCandidates[0] || null;
    const handleRect = handleEl ? handleEl.getBoundingClientRect().toJSON() : null;

    const refreshEl = [...box.querySelectorAll('.captcha-refresh img, [class*="refresh"], [title*="刷新"], [aria-label*="刷新"]')].find(isVisible);
    const refreshRect = refreshEl ? refreshEl.getBoundingClientRect().toJSON() : null;

    return {
        present: true,
        kind: 'generic',
        bg,
        sliderImg,
        handleRect,
        refreshRect,
        boxText: (box.innerText || '').slice(0, 200)
    };
})()"""


class CaptchaHandler:
    """在指定 Space/Page 上自动检测并求解基础滑块验证码。"""

    def __init__(
        self,
        solver: SliderSolver | None = None,
        max_attempts: int = 5,
        screenshot_dir: Path | None = None,
    ) -> None:
        self._solver = solver or SliderSolver()
        self._max_attempts = max_attempts
        self._screenshot_dir = screenshot_dir or Path("screenshots")

    async def _load_image_bytes(
        self,
        client: EgoBridgeClient,
        space_name: str,
        page_label: str,
        src: str,
    ) -> bytes:
        if src.startswith("data:"):
            _, b64 = src.split(",", 1)
            return base64.b64decode(b64)
        async with httpx.AsyncClient(timeout=15.0) as http:
            resp = await http.get(src)
            if resp.status_code == 200 and resp.content:
                return resp.content
        # 兜底：通过页面内 fetch 读取（继承页面 Cookie/Referer）
        data_url = await client.evaluate(
            space_name,
            f"""(async () => {{
                const res = await fetch({src!r});
                const buf = await res.arrayBuffer();
                let binary = '';
                const bytes = new Uint8Array(buf);
                for (let i = 0; i < bytes.length; i++) binary += String.fromCharCode(bytes[i]);
                return btoa(binary);
            }})()""",
            page=page_label,
        )
        return base64.b64decode(data_url)

    async def handle_if_present(
        self,
        client: EgoBridgeClient,
        space_name: str,
        page_label: str,
        context_tag: str = "",
    ) -> bool:
        """检测并尝试解决滑块验证码。

        Returns:
            True 表示检测到验证码且已成功通过；False 表示当前无验证码。
        Raises:
            CaptchaFailedError: 检测到验证码但超过最大重试次数仍未通过。
        """
        info: dict[str, Any] = await client.evaluate(space_name, _DETECT_SLIDER_JS, page=page_label)
        if not info or not info.get("present"):
            return False

        logger.warning("[{}] 检测到滑块验证弹窗，开始自动识别处理...", context_tag or space_name)

        for attempt in range(1, self._max_attempts + 1):
            bg = info.get("bg")
            slider_img = info.get("sliderImg")
            handle_rect = info.get("handleRect")

            if not (bg and slider_img and handle_rect):
                await self._save_failure_shot(client, space_name, page_label, f"{context_tag}_unrecognized")
                raise CaptchaFailedError(
                    f"检测到验证码弹窗但无法定位滑块元素（可能已升级为非滑块验证）: {info.get('boxText', '')}"
                )

            bg_bytes = await self._load_image_bytes(client, space_name, page_label, bg["src"])
            slider_bytes = await self._load_image_bytes(client, space_name, page_label, slider_img["src"])

            # 计算缺口距离（优先使用 Canny 边缘匹配 simple_target=False，抗拼多多双缺口与阴影干扰）
            offset_css = self._solver.match_offset(
                slider_bytes=slider_bytes,
                background_bytes=bg_bytes,
                rendered_bg_width=float(bg["width"]),
                simple_target=(attempt == 4),
            )
            # 扣除滑块图相对背景图左侧的初始偏移（若有）
            initial_left_delta = max(0.0, float(slider_img["x"]) - float(bg["x"]))
            distance_x = max(5.0, offset_css - initial_left_delta)

            start_x = float(handle_rect["x"]) + float(handle_rect["width"]) / 2.0
            start_y = float(handle_rect["y"]) + float(handle_rect["height"]) / 2.0
            track = self._solver.build_human_track(start_x, start_y, distance_x)

            logger.info(
                "[{}] 滑块尝试 {}/{}: offset_css={:.1f}, distance_x={:.1f}, track_points={}",
                context_tag or space_name,
                attempt,
                self._max_attempts,
                offset_css,
                distance_x,
                len(track),
            )
            await client.drag_slider(
                space=space_name,
                page=page_label,
                start_x=start_x,
                start_y=start_y,
                track_points=[pt.to_dict() for pt in track],
            )
            await asyncio.sleep(1.5)

            info = await client.evaluate(space_name, _DETECT_SLIDER_JS, page=page_label)
            if not info or not info.get("present"):
                logger.info("[{}] 滑块验证通过（第 {} 次尝试）", context_tag or space_name, attempt)
                return True

            # 若有刷新按钮则点一下换新图再试
            refresh_rect = info.get("refreshRect")
            if refresh_rect and attempt < self._max_attempts:
                rx = float(refresh_rect["x"]) + float(refresh_rect["width"]) / 2.0
                ry = float(refresh_rect["y"]) + float(refresh_rect["height"]) / 2.0
                await client.call(
                    "cdp",
                    {
                        "space": space_name,
                        "page": page_label,
                        "method": "Input.dispatchMouseEvent",
                        "params": {"type": "mousePressed", "x": rx, "y": ry, "button": "left", "clickCount": 1},
                    },
                )
                await client.call(
                    "cdp",
                    {
                        "space": space_name,
                        "page": page_label,
                        "method": "Input.dispatchMouseEvent",
                        "params": {"type": "mouseReleased", "x": rx, "y": ry, "button": "left", "clickCount": 1},
                    },
                )
                await asyncio.sleep(1.2)
                info = await client.evaluate(space_name, _DETECT_SLIDER_JS, page=page_label)

        await self._save_failure_shot(client, space_name, page_label, f"{context_tag}_failed")
        raise CaptchaFailedError(f"滑块验证码连续 {self._max_attempts} 次尝试均未通过")

    async def _save_failure_shot(
        self,
        client: EgoBridgeClient,
        space_name: str,
        page_label: str,
        tag: str,
    ) -> None:
        try:
            self._screenshot_dir.mkdir(parents=True, exist_ok=True)
            safe_tag = "".join(c if c.isalnum() or c in "-_" else "_" for c in tag) or "captcha"
            shot_path = self._screenshot_dir / f"{safe_tag}.png"
            await client.screenshot(space_name, shot_path, page=page_label)
            logger.warning("已留存验证码失败截图: {}", shot_path)
        except Exception as exc:
            logger.debug("留存验证码截图失败: {}", exc)
