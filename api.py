# -*- coding: utf-8 -*-
"""TicketPlus API：登入、票券資料、queue/enqueue 與 ticket/reserve。"""

from __future__ import annotations

import asyncio
import hashlib
import http.client
import json
import threading
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode, urlsplit

from playwright.async_api import BrowserContext, Page

if TYPE_CHECKING:  # 只給型別檢查用，避免 api 與 selection 互相 import
    from selection import TicketCandidate

from config import (
    ACCOUNT,
    CONFIG_API_BASE,
    COUNTRY_CODE,
    DIRECT_CONSECUTIVE_SEATS,
    DIRECT_MAX_ATTEMPTS,
    DIRECT_REQUEST_TIMEOUT_SECONDS,
    DIRECT_RETRY_INTERVAL_SECONDS,
    DRY_RUN,
    EVALUATE_TIMEOUT_MARGIN_SECONDS,
    EventRoute,
    FATAL_EXCEPTIONS,
    LIVE_REQUEST_TIMEOUT_SECONDS,
    PASSWORD,
    POLL_REPORT_INTERVAL_SECONDS,
    QUEUE_API_BASE,
    SESSION_DISCOVERY_INTERVAL_SECONDS,
    STATIC_REQUEST_TIMEOUT_SECONDS,
    TERMINAL_ERROR_CODES,
    TICKETPLUS_ORIGIN,
    TICKET_API_BASE,
    TICKET_COUNT,
    TOKEN_REFRESH_MARGIN_SECONDS,
    TicketPlusTerminalError,
    USER_API_BASE,
    parse_event_url,
)


def md5_text(value: str) -> str:
    return hashlib.md5(value.encode("utf-8")).hexdigest()

async def login_with_api(page: Page, context: BrowserContext) -> dict[str, Any]:
    print("[1/5] 使用 API 登入...")
    await page.goto(TICKETPLUS_ORIGIN, wait_until="domcontentloaded")
    response = await page.evaluate(
        """
        async ({ baseUrl, countryCode, account, passwordHash }) => {
          const resp = await fetch(`${baseUrl}/login`, {
            method: "POST",
            headers: { "content-type": "application/json" },
            body: JSON.stringify({
              mobile: account,
              countryCode,
              password: passwordHash
            })
          });
          const body = await resp.json().catch(() => ({}));
          return { status: resp.status, body };
        }
        """,
        {
            "baseUrl": USER_API_BASE,
            "countryCode": COUNTRY_CODE,
            "account": ACCOUNT,
            "passwordHash": md5_text(PASSWORD),
        },
    )

    body = response.get("body") or {}
    # errCode 在不同端點上出現過 "00" / 0 / 不帶欄位，字串 "0" 也要一併當成成功。
    if response.get("status") != 200 or body.get("errCode") not in {"00", "0", 0, "", None}:
        raise RuntimeError(f"登入失敗：HTTP {response.get('status')} {body}")

    user_info = body.get("userInfo") or body
    access_token = user_info.get("access_token")
    if not access_token:
        raise RuntimeError(f"登入回應沒有 access_token。回應欄位：{sorted(user_info.keys())}")

    expires_in = int(user_info.get("access_token_expires_in") or 3600)
    expired_at_ms = int((time.time() + expires_in) * 1000)

    await context.add_cookies(
        [
            {
                "name": "user",
                "value": json.dumps(user_info, ensure_ascii=False, separators=(",", ":")),
                "domain": "ticketplus.com.tw",
                "path": "/",
                "expires": int(time.time()) + 90 * 24 * 60 * 60,
                "httpOnly": False,
                "secure": True,
                "sameSite": "Lax",
            },
            {
                "name": "expiredTime",
                "value": json.dumps(expired_at_ms),
                "domain": "ticketplus.com.tw",
                "path": "/",
                "expires": int(time.time()) + 90 * 24 * 60 * 60,
                "httpOnly": False,
                "secure": True,
                "sameSite": "Lax",
            },
        ]
    )
    await page.evaluate("value => localStorage.setItem('tp', JSON.stringify(value))", int(time.time() * 1000))
    # 記下到期時刻，等待開賣期間才知道什麼時候該換新的。
    user_info["_token_expires_at"] = time.time() + expires_in
    print(f"[1/5] 登入成功。token 有效 {expires_in} 秒。")
    return user_info


