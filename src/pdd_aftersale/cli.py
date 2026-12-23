"""命令行入口：提供环境自检、SSH+PG 只读自检、ego-browser Bridge 自检及批处理调度。"""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import json
import os
import re
import sys
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Sequence

from filelock import FileLock, Timeout
from loguru import logger

from pdd_aftersale.browser import EgoBridgeClient, SliderSolver, VisionClickSolver, detect_image_mime
from pdd_aftersale.config import Settings, ShopConfig, load_shops_config
from pdd_aftersale.db import run_db_self_check
from pdd_aftersale.notify import FeishuNotifier
from pdd_aftersale.scraper import CaptchaHandler, PddLoginManager, run_daily_batch


LOG_RETENTION_DAYS = 14


def _allocate_run_log_path(
    log_dir: Path,
    *,
    today: date | None = None,
    prefix: str = "app",
) -> Path:
    """按「日期-当日运行序号」原子分配本次运行的独立日志文件（如 app_2026-12-22-01.log）。"""
    log_dir.mkdir(parents=True, exist_ok=True)
    date_str = (today or date.today()).isoformat()
    pattern = re.compile(rf"^{re.escape(prefix)}_{re.escape(date_str)}-(\d+)\.log$")

    max_seq = 0
    for entry in log_dir.iterdir():
        if not entry.is_file():
            continue
        match = pattern.match(entry.name)
        if match:
            max_seq = max(max_seq, int(match.group(1)))

    seq = max_seq + 1
    while True:
        candidate = log_dir / f"{prefix}_{date_str}-{seq:02d}.log"
        try:
            fd = os.open(str(candidate), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            return candidate
        except FileExistsError:
            seq += 1


def _cleanup_expired_logs(
    log_dir: Path,
    *,
    retention_days: int = LOG_RETENTION_DAYS,
    today: date | None = None,
    prefix: str = "app",
) -> int:
    """清理超过保留天数的历史日志文件（兼容旧版按天与新版按次命名）。"""
    if not log_dir.is_dir() or retention_days < 0:
        return 0
    cutoff = (today or date.today()) - timedelta(days=retention_days)
    pattern = re.compile(rf"^{re.escape(prefix)}_(\d{{4}}-\d{{2}}-\d{{2}})(?:-\d+)?\.log$")
    removed = 0
    for entry in log_dir.iterdir():
        if not entry.is_file():
            continue
        match = pattern.match(entry.name)
        if not match:
            continue
        try:
            file_date = date.fromisoformat(match.group(1))
        except ValueError:
            continue
        if file_date < cutoff:
            try:
                entry.unlink()
                removed += 1
            except OSError:
                pass
    return removed


def _setup_logging(settings: Settings, debug: bool = False) -> Path:
    settings.log_dir.mkdir(parents=True, exist_ok=True)
    _cleanup_expired_logs(settings.log_dir, retention_days=LOG_RETENTION_DAYS)
    log_path = _allocate_run_log_path(settings.log_dir)
    logger.remove()
    logger.add(
        log_path,
        level="DEBUG" if debug else "INFO",
        encoding="utf-8",
    )
    # Windows 定时任务通过 pythonw.exe 无控制台运行时 sys.stderr 为 None，需跳过控制台 sink
    if sys.stderr is not None:
        logger.add(
            sys.stderr,
            level="DEBUG" if debug else "INFO",
            format="<green>{time:YYYY-MM-DD HH:mm:ss}</green> | <level>{level:<7}</level> | {message}",
        )
    return log_path


async def _cmd_db_check(settings: Settings) -> int:
    result = await run_db_self_check(settings)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


async def _cmd_feishu_check(settings: Settings) -> int:
    notifier = FeishuNotifier(settings)
    if not notifier.enabled:
        raise RuntimeError("飞书告警未启用，请检查 .env 中的 FEISHU_ALERT_ENABLED 与 FEISHU_WEBHOOK_URL")
    ok = await notifier.send_card(
        title="拼多多售后信息抓取 - 连通性自检",
        markdown_lines=[
            "- 状态：**飞书 Webhook + 加签校验连通正常**",
            f"- 当前目标表：`{settings.rpa_db_schema}.{settings.rpa_db_table}`",
            f"- 最大并行数：`{settings.max_concurrency}`",
        ],
        template="green",
    )
    print(json.dumps({"ok": ok}, ensure_ascii=False, indent=2))
    return 0 if ok else 1


async def _cmd_ego_check(settings: Settings, test_space: bool) -> int:
    async with EgoBridgeClient(settings) as client:
        health = await client.health()
        profile_list = await client.profiles()
        existing_spaces = await client.list_task_spaces()

        report: dict[str, object] = {
            "health": health,
            "profiles": profile_list,
            "existing_spaces_count": len(existing_spaces),
        }

        if test_space:
            space_name = "pdd-aftersale-poc-check"
            space_info = await client.ensure_space(space_name)
            await client.goto(space_name, "about:blank")
            page_url = await client.url(space_name)
            finish_info = await client.finish_space(space_name, keep=[])
            report["space_smoke"] = {
                "created": space_info,
                "url": page_url,
                "finished": finish_info,
            }

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def _get_foreground_window_info() -> dict[str, Any]:
    """读取当前 Windows 前台窗口句柄与标题，用于检测后台操作是否抢焦点。"""
    if sys.platform != "win32":
        return {"hwnd": 0, "title": ""}
    user32 = ctypes.windll.user32
    hwnd = int(user32.GetForegroundWindow())
    length = int(user32.GetWindowTextLengthW(hwnd))
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    return {"hwnd": hwnd, "title": buf.value}


async def _cmd_ego_parallel_check(settings: Settings, target_url: str) -> int:
    shops = load_shops_config(settings.shops_config_path)
    if not shops:
        raise RuntimeError(f"在 {settings.shops_config_path} 中未找到已启用的店铺配置")

    fg_before_init = _get_foreground_window_info()
    started_at = time.perf_counter()

    async with EgoBridgeClient(settings) as client:
        # 阶段 1：串行错峰创建 6 个店铺 Space，并立即通过 CDP 最小化窗口
        init_infos: dict[str, dict[str, Any]] = {}
        try:
            for shop in shops:
                space_name = f"{shop.space_name}-check"
                init_infos[shop.shop_id] = await client.ensure_space(
                    space_name, profile_id=shop.profile_id, minimize=True
                )

            fg_after_init = _get_foreground_window_info()
            fg_scrape_samples: list[dict[str, Any]] = []

            # 阶段 2：在全部最小化状态下，6 路真正并行访问页面并验证登录态与焦点零变化
            async def _scrape_one(shop: ShopConfig) -> dict[str, Any]:
                t0 = time.perf_counter()
                space_name = f"{shop.space_name}-check"
                info = init_infos[shop.shop_id]
                try:
                    await client.goto(space_name, target_url)
                    fg_scrape_samples.append(_get_foreground_window_info())
                    final_url = await client.url(space_name)
                    page_title = await client.title(space_name)
                    fg_scrape_samples.append(_get_foreground_window_info())
                    is_login_page = any(
                        kw in final_url.lower() for kw in ("login", "passport", "signin")
                    )
                    return {
                        "shop_id": shop.shop_id,
                        "shop_name": shop.shop_name,
                        "profile_id": shop.profile_id,
                        "space_id": info.get("spaceId"),
                        "minimized": info.get("minimized"),
                        "ok": True,
                        "final_url": final_url,
                        "title": page_title,
                        "login_ok": not is_login_page,
                        "elapsed_sec": round(time.perf_counter() - t0, 2),
                    }
                except Exception as exc:
                    return {
                        "shop_id": shop.shop_id,
                        "shop_name": shop.shop_name,
                        "profile_id": shop.profile_id,
                        "space_id": info.get("spaceId"),
                        "minimized": info.get("minimized"),
                        "ok": False,
                        "error": str(exc),
                        "elapsed_sec": round(time.perf_counter() - t0, 2),
                    }

            results = await asyncio.gather(*(_scrape_one(shop) for shop in shops))
            fg_after_scrape = _get_foreground_window_info()
        finally:
            for shop in shops:
                if shop.shop_id in init_infos:
                    try:
                        await client.finish_space(f"{shop.space_name}-check", keep=[])
                    except Exception as exc:
                        logger.warning("清理 Space 失败: {}", exc)

    scrape_focus_changed = any(
        sample["hwnd"] != fg_after_init["hwnd"] for sample in [*fg_scrape_samples, fg_after_scrape]
    )

    report = {
        "total_shops": len(shops),
        "success_count": sum(1 for r in results if r.get("ok")),
        "login_ok_count": sum(1 for r in results if r.get("login_ok")),
        "total_elapsed_sec": round(time.perf_counter() - started_at, 2),
        "foreground_focus": {
            "before_init": fg_before_init,
            "after_init_and_minimize": fg_after_init,
            "after_parallel_scrape": fg_after_scrape,
            "changed_during_init": fg_after_init["hwnd"] != fg_before_init["hwnd"],
            "changed_during_parallel_scrape": scrape_focus_changed,
        },
        "results": results,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["success_count"] == len(shops) else 1


def _cmd_env_check() -> int:
    solver = SliderSolver()
    track = solver.build_human_track(start_x=10.0, start_y=20.0, distance_x=120.0)
    print(
        json.dumps(
            {
                "ok": True,
                "python": sys.version,
                "slider_solver_ready": True,
                "sample_track_points": len(track),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


async def _cmd_vision_check(
    settings: Settings, image_path: str, instruction: str, crop: str | None = None
) -> int:
    import io

    from PIL import Image

    solver = VisionClickSolver(settings)
    path = Path(image_path)
    if not path.is_file():
        raise FileNotFoundError(f"未找到待识别图片: {path}")
    if not solver.is_configured:
        raise RuntimeError(
            "多模态大模型未配置，请检查 .env 中的 VLM_API_KEY / VLM_BASE_URL / VLM_MODEL"
        )
    image_bytes = path.read_bytes()
    mime = detect_image_mime(
        image_bytes,
        fallback="image/jpeg" if path.suffix.lower() in (".jpg", ".jpeg") else "image/png",
    )
    crop_offset = (0, 0)
    with Image.open(io.BytesIO(image_bytes)) as img:
        img_w, img_h = img.size
        target_w, target_h = img_w, img_h
        if crop:
            # 支持 --crop x,y,w,h 裁切出验证码题面区域，并严格校验范围防止黑边补齐偏移坐标
            parts = [p.strip() for p in crop.split(",")]
            if len(parts) != 4:
                raise ValueError(f"--crop 格式应为 x,y,w,h，当前为: {crop!r}")
            try:
                x, y, w, h = (int(float(v)) for v in parts)
            except ValueError as exc:
                raise ValueError(f"--crop 参数必须为数字: {crop!r}") from exc
            if w <= 0 or h <= 0:
                raise ValueError(f"--crop 宽高必须大于 0: w={w}, h={h}")
            if x < 0 or y < 0 or x + w > img_w or y + h > img_h:
                raise ValueError(
                    f"--crop 区域 ({x}, {y}, {w}, {h}) 超出图片尺寸 ({img_w}x{img_h})"
                )
            buf = io.BytesIO()
            img.crop((x, y, x + w, y + h)).save(buf, format="PNG")
            image_bytes = buf.getvalue()
            mime = "image/png"
            crop_offset = (x, y)
            target_w, target_h = w, h

    started = time.perf_counter()
    point = await solver.solve(image_bytes, instruction, mime=mime)
    point_px = {
        "x": round(point.x_ratio * target_w, 1),
        "y": round(point.y_ratio * target_h, 1),
    }
    output: dict[str, Any] = {
        "ok": True,
        "image": str(path),
        "instruction": instruction,
        "model": solver.model,
        "point_ratio": point.to_dict(),
        "point_px": point_px,
        "elapsed_sec": round(time.perf_counter() - started, 2),
    }
    if crop:
        output["page_point_px"] = {
            "x": round(crop_offset[0] + point_px["x"], 1),
            "y": round(crop_offset[1] + point_px["y"], 1),
        }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


async def _cmd_login(
    settings: Settings,
    shop_ids: list[str] | None = None,
    force: bool = False,
    debug: bool = False,
) -> int:
    shops = load_shops_config(settings.shops_config_path)
    if shop_ids:
        filter_set = set(shop_ids)
        shops = [s for s in shops if s.shop_id in filter_set]
    if not shops:
        raise RuntimeError(f"未匹配到任何已启用的店铺配置 ({settings.shops_config_path})")

    started_at = time.perf_counter()
    solver = SliderSolver()
    captcha_handler = CaptchaHandler(solver=solver, settings=settings, debug=debug)
    login_manager = PddLoginManager(captcha_handler=captcha_handler, debug=debug)
    sem = asyncio.Semaphore(settings.max_concurrency)
    init_lock = asyncio.Lock()

    async def _login_one(shop: ShopConfig) -> dict[str, Any]:
        t0 = time.perf_counter()
        space_name = f"{shop.space_name}-login"
        async with sem:
            async with EgoBridgeClient(settings, rpc_timeout=90.0) as client:
                space_opened = False
                try:
                    async with init_lock:
                        await client.ensure_space(
                            space_name,
                            profile_id=shop.profile_id,
                            minimize=(not debug),
                        )
                        space_opened = True
                        await client.deny_permissions(
                            space_name, origin="https://mms.pinduoduo.com"
                        )
                        await asyncio.sleep(0.3)

                    res = await login_manager.ensure_shop_logged_in(
                        client,
                        space_name,
                        shop,
                        page_label="p1",
                        force=force,
                    )
                    if not debug:
                        try:
                            await client.minimize_window(space_name, page="p1")
                        except Exception:
                            pass
                    return {
                        "shop_id": shop.shop_id,
                        "shop_name": shop.shop_name,
                        "profile_id": shop.profile_id,
                        "ok": True,
                        "already_logged_in": res.already_logged_in,
                        "final_url": res.final_url,
                        "captcha_solved": res.captcha_solved,
                        "elapsed_sec": round(time.perf_counter() - t0, 2),
                    }
                except Exception as exc:
                    logger.error("[{}] 登录流程失败: {}", shop.shop_name, exc)
                    return {
                        "shop_id": shop.shop_id,
                        "shop_name": shop.shop_name,
                        "profile_id": shop.profile_id,
                        "ok": False,
                        "already_logged_in": False,
                        "error": str(exc),
                        "elapsed_sec": round(time.perf_counter() - t0, 2),
                    }
                finally:
                    if space_opened:
                        try:
                            await client.finish_space(space_name, keep=[])
                        except Exception as exc:
                            logger.warning("[{}] 清理登录 Space 失败: {}", shop.shop_name, exc)

    results = list(await asyncio.gather(*(_login_one(shop) for shop in shops)))
    success_count = sum(1 for r in results if r.get("ok"))
    already_count = sum(1 for r in results if r.get("ok") and r.get("already_logged_in"))
    logged_in_count = success_count - already_count
    failed_count = len(results) - success_count
    report = {
        "total_shops": len(shops),
        "success_count": success_count,
        "already_logged_in_count": already_count,
        "logged_in_count": logged_in_count,
        "failed_count": failed_count,
        "total_elapsed_sec": round(time.perf_counter() - started_at, 2),
        "results": results,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if failed_count == 0 else 1


async def _cmd_run(
    settings: Settings,
    dt_str: str | None = None,
    all_dates: bool = False,
    shop_ids: list[str] | None = None,
    limit: int | None = None,
    include_filled: bool = False,
    dry_run: bool = False,
    debug: bool = False,
) -> int:
    target_date = date.fromisoformat(dt_str) if dt_str else None
    settings.runtime_dir.mkdir(parents=True, exist_ok=True)
    lock_path = settings.runtime_dir / "daily_job.run.lock"
    lock = FileLock(str(lock_path), timeout=0)
    try:
        with lock:
            logger.info("已获取任务防重入锁: {}", lock_path)
            report = await run_daily_batch(
                settings=settings,
                target_date=target_date,
                all_dates=all_dates,
                shop_ids=shop_ids,
                limit_per_shop=limit,
                include_filled=include_filled,
                dry_run=dry_run,
                debug=debug,
            )
            print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
            return 0 if report.total_failed == 0 else 1
    except Timeout:
        logger.warning("检测到已有任务实例正在运行 ({})，本次定时触发自动跳过", lock_path)
        return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pdd-aftersale",
        description="拼多多售后与订单商品信息后台 6 并行抓取工具",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("env-check", help="验证 Python 3.11、ddddocr 及核心依赖初始化")
    sub.add_parser("db-check", help="执行 SSH 隧道与 PostgreSQL 只读身份自检")
    sub.add_parser("feishu-check", help="发送一条飞书测试卡片验证 Webhook 与加签配置")

    vision_parser = sub.add_parser(
        "vision-check",
        help="用多模态大模型识别单张点选类验证码截图，验证 VLM 连通性与坐标定位精度",
    )
    vision_parser.add_argument("--image", required=True, help="验证码截图路径（题面图片或整页截图）")
    vision_parser.add_argument(
        "--instruction",
        required=True,
        help="验证码题面文字，如：请点击最小绿色球体",
    )
    vision_parser.add_argument(
        "--crop",
        default=None,
        help="可选：裁切验证码题面区域 x,y,w,h（像素），避免整页截图拉低定位精度",
    )

    ego_parser = sub.add_parser("ego-check", help="验证 ego-browser 常驻 Bridge 与本机 Profiles")
    ego_parser.add_argument(
        "--test-space",
        action="store_true",
        help="额外创建并销毁一个临时 TaskSpace 以验证端到端控制闭环",
    )

    parallel_parser = sub.add_parser(
        "ego-parallel-check",
        help="并发验证 config/shops.yaml 中全部店铺的独立 Profile Space、登录态与后台不抢焦点",
    )
    parallel_parser.add_argument(
        "--url",
        default="https://mms.pinduoduo.com/home",
        help="只读探测目标地址（默认拼多多商家后台首页）",
    )

    login_parser = sub.add_parser(
        "login",
        help="使用 config/shops.yaml 中的账号密码登录指定或全部启用店铺（已登录店铺默认跳过）",
    )
    login_parser.add_argument(
        "--shop-id",
        action="append",
        dest="shop_ids",
        help="仅登录指定 shop_id（可重复传入多个），留空处理全部启用店铺",
    )
    login_parser.add_argument(
        "--force",
        action="store_true",
        help="直接访问登录页尝试登录，跳过首页登录态预检",
    )
    login_parser.add_argument(
        "--debug",
        action="store_true",
        help="调试模式：不最小化浏览器窗口并输出 DEBUG 级日志（也可在 .env 设置 DEBUG=true）",
    )

    run_parser = sub.add_parser("run", help="执行每日定时抓取主流程（默认抓昨天，支持指定日期）")
    run_parser.add_argument(
        "--dt",
        default=None,
        help="指定业务日期 (YYYY-MM-DD)，留空默认昨天",
    )
    run_parser.add_argument(
        "--all-dates",
        action="store_true",
        help="不限业务日期，按最新日期倒序拉取未抓取记录（配合 --limit 可用于跨天补数/压测）",
    )
    run_parser.add_argument(
        "--shop-id",
        action="append",
        dest="shop_ids",
        help="仅运行指定 shop_id（可重复传入多个），留空运行全部启用店铺",
    )
    run_parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="限制每个店铺最多处理的条数（调试/小批量验证用）",
    )
    run_parser.add_argument(
        "--include-filled",
        action="store_true",
        help="包含已回填过的记录（强制重抓）",
    )
    run_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="仅抓取并输出结果，不写回数据库",
    )
    run_parser.add_argument(
        "--debug",
        action="store_true",
        help="调试模式：不最小化浏览器窗口、输出 DEBUG 级日志并屏蔽飞书推送（也可在 .env 设置 DEBUG=true）",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    settings = Settings()
    debug_flag = bool(getattr(args, "debug", False)) or settings.debug
    _setup_logging(settings, debug=debug_flag)

    try:
        if args.command == "env-check":
            return _cmd_env_check()
        if args.command == "db-check":
            return asyncio.run(_cmd_db_check(settings))
        if args.command == "feishu-check":
            return asyncio.run(_cmd_feishu_check(settings))
        if args.command == "vision-check":
            return asyncio.run(
                _cmd_vision_check(settings, args.image, args.instruction, crop=args.crop)
            )
        if args.command == "ego-check":
            return asyncio.run(_cmd_ego_check(settings, test_space=args.test_space))
        if args.command == "ego-parallel-check":
            return asyncio.run(_cmd_ego_parallel_check(settings, target_url=args.url))
        if args.command == "login":
            return asyncio.run(
                _cmd_login(
                    settings,
                    shop_ids=args.shop_ids,
                    force=args.force,
                    debug=debug_flag,
                )
            )
        if args.command == "run":
            return asyncio.run(
                _cmd_run(
                    settings,
                    dt_str=args.dt,
                    all_dates=args.all_dates,
                    shop_ids=args.shop_ids,
                    limit=args.limit,
                    include_filled=args.include_filled,
                    dry_run=args.dry_run,
                    debug=debug_flag,
                )
            )
        return 1
    except Exception:
        logger.exception("命令 {} 执行异常退出", args.command)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
