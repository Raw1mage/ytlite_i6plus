# YT Lite 系統架構分析 (Architecture Sync)

## 1. 系統高層拓墣 (High-Level Topology)

YT Lite 採用中介代理架構，透過本地的中間件負責組裝前端所需要的資料。主要目的在減輕舊設備（如 iPhone 6 Plus、iOS 12 Safari WebClip）的運算壓力與網路請求數，並將複雜的封鎖、訂閱過濾與快取等資源密集型作業全數轉移到伺服器層。

```mermaid
graph TD
    User["使用者 (iPhone 6+ / Safari)"] -->|HTTP(S) Port 1214| API["FastAPI 中介層 (Container: ytlite)"]
    
    subgraph yt-lite 核心中介層
        API -->|Jinja2 Templates| UI["伺服器端渲染 (SSR HTML/JS)"]
        API -->|背景佇列: queue_manager.py| YTDLP["yt-dlp 快取/下載 (downloader.py)"]
        YTDLP -->|儲存 .mp3/.mp4| FS_Data["本機檔案系統 (/app/data/)<br/>(Cache & Downloads)"]
        API -->|讀寫 JSON| FS_User["使用者設定 (/data/users)<br/>Session (/data/sessions)"]
    end

    subgraph 遠端或外部代理層
        API -->|Metadata / Search (Port: 1215)| Invidious["Invidious 引擎 (Container: ytlite-engine)"]
        Invidious --> IDB[("PostgreSQL (Container: ytlite-postgres)")]
        Invidious -->|Proxy Request| YT["YouTube Servers"]
        API -->|OAuth2 (認證 / 訂閱列表)| GAPI["Google API / YouTube Data API"]
        YTDLP -->|媒體串流下載| YT
    end
```

---

## 2. 核心元件與職責劃分

### 2.1. 中介層 API (FastAPI)
- **進入點**：`webbox/src/middleware/main.py`
- **職責**：
  - **靜態資源與模版**：使用 `Jinja2Templates` 直接將畫面輸出給老裝置，減少 SPA (Single Page Application) 的 JS 解析壓力。路由包含 `/` (首頁)、`/watch`、`/playlist`，以及新功能 `/downloads`。
  - **資料聚合 (Data Aggregation)**：實作混合訂閱邏輯。將 YouTube API 返回的私人訂閱清單，加上 Invidious 查詢到的「台灣熱門」與搜尋結果混合。
  - **授權 (Authentication)**：透過 `client_secret.json` 完成 Google OAuth2 流程。Session 採無狀態 cookie，金鑰狀態寫死於本地路徑 `/app/data/sessions/`，避免外部資料庫依賴。
  - **過濾機制 (Blocklist)**：根據 `/app/data/users/{uid}_blocked.json`，在伺服器端直接拿掉不想顯示的頻道影片。
  - **服務音訊 API（`audio_api.py`，BR_20261203_baoserver-audio-api）**：供 LAN 內的 baoserver（192.168.100.112）使用，與 session／OAuth／gauth 完全無關。
    - `GET /api/audio/search?q=&limit=1..20`：經 Invidious `/api/v1/search` 回 `{"results":[{videoId,title,author,authorId,lengthSeconds,liveNow,thumbnail}]}`；空 `q` 422、上游失敗 502、逾時 504。
    - `GET|HEAD /api/audio/{videoId}`：只取 itag 140（audio/mp4, mp4a.40.2），由 ytlite 串流轉送（不轉址到 googlevideo），正確處理 Range（206 + `Content-Range`、200 全檔、HEAD 無 body、416 `bytes */total`）。直播／預告／HLS 回 422，無 itag 140 或影片不存在回 404。上游網址與大小在記憶體快取約 10 分鐘，同一 id 的並行解析合併為一次；上游 403/410 會失效快取並重新解析一次。
    - 驗證：`Authorization: Bearer <token>`，token 來自 `YTLITE_SERVICE_TOKENS`（`token` 或 `name:token`，逗號分隔，`hmac.compare_digest` 比對）；未設定時所有 `/api/audio/*` 回 503。`YTLITE_SERVICE_IP_ALLOWLIST`（IP／CIDR）比對的是真實 socket 來源位址：最外層 `PeerCaptureMiddleware` 在 `ProxyHeadersMiddleware(trusted_hosts="*")` 依 `X-Forwarded-For` 改寫之前記下 `scope["client"]`。檢查順序 503 → 403 → 401。
    - token 由 `scripts/deploy.sh --service-token=<name>` 在目標 `.env` 缺少時產生（不輪替、不印出），`--service-ip-allowlist=` 設定允許清單。

