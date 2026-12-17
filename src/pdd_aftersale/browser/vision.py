"""基于多模态大模型（Qwen-VL / DeepSeek-VL 等 OpenAI 兼容接口）的点选类验证码求解。

仅负责「题面图片 + 指令文字 -> 归一化点击坐标」这一步纯 HTTP 推理，
不接触浏览器；坐标换算与鼠标事件由 :mod:`pdd_aftersale.scraper.captcha` 负责。
"""

from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass
from typing import Any

import httpx
from loguru import logger

from pdd_aftersale.config import Settings


class VisionClickError(RuntimeError):
    """多模态大模型调用失败或返回无法解析的坐标。"""


@dataclass(frozen=True)
class ClickPoint:
    """相对验证码图片的归一化点击位置（0~1，原点在图片左上角）。"""

    x_ratio: float
    y_ratio: float
    reason: str = ""
    raw: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "x_ratio": round(self.x_ratio, 4),
            "y_ratio": round(self.y_ratio, 4),
            "reason": self.reason,
        }


_SYSTEM_PROMPT = """你是一个验证码点选坐标定位器。用户会给你一张「点选类」验证码图片和一句中文指令，
你需要找出指令要求点击的那个目标物体，并输出它的中心点坐标。

坐标规则（必须严格遵守）：
- 使用 0~1000 的整数归一化坐标，原点 (0,0) 是图片左上角，(1000,1000) 是图片右下角。
- 只输出一个 JSON 对象，不要输出任何解释性文字或 markdown 代码块，格式为：
{"point": [x, y], "reason": "目标物体的简短描述"}
- 如果目标物体是立体形状，坐标取该物体的可视中心（不要取阴影）。
- 注意区分数字/字母、平面图形与立体几何体：例如题目里的「球体」不包含数字「4」「9」或圆锥体。
- 注意比较关系（最小/最大/最左/最右）必须在同类同色候选中比较后再给出坐标。
"""


def _parse_point_payload(text: str) -> tuple[list[float], str]:
    """从模型返回文本中提取坐标数组与理由，兼容多种常见返回格式。"""
    if not text:
        raise VisionClickError("模型返回为空")

    cleaned = text.strip()
    # 去掉 ```json ... ``` 代码块包裹
    fence = re.search(r"```(?:json)?\s*(.*?)```", cleaned, flags=re.S)
    if fence:
        cleaned = fence.group(1).strip()

    payload: Any = None
    for candidate in (cleaned, *_extract_json_objects(cleaned)):
        try:
            payload = json.loads(candidate)
            break
        except Exception:
            continue
    if payload is None:
        # 兜底：直接抓取 [x, y] 或 x/y 字段
        pair = re.search(r"\[\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)\s*\]", cleaned)
        if pair:
            return [float(pair.group(1)), float(pair.group(2))], ""
        raise VisionClickError(f"无法从模型返回中解析坐标: {text[:200]}")

    if isinstance(payload, list):
        return [float(v) for v in payload[:2]], ""
    if not isinstance(payload, dict):
        raise VisionClickError(f"模型返回结构异常: {text[:200]}")

    reason = str(payload.get("reason") or payload.get("description") or "")
    for key in ("point", "click", "coords", "coordinates", "center", "position"):
        value = payload.get(key)
        if isinstance(value, (list, tuple)) and len(value) >= 2:
            return [float(value[0]), float(value[1])], reason
        if isinstance(value, dict) and "x" in value and "y" in value:
            return [float(value["x"]), float(value["y"])], reason
    if "x" in payload and "y" in payload:
        return [float(payload["x"]), float(payload["y"])], reason
    # 兼容 bbox 形式：{"bbox_2d": [x1, y1, x2, y2]}
    for key in ("bbox", "bbox_2d", "box"):
        value = payload.get(key)
        if isinstance(value, (list, tuple)) and len(value) == 4:
            return [
                (float(value[0]) + float(value[2])) / 2.0,
                (float(value[1]) + float(value[3])) / 2.0,
            ], reason
    raise VisionClickError(f"模型返回缺少坐标字段: {text[:200]}")


def _extract_json_objects(text: str) -> list[str]:
    """按大括号配对提取文本中的候选 JSON 片段。"""
    results: list[str] = []
    depth = 0
    start = -1
    for idx, ch in enumerate(text):
        if ch == "{":
            if depth == 0:
                start = idx
            depth += 1
        elif ch == "}" and depth > 0:
            depth -= 1
            if depth == 0 and start >= 0:
                results.append(text[start : idx + 1])
                start = -1
    return results


