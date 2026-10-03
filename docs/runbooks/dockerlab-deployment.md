# Dockerlab 服務部署與遷移標準 Runbook

本文件彙整將服務自本機開發環境（WSL）遷移部署至集中容器節點 **`dockerlab`** 的標準化工程架構、自動化發布管線、冷熱儲存分離規範與維運操作指引（以 `ytlite` 遷移實踐為基準案例）。

---

## 1. 主機拓墣與環境基準 (Host Topology)

| 項目 | 規範值 | 說明 |
| :--- | :--- | :--- |
| **主機別名** | `dockerlab` | 於 `~/.ssh/config` 固化宣告 |
| **IP 地址** | `192.168.100.141` | `/etc/hosts` 解析為 `dockerlab` |
| **連線帳號** | `root` | 金鑰驗證：`IdentityFile ~/.ssh/id_ed25519` |
| **架構載體** | Proxmox VE **CT 105** | Unprivileged LXC 容器（Debian 12 bookworm），宿主機為 `asuspve` (`192.168.100.87`) |
| **運算配額** | 2 vCPU cores / 4GB RAM | 運算密集型建置 **嚴禁** 於 CT 內執行 |
| **本機開發機** | WSL (32-core) | 負責 Docker 映像檔編譯與測試驗證 |
| **Gateway 存取** | OpenCode C Gateway | WSL 監聽 `:1080`，正式網址反向代理至 `192.168.100.141` |

---

## 2. 核心架構規範 (Architecture Directives)

### 2.1 冷熱儲存分離天條 (Cold/Hot Storage Separation)
嚴禁將具備高頻讀寫、POSIX File Locking 或 WAL 需求的資料放置於網路檔案系統（NFS）。

1. **熱資料（Hot State / SQLite / Postgres / Sessions / Secrets） $\to$ 本機 SSD**
   - **實體路徑**：CT 根檔案系統 `/dev/mapper/pve-vm--105--disk--0` (ext4 SSD)。
   - **目錄規範**：`/opt/<project>_v3/user_db` 或 `/opt/<project>/data/`。
   - **掛載容器內**：`/app/data` 或 `/var/lib/postgresql/data`。
   - **保護目標**：保證 SQLite (`ai_studio.sqlite3`) 之 WAL 模式、POSIX lock、Session JSON 寫入之原子性與完整性。

2. **冷資料（Cold State / 影音大檔 / 靜態資源 / Raw Assets） $\to$ NAS NFS 穿透**
   - **實體路徑**：Synology NAS `rawdb` (`192.168.100.40:/volume1/pve/static`)，42TB 儲存池。
   - **PVE 穿透**：由 PVE 宿主機掛載後以 bind-mount 方式映射至 CT 105 的 `/mnt/static/`。
   - **目錄規範**：`/mnt/static/<project>/`，並建立軟連結別名 `/mnt/nas/<project> -> /mnt/static/<project>`。
   - **掛載容器內**：覆蓋子路徑掛載，例如 `/mnt/nas/<project>/downloads -> /app/data/downloads`。
   - **權限處理**：NAS 端採 `all_squash` 對應 `1024:users`，CT 內呈現為 `nobody:nogroup`，目錄權限預設 `0755` 或 `0777`。

### 2.2 WSL Build $\to$ SSH Ship 編譯配送模型
由於 `dockerlab` 僅分配 2 核心 CPU，若在 CT 內執行 `pip install`、套件編譯或大型 BuildKit 建置，會嚴重耗盡節點資源甚至觸發 OOM。
- **標準流程**：
  1. WSL 本機利用 32-core 快速建置 Release 映像檔。
  2. 透過 SSH 串流輸送已壓縮之映像檔：
     ```bash
     DOCKER_BUILDKIT=1 docker build -f BUILD/Dockerfile -t <image>:<tag> .
     docker save <image>:<tag> | gzip -1 | ssh dockerlab 'gunzip | docker load'
     ```
  3. 部署端僅需執行映像檔載入與 Compose 啟動，耗時通常小於 10 秒。

### 2.3 連接埠配置與中央註冊表 (Port Allocation)
所有對外暴露之埠號必須遵循跨專案分配規範，禁止任意指定：
- **專案主要服務 / Web 路由**：`8100–8999`（或專案既有固定指配如 `1214~1216`, `5150`）。
- **短暫測試 / Mock 服務**：`10000–19999`。
- **系統保留與受保護埠號（絕對禁用）**：`80`, `443`, `1080`, `3000`, `5173`, `5432`, `3306`, `6379`, `6080`, `8000`, `8080`, `8443`, `5900–5910`。
- **中央註冊表更新**：部署完成後更新 `/home/pkcs12/.config/web_registry.json`，並透過 `/run/opencode-gateway/ctl.sock` 發布 Gateway 路由。

