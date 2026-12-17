"""6 店铺并行定时抓取调度器（按店分片、独立熔断、短事务回写与飞书汇总）。"""

from __future__ import annotations

import asyncio
import random
import time
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from typing import Any

from loguru import logger

from pdd_aftersale.browser import EgoBridgeClient, SliderSolver
from pdd_aftersale.config import Settings, ShopConfig, load_shops_config
from pdd_aftersale.db import AftersaleRepository, AftersaleTaskRow, DatabaseManager
from pdd_aftersale.notify import FeishuNotifier
from pdd_aftersale.scraper.captcha import CaptchaFailedError, CaptchaHandler
from pdd_aftersale.scraper.pdd_pages import (
    PddShopScraper,
    ShopLoginExpiredError,
    SilentRateLimitError,
)


@dataclass
class ShopRunStats:
    """单店铺执行统计。"""

    shop_id: str
    shop_name: str
    profile_id: str
    pending_count: int = 0
    succeeded: int = 0
    failed: int = 0
    sku_cache_preloaded: int = 0
    sku_cache_hits: int = 0
    order_page_queries: int = 0
    rate_limit_waits: int = 0
    rate_limit_wait_sec: float = 0.0
    aborted_reason: str | None = None
    elapsed_sec: float = 0.0
    sample_results: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class BatchRunReport:
    """整批次 6 店铺并行汇总报告。"""

    target_date: str
    table: str
    dry_run: bool
    total_pending: int
    total_succeeded: int
    total_failed: int
    total_elapsed_sec: float
    shops: list[ShopRunStats]

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_date": self.target_date,
            "table": self.table,
            "dry_run": self.dry_run,
            "total_pending": self.total_pending,
            "total_succeeded": self.total_succeeded,
            "total_failed": self.total_failed,
            "total_elapsed_sec": self.total_elapsed_sec,
            "shops": [asdict(s) for s in self.shops],
        }


PRODUCTION_LOG_EVERY = 100


def default_target_date() -> date:
    """默认抓取昨天的售后记录。"""
    return date.today() - timedelta(days=1)


