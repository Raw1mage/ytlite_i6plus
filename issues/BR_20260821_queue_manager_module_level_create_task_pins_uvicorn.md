# BR_20260821: queue_manager 在模組層呼叫 create_task，把 repo 釘死在 uvicorn<0.47

**Status**: OPEN — 已止血未治本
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

## 目前的止血（**不是修好**）

`webbox/requirements.txt` 加 `uvicorn<0.47`。服務已恢復，容器內實測
`uvicorn 0.46.0`、`restarts=0`。

代價：這個 repo 從此釘在一個會越來越舊的 uvicorn 上，且**釘的理由不在程式碼裡**
——下一個人看到 `uvicorn<0.47` 不會知道為什麼，只會想拿掉它。

## 正解

把 `queue_manager.py:232` 的 `asyncio.create_task(self._worker())` 從 `__init__`
移出，改到 FastAPI 的 startup event（或 lifespan handler）內執行，讓 worker 在
確定有 running event loop 時才啟動。修好後即可解除 `uvicorn<0.47`。

本輪未修，因為 `queue_manager.py` 不在該輪派工的授權改動範圍內。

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
