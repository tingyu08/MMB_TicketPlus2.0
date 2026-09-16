# MMB TicketPlus 2.0

用 Playwright 開瀏覽器 session，登入後直接呼叫 TicketPlus 的 queue / reserve API，成功後把同一個瀏覽器導到 confirm 頁。


## 執行方式

```powershell
python -u TPfunc.py
```

虛擬環境 Python：

```powershell
& "C:\Coding\.venv\Scripts\python.exe" -u TPfunc.py
```

## 檔案結構

```text
TPfunc.py     入口：main、搶票主迴圈、成功判斷
config.py     .env 載入、所有常數、require_config、時間格式解析、錯誤碼表
api.py        HttpSession、登入、靜態/即時票數、queue/enqueue、ticket/reserve
selection.py  TicketCandidate、選票邏輯、沒票時的輪詢
timing.py     跟伺服器校時、連線熱身、等待開賣時間
browser.py    找瀏覽器執行檔、開購票頁、confirm 驗證、成功後導向
```

相依方向是單向的：`config` 不相依任何自家模組，`api` 只用 `config`，其餘往上疊，`TPfunc.py` 才把它們組起來。

## 主流程

1. 讀取 `.env`，並在這個階段就驗證設定（缺必填欄位、`DIRECT_ENQUEUE_AT` 格式錯誤都會直接停止，不會帶著錯誤設定進搶票迴圈）。
   - 值可以加引號，引號內的 `#` 會原樣保留（網址錨點、密碼裡的 `#`）。
   - 沒加引號時，「空白 + `#`」之後算行內註解會被切掉；`abc#def` 這種緊貼的不算註解。
   - 數值與列表欄位留空等於沒設定，會退回程式的預設值。
2. 解析 `URL`：
   - 填 `/order/{eventHash}/{sessionHash}` 時直接使用原本的 event/session。
   - 填 `/activity/{eventHash}` 時，每 0.3 秒讀取一次公開的 `sessions.json`；
     尚未公開或只有 hidden 場次就持續等待，公開後自動組成完整 order URL。
   - 一個 activity 同時有多個可見場次時，依 TicketPlus 的 `sortedIndex` 選第一筆，
     並在 log 列出所有候選與實際選擇。
3. 如果有設定 `DIRECT_ENQUEUE_AT`，先跟伺服器校時（見「開賣時間校時」）。
4. 使用 TicketPlus login API 登入。
5. 把登入資訊寫入瀏覽器 cookies / localStorage。
6. 開啟購票頁，讓 TicketPlus 前端初始化瀏覽器 session。
7. 載入靜態活動資料：
   - sessions
   - products
   - ticketAreas
8. 等待 `DIRECT_ENQUEUE_AT`；到點前 5 秒先熱身連線（見「連線熱身」）。
9. `FIRST_ROUND_CHECK_LIVE=True`（預設）時，第一輪先刷新即時票數，依照優先票區與 fallback 規則選擇有票候選。
   設成 `False` 才沿用靜態直搶，不先看庫存，直接使用靜態票種呼叫 queue。
   靜態直搶未指定 `DIRECT_PRODUCT_ID` 時會挑 `sortedIndex` 最小的那一筆。實測 79 場裡有
   72 場（91%）這一筆剛好就是最貴的那一區——該場 `sortedIndex` 全部相同時必定成立；
   有差異時就不保證（最極端一場會挑到 300 元，而該場最高是 1850 元），這種場次要指定
   `DIRECT_PRODUCT_ID` 才能確定搶哪一區。
10. 後續輪次一律持續刷新票數，不設等待秒數上限；直到找到候選票才進 queue：
    - `DIRECT_PRODUCT_ID` 當下可售且數量足夠：優先選指定區域。
    - 指定區域當下不可售或數量不足：再依 `GRAB_ALL_AREAS`、`TARGET_PRICES`、`PRIORITY_PRICE` 選 fallback 候選。
11. 使用同一個瀏覽器 session 呼叫 `queue/enqueue`。
12. 如果 `queue/enqueue` 回 `137 Pending`，依照後端給的 `waitSecond` 等待後重試。
    如果回 `121 TicketArea ... sold out`，本輪結束，下一輪重新刷新票數選其他有票區；不再視為帳號購買上限。
13. 如果 `queue/enqueue` 回 `uuid`，再呼叫 `ticket/reserve`。
14. 如果 `ticket/reserve` 回 `errCode=00`，判定正式搶票成功。
15. 如果 `ticket/reserve` 沒有拿到回應（逾時中止或連線失敗），**不當成失敗**：請求可能已經
    在後端成立訂單，所以會先導到 `/confirm/{eventHash}/{sessionHash}` 確認有沒有有效訂單，
    確認得到就算搶票成功，確認不到才回購票頁繼續搶。
16. 成功後導向 `/confirm/{eventHash}/{sessionHash}`；若無法停留，才 fallback 到 `/checkout/{orderId}` 或會員訂單頁。

