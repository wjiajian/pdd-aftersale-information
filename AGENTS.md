# AGENTS.md

本文件为在本仓库中工作的编程 Agent 与开发者提供项目结构、常用命令、核心约束与编码规范指引。

## 项目概述

`pdd-aftersale-information` 是运行在 Windows 后台的多路并发（默认 6 路）拼多多商家后台售后与订单商品信息定时抓取工具：

- 浏览器自动化：通过 `ego-browser` 启动本地回环 Node.js JSON-RPC Bridge（`bridge/ego_bridge.mjs`），按店铺 Profile 隔离独立 TaskSpace 与常驻页面。
- 数据读写：通过 `asyncssh` 建立 SSH 隧道，经 `SQLAlchemy` + `psycopg` 读取 PostgreSQL 待抓取售后记录并按行短事务回写。
- 验证码与风控：支持滑块（`ddddocr` + 拟人轨迹）、点选（OpenAI 兼容多模态大模型 HTTP 接口 + CDP 点击）、静默频控指数退避、批次冷却与历史 SKU 缓存。
- 告警通知：通过飞书自定义机器人发送异常与熔断告警（支持签名校验与去重）。

## 运行环境与目录结构

- **运行平台**：Windows（脚本需兼容 Windows PowerShell 5.1，不要在 PowerShell 命令中使用 `&&` / `||`）
- **Python 版本**：`>=3.11,<3.12`（由 `uv` 托管在 `.tools/` 与 `.venv/`）

```text
.
├── bridge/
│   └── ego_bridge.mjs              # ego-browser Node.js 本地回环 JSON-RPC Bridge
├── config/
│   └── shops.example.yaml          # 店铺与 Profile 映射示例（真实 config/shops.yaml 已 gitignore）
├── scripts/
│   ├── bootstrap.ps1               # 自包含安装 uv + 同步 Python 3.11 .venv
│   ├── install_schedule.ps1        # 读取 .env 的 SCHEDULE_TIME（默认 13:00）注册/更新 Windows 每日计划任务
│   └── run_daily.ps1               # Windows 任务计划程序静默入口（pythonw.exe）
├── src/pdd_aftersale/
│   ├── cli.py                      # CLI 入口（pdd-aftersale）与各类 *-check 自检子命令
│   ├── config.py                   # pydantic-settings 配置模型与 shops.yaml 加载
│   ├── browser/
│   │   ├── client.py               # Python 异步托管 EgoBridgeClient
│   │   ├── slider.py               # 滑块缺口匹配与拟人拖动轨迹生成
│   │   └── vision.py               # OpenAI 兼容多模态点选坐标推理与 MIME/坐标解析
│   ├── db/
│   │   ├── tunnel.py               # asyncssh SSH 隧道（严格校验 known_hosts）
│   │   ├── session.py              # PostgreSQL 引擎与连接管理
│   │   └── repository.py           # 售后表查询、SKU 缓存预加载与按行回写
│   ├── notify/
│   │   └── feishu.py               # 飞书 Webhook 签名卡片告警与去重
│   └── scraper/
│       ├── captcha.py              # 页面验证码检测 JS 与自动过检闭环（点选 / 滑块）
│       ├── pdd_pages.py            # 售后详情 SSR 解析与订单查询页抓取
│       └── runner.py               # 多店铺并发编排、频控退避、熔断与统计汇报
└── tests/
    ├── test_foundation.py          # 核心基础模块单元测试（滑块/SSH/飞书/解析/退避）
    └── test_vision_click.py        # 多模态点选解析、HTTP 重试与点击闭环单元测试
```

## 常用命令

```powershell
# 1. 初始化 / 同步虚拟环境（项目内自包含 uv 与 Python 3.11）
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\bootstrap.ps1

# 2. 运行全部单元测试（pyproject.toml 已开启 asyncio_mode = "auto"）
.\.venv\Scripts\pytest.exe -v

# 3. 常用只读 / 环境自检 CLI
.\.venv\Scripts\pdd-aftersale.exe env-check
.\.venv\Scripts\pdd-aftersale.exe db-check
.\.venv\Scripts\pdd-aftersale.exe feishu-check
.\.venv\Scripts\pdd-aftersale.exe ego-check
.\.venv\Scripts\pdd-aftersale.exe ego-parallel-check

# 4. 单图多模态定位自检（支持 --crop x,y,w,h）
.\.venv\Scripts\pdd-aftersale.exe vision-check --image <path> --instruction "<题面>"

# 5. 抓取主命令（支持 --dt / --all-dates / --shop-id / --limit / --include-filled / --dry-run / --debug）
.\.venv\Scripts\pdd-aftersale.exe run --shop-id <shop_id> --limit 5 --dry-run --debug
```

