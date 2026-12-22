# pdd-aftersale-information

运行在 Windows 后台的多路并发（默认 6 路）拼多多商家后台售后与订单商品信息定时抓取工具，专为与前台影刀 RPA 共存而设计。

## 核心特性

- **后台无干扰运行**：基于 `ego-browser` 本地回环 Node.js JSON-RPC Bridge（`bridge/ego_bridge.mjs`），全流程走隔离 DOM / CDP / `page.fetch()`，不触碰系统剪贴板与物理键鼠；正式模式下浏览器窗口自动最小化、子进程无黑框，定时任务通过 `pythonw.exe` 静默执行。
- **真正多店铺并行**：按店铺 Profile 隔离独立 TaskSpace，每家店铺独享 1 个 Bridge 进程，彻底消除单进程内会话排队。
- **混合高效抓取**：
  - 售后详情优先通过页内 `fetch` 直取 SSR `__NEXT_DATA__`，降级/遇验证码时自动开临时页过检并支持 React Fiber / DOM 兜底提取。
  - 订单商品信息优先命中同表历史 SKU 缓存与同单缓存，未命中时再通过常驻订单查询页读取并严格校验关键元素。
- **验证码与风控闭环**：
  - **滑块验证码**：`ddddocr` 缺口匹配 + 拟人拖动轨迹。
  - **点选验证码**：OpenAI 兼容多模态大模型 HTTP 接口（如 Qwen-VL / DeepSeek-VL）坐标定位 + CDP 点击；未配置 `VLM_API_KEY` 时自动降级为仅滑块模式。
  - **静默频控与熔断**：支持单条随机延时、批次冷却、静默频控指数退避原位续跑，以及登录失效 / 验证码连续失败 / 权限弹窗 / 连续异常的单店铺独立熔断。
- **安全读写 PostgreSQL**：通过 `asyncssh` 建立严格校验 `known_hosts` 的 SSH 本地转发隧道，使用 `SQLAlchemy` + `psycopg` 按行短事务原子回写。
- **精简日志与飞书告警**：正式运行模式下每个店铺每处理 **100 条**输出一次进度日志，遇到验证码输出 **1 条**摘要日志；支持飞书自定义机器人加签告警（带去重）与每日执行汇总卡片。

---

## 目录结构

```text
.
├── bridge/
│   └── ego_bridge.mjs              # ego-browser Node.js 本地回环 JSON-RPC Bridge
├── config/
│   └── shops.example.yaml          # 店铺与 ego-lite Profile 映射示例（复制为 config/shops.yaml）
├── scripts/
│   ├── bootstrap.ps1               # 自包含安装 uv 并同步 Python 3.11 .venv
│   ├── install_schedule.ps1        # 读取 .env 的 SCHEDULE_TIME（默认 13:00）注册/管理每日计划任务
│   └── run_daily.ps1               # Windows 任务计划程序静默运行入口（pythonw.exe）
├── src/pdd_aftersale/
│   ├── cli.py                      # CLI 主入口（pdd-aftersale）与各类自检子命令
│   ├── config.py                   # pydantic-settings 配置模型与 shops.yaml 加载
│   ├── browser/
│   │   ├── client.py               # Python 异步托管 EgoBridgeClient
│   │   ├── slider.py               # 滑块缺口匹配与拟人拖动轨迹生成
│   │   └── vision.py               # OpenAI 兼容多模态点选坐标推理
│   ├── db/
│   │   ├── tunnel.py               # asyncssh SSH 隧道（严格校验 known_hosts）
│   │   ├── session.py              # PostgreSQL 引擎与短事务连接管理
│   │   └── repository.py           # 售后表查询、历史 SKU 缓存预加载与按行回写
│   ├── notify/
│   │   └── feishu.py               # 飞书 Webhook 加签卡片告警与去重
│   └── scraper/
│       ├── captcha.py              # 页面验证码检测与自动过检闭环（点选 / 滑块）
│       ├── login.py                # 拼多多商家后台账号密码自动登录与二次验证识别
│       ├── pdd_pages.py            # 售后详情 SSR/CSR 提取与订单查询页抓取
│       └── runner.py               # 多店铺并发编排、频控退避、熔断与汇总汇报
├── tests/
│   ├── test_foundation.py          # 核心模块单元测试（滑块/SSH/飞书/解析/入库/日志/退避/配置）
│   ├── test_login.py               # 拼多多自动登录模块、凭据脱敏与重登集成单元测试
│   └── test_vision_click.py        # 多模态点选解析、HTTP 重试与验证码日志单元测试
├── .env.example                    # 环境变量配置模板
└── pyproject.toml                  # 项目元数据与依赖声明（Python >=3.11,<3.12）
```

