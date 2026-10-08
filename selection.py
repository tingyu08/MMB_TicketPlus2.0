# -*- coding: utf-8 -*-
"""選票邏輯：把即時票況轉成候選票，以及沒票時的輪詢。"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any

from config import (
    DIRECT_PRODUCT_ID,
    DRY_RUN,
    DRY_RUN_ALLOW_UNAVAILABLE,
    GRAB_ALL_AREAS,
    POLL_INTERVAL_SECONDS,
    POLL_REPORT_INTERVAL_SECONDS,
    SOLD_OUT_POLL_INTERVAL_SECONDS,
    PRIORITY_PRICE,
    TARGET_PRICES,
    TICKET_COUNT,
)
from api import load_live_ticket_data


@dataclass(frozen=True)
class TicketCandidate:
    product_id: str
    ticket_area_id: str | None
    name: str
    price: int
    status: str
    product_count: int | None
    area_count: int | None
    sorted_index: int

def is_count_enough(count: int | None) -> bool:
    return count is None or count >= TICKET_COUNT


def as_optional_int(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def as_int(value: Any, default: int = 0) -> int:
    parsed = as_optional_int(value)
    return default if parsed is None else parsed


def as_optional_str(value: Any) -> str | None:
    if value is None:
        return None
    return str(value)


def as_str(value: Any, default: str = "") -> str:
    parsed = as_optional_str(value)
    return default if parsed is None or parsed == "" else parsed

def choose_candidate(
    products: list[dict[str, Any]],
    areas: list[dict[str, Any]],
    live: dict[str, Any],
) -> TicketCandidate | None:
    live_products = {item["id"]: item for item in live.get("product", [])}
    live_areas = {item["id"]: item for item in live.get("ticketArea", [])}
    static_areas = {item["ticketAreaId"]: item for item in areas}
    candidates: list[TicketCandidate] = []

    for product in products:
        product_id = as_str(product["productId"])
        live_product = live_products.get(product_id)
        if not live_product or live_product.get("hidden"):
            continue

        price = as_int(live_product.get("price") or product.get("price"))

        status = as_str(live_product.get("status"))
        product_count = as_optional_int(live_product.get("count"))

        area_id = as_optional_str(live_product.get("ticketAreaId") or product.get("ticketAreaId"))
        live_area = live_areas.get(area_id) if area_id else None
        static_area = static_areas.get(area_id) if area_id else None
        area_count = as_optional_int(live_area.get("count")) if live_area else None

        area_status = as_str(live_area.get("status"), "onsale") if live_area else "onsale"
        if status != "onsale" or area_status != "onsale":
            continue
        if live_product.get("productLimit") and not is_count_enough(product_count):
            continue
        if live_area and live_area.get("ticketAreaLimit") and not is_count_enough(area_count):
            continue

        candidates.append(
            TicketCandidate(
                product_id=product_id,
                ticket_area_id=area_id,
                name=as_str(product.get("name") or live_product.get("name"), "ticket"),
                price=price,
                status=status,
                product_count=product_count,
                area_count=area_count,
                sorted_index=as_int(product.get("sortedIndex") or (static_area.get("sortedIndex") if static_area else None), 9999),
            )
        )

    if not candidates:
        return None

    preferred = [item for item in candidates if item.product_id == DIRECT_PRODUCT_ID]
    if preferred:
        return preferred[0]

    if not GRAB_ALL_AREAS:
        candidates = [item for item in candidates if item.price in TARGET_PRICES]
    if not candidates:
        return None

    if PRIORITY_PRICE is not None:
        priority = [item for item in candidates if item.price == PRIORITY_PRICE]
        if priority:
            return sorted(priority, key=lambda item: item.sorted_index)[0]

    if not GRAB_ALL_AREAS:
        # 上面已經把不在 TARGET_PRICES 的候選過濾掉了，這裡直接索引不會 KeyError。
        price_order = {price: i for i, price in enumerate(TARGET_PRICES)}
        candidates.sort(key=lambda item: (price_order[item.price], item.sorted_index))
    else:
        candidates.sort(key=lambda item: item.sorted_index)
    return candidates[0]


def choose_dry_run_candidate(
    products: list[dict[str, Any]],
    areas: list[dict[str, Any]],
    live: dict[str, Any],
) -> TicketCandidate | None:
    if not DRY_RUN or not DRY_RUN_ALLOW_UNAVAILABLE:
        return None

    live_products = {item["id"]: item for item in live.get("product", [])}
    live_areas = {item["id"]: item for item in live.get("ticketArea", [])}
    static_areas = {item["ticketAreaId"]: item for item in areas}

    preferred_products = [item for item in products if item.get("productId") == DIRECT_PRODUCT_ID]
    filtered_products = preferred_products
    if not filtered_products:
        filtered_products = products
        if not GRAB_ALL_AREAS:
            filtered_products = [item for item in products if as_int(item.get("price")) in TARGET_PRICES]
        if PRIORITY_PRICE is not None:
            priority_products = [item for item in filtered_products if as_int(item.get("price")) == PRIORITY_PRICE]
            if priority_products:
                filtered_products = priority_products
    if not filtered_products:
        return None

    product = sorted(filtered_products, key=lambda item: as_int(item.get("sortedIndex"), 9999))[0]
    live_product = live_products.get(product["productId"], {})
    area_id = as_optional_str(live_product.get("ticketAreaId") or product.get("ticketAreaId"))
    live_area = live_areas.get(area_id) if area_id else None
    static_area = static_areas.get(area_id) if area_id else None
    return TicketCandidate(
        product_id=as_str(product["productId"]),
        ticket_area_id=area_id,
        name=as_str(product.get("name"), "ticket"),
        price=as_int(live_product.get("price") or product.get("price")),
        status=as_str(live_product.get("status"), "unknown"),
        product_count=as_optional_int(live_product.get("count")),
        area_count=as_optional_int(live_area.get("count")) if live_area else None,
        sorted_index=as_int(product.get("sortedIndex") or (static_area.get("sortedIndex") if static_area else None), 9999),
    )


def choose_direct_candidate(
    products: list[dict[str, Any]],
    areas: list[dict[str, Any]],
) -> TicketCandidate:
    """第一輪的靜態選票：這時還沒查即時票數，只能從 products.json 挑一筆盲搶。

    沒有指定 DIRECT_PRODUCT_ID 時會挑到哪一筆，取決於 sortedIndex：

    實測 60 個活動 / 79 個場次（1057 個票種）的分布是
    sortedIndex ∈ {1: 979, 2: 59, 3: 6, 4: 3, 5: 2, 6~10: 各 1}，其中
      - 49 個場次：同場次內所有票種的 sortedIndex 相同，排序分不出高低，
        因為 Python 的排序是穩定的，最後拿到 products.json 陣列裡的第一筆
        （TicketPlus 的陣列預設高價排到低價、productId 由小到大，
         所以實際效果是「搶最貴的那一區」）。
      - 30 個場次：sortedIndex 在同場次內是有差異的，這時排序真的有作用，
        拿到的是 sortedIndex 最小的那一筆，其中 23 場剛好也是最貴的，
        7 場不是（最極端一場：挑到 300 元，該場最高是 1850 元）。

    合起來「沒指定就搶到最貴」在 79 場裡成立 72 場（91%）。sortedIndex 全平手
    時 100% 成立；有差異時就是碰運氣。要確定搶哪一區，還是應該明確設定
    DIRECT_PRODUCT_ID。
    """
    static_areas = {item["ticketAreaId"]: item for item in areas}
    filtered = products
    if DIRECT_PRODUCT_ID:
        filtered = [item for item in filtered if item.get("productId") == DIRECT_PRODUCT_ID]
    elif not GRAB_ALL_AREAS:
        filtered = [item for item in filtered if as_int(item.get("price")) in TARGET_PRICES]

    if PRIORITY_PRICE is not None and not DIRECT_PRODUCT_ID:
        priority = [item for item in filtered if as_int(item.get("price")) == PRIORITY_PRICE]
        if priority:
            filtered = priority

    if not filtered:
        target = DIRECT_PRODUCT_ID or TARGET_PRICES
        raise RuntimeError(f"靜態票種資料找不到指定目標：{target}")

    product = sorted(filtered, key=lambda item: as_int(item.get("sortedIndex"), 9999))[0]
    area_id = as_optional_str(product.get("ticketAreaId"))
    static_area = static_areas.get(area_id) if area_id else None
    return TicketCandidate(
        product_id=as_str(product["productId"]),
        ticket_area_id=area_id,
        name=as_str(product.get("name"), "ticket"),
        price=as_int(product.get("price")),
        status="static",
        product_count=None,
        area_count=None,
        sorted_index=as_int(product.get("sortedIndex") or (static_area.get("sortedIndex") if static_area else None), 9999),
    )


async def wait_for_candidate(
    products: list[dict[str, Any]],
    areas: list[dict[str, Any]],
) -> TicketCandidate:
    wait_msg = f"每 {POLL_INTERVAL_SECONDS:g} 秒重試" if POLL_INTERVAL_SECONDS > 0 else "沒票就立刻重打，不額外等待"
    print(f"[3/5] 開始輪詢票數（{wait_msg}）...")
    started_at = time.monotonic()
    # 倒推一個間隔，讓第一次沒票就立刻回報，不用先安靜兩秒。
    last_report_at = started_at - POLL_REPORT_INTERVAL_SECONDS
    attempt = 0
    last_summary = ""
    sold_out_notified = False

    while True:
        attempt += 1
        live = await load_live_ticket_data(products, areas, reload=attempt > 1)
        candidate = choose_candidate(products, areas, live)
        if candidate:
            elapsed = time.monotonic() - started_at
            selection = "優先票區" if candidate.product_id == DIRECT_PRODUCT_ID else "全區 fallback"
            print(
                f"[3/5] 第 {attempt} 次刷新找到票（等待 {elapsed:.1f} 秒）。"
                f"{selection}：{candidate.name} NT${candidate.price} "
                f"票種剩餘={candidate.product_count} 票區剩餘={candidate.area_count}"
            )
            return candidate

        # 票種狀態與進度都受同一個節流管控。開賣當下 count 每次刷新都在變，
        # 只靠「內容有變才印」擋不住——那等於每秒印幾十行，log 直接洗掉。
        now = time.monotonic()
        if now - last_report_at >= POLL_REPORT_INTERVAL_SECONDS:
            elapsed = now - started_at
            # API 回傳的 product 排列每次都不一樣，不排序的話同樣內容也會被判定成有變。
            summary = ", ".join(
                f"{item.get('id')}:{item.get('status')}/{item.get('count')}"
                for item in sorted(live.get("product", []), key=lambda item: str(item.get("id")))
            )
            # 第一次回報時 elapsed 幾乎是 0，算出來的速率沒有意義，乾脆不顯示。
            rate_text = f"（約 {attempt / elapsed:.1f} 次/秒）" if elapsed >= 0.5 else ""
            line = f"[3/5] 已刷新 {attempt} 次 / {elapsed:.1f} 秒{rate_text}。"
            if summary != last_summary:
                line += f" 票種狀態：{summary}"
                last_summary = summary
            print(line)
            last_report_at = now

        # 整場都沒有 onsale 的票種時（例如已經賣完），維持每秒幾十次的高速刷新
        # 沒有意義，只是持續打 API。退避成較長的間隔，有票釋出時仍然抓得到。
        if not any(item.get("status") == "onsale" for item in live.get("product", [])):
            if not sold_out_notified:
                print(
                    f"[3/5] 目前沒有任何可售票種，改用 {SOLD_OUT_POLL_INTERVAL_SECONDS:g} 秒間隔繼續等釋出。"
                )
                sold_out_notified = True
            await asyncio.sleep(SOLD_OUT_POLL_INTERVAL_SECONDS)
            continue
        sold_out_notified = False

        dry_run_candidate = choose_dry_run_candidate(products, areas, live)
        if dry_run_candidate:
            print(
                "[3/5] 測試模式：未有可買票時，改選一個不可買票種測試 API 內容："
                f"{dry_run_candidate.name} NT${dry_run_candidate.price} "
                f"票種剩餘={dry_run_candidate.product_count} 票區剩餘={dry_run_candidate.area_count}"
            )
            return dry_run_candidate

        # 沒票時等待指定間隔再重試；若設為 0 則讓出控制權立刻重打。
        if POLL_INTERVAL_SECONDS > 0:
            await asyncio.sleep(POLL_INTERVAL_SECONDS)
        else:
            await asyncio.sleep(0)
