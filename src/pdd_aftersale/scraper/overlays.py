"""拼多多商家后台通用非验证码弹窗与悬浮窗清理模块。

设计原则（严格防误杀）：
1. 白名单硬保护：绝不触碰验证码弹窗（滑块/点选）、登录二次验证（短信/扫码校验）、
   订单规格编码 Tooltip、顶部导航栏、左侧菜单栏及核心表单/表格祖先容器。
2. 两阶段清理：
   - 阶段 1（温和关闭）：优先点击弹窗/公告/引导卡片的真实关闭图标或低风险消隐按钮
     （如「我知道了」「跳过」「稍后再说」），让前端正常卸载并写入已读状态。
   - 阶段 2（兜底中和）：对残留的非验证码弹窗、全屏半透明遮罩、角落悬浮挂件
     （客服浮标、新消息条、下载提示条等）及仍遮挡核心锚点的浮层，统一隐藏并取消事件拦截
     （不调用 DOM remove()，避免破坏 React Fiber 卸载），同时恢复被锁死的页面滚动。
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any, Sequence

from loguru import logger

from pdd_aftersale.browser import EgoBridgeClient

DEFAULT_PROTECTED_SELECTORS: tuple[str, ...] = (
    'input[placeholder="请输入完整订单编号"]',
    "#usernameId",
    "#passwordId",
    '[data-tracking-click-viewid="password_log"]',
    '[data-tracking-click-viewid="scan_code"]',
    "table",
)


@dataclass(frozen=True)
class OverlayDismissReport:
    """一次弹窗/悬浮窗清理执行的汇总结果。"""

    clicked_count: int = 0
    cleared_count: int = 0
    scroll_restored: bool = False
    cleared: list[dict[str, Any]] = field(default_factory=list)

    @property
    def total_actions(self) -> int:
        return self.clicked_count + self.cleared_count

    def to_dict(self) -> dict[str, Any]:
        return {
            "clickedCount": self.clicked_count,
            "clearedCount": self.cleared_count,
            "scrollRestored": self.scroll_restored,
            "cleared": self.cleared,
        }


def build_dismiss_overlays_js(
    *,
    phase: str = "neutralize",
    target_selectors: Sequence[str] = (),
    target_button_texts: Sequence[str] = ("查询",),
    protected_selectors: Sequence[str] = DEFAULT_PROTECTED_SELECTORS,
    had_prior_actions: bool = False,
) -> str:
    """构造在页面内执行的非验证码弹窗/悬浮窗清理 JS。

    Args:
        phase: "click_close"（第一阶段：仅点击关闭/跳过按钮）或 "neutralize"（第二阶段：
               先尝试点击关闭再对残留浮层做 display:none + pointerEvents:none 兜底）。
        target_selectors: 需要重点做 elementFromPoint 遮挡反查的核心元素 CSS 选择器。
        target_button_texts: 需要重点保护并做遮挡反查的按钮文案（如「查询」「登录」）。
        protected_selectors: 绝不可被误杀/隐藏的页面核心元素 CSS 选择器。
        had_prior_actions: 第一阶段是否已触发关闭点击（用于跨阶段恢复被锁死的页面滚动）。
    """
    if phase not in ("click_close", "neutralize"):
        raise ValueError(f"不支持的清理阶段 phase={phase!r}")

    config_json = json.dumps(
        {
            "phase": phase,
            "targetSelectors": list(target_selectors),
            "targetButtonTexts": list(target_button_texts),
            "protectedSelectors": list(protected_selectors),
            "hadPriorActions": bool(had_prior_actions),
        },
        ensure_ascii=False,
    )

    return f"""(() => {{
        const CFG = {config_json};
        const SHOULD_NEUTRALIZE = CFG.phase === 'neutralize';
        const vw = window.innerWidth || document.documentElement.clientWidth || 1280;
        const vh = window.innerHeight || document.documentElement.clientHeight || 800;

        const captchaTextRe = /请(?:依次|按顺序)?点击|安全验证|人机验证|请向右滑块|拖动滑块|向右滑动|完成拼图/;
        const authChallengeRe = /短信验证|手机验证码|获取验证码|发送验证码|重新获取验证码|输入验证码|登录保护|身份验证|安全校验|新设备登录|扫码验证/;
        const noticeTextRe = /新消息\\s*[（(]?\\s*\\d*/;
        const floatingWidgetTextRe = /(?:官方客服|在线客服|平台客服|智能客服|专属客服|联系客服|客服中心|商家助手|意见反馈|帮助与反馈|下载客户端|客户端下载|win版客户端|mac版客户端|手机app下载|新手引导|立即体验)/i;
        const modalClassRe = /modal|dialog|drawer|guide|tour|popup|popover|mdl_|pt_portal/i;
        const maskClassRe = /mask|backdrop|overlay|shade|dim|modal|portal|guide|tour/i;
        const dismissBtnExact = new Set([
            '我知道了', '知道了', '我知道啦', '跳过', '跳过引导', '稍后再说',
            '暂不', '暂不开启', '暂不需要', '以后再说', '不再提示', '关闭',
            '下次再说', '暂不处理', '忽略', '取消',
        ]);

        const isVisible = (el) => {{
            if (!el || el.nodeType !== 1) return false;
            const st = window.getComputedStyle(el);
            if (st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0) {{
                return false;
            }}
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        }};

        const isCaptcha = (el) => {{
            if (!el || el.nodeType !== 1) return false;
            if (el.closest && el.closest('.captcha-wrapper, .captcha-wrapper__slider, [class*="captcha"], [class*="Captcha"]')) {{
                return true;
            }}
            if (el.querySelector && el.querySelector('.captcha-wrapper, .captcha-wrapper__slider, img.slider-img-bg, img.slider-item, #slide-button')) {{
                return true;
            }}
            const cls = String(el.className || '').toLowerCase();
            if (cls.includes('captcha') || cls.includes('slider-item') || cls.includes('verify')) {{
                return true;
            }}
            const txt = (el.innerText || '').slice(0, 260);
            return captchaTextRe.test(txt);
        }};

        const isAuthChallenge = (el) => {{
            if (!el || el.nodeType !== 1) return false;
            if (el.querySelector) {{
                const smsInput = [...el.querySelectorAll('input')].find(inp => {{
                    if (inp.id === 'usernameId' || inp.id === 'passwordId') return false;
                    return /验证码|短信|动态码|校验码/.test(inp.placeholder || '');
                }});
                if (smsInput) return true;
            }}
            const txt = (el.innerText || '').slice(0, 300);
            return authChallengeRe.test(txt);
        }};

        const isBusinessTooltip = (el) => {{
            if (!el || el.nodeType !== 1) return false;
            const role = (el.getAttribute('role') || '').toLowerCase();
            const cls = String(el.className || '');
            if (role === 'tooltip' || /Tooltip_tooltipMain|Tooltip_outerWrapper/i.test(cls)) {{
                const txt = (el.innerText || '').trim();
                if (txt.includes('商品编码') || txt.includes('规格编码')) return true;
            }}
            return false;
        }};

        // 收集需要严格保护的页面主锚点元素（即使当前处于隐藏态的表单输入框也保护其父容器）
        const protectedNodes = [];
        for (const sel of CFG.protectedSelectors) {{
            try {{
                for (const node of document.querySelectorAll(sel)) {{
                    protectedNodes.push(node);
                }}
            }} catch {{}}
        }}
        const targetButtons = [];
        for (const btn of document.querySelectorAll('button')) {{
            if (!isVisible(btn)) continue;
            const t = (btn.innerText || '').trim();
            if (CFG.targetButtonTexts.some(kw => t === kw || (kw.length >= 2 && t.includes(kw) && t.length <= 12))) {{
                targetButtons.push(btn);
                protectedNodes.push(btn);
            }}
        }}
        const targetAnchors = [...targetButtons];
        for (const sel of CFG.targetSelectors) {{
            try {{
                const el = document.querySelector(sel);
                if (isVisible(el)) {{
                    targetAnchors.push(el);
                    protectedNodes.push(el);
                }}
            }} catch {{}}
        }}

        const isNavigationChrome = (el) => {{
            if (!el || el.nodeType !== 1) return false;
            const tag = el.tagName;
            const role = (el.getAttribute('role') || '').toLowerCase();
            if (tag === 'HEADER' || tag === 'NAV' || tag === 'MAIN' || role === 'navigation' || role === 'main') {{
                return true;
            }}
            if (el.id === '__next' || el.id === 'root' || el.id === 'app') return true;
            const r = el.getBoundingClientRect();
            const links = el.querySelectorAll ? el.querySelectorAll('a, [role="menuitem"]').length : 0;
            // 保护固定顶部主导航栏
            if (r.top <= 10 && r.width >= vw * 0.6 && r.height <= 96 && links >= 3) return true;
            // 保护固定左侧主菜单栏
            if (r.left <= 20 && r.height >= vh * 0.5 && r.width <= 320 && links >= 4) return true;
            return false;
        }};

        const isProtected = (el) => {{
            if (!el || el.nodeType !== 1) return true;
            if (el === document.body || el === document.documentElement) return true;
            if (isCaptcha(el) || isAuthChallenge(el) || isBusinessTooltip(el) || isNavigationChrome(el)) {{
                return true;
            }}
            for (const p of protectedNodes) {{
                if (el === p || el.contains(p)) return true;
            }}
            return false;
        }};

        const findCloseButton = (container) => {{
            if (!container || !container.querySelectorAll) return null;
            const explicit = [...container.querySelectorAll(
                '[class*="close"], [class*="Close"], [aria-label*="关闭"], [title*="关闭"], [data-testid*="close"]'
            )].find(c => {{
                if (!isVisible(c) || isCaptcha(c)) return false;
                const r = c.getBoundingClientRect();
                return r.width >= 6 && r.height >= 6 && r.width <= 56 && r.height <= 56;
            }});
            if (explicit) return explicit;

            const textBtn = [...container.querySelectorAll('button, a, span, div[role="button"]')].find(c => {{
                if (!isVisible(c) || isCaptcha(c) || c.children.length > 1) return false;
                const t = (c.innerText || '').trim();
                return dismissBtnExact.has(t);
            }});
            return textBtn || null;
        }};

        const clickedSet = new WeakSet();
        const neutralizedSet = new WeakSet();
        const cleared = [];
        let clickedCount = 0;

        const handleOverlay = (el, reason, hideElement = true) => {{
            if (!el || isProtected(el)) return false;
            let didAction = false;

            const closeBtn = findCloseButton(el);
            if (closeBtn && !clickedSet.has(closeBtn) && closeBtn.getAttribute('data-pdd-overlay-clicked') !== '1') {{
                clickedSet.add(closeBtn);
                closeBtn.setAttribute('data-pdd-overlay-clicked', '1');
                try {{
                    closeBtn.click();
                    clickedCount += 1;
                    didAction = true;
                }} catch {{}}
            }}

            if (SHOULD_NEUTRALIZE && !neutralizedSet.has(el)) {{
                neutralizedSet.add(el);
                el.style.setProperty('pointer-events', 'none', 'important');
                if (hideElement) {{
                    el.style.setProperty('display', 'none', 'important');
                }}
                el.setAttribute('data-pdd-overlay-cleared', reason);
                cleared.push({{
                    reason,
                    tag: el.tagName,
                    cls: String(el.className || '').slice(0, 80),
                }});
                didAction = true;
            }} else if (!SHOULD_NEUTRALIZE && didAction) {{
                cleared.push({{
                    reason: `${{reason}}_click_close`,
                    tag: el.tagName,
                    cls: String(el.className || '').slice(0, 80),
                }});
            }}
            return didAction;
        }};

        const liftToOverlayRoot = (el) => {{
            let target = el;
            while (
                target.parentElement &&
                target.parentElement !== document.body &&
                target.parentElement !== document.documentElement &&
                !isProtected(target.parentElement)
            ) {{
                const st = window.getComputedStyle(target.parentElement);
                const cls = String(target.parentElement.className || '');
                if (
                    st.position === 'fixed' ||
                    st.position === 'absolute' ||
                    st.position === 'sticky' ||
                    Number(st.zIndex) > 0 ||
                    modalClassRe.test(cls)
                ) {{
                    target = target.parentElement;
                }} else {{
                    break;
                }}
            }}
            return target;
        }};

        // 1. 清理非验证码公告弹窗 / 新手引导 / Drawer / Portal Dialog
        const modalCandidates = [...document.querySelectorAll(
            '[role="dialog"], [role="alertdialog"], [class*="MDL_outerWrapper"], [class*="MDL_contentWrapper"], [class*="PT_portalMain"], [class*="Modal"], [class*="modal"], [class*="Dialog"], [class*="dialog"], [class*="Guide"], [class*="guide"], [class*="Tour"], [class*="tour"], [class*="Drawer"], [class*="drawer"]'
        )].filter(el => {{
            if (!isVisible(el) || isProtected(el)) return false;
            const st = window.getComputedStyle(el);
            const r = el.getBoundingClientRect();
            const hasOverlayPos = st.position === 'fixed' || st.position === 'absolute' || Number(st.zIndex) >= 10;
            const role = (el.getAttribute('role') || '').toLowerCase();
            return (hasOverlayPos || role === 'dialog' || role === 'alertdialog') && r.width >= 80 && r.height >= 40;
        }});
        for (const modal of modalCandidates) {{
            const root = liftToOverlayRoot(modal);
            handleOverlay(root, 'non_captcha_modal', true);
        }}

        // 2. 清理遮挡核心锚点元素（如「查询」「登录」按钮或输入框）的上层元素
        for (const anchor of targetAnchors) {{
            if (!isVisible(anchor)) continue;
            const r = anchor.getBoundingClientRect();
            const cx = r.left + r.width / 2;
            const cy = r.top + r.height / 2;
            if (cx < 0 || cy < 0 || cx > vw || cy > vh) continue;
            for (let i = 0; i < 5; i++) {{
                const hit = document.elementFromPoint(cx, cy);
                if (!hit || hit === anchor || anchor.contains(hit)) break;
                if (isProtected(hit)) break;
                const root = liftToOverlayRoot(hit);
                if (!handleOverlay(root, 'blocking_target_anchor', true)) break;
            }}
        }}

        // 3. 清理全屏/大面积半透明遮罩层（Mask / Backdrop）
        if (SHOULD_NEUTRALIZE) {{
            const maskCandidates = [...document.querySelectorAll('div, section')].filter(el => {{
                if (!isVisible(el) || isProtected(el) || neutralizedSet.has(el)) return false;
                const st = window.getComputedStyle(el);
                if (st.position !== 'fixed') return false;
                const z = Number(st.zIndex);
                if (!Number.isFinite(z) || z < 10) return false;
                const r = el.getBoundingClientRect();
                if (r.width < vw * 0.5 || r.height < vh * 0.5) return false;
                const cls = String(el.className || '');
                const txt = (el.innerText || '').trim();
                return maskClassRe.test(cls) || txt.length === 0;
            }});
            for (const mask of maskCandidates) {{
                handleOverlay(mask, 'fullscreen_mask', true);
            }}
        }}

        // 4. 清理「新消息」通知条与角落悬浮挂件（官方客服浮标、下载提示条、悬浮球等）
        const fixedEls = [...document.querySelectorAll('div, section, aside, a, button')].filter(el => {{
            if (!isVisible(el) || isProtected(el) || neutralizedSet.has(el)) return false;
            const st = window.getComputedStyle(el);
            if (st.position !== 'fixed' && st.position !== 'sticky') return false;
            if (st.pointerEvents === 'none') return false;
            return true;
        }});
        for (const el of fixedEls) {{
            if (!isVisible(el) || neutralizedSet.has(el)) continue;
            const txt = (el.innerText || '').trim();
            const r = el.getBoundingClientRect();
            const z = Number(window.getComputedStyle(el).zIndex);
            if (noticeTextRe.test(txt) && txt.length < 120) {{
                handleOverlay(liftToOverlayRoot(el), 'new_message_notice', true);
                continue;
            }}
            if (floatingWidgetTextRe.test(txt) && txt.length < 180 && r.width <= 460 && r.height <= 360) {{
                handleOverlay(liftToOverlayRoot(el), 'floating_widget', true);
                continue;
            }}
            // 贴近右侧/右下角/左下角的独立小型悬浮挂件（如无文案图标悬浮球、广告浮窗）
            const nearRight = r.right >= vw - 40 && r.left >= vw * 0.65;
            const nearBottom = r.bottom >= vh - 40 && r.top >= vh * 0.55;
            const smallCornerBox = r.width >= 24 && r.width <= 360 && r.height >= 24 && r.height <= 260;
            if (Number.isFinite(z) && z >= 10 && smallCornerBox && (nearRight || nearBottom)) {{
                // 避免误伤底部固定提交栏（宽度通常大于 360）或分页条
                if (!/上一页|下一页|共\\s*\\d+\\s*条/.test(txt)) {{
                    handleOverlay(liftToOverlayRoot(el), 'corner_floating_widget', true);
                }}
            }}
        }}

        // 5. 若弹窗关闭/隐藏后页面滚动被锁死，恢复 overflow
        let scrollRestored = false;
        if (SHOULD_NEUTRALIZE && (CFG.hadPriorActions || cleared.length > 0 || clickedCount > 0)) {{
            for (const rootEl of [document.body, document.documentElement]) {{
                if (!rootEl) continue;
                const st = window.getComputedStyle(rootEl);
                if (st.overflow === 'hidden' || st.overflowY === 'hidden') {{
                    rootEl.style.setProperty('overflow', 'auto', 'important');
                    rootEl.style.setProperty('overflow-y', 'auto', 'important');
                    scrollRestored = true;
                }}
            }}
        }}

        return {{
            clickedCount,
            clearedCount: cleared.length,
            scrollRestored,
            cleared,
        }};
    }})()"""


async def dismiss_non_captcha_overlays(
    client: EgoBridgeClient,
    space_name: str,
    *,
    page_label: str = "p1",
    shop_name: str = "",
    debug: bool = False,
    target_selectors: Sequence[str] = (),
    target_button_texts: Sequence[str] = ("查询",),
    protected_selectors: Sequence[str] = DEFAULT_PROTECTED_SELECTORS,
    settle_delay: float = 0.15,
    two_pass: bool = True,
) -> OverlayDismissReport:
    """清理指定页面上的非验证码弹窗、遮罩与悬浮挂件。

    Args:
        client: EgoBridgeClient 实例。
        space_name: ego-lite TaskSpace 名称。
        page_label: 目标页签（默认 p1）。
        shop_name: 店铺名（用于日志标识）。
        debug: 是否输出 INFO 级明细日志。
        target_selectors: 需要反查遮挡的核心元素选择器。
        target_button_texts: 需要保护并反查遮挡的按钮文案。
        protected_selectors: 不可隐藏的核心业务元素选择器。
        settle_delay: 两阶段之间的短暂等待（秒），让前端先响应真实关闭点击。
        two_pass: 是否执行「先温和点关闭 -> 再样式兜底」两阶段流程。
    """
    tag = shop_name or space_name
    total_clicked = 0
    cleared_items: list[dict[str, Any]] = []
    scroll_restored = False

    try:
        if two_pass:
            click_js = build_dismiss_overlays_js(
                phase="click_close",
                target_selectors=target_selectors,
                target_button_texts=target_button_texts,
                protected_selectors=protected_selectors,
            )
            pass1 = await client.evaluate(space_name, click_js, page=page_label)
            if isinstance(pass1, dict):
                total_clicked += int(pass1.get("clickedCount") or 0)
                if pass1.get("cleared"):
                    cleared_items.extend(pass1["cleared"])
                if total_clicked > 0 and settle_delay > 0:
                    await asyncio.sleep(settle_delay)

        neutralize_js = build_dismiss_overlays_js(
            phase="neutralize",
            target_selectors=target_selectors,
            target_button_texts=target_button_texts,
            protected_selectors=protected_selectors,
            had_prior_actions=(total_clicked > 0),
        )
        pass2 = await client.evaluate(space_name, neutralize_js, page=page_label)
        cleared_count = 0
        if isinstance(pass2, dict):
            total_clicked += int(pass2.get("clickedCount") or 0)
            cleared_count = int(pass2.get("clearedCount") or 0)
            scroll_restored = bool(pass2.get("scrollRestored"))
            if pass2.get("cleared"):
                cleared_items.extend(pass2["cleared"])

        report = OverlayDismissReport(
            clicked_count=total_clicked,
            cleared_count=cleared_count,
            scroll_restored=scroll_restored,
            cleared=cleared_items,
        )
        if report.total_actions > 0:
            (logger.info if debug else logger.debug)(
                "[{}] 已清理非验证码弹窗/悬浮窗: 点击关闭={} 兜底隐藏={} 恢复滚动={} 明细={}",
                tag,
                report.clicked_count,
                report.cleared_count,
                report.scroll_restored,
                report.cleared,
            )
        return report
    except Exception as exc:
        logger.debug("[{}] 清理页面非验证码弹窗/悬浮窗时忽略异常: {}", tag, exc)
        return OverlayDismissReport()