---

## 3. 專案目錄結構與部署落點 (Directory Layout)

### 3.1 程式碼庫內標準結構 (Repository Layout)
```text
<repo_root>/
├── BUILD/
│   ├── compose.release.yaml      # 生產環境 Compose SSOT（無開發期 bind mount）
│   ├── compose.staging.yaml      # WSL 本地 staging override（可掛載源碼熱更新）
│   └── middleware/Dockerfile     # 容器建置腳本
├── scripts/
│   └── deploy.sh                 # 支援 staging / production / status 之部署主腳本
└── webbox/
    ├── .env.example              # 環境變數範本
    └── src/                      # 應用程式原始碼
```

### 3.2 遠端主機落點結構 (`dockerlab:/opt/`)
```text
/opt/<project>/
├── docker-compose.yml            # 自 BUILD/compose.release.yaml 複製
├── .env                          # 權限 0600；固定 IMAGE_TAG / PORTS / DB 密碼
├── config.yml                    # 服務設定檔（如 Invidious 設定）
└── sql/                          # 資料庫初始化腳本目錄

/opt/<project>_v3/user_db/        # 本地 SSD 熱資料（SQLite, sessions, secrets）
/opt/<project>_v3/postgres_data/  # 本地 SSD PostgreSQL 資料目錄
/mnt/nas/<project>/downloads/     # NAS NFS 穿透大檔目錄（指向 /mnt/static/<project>/downloads）
```

---

## 4. Compose Release 模板規範 (`compose.release.yaml`)

以 `ytlite` 為例，落實冷熱目錄分離之 Compose 配置標準：

```yaml
name: ytlite

services:
  # 資料庫服務：掛載本機 SSD
  invidious-db:
    image: postgres:14
    container_name: ${YTLITE_INSTANCE:-ytlite}-postgres
    restart: unless-stopped
    ports:
      - "${POSTGRES_PORT:-1216}:5432"
    volumes:
      - ${POSTGRES_DATA_DIR:-/opt/ytlite_v3/postgres_data}:/var/lib/postgresql/data
      - ./sql:/docker-entrypoint-initdb.d:ro
    environment:
      POSTGRES_DB: invidious
      POSTGRES_USER: kemal
      POSTGRES_PASSWORD: "${POSTGRES_PASSWORD:?POSTGRES_PASSWORD is required}"
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U kemal -d invidious"]
      interval: 5s
      timeout: 5s
      retries: 5

  # 主應用服務：冷熱儲存分層掛載
  middleware:
    image: ${YTLITE_IMAGE:-ytlite-middleware:latest}
    container_name: ${YTLITE_INSTANCE:-ytlite}
    restart: unless-stopped
    ports:
      - "${LISTEN_PORT:-1214}:8080"
    volumes:
      # 熱資料：本機 SSD ext4
      - ${USER_DB_DIR:-/opt/ytlite_v3/user_db}:/app/data
      # 冷資料：NAS NFS 穿透（覆蓋容器內下載子路徑）
      - ${DOWNLOADS_DIR:-/mnt/nas/ytlite/downloads}:/app/data/downloads
    environment:
      INVIDIOUS_API_URL: http://invidious:3000
      PORT: 8080
      ROOT_PATH: "${ROOT_PATH:-/ytlite}"
      CLIENT_BASE_URL: "${CLIENT_BASE_URL:-https://cms.thesmart.cc/ytlite}"
    healthcheck:
      test: ["CMD-SHELL", "curl -fsS http://127.0.0.1:8080$${ROOT_PATH:-/ytlite}/healthz || exit 1"]
      interval: 10s
      timeout: 5s
      retries: 5
```

---

## 5. 自動化部署腳本標準流程 (`scripts/deploy.sh`)

發布腳本應包含下列完整生命週期階段：

```mermaid
flowchart TD
    A["檢查 Working Tree (禁止 dirty 部署)"] --> B["執行 Pre-flight 語法/單元測試"]
    B --> C["WSL 本地 BuildKit 編譯 Release 映像檔"]
    C --> D["docker save | gzip 經 SSH 推送至 dockerlab"]
    D --> E["遠端建立目錄結構與 NFS 軟連結"]
    E --> F["同步 compose / config / sql / .env"]
    F --> G["初次遷移檢查 (原子 Tar 串流同步 SSD DB 與 NAS)"]
    G --> H["遠端執行 docker compose up -d"]
    H --> I["輪詢健康檢查 /healthz 端點"]
    I --> J["更新 ~/.config/web_registry.json"]
    J --> K["通知 OpenCode Gateway ctl.sock 發布路由"]
```