def token_seconds_left(user_info: dict[str, Any]) -> float:
    expires_at = user_info.get("_token_expires_at")
    if not isinstance(expires_at, (int, float)):
        # 不知道到期時間就當成已經過期。多換一次 token 的成本，遠低於帶著死 token 搶票。
        return 0.0
    return float(expires_at) - time.time()


async def ensure_token_fresh(page: Page, context: BrowserContext, user_info: dict[str, Any]) -> bool:
    """token 快到期就重新登入，並就地更新 user_info。

    access_token 只活一小時，而登入是在等待開賣之前做的；提前一小時以上開著等，
    開賣瞬間就會帶著死掉的 token 送出第一發。官方雖然有 refresh_token，但它的
    HTTP 契約沒有完整暴露，重新登入是同一支已驗證過的 API，風險更低。
    """
    left = token_seconds_left(user_info)
    if left > TOKEN_REFRESH_MARGIN_SECONDS:
        return False

    print(f"[token] 剩餘 {left:.0f} 秒即將到期，重新登入換取新 token...")
    fresh = await login_with_api(page, context)
    # 就地換掉內容，這樣所有持有這個 dict 參考的地方都會拿到新 token。
    user_info.clear()
    user_info.update(fresh)
    print(f"[token] 已更新，新的有效秒數 {token_seconds_left(user_info):.0f}。")
    return True