async def _run_single_shop(
    shop: ShopConfig,
    rows: list[AftersaleTaskRow],
    repo: AftersaleRepository,
    notifier: FeishuNotifier,
    captcha_handler: CaptchaHandler,
    settings: Settings,
    dry_run: bool,
    debug: bool,
    sem: asyncio.Semaphore,
    init_lock: asyncio.Lock,
) -> ShopRunStats:
    stats = ShopRunStats(
        shop_id=shop.shop_id,
        shop_name=shop.shop_name,
        profile_id=shop.profile_id,
        pending_count=len(rows),
    )
    if not rows:
        (logger.info if debug else logger.debug)("[{}] 待抓取 0 条，跳过打开浏览器空间", shop.shop_name)
        return stats

    t0 = time.perf_counter()
    async with sem:
        # 预加载该店铺同表历史已抓过的 SKU 映射，大幅减少订单页重复查询
        initial_sku_cache = await repo.load_sku_cache_for_shop(shop.shop_id)
        stats.sku_cache_preloaded = len(initial_sku_cache)
        (logger.info if debug else logger.debug)(
            "[{}] 预加载历史 SKU 缓存 {} 条", shop.shop_name, stats.sku_cache_preloaded
        )

        # 每家店铺独享 1 个 ego-browser nodejs Bridge 进程，彻底消除单进程内的 lock/session 串行排队
        async with EgoBridgeClient(settings, rpc_timeout=90.0) as client:
            scraper = PddShopScraper(
                client=client,
                shop=shop,
                captcha_handler=captcha_handler,
                debug=debug,
                initial_sku_cache=initial_sku_cache,
            )
            consecutive_failures = 0
            rate_limit_streak = 0
            backoff_schedule = settings.parse_rate_limit_backoff_schedule()
            try:
                async with init_lock:
                    await scraper.open()
                    await asyncio.sleep(0.3)

                idx = 1
                while idx <= len(rows):
                    row = rows[idx - 1]
                    try:
                        scraped = await _scrape_row_with_retry(scraper, row, debug=debug)
                        if not dry_run:
                            await repo.update_scraped_result(row.row_id, scraped)

                        stats.succeeded += 1
                        consecutive_failures = 0
                        rate_limit_streak = 0
                        if len(stats.sample_results) < 5:
                            stats.sample_results.append(
                                {
                                    "row_id": row.row_id,
                                    "aftersale_id": row.aftersale_id,
                                    "order_id": row.order_id,
                                    "aftersale_information": scraped.aftersale_information,
                                    "aftersale_image": scraped.aftersale_image_json,
                                    "product_name": scraped.product_name,
                                    "product_id": scraped.product_id,
                                    "item_id": scraped.item_id,
                                }
                            )
                        if debug:
                            logger.info(
                                "[{}] ({}/{}) 完成 aftersale={} order={} item_id={} product_id={} imgs={}",
                                shop.shop_name,
                                idx,
                                len(rows),
                                row.aftersale_id,
                                row.order_id,
                                scraped.item_id,
                                scraped.product_id,
                                len(scraped.aftersale_images),
                            )
                    except SilentRateLimitError as exc:
                        if rate_limit_streak < len(backoff_schedule):
                            base_wait = backoff_schedule[rate_limit_streak]
                            # 附加 0~10% 随机抖动，防止多家店铺在同一秒齐醒再次撞墙
                            wait_sec = round(base_wait * random.uniform(1.0, 1.1), 1)
                            rate_limit_streak += 1
                            stats.rate_limit_waits += 1
                            stats.rate_limit_wait_sec = round(stats.rate_limit_wait_sec + wait_sec, 1)
                            logger.warning(
                                "[{}] ({}/{}) 触发售后静默频控 ({})，第 {}/{} 次指数退避冷却 {}s 后原位续跑...",
                                shop.shop_name,
                                idx,
                                len(rows),
                                row.aftersale_id,
                                rate_limit_streak,
                                len(backoff_schedule),
                                wait_sec,
                            )
                            await asyncio.sleep(wait_sec)
                            continue  # 原位重试当前记录，不递增 idx

                        remaining = len(rows) - idx + 1
                        stats.failed += remaining
                        stats.aborted_reason = (
                            f"静默频控连续退避 {len(backoff_schedule)} 轮仍未恢复，熔断本店铺: {exc}"
                        )
                        logger.error("[{}] {}", shop.shop_name, stats.aborted_reason)
                        await notifier.send_alert(
                            title=f"静默频控退避后仍未恢复 - {shop.shop_name}",
                            detail=(
                                f"- 店铺ID：`{shop.shop_id}`\n"
                                f"- 已执行退避阶梯：`{backoff_schedule}` 秒\n"
                                f"- 触发单号：`{row.aftersale_id}`\n"
                                f"- 剩余未处理：{remaining} 条"
                            ),
                            dedup_key=f"rate_limit_exhausted:{shop.shop_id}",
                        )
                        break
                    except ShopLoginExpiredError as exc:
                        stats.failed += len(rows) - idx + 1
                        stats.aborted_reason = str(exc)
                        logger.error("[{}] 登录失效，终止本店铺任务: {}", shop.shop_name, exc)
                        await notifier.send_alert(
                            title=f"店铺登录态失效 - {shop.shop_name}",
                            detail=(
                                f"- 店铺ID：`{shop.shop_id}`\n"
                                f"- Profile：`{shop.profile_id}`\n"
                                f"- 错误详情：{exc}\n"
                                f"- 剩余未处理：{len(rows) - idx + 1} 条"
                            ),
                            dedup_key=f"login_expired:{shop.shop_id}",
                        )
                        break
                    except CaptchaFailedError as exc:
                        stats.failed += len(rows) - idx + 1
                        stats.aborted_reason = str(exc)
                        logger.error("[{}] 验证码连续失败，熔断本店铺任务: {}", shop.shop_name, exc)
                        await notifier.send_alert(
                            title=f"验证码失败 - {shop.shop_name}",
                            detail=(
                                f"- 店铺ID：`{shop.shop_id}`\n"
                                f"- 触发单号：`{row.aftersale_id}` / `{row.order_id}`\n"
                                f"- 错误详情：{exc}\n"
                                f"- 剩余未处理：{len(rows) - idx + 1} 条"
                            ),
                            dedup_key=f"captcha_failed:{shop.shop_id}",
                        )
                        break
                    except Exception as exc:
                        if "browser permission prompt" in str(exc).lower():
                            stats.failed += len(rows) - idx + 1
                            stats.aborted_reason = "触发浏览器权限弹窗，需人工在对应 Profile 点一次拒绝"
                            logger.error("[{}] 触发浏览器权限弹窗，终止本店铺任务: {}", shop.shop_name, exc)
                            await notifier.send_alert(
                                title=f"触发浏览器权限弹窗 - {shop.shop_name}",
                                detail=(
                                    f"- 店铺ID：`{shop.shop_id}`\n"
                                    f"- Profile：`{shop.profile_id}`\n"
                                    f"- 处理方式：请在 ego-lite 对应窗口点一次「拒绝」（后续永久记住不再弹出）\n"
                                    f"- 剩余未处理：{len(rows) - idx + 1} 条"
                                ),
                                dedup_key=f"perm_prompt:{shop.shop_id}",
                            )
                            break
                        stats.failed += 1
                        consecutive_failures += 1
                        logger.exception(
                            "[{}] ({}/{}) 处理失败 aftersale={} order={}: {}",
                            shop.shop_name,
                            idx,
                            len(rows),
                            row.aftersale_id,
                            row.order_id,
                            exc,
                        )
                        if consecutive_failures >= settings.max_consecutive_failures:
                            remaining = len(rows) - idx
                            stats.failed += remaining
                            stats.aborted_reason = (
                                f"连续失败 {consecutive_failures} 次触发熔断，最近错误: {exc}"
                            )
                            logger.error("[{}] {}", shop.shop_name, stats.aborted_reason)
                            await notifier.send_alert(
                                title=f"连续失败熔断 - {shop.shop_name}",
                                detail=(
                                    f"- 店铺ID：`{shop.shop_id}`\n"
                                    f"- 连续失败次数：{consecutive_failures}\n"
                                    f"- 最近错误：{exc}\n"
                                    f"- 剩余跳过：{remaining} 条"
                                ),
                                dedup_key=f"circuit_break:{shop.shop_id}",
                            )
                            break

                    if not debug and idx % PRODUCTION_LOG_EVERY == 0 and idx < len(rows):
                        logger.info(
                            "[{}] 抓取进度 ({}/{}) 成功={} 失败={} 耗时={:.1f}s",
                            shop.shop_name,
                            idx,
                            len(rows),
                            stats.succeeded,
                            stats.failed,
                            time.perf_counter() - t0,
                        )

                    if idx < len(rows):
                        # 批次冷却：每完成 N 条额外休息一段随机时间以降低长跑频控风险
                        if (
                            settings.batch_cooldown_every > 0
                            and idx % settings.batch_cooldown_every == 0
                            and settings.batch_cooldown_max > 0
                        ):
                            cooldown = random.uniform(
                                settings.batch_cooldown_min, settings.batch_cooldown_max
                            )
                            (logger.info if debug else logger.debug)(
                                "[{}] 已处理 {}/{} 条，执行防风控批次冷却 {:.1f}s...",
                                shop.shop_name,
                                idx,
                                len(rows),
                                cooldown,
                            )
                            await asyncio.sleep(cooldown)
                        elif settings.scrape_delay_max > 0:
                            delay = random.uniform(settings.scrape_delay_min, settings.scrape_delay_max)
                            await asyncio.sleep(delay)

                    idx += 1

                if stats.aborted_reason is None:
                    logger.info(
                        "[{}] 抓取完成 ({}/{}) 成功={} 失败={} 耗时={:.1f}s",
                        shop.shop_name,
                        stats.succeeded + stats.failed,
                        len(rows),
                        stats.succeeded,
                        stats.failed,
                        time.perf_counter() - t0,
                    )
            except ShopLoginExpiredError as exc:
                stats.failed = len(rows)
                stats.aborted_reason = str(exc)
                logger.error("[{}] 初始化阶段登录失效: {}", shop.shop_name, exc)
                await notifier.send_alert(
                    title=f"店铺登录态失效 - {shop.shop_name}",
                    detail=f"- 店铺ID：`{shop.shop_id}`\n- Profile：`{shop.profile_id}`\n- 详情：{exc}",
                    dedup_key=f"login_expired:{shop.shop_id}",
                )
            except CaptchaFailedError as exc:
                stats.failed = len(rows)
                stats.aborted_reason = str(exc)
                logger.error("[{}] 初始化阶段验证码连续失败，熔断本店铺任务: {}", shop.shop_name, exc)
                await notifier.send_alert(
                    title=f"验证码失败 - {shop.shop_name}",
                    detail=f"- 店铺ID：`{shop.shop_id}`\n- Profile：`{shop.profile_id}`\n- 详情：{exc}",
                    dedup_key=f"captcha_failed:{shop.shop_id}",
                )
            except Exception as exc:
                stats.failed = max(stats.failed, len(rows) - stats.succeeded)
                stats.aborted_reason = f"店铺初始化/执行异常: {exc}"
                logger.exception("[{}] 店铺 Worker 异常退出: {}", shop.shop_name, exc)
                await notifier.send_alert(
                    title=f"店铺抓取异常 - {shop.shop_name}",
                    detail=f"- 店铺ID：`{shop.shop_id}`\n- Profile：`{shop.profile_id}`\n- 详情：{exc}",
                    dedup_key=f"worker_error:{shop.shop_id}",
                )
            finally:
                stats.sku_cache_hits = scraper.sku_cache_hits
                stats.order_page_queries = scraper.order_page_queries
                await scraper.close()
                stats.elapsed_sec = round(time.perf_counter() - t0, 2)

    return stats


