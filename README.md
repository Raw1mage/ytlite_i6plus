# YT Lite

面向舊款 iPhone 6 Plus 的自架 YouTube 體驗。以 PC／WSL 上的 FastAPI 中介層與 Invidious 提供精簡內容，前端在手機 Safari（WebClip/PWA）播放，主要介面與資料均採繁體中文。

## 系統概要
- **前端客戶端**：iOS 12 Safari（WebClip/PWA），支援全螢幕與迷你播放。
- **中介層**：Python FastAPI，處理 OAuth、Invidious 代理與模板渲染（預設埠 `1214`）。
- **抓取層**：Invidious（預設埠 `1215`），資料庫 PostgreSQL（`1216`）。
- **代理**：Nginx 反向代理/HTTPS（選用）。
- **播放策略**：以 YouTube iframe 為主，避免直抓串流不穩。

## 快速啟動（開發）
1. 進入中介層專案：`cd webbox`
2. 建立虛擬環境並安裝依賴：
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   ```
3. 啟動 Invidious（可用 repo 內的 `docker-compose.yml`）：
   ```bash
   docker compose up -d
   ```
4. 啟動中介層（預設連到 `http://invidious:3000`；需要時可覆寫 `INVIDIOUS_API_URL`）：
   ```bash
   SESSION_SECRET_KEY="$(openssl rand -hex 32)" \
   OAUTH_ALLOWED_BASE_URLS="http://localhost:1214,http://127.0.0.1:1214" \
   python3 -m uvicorn src.middleware.main:app --host 0.0.0.0 --port 1214 --reload
   ```
   - `SESSION_SECRET_KEY` 必填，未設定時服務拒絕啟動；`OAUTH_ALLOWED_BASE_URLS` 未列入的網址無法登入。
   - 在 `webbox/` 執行 `docker compose` 時，`webbox/.env` 必須含 `SESSION_SECRET_KEY`；執行一次 `bash scripts/deploy.sh staging` 會自動產生。
   - 同一服務同時回應根路徑 `/` 與子路徑 `/ytlite/`（`SUBPATH_PREFIX`，預設 `/ytlite`），連結依請求路徑自動帶前綴。

## 正式入口
同一個容器、共用資料，兩個獨立入口：
- `https://ytlite.sob.com.tw/`：根路徑，ytlite 自有 Google 登入（GCP Project-Raw client，回呼 `https://ytlite.sob.com.tw/oauth2callback`）。
- `https://cms.thesmart.cc/ytlite/`：經 opencode gateway 的 `/ytlite` 子路徑，使用 cms 平台的共用 Google 憑證（`gauth.json`，由 `scripts/deploy.sh` 每次正式部署同步到 dockerlab 的 `user_db/`），以 `client_secret_cms.json`（Thesmart client）刷新。此入口不提供登入（不顯示登入連結，`/ytlite/login` 回 400），由 `SHARED_GAUTH_BASE_URLS` 指定。
- 服務音訊 API（LAN，`http://192.168.100.141:1214/api/audio/*`）：供 baoserver 搜尋與串流純音訊 M4A（itag 140，支援 Range），需 `Authorization: Bearer <token>`，可再以來源 IP 限制。設定 `YTLITE_SERVICE_TOKENS`／`YTLITE_SERVICE_IP_ALLOWLIST`（未設 token 時回 503）；部署時以 `bash scripts/deploy.sh production --service-token=<name> --service-ip-allowlist=<ip>` 產生／設定，token 只存於目標 `.env`。細節見 `docs/ARCHITECTURE.md` §2.1。
5. Safari 開啟 `http://<主機 IP>:1214`，加入主畫面即可全螢幕使用。

## 核心功能
- **繁體中文介面**：針對台灣使用者優化的搜尋關鍵字與介面。
- **OAuth2 登入與訂閱同步**：支援 Google 帳號登入，自動同步 YouTube 訂閱頻道至側邊欄 (Drawer)。
- **混合訂閱 Feed**：首頁「全部」分頁會自動混合訂閱頻道的最新影片。
- **高度客製化**：
    - **自訂導覽 Chips**：可於「導覽管理」頁面新增、編輯首頁上方的快速分類按鈕。
    - **封鎖管理**：可封鎖不想看到的頻道，過濾首頁與搜尋結果。
- **播放體驗**：全螢幕/迷你播放器，採用 YouTube iframe 確保播放穩定性，支援 iOS 背景播放（視系統版本而定）。
- **輕量化架構**：針對舊款 iPhone 6 Plus (iOS 12) 優化，減少不必要的 JS 運算。

## 文件維護指南
- **開發事件/歷史追蹤**：所有的除錯歷史、進度與變更紀錄已統一轉移至 `docs/events/` 資料夾，並以 `event_<YYYYMMDD>_<topic>.md` 的格式命名。任何非瑣碎開發任務必須在該資料夾內建立追蹤文件。
- **架構變更**：若有新增服務或改變流程，請同步更新 `docs/ARCHITECTURE.md`，並確保採用全貌同步原則。

## 目前風險與限制
- **Invidious 依賴**：Metadata（標題/圖片）依賴 Invidious 實例，若實例不穩可能導致部分資訊載入失敗（顯示 Loading），但不影響 iframe 播放。
- **YouTube API 配額**：訂閱同步使用官方 API，受限於每日配額，目前設有快取機制。
- **舊機效能**：雖然已優化，但在舊裝置上仍應避免快速頻繁切換頁面。

## 文件導覽
- 架構說明：`docs/ARCHITECTURE.md`
- 開發任務與歷史：`docs/events/` (如除錯、變更日誌、計畫歷史)
- 團隊作業：`gemini.md`
