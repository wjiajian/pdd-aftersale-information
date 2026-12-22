"""应用配置与店铺 Profile 映射加载模块。"""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class ShopConfig(BaseModel):
    """单个店铺与 ego-lite 浏览器 Profile 的映射配置。"""

    shop_id: str = Field(..., min_length=1, description="业务店铺唯一标识（与数据库店铺字段对应）")
    shop_name: str = Field(..., min_length=1, description="店铺展示名称")
    profile_id: str = Field(..., min_length=1, description="ego-lite 的 profileId（通过 profiles() 获取）")
    username: str = Field(
        default="",
        description="拼多多商家后台登录账号/手机号（可选，用于登录态失效时自动登录）",
    )
    password: str = Field(
        default="",
        repr=False,
        description="拼多多商家后台登录密码（可选，不在 repr 日志中明文回显）",
    )
    enabled: bool = Field(default=True, description="是否启用该店铺参与每日抓取")

    @field_validator("username", mode="before")
    @classmethod
    def _normalize_username(cls, value: Any) -> str:
        return str(value).strip() if value is not None else ""

    @field_validator("password", mode="before")
    @classmethod
    def _normalize_password(cls, value: Any) -> str:
        return str(value) if value is not None else ""

    @property
    def has_login_credentials(self) -> bool:
        """是否已配置完整的商家后台登录账号与密码。"""
        return bool(self.username and self.password.strip())

    @property
    def space_name(self) -> str:
        """为每个店铺生成固定的独立 TaskSpace 名称。"""
        safe_id = "".join(c if c.isalnum() or c in "-_" else "_" for c in self.shop_id)
        return f"pdd-aftersale-{safe_id}"


class ShopsFile(BaseModel):
    """shops.yaml 文件顶层结构。"""

    shops: list[ShopConfig] = Field(default_factory=list)


