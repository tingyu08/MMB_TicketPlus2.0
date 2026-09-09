# -*- coding: utf-8 -*-
"""開賣時間相關：跟伺服器校時、連線熱身、等待開賣。"""

from __future__ import annotations

import asyncio
import http.client
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

from playwright.async_api import Page

# 執行期狀態（不是設定）：伺服器時間 - 本機時間，由 main() 在啟動時量測後寫入。
CLOCK_OFFSET_SECONDS = 0.0

from config import (
    CLOCK_RESYNC_LEAD_SECONDS,
    CLOCK_SYNC_HOST,
    CLOCK_SYNC_INTERVAL_SECONDS,
    CLOCK_SYNC_MAX_SAMPLES,
    CLOCK_SYNC_PATH,
    CONFIG_API_BASE,
    FINE_APPROACH_SECONDS,
    LIVE_REQUEST_TIMEOUT_SECONDS,
    MAX_SLEEP_CHUNK_SECONDS,
    QUEUE_API_BASE,
    TICKET_API_BASE,
    WARM_UP_LEAD_SECONDS,
    parse_target_time,
)
from api import HTTP_SESSION


def measure_clock_offset() -> float:
    """推估「伺服器時間 - 本機時間」，單位秒。

    本機時鐘慢 2 秒就等於晚 2 秒送出第一發搶票請求。HTTP Date header 只有秒精度，
    所以單看一次沒有用；這裡改成用區間交集收斂：每個樣本只告訴我們
    「伺服器真實時間落在 [D, D+1)」，也就是 offset ∈ [D - t_mid, D + 1 - t_mid)。
    取樣點散落在一秒內的不同相位，把這些區間交集起來就會收斂到 RTT 等級。
    """
    headers = {"user-agent": "Mozilla/5.0", "connection": "keep-alive"}
    conn = http.client.HTTPSConnection(CLOCK_SYNC_HOST, timeout=5)
    samples: list[tuple[float, float, float]] = []  # (server_second, midpoint, rtt)

    try:
        for index in range(CLOCK_SYNC_MAX_SAMPLES):
            sent_at = time.time()
            conn.request("HEAD", CLOCK_SYNC_PATH, headers=headers)
            response = conn.getresponse()
            response.read()
            received_at = time.time()

            raw_date = response.getheader("Date")
            if not raw_date:
                print("[校時] 回應沒有 Date header，改用本機時間。")
                return 0.0
            if response.getheader("Age") is not None:
                # 帶 Age 代表是 CDN 快取回應，Date 是舊的，不能拿來校時。
                print(f"[校時] {CLOCK_SYNC_HOST} 回應帶 Age（快取），無法校時，改用本機時間。")
                return 0.0

            server_second = parsedate_to_datetime(raw_date).timestamp()
            samples.append((server_second, (sent_at + received_at) / 2, received_at - sent_at))
            if index < CLOCK_SYNC_MAX_SAMPLES - 1:
                # 最後一次取樣後不用再等，等了也不會再送請求。
                time.sleep(CLOCK_SYNC_INTERVAL_SECONDS)
    except (http.client.HTTPException, OSError, ValueError, TypeError) as exc:
        print(f"[校時] 取得伺服器時間失敗，改用本機時間：{exc}")
        return 0.0
    finally:
        conn.close()

    if not samples:
        print("[校時] 沒有取到樣本，改用本機時間。")
        return 0.0

    # RTT 越大，midpoint 推估越不準，一個慢樣本就足以讓交集變空。
    # 比照 NTP 的做法只採信最快的那一半樣本。
    samples.sort(key=lambda item: item[2])
    kept = samples[: max(4, len(samples) // 2)]
    lower = max(second - midpoint for second, midpoint, _ in kept)
    upper = min(second + 1.0 - midpoint for second, midpoint, _ in kept)

    if lower > upper:
        # 交集仍為空（取樣期間本機時鐘被調整過之類），退回中位數點估計。
        points = sorted(second + 0.5 - midpoint for second, midpoint, _ in kept)
        offset = points[len(points) // 2]
        print(f"[校時] 區間交集為空，改用中位數估計：伺服器時間比本機快 {offset:+.3f} 秒（誤差約 ±0.5 秒）。")
        return offset

    offset = (lower + upper) / 2
    # 區間寬度只反映 Date 截秒造成的不確定性，沒有涵蓋網路來回不對稱；
    # 實測重複量測的離散度約 0.04 秒，所以誤差至少以取樣間隔為下限，不要低報。
    precision = max((upper - lower) / 2, CLOCK_SYNC_INTERVAL_SECONDS)
    print(
        f"[校時] 伺服器時間比本機快 {offset:+.3f} 秒"
        f"（{len(samples)} 次取樣取最快 {len(kept)} 筆，誤差約 ±{precision:.3f} 秒）。"
    )
    if abs(offset) > 1.0:
        print(f"[校時] 注意：本機時鐘與伺服器差了 {offset:+.1f} 秒，建議去 Windows 設定同步系統時間。")
    return offset

async def warm_up_connections(page: Page) -> None:
    """開賣前先把待會要用的連線握好手。

    查票是 Python 這端發的，用 HttpSession 直接連；但 queue/enqueue 與 ticket/reserve
    是從瀏覽器 fetch 出去的，Python 這邊先連沒有用，所以改成在頁面裡塞 preconnect
    讓瀏覽器自己去做 DNS + TCP + TLS。preconnect 不會送出任何 API 請求。
    """
    print("[熱身] 預先建立搶票所需連線...")
    await asyncio.to_thread(
        HTTP_SESSION.warm_up,
        (urlsplit(CONFIG_API_BASE).netloc,),
        LIVE_REQUEST_TIMEOUT_SECONDS,
    )

    origins = [f"https://{urlsplit(base).netloc}" for base in (QUEUE_API_BASE, TICKET_API_BASE)]
    browser_warmed = True
    try:
        await page.evaluate(
            """
            (origins) => {
              for (const origin of origins) {
                // 兩種 crossorigin 都預連：queue 用 credentials:"include"，
                // reserve 用 same-origin（跨網域等於匿名），連線池不見得共用。
                for (const mode of [null, "use-credentials"]) {
                  const link = document.createElement("link");
                  link.rel = "preconnect";
                  link.href = origin;
                  if (mode) link.crossOrigin = mode;
                  document.head.appendChild(link);
                }
              }
            }
            """,
            origins,
        )
    except Exception as exc:
        browser_warmed = False
        print(f"[熱身] 瀏覽器預連線失敗（不影響流程）：{exc}")

    if browser_warmed:
        print(f"[熱身] 完成：{', '.join(origins)}")
    else:
        print("[熱身] 只完成查票連線；瀏覽器預連線未成功，開賣第一發會多付一次握手時間。")


async def wait_until_target_time(
    value: str,
    warm_up: Callable[[], Awaitable[None]] | None = None,
    resync_clock: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """等到開賣時間，途中在指定的提前量觸發重新校時與連線熱身。

    兩個里程碑都以「距離開賣還有幾秒」表示，睡眠一律以最近的那個為上限，
    所以設定多少就會在多少秒前觸發，不會睡過頭。
    """
    target = parse_target_time(value)
    if target is None:
        # 立即開始也要先做完準備，只是不需要重新校時（啟動時剛量過）。
        if warm_up is not None:
            await warm_up()
        return

    # (提前秒數, callback, 已經遲到時是否跳過)，由遠到近排序。
    # 已經過了開賣時間才啟動時，再花將近 3 秒去對時沒有意義——遲到就別對了；
    # 熱身則相反，就算遲到也要先把連線握好再送第一發。
    milestones: list[tuple[float, Callable[[], Awaitable[None]], bool]] = [
        (lead, cb, skip_if_late)
        for lead, cb, skip_if_late in (
            (CLOCK_RESYNC_LEAD_SECONDS, resync_clock, True),
            (WARM_UP_LEAD_SECONDS, warm_up, False),
        )
        if cb is not None
    ]
    milestones.sort(key=lambda item: -item[0])

    print(f"[直搶] 等待到指定時間：{target.isoformat()}（時鐘校正 {CLOCK_OFFSET_SECONDS:+.3f} 秒）...")
    while True:
        now = datetime.now(target.tzinfo) + timedelta(seconds=CLOCK_OFFSET_SECONDS)
        remaining = (target - now).total_seconds()

        # 里程碑放在過期判斷之前：時間已過期時也要先做完準備再送出第一發。
        if milestones and remaining <= milestones[0][0]:
            _, callback, skip_if_late = milestones.pop(0)
            if skip_if_late and remaining <= 0:
                print("[直搶] 已經過了開賣時間，跳過重新校時，直接進入準備。")
                continue
            await callback()
            continue
        if remaining <= 0:
            print("[直搶] 已到指定時間。")
            return

        # 下一個一定要醒來的時間點。睡眠必須以它為上限，否則會一覺睡過里程碑——
        # 之前寫死 5/3 就是這個問題，WARM_UP_LEAD_SECONDS 設成多少都只在約 3 秒前才觸發。
        next_lead = milestones[0][0] if milestones else 0.0
        until_next_stop = remaining - next_lead

        if until_next_stop > FINE_APPROACH_SECONDS:
            await asyncio.sleep(min(until_next_stop - FINE_APPROACH_SECONDS, MAX_SLEEP_CHUNK_SECONDS))
        elif until_next_stop > 0.2:
            await asyncio.sleep(0.05)
        else:
            await asyncio.sleep(0)
