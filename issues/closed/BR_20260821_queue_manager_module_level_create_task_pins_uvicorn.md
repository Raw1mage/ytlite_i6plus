# BR_20260821: queue_manager 在模組層呼叫 create_task，把 repo 釘死在 uvicorn<0.47

**Status**: CLOSED — 已治本並生效
**Closed**: 2026-08-21 by ses_fde5f28ebffef7IJNaThu9792r（[★]main）
**Fix**: `fc725fa` — `create_task` 移至 FastAPI lifespan startup，`uvicorn<0.47` 鎖已解除
**Verification（coordinator 獨立複驗，非採信 handler 回報）**：
- `docker exec ytlite pip show uvicorn` → `Version: 0.52.4`（鎖前為 0.46.0；控制組同管路 `Name:` 計數 1，證明不是抓不到）
- `restarts=0`，`startup_marker=2`（兩次啟動皆乾淨——證明非僥倭的啟動順序）
- `no running event loop` 計數 **0**，`Traceback` 計數 0；控制組 `Uvicorn running` 計數 2（非零）
- 端對端：`POST /api/download` → `status=completed` `error=None`，mp3 落地
- 驗證檔已刪，同一個 `test -f` 前後由 rc=0 翻轉為 rc=1（證明該檢查有鑑別力），使用者原有 2 個檔完好
**Severity**: 中——服務目前正常，但**任何一次 rebuild 都會踩到**，且止血手段是把依賴釘在會持續變舊的版本上
**Filed**: 2026-08-21 by ses_fde5f28ebffef7IJNaThu9792r（[★]main，下載功能修復輪）
**Owner**: 未指派

## 現象

`webbox/requirements.txt` 原本 `uvicorn` 未釘版本。2026-08-21 為升級 yt-dlp 而
rebuild image 時，uvicorn 順帶被拉到 `0.52.4`，容器隨即進入 restart loop
（`restarts=6 exit=1`），服務中斷：

```
File "/app/main.py", line 163, in <module>
    queue_manager = QueueManager(DOWNLOADS_DIR, CACHE_DIR)
File "/app/queue_manager.py", line 232, in __init__
    asyncio.create_task(self._worker())
RuntimeError: no running event loop
```

## 根因

`queue_manager.py:232` 在 `QueueManager.__init__` 裡呼叫 `asyncio.create_task()`，
而 `main.py:163` 是在**模組 import 時**建構它——即 `create_task` 發生在沒有
running event loop 的時機。

這在舊版 uvicorn 能跑，是因為舊版的 `config.load_app()` 恰好在 event loop 內執行。
uvicorn 從 0.47 起把 `load_app()` 移出 event loop，這段程式碼就失去了它一直依賴
但從未宣告的前提。

**破壞邊界（handler 在新 image 內逐版二分實測）**：

```
uvicorn==0.35.0 -> OK      uvicorn==0.47.0 -> BROKEN
uvicorn==0.40.0 -> OK      uvicorn==0.48.0 -> BROKEN
uvicorn==0.45.0 -> OK      uvicorn==0.49.0 -> BROKEN
uvicorn==0.46.0 -> OK      uvicorn==0.50.0 -> BROKEN
                           uvicorn==0.51.0 -> BROKEN
```

**這顆地雷早就埋著，不是 yt-dlp 升級引爆的。** 對照證據：同日稍早（在任何改動
之前）建的 `ytlite-middleware:probe` image 也是同樣崩潰、也是 uvicorn 0.52.4。
只要 rebuild 就會踩到，與這次改了什麼無關。

## 止血（已解除，保留供追溯）

`webbox/requirements.txt` 加 `uvicorn<0.47`。服務已恢復，容器內實測
`uvicorn 0.46.0`、`restarts=0`。

代價：這個 repo 從此釘在一個會越來越舊的 uvicorn 上，且**釘的理由不在程式碼裡**
——下一個人看到 `uvicorn<0.47` 不會知道為什麼，只會想拿掉它。

## 正解（已實作於 `fc725fa`）

`asyncio.create_task(self._worker())` 從 `QueueManager.__init__` 移出，改成新的
`start_worker()` 方法，由 FastAPI lifespan startup 呼叫——那是 **running event loop
由契約保證**的位置，而不是靠某一版 uvicorn 的實作細節偺幸成立。

`start_worker()` 回傳三態 `STARTED` / `ALREADY_RUNNING` / `RESTARTED` 而非 boolean：
雙重啟動意味著兩個 worker 抽同一個 queue，若兩種結果共用一個輸出，那個
狀況就是静默的。

`asyncio.Queue()` 留在 `__init__`：它 lazily 綁 loop，從來不是問題的一部分。

`uvicorn<0.47` 已解除，回到不釘版本。

## 歸責

`uvicorn` 未釘版本，於是「依賴升級」與「行為破壞」共用同一個觸發點（rebuild），
而 rebuild 的表面理由（升 yt-dlp）與真正的破壞源（uvicorn）毫無關聯。
使用者看到的是「修下載結果服務掛了」，實際上兩者無因果。

屬**未宣告的隱含前提**：程式碼依賴「import 時有 running event loop」這個
從未寫下、也從未被任何測試保護的假設，於是它失效時的訊號是 production 崩潰，
而不是一個測試變紅。

## Related

- `BR_20260809_docker_build_path_broken_cannot_rebuild_image.md` — 同一條執行路徑：
  該 BR 期間 build 整條不通，反而讓這顆地雷被延後引爆了 3 個月。build 一恢復，
  第一次 rebuild 就踩到。