---

## 快速开始

### 1. 前置要求

- **操作系统**：Windows 10 / 11（脚本兼容 Windows PowerShell 5.1）
- **浏览器**：本机已安装 `ego-lite`（`ego-browser.exe`），并已在对应 Profile 中完成拼多多商家后台登录
- **SSH 凭据**：具备访问跳板机的私钥文件，且 `~/.ssh/known_hosts` 中已收录目标主机受信任公钥

### 2. 初始化环境

在项目根目录打开 PowerShell，运行自包含初始化脚本（自动下载项目内 `uv` 与托管的 Python 3.11 并同步 `.venv`，不污染系统环境）：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\bootstrap.ps1
```

### 3. 配置 `.env`

复制模板文件并根据本机环境填写敏感与环境参数：

```powershell
Copy-Item .env.example .env
```

> 配置优先级：**Windows 系统/用户环境变量 > `.env` > 代码默认值**。

主要配置项说明：

| 分组 | 环境变量 | 默认值 | 说明 |
| --- | --- | --- | --- |
| 调试开关 | `DEBUG` | `false` | 设为 `true` 等效于 `--debug`（输出 `DEBUG` 级与逐条日志、不最小化浏览器窗口、屏蔽飞书通知） |
| SSH 隧道 | `RPA_SSH_HOST` / `RPA_SSH_PORT` / `RPA_SSH_USER` | `14.103.52.197` / `22` / `tunnel` | 跳板机地址、端口与用户名 |
| SSH 密钥 | `RPA_SSH_KEY` / `RPA_SSH_KNOWN_HOSTS` / `RPA_SSH_KEY_TYPE` | 空 / `~/.ssh/known_hosts` / `ssh-ed25519` | 私钥路径与严格主机指纹校验文件 |
| PostgreSQL | `RPA_DB_NAME` / `RPA_DB_SCHEMA` / `RPA_DB_TABLE` | `data_warehouse_rpa` / `public` / `pdd_aftersale_order_details_test` | 目标库、Schema 与数据表（默认测试表，切换生产表前请确认） |
| PostgreSQL 凭据 | `RPA_DB_USER` / `RPA_DB_PASSWORD` / `RPA_DB_REMOTE_HOST` / `RPA_DB_REMOTE_PORT` | 空 / 空 / `127.0.0.1` / `5432` | 数据库账号密码与跳板机侧目标地址 |
| 浏览器与并发 | `EGO_BROWSER_BIN` / `MAX_CONCURRENCY` / `SHOPS_CONFIG_PATH` | 自动查找 / `6` / `config/shops.yaml` | `ego-browser.exe` 路径、最大并发店铺数（1~12）与店铺配置路径 |
| 频控与退避 | `SCRAPE_DELAY_MIN` / `SCRAPE_DELAY_MAX` | `1.5` / `3.0` | 单店铺每条抓取后的随机延时（秒） |
| 批次冷却 | `BATCH_COOLDOWN_EVERY` / `BATCH_COOLDOWN_MIN` / `BATCH_COOLDOWN_MAX` | `80` / `20` / `35` | 每累计处理 N 条后额外休眠时间（秒；设为 `0` 关闭） |
| 静默频控 | `RATE_LIMIT_BACKOFF_SCHEDULE` / `MAX_CONSECUTIVE_FAILURES` | `120,300,600` / `5` | 静默频控指数退避阶梯（秒，逗号分隔）与连续普通失败熔断阈值 |
| 飞书告警 | `FEISHU_ALERT_ENABLED` / `FEISHU_WEBHOOK_URL` / `FEISHU_WEBHOOK_SECRET` | `false` / 空 / 空 | 飞书自定义机器人开关、Webhook 与加签密钥 |
| 点选验证码 VLM | `VLM_BASE_URL` / `VLM_MODEL` / `VLM_API_KEY` | DashScope 兼容地址 / `qwen-vl-max` / 空 | OpenAI 兼容多模态大模型配置；`VLM_API_KEY` 留空自动降级为仅滑块模式 |
| VLM 超时重试 | `VLM_TIMEOUT` / `VLM_MAX_RETRIES` | `45` / `2` | VLM 请求超时（秒）与可重试异常最大尝试次数 |
| 定时任务 | `SCHEDULE_TIME` / `SCHEDULE_TASK_NAME` | `13:00` / `PddAftersaleDailyScrape` | 每日定时触发时间（24 小时制 `HH:MM`，默认下午 1 点）与 Windows 计划任务名 |

### 4. 配置店铺与 Profile 映射

先查看本机 `ego-lite` 可用的 `profileId`：

```powershell
.\.venv\Scripts\pdd-aftersale.exe ego-check
```

再复制 `config/shops.example.yaml` 为 `config/shops.yaml` 并填入各店铺的 `shop_id`、`shop_name`、`profile_id`，以及可选的拼多多商家后台登录账号密码（`username` / `password`）：

```powershell
Copy-Item config\shops.example.yaml config\shops.yaml
```

> 配置 `username` / `password` 后：可通过 `pdd-aftersale login` 一键登录全部或指定店铺；正式抓取（`pdd-aftersale run`）期间若遇到店铺登录态失效，也会自动完成账号密码登录（支持联调滑块/点选验证码；若触发短信/扫码二次验证或密码错误则立即终止并告警）。留空则保持仅依赖 Profile 已有 Cookie。

---

## 环境与链路自检

上线或排障前可依次执行以下只读自检命令：

```powershell
# 1. 检查 Python 3.11、ddddocr 与滑块轨迹模块
.\.venv\Scripts\pdd-aftersale.exe env-check

