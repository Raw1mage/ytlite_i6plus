"""HTTP round-trip checks for the AI Studio routes.

Drives a live app instance and then reads SQLite DIRECTLY, because an API that
returns 200 and an API that actually wrote a row are different claims.

Every assertion of an ABSENCE (rejected / empty / not-stored) is paired with a
control in the SAME run that must come back non-empty, so "nothing happened"
can never be read as "it worked".

Run:  docker exec ytlite python3 /app/test_ai_studio_http.py [base_url] [db_path]
"""
import json
import sqlite3
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8099"
DB = sys.argv[2] if len(sys.argv) > 2 else "/app/data/ai_studio.sqlite3"
FAILS = []


def show(name, q, got, exp):
    ok = got == exp
    print(f"[{'PASS' if ok else 'FAIL'}] {name}")
    print(f"        Q: {q}")
    print(f"        got={got!r} expected={exp!r}")
    if not ok:
        FAILS.append(name)


def call(method, path, payload=None):
    """Return (http_status, body). An HTTPError yields its REAL code, never 0."""
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"})
    try:
        r = urllib.request.urlopen(req)
        return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


# --- CHECK 1: page routes -------------------------------------------------
print("### CHECK 1: GET /ai-studio and /fall-studio render")
for path in ("/ai-studio", "/fall-studio"):
    try:
        r = urllib.request.urlopen(BASE + path)
        body = r.read().decode()
        show(f"page{path}.http", f"does GET {path} return 200?", r.status, 200)
        show(f"page{path}.rendered",
             "did the template actually render the review surface?",
             ("ais-verdicts" in body and "ais-topic" in body), True)
    except urllib.error.HTTPError as e:
        show(f"page{path}.http", f"does GET {path} return 200?", e.code, 200)

# CONTROL: a route that does not exist MUST be 404, otherwise the two 200s
# above prove only that something is listening.
try:
    urllib.request.urlopen(BASE + "/ai-studio-does-not-exist")
    show("page.control_404", "CONTROL: is a nonexistent route a 404?", 200, 404)
except urllib.error.HTTPError as e:
    show("page.control_404", "CONTROL: is a nonexistent route a 404?", e.code, 404)

# --- CHECK 2: POST queue writes training_queue ---------------------------
print("\n### CHECK 2: POST /api/v1/ai-studio/queue -> SQLite training_queue")
st, body = call("POST", "/api/v1/ai-studio/queue", {
    "videoUrl": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    "title": "HTTP 測試影片", "topicId": "fall-detection"})
show("post_queue.http", "does POST /queue return 200?", st, 200)
show("post_queue.status", "does it report status queued?", body.get("status"), "queued")
show("post_queue.videoId", "was the video id parsed out of the URL?",
     body.get("videoId"), "dQw4w9WgXcQ")
qid = body.get("id")
print(f"        new queue id = {qid}")

c = sqlite3.connect(DB)
c.row_factory = sqlite3.Row
row = c.execute("SELECT * FROM training_queue WHERE id=?", (qid,)).fetchone()
show("post_queue.row_on_disk", "does that row exist in SQLite by id?", row is not None, True)
if row:
    show("post_queue.disk_title", "is the CJK title on disk?", row["title"], "HTTP 測試影片")
    show("post_queue.disk_status", "is the on-disk status queued?", row["status"], "queued")
    show("post_queue.disk_url", "was the URL canonicalised on disk?",
         row["video_url"], "https://www.youtube.com/watch?v=dQw4w9WgXcQ")

st_bad, _ = call("POST", "/api/v1/ai-studio/queue",
                 {"videoUrl": "https://example.com/not-a-video", "title": "x"})
show("post_queue.control_bad_url", "CONTROL: is a non-YouTube URL rejected 400?", st_bad, 400)
n_bad = c.execute(
    "SELECT COUNT(*) FROM training_queue WHERE video_url LIKE '%example.com%'").fetchone()[0]
show("post_queue.control_not_stored", "CONTROL: and did it write NO row?", n_bad, 0)

st_topic, _ = call("POST", "/api/v1/ai-studio/queue", {
    "videoUrl": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "topicId": "ghost-topic"})
show("post_queue.control_bad_topic",
     "CONTROL: is an unknown topic rejected 400 (not silently defaulted)?", st_topic, 400)

# --- CHECK 3: GET queue reads it back ------------------------------------
print("\n### CHECK 3: GET /api/v1/ai-studio/queue -> reads the list back")
st, body = call("GET", "/api/v1/ai-studio/queue?topic=fall-detection")
show("get_queue.http", "does GET /queue return 200?", st, 200)
show("get_queue.status", "does a populated queue report ok (not empty)?",
     body.get("status"), "ok")
ids = [i["id"] for i in body.get("items", [])]
show("get_queue.contains_new_row", "is the row we just POSTed present?", qid in ids, True)
print(f"        returned={body['counts']['returned']} total={body['counts']['total']}"
      f" byStatus={body['counts']['byStatus']}")