### 關鍵原子資料遷移技術 (Tar Stream)
初次搬遷或全量同步 SSD 狀態時，避免直接使用 `scp -r`（易發生權限遺失或中斷），推薦採用標準 Tar 串流：
```bash
# 遷移 SQLite 與設定檔（排除 downloads 大檔）
sudo tar -C /opt/ytlite_v3/user_db -czf - --exclude='downloads/*' . \
  | ssh dockerlab 'tar -C /opt/ytlite_v3/user_db -xzf -'

# 遷移歷史影音大檔至 NAS NFS 穿透目錄
sudo tar -C /opt/ytlite_v3/user_db/downloads -czf - . \
  | ssh dockerlab 'tar -C /mnt/nas/ytlite/downloads -xzf -'
```

### Gateway 路由發布技術
透過 Gateway control socket 進行無縫原子路由切換：
```bash
CTL_SOCK="/run/opencode-gateway/ctl.sock"
if [[ -S "${CTL_SOCK}" ]]; then
  echo '{"action":"remove","prefix":"/ytlite"}' | socat - "UNIX-CONNECT:${CTL_SOCK}" >/dev/null 2>&1 || true
  echo '{"action":"publish","prefix":"/ytlite","host":"192.168.100.141","port":1214,"auth":0}' \
    | socat - "UNIX-CONNECT:${CTL_SOCK}"
fi
```

---

## 6. 維運與驗證操作手冊 (Operations Runbook)

### 6.1 常用操作指令
```bash
# 部署至生產環境 (dockerlab)
bash scripts/deploy.sh production

# 僅重新同步設定檔並重啟容器（跳過編譯）
bash scripts/deploy.sh production --no-build

# 本地開發環境 (staging) 部署驗證
bash scripts/deploy.sh staging

# 檢查生產環境容器運行狀態與 Gateway 路由
bash scripts/deploy.sh status

# 遠端啟動 / 停止 / 重啟
bash scripts/deploy.sh restart
bash scripts/deploy.sh stop
bash scripts/deploy.sh start
```

### 6.2 上線驗收檢核清單 (Post-Deployment Checklist)
- [ ] **容器健康度**：`ssh dockerlab 'docker compose -f /opt/<project>/docker-compose.yml ps'` 顯示所有容器狀態皆為 `Up` 或 `healthy`。
- [ ] **HTTP 端點回應**：`curl -fsS http://192.168.100.141:<port>/<prefix>/healthz` 返回 `200 OK`。
- [ ] **資料庫完整性**：
  ```bash
  ssh dockerlab 'sqlite3 /opt/<project>_v3/user_db/ai_studio.sqlite3 "PRAGMA integrity_check;"'
  # 輸出必須為 ok
  ```
- [ ] **冷熱儲存掛載確認**：
  ```bash
  ssh dockerlab 'docker exec <container_name> df -h /app/data /app/data/downloads'
  # /app/data 必須對應本機 rootfs (ext4)
  # /app/data/downloads 必須對應 192.168.100.40:/volume1/pve/static/... (nfs4)
  ```
- [ ] **Gateway 路由存取**：
  - 本地反代：`curl -fsS http://127.0.0.1:1080/<prefix>/healthz`
  - 公網反代：`curl -fsS https://cms.thesmart.cc/<prefix>/healthz`
- [ ] **本地舊容器停止**：確認 WSL 上的舊 Docker 容器已下線，避免連接埠衝突與記憶體浪費。

---

## 7. 故障排除 (Troubleshooting)

### Q1: 映像檔無法拉取 (`pull access denied for <image>`)
- **原因**：使用了 `--no-build` 但遠端主機並未存在該 commit tag 的映像檔，或 working tree dirty 導致 tag 不一致。
- **排除**：
  1. 確保 git working tree 乾淨無未提交變更。
  2. 移除 `--no-build` 旗標重新觸發 WSL 本地建置並經 SSH 串流推至 dockerlab。

### Q2: SQLite 資料庫鎖定錯誤 (`database is locked` / `attempt to write a readonly database`)
- **原因**：SQLite 檔案意外被置於 NFS 分享區，或者檔案/目錄擁有者權限不符合容器內執行身分。
- **排除**：
  1. 檢查 `docker-compose.yml` 確保 DB 目錄掛載於 CT 本地 SSD (`/opt/<project>/data` 或 `/opt/<project>_v3/user_db`)。
  2. 於 dockerlab 檢查檔案擁有權：`ls -la /opt/<project>_v3/user_db/`。

### Q3: Invidious 啟動後回傳 500 或資料庫連線失敗
- **原因**：PostgreSQL 尚未完成初始化或密碼不匹配。
- **排除**：
  1. 確認 `.env` 內的 `POSTGRES_PASSWORD` 與 `INVIDIOUS_DATABASE_URL` 嚴格一致。
  2. 檢查 `docker logs <project>-postgres` 確認 initdb.d 內之 SQL 是否執行成功。