# 2. 检查 SSH 隧道（严格公钥校验）与 PostgreSQL 只读连接
.\.venv\Scripts\pdd-aftersale.exe db-check

# 3. 发送测试卡片，检查飞书 Webhook 与加签配置
.\.venv\Scripts\pdd-aftersale.exe feishu-check

# 4. 检查 ego-browser Bridge 与本机 Profiles（加 --test-space 额外验证临时 TaskSpace 启停）
.\.venv\Scripts\pdd-aftersale.exe ego-check --test-space

# 5. 并发探测 config/shops.yaml 中所有启用店铺的登录态与后台不抢焦点
.\.venv\Scripts\pdd-aftersale.exe ego-parallel-check

# 6. 单图验证多模态大模型点选定位精度（可选 --crop x,y,w,h 裁切题面区域）
.\.venv\Scripts\pdd-aftersale.exe vision-check --image path\to\captcha.png --instruction "请点击最小绿色球体"

# 7. 使用 config/shops.yaml 中的账号密码登录未登录店铺（支持 --shop-id / --force / --debug）
.\.venv\Scripts\pdd-aftersale.exe login --debug
```

---

## 运行抓取任务

### 常用运行命令

```powershell
# 正式运行：默认抓取昨天全部启用店铺的未抓取记录
.\.venv\Scripts\pdd-aftersale.exe run

# 指定日期抓取
.\.venv\Scripts\pdd-aftersale.exe run --dt 2026-12-16

# 调试模式小批量演练（不写库、不最小化窗口、输出详细日志、屏蔽飞书通知）
.\.venv\Scripts\pdd-aftersale.exe run --shop-id <shop_id> --limit 5 --dry-run --debug

# 跨天按最新日期倒序补数
.\.venv\Scripts\pdd-aftersale.exe run --all-dates --limit 50