class Settings(BaseSettings):
    """全局运行配置（系统环境变量优先级高于 .env 文件）。"""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # 调试与运行开关（设为 true 等效于 CLI --debug：输出 DEBUG 日志、不最小化窗口、屏蔽飞书告警）
    debug: bool = Field(default=False, alias="DEBUG")

    # SSH 隧道配置（与历史影刀脚本环境变量保持兼容）
    rpa_ssh_host: str = Field(default="14.103.52.197", alias="RPA_SSH_HOST")
    rpa_ssh_port: int = Field(default=22, alias="RPA_SSH_PORT")
    rpa_ssh_user: str = Field(default="tunnel", alias="RPA_SSH_USER")
    rpa_ssh_key: str = Field(default="", alias="RPA_SSH_KEY")
    rpa_ssh_known_hosts: str | None = Field(default=None, alias="RPA_SSH_KNOWN_HOSTS")
    rpa_ssh_key_type: str = Field(default="ssh-ed25519", alias="RPA_SSH_KEY_TYPE")
    ssh_keepalive_interval: int = Field(default=30, alias="SSH_KEEPALIVE_INTERVAL")
    ssh_connect_timeout: float = Field(default=15.0, alias="SSH_CONNECT_TIMEOUT")

    # PostgreSQL 配置
    rpa_db_name: str = Field(default="data_warehouse_rpa", alias="RPA_DB_NAME")
    rpa_db_table: str = Field(
        default="pdd_aftersale_order_details_test",
        alias="RPA_DB_TABLE",
    )
    rpa_db_schema: str = Field(default="public", alias="RPA_DB_SCHEMA")
    rpa_db_user: str = Field(default="", alias="RPA_DB_USER")
    rpa_db_password: str = Field(default="", alias="RPA_DB_PASSWORD")
    rpa_db_remote_host: str = Field(default="127.0.0.1", alias="RPA_DB_REMOTE_HOST")
    rpa_db_remote_port: int = Field(default=5432, alias="RPA_DB_REMOTE_PORT")
    db_connect_timeout: int = Field(default=10, alias="DB_CONNECT_TIMEOUT")

    # ego-browser 与并发配置
    ego_browser_bin: str | None = Field(default=None, alias="EGO_BROWSER_BIN")
    max_concurrency: int = Field(default=6, ge=1, le=12, alias="MAX_CONCURRENCY")
    shops_config_path: Path = Field(default=Path("config/shops.yaml"), alias="SHOPS_CONFIG_PATH")
    scrape_delay_min: float = Field(default=1.5, ge=0.0, alias="SCRAPE_DELAY_MIN")
    scrape_delay_max: float = Field(default=3.0, ge=0.0, alias="SCRAPE_DELAY_MAX")
    batch_cooldown_every: int = Field(default=80, ge=0, alias="BATCH_COOLDOWN_EVERY")
    batch_cooldown_min: float = Field(default=20.0, ge=0.0, alias="BATCH_COOLDOWN_MIN")
    batch_cooldown_max: float = Field(default=35.0, ge=0.0, alias="BATCH_COOLDOWN_MAX")
    rate_limit_backoff_schedule: str = Field(
        default="120,300,600",
        alias="RATE_LIMIT_BACKOFF_SCHEDULE",
    )
    max_consecutive_failures: int = Field(default=5, ge=1, alias="MAX_CONSECUTIVE_FAILURES")
    slider_max_attempts: int = Field(default=8, ge=1, le=15, alias="SLIDER_MAX_ATTEMPTS")

    # 多模态大模型（点选类验证码求解，走 OpenAI 兼容 /chat/completions HTTP 接口）
    # 默认指向通义千问 DashScope 兼容模式；切 DeepSeek 只需改 VLM_BASE_URL / VLM_MODEL / VLM_API_KEY
    vlm_base_url: str = Field(
        default="https://dashscope.aliyuncs.com/compatible-mode/v1", alias="VLM_BASE_URL"
    )
    vlm_api_key: str = Field(default="", alias="VLM_API_KEY")
    vlm_model: str = Field(default="qwen-vl-max", alias="VLM_MODEL")
    vlm_timeout: float = Field(default=45.0, ge=5.0, alias="VLM_TIMEOUT")
    vlm_max_retries: int = Field(default=2, ge=1, le=5, alias="VLM_MAX_RETRIES")
    vlm_enable_thinking: bool | None = Field(default=None, alias="VLM_ENABLE_THINKING")
    vlm_thinking_budget: int | None = Field(default=None, alias="VLM_THINKING_BUDGET")

    # 飞书自定义机器人告警
    feishu_webhook_url: str = Field(default="", alias="FEISHU_WEBHOOK_URL")
    feishu_webhook_secret: str = Field(default="", alias="FEISHU_WEBHOOK_SECRET")
    feishu_alert_enabled: bool = Field(default=False, alias="FEISHU_ALERT_ENABLED")

    # Windows 每日定时任务配置（24 小时制 HH:MM，默认下午 1 点 13:00）
    schedule_time: str = Field(default="13:00", alias="SCHEDULE_TIME")
    schedule_task_name: str = Field(default="PddAftersaleDailyScrape", alias="SCHEDULE_TASK_NAME")

    # 本地运行目录
    log_dir: Path = Field(default=Path("logs"), alias="LOG_DIR")
    runtime_dir: Path = Field(default=Path("runtime"), alias="RUNTIME_DIR")

    @field_validator(
        "rpa_ssh_key", "rpa_db_user", "rpa_db_password", "vlm_api_key", "vlm_base_url", "vlm_model", mode="before"
    )
    @classmethod
    def _strip_str(cls, value: Any) -> str:
        return str(value).strip() if value is not None else ""

    @field_validator("vlm_enable_thinking", mode="before")
    @classmethod
    def _validate_vlm_enable_thinking(cls, value: Any) -> bool | None:
        if value is None or isinstance(value, bool):
            return value
        raw = str(value).strip().lower()
        if not raw:
            return None
        if raw in ("1", "true", "yes", "on"):
            return True
        if raw in ("0", "false", "no", "off"):
            return False
        raise ValueError(f"VLM_ENABLE_THINKING 必须为布尔值或留空: {value!r}")

    @field_validator("vlm_thinking_budget", mode="before")
    @classmethod
    def _validate_vlm_thinking_budget(cls, value: Any) -> int | None:
        if value is None:
            return None
        if isinstance(value, bool):
            raise ValueError(f"VLM_THINKING_BUDGET 必须为正整数或留空: {value!r}")
        if isinstance(value, str):
            raw = value.strip()
            if not raw:
                return None
            value = raw
        try:
            budget = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"VLM_THINKING_BUDGET 必须为正整数或留空: {value!r}") from exc
        if budget < 1:
            raise ValueError(f"VLM_THINKING_BUDGET 必须大于 0: {budget}")
        return budget

    @field_validator("schedule_time", mode="before")
    @classmethod
    def _validate_schedule_time(cls, value: Any) -> str:
        raw = str(value).strip() if value is not None else ""
        if not raw:
            return "13:00"
        match = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", raw)
        if not match:
            raise ValueError(f"SCHEDULE_TIME 格式错误（需为 24 小时制 HH:MM，如 13:00）: {raw!r}")
        hour, minute = int(match.group(1)), int(match.group(2))
        return f"{hour:02d}:{minute:02d}"

    @field_validator("schedule_task_name", mode="before")
    @classmethod
    def _validate_schedule_task_name(cls, value: Any) -> str:
        raw = str(value).strip() if value is not None else ""
        return raw or "PddAftersaleDailyScrape"

    @property
    def vlm_enabled(self) -> bool:
        """是否已配置多模态大模型（缺少 API Key 时自动降级为仅滑块识别）。"""
        return bool(self.vlm_api_key and self.vlm_base_url and self.vlm_model)

    def parse_rate_limit_backoff_schedule(self) -> list[float]:
        """解析静默频控指数退避秒数列表（如 '120,300,600'）。"""
        raw = (self.rate_limit_backoff_schedule or "").strip()
        if not raw:
            return []
        values: list[float] = []
        for part in raw.split(","):
            part = part.strip()
            if not part:
                continue
            sec = float(part)
            if sec > 0:
                values.append(sec)
        return values

    def resolve_ssh_key_path(self) -> Path:
        """解析并校验 SSH 私钥文件路径。"""
        if not self.rpa_ssh_key:
            raise RuntimeError("请设置环境变量 RPA_SSH_KEY 为 SSH 私钥文件路径")
        key_file = Path(os.path.expandvars(self.rpa_ssh_key)).expanduser()
        if not key_file.is_file():
            raise FileNotFoundError(f"RPA_SSH_KEY 指定的私钥文件不存在或不可访问: {key_file}")
        return key_file

    def resolve_known_hosts_path(self) -> Path:
        """解析 known_hosts 路径，默认使用当前用户 ~/.ssh/known_hosts。"""
        if self.rpa_ssh_known_hosts:
            path = Path(os.path.expandvars(self.rpa_ssh_known_hosts)).expanduser()
        else:
            path = Path.home() / ".ssh" / "known_hosts"
        if not path.is_file():
            raise FileNotFoundError(f"未找到受信任的 SSH known_hosts 文件: {path}")
        return path

    def resolve_ego_browser_bin(self) -> Path:
        """定位本机 ego-browser.exe 可执行文件。"""
        candidates: list[Path] = []
        if self.ego_browser_bin:
            candidates.append(Path(os.path.expandvars(self.ego_browser_bin)).expanduser())

        in_path = shutil.which("ego-browser") or shutil.which("ego-browser.exe")
        if in_path:
            candidates.append(Path(in_path))

        candidates.append(
            Path.home() / ".local" / "share" / "ego" / "active_version_dir" / "ego-browser.exe"
        )

        for candidate in candidates:
            if candidate.is_file():
                return candidate
        raise FileNotFoundError(
            "未找到 ego-browser.exe，请安装 ego-lite 或在环境变量 EGO_BROWSER_BIN 中指定绝对路径"
        )


def load_shops_config(path: Path) -> list[ShopConfig]:
    """加载 shops.yaml 并返回已启用的店铺列表。"""
    if not path.is_file():
        raise FileNotFoundError(
            f"未找到店铺配置文件: {path}（请参考 config/shops.example.yaml 创建）"
        )
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    parsed = ShopsFile.model_validate(raw)
    return [shop for shop in parsed.shops if shop.enabled]
