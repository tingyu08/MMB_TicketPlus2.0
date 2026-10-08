# -*- coding: utf-8 -*-
"""設定載入與驗證：.env、常數、錯誤碼表、時間格式解析。

這個模組不相依專案內其他模組，是所有模組的底層。
"""

from __future__ import annotations

import ast
import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parent

def parse_env_value(value: str) -> str:
    """解析 .env 的值：處理引號與行內註解。

    有引號就以引號為準，裡面的 # 原樣保留（URL 的錨點、密碼裡的 # 都靠這個）。
    沒引號才把「空白 + #」之後的內容當註解切掉，這是 dotenv 的慣例；
    緊貼著的 abc#def 不算註解，因為那多半是值的一部分。
    """
    value = value.strip()
    if value[:1] in {"'", '"'}:
        quote = value[0]
        end = value.find(quote, 1)
        return value[1:end] if end != -1 else value[1:]
    return re.split(r"\s+#", value, maxsplit=1)[0].strip()


def load_env_file(path: Path) -> None:
    """讀 .env 進環境變數。已經存在的環境變數優先，不覆蓋。

    這是 dotenv 的慣例，也讓臨時覆寫變得可行，例如：
        DRY_RUN=True python TPfunc.py
    """
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), parse_env_value(value))

load_env_file(ROOT / ".env")

TICKETPLUS_ORIGIN = "https://ticketplus.com.tw"
USER_API_BASE = "https://api.ticketplus.com.tw/user/api/v1"
CONFIG_API_BASE = "https://apis.ticketplus.com.tw/config/api/v1"
QUEUE_API_BASE = "https://queue.ticketplus.com.tw/queue/api/v1"
TICKET_API_BASE = "https://api.ticketplus.com.tw/ticket/api/v1"

# 設定錯誤在這裡累積，由 require_config() 一次拋出。
#
# 不在模組層級直接 raise 的原因：這個模組是被 `from config import ...` 載入的，
# 那個時間點還在 TPfunc.py 的 import 階段，__main__ 的 try/except 根本還沒開始，
# 所以再友善的訊息也只會被包在一整段 traceback 裡吐出來。累積到 require_config()
# 才拋，訊息就會走正常的 [失敗] 輸出，而且能一次講完所有錯誤而不是只講第一個。
_CONFIG_ERRORS: list[str] = []


def env_bool(name: str, default: bool = False) -> bool:
    """空字串一律當成沒設定，跟 env_int / env_float / env_literal 一致。

    這件事在布林值上特別要緊：三個布林設定的預設都是 True，而原本的寫法會讓
    `DRY_RUN=` 落到「值不在真值集合裡」而變成 False。使用者把值刪掉的本意是
    「不設定、用預設」，拿到的卻是相反的結果——而 DRY_RUN 反過來就是真的下單。
    """
    raw = env_raw(name, "")
    if not raw:
        return default
    return raw.lower() in {"1", "true", "yes", "y", "on"}


def env_raw(name: str, default: str) -> str:
    """取原始字串。空字串一律當成沒設定。

    `.env` 裡「留空代表不指定」是這個專案通用的寫法（PRIORITY_PRICE=、
    DIRECT_PRODUCT_ID= 都是），但 os.getenv(name, default) 只有在 key 不存在時
    才會回 default，key 存在而值是空的會拿到 ""，數值欄位就會炸在那裡。
    """
    raw = os.getenv(name)
    if raw is None:
        return default
    raw = raw.strip().strip('"').strip()
    return raw if raw else default


def env_literal(name: str, default: Any) -> Any:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return ast.literal_eval(raw)
    except (SyntaxError, ValueError):
        _CONFIG_ERRORS.append(f"{name} 必須是 Python/JSON 字面值，目前是：{raw}")
        return default


def env_int(name: str, default: str) -> int:
    """.env 打錯字時給出看得懂的訊息，而不是原生的 invalid literal for int()。"""
    raw = env_raw(name, default)
    try:
        return int(raw)
    except ValueError:
        _CONFIG_ERRORS.append(f"{name} 必須是整數，目前是：{raw!r}")
        return int(default)


def env_float(name: str, default: str) -> float:
    raw = env_raw(name, default)
    try:
        return float(raw)
    except ValueError:
        _CONFIG_ERRORS.append(f"{name} 必須是數字，目前是：{raw!r}")
        return float(default)

URL = os.getenv("URL", "").strip().strip('"')
ACCOUNT = os.getenv("ACCOUNT", "").strip().strip('"')
PASSWORD = os.getenv("PASSWORD", "").strip().strip('"')
COUNTRY_CODE = os.getenv("COUNTRY_CODE", "886").strip().strip('"')
TICKET_COUNT = env_int("TICKET_COUNT", "1")
GRAB_ALL_AREAS = env_bool("GRAB_ALL_AREAS", True)