class VisionClickSolver:
    """调用多模态大模型输出点选类验证码的归一化点击坐标。"""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        timeout: float | None = None,
        max_retries: int | None = None,
    ) -> None:
        cfg = settings or Settings()
        self._base_url = (base_url or cfg.vlm_base_url).strip().rstrip("/")
        self._api_key = (api_key if api_key is not None else cfg.vlm_api_key).strip()
        self._model = (model or cfg.vlm_model).strip()
        self._timeout = float(timeout if timeout is not None else cfg.vlm_timeout)
        self._max_retries = int(max_retries if max_retries is not None else cfg.vlm_max_retries)

    @property
    def is_configured(self) -> bool:
        return bool(self._api_key and self._base_url and self._model)

    @property
    def model(self) -> str:
        return self._model

    async def solve(
        self,
        image_bytes: bytes,
        instruction: str,
        *,
        mime: str = "image/png",
    ) -> ClickPoint:
        """返回相对验证码图片的归一化点击坐标（0~1）。"""
        if not self.is_configured:
            raise VisionClickError(
                "多模态大模型未配置，请设置 .env 中的 VLM_API_KEY / VLM_BASE_URL / VLM_MODEL"
            )

        image_b64 = base64.b64encode(image_bytes).decode("ascii")
        data_url = f"data:{mime};base64,{image_b64}"
        user_text = (
            f"验证码指令：「{instruction.strip()}」\n"
            "请定位指令要求点击的目标中心点，按约定只返回 JSON。"
        )

        payload: dict[str, Any] = {
            "model": self._model,
            "temperature": 0.0,
            "max_tokens": 256,
            "messages": [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": data_url}},
                        {"type": "text", "text": user_text},
                    ],
                },
            ],
        }

        url = f"{self._base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }

        last_error: Exception | None = None
        for attempt in range(1, self._max_retries + 1):
            try:
                async with httpx.AsyncClient(timeout=self._timeout) as http:
                    resp = await http.post(url, headers=headers, json=payload)
                if resp.status_code != 200:
                    raise VisionClickError(
                        f"VLM HTTP {resp.status_code}: {resp.text[:300]}"
                    )
                data = resp.json()
                content = _extract_message_text(data)
                pair, reason = _parse_point_payload(content)
                point = self._normalize(pair, reason=reason, raw=content)
                logger.info(
                    "VLM 点选识别成功 (model={}, point=({:.3f}, {:.3f}), reason={})",
                    self._model,
                    point.x_ratio,
                    point.y_ratio,
                    point.reason,
                )
                return point
            except (httpx.HTTPError, VisionClickError, ValueError, KeyError) as exc:
                last_error = exc
                logger.warning(
                    "VLM 点选识别第 {}/{} 次失败: {}", attempt, self._max_retries, exc
                )
        raise VisionClickError(f"VLM 点选识别失败（已重试 {self._max_retries} 次）: {last_error}")

    @staticmethod
    def _normalize(pair: list[float], *, reason: str, raw: str) -> ClickPoint:
        """把模型输出的坐标换算为 0~1 比例，同时兼容 0~1000 与 0~1 两种量纲。"""
        x_val, y_val = float(pair[0]), float(pair[1])
        scale = 1.0
        if abs(x_val) > 1.5 or abs(y_val) > 1.5:
            scale = 1000.0
        x_ratio = x_val / scale
        y_ratio = y_val / scale
        if not (0.0 <= x_ratio <= 1.0 and 0.0 <= y_ratio <= 1.0):
            raise VisionClickError(f"模型返回坐标越界: ({x_val}, {y_val})")
        return ClickPoint(x_ratio=x_ratio, y_ratio=y_ratio, reason=reason, raw=raw)


def _extract_message_text(data: dict[str, Any]) -> str:
    """兼容 OpenAI 风格与 DashScope 原始风格（content 为 str 或 list）的响应解析。"""
    choices = data.get("choices") or []
    if not choices:
        raise VisionClickError(f"VLM 响应缺少 choices: {str(data)[:300]}")
    message = choices[0].get("message") or {}
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)
    if content is None:
        # 部分网关把文本放在 reasoning_content
        alt = message.get("reasoning_content")
        if isinstance(alt, str):
            return alt
    raise VisionClickError(f"无法解析 VLM 响应文本: {str(data)[:300]}")
