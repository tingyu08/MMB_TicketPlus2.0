# -*- coding: utf-8 -*-
"""TicketPlus 搶票主程式。

流程：
1. 透過 TicketPlus login API 登入，並寫入 SPA 使用的同一份 cookies。
2. 用已登入狀態開啟購票頁，讓前端初始化瀏覽器 session。
3. 第一輪直接用靜態票種進 queue；之後每輪刷新即時票況再選票。
4. 全程用同一個瀏覽器 session 呼叫 queue / reserve API。

模組分工：
  config.py     設定、常數、驗證
  api.py        TicketPlus API
  selection.py  選票
  timing.py     校時、熱身、等待開賣
  browser.py    瀏覽器與頁面操作
"""

from __future__ import annotations

import asyncio
import json
import sys
from typing import Any

from playwright.async_api import BrowserContext, Page, async_playwright

from config import (
    CYCLE_RETRY_INTERVAL_SECONDS,
    DIRECT_ENQUEUE_AT,
    DIRECT_PRODUCT_ID,
    DRY_RUN,
    FIRST_ROUND_CHECK_LIVE,
    EventRoute,
    FATAL_EXCEPTIONS,
    STARTUP_PAGE_IDLE_TIMEOUT_MS,
    WARM_UP_PAGE_IDLE_TIMEOUT_MS,
    GRAB_ALL_AREAS,
    HEADLESS,
    KEEP_BROWSER_SECONDS,
    POLL_INTERVAL_SECONDS,
    SAME_ERROR_WARN_EVERY,
    TARGET_PRICES,
    TICKET_COUNT,
    TicketPlusTerminalError,
    URL,
    require_config,
)
from api import (
    HTTP_SESSION,
    direct_enqueue_and_reserve,
    ensure_token_fresh,
    load_static_event_data,
    login_with_api,
    resolve_event_route,
    token_seconds_left,
)
from selection import choose_direct_candidate, wait_for_candidate
import timing
from timing import measure_clock_offset, wait_until_target_time, warm_up_connections
from browser import (
    find_browser_executable,
    navigate_after_success,
    open_order_page_for_session,
    verify_current_reserved_order,
)


def purchase_succeeded(result: dict[str, Any]) -> bool:
    if result.get("dryRun"):
        return True

    # 只有 ticket/reserve 正式回 00 才算真的搶到。
    # enqueueResponse 帶 currentReservedOrderId 的情況交給 has_current_reserved_order()
    # 走 confirm 頁驗證，不在這裡判定成功。
    reserve_response = result.get("reserveResponse")
    return isinstance(reserve_response, dict) and reserve_response.get("errCode") == "00"


def has_current_reserved_order(result: dict[str, Any]) -> bool:
    enqueue_response = result.get("enqueueResponse")
    return (
        isinstance(enqueue_response, dict)
        and enqueue_response.get("errCode") == "00"
        and bool(enqueue_response.get("currentReservedOrderId"))
    )

def summarize_result(result: dict[str, Any]) -> str:
    """把整輪結果壓成一行。完整 JSON 只在成功或測試模式才印，避免長時間搶票洗版。"""
    attempts = result.get("attempts") or []
    codes = [str((a.get("data") or {}).get("errCode")) for a in attempts]
    reserve = result.get("reserveResponse")
    parts = [f"queue {len(attempts)} 次 [{', '.join(codes) or '-'}]"]
    if isinstance(reserve, dict):
        parts.append(f"reserve errCode={reserve.get('errCode')} orderId={reserve.get('orderId')}")
    enqueue = result.get("enqueueResponse")
    if isinstance(enqueue, dict) and enqueue.get("currentReservedOrderId"):
        parts.append(f"currentReservedOrderId={enqueue['currentReservedOrderId']}")
    return "；".join(parts)