### 2.2. 非同步快取與下載佇列 (`queue_manager.py` / `downloader.py`)
為此專案新增的另一項重要核心。
- **背景任務池**：使用 `asyncio.get_event_loop().run_in_executor()` 來執行 `yt-dlp` 這個容易產生阻擋行為的高延遲任務。
- **分離式儲存策略**：
  - **`/app/data/downloads`**：給定長久保留的使用者下載音訊/影片。
  - **`/app/data/cache`**：作為短期或自動快取區，並且有 `_enforce_cache_limit()` 定期清除舊的資源。
    **注意：它現在是「建立時間排序」而非真正的 LRU**（2026-08-10）。唯一寫入 mtime 的
    `os.utime` touch 附著在磁碟去重分支上，該分支已依使用者裁示移除（見下方「檔名即真實來源」），
    所以重新請求的快取項不再移到驅逐佇列尾端。100MB 上限的驅逐本身仍運作。
    保留 touch 就得保留「找到那個檔以便 touch」的查詢，而那個查詢正是被移除的東西。

- **檔名策略：標題即檔名，且沒有伺服器端的下載歷史**（`7f9fda2`，2026-08-10）
  - `outtmpl = '%(title,id).59s.%(ext)s'` + `windowsfilenames=True`。**落地那一刻就是純標題**，
    不再是 `{video_id}.%(ext)s`。逗號 fallback 是承載性的：裸 `%(title)s` 在 title 缺失時
    產出 `NA.mp3`，多支影片互相覆蓋。
  - **最終路徑取自 yt-dlp 自報的 `info['requested_downloads'][0]['filepath']`**。
    ⚠ **不是** top-level 的 `info['filepath']` —— 後者恆為 `None`。兩者同名但不同物件
    （前者是 `extract_info` 回傳的 dict，後者是 postprocessor 收到的 dict）。實測坐實。
    取不到時以嵌入 id 反查（`_locate_output`），**絕不編造路徑**；真的找不到就標 `error`，
    因為一個 `completed` 但指向不存在檔案的 job 會讓存檔/刪除/大小全部壞掉而 UI 看起來正常。
  - **byte 預算**：ext4 `NAME_MAX` 實測 255 bytes（256 即 `OSError errno=36`），而 `.59s`
    數的是**字元不是 bytes**。所以衝突後綴與最長暫存後綴（`.f251.webm.part` = 15B）
    必須**從 title 預算裡扣掉**，不可串接；截斷用 `_fit_bytes()` 逐字元累加，
    不用 `errors='ignore'`（那會把「切壞了」偽裝成「切好了」）。
  - **同標題衝突加 ` (2)` 後綴**。兩支不同影片可以有相同標題，舊的 `{video_id}` 命名
    在結構上不可能發生這件事：同名 ⇒ 同路徑 ⇒ 後者靜默覆蓋前者，而 tag 仍是前者的 id。
  - **伺服器不記得下載過什麼**（使用者裁示）。已移除：磁碟 `os.path.exists(f"{video_id}.{ext}")`
    去重、`LEGACY_NAME` 分支、cache↔downloads 交叉複製。`add_job` 的 in-memory 迴圈
    **必須把 `ARCHIVED_STATUS` 一併排除** —— `rescan` 會為磁碟上每個檔重建 job，
    否則幾週前下載的檔會在此命中而回傳 archived job：**同一個「持久記憶」語意從記憶體
    繞回來**。刪掉一條路徑不等於刪掉那個行為。
  - **`video_id` 仍必須可還原，但那不是歷史記憶**：兩個模板各有一處把它插進
    `https://i.ytimg.com/vi/${job.video_id}/default.jpg`。檔名改成標題後 stem 含空格與 `#`
    會讓縮圖 URL 全壞，故 `rescan` 改為從檔案讀回真 id（xattr `user.ytlite.video_id` 為主、
    ID3 `purl`/`TXXX` 為副、stem 為最後退路）。判準是「這個讀取是為了記得過去，
    還是處理眼前這一次」——縮圖與「找剛下載完的那個檔」都屬後者。

### 2.3. Invidious 代理 (The Bone)
- **職責**：因為直接 Parse YouTube 經常失敗，必須依賴 `ytlite-engine`。它不僅擋下 YouTube Rate-limit 的問題，還提供了簡化版的 REST API 供我們的 FastAPI 獲取 Metadata。
- **儲存**：依賴 `ytlite-postgres` 作為它的 Channel 狀態快取庫。

