"""AI Studio -- generic visual-AI collection & review workbench.

Implements the ytlite-side persistence for
`pipeline_fall-detection-end2end` REQ-1 (queue) and REQ-3 (fast review).

SSOT for the table shape is that plan's `data-schema.json`; the DDL below is a
literal transcription of it. Two tables:

  training_queue  -- one row per YouTube video a human asked to train on
  frame_reviews   -- one row per candidate frame the local orchestrator
                     (dginfra-cli, REQ-2) extracted from such a video

This module deliberately knows NOTHING about YouTube URL syntax or HTTP. URL
validation belongs to the route layer, which already owns
`extract_youtube_video_id`; duplicating that parser here would create a second
place for it to drift.

OUTCOME CODOMAIN (design.md "Outcome Codomain" row 審核工作台)
Every read returns an explicit `status` discriminator, because the three
answers below all arrive at a naive caller as an empty list:

  ok            -- rows were found
  empty         -- the query ran and the table genuinely holds no match
  (failed)      -- raised as an exception; NEVER returned as an empty list

and every write returns what it did NOT do (`unknown_ids`, `rejected`) rather
than only what it did. A bare `processed: 0` cannot distinguish "you sent me
nothing", "those frame ids do not exist" and "those labels are invalid for
this topic"; all three are real and all three need different fixes.
"""

import json
import os
import sqlite3
import time
import uuid


# ---------------------------------------------------------------------------
# Topic profiles (design.md sect. 7 "Topic Profile System")
#
# The pipeline is a generic "YouTube -> frames -> human review -> GPU finetune
# -> edge NPU" factory. A topic profile is the only thing that makes it a FALL
# DETECTOR rather than a fire detector, so it is data, not code paths.
# Shape is data-schema.json `topic_profile`.
# ---------------------------------------------------------------------------

DROP_LABEL = "drop"
UNREVIEWED_LABEL = "unreviewed"

TOPIC_PROFILES = {
    "fall-detection": {
        "id": "fall-detection",
        "name": "跌倒偵測",
        "taskType": "pose",
        "baseModel": "yolov8n-pose.pt",
        "inputSize": 320,
        "classes": [
            {"key": "1", "shortcut": "F", "label": "fall", "name": "跌倒", "color": "#e74c3c"},
            {"key": "2", "shortcut": "N", "label": "normal", "name": "正常姿態", "color": "#2ecc71"},
        ],
        "dropKey": "3",
        "searchKeywords": ["elderly fall cctv", "跌倒 監視器", "people falling down", "fall dataset"],
        "minSamplesToTrain": 50,
        "edgeRuleEngine": "geometric_skeleton_rules",
    },
    "fire-smoke": {
        "id": "fire-smoke",
        "name": "煙火偵測",
        "taskType": "detect",
        "baseModel": "yolov8n.pt",
        "inputSize": 320,
        "classes": [
            {"key": "1", "shortcut": "F", "label": "fire", "name": "火焰", "color": "#e67e22"},
            {"key": "2", "shortcut": "S", "label": "smoke", "name": "煙霧", "color": "#95a5a6"},
        ],
        "dropKey": "3",
        "searchKeywords": ["factory fire cctv", "工廠火災 監視器", "smoke detection dataset"],
        "minSamplesToTrain": 50,
        "edgeRuleEngine": "bbox_confidence_2frame",
    },
    "worksite-safety": {
        "id": "worksite-safety",
        "name": "工地安全帽與背心",
        "taskType": "detect",
        "baseModel": "yolov8n.pt",
        "inputSize": 320,
        "classes": [
            {"key": "1", "shortcut": "H", "label": "helmet", "name": "安全帽", "color": "#f1c40f"},
            {"key": "2", "shortcut": "V", "label": "vest", "name": "反光背心", "color": "#2ecc71"},
        ],
        "dropKey": "3",
        "searchKeywords": ["construction site ppe", "工地 安全帽", "hardhat detection dataset"],
        "minSamplesToTrain": 50,
        "edgeRuleEngine": "worn_region_match",
    },
    "gesture-control": {
        "id": "gesture-control",
        "name": "智能家電手勢",
        "taskType": "detect",
        "baseModel": "yolov8n.pt",
        "inputSize": 320,
        "classes": [
            {"key": "1", "shortcut": "P", "label": "pause", "name": "暫停手勢", "color": "#3498db"},
            {"key": "2", "shortcut": "W", "label": "wave", "name": "揮手", "color": "#9b59b6"},
        ],
        "dropKey": "3",
        "searchKeywords": ["hand gesture dataset", "手勢辨識", "gesture control demo"],
        "minSamplesToTrain": 50,
        "edgeRuleEngine": "static_gesture_bbox",
    },
}