# 强制重抓已回填记录
.\.venv\Scripts\pdd-aftersale.exe run --dt 2026-12-16 --include-filled
```

### `run` 子命令参数一览

| 参数 | 说明 |
| --- | --- |
| `--dt YYYY-MM-DD` | 指定业务日期，留空默认抓昨天 |
| `--all-dates` | 不限日期，按最新日期倒序拉取未抓取记录 |
| `--shop-id <id>` | 仅运行指定店铺（可多次传入），留空运行全部启用店铺 |
| `--limit N` | 限制每个店铺最多处理 `N` 条 |
| `--include-filled` | 包含已回填记录（强制重抓） |
| `--dry-run` | 仅抓取并输出 JSON 汇总，不回写数据库 |
| `--debug` | 调试模式（同 `.env` 中 `DEBUG=true`） |

### 日志输出规则

日志文件按「日期-当日运行序号」独立保存为 `logs/app_YYYY-MM-DD-01.log`、`logs/app_YYYY-MM-DD-02.log`…（保留 14 天）；定时任务启动器日志位于 `logs/launcher_YYYY-MM-DD-01.log`…。

- **正式运行模式**（默认）：
  - 终端与日志文件均为 `INFO` 级别；
  - 每个店铺仅在每累计处理满 **100 条** 时输出一条进度日志；
  - 每次遇到验证码（含重试、刷新或滑块/点选切换）仅输出 **1 条** 摘要日志；
  - 批处理开始、结束及真实错误/熔断事件正常记录。
- **调试模式**（`--debug` 或 `DEBUG=true`）：
  - 输出 `DEBUG` 级完整日志，包含逐条完成明细、批次冷却、CSR 兜底与每次验证码求解过程。

---

## 配置 Windows 每日定时任务

项目提供 PowerShell 5.1 兼容的定时任务管理脚本 `scripts/install_schedule.ps1`，默认读取 `.env` 中的 `SCHEDULE_TIME`（未配置时默认 **`13:00`**，即每天下午 1 点），以当前用户交互式会话（无需管理员权限，确保 `ego-browser` 可正常读取当前用户 Profile 与 Cookie）静默拉起 `scripts/run_daily.ps1`。

```powershell
# 1. 预览生效配置（不改动系统计划任务）
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install_schedule.ps1 -DryRun

# 2. 注册或更新每日计划任务（按 .env 中 SCHEDULE_TIME，默认 13:00）
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install_schedule.ps1

# 3. 临时指定其他时间注册（优先级：命令行 -Time > 系统环境变量 > .env > 默认 13:00）
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install_schedule.ps1 -Time 13:30

# 4. 查看已注册计划任务的状态、下次运行时间与上次退出码
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install_schedule.ps1 -Status

# 5. 移除计划任务
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install_schedule.ps1 -Uninstall
```

> 修改 `.env` 中的 `SCHEDULE_TIME` 后，重新执行一次 `scripts\install_schedule.ps1` 即可刷新计划任务触发时间。

---

## 数据语义与并发保护

- **原子回写**：每条记录在同一短事务内原子更新 5 个目标字段（`aftersale_information`、`aftersale_image`、`product_name`、`product_id`、`item_id`）及 `updated_at`。
- **严格空值语义**：
  - 买家未填写售后说明或占位符（`-` / `--` / `无` / `暂无` / 空白）时，`aftersale_information` 保持 **`NULL`**（不写空串或空格）。
  - 售后无买家凭证与聊天图片时，`aftersale_image` 保持 **`NULL`**（不写空 JSON 数组 `"[]"`）；有图时存为 JSON URL 数组。
  - 页面关键元素缺失、单号校验不匹配或登录失效时直接抛出异常，绝不静默写空覆盖。
- **未抓取判定**：因售后内容与图片允许合法为 `NULL`，默认查询以 `(product_name IS NULL OR product_id IS NULL OR item_id IS NULL)` 判定待抓取记录，避免重复抓取。
- **防重入保护**：`run` 命令通过 `runtime/daily_job.run.lock` 文件锁与计划任务 `IgnoreNew` 双重防重入，若上一轮任务仍在运行则自动跳过本次触发。

---

## 开发与测试

运行全部离线单元测试（不依赖真实网络、数据库与浏览器窗口）：

```powershell
.\.venv\Scripts\pytest.exe -v
```

### 安全注意事项

- `.env`、`config/shops.yaml`、`logs/`、`runtime/`、`screenshots/` 均已加入 `.gitignore`，严禁将私钥、数据库密码、VLM API Key 与飞书 Webhook Secret 提交至代码仓库。
- SSH 隧道强制校验 `known_hosts`，请勿关闭主机指纹校验。