def _parse_target_prices() -> list[int]:
    raw = env_literal("TARGET_PRICES", [5800])
    if not isinstance(raw, (list, tuple)):
        _CONFIG_ERRORS.append(f"TARGET_PRICES 必須是列表，例如 [2600, 1000]；目前是：{raw!r}")
        return []
    try:
        return [int(price) for price in raw]
    except (TypeError, ValueError):
        _CONFIG_ERRORS.append(f"TARGET_PRICES 的每一項都必須是整數，目前是：{raw!r}")
        return []


def _parse_priority_price() -> int | None:
    raw = env_literal("PRIORITY_PRICE", None)
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        _CONFIG_ERRORS.append(f"PRIORITY_PRICE 必須是整數或留空，目前是：{raw!r}")
        return None


TARGET_PRICES = _parse_target_prices()
PRIORITY_PRICE = _parse_priority_price()

# 沒票時每秒會刷幾十次，逐次列印會把 log 洗掉，改成固定秒數回報一次進度。
POLL_REPORT_INTERVAL_SECONDS = 2.0
# 沒票時輪詢票數的重試間隔（秒）；設為 0 代表全速不等待。
POLL_INTERVAL_SECONDS = env_float("POLL_INTERVAL_SECONDS", "0.1")
# 整場沒有任何 onsale 票種時（賣完了）用這個間隔退避，不要空轉打 API。
SOLD_OUT_POLL_INTERVAL_SECONDS = 2.0
# 一輪 queue/reserve 真的失敗後的間隔。這跟「沒票時的輪詢」是兩件事：
# 失敗代表剛跟後端互動過，立刻重打沒有意義，留一點間隔比較安全。
CYCLE_RETRY_INTERVAL_SECONDS = 0.3
# activity URL 尚未公開場次時的固定輪詢間隔。這跟票數輪詢採同一節奏，
# 不另外增加一個幾乎不會調整的環境變數。
SESSION_DISCOVERY_INTERVAL_SECONDS = 0.3

HEADLESS = env_bool("HEADLESS", True)
DRY_RUN = env_bool("DRY_RUN", True)
DRY_RUN_ALLOW_UNAVAILABLE = env_bool("DRY_RUN_ALLOW_UNAVAILABLE", True)
KEEP_BROWSER_SECONDS = env_float("KEEP_BROWSER_SECONDS", "300")

DIRECT_ENQUEUE_AT = os.getenv("DIRECT_ENQUEUE_AT", "").strip().strip('"')
DIRECT_PRODUCT_ID = os.getenv("DIRECT_PRODUCT_ID", "").strip().strip('"')
FIRST_ROUND_CHECK_LIVE = env_bool("FIRST_ROUND_CHECK_LIVE", True)
DIRECT_CONSECUTIVE_SEATS = env_bool("DIRECT_CONSECUTIVE_SEATS", False)
DIRECT_RETRY_INTERVAL_SECONDS = 0.15
DIRECT_MAX_ATTEMPTS = env_int("DIRECT_MAX_ATTEMPTS", "10")
DIRECT_REQUEST_TIMEOUT_SECONDS = env_float("DIRECT_REQUEST_TIMEOUT_SECONDS", "3")
# 逾時由瀏覽器端的 AbortController 負責；Python 這層的 wait_for 只是防瀏覽器整個沒回應
# （page.evaluate 卡住）的保險，所以要比 JS 的逾時晚一點觸發，讓 JS 有機會先中止。
EVALUATE_TIMEOUT_MARGIN_SECONDS = 2.0

# access_token 實測只活 3599 秒（1 小時），而登入是在等待開賣之前做的。
# 提前一小時以上開著等，開賣瞬間 token 就已經死了，所以要在快到期時換新的。
TOKEN_REFRESH_MARGIN_SECONDS = 600.0

# 靜態資料只在啟動時抓一次，可以等久一點；輪詢票數要快，逾時就丟掉重打，
# 不能讓單次請求卡住整個輪詢節奏。
STATIC_REQUEST_TIMEOUT_SECONDS = 20.0
LIVE_REQUEST_TIMEOUT_SECONDS = 2.0

# 開賣前幾秒先把連線握好手（順便換新 token），避免第一發搶票請求還要付
# DNS/TCP/TLS 的代價。等待迴圈會保證真的在這個秒數觸發，不會睡過頭。
WARM_UP_LEAD_SECONDS = 5.0
# 等待期間單次最長睡多久就醒來重新對時，避免長睡期間時鐘被調整而算錯。
MAX_SLEEP_CHUNK_SECONDS = 30.0
# 剩這麼多秒時改成密集輪詢，把送出時間的誤差壓到 50ms 等級。
FINE_APPROACH_SECONDS = 2.0