DEFAULT_TOPIC_ID = "fall-detection"

# Queue lifecycle. data-schema.json training_queue.status notes.
QUEUE_STATUSES = ("queued", "downloading", "extracted", "completed", "failed")


class UnknownTopicError(ValueError):
    """Raised for a topic id with no profile.

    Distinct from "the default topic" on purpose: silently substituting the
    default would train a fall detector on fire footage and nothing would say so.
    """


def get_profile(topic_id):
    """Return the profile for `topic_id`, or raise UnknownTopicError."""
    profile = TOPIC_PROFILES.get(topic_id)
    if profile is None:
        raise UnknownTopicError(
            f"unknown topic_id {topic_id!r}; known: {sorted(TOPIC_PROFILES)}"
        )
    return profile


def valid_labels(topic_id):
    """Labels a human may assign for this topic, including the drop label."""
    profile = get_profile(topic_id)
    return [c["label"] for c in profile["classes"]] + [DROP_LABEL]


def _now_ms():
    return int(time.time() * 1000)


# ---------------------------------------------------------------------------
# SQLite store
# ---------------------------------------------------------------------------

# Literal transcription of data-schema.json. Kept as one string per table so a
# schema diff against the plan is a text diff, not an archaeology exercise.
_DDL_TRAINING_QUEUE = """
CREATE TABLE IF NOT EXISTS training_queue (
    id              TEXT PRIMARY KEY,
    topic_id        TEXT NOT NULL,
    video_url       TEXT NOT NULL,
    title           TEXT NOT NULL,
    status          TEXT NOT NULL,
    total_frames    INTEGER NOT NULL DEFAULT 0,
    reviewed_frames INTEGER NOT NULL DEFAULT 0,
    error_msg       TEXT NOT NULL DEFAULT '',
    created_at      INTEGER NOT NULL,
    updated_at      INTEGER NOT NULL
)
"""

_DDL_FRAME_REVIEWS = """
CREATE TABLE IF NOT EXISTS frame_reviews (
    id                  TEXT PRIMARY KEY,
    queue_id            TEXT NOT NULL,
    topic_id            TEXT NOT NULL,
    image_path          TEXT NOT NULL,
    predicted_label     TEXT NOT NULL,
    human_label         TEXT NOT NULL DEFAULT 'unreviewed',
    pose_keypoints_json TEXT NOT NULL DEFAULT '',
    reviewed_at         INTEGER NOT NULL DEFAULT 0
)
"""

_DDL_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_queue_topic_status ON training_queue(topic_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_frames_queue ON frame_reviews(queue_id)",
    "CREATE INDEX IF NOT EXISTS idx_frames_topic_label ON frame_reviews(topic_id, human_label)",
)