## 票數輪詢速度

沒票時不額外等待：response 一回來、判斷沒票就立刻打下一發，所以**刷新間隔就等於單次 API 來回時間**。

程式對每個 host 維持一條長連線重複使用，省掉每次的 DNS / TCP / TLS 握手：

```text
每次刷新約 16ms  ->  實測約 55~65 次/秒
```

沒票期間不會逐次列印，改成每 2 秒回報一次累計次數與速率：

```text
[3/5] 已刷新 353 次 / 6.0 秒（約 58.7 次/秒）。
```

只有「一輪 queue/reserve 真的失敗」才會等 `CYCLE_RETRY_INTERVAL_SECONDS`（固定 0.3 秒）再開新的一輪。這跟沒票時的輪詢是兩件事。

## 開賣時間校時

本機時鐘慢 2 秒就等於晚 2 秒送出第一發搶票請求，所以有設定 `DIRECT_ENQUEUE_AT` 時會先跟伺服器對時：

```text
[校時] 伺服器時間比本機快 +0.062 秒（20 次取樣取最快 10 筆，誤差約 ±0.080 秒）。
```

- 啟動時量一次；開賣前 `CLOCK_RESYNC_LEAD_SECONDS`（預設 60 秒）會再量一次，因為提前幾小時開著等時本機時鐘可能已被 NTP 調整過。
- 對時對象是 `queue.ticketplus.com.tw`。不能用 `apis.ticketplus.com.tw`，它走 CDN、回應帶 `Age`，`Date` 是被快取住的舊時間。
- 打的是不存在的路徑（回 404），不會觸發任何排隊行為。
- 校時失敗會印出原因並直接改用本機時間，不會中斷搶票。
- 偏差超過 1 秒會另外提醒你去同步 Windows 系統時間。

## Token 續期

`access_token` 實測只活 **3599 秒（1 小時）**，而登入是在等待開賣**之前**完成的。提前一小時以上開著等，開賣瞬間就會帶著過期 token 送出第一發。

所以程式會在下列時機檢查並自動重新登入（剩餘不到 10 分鐘才換）：

- 開賣前的熱身階段，跟連線熱身一起做完。
- 之後每一輪搶票的開頭（沒接近到期就什麼都不做）。

兩個配套處理：

- 重新登入的第一步是 `page.goto(首頁)`，會把頁面帶離購票頁，所以續期後會自動導回購票頁。
- 續期失敗不會中斷該輪。會走到續期代表舊 token 還有約 10 分鐘可用，沿用它繼續搶，比在開賣前 5 秒放棄安全。

```text
[token] 剩餘 540 秒即將到期，重新登入換取新 token...
[token] 已更新，新的有效秒數 3599。
```

官方雖然有 `refresh_token`，但它的 HTTP 契約沒有完整暴露，所以這裡直接用同一支已驗證的登入 API。

## 連線熱身

搶票的 `queue/enqueue` 與 `ticket/reserve` 是從**瀏覽器**發出去的，Python 這端先連沒有用。所以到點前 5 秒會在頁面裡插入 `preconnect`，讓瀏覽器自己先完成 DNS + TCP + TLS：

```text
[熱身] 完成：https://queue.ticketplus.com.tw, https://api.ticketplus.com.tw
```

`preconnect` 只建立連線，不會送出任何 API 請求。`DIRECT_ENQUEUE_AT` 留空（立即開始）或已過期時，一樣會先熱身再送出第一發。

熱身確實會在 `WARM_UP_LEAD_SECONDS` 指定的秒數觸發——等待迴圈的睡眠以熱身點為上限，不會一覺睡過頭。

## 錯誤處理

- `TypeError` / `AttributeError` / `NameError` 視為程式本身的 bug，直接中斷，不重試。
- 網路與 API 錯誤會持續重試，不會中途放棄搶票。
- 同一個錯誤連續發生 10 次會印出警告，避免「其實卡死了」看起來像正常輪詢。

### 會直接中止的 TicketPlus 錯誤碼

這幾個碼重試再多次也不可能成功，遇到就停止並印出原因（結束碼 `2`）：

```text
101  保留失敗，登入狀態已失效（官方前端在這個碼會強制登出重登）
103  帳號狀態異常（同上）
111  已達購買上限
112  已達購買上限
115  已達購買上限
121  已達購買上限
```

以下屬於暫時性，會繼續搶：

```text
113  該票區沒座位了      下一輪可能就有
116  沒座位／湊不出連號   下一輪可能就有
114  保留逾時            官方也是重新 init() 後繼續
110  流量管控            同上
137  排隊中（Pending）
999  官方前端在 axios .catch() 自己塞的代碼，網路失敗也會變成 999，
     不是可靠的伺服器終局訊號，當成終局會讓一次網路抖動就中斷搶票
```

碼的對應取自官方前端 `errorHandler` 的分支。

## 成功判斷

### 正式成功

以下情況直接視為成功：