# 用 HTTP Date header 推估伺服器時間；Date 只有秒精度，所以靠「偵測跳秒的瞬間」
# 把誤差壓到取樣間隔等級（約 ±50ms）。
# 必須挑一個沒有 CDN 快取的 host：apis.ticketplus.com.tw 的回應帶 Age header，
# Date 是被快取住的舊時間，永遠不會跳秒。queue host 沒有快取，而且它正是搶票要race
# 的對象，拿它校時最貼近實際。這裡打的是不存在的路徑（回 404），不會觸發任何排隊。
CLOCK_SYNC_HOST = "queue.ticketplus.com.tw"
CLOCK_SYNC_PATH = "/"
CLOCK_SYNC_MAX_SAMPLES = 20
CLOCK_SYNC_INTERVAL_SECONDS = 0.08
# 提前幾小時開著等時，啟動時量的偏差可能已經不準（本機時鐘會被 NTP 調整）。
# 開賣前這個秒數會重新量一次。留得比熱身寬鬆，因為量測本身要花約 2.8 秒。
CLOCK_RESYNC_LEAD_SECONDS = 60.0

# 開購票頁時等 networkidle 的上限。開賣當下頁面請求不斷，networkidle 可能永遠不到，
# 而這個等待會發生在只有幾秒的熱身窗口裡，所以要壓短；啟動時的第一次載入才用長的。
WARM_UP_PAGE_IDLE_TIMEOUT_MS = 2000
STARTUP_PAGE_IDLE_TIMEOUT_MS = 10000

# confirm 頁的判定字樣。只認一組字串太脆弱，官方改文案就會永遠驗證失敗；
# 但放太寬又會誤判成功而停止搶票，所以採「命中任兩個才算」。
CONFIRM_PAGE_MARKERS = ("購票明細", "合計", "完成填寫資料", "確認訂單")
CONFIRM_PAGE_MIN_MARKER_HITS = 2

# 這幾種例外只會來自程式本身的錯誤，不可能是 TicketPlus 暫時性的回應問題。
# 重試它們只會用同一個 bug 洗版 log，所以直接讓程式停下來。
FATAL_EXCEPTIONS = (TypeError, AttributeError, NameError)

# 同一個錯誤連續重複這麼多次就開始大聲警告，讓「其實卡死了」不會被誤認成正常輪詢。
SAME_ERROR_WARN_EVERY = 10

# 重試再多次也不可能成功的 TicketPlus 錯誤碼，遇到就停下來把原因講清楚。
# 對應關係來自官方前端 errorHandler 的分支（chunk-3225fb1b）。
#
# 刻意不列入的碼：
#   121 指定票區已售完 -> 本輪停止、下輪重新刷新票數選其他票區。
#   113 該票區沒座位 / 116 沒座位或湊不出連號 -> 下一輪可能就有，要繼續搶。
#   114 保留逾時 / 110 流量管控 -> 官方也是重新 init() 後繼續，屬於暫時性。
#   999 -> 這其實是官方前端自己在 axios .catch() 裡塞的代碼，網路失敗也會變成 999，
#         不是可靠的伺服器終局訊號，當成終局會讓一次網路抖動就中斷搶票。
_PURCHASE_LIMIT_REASON = "已達購買上限，這個帳號在這場已經不能再買了。"

TERMINAL_ERROR_CODES: dict[str, str] = {
    "101": "保留失敗；官方前端在這個碼會強制登出重登，代表登入狀態已經失效。請重新確認 .env 的 ACCOUNT / PASSWORD。",
    "103": "帳號狀態異常；官方前端在這個碼一樣會強制登出重登。請先用瀏覽器手動登入確認帳號正常。",
    **{code: _PURCHASE_LIMIT_REASON for code in ("111", "112", "115")},
}


class TicketPlusTerminalError(RuntimeError):
    """代表再怎麼重試都不會成功的狀況，直接中止整個流程。"""

@dataclass(frozen=True)
class EventRoute:
    event_hash: str
    session_hash: str


@dataclass(frozen=True)
class EventUrl:
    """從 .env URL 解析出的輸入；activity URL 可以暫時沒有 session hash。"""

    event_hash: str
    session_hash: str | None

