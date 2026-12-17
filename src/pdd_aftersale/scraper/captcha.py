"""验证码检测与自动过检处理（滑块：ddddocr + 拟人轨迹；点选：多模态大模型 + CDP 点击）。"""

from __future__ import annotations

import asyncio
import base64
import random
from pathlib import Path
from typing import Any

import httpx
from loguru import logger

from pdd_aftersale.browser import EgoBridgeClient, SliderSolver, VisionClickError, VisionClickSolver


class CaptchaFailedError(RuntimeError):
    """验证码（滑块或点选）连续多次尝试仍未能通过。"""



# 轻量快速预检：用于后台守卫高频低开销轮询，仅在疑似存在验证码弹窗时再触发完整 DOM 检测
_QUICK_DETECT_CAPTCHA_JS = r"""(() => {
    const pddBox = document.querySelector('.captcha-wrapper__slider, .captcha-wrapper');
    if (pddBox) {
        const st = window.getComputedStyle(pddBox);
        const r = pddBox.getBoundingClientRect();
        if (st.display !== 'none' && st.visibility !== 'hidden' && Number(st.opacity) !== 0 && r.width > 5 && r.height > 5) {
            return true;
        }
    }
    const text = document.body ? (document.body.innerText || '') : '';
    return /请(?:依次|按顺序)?点击|请向右滑块完成拼图|向右滑动|拖动滑块|完成拼图|安全验证|人机验证/.test(text);
})()"""