async def refresh_token_if_needed(
    page: Page,
    context: BrowserContext,
    user_info: dict[str, Any],
    route: EventRoute,
) -> None:
    """token 快到期就換新的，並收拾重新登入造成的副作用。

    兩個必須在這裡處理的細節：
    1. login_with_api() 第一步是 page.goto(首頁)，會把頁面帶離購票頁而且不會回去。
       實測 enqueue 在首頁一樣能放行，但這跟 open_order_page_for_session() 的設計
       意圖不符，所以續期後要導回購票頁。
    2. 續期失敗不能讓整輪掛掉。會走到這裡代表舊 token 還有約 TOKEN_REFRESH_MARGIN_SECONDS
       可用，沿用它繼續搶，遠比在開賣前 5 秒放棄這一輪安全。
    """
    try:
        refreshed = await ensure_token_fresh(page, context, user_info)
    except FATAL_EXCEPTIONS:
        # 「續期失敗就沿用舊 token」是給網路/API 問題用的，
        # 不能連程式本身寫錯也一起吞掉，那會讓 bug 完全看不見。
        raise
    except Exception as exc:
        left = token_seconds_left(user_info)
        print(f"[token] 續期失敗，沿用現有 token 繼續（剩 {left:.0f} 秒）：{exc}")
        return
    if refreshed:
        await open_order_page_for_session(page, route, WARM_UP_PAGE_IDLE_TIMEOUT_MS)


async def run_purchase_with_retry(
    page: Page,
    context: BrowserContext,
    user_info: dict[str, Any],
    route: EventRoute,
    sessions: list[dict[str, Any]],
    products: list[dict[str, Any]],
    areas: list[dict[str, Any]],
) -> dict[str, Any]:
    cycle = 0
    first_start_waited = False
    last_error: Exception | None = None
    last_result: dict[str, Any] | None = None
    same_error_streak = 0
    previous_error_text = ""

    # 開賣前最後幾秒一次做完：換新 token（登入可能是幾小時前做的，token 只活一小時）
    # + 預先握手連線。
    async def prepare_for_start() -> None:
        await refresh_token_if_needed(page, context, user_info, route)
        await warm_up_connections(page)

    # 開賣前重新校時：啟動時量的偏差在等待幾小時後可能已經不準。
    async def resync_clock() -> None:
        print("[校時] 接近開賣，重新量一次伺服器時間偏差...")
        timing.CLOCK_OFFSET_SECONDS = await asyncio.to_thread(measure_clock_offset)

    while True:
        cycle += 1
        print(f"[重試] 第 {cycle} 輪搶票")

        try:
            if not first_start_waited:
                await wait_until_target_time(DIRECT_ENQUEUE_AT, prepare_for_start, resync_clock)
                first_start_waited = True
            else:
                # 搶久了 token 也會過期，每輪開頭順手確認一次（沒到期就什麼都不做）。
                await refresh_token_if_needed(page, context, user_info, route)

            # 可選擇第一輪先查即時票數；False 時保留原本的靜態直搶。
            if cycle == 1 and not FIRST_ROUND_CHECK_LIVE:
                try:
                    candidate = choose_direct_candidate(products, areas)
                    target_note = (
                        "指定票種" if DIRECT_PRODUCT_ID
                        else "未指定 DIRECT_PRODUCT_ID，取 sortedIndex 最小的一筆"
                    )
                    print(
                        f"[重試] 第一輪靜態直搶（{target_note}）："
                        f"{candidate.name} NT${candidate.price} productId={candidate.product_id}"
                    )
                except TicketPlusTerminalError:
                    # TicketPlusTerminalError 也是 RuntimeError，別被下面那個 handler 吃掉。
                    raise
                except RuntimeError as exc:
                    print(f"[重試] 指定直搶目標不可用：{exc}。改回票數輪詢。")
                    candidate = await wait_for_candidate(products, areas)
            else:
                candidate = await wait_for_candidate(products, areas)

            last_result = await direct_enqueue_and_reserve(page, user_info, candidate, sessions)
            if DRY_RUN:
                print(json.dumps(last_result, ensure_ascii=False, indent=2))
            else:
                # 完整 JSON 含該輪每一次 queue 回應，長時間搶票會把 log 洗掉；
                # 平時只印一行摘要，成功時才印全部。
                print(f"[重試] 第 {cycle} 輪結果：{summarize_result(last_result)}")

            if purchase_succeeded(last_result):
                print(f"[重試] 第 {cycle} 輪搶票成功。")
                print(json.dumps(last_result, ensure_ascii=False, indent=2))
                return last_result

            # 兩種「可能已經有訂單但回應沒講清楚」的情況，都先去 confirm 頁看一眼再決定。
            if has_current_reserved_order(last_result) or last_result.get("reserveUncertain"):
                if await verify_current_reserved_order(page, route, last_result):
                    print(f"[重試] 第 {cycle} 輪已由 confirm 頁驗證出有效訂單。")
                    return last_result

            print(f"[重試] 第 {cycle} 輪未成功，回到票數輪詢。")
            # 這一輪跑完沒有拋例外，把錯誤狀態清乾淨，避免 DRY_RUN 分支拿到上一輪的殘留。
            last_error = None
            same_error_streak = 0
            previous_error_text = ""
        except TicketPlusTerminalError:
            # 購買上限、登入失效這類狀況，再搶幾萬次也不會成功。
            raise
        except FATAL_EXCEPTIONS:
            # 程式本身寫錯了。重試只會用同一個 bug 洗版，直接讓它往上拋。
            raise
        except Exception as exc:
            last_error = exc
            error_text = f"{type(exc).__name__}: {exc}"
            same_error_streak = same_error_streak + 1 if error_text == previous_error_text else 1
            previous_error_text = error_text
            print(f"[重試] 第 {cycle} 輪失敗：{error_text}")
            # 網路/API 的暫時性錯誤照樣重試（搶票中途中斷代價太高），
            # 但同一個錯誤一直重複時要講出來，不要讓它看起來像正常輪詢。
            if same_error_streak % SAME_ERROR_WARN_EVERY == 0:
                print(
                    f"[重試] 注意：同一個錯誤已連續發生 {same_error_streak} 次，"
                    "可能不是暫時性問題，建議檢查設定或網路。"
                )

        if DRY_RUN:
            if last_error is not None:
                raise last_error
            return last_result or {}

        await asyncio.sleep(CYCLE_RETRY_INTERVAL_SECONDS)