async def _scrape_row_with_retry(scraper: PddShopScraper, row: AftersaleTaskRow, *, debug: bool = False):
    """单条记录非致命瞬时异常（如超时）自动重试 1 次；静默频控直接交上层做退避冷却。"""
    for attempt in range(2):
        try:
            return await scraper.scrape_row(row)
        except (ShopLoginExpiredError, CaptchaFailedError, SilentRateLimitError):
            raise
        except Exception as exc:
            if "browser permission prompt" in str(exc).lower():
                raise
            if attempt == 0:
                (logger.warning if debug else logger.debug)(
                    "[{}] 单条抓取瞬时失败将重试 (aftersale={}): {}",
                    scraper.shop.shop_name,
                    row.aftersale_id,
                    exc,
                )
                await asyncio.sleep(1.0)
                continue
            raise
    raise RuntimeError("unreachable")


async def run_daily_batch(
    settings: Settings,
    target_date: date | None = None,
    all_dates: bool = False,
    shop_ids: list[str] | None = None,
    limit_per_shop: int | None = None,
    include_filled: bool = False,
    dry_run: bool = False,
    debug: bool = False,
) -> BatchRunReport:
    """运行一次完整的多店铺并行抓取批处理，跑完清理全部 Space 与隧道后退出。"""
    run_date: date | None = None if all_dates else (target_date or default_target_date())
    date_label = "ALL_DATES" if run_date is None else run_date.isoformat()
    shops = load_shops_config(settings.shops_config_path)
    if shop_ids:
        filter_set = set(shop_ids)
        shops = [s for s in shops if s.shop_id in filter_set]
    if not shops:
        raise RuntimeError(f"未匹配到任何已启用的店铺配置 ({settings.shops_config_path})")

    # debug 模式下彻底禁止发送任何飞书告警与日报通知
    notifier = FeishuNotifier(settings, force_disable=debug)
    if debug:
        logger.info("当前为 debug 模式，已自动屏蔽飞书通知推送")
    started_at = time.perf_counter()

    async with DatabaseManager(settings) as db:
        repo = AftersaleRepository(db=db, settings=settings)
        logger.info(
            "开始批处理任务: dt={}, table={}, shops={}, limit_per_shop={}, dry_run={}, debug={}",
            date_label,
            repo.qualified_table,
            len(shops),
            limit_per_shop,
            dry_run,
            debug,
        )

        # 先并发拉取各店铺待抓取任务列表
        shop_rows_list = await asyncio.gather(
            *(
                repo.fetch_pending_for_shop(
                    shop_id=shop.shop_id,
                    target_date=run_date,
                    limit=limit_per_shop,
                    include_filled=include_filled,
                )
                for shop in shops
            )
        )
        total_pending = sum(len(rows) for rows in shop_rows_list)
        logger.info("日期 {} 共查询到待抓取售后记录 {} 条", date_label, total_pending)

        shop_stats: list[ShopRunStats] = []
        if total_pending == 0:
            shop_stats = [
                ShopRunStats(
                    shop_id=shop.shop_id,
                    shop_name=shop.shop_name,
                    profile_id=shop.profile_id,
                    pending_count=0,
                )
                for shop in shops
            ]
        else:
            solver = SliderSolver()
            captcha_handler = CaptchaHandler(solver=solver, settings=settings, debug=debug)
            sem = asyncio.Semaphore(settings.max_concurrency)
            init_lock = asyncio.Lock()

            shop_stats = list(
                await asyncio.gather(
                    *(
                        _run_single_shop(
                            shop=shop,
                            rows=rows,
                            repo=repo,
                            notifier=notifier,
                            captcha_handler=captcha_handler,
                            settings=settings,
                            dry_run=dry_run,
                            debug=debug,
                            sem=sem,
                            init_lock=init_lock,
                        )
                        for shop, rows in zip(shops, shop_rows_list, strict=True)
                    )
                )
            )

    total_elapsed = round(time.perf_counter() - started_at, 2)
    report = BatchRunReport(
        target_date=date_label,
        table=f"{settings.rpa_db_schema}.{settings.rpa_db_table}",
        dry_run=dry_run,
        total_pending=sum(s.pending_count for s in shop_stats),
        total_succeeded=sum(s.succeeded for s in shop_stats),
        total_failed=sum(s.failed for s in shop_stats),
        total_elapsed_sec=total_elapsed,
        shops=shop_stats,
    )

    logger.info(
        "批处理任务结束: dt={}, 待抓={}, 成功={}, 失败={}, 耗时={}s",
        report.target_date,
        report.total_pending,
        report.total_succeeded,
        report.total_failed,
        report.total_elapsed_sec,
    )

    # 推送飞书每日执行汇总
    summary_lines = [
        f"**业务日期**：`{report.target_date}` | **目标表**：`{report.table}`"
        + ("（DRY-RUN）" if dry_run else ""),
        f"**总计**：待抓 `{report.total_pending}` 条，成功 `{report.total_succeeded}` 条，失败 `{report.total_failed}` 条，耗时 `{report.total_elapsed_sec}s`",
        "---",
    ]
    for s in shop_stats:
        status_note = f" | 异常：{s.aborted_reason}" if s.aborted_reason else ""
        rl_note = f" | 频控退避 {s.rate_limit_waits} 次({s.rate_limit_wait_sec}s)" if s.rate_limit_waits else ""
        summary_lines.append(
            f"- **{s.shop_name}** (`{s.shop_id}`)：待抓 {s.pending_count} / 成功 {s.succeeded} / 失败 {s.failed} "
            f"| SKU缓存命中 {s.sku_cache_hits} / 订单查页 {s.order_page_queries}{rl_note} ({s.elapsed_sec}s){status_note}"
        )

    try:
        await notifier.send_daily_summary(
            summary_lines=summary_lines,
            has_error=(report.total_failed > 0 or any(s.aborted_reason for s in shop_stats)),
        )
    except Exception as exc:
        logger.warning("发送飞书日报汇总失败: {}", exc)

    return report
