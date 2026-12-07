# 網頁控制台 + 監票模式 規劃

## 目標

1. 做一個網頁控制台，可以改設定（帳號、密碼、網址、票區範圍等）、按「開始」「停止」。
2. 前後端都部署在一台 VM 上，24 小時運作。
3. 新增「監票模式」：平常 30 秒查一次票數（可調），發現指定範圍有票就馬上搶，並切到搶票模式；搶到就結束並發 Discord 通知；搶票模式連續 5 分鐘都沒刷到票就切回監票。
4. 選「搶票模式」執行時，行為跟現在的 `python -u TPfunc.py` 完全一樣。

## 一、整體架構

```text
你的電腦或手機的瀏覽器
   │
   │ ① 載入網頁（純靜態檔，不含任何密碼）
   ├──────────────► Vercel：前端 https://xxx.vercel.app
   │
   │ ② 網頁直接呼叫後端 API（HTTPS + Bearer token）
   ▼
https://xxx.duckdns.org
┌──────────────── VM（Docker Compose）────────────────┐
│  caddy : 反向代理，自動申請 / 續期 HTTPS 憑證         │
│  api   : FastAPI 後端                                │
│            ├─ 控制台登入、設定存取（data/config.json）│
│            ├─ Runner：啟動 / 停止搶票子程序           │
│            └─ WebSocket：即時 log 與狀態              │
│  engine: python -u TPfunc.py（由 Runner 開的子程序）  │
│            └─ Playwright + Chromium（無頭）          │
└──────────────────────────────────────────────────────┘
```

Vercel 只放打包好的前端靜態檔，**沒有任何密碼或設定**；帳號密碼、Webhook 全部只存在 VM 上。前端要連哪個後端，用 Vercel 的環境變數 `VITE_API_BASE=https://xxx.duckdns.org` 設定。

### 關鍵決策：引擎用「子程序」跑，不塞進後端程序裡

`config.py` 的設定全部是 import 時就讀好的模組常數，沒辦法在同一個程序裡「改設定再跑一次」。用子程序的好處：

- **搶票模式零改動**：後端只是把設定轉成環境變數、執行 `python -u TPfunc.py`。README 已經寫明環境變數優先於 `.env`，這條路徑現成可用。
- **停止一定停得下來**：按停止就結束整個子程序，Chromium 一起收掉，不會殘留半個瀏覽器。
- **互相隔離**：引擎崩潰不會把網頁控制台一起拖垮，控制台也能顯示崩潰原因。
- CLI 用法照舊能用，方便在本機除錯。

引擎跟後端之間只靠兩樣東西溝通：

| 方向 | 方式 |
|---|---|
| 後端 → 引擎 | 環境變數（啟動時一次給完） |
| 引擎 → 後端 | stdout。一般 log 照舊印；狀態另外印成一行 `@@STATUS {...json...}`，後端解析後推給前端 |

## 二、引擎改動（監票模式）

### 新增設定

```env
# grab：搶票模式（跟現在一模一樣）；monitor：監票模式
RUN_MODE=grab
# 監票模式的查票間隔（秒）。查票用不需登入的公開 API，查快一點不影響帳號
MONITOR_INTERVAL_SECONDS=30
# 搶票階段連續幾秒沒刷到票就切回監票
GRAB_IDLE_TIMEOUT_SECONDS=300
# 搶到票時通知的 Discord Webhook；留空就不通知
DISCORD_WEBHOOK_URL=
```

### 狀態機（只在 `RUN_MODE=monitor` 時啟用）

```mermaid
stateDiagram-v2
    [*] --> 監票: 開始
    監票 --> 監票: 每 MONITOR_INTERVAL_SECONDS 查一次，沒票
    監票 --> 搶票: 指定範圍有票（立刻用這次查到的票送 queue）
    搶票 --> 搶票: 照現在的頻率刷票 / 送 queue
    搶票 --> 監票: 連續 GRAB_IDLE_TIMEOUT_SECONDS 沒刷到任何候選票
    搶票 --> 成功: reserve 回 00 或 confirm 頁驗證有訂單
    成功 --> [*]: 發 Discord 通知，流程結束
    監票 --> 終止: 購買上限 / 登入失效等終局錯誤
    搶票 --> 終止
```

