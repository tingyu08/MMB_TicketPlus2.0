# -*- coding: utf-8 -*-
"""瀏覽器操作：找執行檔、開購票頁、confirm 驗證與成功後導向。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from playwright.async_api import Page

from config import (
    CONFIRM_PAGE_MARKERS,
    CONFIRM_PAGE_MIN_MARKER_HITS,
    EventRoute,
    TICKETPLUS_ORIGIN,
    WARM_UP_PAGE_IDLE_TIMEOUT_MS,
)


def find_browser_executable() -> str | None:
    candidates = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    ]
    return next((path for path in candidates if Path(path).exists()), None)

async def open_order_page_for_session(
    page: Page,
    route: EventRoute,
    idle_timeout_ms: int = WARM_UP_PAGE_IDLE_TIMEOUT_MS,
) -> None:
    """開購票頁讓 TicketPlus 前端初始化瀏覽器 session。

    networkidle 只是「盡量等它安定」，等不到也不影響後續流程，所以逾時直接放行。
    預設用短逾時，因為這個函式也會在只有幾秒的熱身窗口裡被呼叫。
    """
    order_url = f"{TICKETPLUS_ORIGIN}/order/{route.event_hash}/{route.session_hash}"
    print("[頁面] 開啟購票頁，初始化瀏覽器 session...")
    await page.goto(order_url, wait_until="domcontentloaded")
    try:
        await page.wait_for_load_state("networkidle", timeout=idle_timeout_ms)
    except Exception:
        pass

async def confirm_page_has_order(page: Page) -> bool:
    try:
        body_text = await page.locator("body").inner_text(timeout=5000)
    except Exception as exc:
        print(f"[驗證] 無法讀取 confirm 頁面內容：{exc}")
        return False
    hits = [marker for marker in CONFIRM_PAGE_MARKERS if marker in body_text]
    enough = len(hits) >= CONFIRM_PAGE_MIN_MARKER_HITS
    # 把命中了哪些字樣印出來：日後官方改文案時，從 log 就能看出是哪一個失效了。
    print(f"[驗證] confirm 頁命中字樣 {hits}（需要 {CONFIRM_PAGE_MIN_MARKER_HITS} 個）")
    return enough


async def verify_current_reserved_order(page: Page, route: EventRoute, result: dict[str, Any]) -> bool:
    enqueue_response = result.get("enqueueResponse") or {}
    order_id = enqueue_response.get("currentReservedOrderId")
    confirm_url = f"{TICKETPLUS_ORIGIN}/confirm/{route.event_hash}/{route.session_hash}"
    cause = (
        f"currentReservedOrderId={order_id}" if order_id
        else "ticket/reserve 沒有回應（訂單可能已成立）"
    )
    print(f"[驗證] {cause}，前往 confirm 驗證訂單是否有效：{confirm_url}")
    await page.goto(confirm_url, wait_until="domcontentloaded")
    try:
        await page.wait_for_load_state("networkidle", timeout=10000)
    except Exception:
        pass

    on_confirm = f"/confirm/{route.event_hash}/{route.session_hash}" in page.url
    has_order = await confirm_page_has_order(page) if on_confirm else False
    if on_confirm and has_order:
        print("[驗證] confirm 頁面有購票明細，currentReservedOrderId 驗證成功。")
        result["verifiedCurrentReservedOrder"] = True
        return True

    print(f"[驗證] confirm 頁沒有有效訂單，目前頁面：{page.url}。回到購票頁繼續輪詢。")
    result["verifiedCurrentReservedOrder"] = False
    await open_order_page_for_session(page, route)
    return False


async def navigate_after_success(page: Page, route: EventRoute, result: dict[str, Any]) -> None:
    confirm_url = f"{TICKETPLUS_ORIGIN}/confirm/{route.event_hash}/{route.session_hash}"

    # verify_current_reserved_order() 驗證成功時人已經停在 confirm 頁，不需要再導一次。
    if result.get("verifiedCurrentReservedOrder") and f"/confirm/{route.event_hash}/{route.session_hash}" in page.url:
        print(f"\n[導向] 已經停在確認與填表頁面，不重複導向：{page.url}")
        return

    print(f"\n[導向] 搶票成功，前往確認與填表頁面：{confirm_url}")
    await page.goto(confirm_url, wait_until="domcontentloaded")
    try:
        await page.wait_for_load_state("networkidle", timeout=10000)
    except Exception:
        pass

    if f"/confirm/{route.event_hash}/{route.session_hash}" in page.url:
        print(f"[導向] 已停留在確認與填表頁面：{page.url}")
        return

    print(f"[導向] confirm 頁面未停留，現在位置：{page.url}")
    reserve_response = result.get("reserveResponse") or {}
    enqueue_response = result.get("enqueueResponse") or {}
    order_id = reserve_response.get("orderId") or enqueue_response.get("currentReservedOrderId")
    order_hash = reserve_response.get("hash")

    if order_id:
        checkout_url = f"{TICKETPLUS_ORIGIN}/checkout/{order_id}"
        if order_hash:
            checkout_url += f"?hash={order_hash}"
        print(f"[導向] 改用訂單頁面：{checkout_url}")
        await page.goto(checkout_url, wait_until="domcontentloaded")
        return

    print("[導向] 沒有取得訂單編號，改到會員訂單列表。")
    await page.goto(f"{TICKETPLUS_ORIGIN}/member/order", wait_until="domcontentloaded")