class AiStudioStore:
    """SQLite-backed persistence for the queue and the review ledger.

    One connection per call rather than a shared handle: FastAPI serves these
    routes from a thread pool, and a sqlite3 Connection is not safe to share
    across threads by default. The cost is a file open per request, which is
    noise next to the network round trip that triggered it.

    `dginfra-cli` reads and writes this same file as an external process
    (design.md sect. 1: the orchestrator is local and 0 SU), so WAL is on --
    otherwise a reader blocks the writer and the review UI stalls whenever the
    extractor commits a batch of frames.
    """

    def __init__(self, db_path):
        self.db_path = db_path
        parent = os.path.dirname(os.path.abspath(db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self.init_schema()

    def _connect(self):
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def init_schema(self):
        with self._connect() as conn:
            conn.execute(_DDL_TRAINING_QUEUE)
            conn.execute(_DDL_FRAME_REVIEWS)
            for stmt in _DDL_INDEXES:
                conn.execute(stmt)

    # -- queue ------------------------------------------------------------

    def enqueue(self, topic_id, video_url, title):
        """Insert one queued video. Returns the new row as a dict.

        Raises UnknownTopicError for an unknown topic. Does NOT dedup: the same
        video may legitimately be queued twice (different topic, or re-extract
        after a failed run), and ytlite's existing download path made the same
        ruling for the same reason.
        """
        get_profile(topic_id)  # raises before we touch the DB
        now = _now_ms()
        row = {
            "id": str(uuid.uuid4()),
            "topic_id": topic_id,
            "video_url": video_url,
            "title": title,
            "status": "queued",
            "total_frames": 0,
            "reviewed_frames": 0,
            "error_msg": "",
            "created_at": now,
            "updated_at": now,
        }
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO training_queue"
                " (id, topic_id, video_url, title, status, total_frames,"
                "  reviewed_frames, error_msg, created_at, updated_at)"
                " VALUES (:id, :topic_id, :video_url, :title, :status, :total_frames,"
                "  :reviewed_frames, :error_msg, :created_at, :updated_at)",
                row,
            )
        return row

    def list_queue(self, topic_id=None, status=None, limit=200):
        """Return {"status": "ok"|"empty", "items": [...], "counts": {...}}.

        `status` here is the OUTCOME discriminator, not the queue status; an
        empty `items` list on its own cannot say whether the filter matched
        nothing or the table is unpopulated, so `counts` reports the unfiltered
        per-status totals alongside it.
        """
        where, params = [], []
        if topic_id is not None:
            get_profile(topic_id)
            where.append("topic_id = ?")
            params.append(topic_id)
        if status is not None:
            if status not in QUEUE_STATUSES:
                raise ValueError(
                    f"unknown queue status {status!r}; known: {list(QUEUE_STATUSES)}"
                )
            where.append("status = ?")
            params.append(status)
        clause = (" WHERE " + " AND ".join(where)) if where else ""

        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM training_queue" + clause
                + " ORDER BY created_at DESC LIMIT ?",
                (*params, int(limit)),
            ).fetchall()
            total = conn.execute(
                "SELECT COUNT(*) AS n FROM training_queue"
            ).fetchone()["n"]
            by_status = {
                r["status"]: r["n"]
                for r in conn.execute(
                    "SELECT status, COUNT(*) AS n FROM training_queue GROUP BY status"
                ).fetchall()
            }

        items = [dict(r) for r in rows]
        return {
            "status": "ok" if items else "empty",
            "items": items,
            "counts": {"total": total, "byStatus": by_status, "returned": len(items)},
        }

    def get_queue_item(self, queue_id):
        """Return the row dict, or None if absent. None means absent, only."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM training_queue WHERE id = ?", (queue_id,)
            ).fetchone()
        return dict(row) if row is not None else None

    def update_queue_status(self, queue_id, status, error_msg=None, total_frames=None):
        """Move a queue row along its lifecycle.

        Returns True iff a row was actually updated. sqlite3 reports rowcount
        honestly here, so "id does not exist" cannot masquerade as success --
        which matters because the caller is usually the external orchestrator
        and a silently-dropped status update would strand a video in `queued`
        forever with nothing logged.
        """
        if status not in QUEUE_STATUSES:
            raise ValueError(
                f"unknown queue status {status!r}; known: {list(QUEUE_STATUSES)}"
            )
        sets = ["status = ?", "updated_at = ?"]
        params = [status, _now_ms()]
        if error_msg is not None:
            sets.append("error_msg = ?")
            params.append(error_msg)
        if total_frames is not None:
            sets.append("total_frames = ?")
            params.append(int(total_frames))
        params.append(queue_id)
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE training_queue SET " + ", ".join(sets) + " WHERE id = ?",
                params,
            )
        return cur.rowcount == 1

    # -- frames -----------------------------------------------------------

    def add_frames(self, queue_id, topic_id, frames):
        """Register candidate frames extracted by the local orchestrator.

        `frames` is an iterable of dicts with `image_path` and optionally
        `predicted_label` / `pose_keypoints`. Returns the created ids. Raises
        LookupError if `queue_id` does not exist -- an orphan frame would be
        invisible to every per-video view and would only surface as a training
        set that is quietly the wrong size.
        """
        get_profile(topic_id)
        if self.get_queue_item(queue_id) is None:
            raise LookupError(f"queue_id {queue_id!r} does not exist")

        rows, ids = [], []
        for f in frames:
            fid = f.get("id") or str(uuid.uuid4())
            ids.append(fid)
            keypoints = f.get("pose_keypoints", "")
            if not isinstance(keypoints, str):
                keypoints = json.dumps(keypoints, ensure_ascii=False)
            rows.append(
                {
                    "id": fid,
                    "queue_id": queue_id,
                    "topic_id": topic_id,
                    "image_path": f["image_path"],
                    "predicted_label": f.get("predicted_label", ""),
                    "human_label": UNREVIEWED_LABEL,
                    "pose_keypoints_json": keypoints,
                    "reviewed_at": 0,
                }
            )
        with self._connect() as conn:
            conn.executemany(
                "INSERT INTO frame_reviews"
                " (id, queue_id, topic_id, image_path, predicted_label,"
                "  human_label, pose_keypoints_json, reviewed_at)"
                " VALUES (:id, :queue_id, :topic_id, :image_path, :predicted_label,"
                "  :human_label, :pose_keypoints_json, :reviewed_at)",
                rows,
            )
            conn.execute(
                "UPDATE training_queue SET total_frames ="
                " (SELECT COUNT(*) FROM frame_reviews WHERE queue_id = ?),"
                " updated_at = ? WHERE id = ?",
                (queue_id, _now_ms(), queue_id),
            )
        return ids

    def list_frames(self, topic_id=None, queue_id=None, unreviewed_only=True, limit=50):
        """Return the review worklist.

        Same ok/empty discriminator as `list_queue`, plus `counts.unreviewed`
        so the UI can tell "you are done" from "nothing was ever extracted".
        """
        where, params = [], []
        if topic_id is not None:
            get_profile(topic_id)
            where.append("topic_id = ?")
            params.append(topic_id)
        if queue_id is not None:
            where.append("queue_id = ?")
            params.append(queue_id)
        if unreviewed_only:
            where.append("human_label = ?")
            params.append(UNREVIEWED_LABEL)
        clause = (" WHERE " + " AND ".join(where)) if where else ""

        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM frame_reviews" + clause
                + " ORDER BY rowid ASC LIMIT ?",
                (*params, int(limit)),
            ).fetchall()
            total = conn.execute("SELECT COUNT(*) AS n FROM frame_reviews").fetchone()["n"]
            unreviewed = conn.execute(
                "SELECT COUNT(*) AS n FROM frame_reviews WHERE human_label = ?",
                (UNREVIEWED_LABEL,),
            ).fetchone()["n"]

        items = []
        for r in rows:
            d = dict(r)
            d["imageUrl"] = d["image_path"]
            items.append(d)
        return {
            "status": "ok" if items else "empty",
            "frames": items,
            "counts": {"total": total, "unreviewed": unreviewed, "returned": len(items)},
        }

    def submit_reviews(self, topic_id, reviews):
        """Apply human labels. REQ-3 -- the single-keystroke review path.

        Returns a four-way breakdown, because `processed` alone collapses
        several distinct failures into one reassuring number:

            processed  -- rows whose human_label was written
            rejected   -- label not valid for this topic (client/UI bug)
            unknown    -- frame id not in the table (stale UI, wrong DB)
            remaining  -- frames still unreviewed for this topic

        A caller seeing processed=0 can therefore always say WHY.
        """
        allowed = set(valid_labels(topic_id))
        rejected, unknown, to_write = [], [], []
        for r in reviews:
            fid = r.get("frameId") or r.get("id")
            label = r.get("label")
            if label not in allowed:
                rejected.append({"frameId": fid, "label": label, "reason": "invalid_label"})
                continue
            to_write.append((fid, label))

        processed = 0
        now = _now_ms()
        with self._connect() as conn:
            for fid, label in to_write:
                cur = conn.execute(
                    "UPDATE frame_reviews SET human_label = ?, reviewed_at = ?"
                    " WHERE id = ? AND topic_id = ?",
                    (label, now, fid, topic_id),
                )
                if cur.rowcount == 1:
                    processed += 1
                else:
                    unknown.append({"frameId": fid, "reason": "unknown_frame_id"})

            # Keep the per-video reviewed counter in step with the ledger.
            conn.execute(
                "UPDATE training_queue SET reviewed_frames = ("
                "  SELECT COUNT(*) FROM frame_reviews f"
                "  WHERE f.queue_id = training_queue.id AND f.human_label != ?"
                "), updated_at = ? WHERE topic_id = ?",
                (UNREVIEWED_LABEL, now, topic_id),
            )
            remaining = conn.execute(
                "SELECT COUNT(*) AS n FROM frame_reviews"
                " WHERE topic_id = ? AND human_label = ?",
                (topic_id, UNREVIEWED_LABEL),
            ).fetchone()["n"]

        return {
            "status": "ok" if processed else ("empty" if not reviews else "no_effect"),
            "processed": processed,
            "rejected": rejected,
            "unknown": unknown,
            "remaining": remaining,
        }

    def topic_stats(self, topic_id):
        """Counts driving the header bar and the train-button gate (REQ-3).

        `approved` excludes the drop label: a dropped frame is a decision, not
        a training sample, and counting it toward minSamplesToTrain would arm
        the GPU dispatch button on a dataset that is mostly rejects.
        """
        profile = get_profile(topic_id)
        with self._connect() as conn:
            queued = conn.execute(
                "SELECT COUNT(*) AS n FROM training_queue"
                " WHERE topic_id = ? AND status IN ('queued','downloading')",
                (topic_id,),
            ).fetchone()["n"]
            pending = conn.execute(
                "SELECT COUNT(*) AS n FROM frame_reviews"
                " WHERE topic_id = ? AND human_label = ?",
                (topic_id, UNREVIEWED_LABEL),
            ).fetchone()["n"]
            approved = conn.execute(
                "SELECT COUNT(*) AS n FROM frame_reviews"
                " WHERE topic_id = ? AND human_label NOT IN (?, ?)",
                (topic_id, UNREVIEWED_LABEL, DROP_LABEL),
            ).fetchone()["n"]
            dropped = conn.execute(
                "SELECT COUNT(*) AS n FROM frame_reviews"
                " WHERE topic_id = ? AND human_label = ?",
                (topic_id, DROP_LABEL),
            ).fetchone()["n"]

        threshold = profile["minSamplesToTrain"]
        return {
            "topicId": topic_id,
            "pendingVideos": queued,
            "pendingFrames": pending,
            "approvedSamples": approved,
            "droppedFrames": dropped,
            "minSamplesToTrain": threshold,
            "trainReady": approved >= threshold,
        }