## 核心约束与红线

1. **前台影刀 RPA 共存红线**
   - 严禁触碰系统剪贴板、物理键鼠或调用 `keyboard.paste()`；交互必须走隔离的 DOM / CDP / `page_fetch` 通道。
   - Windows 下拉起子进程必须使用 `subprocess.CREATE_NO_WINDOW`，定时脚本通过 `pythonw.exe` 隐藏窗口运行；非调试模式（未传 `--debug` 且 `.env` 未开启 `DEBUG=true`）保持浏览器窗口最小化不抢焦点。
2. **严格数据语义（禁止静默写空）**
   - 售后内容（`aftersale_information`）或售后图片（`aftersale_image`）实际为空时保持 `NULL`（不写入空格、空字符串或空 JSON 列表 `"[]"`）；全部 5 个目标字段在同一短事务原子回写，未抓取记录以商品三字段（`product_name` / `product_id` / `item_id`）仍为 `NULL` 判定。
   - 页面关键元素缺失、解析异常或登录失效时必须抛出明确异常，绝不静默写空覆盖数据。
   - 动态拼接表名与 Schema 必须经 `repository._safe_identifier` 校验，所有查询值使用参数化绑定。
3. **并发隔离与防重入**
   - `runner.py` 中每家店铺独享一个 `EgoBridgeClient`（Node.js Bridge 进程），避免单进程内 session 串行排队；`run` 命令通过 `runtime/daily_job.run.lock` 防止定时任务重入。
4. **安全与敏感信息**
   - `.env`、`config/shops.yaml`、`database.md`、`logs/`、`runtime/`、`screenshots/` 为本地敏感或运行时文件（均已在 `.gitignore` 中忽略），严禁提交到仓库，也不要在日志、文档或响应中泄露密码、私钥、API Key 与 Webhook Secret。
   - SSH 隧道强制校验 `known_hosts`，严禁关闭主机指纹校验。
   - 测试与开发环境默认连接测试表 `RPA_DB_TABLE=pdd_aftersale_order_details_test`，未明确确认前不要直接改动生产表。
5. **配置与降级行为**
   - 系统环境变量优先级高于 `.env`；新增配置项需同步更新 `src/pdd_aftersale/config.py` 与 `.env.example`。
   - `VLM_API_KEY` 留空时自动降级为仅滑块模式（不阻断主流程启动）。
   - 抓取限速与退避参数均支持通过环境变量覆盖（`SCRAPE_DELAY_MIN` / `SCRAPE_DELAY_MAX` / `BATCH_COOLDOWN_EVERY` / `RATE_LIMIT_BACKOFF_SCHEDULE`），调试时优先用环境变量控制而非硬编码注释风控逻辑。

## 编码与测试规范

- **代码风格**：所有模块顶部启用 `from __future__ import annotations`，保持完整类型标注；优先使用 `dataclass(frozen=True)` 表达不可变数据结构，使用 `loguru.logger` 记录结构化上下文日志（带店铺名或 `context_tag`）。
- **异常处理**：区分可重试错误与不可重试/致命错误（如登录失效、VLM `400/401/403/404`、浏览器权限弹窗），避免在必败场景下空耗重试或触发无限循环。
- **单元测试**：修改解析逻辑、验证码状态机、HTTP 重试或数据库仓储逻辑时，必须在 `tests/` 中补充离线单元测试（使用 mock/stub，不依赖真实网络、数据库或浏览器窗口），并确保 `.\.venv\Scripts\pytest.exe -v` 全部通过。
- **提交规范**：沿用 Conventional Commits 风格（如 `feat: ...`、`fix: ...`、`docs: ...`、`test: ...`）。
