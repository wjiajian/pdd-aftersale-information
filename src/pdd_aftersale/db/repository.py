"""售后明细数据表读取与回写仓储层。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date

from sqlalchemy import Connection, text

from pdd_aftersale.config import Settings
from pdd_aftersale.db.session import DatabaseManager

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _safe_identifier(name: str) -> str:
    if not _IDENT_RE.match(name):
        raise ValueError(f"非法数据库标识符: {name!r}")
    return f'"{name}"'


@dataclass(frozen=True)
class AftersaleTaskRow:
    """待抓取的单条售后记录。"""

    row_id: int
    dt: date
    shop_id: str
    shop_name: str
    aftersale_id: str
    order_id: str
    goods_id: str | None = None
    sku_info: str | None = None


@dataclass(frozen=True)
class ScrapedAftersaleData:
    """单条售后与对应商品的抓取结果（售后内容或图片为空时保持 NULL，不写入空串/空格/空列表）。"""

    aftersale_information: str | None
    aftersale_images: list[str]
    product_name: str
    product_id: str
    item_id: str

    def __post_init__(self) -> None:
        if self.aftersale_information is not None:
            cleaned = self.aftersale_information.strip()
            object.__setattr__(self, "aftersale_information", cleaned if cleaned else None)

    @property
    def aftersale_image_json(self) -> str | None:
        cleaned_images = [url.strip() for url in self.aftersale_images if url and url.strip()]
        if not cleaned_images:
            return None
        return json.dumps(cleaned_images, ensure_ascii=False)


class AftersaleRepository:
    """针对 pdd_aftersale_order_details(_test) 的按店铺查询与按行短事务回写。"""

    def __init__(self, db: DatabaseManager, settings: Settings) -> None:
        self._db = db
        schema_q = _safe_identifier(settings.rpa_db_schema)
        table_q = _safe_identifier(settings.rpa_db_table)
        self._qualified_table = f"{schema_q}.{table_q}"

    @property
    def qualified_table(self) -> str:
        return self._qualified_table

    async def fetch_pending_for_shop(
        self,
        shop_id: str,
        target_date: date | None,
        limit: int | None = None,
        include_filled: bool = False,
    ) -> list[AftersaleTaskRow]:
        """按店铺拉取待抓取的售后记录；target_date 为 None 时按最新日期倒序跨天拉取。"""
        where_parts = [
            "shop_id = :shop_id",
            "aftersale_id IS NOT NULL",
            "TRIM(aftersale_id) <> ''",
        ]
        params: dict[str, object] = {"shop_id": shop_id}
        if target_date is not None:
            where_parts.append("dt = :target_date")
            params["target_date"] = target_date
        if not include_filled:
            # aftersale_information / aftersale_image 为空时保持 NULL，
            # 全部 5 个字段在同一短事务原子回写，以商品三字段是否仍为 NULL 判定未抓取。
            where_parts.append(
                "("
                "product_name IS NULL "
                "OR product_id IS NULL "
                "OR item_id IS NULL"
                ")"
            )

        order_clause = "ORDER BY id ASC" if target_date is not None else "ORDER BY dt DESC, id ASC"
        sql = (
            "SELECT id, dt, shop_id, COALESCE(shop_name, '') AS shop_name, "
            "TRIM(aftersale_id) AS aftersale_id, "
            "COALESCE(TRIM(order_id), '') AS order_id, "
            "json_data->>'商品ID' AS goods_id, "
            "json_data->>'sku信息' AS sku_info "
            f"FROM {self._qualified_table} "
            f"WHERE {' AND '.join(where_parts)} "
            f"{order_clause}"
        )
        if limit is not None:
            sql += " LIMIT :limit"
            params["limit"] = limit

        def _query(conn: Connection) -> list[AftersaleTaskRow]:
            rows = conn.execute(text(sql), params).mappings().all()
            return [
                AftersaleTaskRow(
                    row_id=int(r["id"]),
                    dt=r["dt"],
                    shop_id=str(r["shop_id"]),
                    shop_name=str(r["shop_name"] or ""),
                    aftersale_id=str(r["aftersale_id"]),
                    order_id=str(r["order_id"] or ""),
                    goods_id=str(r["goods_id"]).strip() if r["goods_id"] else None,
                    sku_info=str(r["sku_info"]).strip() if r["sku_info"] else None,
                )
                for r in rows
            ]

        return await self._db.run_in_tx(_query)

    async def update_scraped_result(
        self,
        row_id: int,
        data: ScrapedAftersaleData,
    ) -> int:
        """以单条短事务回写 5 个目标字段与 updated_at。"""
        sql = (
            f"UPDATE {self._qualified_table} "
            "SET item_id = :item_id, "
            "    product_name = :product_name, "
            "    product_id = :product_id, "
            "    aftersale_information = :aftersale_information, "
            "    aftersale_image = :aftersale_image, "
            "    updated_at = NOW() "
            "WHERE id = :row_id"
        )
        params = {
            "row_id": row_id,
            "item_id": data.item_id,
            "product_name": data.product_name,
            "product_id": data.product_id,
            "aftersale_information": data.aftersale_information,
            "aftersale_image": data.aftersale_image_json,
        }

        def _exec(conn: Connection) -> int:
            result = conn.execute(text(sql), params)
            return int(result.rowcount or 0)

        return await self._db.run_in_tx(_exec)

    async def load_sku_cache_for_shop(
        self,
        shop_id: str,
    ) -> dict[tuple[str, str], tuple[str, str, str]]:
        """从同表历史已完整抓取的记录中预加载 (goods_id, sku_info) -> (product_name, product_id, item_id)。"""
        sql = (
            "SELECT DISTINCT ON (TRIM(json_data->>'商品ID'), TRIM(json_data->>'sku信息')) "
            "    TRIM(json_data->>'商品ID') AS goods_id, "
            "    TRIM(json_data->>'sku信息') AS sku_info, "
            "    product_name, "
            "    product_id, "
            "    item_id "
            f"FROM {self._qualified_table} "
            "WHERE shop_id = :shop_id "
            "  AND json_data->>'商品ID' IS NOT NULL AND TRIM(json_data->>'商品ID') <> '' "
            "  AND json_data->>'sku信息' IS NOT NULL AND TRIM(json_data->>'sku信息') <> '' "
            "  AND product_name IS NOT NULL AND product_name <> '' "
            "  AND product_id IS NOT NULL AND product_id <> '' "
            "  AND item_id IS NOT NULL AND item_id <> '' "
            "ORDER BY TRIM(json_data->>'商品ID'), TRIM(json_data->>'sku信息'), updated_at DESC NULLS LAST, id DESC"
        )

        def _query(conn: Connection) -> dict[tuple[str, str], tuple[str, str, str]]:
            rows = conn.execute(text(sql), {"shop_id": shop_id}).mappings().all()
            return {
                (str(r["goods_id"]), str(r["sku_info"])): (
                    str(r["product_name"]),
                    str(r["product_id"]),
                    str(r["item_id"]),
                )
                for r in rows
            }

        return await self._db.run_in_tx(_query)