async def main() -> None:
    require_config()
    print(f"輸入網址：{URL}")
    print(f"購票張數：{TICKET_COUNT}")
    print(f"選票模式：{'全區皆可' if GRAB_ALL_AREAS else f'指定票價 {TARGET_PRICES}'}")
    if DIRECT_PRODUCT_ID:
        print(f"輪詢優先 productId：{DIRECT_PRODUCT_ID}")
    print(f"測試模式：{DRY_RUN}")
    print(f"第一輪先查即時票數：{FIRST_ROUND_CHECK_LIVE}")
    print(f"票數輪詢間隔：{POLL_INTERVAL_SECONDS} 秒")
    print(f"瀏覽器：固定 1 個，無頭模式={HEADLESS}")

    # 只有要等開賣時間才需要校時；沒設定時間就是立刻開跑，校時沒有意義還多打請求。
    # 注意要寫回 timing 模組本身的變數，wait_until_target_time() 讀的是那一個。
    if DIRECT_ENQUEUE_AT:
        timing.CLOCK_OFFSET_SECONDS = await asyncio.to_thread(measure_clock_offset)

    async with async_playwright() as pw:
        browser_path = find_browser_executable()
        launch_options: dict[str, Any] = {"headless": HEADLESS}
        if browser_path:
            launch_options["executable_path"] = browser_path
        browser = await pw.chromium.launch(**launch_options)
        context = await browser.new_context(viewport={"width": 1400, "height": 900})
        # 參數不要叫 route，否則會遮蔽外層代表 event/session 的 route。
        await context.route(
            "**/*.{png,jpg,jpeg,gif,svg,webp,woff,woff2,ttf,eot}",
            lambda asset_route: asset_route.abort(),
        )
        page = await context.new_page()

        try:
            user_info = await login_with_api(page, context)
            route = await resolve_event_route(URL)
            sessions, products, areas = await load_static_event_data(route)
            # 啟動時的第一次載入不趕時間，給長一點的 networkidle 上限。
            await open_order_page_for_session(page, route, STARTUP_PAGE_IDLE_TIMEOUT_MS)
            result = await run_purchase_with_retry(
                page, context, user_info, route, sessions, products, areas
            )

            if result and not DRY_RUN:
                await navigate_after_success(page, route, result)

            if not DRY_RUN and KEEP_BROWSER_SECONDS > 0:
                print("瀏覽器會保留供手動確認。按 Ctrl+C 可關閉。")
                await asyncio.sleep(KEEP_BROWSER_SECONDS)
        finally:
            HTTP_SESSION.close_all()
            if DRY_RUN or KEEP_BROWSER_SECONDS <= 0:
                await browser.close()

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except TicketPlusTerminalError as exc:
        print(f"\n[終止] {exc}", file=sys.stderr)
        sys.exit(2)
    except Exception as exc:
        print(f"[失敗] {exc}", file=sys.stderr)
        sys.exit(1)