def require_config() -> None:
    # 先報載入階段累積下來的格式錯誤。一次講完，不要修一個才發現還有下一個。
    if _CONFIG_ERRORS:
        raise ValueError(".env 設定有誤：\n  - " + "\n  - ".join(_CONFIG_ERRORS))

    missing = [name for name, value in {"URL": URL, "ACCOUNT": ACCOUNT, "PASSWORD": PASSWORD}.items() if not value]
    if missing:
        raise ValueError(f".env 缺少必要設定：{', '.join(missing)}")
    # activity URL 可以沒有 session hash，但 URL 結構仍要在啟動瀏覽器與登入前驗證。
    parse_event_url(URL)
    if TICKET_COUNT < 1:
        raise ValueError("TICKET_COUNT 必須大於等於 1")
    if not GRAB_ALL_AREAS and not TARGET_PRICES:
        raise ValueError("GRAB_ALL_AREAS=False 時必須設定 TARGET_PRICES")

    # 在這裡就把時間格式驗掉。否則格式錯誤要等到搶票迴圈裡才拋，
    # 而迴圈會把它當成「這輪沒搶到」一直重試，變成無限錯誤洗版。
    target = parse_target_time(DIRECT_ENQUEUE_AT)
    if target is not None:
        # 把解讀結果印出來，寫錯時區或日期時一眼就看得到，不用等到搶完才發現。
        print(f"開始時間：{DIRECT_ENQUEUE_AT} -> 解讀為 {target.isoformat()}")
        if (target - datetime.now(target.tzinfo)).total_seconds() <= 0:
            print(f"[警告] DIRECT_ENQUEUE_AT={DIRECT_ENQUEUE_AT} 已經過期，程式會立刻開始搶票。")


def parse_event_url(url: str) -> EventUrl:
    """接受完整 order/seat URL，或只有 event hash 的 activity URL。"""

    parts = [part for part in urlsplit(url).path.split("/") if part]
    for i, part in enumerate(parts):
        if part == "activity" and i + 1 < len(parts):
            return EventUrl(event_hash=parts[i + 1], session_hash=None)
        if part in {"order", "seat"} and i + 2 < len(parts):
            return EventUrl(event_hash=parts[i + 1], session_hash=parts[i + 2])
    raise ValueError(
        "URL 必須是 /activity/{eventHash} 或 /order/{eventHash}/{sessionHash}："
        f"{url}"
    )


def parse_event_route(url: str) -> EventRoute:
    """解析已包含 session hash 的網址；保留給需要完整 route 的呼叫端。"""

    parsed = parse_event_url(url)
    if not parsed.session_hash:
        raise ValueError(f"activity URL 尚未解析出 session hash：{url}")
    return EventRoute(event_hash=parsed.event_hash, session_hash=parsed.session_hash)

# 手寫時間常見的各種寫法都接受：月/日沒補零、用斜線、用空格分隔、
# 秒省略、時區寫 +8:00 或 +0800 或 Z、整個時區省略（當成本機時區）。
TARGET_TIME_PATTERN = re.compile(
    r"""^\s*
    (?P<year>\d{4})[-/.](?P<month>\d{1,2})[-/.](?P<day>\d{1,2})
    [T\s]+
    (?P<hour>\d{1,2}):(?P<minute>\d{1,2})(?::(?P<second>\d{1,2})(?P<fraction>\.\d+)?)?
    \s*
    (?P<tz>Z|[+-]\d{1,2}:?\d{2})?
    \s*$""",
    re.VERBOSE | re.IGNORECASE,
)

TARGET_TIME_HINT = (
    "DIRECT_ENQUEUE_AT 看不懂：{value!r}\n"
    "  可接受的寫法（月/日不用補零、時區可省略成本機時間）：\n"
    "    2026-08-08T12:00:00+08:00\n"
    "    2026-08-8 12:00:00\n"
    "    2026/8/8 12:00\n"
    "    2026-08-08T12:00"
)


def normalize_timezone(raw: str | None) -> str:
    if not raw:
        return ""
    if raw.upper() == "Z":
        return "+00:00"
    sign, body = raw[0], raw[1:].replace(":", "")
    # +8:00 -> +0800 -> +08:00
    if len(body) == 3:
        body = "0" + body
    return f"{sign}{body[:2]}:{body[2:]}"


def parse_target_time(value: str) -> datetime | None:
    if not value or not value.strip():
        return None

    match = TARGET_TIME_PATTERN.match(value)
    if not match:
        raise ValueError(TARGET_TIME_HINT.format(value=value))

    parts = match.groupdict()
    normalized = (
        f"{parts['year']}-{int(parts['month']):02d}-{int(parts['day']):02d}"
        f"T{int(parts['hour']):02d}:{int(parts['minute']):02d}:{int(parts['second'] or 0):02d}"
        f"{parts['fraction'] or ''}{normalize_timezone(parts['tz'])}"
    )
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        # 格式對但日期本身不存在，例如 2026-02-30 或 25 點。
        raise ValueError(f"DIRECT_ENQUEUE_AT 不是有效的時間：{value!r}（解析成 {normalized}）") from exc

    if parsed.tzinfo is None:
        return parsed.astimezone()
    return parsed