_DETECT_SLIDER_JS = r"""(() => {
    const keywords = ['请向右滑块完成拼图', '向右滑动', '拖动滑块', '完成拼图', '安全验证', '人机验证'];
    const clickInstructionRe = /请(?:依次|按顺序)?点击/;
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
        const boxText = (pddBox.innerText || '').slice(0, 200);
        // 若 .captcha-wrapper 内实为点选验证码且缺少滑块元素，不抢占点选分支
        if (!(bg && sliderImg && handleRect) && clickInstructionRe.test(boxText)) {
            return { present: false };
        }
        return {
            present: true,
            kind: 'pdd_slider',
            bg,
            sliderImg,
            handleRect,
            refreshRect,
            boxText
        };
    }

    // 2. 通用滑块验证码容器兜底（排除含点选指令的弹窗）
    const containers = [...document.querySelectorAll(
        '[class*="captcha"], [class*="Captcha"], [class*="verify"], [class*="Verify"], [class*="slider"], [class*="Slider"], [role="dialog"]'
    )].filter(el => {
        if (!isVisible(el)) return false;
        const txt = (el.innerText || '').trim();
        if (clickInstructionRe.test(txt)) return false;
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


# 点选类验证码检测：定位「请点击 xxx」题面卡片、题面图片（img/canvas）与刷新按钮
_DETECT_CLICK_JS = r"""(() => {
    const isVisible = (el) => {
        if (!el) return false;
        const style = window.getComputedStyle(el);
        if (style.display === 'none' || style.visibility === 'hidden' || Number(style.opacity) === 0) {
            return false;
        }
        const r = el.getBoundingClientRect();
        return r.width > 5 && r.height > 5;
    };
    const toRect = (el) => {
        const r = el.getBoundingClientRect();
        return { x: r.x, y: r.y, width: r.width, height: r.height };
    };
    const extractMedia = (el) => {
        if (!isVisible(el)) return null;
        let src = null;
        if (el.tagName === 'IMG') {
            if (!el.complete || el.naturalWidth === 0) return null;
            src = el.currentSrc || el.src || null;
        } else if (el.tagName === 'CANVAS') {
            try { src = el.toDataURL('image/png'); } catch { src = null; }
        }
        if (!src) return null;
        const rect = toRect(el);
        return { tag: el.tagName, src, ...rect, area: rect.width * rect.height };
    };

    const prefixRe = /请(?:依次|按顺序)?点击/;
    const fullInstructionRe = /请(?:依次|按顺序)?点击[^\n]{1,60}/;
    const findAncestorCard = (anchorEl) => {
        let el = anchorEl;
        for (let i = 0; i < 10 && el && el !== document.body; i += 1) {
            if (isVisible(el)) {
                const media = [...el.querySelectorAll('img, canvas')]
                    .map(extractMedia)
                    .filter(x => x && x.width >= 80 && x.height >= 60);
                if (media.length > 0) return { card: el, mediaNodes: media };
            }
            el = el.parentElement;
        }
        return null;
    };

    // 单遍遍历可见文本节点：兼容题面跨子标签（如 <div>请点击<span>最小绿色球体</span></div>），
    // 取最短的完整指令匹配并直接复用命中节点向上定位卡片
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    let bestMatch = null;
    let node;
    while ((node = walker.nextNode())) {
        const rawText = (node.nodeValue || '').trim();
        if (!prefixRe.test(rawText)) continue;
        const parent = node.parentElement;
        if (!parent || !isVisible(parent)) continue;

        const stripTail = (s) => s.replace(/[\s：:]+$/g, '');
        const textCandidates = parent.children.length > 0
            ? [
                (parent.innerText || '').trim(),
                parent.parentElement ? (parent.parentElement.innerText || '').trim() : '',
                rawText,
            ]
            : [
                rawText,
                (parent.innerText || '').trim(),
                parent.parentElement ? (parent.parentElement.innerText || '').trim() : '',
            ];
        let extracted = null;
        for (const textCandidate of textCandidates) {
            const m = textCandidate.match(fullInstructionRe);
            if (m) {
                const candidate = m[0].trim();
                const body = stripTail(candidate.replace(prefixRe, ''));
                if (body.length >= 1) {
                    extracted = candidate;
                    break;
                }
            }
        }
        if (!extracted) continue;

        const found = findAncestorCard(parent);
        if (!found) continue;
        if (!bestMatch || extracted.length < bestMatch.instruction.length) {
            bestMatch = { instruction: extracted, card: found.card, mediaNodes: found.mediaNodes };
        }
    }
    if (!bestMatch) return { present: false };

    const { instruction, card, mediaNodes } = bestMatch;
    mediaNodes.sort((a, b) => b.area - a.area);
    const image = mediaNodes[0];

    // 刷新按钮：优先按 class/title/aria-label 识别，否则取卡片内主图左下方的独立小图标（兼容 img/canvas/svg/i/span/button）
    const refreshExplicit = [...card.querySelectorAll(
        '[class*="refresh"], [title*="刷新"], [aria-label*="刷新"], [class*="Reload"], [class*="reload"]'
    )].find(isVisible);
    let refresh = refreshExplicit ? toRect(refreshExplicit) : null;
    if (!refresh) {
        const others = [...card.querySelectorAll('img, canvas, svg, button, a, i, span')]
            .filter(el => isVisible(el))
            .map(el => ({ el, rect: toRect(el) }))
            .filter(o => {
                const area = o.rect.width * o.rect.height;
                return (
                    o.rect.width >= 10 &&
                    o.rect.width <= 48 &&
                    o.rect.height >= 10 &&
                    o.rect.height <= 48 &&
                    area >= 64 &&
                    area < image.area * 0.15 &&
                    o.rect.y >= image.y + image.height * 0.75 &&
                    o.rect.x <= image.x + image.width * 0.5
                );
            })
            .sort((a, b) => a.rect.x - b.rect.x);
        if (others.length > 0) refresh = others[0].rect;
    }

    return {
        present: true,
        kind: 'click',
        instruction,
        multiClick: /请(?:依次|按顺序)点击/.test(instruction),
        image: { tag: image.tag, src: image.src, x: image.x, y: image.y, width: image.width, height: image.height },
        refreshRect: refresh,
        boxText: (card.innerText || '').slice(0, 200),
    };
})()"""


class CaptchaHandler:
    """在指定 Space/Page 上自动检测并求解验证码（滑块 / 点选）。"""

    def __init__(
        self,
        solver: SliderSolver | None = None,
        max_attempts: int = 5,
        screenshot_dir: Path | None = None,
        settings: Any | None = None,
        click_solver: VisionClickSolver | None = None,
        debug: bool | None = None,
    ) -> None:
        self._solver = solver or SliderSolver()
        self._max_attempts = max_attempts
        self._screenshot_dir = screenshot_dir or Path("screenshots")
        self._settings = settings
        self._click_solver = click_solver
        self._debug = bool(getattr(settings, "debug", False)) if debug is None else bool(debug)
        # 需要时才构造 VLM 求解器，避免未配置 VLM 的环境额外加载配置
        self._click_solver_ready = False

    def _log_detail_info(self, message: str, *args: Any) -> None:
        if self._debug:
            logger.info(message, *args)
        else:
            logger.debug(message, *args)

    def _log_detail_warning(self, message: str, *args: Any) -> None:
        if self._debug:
            logger.warning(message, *args)
        else:
            logger.debug(message, *args)

    def _log_handoff_to_click(
        self, click_info: dict[str, Any], fallback_tag: str, trace: dict[str, Any] | None
    ) -> None:
        display_tag = str((trace or {}).get("display_tag") or fallback_tag)
        instruction = str(click_info.get("instruction") or "").strip()
        extra = f" (题面={instruction})" if instruction else ""
        logger.warning("[{}] 滑块升级为点选验证码，转交点选求解{}", display_tag, extra)

    def _get_click_solver(self) -> VisionClickSolver:
        if self._click_solver is None and not self._click_solver_ready:
            self._click_solver = VisionClickSolver(self._settings)
            self._click_solver_ready = True
        if self._click_solver is None:
            raise CaptchaFailedError("点选类验证码求解器初始化失败")
        return self._click_solver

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
        try:
            async with httpx.AsyncClient(timeout=15.0) as http:
                resp = await http.get(src)
                if resp.status_code == 200 and resp.content:
                    return resp.content
        except httpx.HTTPError as exc:
            logger.debug("直接下载验证码图片失败，回退页面内 fetch: {}", exc)
        # 兜底：通过页面内 fetch 读取（继承页面 Cookie/Referer）
        data_url = await client.evaluate(
            space_name,
            f"""(async () => {{
                const res = await fetch({src!r});
                if (!res.ok) throw new Error('HTTP ' + res.status);
                const buf = await res.arrayBuffer();
                let binary = '';
                const bytes = new Uint8Array(buf);
                for (let i = 0; i < bytes.length; i++) binary += String.fromCharCode(bytes[i]);
                return btoa(binary);
            }})()""",
            page=page_label,
        )
        return base64.b64decode(data_url)

    @staticmethod
    def _extract_data_url_mime(src: str) -> str | None:
        if not src.startswith("data:"):
            return None
        header = src.split(",", 1)[0][5:]
        mime = header.split(";", 1)[0].strip().lower()
        return mime if mime.startswith("image/") else None

    async def quick_has_captcha(
        self,
        client: EgoBridgeClient,
        space_name: str,
        page_label: str,
    ) -> bool:
        """轻量级预检当前页面是否疑似存在验证码弹窗，供后台守卫低开销轮询使用。"""
        result = await client.evaluate(space_name, _QUICK_DETECT_CAPTCHA_JS, page=page_label)
        return bool(result)

    async def handle_if_present(
        self,
        client: EgoBridgeClient,
        space_name: str,
        page_label: str,
        context_tag: str = "",
        *,
        shop_name: str = "",
    ) -> bool:
        """检测并尝试解决验证码（优先精准匹配点选，其次滑块，兼容二者切换）。

        Returns:
            True 表示检测到验证码且已成功通过；False 表示当前无验证码。
        Raises:
            CaptchaFailedError: 检测到验证码但超过最大重试次数仍未通过。
        """
        # 优先检测特征更明确的点选弹窗，避免被滑块通用容器选择器（.captcha-wrapper / 安全验证）抢占
        click_info: dict[str, Any] = await client.evaluate(
            space_name, _DETECT_CLICK_JS, page=page_label
        )
        is_click = bool(click_info and click_info.get("present"))
        slider_info: dict[str, Any] | None = None
        if not is_click:
            slider_info = await client.evaluate(
                space_name, _DETECT_SLIDER_JS, page=page_label
            )
            if not slider_info or not slider_info.get("present"):
                return False

        trace: dict[str, Any] = {"kinds": [], "attempts": 0, "instruction": "", "display_tag": shop_name or context_tag or space_name}
        display_tag = trace["display_tag"]
        if not self._debug:
            if is_click:
                first_instruction = str(click_info.get("instruction") or "").strip()
                extra = f" (题面={first_instruction})" if first_instruction else ""
                logger.warning("[{}] 遇到点选验证码，开始自动处理{}", display_tag, extra)
            else:
                logger.warning("[{}] 遇到滑块验证码，开始自动处理...", display_tag)
        if is_click:
            return await self._solve_click(
                client, space_name, page_label, click_info, context_tag, trace=trace
            )
        assert slider_info is not None
        return await self._solve_slider(
            client, space_name, page_label, slider_info, context_tag, trace=trace
        )

    async def _solve_slider(
        self,
        client: EgoBridgeClient,
        space_name: str,
        page_label: str,
        info: dict[str, Any],
        context_tag: str,
        *,
        allow_handoff: bool = True,
        trace: dict[str, Any] | None = None,
    ) -> bool:
        if trace is not None and "滑块" not in trace["kinds"]:
            trace["kinds"].append("滑块")
        self._log_detail_warning("[{}] 检测到滑块验证弹窗，开始自动识别处理...", context_tag or space_name)

        for attempt in range(1, self._max_attempts + 1):
            bg = info.get("bg")
            slider_img = info.get("sliderImg")
            handle_rect = info.get("handleRect")

            if not (bg and slider_img and handle_rect):
                # 兜底：若该弹窗实为点选验证码，自动转交点选分支而非直接判无法识别
                if allow_handoff:
                    click_info: dict[str, Any] = await client.evaluate(
                        space_name, _DETECT_CLICK_JS, page=page_label
                    )
                    if click_info and click_info.get("present"):
                        return await self._solve_click(
                            client,
                            space_name,
                            page_label,
                            click_info,
                            context_tag,
                            allow_handoff=False,
                            trace=trace,
                        )
                await self._save_failure_shot(client, space_name, page_label, f"{context_tag}_unrecognized")
                raise CaptchaFailedError(
                    f"检测到验证码弹窗但无法定位滑块元素（可能已升级为非滑块验证）: {info.get('boxText', '')}"
                )

            if trace is not None:
                trace["attempts"] += 1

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

            self._log_detail_info(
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

            # 拖动后先检查是否已切换为点选验证码，再检查滑块是否残留，避免被旧容器抢占
            click_after: dict[str, Any] = await client.evaluate(
                space_name, _DETECT_CLICK_JS, page=page_label
            )
            if click_after and click_after.get("present"):
                if allow_handoff:
                    self._log_handoff_to_click(click_after, context_tag or space_name, trace)
                    return await self._solve_click(
                        client,
                        space_name,
                        page_label,
                        click_after,
                        context_tag,
                        allow_handoff=False,
                        trace=trace,
                    )
                await self._save_failure_shot(client, space_name, page_label, f"{context_tag}_escalated_click")
                raise CaptchaFailedError("滑块验证后再次升级为点选验证码，未能通过")

            info = await client.evaluate(space_name, _DETECT_SLIDER_JS, page=page_label)
            if not info or not info.get("present"):
                # 滑块消失后短暂轮询（最长约 3.9s），防止延迟加载的二级点选验证码被漏检误判通过
                for wait_sec in (0.6, 0.8, 1.0):
                    await asyncio.sleep(wait_sec)
                    click_after = await client.evaluate(
                        space_name, _DETECT_CLICK_JS, page=page_label
                    )
                    if click_after and click_after.get("present"):
                        if allow_handoff:
                            self._log_handoff_to_click(click_after, context_tag or space_name, trace)
                            return await self._solve_click(
                                client,
                                space_name,
                                page_label,
                                click_after,
                                context_tag,
                                allow_handoff=False,
                                trace=trace,
                            )
                        await self._save_failure_shot(
                            client, space_name, page_label, f"{context_tag}_escalated_click"
                        )
                        raise CaptchaFailedError("滑块验证后再次升级为点选验证码，未能通过")
                    recheck_slider = await client.evaluate(
                        space_name, _DETECT_SLIDER_JS, page=page_label
                    )
                    if recheck_slider and recheck_slider.get("present"):
                        info = recheck_slider
                        break
                if not info or not info.get("present"):
                    self._log_detail_info(
                        "[{}] 滑块验证通过（第 {} 次尝试）", context_tag or space_name, attempt
                    )
                    return True

            # 若有刷新按钮则点一下换新图再试
            refresh_rect = info.get("refreshRect")
            if refresh_rect and attempt < self._max_attempts:
                rx = float(refresh_rect["x"]) + float(refresh_rect["width"]) / 2.0
                ry = float(refresh_rect["y"]) + float(refresh_rect["height"]) / 2.0
                await self._click_xy(client, space_name, page_label, rx, ry)
                await asyncio.sleep(1.2)
                info = await client.evaluate(space_name, _DETECT_SLIDER_JS, page=page_label)

        await self._save_failure_shot(client, space_name, page_label, f"{context_tag}_failed")
        raise CaptchaFailedError(f"滑块验证码连续 {self._max_attempts} 次尝试均未通过")

    async def _solve_click(
        self,
        client: EgoBridgeClient,
        space_name: str,
        page_label: str,
        info: dict[str, Any],
        context_tag: str,
        *,
        allow_handoff: bool = True,
        trace: dict[str, Any] | None = None,
    ) -> bool:
        """处理点选类验证码：题面图片 -> VLM 归一化坐标 -> CDP 真实鼠标点击 -> 复检。"""
        if trace is not None and "点选" not in trace["kinds"]:
            trace["kinds"].append("点选")
        tag = context_tag or space_name
        solver = self._get_click_solver()
        if not solver.is_configured:
            await self._save_failure_shot(client, space_name, page_label, f"{tag}_click_no_vlm")
            raise CaptchaFailedError(
                "检测到点选类验证码，但未配置多模态大模型（请设置 VLM_API_KEY / VLM_BASE_URL / VLM_MODEL）"
            )

        for attempt in range(1, self._max_attempts + 1):
            instruction = str(info.get("instruction") or "").strip()
            if trace is not None and instruction:
                trace["instruction"] = instruction
            image = info.get("image") or {}
            if not (instruction and image.get("src")):
                await self._save_failure_shot(client, space_name, page_label, f"{tag}_unrecognized")
                raise CaptchaFailedError(
                    f"检测到点选类验证码但无法定位题面: {info.get('boxText', '')}"
                )
            if info.get("multiClick"):
                await self._save_failure_shot(client, space_name, page_label, f"{tag}_click_multiclick")
                raise CaptchaFailedError(f"检测到多目标依次点选验证码，暂不支持自动求解: {instruction}")

            if trace is not None:
                trace["attempts"] += 1
            self._log_detail_warning(
                "[{}] 点选验证码尝试 {}/{}: {}", tag, attempt, self._max_attempts, instruction
            )
            point = None
            src = str(image["src"])
            try:
                image_bytes = await self._load_image_bytes(client, space_name, page_label, src)
                mime = self._extract_data_url_mime(src)
                point = await solver.solve(image_bytes, instruction, mime=mime)
            except VisionClickError as exc:
                self._log_detail_warning("[{}] VLM 点选求解失败: {}", tag, exc)
                if not getattr(exc, "retryable", True):
                    await self._save_failure_shot(client, space_name, page_label, f"{tag}_click_vlm_fatal")
                    raise CaptchaFailedError(f"VLM 不可重试错误，终止点选尝试: {exc}") from exc
            except Exception as exc:
                self._log_detail_warning("[{}] 题面图片读取或求解异常: {}", tag, exc)

            if point is not None:
                # VLM 推理期间窗口可能被还原/最大化，点击前重读实时坐标框避免点偏
                live_info: dict[str, Any] = await client.evaluate(
                    space_name, _DETECT_CLICK_JS, page=page_label
                )
                if not live_info or not live_info.get("present"):
                    slider_after = await client.evaluate(
                        space_name, _DETECT_SLIDER_JS, page=page_label
                    )
                    if not (slider_after and slider_after.get("present")):
                        self._log_detail_info("[{}] 点选验证码在推理期间已消失（第 {} 次尝试）", tag, attempt)
                        return True
                    info = {}
                else:
                    live_instruction = str(live_info.get("instruction") or "").strip()
                    live_image = live_info.get("image") or {}
                    if live_instruction and live_instruction != instruction:
                        self._log_detail_warning(
                            "[{}] 点选题面已变化 ({} -> {})，改用新题面重算",
                            tag,
                            instruction,
                            live_instruction,
                        )
                        info = live_info
                        continue
                    if live_image.get("width") and live_image.get("height"):
                        image = live_image

                    rect_x, rect_y = float(image["x"]), float(image["y"])
                    rect_w, rect_h = float(image["width"]), float(image["height"])
                    # 收窄随机抖动（上限 ±1px / ±0.4%），防止将小目标（如最小球体）抖出边界
                    jitter_x = min(1.0, rect_w * 0.004)
                    jitter_y = min(1.0, rect_h * 0.004)
                    click_x = rect_x + point.x_ratio * rect_w + random.uniform(-jitter_x, jitter_x)
                    click_y = rect_y + point.y_ratio * rect_h + random.uniform(-jitter_y, jitter_y)
                    click_x = min(max(click_x, rect_x + 2), rect_x + rect_w - 2)
                    click_y = min(max(click_y, rect_y + 2), rect_y + rect_h - 2)
                    self._log_detail_info(
                        "[{}] 点选落点 (x={:.1f}, y={:.1f}) ratio=({:.3f}, {:.3f}) 理由={}",
                        tag,
                        click_x,
                        click_y,
                        point.x_ratio,
                        point.y_ratio,
                        point.reason,
                    )
                    await self._click_xy(client, space_name, page_label, click_x, click_y)
                    await asyncio.sleep(1.8)

            info = await client.evaluate(space_name, _DETECT_CLICK_JS, page=page_label)
            if not info or not info.get("present"):
                # 复检是否切换为滑块验证码，防止误判通过
                slider_after: dict[str, Any] = await client.evaluate(
                    space_name, _DETECT_SLIDER_JS, page=page_label
                )
                if slider_after and slider_after.get("present"):
                    if allow_handoff:
                        self._log_detail_warning("[{}] 点选后切换为滑块验证码，转交滑块求解...", tag)
                        return await self._solve_slider(
                            client,
                            space_name,
                            page_label,
                            slider_after,
                            context_tag,
                            allow_handoff=False,
                            trace=trace,
                        )
                    await self._save_failure_shot(client, space_name, page_label, f"{tag}_switched_slider")
                    raise CaptchaFailedError("点选验证后切换为滑块验证码，未能通过")
                self._log_detail_info("[{}] 点选验证码通过（第 {} 次尝试）", tag, attempt)
                return True

            # 未通过：点刷新按钮换新题再试
            refresh = info.get("refreshRect")
            if refresh and attempt < self._max_attempts:
                rx = float(refresh["x"]) + float(refresh["width"]) / 2.0
                ry = float(refresh["y"]) + float(refresh["height"]) / 2.0
                await self._click_xy(client, space_name, page_label, rx, ry)
                # 刷新后轮询等待新题面图片加载完成，避免因加载中短暂缺失图片而误判为「已通过」
                refreshed: dict[str, Any] = {}
                for wait_sec in (1.3, 0.8, 0.8):
                    await asyncio.sleep(wait_sec)
                    refreshed = await client.evaluate(space_name, _DETECT_CLICK_JS, page=page_label)
                    if refreshed and refreshed.get("present"):
                        break
                if refreshed and refreshed.get("present"):
                    info = refreshed
                    continue
                slider_after = await client.evaluate(space_name, _DETECT_SLIDER_JS, page=page_label)
                if slider_after and slider_after.get("present"):
                    if allow_handoff:
                        self._log_detail_warning("[{}] 刷新点选后切换为滑块验证码，转交滑块求解...", tag)
                        return await self._solve_slider(
                            client,
                            space_name,
                            page_label,
                            slider_after,
                            context_tag,
                            allow_handoff=False,
                            trace=trace,
                        )
                    await self._save_failure_shot(client, space_name, page_label, f"{tag}_refresh_slider")
                    raise CaptchaFailedError("点选刷新后切换为滑块验证码，未能通过")
                self._log_detail_info("[{}] 刷新后验证码弹窗已消失（第 {} 次尝试）", tag, attempt)
                return True

        await self._save_failure_shot(client, space_name, page_label, f"{tag}_click_failed")
        raise CaptchaFailedError(f"点选验证码连续 {self._max_attempts} 次尝试均未通过")

    async def _click_xy(
        self, client: EgoBridgeClient, space_name: str, page_label: str, x: float, y: float
    ) -> None:
        """通过 CDP 派发一次带移动与按压停顿的真实左键点击。"""
        for event_type, extra in (
            ("mouseMoved", {}),
            ("mousePressed", {"button": "left", "clickCount": 1}),
            ("mouseReleased", {"button": "left", "clickCount": 1}),
        ):
            params: dict[str, Any] = {"type": event_type, "x": x, "y": y, **extra}
            await client.call(
                "cdp",
                {"space": space_name, "page": page_label, "method": "Input.dispatchMouseEvent", "params": params},
            )
            if event_type == "mouseMoved":
                await asyncio.sleep(0.05)
            elif event_type == "mousePressed":
                await asyncio.sleep(random.uniform(0.06, 0.14))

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
            self._log_detail_warning("已留存验证码失败截图: {}", shot_path)
        except Exception as exc:
            logger.debug("留存验证码截图失败: {}", exc)