### 2.4. 客戶端 (The Skin)
- **技術棧**：原生 HTML5 + Vanilla JS (`templates/`)，無 NPM 框架。
- **相容性考量**：
  - 因為 iOS 12 不支援某些跨域資源或是較新版本的 fetch / Array API，全部採用保守語意攥寫。
  - 核心痛點「播放不穩定」的解法：主播放器雖然可以抓 Invidious 直連 MP4 檔，但以 `YouTube Iframe API` 為保底（Fallback），以確保持續可看性。
  - **PWA (Progressive Web App)**：支援加到主畫面，支援迷你背景播放體驗。

---

## 3. 資料與權限流轉（Data Flow）

1. **認證流 (Auth Flow)**：
   - 點擊登入 -> FastAPI 重導向至 `accounts.google.com` (請求唯讀 YT 權限)。
   - Callback -> `oauth2callback` -> Google 給予 Token。
   - API 將 Token 寫入 `/app/data/sessions/{session_id}.json` 並設定給 Client。

2. **頁面/影片載入流 (Feed Flow)**：
   - 使用者發出主頁請求 `/`。
   - `main.py` 平行發送要求給 Invidious (獲取 trending/search) 與 Google API (獲取訂閱清單)。
   - 將兩者進行 Merge、去除 Blocklist。
   - 輸出給 `base.html` 中渲染成 Cards。

3. **背景下載流 (Download/Cache Flow)**：
   - 使用者點選「下載 MP3」或背景自動快取 -> 發出 `/api/download` POST 請求
     （`main.py:1167`。**不是** `/api/downloads/add`，本文件曾誤記為後者，2026-08-09 實測更正：
     整個 `webbox/src/middleware/` 內 `/api/downloads/add` 字面命中 0，控制組 `/api/download` 命中 29）。
   - `queue_manager.add_job` 生成唯一 Job ID（uuid4），丟入內部 Queue。
   - `_worker` 背景協程透過 `downloader.py` (呼叫 yt-dlp) 開始抓取。進度寫入 Job dict。
   - **mp3 後處理鏈（順序是承載性的）**：`FFmpegExtractAudio` → `FFmpegMetadata`（寫 ID3
     title/artist/album）→ `EmbedThumbnail`（嵌封面）。搭配 opts 層的 `writethumbnail`。
     yt-dlp 的 artist 回退鏈（`ffmpeg.py:751`）含 `uploader`，所以一般影片（無 artist 欄位）
     拿到頻道名，`- Topic` 自動頻道則拿到真實演出者——故**不得加 `parse_metadata` 映射**，
     那會覆蓋掉後者。mp3 的嵌圖走 ffmpeg（`embedthumbnail.py:90-96`），不需 mutagen；
     ogg/opus/flac 分支才硬需求它（`:198`）。
   - 網頁透過 `/api/downloads` 輪詢取得即時 % 數，並在 UI (`dl-status-pill`) 上繪製進度。
   - 清單移除與刪檔是**解耦的**：`DELETE /api/downloads/{job_id}?purge=bool`，`purge` 預設 `False`。
     磁碟上的歷史檔經 `rescan_download_dir()` 重建時一律標 `archived`（**絕不是** `completed`，
     後者會被前端自動存檔路徑當成「剛下載完可以從伺服器刪除」）。

---

## 4. 基礎架構與部署方式 (Dockerlab Migration & Cold-Hot Storage Separation)

本專案正式生產環境已遷移至 **dockerlab (PVE CT 105, 192.168.100.141)**，並透過 `scripts/deploy.sh` 達成 WSL 建置與遠端自動化交付（比照 `cisopro` 標準管線）。

- **冷熱儲存分離標準架構 (Cold/Hot Storage Separation)**：
  - **本地 SSD 區 (`/opt/ytlite_v3/user_db`)**：掛載至容器內 `/app/data`，存放 SQLite (`ai_studio.sqlite3`)、Session 檔 (`sessions/`)、使用者偏好 (`users/`) 與 OAuth 用戶端設定 (`client_secret.json`)。使用者登入憑證只存於 `sessions/`（ytlite 自有 `/login` 流程），不依賴任何外部平台憑證。確保 POSIX lock 與 WAL 正常運作，嚴禁放於 NFS。PostgreSQL 數據同樣保留於本地 SSD (`/opt/ytlite_v3/postgres_data`)。
  - **NAS 業務大檔區 (`/mnt/nas/ytlite/downloads`)**：透過 `rawdb` NFS 穿透（PVE CT 105 bind-mount `/mnt/pve/rawdb/static`，由軟連結 `/mnt/nas/ytlite -> /mnt/static/ytlite` 承接），掛載至容器內 `/app/data/downloads`，影音大檔直接持久化至 42TB NAS 儲存池。