幾個要講清楚的規則：

- **「指定範圍」就是現有的選票規則**：`DIRECT_PRODUCT_ID` → `GRAB_ALL_AREAS` / `TARGET_PRICES` / `PRIORITY_PRICE`，直接重用 `selection.choose_candidate()`。範圍外的票有釋出，監票不會觸發。
- **發現有票當下就搶**：監票查到候選票後，直接把這筆候選送進 `direct_enqueue_and_reserve()`，不再多查一次。
- **5 分鐘計時的起點**：每次「刷到候選票」就重新計時。也就是刷到票但 queue 回 `121 sold out` 被別人搶走，計時會重來；要**連續** 5 分鐘一張候選票都沒看到才切回監票。
- **監票模式忽略 `DIRECT_ENQUEUE_AT` 與 `FIRST_ROUND_CHECK_LIVE`**：監票本來就是開賣後在等釋票，一律看即時票數。
- **監票模式關掉 `DRY_RUN_ALLOW_UNAVAILABLE`**：不然測試模式會在沒票時硬挑一筆，等於完全跳過監票。
- **終局錯誤照現有規則處理**：`TicketPlusTerminalError`（購買上限、帳號失效）直接結束，並發 Discord 通知說明原因。

### 24 小時運作要處理的事

- **token 每小時過期**：監票每次查票前呼叫現有的 `refresh_token_if_needed()`（沒接近到期就什麼都不做）。這樣發現釋票的瞬間 token 一定是有效的，不會在最關鍵的時候還要花幾秒重新登入。續期後它本來就會把頁面導回購票頁，順便讓瀏覽器 session 保持新鮮。
- **查票失敗不能讓監票掛掉**：網路錯誤記 log、等下一個間隔再查；同一個錯誤連續發生時沿用現有 `SAME_ERROR_WARN_EVERY` 的警告機制。
- **log 量**：監票每次查票只印一行（時間、各票區狀態摘要），30 秒一次、24 小時約 2,880 行。票況沒變時只每 10 分鐘印一次心跳，有變化才逐次印。

### 程式結構

| 檔案 | 改動 |
|---|---|
| `config.py` | 新增上面 4 個設定與驗證（`RUN_MODE` 只能是 grab/monitor、間隔要大於 0） |
| `monitor.py`（新） | `monitor_until_available()`：監票迴圈，回傳查到的候選票 |
| `selection.py` | `wait_for_candidate()` 加選用參數 `idle_timeout`，逾時回傳 `None`；不傳就跟現在一樣永遠等 |
| `notify.py`（新） | `send_discord()`，用標準函式庫 `urllib` 發 POST，不新增相依套件；發送失敗只記 log，絕不影響搶票 |
| `status.py`（新） | `emit_status(phase, **fields)`，印 `@@STATUS` 行 |
| `TPfunc.py` | `run_purchase_with_retry()` 依 `RUN_MODE` 分流；grab 分支維持現有程式碼不動 |

Discord 會在三種情況通知：

| 時機 | 內容 |
|---|---|
| 監票偵測到釋票，開始搶 | 哪個票區、價格、剩餘張數 |
| 搶到票（流程結束） | 見下方範例 |
| 終局錯誤而停止 | 錯誤原因（例如已達購買上限、登入失效） |

Discord 成功通知內容：

```text
✅ 搶票成功
活動：xxx（場次 2026/12/20 19:30）
票區：紅 A 區 NT$3,800 × 2 張
訂單編號：123456
請盡快到 TicketPlus 會員訂單頁完成付款：https://ticketplus.com.tw/...
```

## 三、後端 API（FastAPI）