```json
{
  "reserveResponse": {
    "errCode": "00",
    "orderId": 123
  }
}
```

代表 `ticket/reserve` 已經建立 server 端保留訂單。

### 疑似成功，需要驗證

以下情況不會直接當成功：

```json
{
  "enqueueResponse": {
    "errCode": "00",
    "currentReservedOrderId": 123
  }
}
```

這代表 queue 層說目前有保留訂單，但不一定能在會員訂單或 confirm 頁看到。新版會立刻導向：

```text
/confirm/{eventHash}/{sessionHash}
```

並檢查頁面是否真的包含：

- `購票明細`
- `合計`

有看到才算成功；否則回購票頁繼續輪詢。

## Confirm 頁面規則

真正決定你能不能進 confirm 的是：

- 你的登入 session
- 後端是否有該 user 的 RESERVED 訂單
- 該訂單是否屬於同一個 event/session

如果沒有有效保留訂單，網站通常會把 confirm 頁轉回 order 頁。

## 重要環境變數

```env
# activity 或 order URL 都可以
URL=https://ticketplus.com.tw/activity/YOUR_EVENT_HASH
ACCOUNT=
PASSWORD=
COUNTRY_CODE=886
TICKET_COUNT=1
```

票種選擇：

```env
DIRECT_PRODUCT_ID=
FIRST_ROUND_CHECK_LIVE=True
GRAB_ALL_AREAS=True
TARGET_PRICES=[5800]
PRIORITY_PRICE=None
```

`DIRECT_PRODUCT_ID` 是輪詢時的優先票區。它當下沒票時，程式才使用其餘三個設定決定 fallback 範圍。

開始時間。留空代表程式啟動後立即開始：

```env
DIRECT_ENQUEUE_AT=2026-08-08T12:00:00+08:00
```

月、日、時不用補零，分隔符號可用 `-` `/` `.`，日期時間可用空格或 `T` 分隔，秒可省略，時區可寫 `+08:00` / `+8:00` / `+0800` / `Z`，整個時區省略時當成本機時區。下面這些都會被正確解讀成同一個時間：

```text
2026-08-08T12:00:00+08:00
2026-08-8 12:00:00+08:00
2026/8/8 12:00
2026.8.8 12:00:00+0800
```

啟動時會把解讀結果印出來，寫錯時區或日期一眼就看得到：

```text
開始時間：2026/8/8 12:00 -> 解讀為 2026-08-08T12:00:00+08:00
```

看不懂或不存在的時間（例如 `2026-02-30`、`25:00`）會在啟動時就報錯停止，不會進到搶票迴圈。

輪詢與 queue：

```env
DIRECT_CONSECUTIVE_SEATS=False
DIRECT_MAX_ATTEMPTS=10
DIRECT_REQUEST_TIMEOUT_SECONDS=3
```

`.env` 的值不會覆蓋已經存在的環境變數，所以可以臨時覆寫而不動檔案：

```bash
DRY_RUN=True python -u TPfunc.py
```

這幾個值固定在 `config.py`，不由 `.env` 調整：

```text
CYCLE_RETRY_INTERVAL_SECONDS  0.3   一輪 queue/reserve 失敗後的間隔
DIRECT_RETRY_INTERVAL_SECONDS 0.15  queue 沒給 waitSecond 時的重試間隔
LIVE_REQUEST_TIMEOUT_SECONDS  2     單次刷新票數的逾時
WARM_UP_LEAD_SECONDS          5     開賣前幾秒做連線熱身
```

沒票時不等待，`selection.py` 直接進下一次刷新（只讓出 event loop），所以刷新間隔就是 API 來回時間。

沒有符合條件的票時會一直刷新，不會因等待秒數而切換輪次。`DIRECT_MAX_ATTEMPTS` 只限制 queue 回 `137 Pending` 時，在同一輪最多重查幾次；非 Pending 錯誤會立即結束該輪。

Dry run：

```env
DRY_RUN=True
DRY_RUN_ALLOW_UNAVAILABLE=True
```

瀏覽器：

```env
HEADLESS=True
KEEP_BROWSER_SECONDS=6000
```

瀏覽器數量固定為 `1`，瀏覽器執行檔固定自動尋找；`HEADLESS` 可由 `.env` 切換。

## 建議正式設定

```env
DRY_RUN=False
HEADLESS=True
KEEP_BROWSER_SECONDS=6000
```

無頭瀏覽器會依 `KEEP_BROWSER_SECONDS` 保留 session；畫面不會顯示，後續可從一般瀏覽器的會員訂單頁確認。

## 注意事項

- `DRY_RUN=False` 會真的建立保留訂單。
- 若建立了不需要的保留訂單，請手動取消。
- 同帳號不建議同時啟動多份程式搶同一場。
- `waitSecond` 是 TicketPlus queue 後端要求的等待秒數，預設會遵守。
- 無頭模式可以 reserve，但不會顯示可操作的 confirm 視窗。