- **發布管線與配置 (`scripts/deploy.sh`)**：
  - 支援 `staging` (WSL 本地開發環境) 與 `production` (dockerlab 遠端交付)。
  - Release Compose 規範：`BUILD/compose.release.yaml` 定義正式映像檔依賴與冷熱目錄分離。
  - 容器與連接埠配置：
    - `ytlite` (FastAPI 中介層): `192.168.100.141:1214` (對應 container 8080)
    - `ytlite-engine` (Invidious 代理): `192.168.100.141:1215` (對應 container 3000)
    - `ytlite-postgres` (PostgreSQL 14): `192.168.100.141:1216` (對應 container 5432)
    - `ytlite-companion` (Invidious Companion): 內部 bridge 容器網路
- **對外入口 (Public Entries)**：同一個容器、共用資料，兩個獨立入口：
  - `https://ytlite.sob.com.tw/`：Synology NAS nginx 終結 TLS 後直接轉發至 `192.168.100.141:1214`，服務於根路徑，使用 ytlite 自有登入。
  - `https://cms.thesmart.cc/ytlite/`：經 WSL 上的 opencode gateway 路由 `/ytlite` → `192.168.100.141:1214`（`auth: 0`，前綴保留轉發），並登錄於 `~/.config/web_registry.json` 的 `ytlite` 項目；`scripts/deploy.sh` 每次部署更新兩者。此入口使用 cms 平台的共用 Google 憑證，不提供登入。
  - 前綴逐請求判定：路徑以 `SUBPATH_PREFIX`（預設 `/ytlite`，任何 Host 皆適用）開頭者，middleware 剝除前綴並設 `scope["root_path"]`；其餘為根路徑。`redirect_to()`、模板 `root_path`（context processor）、`window.ROOT_PATH` 與 OAuth base URL 皆取自該請求的 root_path。舊的全域 `ROOT_PATH` 已移除。
- **驗證 (Auth)**：
  - `ytlite.sob.com.tw` 入口使用 ytlite 自有 Google OAuth 登入（`/login` → `/oauth2callback`，憑證存於 `SESSION_DIR`）。`cms.thesmart.cc/ytlite` 入口只使用共用平台憑證：請求的 base（scheme://Host + 前綴）列於 `SHARED_GAUTH_BASE_URLS`（正式：`https://cms.thesmart.cc/ytlite`，預設空）時，`get_creds()` 只讀 `/app/data/gauth.json`（dockerlab `user_db/gauth.json`）；其餘請求（含 sob 主機的 `/ytlite` 鏡像與 localhost）只用自有 session，兩者互不 fallback。
  - 共用憑證的 token 由 Thesmart client（`365331730319-nsn3…`）核發，刷新時使用固定檔名 `client_secret_cms.json`（缺檔或 client_id 不符時於 log 明確報錯，不印密鑰），而非 `client_secret.json`（Project-Raw）。`scripts/deploy.sh` 在還原 Project-Raw 之前，於遠端由目前的 `client_secret.json` 或 `client_secret.json.bak_thesmart_*` 建立此檔，找不到即中止部署。
  - `gauth.json` 於每次正式部署以 `scp -qp` 由 WSL `~/.config/opencode/gauth.json` 同步（非空才同步），ytlite 只讀不回寫。
  - 此入口 `login_enabled` 為 false：不顯示登入連結，憑證失效時提示需由平台重新授權；`/ytlite/login` 因不在 `OAUTH_ALLOWED_BASE_URLS` 而回 400。
  - 注意：gateway 路由為 `auth: 0`，任何能連到此入口的人都以平台帳號身分操作（既有暴露，本 BR 未改變）。
  - OAuth client：GCP 專案 Project-Raw（`gen-lang-client-0547623915`）的 client `134400565981-4q4umuvvct9obp4gd728c231c10jv9no`，redirect URI `https://ytlite.sob.com.tw/oauth2callback`（開發用 `http://localhost:1214/oauth2callback`、`http://127.0.0.1:1214/oauth2callback`）。`scripts/deploy.sh` 在 dockerlab 上確保 `client_secret.json` 為此 client。
  - redirect URI 依請求來源（NAS 送來的 `Host` + `X-Forwarded-Proto`）推導為 `<base>/oauth2callback`，`<base>` 必須列於 `OAUTH_ALLOWED_BASE_URLS`（正式：`https://ytlite.sob.com.tw`），不在清單即拒絕，無預設網址。
  - Session 簽章金鑰 `SESSION_SECRET_KEY` 由 `scripts/deploy.sh` 於 `.env` 僅在缺少時產生，未設定則服務拒絕啟動。
  - 已移除共用 opencode 平台憑證（gauth.json）路徑（BR_20260930_decouple-shared-opencode-gauth）。