st_e, body_e = call("GET", "/api/v1/ai-studio/queue?topic=gesture-control")
show("get_queue.control_empty", "CONTROL: does an unused topic report empty?",
     body_e.get("status"), "empty")
show("get_queue.control_still_200", "CONTROL: while still returning 200?", st_e, 200)
show("get_queue.control_discloses_total",
     "CONTROL: does that same empty response still disclose the table is non-empty?",
     body_e["counts"]["total"] > 0, True)
st_bs, _ = call("GET", "/api/v1/ai-studio/queue?status=bogus")
show("get_queue.control_bad_status", "CONTROL: is an invalid status filter a 400?", st_bs, 400)

# --- CHECK 4: POST review updates frame_reviews --------------------------
print("\n### CHECK 4: POST /api/v1/ai-studio/review -> frame_reviews labels")
st, body = call("POST", "/api/v1/ai-studio/frames", {
    "queueId": qid, "topicId": "fall-detection",
    "frames": [{"image_path": "/cache/http_f1.jpg", "predicted_label": "fall"},
               {"image_path": "/cache/http_f2.jpg", "predicted_label": "normal"}]})
show("seed_frames.http", "does seeding frames return 200?", st, 200)
fids = body.get("ids", [])
show("seed_frames.count", "were 2 frames created?", len(fids), 2)

before = [r["human_label"] for r in
          c.execute("SELECT human_label FROM frame_reviews WHERE id IN (?,?)", fids)]
show("review.before", "are both unreviewed BEFORE the review call?",
     sorted(before), ["unreviewed", "unreviewed"])

st, body = call("POST", "/api/v1/ai-studio/review", {
    "topicId": "fall-detection",
    "reviews": [{"frameId": fids[0], "label": "fall"},
                {"frameId": fids[1], "label": "normal"}]})
show("review.http", "does POST /review return 200?", st, 200)
show("review.processed", "were 2 labels processed?", body.get("processed"), 2)
show("review.no_rejects", "were none rejected?", body.get("rejected"), [])

c2 = sqlite3.connect(DB)
c2.row_factory = sqlite3.Row
after = {r["id"]: (r["human_label"], r["reviewed_at"]) for r in
         c2.execute("SELECT id,human_label,reviewed_at FROM frame_reviews WHERE id IN (?,?)", fids)}
show("review.after_label_0", "is frame 0 labelled fall ON DISK?", after[fids[0]][0], "fall")
show("review.after_label_1", "is frame 1 labelled normal ON DISK?", after[fids[1]][0], "normal")
show("review.after_ts", "was reviewed_at stamped ON DISK?", after[fids[0]][1] > 0, True)
show("review.stats_attached", "does the response carry updated stats?",
     "approvedSamples" in body.get("stats", {}), True)

st_c, body_c = call("POST", "/api/v1/ai-studio/review", {
    "topicId": "fall-detection",
    "reviews": [{"frameId": fids[0], "label": "smoke"},
                {"frameId": "ghost", "label": "fall"}]})
show("review.control_processed", "CONTROL: does a wholly-bad batch process 0?",
     body_c.get("processed"), 0)
show("review.control_rejected", "CONTROL: is the wrong-topic label rejected as invalid?",
     [x["reason"] for x in body_c.get("rejected", [])], ["invalid_label"])
show("review.control_unknown", "CONTROL: is the ghost frame id reported SEPARATELY?",
     [x["reason"] for x in body_c.get("unknown", [])], ["unknown_frame_id"])
still = c2.execute("SELECT human_label FROM frame_reviews WHERE id=?",
                   (fids[0],)).fetchone()[0]
show("review.control_unmutated", "CONTROL: did the bad batch leave frame 0 untouched?",
     still, "fall")

# --- stats / train gate ---------------------------------------------------
print("\n### stats / train gate (design.md sect.6 空佇列防呆)")
st, body = call("GET", "/api/v1/ai-studio/stats?topic=fall-detection")
show("stats.http", "does GET /stats return 200?", st, 200)
show("stats.trainReady_false", "is trainReady FALSE below the 50-sample threshold?",
     body.get("trainReady"), False)
print(f"        approved={body['approvedSamples']} threshold={body['minSamplesToTrain']}"
      f" pendingFrames={body['pendingFrames']}")

# --- alias identity -------------------------------------------------------
print("\n### /fall-studio alias must hit the SAME data, not a parallel store")
st_a, body_a = call("GET", "/api/v1/fall-studio/queue?topic=fall-detection")
show("alias.http", "does the /fall-studio API alias return 200?", st_a, 200)
show("alias.same_rows", "does it return the SAME row we POSTed via /ai-studio?",
     qid in [i["id"] for i in body_a.get("items", [])], True)

c.close()
c2.close()
print()
if FAILS:
    print(f"RESULT: FAIL ({len(FAILS)} failing) -> {FAILS}")
    sys.exit(1)
print("RESULT: all HTTP checks passed")
sys.exit(0)