| 方法 | 路徑 | 說明 |
|---|---|---|
| `POST` | `/api/auth/login` | 控制台登入，回 access token（12 小時有效） |
| `POST` | `/api/run/stream-ticket` | 換一張 30 秒內有效、只能用一次的 WebSocket 連線票 |
| `GET` | `/api/config` | 讀設定；密碼與 Webhook 只回「已設定 / 未設定」，不回原文 |
| `PUT` | `/api/config` | 存設定；密碼欄位留空代表不變更 |
| `GET` | `/api/event/areas?url=...` | 讀公開的 products / ticketAreas，回傳票區清單給前端做下拉選單（不用再手動找 productId） |
| `POST` | `/api/run/start` | body：`{"mode": "grab" \| "monitor"}`；已在跑就回 409 |
| `POST` | `/api/run/stop` | 停止子程序（先送終止訊號，10 秒內沒結束再強制結束） |
| `GET` | `/api/run/status` | 目前狀態：idle / monitoring / grabbing / succeeded / failed / stopped，以及開始時間、下次查票時間、最後票況 |
| `WS` | `/api/run/stream?ticket=...` | 即時 log 與狀態推播；連線時先補最近 500 行 |
| `POST` | `/api/notify/test` | 發一則 Discord 測試訊息 |

其他規則：

- 一次只跑一個任務（一組帳號、一個場次）。後端用鎖保證。
- 設定用 pydantic 驗證，規則跟 `config.require_config()` 一致；開賣時間直接重用 `config.parse_target_time()`，前端可以即時看到「解讀為 2026-08-08T12:00:00+08:00」。
- 任務執行中鎖住設定，避免以為改了設定其實沒生效。
- log 同時寫入 `data/logs/run-時間.log`，保留最近 20 份。
- **VM 重開機自動恢復**：把「使用者希望的狀態」存在 `data/state.json`；後端啟動時發現上次是在監票中且不是使用者按停止的，就自動重新開始監票。這樣才是真的 24 小時。

## 四、前端

單頁控制台，手機也能操作（搶到票時多半是看手機）。技術：Vite + React + TypeScript，部署到 Vercel。

畫面區塊：

1. **狀態卡**：目前模式與階段（監票中／搶票中／成功／失敗）、已執行時間、下次查票倒數、最後一次票況。
2. **控制列**：模式切換（搶票／監票）、開始、停止。停止要二次確認。
3. **設定表單**
   - 基本：活動網址、帳號、密碼、國碼、張數。
   - 票區：按「載入票區」列出該場次所有票區與票價，勾選優先票區與可接受範圍。
   - 時間：開賣時間（即時顯示解讀結果）、搶票刷新間隔。
   - 監票：查票間隔、搶票閒置逾時。
   - 通知：Discord Webhook ＋「發送測試」按鈕。
   - 進階（預設收合）：DRY_RUN、連號、queue 重試次數與逾時。
4. **即時 log**：自動捲動，可暫停捲動、可搜尋。

`HEADLESS` 不放在畫面上，VM 沒有螢幕，固定為 `True`。

## 五、部署

### 前端（Vercel）

- 連結 GitHub repo，Root Directory 設成 `frontend/`，框架選 Vite。
- 環境變數 `VITE_API_BASE` 填 DuckDNS 網址。
- 之後 push 到 main 就自動重新部署。

### 網域（DuckDNS）

- 在 DuckDNS 申請一個子網域（例如 `mmb-ticket.duckdns.org`），指向 VM 的對外 IP。
- **VM 在家裡**（IP 會變）：VM 上跑 DuckDNS 的更新腳本，每 5 分鐘回報一次目前 IP；路由器要把 80、443 port 轉到 VM。
- **VM 在雲端**（固定 IP）：在 DuckDNS 網頁填一次 IP 就好，雲端防火牆開 80、443。
- HTTPS 憑證交給 Caddy 自動向 Let's Encrypt 申請與續期。這是必要的，Vercel 的網頁是 HTTPS，瀏覽器不允許它呼叫 HTTP 的後端。

### 後端（VM）