class HttpSession:
    """每個 host 維持一條長連線重複使用。

    原本每次輪詢都用 urlopen 開新連線，等於每 0.3 秒重做一次 DNS + TCP + TLS 握手；
    實測票數 API 首次要 ~120ms、之後只要 ~60ms，差的就是這段握手。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._connections: dict[str, http.client.HTTPSConnection] = {}

    def _connection(self, host: str, timeout: float) -> http.client.HTTPSConnection:
        conn = self._connections.get(host)
        if conn is None:
            conn = http.client.HTTPSConnection(host, timeout=timeout)
            self._connections[host] = conn
            return conn
        conn.timeout = timeout
        if conn.sock is not None:
            conn.sock.settimeout(timeout)
        return conn

    def _drop(self, host: str) -> None:
        conn = self._connections.pop(host, None)
        if conn is None:
            return
        try:
            conn.close()
        except OSError:
            pass

    def get_json(self, url: str, timeout: float) -> dict[str, Any]:
        parts = urlsplit(url)
        host = parts.netloc
        path = parts.path + (f"?{parts.query}" if parts.query else "")
        headers = {
            "user-agent": "Mozilla/5.0",
            "accept": "application/json",
            "connection": "keep-alive",
        }
        last_error: Exception | None = None

        with self._lock:
            # 閒置的長連線可能已被伺服器關掉，第一次失敗就重建連線再試一次。
            for _ in range(2):
                try:
                    conn = self._connection(host, timeout)
                    conn.request("GET", path, headers=headers)
                    response = conn.getresponse()
                    body = response.read()
                except (http.client.HTTPException, OSError) as exc:
                    last_error = exc
                    self._drop(host)
                    continue

                if response.status != 200:
                    self._drop(host)
                    detail = body[:300].decode("utf-8", errors="replace")
                    raise RuntimeError(f"GET {url} 失敗：HTTP {response.status} {detail}")
                try:
                    return json.loads(body.decode("utf-8"))
                except json.JSONDecodeError as exc:
                    self._drop(host)
                    detail = body[:300].decode("utf-8", errors="replace")
                    raise RuntimeError(f"GET {url} 回傳非 JSON：{detail}") from exc

        raise RuntimeError(f"GET {url} 失敗：{last_error}")

    def warm_up(self, hosts: tuple[str, ...], timeout: float) -> None:
        """強制重建連線。

        不能只在 conn.sock is None 時才 connect：等開賣時連線可能已閒置好幾小時、
        被伺服器悄悄關掉，我方的 sock 仍是非 None，於是熱身變成 no-op，
        開賣第一發還是得付完整握手（實測 97ms vs 正常 14ms）。
        熱身本來就跑在開賣前幾秒，直接重連才保證拿到活的連線。
        """
        with self._lock:
            for host in hosts:
                self._drop(host)
                try:
                    conn = self._connection(host, timeout)
                    conn.connect()
                except (http.client.HTTPException, OSError) as exc:
                    self._drop(host)
                    print(f"[熱身] {host} 連線熱身失敗（不影響流程）：{exc}")

    def close_all(self) -> None:
        with self._lock:
            for host in list(self._connections):
                self._drop(host)


HTTP_SESSION = HttpSession()


def get_json(url: str, timeout: float = STATIC_REQUEST_TIMEOUT_SECONDS) -> dict[str, Any]:
    return HTTP_SESSION.get_json(url, timeout)


def _session_sort_key(session: dict[str, Any]) -> tuple[float, str]:
    """官方 sortedIndex 優先；缺值或格式異常的場次排到最後。"""

    try:
        index = float(session.get("sortedIndex"))
    except (TypeError, ValueError):
        index = float("inf")
    return index, str(session.get("sessionId") or "")


async def resolve_event_route(url: str) -> EventRoute:
    """把 activity URL 等待並解析成可供後續流程使用的 EventRoute。

    若同時公開多個場次，依 TicketPlus 自己的 sortedIndex 選第一筆，並把全部
    候選印出，避免自動選擇默默發生。
    """

    parsed = parse_event_url(url)
    if parsed.session_hash:
        return EventRoute(parsed.event_hash, parsed.session_hash)

    sessions_url = f"{CONFIG_API_BASE}/getS3?path=event/{parsed.event_hash}/sessions.json"
    print(f"[場次] 偵測到 activity URL，等待 TicketPlus 公開 sessionId：{sessions_url}")
    last_report_at = 0.0

    while True:
        try:
            data = await asyncio.to_thread(
                get_json, sessions_url, STATIC_REQUEST_TIMEOUT_SECONDS
            )
            sessions = data.get("sessions") or []
            if not isinstance(sessions, list):
                raise RuntimeError(f"sessions.json 格式異常：{data}")
            visible = sorted(
                (
                    session for session in sessions
                    if isinstance(session, dict)
                    and session.get("sessionId")
                    and not session.get("hidden")
                ),
                key=_session_sort_key,
            )
        except FATAL_EXCEPTIONS:
            raise
        except Exception as exc:
            visible = []
            sessions = []
            now = time.monotonic()
            if now - last_report_at >= POLL_REPORT_INTERVAL_SECONDS:
                print(f"[場次] 讀取場次失敗，會繼續重試：{type(exc).__name__}: {exc}")
                last_report_at = now

        if visible:
            if len(visible) > 1:
                print(f"[場次] 找到 {len(visible)} 個可見場次，依 sortedIndex 選第一筆：")
                for session in visible:
                    candidate_url = (
                        f"{TICKETPLUS_ORIGIN}/order/{parsed.event_hash}/"
                        f"{session['sessionId']}"
                    )
                    print(
                        f"  - sortedIndex={session.get('sortedIndex')} "
                        f"{session.get('name') or '(未命名)'}：{candidate_url}"
                    )

            chosen = visible[0]
            route = EventRoute(parsed.event_hash, str(chosen["sessionId"]))
            order_url = (
                f"{TICKETPLUS_ORIGIN}/order/{route.event_hash}/{route.session_hash}"
            )
            print(
                f"[場次] 已選擇：{chosen.get('name') or '(未命名)'} "
                f"（sortedIndex={chosen.get('sortedIndex')}）"
            )
            print(f"[場次] 完整購票網址：{order_url}")
            return route

        now = time.monotonic()
        if now - last_report_at >= POLL_REPORT_INTERVAL_SECONDS:
            hidden_count = sum(
                1 for session in sessions
                if isinstance(session, dict) and session.get("hidden")
            )
            print(
                f"[場次] sessionId 尚未公開（共 {len(sessions)} 筆，"
                f"hidden {hidden_count} 筆），持續等待..."
            )
            last_report_at = now
        await asyncio.sleep(SESSION_DISCOVERY_INTERVAL_SECONDS)

async def load_static_event_data(
    route: EventRoute,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    print("[2/5] 載入場次、票種與票區資料...")
    sessions_url = f"{CONFIG_API_BASE}/getS3?path=event/{route.event_hash}/sessions.json"
    products_url = f"{CONFIG_API_BASE}/getS3?path=event/{route.event_hash}/products.json"
    areas_url = f"{CONFIG_API_BASE}/getS3?path=event/{route.event_hash}/ticketAreas.json"
    # 這三個請求都打同一個 host，而 HttpSession 對每個 host 只維持一條連線、
    # 整段請求都在鎖裡，所以用 asyncio.gather 也只會互相排隊（實測單發 15ms、
    # 三發 49ms）。與其留一個看起來並行、實際序列的寫法，不如照實寫成循序。
    sessions_data = await asyncio.to_thread(get_json, sessions_url, STATIC_REQUEST_TIMEOUT_SECONDS)
    products_data = await asyncio.to_thread(get_json, products_url, STATIC_REQUEST_TIMEOUT_SECONDS)
    areas_data = await asyncio.to_thread(get_json, areas_url, STATIC_REQUEST_TIMEOUT_SECONDS)

    sessions = [
        item for item in sessions_data.get("sessions", [])
        if item.get("sessionId") == route.session_hash and not item.get("hidden")
    ]
    products = [
        item for item in products_data.get("products", [])
        if item.get("sessionId") == route.session_hash and not item.get("hidden")
    ]
    areas = [
        item for item in areas_data.get("ticketAreas", [])
        if item.get("sessionId") == route.session_hash and not item.get("hidden")
    ]

    if not products:
        raise RuntimeError("此場次找不到可見票種。")
    print(f"[2/5] 找到 {len(sessions)} 個場次、{len(products)} 個票種、{len(areas)} 個票區。")
    return sessions, products, areas


async def load_live_ticket_data(
    products: list[dict[str, Any]],
    areas: list[dict[str, Any]],
    reload: bool,
) -> dict[str, Any]:
    params: dict[str, str] = {"productId": ",".join(item["productId"] for item in products)}
    if areas:
        params["ticketAreaId"] = ",".join(item["ticketAreaId"] for item in areas)
    if reload:
        # 這裡刻意跟官方前端一致。TicketPlus 的 SPA 是 getInfos(params, reload) ->
        # `...&${reload ? "reload=false" : ""}`，也就是「更新票數」那條路徑送的
        # 就是字串 reload=false，第一次載入則完全不帶這個參數。命名雖然反直覺，
        # 但照抄官方行為最安全，不要自作主張改成 reload=true。
        params["reload"] = "false"
    url = f"{CONFIG_API_BASE}/get?{urlencode(params)}"
    data = await asyncio.to_thread(get_json, url, LIVE_REQUEST_TIMEOUT_SECONDS)
    if data.get("errCode") != "00":
        raise RuntimeError(f"取得票數設定失敗：{data}")
    return data["result"]

def direct_reserve_seats_enabled(candidate: TicketCandidate, sessions: list[dict[str, Any]]) -> bool:
    return bool(candidate.ticket_area_id and sessions and sessions[0].get("ticketArea"))

async def browser_post_json(
    page: Page,
    url: str,
    payload: dict[str, Any],
    token: str,
    with_credentials: bool,
    timeout_seconds: float = DIRECT_REQUEST_TIMEOUT_SECONDS,
) -> tuple[int, dict[str, Any]]:
    """在瀏覽器裡送出 POST，逾時由瀏覽器端的 AbortController 負責。

    逾時一定要在 JS 裡做。原本是在 Python 這端用 asyncio.wait_for 包住 evaluate，
    但那只取消 Python 的等待，瀏覽器裡的 fetch 會繼續跑完——實測 0.5 秒取消後，
    那個 fetch 照樣在第 2 秒拿到回應，而我們早就走掉了。

    但要講清楚 AbortController 的極限：它中止的是本地的連線與等待，**無法**取消
    伺服器已經收到的那一發。所以逾時只代表「不知道結果」，不代表「沒成立」。
    reserve 逾時後真正的保險是 report["reserveUncertain"]，由外層去 confirm 頁確認。
    """
    result = await page.evaluate(
        """
        async ({ url, payload, token, withCredentials, timeoutMs }) => {
          const controller = new AbortController();
          const timer = setTimeout(() => controller.abort(), timeoutMs);
          try {
            const response = await fetch(url, {
              method: "POST",
              credentials: withCredentials ? "include" : "same-origin",
              headers: {
                "content-type": "application/json",
                "authorization": `Bearer ${token}`
              },
              body: JSON.stringify(payload),
              signal: controller.signal
            });
            const data = await response.json().catch(() => ({}));
            return { status: response.status, data };
          } catch (err) {
            return {
              status: 0,
              data: null,
              aborted: err && err.name === "AbortError",
              error: String(err)
            };
          } finally {
            clearTimeout(timer);
          }
        }
        """,
        {
            "url": url,
            "payload": payload,
            "token": token,
            "withCredentials": with_credentials,
            "timeoutMs": int(timeout_seconds * 1000),
        },
    )
    if result.get("data") is None:
        reason = "逾時中止" if result.get("aborted") else "請求失敗"
        return 0, {"errCode": "REQUEST_TIMEOUT", "message": f"{reason}：{result.get('error')}"}
    return int(result["status"]), result["data"]

def raise_if_terminal(source: str, data: dict[str, Any] | None) -> None:
    """碰到重試也沒用的錯誤碼就中止，不要安靜地無限重試。"""
    if not isinstance(data, dict):
        return
    code = str(data.get("errCode") or "")
    reason = TERMINAL_ERROR_CODES.get(code)
    if reason is None:
        return
    detail = str(data.get("errMsg") or data.get("errDetail") or "")
    message = f"{source} 回傳 errCode={code}，停止搶票。\n  原因：{reason}"
    if detail:
        message += f"\n  後端訊息：{detail}"
    message += f"\n  完整回應：{json.dumps(data, ensure_ascii=False)}"
    raise TicketPlusTerminalError(message)


async def direct_enqueue_and_reserve(
    page: Page,
    user_info: dict[str, Any],
    candidate: TicketCandidate,
    sessions: list[dict[str, Any]],
) -> dict[str, Any]:
    reserve_seats = direct_reserve_seats_enabled(candidate, sessions)
    payload: dict[str, Any] = {
        "products": [{"productId": candidate.product_id, "count": TICKET_COUNT}],
    }
    if reserve_seats:
        payload.update(
            {
                "reserveSeats": True,
                "consecutiveSeats": DIRECT_CONSECUTIVE_SEATS,
                "finalizedSeats": True,
            }
        )

    print("[直搶] 已準備 API 搶票內容：")
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    if DRY_RUN:
        return {"dryRun": True, "candidate": candidate.__dict__, "payload": payload}

    token = user_info.get("access_token")
    if not token:
        raise RuntimeError("缺少 access_token，無法直接呼叫搶票 API。")

    print("[直搶] 呼叫 queue/enqueue API...")
    report: dict[str, Any] = {"attempts": [], "reserveResponse": None}
    enqueue_data: dict[str, Any] | None = None

    for attempt in range(1, DIRECT_MAX_ATTEMPTS + 1):
        print(f"[直搶] 第 {attempt} 次呼叫 queue/enqueue...")
        try:
            status, enqueue_data = await asyncio.wait_for(
                browser_post_json(page, f"{QUEUE_API_BASE}/enqueue", payload, token, with_credentials=True),
                timeout=DIRECT_REQUEST_TIMEOUT_SECONDS + EVALUATE_TIMEOUT_MARGIN_SECONDS,
            )
        except FATAL_EXCEPTIONS:
            # 程式本身寫錯了。偽裝成 REQUEST_TIMEOUT 會讓 bug 完全看不見。
            raise
        except Exception as exc:
            status = 0
            enqueue_data = {"errCode": "REQUEST_TIMEOUT", "message": f"瀏覽器 session API 請求逾時或失敗：{exc}"}
        report["attempts"].append({"attempt": attempt, "status": status, "data": enqueue_data})
        print(f"[直搶] 第 {attempt} 次回應：HTTP {status} {json.dumps(enqueue_data, ensure_ascii=False)}")
        raise_if_terminal("queue/enqueue", enqueue_data)
        if enqueue_data.get("errCode") == "REQUEST_TIMEOUT":
            break

        if status == 200 and enqueue_data.get("errCode") == "00":
            break

        if str(enqueue_data.get("errCode")) != "137":
            print("[直搶] queue/enqueue 回傳非 Pending 錯誤，本輪停止並交回外層重新選票。")
            break

        if attempt >= DIRECT_MAX_ATTEMPTS:
            # 最後一圈了，睡完也不會再打，直接交回外層省下這段等待。
            print(f"[直搶] 連續 {attempt} 次 Pending，本輪結束交回外層重新選票。")
            break

        wait_second = float(enqueue_data.get("waitSecond") or 0)
        if wait_second > 0:
            print(f"[直搶] API 要求等待 {wait_second:g} 秒後重試。")
        await asyncio.sleep(wait_second if wait_second > 0 else DIRECT_RETRY_INTERVAL_SECONDS)

    report["enqueueResponse"] = enqueue_data
    if not enqueue_data or enqueue_data.get("errCode") != "00" or not enqueue_data.get("uuid"):
        return report

    reserve_payload = {**payload, "uuid": enqueue_data["uuid"]}
    try:
        status, reserve_data = await asyncio.wait_for(
            browser_post_json(page, f"{TICKET_API_BASE}/reserve", reserve_payload, token, with_credentials=False),
            timeout=DIRECT_REQUEST_TIMEOUT_SECONDS + EVALUATE_TIMEOUT_MARGIN_SECONDS,
        )
    except FATAL_EXCEPTIONS:
        raise
    except Exception as exc:
        status = 0
        reserve_data = {"errCode": "REQUEST_TIMEOUT", "message": f"瀏覽器 session reserve 請求逾時或失敗：{exc}"}

    # reserve 送出後沒收到回應，跟「明確被拒絕」是兩回事：請求可能已經在後端成立訂單。
    # 標記成待確認，讓外層去 confirm 頁看一眼，而不是直接當成失敗繼續搶。
    if reserve_data.get("errCode") == "REQUEST_TIMEOUT":
        report["reserveUncertain"] = True
        print("[直搶] ticket/reserve 沒有拿到回應，訂單可能已經成立，交給 confirm 頁確認。")

    report["reservePayload"] = reserve_payload
    report["reserveStatus"] = status
    report["reserveResponse"] = reserve_data
    report["currentUrl"] = page.url
    # errCode/orderId 由外層的每輪摘要負責印，這裡只補摘要看不到的錯誤訊息，避免重複。
    detail = reserve_data.get("errMsg") or reserve_data.get("errDetail") or reserve_data.get("message")
    if detail:
        print(f"[直搶] ticket/reserve errCode={reserve_data.get('errCode')}：{detail}")
    raise_if_terminal("ticket/reserve", reserve_data)
    return report
