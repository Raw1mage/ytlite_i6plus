"""Store-layer checks for ai_studio.py (REQ-1 queue, REQ-3 review).

Runs against a throwaway DB so it cannot touch the real queue. Each check
states the predicate it answers, and the ones that assert an ABSENCE carry a
positive control in the SAME run -- a store that silently wrote nothing would
otherwise pass every "is it gone / is it zero" assertion.

Run:  docker exec ytlite python3 /app/test_ai_studio.py
Exit: 0 = all pass, 1 = at least one FAIL (every check prints either way)
"""
import os
import shutil
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ai_studio

FAILS = []


def check(name, question, got, expected):
    ok = got == expected
    print(f"[{'PASS' if ok else 'FAIL'}] {name}")
    print(f"        Q: {question}")
    print(f"        got={got!r} expected={expected!r}")
    if not ok:
        FAILS.append(name)


# Scratch DB lives beside this file, not in /tmp, and is removed at the end.
SCRATCH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_ais_test_scratch")
shutil.rmtree(SCRATCH, ignore_errors=True)
os.makedirs(SCRATCH, exist_ok=True)
db = os.path.join(SCRATCH, "t.sqlite3")

s = ai_studio.AiStudioStore(db)

# --- schema ---------------------------------------------------------------
conn = sqlite3.connect(db)
tables = sorted(r[0] for r in conn.execute(
    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"))
check("schema.tables", "which tables did init_schema create?",
      tables, ["frame_reviews", "training_queue"])

tq_cols = [r[1] for r in conn.execute("PRAGMA table_info(training_queue)")]
check("schema.training_queue.columns",
      "does training_queue match data-schema.json field-for-field, in order?",
      tq_cols,
      ["id", "topic_id", "video_url", "title", "status", "total_frames",
       "reviewed_frames", "error_msg", "created_at", "updated_at"])

fr_cols = [r[1] for r in conn.execute("PRAGMA table_info(frame_reviews)")]
check("schema.frame_reviews.columns",
      "does frame_reviews match data-schema.json field-for-field, in order?",
      fr_cols,
      ["id", "queue_id", "topic_id", "image_path", "predicted_label",
       "human_label", "pose_keypoints_json", "reviewed_at"])

# --- empty vs failed ------------------------------------------------------
# NEGATIVE-CONTROL PAIR. Both this call and the one after `enqueue` return the
# same SHAPE; they differ only in the `status` discriminator. If list_queue
# ever reported "ok" for an empty table, this pair is what catches it.
empty = s.list_queue()
check("queue.empty.status", "does an empty table report 'empty', not 'ok'?",
      empty["status"], "empty")
check("queue.empty.items", "and does it return zero items?", len(empty["items"]), 0)

# --- enqueue --------------------------------------------------------------
row = s.enqueue("fall-detection", "https://www.youtube.com/watch?v=abc12345678", "測試影片")
check("queue.enqueue.status", "is a new row's status 'queued'?", row["status"], "queued")
check("queue.enqueue.topic", "is the topic recorded?", row["topic_id"], "fall-detection")

after = s.list_queue()
check("queue.after.status", "does the SAME call now report 'ok'?", after["status"], "ok")
check("queue.after.count", "is exactly one row visible?", len(after["items"]), 1)
check("queue.after.title", "did a CJK title round-trip through SQLite intact?",
      after["items"][0]["title"], "測試影片")
check("queue.counts.byStatus", "does the unfiltered breakdown report it?",
      after["counts"]["byStatus"], {"queued": 1})

try:
    s.enqueue("no-such-topic", "https://x", "t")
    check("queue.unknown_topic", "does an unknown topic raise instead of defaulting?",
          "no raise", "UnknownTopicError")
except ai_studio.UnknownTopicError:
    check("queue.unknown_topic", "does an unknown topic raise instead of defaulting?",
          "UnknownTopicError", "UnknownTopicError")

filt = s.list_queue(topic_id="fall-detection", status="completed")
check("queue.filter.empty", "does a filter matching nothing report 'empty'?",
      filt["status"], "empty")
check("queue.filter.counts_still_show_total",
      "does that same response still disclose the table is NOT empty overall?",
      filt["counts"]["total"], 1)

# --- frames ---------------------------------------------------------------
qid = row["id"]
ids = s.add_frames(qid, "fall-detection", [
    {"image_path": "/cache/f1.jpg", "predicted_label": "fall"},
    {"image_path": "/cache/f2.jpg", "predicted_label": "normal"},
    {"image_path": "/cache/f3.jpg", "predicted_label": "fall"},
])
check("frames.add.count", "were all three frames created?", len(ids), 3)
check("frames.queue_total_synced",
      "did total_frames on the parent queue row get updated?",
      s.get_queue_item(qid)["total_frames"], 3)

try:
    s.add_frames("nonexistent-queue-id", "fall-detection", [{"image_path": "/x.jpg"}])
    check("frames.orphan", "are frames for a nonexistent queue_id refused?",
          "no raise", "LookupError")
except LookupError:
    check("frames.orphan", "are frames for a nonexistent queue_id refused?",
          "LookupError", "LookupError")

fl = s.list_frames(topic_id="fall-detection")
check("frames.list.status", "does a populated worklist report 'ok'?", fl["status"], "ok")
check("frames.list.unreviewed", "are all three unreviewed?", fl["counts"]["unreviewed"], 3)

# --- review (REQ-3) -------------------------------------------------------
r = s.submit_reviews("fall-detection", [
    {"frameId": ids[0], "label": "fall"},
    {"frameId": ids[1], "label": "normal"},
])
check("review.processed", "were both valid labels written?", r["processed"], 2)
check("review.remaining", "is exactly one frame still unreviewed?", r["remaining"], 1)
check("review.rejected", "were zero valid labels rejected?", r["rejected"], [])

# Read back from a SECOND connection: the label must actually be on disk, not
# merely reported by the method that claims to have written it.
conn2 = sqlite3.connect(db)
conn2.row_factory = sqlite3.Row
persisted = {rr["id"]: rr["human_label"] for rr in
             conn2.execute("SELECT id, human_label FROM frame_reviews")}
check("review.persisted.0", "is frame 0's label 'fall' ON DISK?", persisted[ids[0]], "fall")
check("review.persisted.1", "is frame 1's label 'normal' ON DISK?", persisted[ids[1]], "normal")
check("review.persisted.2", "is the untouched frame still 'unreviewed' ON DISK?",
      persisted[ids[2]], "unreviewed")
ts = conn2.execute("SELECT reviewed_at FROM frame_reviews WHERE id=?",
                   (ids[0],)).fetchone()["reviewed_at"]
check("review.timestamp", "was reviewed_at stamped (non-zero)?", ts > 0, True)

# Invalid label and unknown id must be reported SEPARATELY. Collapsed into a
# bare processed=0 they are indistinguishable, and they need different fixes.
bad = s.submit_reviews("fall-detection", [
    {"frameId": ids[2], "label": "fire"},          # not a fall-detection label
    {"frameId": "ghost-id", "label": "fall"},      # valid label, absent frame
])
check("review.bad.processed", "does a wholly-bad batch write nothing?", bad["processed"], 0)
check("review.bad.rejected_reason", "is the invalid LABEL reported as such?",
      [x["reason"] for x in bad["rejected"]], ["invalid_label"])
check("review.bad.unknown_reason", "is the missing FRAME reported separately?",
      [x["reason"] for x in bad["unknown"]], ["unknown_frame_id"])
check("review.bad.distinguishable",
      "can a caller tell those two apart? (they must not share one output)",
      (len(bad["rejected"]), len(bad["unknown"])), (1, 1))

# The drop label is accepted but must NOT count toward the training threshold.
s.submit_reviews("fall-detection", [{"frameId": ids[2], "label": "drop"}])
st = s.topic_stats("fall-detection")
check("stats.approved_excludes_drop",
      "does approvedSamples count only 2 (drop excluded)?", st["approvedSamples"], 2)
check("stats.dropped", "is the dropped frame counted separately?", st["droppedFrames"], 1)
check("stats.trainReady_false",
      "is trainReady FALSE at 2 samples vs threshold 50? (design.md sect.6 空佇列防呆)",
      st["trainReady"], False)
check("stats.reviewed_frames_synced",
      "did reviewed_frames on the queue row reach 3?",
      s.get_queue_item(qid)["reviewed_frames"], 3)

# --- topic generality (design.md sect. 7) ---------------------------------
check("topic.labels.fall", "what labels does fall-detection accept?",
      ai_studio.valid_labels("fall-detection"), ["fall", "normal", "drop"])
check("topic.labels.fire", "and fire-smoke? (must DIFFER -- proves generality)",
      ai_studio.valid_labels("fire-smoke"), ["fire", "smoke", "drop"])

conn.close()
conn2.close()
shutil.rmtree(SCRATCH, ignore_errors=True)

print()
if FAILS:
    print(f"RESULT: FAIL ({len(FAILS)} failing) -> {FAILS}")
    sys.exit(1)
print("RESULT: all store checks passed")
sys.exit(0)