- **規格**：1 vCPU / 2 GB RAM 就夠（一個無頭 Chromium）。建議選台灣機房（例如 GCP asia-east1），離 TicketPlus 近、延遲低。
- **映像檔**：後端以官方 `mcr.microsoft.com/playwright/python` 為基底，內建 Chromium 與系統相依套件。`browser.find_browser_executable()` 在 Linux 找不到 Windows 路徑時會回 `None`，自動改用 Playwright 內建的 Chromium，不用改。
- **時區**：容器設 `TZ=Asia/Taipei`。開賣時間沒寫時區時是用本機時區解讀，VM 預設 UTC 會差 8 小時。
- **資料**：`data/`（設定、狀態、log）掛 volume，重建容器不會遺失。
- **重啟**：Docker `restart: unless-stopped`，搭配上面的自動恢復。
- **先用 DRY_RUN 驗證**：機房 IP 有可能被 TicketPlus 限流或擋，正式使用前先在 VM 上用 `DRY_RUN=True` 跑一次搶票與監票，確認 API 都通。

## 六、安全（這個後端握有你的 TicketPlus 密碼，而且能下單）

後端 API 會公開在網際網路上，任何人都找得到 `xxx.duckdns.org`，所以後端本身必須擋得住陌生人。

### 認證：用 Bearer token，不用 cookie

前端在 `vercel.app`、後端在 `duckdns.org`，對瀏覽器來說是兩個不同網站。這時 cookie 屬於「第三方 cookie」，iPhone Safari 預設會擋，手機上會登入不了。所以：

- 登入成功後後端回一個 access token，前端每次呼叫 API 都放在 `Authorization: Bearer ...` 標頭。
- token 12 小時過期，過期就重新登入。
- 瀏覽器的 WebSocket 不能自訂標頭，所以先用 token 換一張 30 秒內有效、只能用一次的連線票，再用連線票建立 WebSocket。真正的 token 不會出現在網址裡。

### 其他防護

1. **控制台密碼**：從 VM 的環境變數讀取，以 bcrypt 雜湊比對，至少 16 字元。
2. **登入限流**：同一個 IP 連續失敗 5 次鎖 15 分鐘；所有 API 每個 IP 每分鐘最多 120 次。
3. **CORS**：只允許你的 Vercel 網址，其他網站的網頁無法呼叫這個後端。
4. **只開必要的 port**：VM 對外只開 80（憑證申請用）和 443；FastAPI 本身只聽容器內網，一律經過 Caddy。
5. **密碼與 Webhook**：存在 VM 的 `data/config.json`，檔案權限 600；API 永遠不回傳原文，log 也不印出來。
6. **輸入驗證**：前端送來的所有欄位都經過後端驗證，網址只接受 `ticketplus.com.tw` 的 activity / order 格式。
7. **錯誤訊息**：回給前端的錯誤只講原因，不含堆疊或內部路徑；細節只寫在 VM 的 log。

## 七、測試

目前專案沒有測試，這次一起補上 pytest：

- **單元測試**：狀態機（假的票數 API 與假時鐘，驗證「有票→搶票」「連續 5 分鐘沒票→回監票」「刷到票會重新計時」「成功→通知並結束」）、設定驗證、Discord 訊息內容、`@@STATUS` 解析。
- **整合測試**：FastAPI 端點（TestClient），Runner 用一支假的引擎腳本測試啟動、停止、重複啟動回 409、自動恢復。
- **E2E**：Playwright 操作前端，在 `DRY_RUN=True` 下跑完一次「改設定 → 開始 → 看到 log → 停止」。

## 八、分階段實作

每個階段做完都能單獨使用，不用等全部完成。

| 階段 | 內容 | 做完可以 |
|---|---|---|
| 1 | 引擎：`RUN_MODE`、監票迴圈、閒置逾時、Discord 通知、狀態輸出 | 在本機用 CLI 跑監票模式 |
| 2 | 後端：設定存取、Runner、WebSocket、控制台登入 | 用 API 遠端開始／停止 |
| 3 | 前端控制台 | 用網頁操作 |
| 4 | VM：Docker Compose + Caddy + DuckDNS；前端部署到 Vercel | 24 小時在 VM 上跑，用手機操作 |

## 九、已確認的決定

| 項目 | 決定 |
|---|---|
| 監票間隔 | 預設 30 秒，網頁上可調 |
| 同時任務數 | 一次一個（一組帳號搶一個場次） |
| 部署方式 | 前端 Vercel、後端自己的 VM、DuckDNS 網域 |
| Discord 通知 | 偵測到釋票、搶到票、終局錯誤停止，三種都發 |
