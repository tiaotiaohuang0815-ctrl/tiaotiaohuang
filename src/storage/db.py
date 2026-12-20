"""SQLite persistence for message deduplication, audit logs, human queue, and heartbeats."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class StateStore:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        cur = self._conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL;")
        cur.executescript(
            """
            CREATE TABLE IF NOT EXISTS processed_messages (
                msg_hash TEXT PRIMARY KEY,
                session_name TEXT NOT NULL,
                session_type TEXT NOT NULL,
                sender_name TEXT NOT NULL,
                carrier_type TEXT NOT NULL,
                content_preview TEXT NOT NULL,
                msg_time TEXT NOT NULL,
                status TEXT NOT NULL,
                intent TEXT,
                confidence REAL,
                reply_text TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                msg_hash TEXT NOT NULL,
                stage TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS human_queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                msg_hash TEXT NOT NULL,
                session_name TEXT NOT NULL,
                reason TEXT NOT NULL,
                context_json TEXT NOT NULL,
                resolved INTEGER NOT NULL DEFAULT 0,
                resolution_json TEXT NOT NULL DEFAULT '{}',
                resolved_at TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS learned_memories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                memory_type TEXT NOT NULL,
                scope_group TEXT NOT NULL DEFAULT '',
                chain_id TEXT NOT NULL DEFAULT '',
                sender_name TEXT NOT NULL DEFAULT '',
                match_keywords_json TEXT NOT NULL DEFAULT '[]',
                text_template TEXT NOT NULL DEFAULT '',
                sample_text TEXT NOT NULL DEFAULT '',
                resolved_category TEXT NOT NULL DEFAULT 'actionable',
                resolved_intent TEXT NOT NULL DEFAULT '',
                server_id TEXT NOT NULL DEFAULT '',
                mch_id TEXT NOT NULL DEFAULT '',
                store_name TEXT NOT NULL DEFAULT '',
                reply_template TEXT NOT NULL DEFAULT '',
                note TEXT NOT NULL DEFAULT '',
                source_queue_id INTEGER,
                enabled INTEGER NOT NULL DEFAULT 1,
                hit_count INTEGER NOT NULL DEFAULT 0,
                last_hit_at TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS heartbeats (
                worker_name TEXT PRIMARY KEY,
                last_seen_epoch REAL NOT NULL,
                status TEXT NOT NULL,
                meta_json TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_processed_session
                ON processed_messages(session_name, created_at);
            CREATE INDEX IF NOT EXISTS idx_audit_hash
                ON audit_logs(msg_hash);
            CREATE INDEX IF NOT EXISTS idx_memories_type_enabled
                ON learned_memories(memory_type, enabled);
            """
        )
        # Forward-compatible migration for existing databases missing new human_queue columns
        cols = {row["name"] for row in cur.execute("PRAGMA table_info(human_queue)").fetchall()}
        if "resolution_json" not in cols:
            cur.execute("ALTER TABLE human_queue ADD COLUMN resolution_json TEXT NOT NULL DEFAULT '{}'")
        if "resolved_at" not in cols:
            cur.execute("ALTER TABLE human_queue ADD COLUMN resolved_at TEXT NOT NULL DEFAULT ''")
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    @staticmethod
    def compute_message_hash(
        session_name: str,
        sender_name: str,
        content: str,
        msg_time: str = "",
    ) -> str:
        raw = f"{session_name.strip()}|{sender_name.strip()}|{content.strip()}|{msg_time.strip()}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def is_processed(self, msg_hash: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM processed_messages WHERE msg_hash = ?",
            (msg_hash,),
        ).fetchone()
        return row is not None

    def has_recent_similar_message(
        self,
        session_name: str,
        text: str,
        *,
        window_seconds: int = 1800,
    ) -> bool:
        """Detect OCR 1-char jitter duplicates (e.g. '李方竹'/'李方行', '售后群'/'售后群外',
        '补9元'/'夜9元') within a short sliding window for the same normalized group."""
        import re as _re
        from datetime import timedelta
        from difflib import SequenceMatcher

        def _norm_sess(s: str) -> str:
            t = _re.sub(r"\s*(?:外[部都]|外)\s*$", "", (s or "").strip())
            t = t.replace("电竞竟", "电竞").replace("电竟", "电竞").replace("新霾", "新疆")
            t = _re.sub(r"新【?新疆", "新疆", t)
            t = _re.sub(r"售\s+售后群", "售后群", t)
            t = _re.sub(r"[\[\]【】()（）\s]+", "", t)
            t = _re.sub(r"^(?:vip|重要客户)+", "", t, flags=_re.IGNORECASE)
            return t.lower()

        def _extract_uids_and_nums(s: str) -> tuple[set[str], list[str]]:
            uids: list[str] = []
            masked = s or ""
            for m in _re.finditer(r"\d{8,}", masked):
                tok = m.group(0)
                if len(tok) % 8 == 0 and len(tok) <= 40:
                    for i in range(0, len(tok), 8):
                        uids.append(tok[i : i + 8])
            # Mask UIDs before collecting non-UID numeric tokens (amounts, points, quantities)
            for u in uids:
                masked = masked.replace(u, " ")
            nums = _re.findall(r"\d+(?:\.\d+)?", masked)
            return set(uids), nums

        def _norm_txt(s: str) -> str:
            t = _re.sub(r"@[\u4e00-\u9fffA-Za-z0-9_·\-（）()]{1,24}", "", s or "")
            t = _re.sub(r"[\s,，。；;、()（）\[\]【】!！?？]+", "", t)
            return t.lower()

        norm_target_sess = _norm_sess(session_name)
        new_uids, new_nums = _extract_uids_and_nums(text)
        new_txt = _norm_txt(text)
        if not new_txt:
            return False

        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=window_seconds)).isoformat()
        rows = self._conn.execute(
            """
            SELECT session_name, content_preview, status
            FROM processed_messages
            WHERE created_at >= ?
            ORDER BY rowid DESC
            LIMIT 80
            """,
            (cutoff,),
        ).fetchall()

        for row in rows:
            if _norm_sess(str(row["session_name"] or "")) != norm_target_sess:
                continue
            prev_raw = str(row["content_preview"] or "")
            prev_uids, prev_nums = _extract_uids_and_nums(prev_raw)
            prev_txt = _norm_txt(prev_raw)
            if not prev_txt:
                continue

            # Case 1: Same non-empty 8-digit UID set & same numeric values & OCR-jitter length diff (<= 1 char)
            # Compare NON-UID business payload so short distinct commands for the same UID
            # (e.g. '28985883补通宵' vs '28985883补夜机' / '28985883补早鸟' vs '28985883补早机')
            # are NEVER falsely collapsed just because the 8-digit UID dominates SequenceMatcher!
            len_diff = abs(len(new_txt) - len(prev_txt))
            if new_uids and new_uids == prev_uids and new_nums == prev_nums and len_diff <= 1:
                new_body = _re.sub(r"\d{8}", "", new_txt)
                prev_body = _re.sub(r"\d{8}", "", prev_txt)
                if new_body == prev_body:
                    return True
                if len(new_body) >= 5 and len(prev_body) >= 5:
                    body_ratio = SequenceMatcher(None, new_body, prev_body).ratio()
                    if body_ratio >= 0.78:
                        return True

            # Case 2: Exact same normalized text & numbers within window (even without UIDs)
            if new_nums == prev_nums and new_txt == prev_txt:
                return True

        return False

    def record_message(
        self,
        *,
        msg_hash: str,
        session_name: str,
        session_type: str,
        sender_name: str,
        carrier_type: str,
        content_preview: str,
        msg_time: str,
        status: str = "received",
    ) -> None:
        now = _utc_now_iso()
        self._conn.execute(
            """
            INSERT OR IGNORE INTO processed_messages (
                msg_hash, session_name, session_type, sender_name, carrier_type,
                content_preview, msg_time, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                msg_hash,
                session_name,
                session_type,
                sender_name,
                carrier_type,
                content_preview[:500],
                msg_time,
                status,
                now,
                now,
            ),
        )
        self._conn.commit()

    def update_status(
        self,
        msg_hash: str,
        status: str,
        *,
        intent: str | None = None,
        confidence: float | None = None,
        reply_text: str | None = None,
    ) -> None:
        self._conn.execute(
            """
            UPDATE processed_messages
            SET status = ?,
                intent = COALESCE(?, intent),
                confidence = COALESCE(?, confidence),
                reply_text = COALESCE(?, reply_text),
                updated_at = ?
            WHERE msg_hash = ?
            """,
            (status, intent, confidence, reply_text, _utc_now_iso(), msg_hash),
        )
        self._conn.commit()

    def get_message(self, msg_hash: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM processed_messages WHERE msg_hash = ?",
            (msg_hash,),
        ).fetchone()
        return dict(row) if row else None

    def add_audit_log(self, msg_hash: str, stage: str, payload: dict[str, Any]) -> None:
        self._conn.execute(
            """
            INSERT INTO audit_logs (msg_hash, stage, payload_json, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (msg_hash, stage, json.dumps(payload, ensure_ascii=False, default=str), _utc_now_iso()),
        )
        self._conn.commit()

    def get_audit_logs(self, msg_hash: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM audit_logs WHERE msg_hash = ? ORDER BY id ASC",
            (msg_hash,),
        ).fetchall()
        result = []
        for r in rows:
            item = dict(r)
            item["payload"] = json.loads(item.pop("payload_json"))
            result.append(item)
        return result

    def enqueue_human(
        self,
        *,
        msg_hash: str,
        session_name: str,
        reason: str,
        context: dict[str, Any],
    ) -> int:
        cur = self._conn.execute(
            """
            INSERT INTO human_queue (msg_hash, session_name, reason, context_json, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                msg_hash,
                session_name,
                reason,
                json.dumps(context, ensure_ascii=False, default=str),
                _utc_now_iso(),
            ),
        )
        self._conn.commit()
        return int(cur.lastrowid)

    def list_pending_human(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM human_queue WHERE resolved = 0 ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            item["context"] = json.loads(item.pop("context_json"))
            item["resolution"] = json.loads(item.pop("resolution_json", "{}") or "{}")
            out.append(item)
        return out

    def get_human_item(self, item_id: int) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM human_queue WHERE id = ?",
            (item_id,),
        ).fetchone()
        if not row:
            return None
        item = dict(row)
        item["context"] = json.loads(item.pop("context_json"))
        item["resolution"] = json.loads(item.pop("resolution_json", "{}") or "{}")
        return item

    def resolve_human_item(self, item_id: int, resolution: dict[str, Any] | None = None) -> bool:
        cur = self._conn.execute(
            "UPDATE human_queue SET resolved = 1, resolution_json = ?, resolved_at = ? WHERE id = ?",
            (
                json.dumps(resolution or {}, ensure_ascii=False, default=str),
                _utc_now_iso(),
                item_id,
            ),
        )
        self._conn.commit()
        return cur.rowcount > 0

    # ---------------- Learned Memories CRUD ----------------

    @staticmethod
    def _hydrate_memory(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["match_keywords"] = json.loads(item.pop("match_keywords_json") or "[]")
        item["enabled"] = bool(item["enabled"])
        return item

    def upsert_memory(
        self,
        *,
        memory_type: str,
        scope_group: str = "",
        chain_id: str = "",
        sender_name: str = "",
        match_keywords: list[str] | None = None,
        text_template: str = "",
        sample_text: str = "",
        resolved_category: str = "actionable",
        resolved_intent: str = "",
        server_id: str = "",
        mch_id: str = "",
        store_name: str = "",
        reply_template: str = "",
        note: str = "",
        source_queue_id: int | None = None,
        enabled: bool = True,
    ) -> dict[str, Any]:
        now = _utc_now_iso()
        kws = [k.strip() for k in (match_keywords or []) if k and k.strip()]
        kws_json = json.dumps(list(dict.fromkeys(kws)), ensure_ascii=False)

        # Deduplicate / overwrite existing memory with the same natural key so corrections update cleanly
        existing = None
        if memory_type == "sender_store" and sender_name:
            existing = self._conn.execute(
                """
                SELECT id FROM learned_memories
                WHERE memory_type = 'sender_store' AND scope_group = ? AND sender_name = ?
                LIMIT 1
                """,
                (scope_group, sender_name),
            ).fetchone()
        elif memory_type == "keyword_store" and kws:
            existing = self._conn.execute(
                """
                SELECT id FROM learned_memories
                WHERE memory_type = 'keyword_store' AND scope_group = ? AND match_keywords_json = ?
                LIMIT 1
                """,
                (scope_group, kws_json),
            ).fetchone()
        elif memory_type == "ignore_sender" and sender_name:
            existing = self._conn.execute(
                """
                SELECT id FROM learned_memories
                WHERE memory_type = 'ignore_sender' AND scope_group = ? AND sender_name = ?
                LIMIT 1
                """,
                (scope_group, sender_name),
            ).fetchone()
        elif memory_type in ("intent_case", "reply_case", "ignore_case") and text_template:
            existing = self._conn.execute(
                """
                SELECT id FROM learned_memories
                WHERE memory_type = ? AND scope_group = ? AND text_template = ?
                LIMIT 1
                """,
                (memory_type, scope_group, text_template),
            ).fetchone()

        if existing is not None:
            mem_id = int(existing["id"])
            self._conn.execute(
                """
                UPDATE learned_memories
                SET chain_id = ?, match_keywords_json = ?, text_template = ?, sample_text = ?,
                    resolved_category = ?, resolved_intent = ?, server_id = ?, mch_id = ?,
                    store_name = ?, reply_template = ?, note = ?, source_queue_id = ?,
                    enabled = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    chain_id,
                    kws_json,
                    text_template,
                    sample_text[:300],
                    resolved_category,
                    resolved_intent,
                    server_id,
                    mch_id,
                    store_name,
                    reply_template,
                    note,
                    source_queue_id,
                    1 if enabled else 0,
                    now,
                    mem_id,
                ),
            )
            self._conn.commit()
        else:
            cur = self._conn.execute(
                """
                INSERT INTO learned_memories (
                    memory_type, scope_group, chain_id, sender_name, match_keywords_json,
                    text_template, sample_text, resolved_category, resolved_intent,
                    server_id, mch_id, store_name, reply_template, note,
                    source_queue_id, enabled, hit_count, last_hit_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, '', ?, ?)
                """,
                (
                    memory_type,
                    scope_group,
                    chain_id,
                    sender_name,
                    kws_json,
                    text_template,
                    sample_text[:300],
                    resolved_category,
                    resolved_intent,
                    server_id,
                    mch_id,
                    store_name,
                    reply_template,
                    note,
                    source_queue_id,
                    1 if enabled else 0,
                    now,
                    now,
                ),
            )
            self._conn.commit()
            mem_id = int(cur.lastrowid)

        row = self._conn.execute("SELECT * FROM learned_memories WHERE id = ?", (mem_id,)).fetchone()
        return self._hydrate_memory(row)

    def list_memories(
        self,
        *,
        memory_type: str | None = None,
        enabled_only: bool = False,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if memory_type:
            clauses.append("memory_type = ?")
            params.append(memory_type)
        if enabled_only:
            clauses.append("enabled = 1")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        rows = self._conn.execute(
            f"SELECT * FROM learned_memories {where} ORDER BY updated_at DESC, id DESC LIMIT ?",
            params,
        ).fetchall()
        return [self._hydrate_memory(r) for r in rows]

    def set_memory_enabled(self, memory_id: int, enabled: bool) -> bool:
        cur = self._conn.execute(
            "UPDATE learned_memories SET enabled = ?, updated_at = ? WHERE id = ?",
            (1 if enabled else 0, _utc_now_iso(), memory_id),
        )
        self._conn.commit()
        return cur.rowcount > 0

    def delete_memory(self, memory_id: int) -> bool:
        cur = self._conn.execute("DELETE FROM learned_memories WHERE id = ?", (memory_id,))
        self._conn.commit()
        return cur.rowcount > 0

    def record_memory_hit(self, memory_id: int) -> None:
        now = _utc_now_iso()
        self._conn.execute(
            "UPDATE learned_memories SET hit_count = hit_count + 1, last_hit_at = ? WHERE id = ?",
            (now, memory_id),
        )
        self._conn.commit()

    def list_recent_messages(self, limit: int = 50, status: str | None = None) -> list[dict[str, Any]]:
        if status:
            rows = self._conn.execute(
                "SELECT * FROM processed_messages WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                (status, limit),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM processed_messages ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_dashboard_stats(self) -> dict[str, Any]:
        rows = self._conn.execute(
            "SELECT status, COUNT(*) AS cnt FROM processed_messages GROUP BY status"
        ).fetchall()
        by_status = {r["status"]: int(r["cnt"]) for r in rows}
        pending_human = int(
            self._conn.execute("SELECT COUNT(*) FROM human_queue WHERE resolved = 0").fetchone()[0]
        )
        active_memories = int(
            self._conn.execute("SELECT COUNT(*) FROM learned_memories WHERE enabled = 1").fetchone()[0]
        )
        memory_hits = int(
            self._conn.execute("SELECT COALESCE(SUM(hit_count), 0) FROM learned_memories").fetchone()[0]
        )
        return {
            "total_messages": sum(by_status.values()),
            "by_status": by_status,
            "pending_human": pending_human,
            "active_memories": active_memories,
            "memory_hits": memory_hits,
            "heartbeat": self.read_heartbeat("main_loop"),
        }

    def write_heartbeat(
        self,
        worker_name: str,
        status: str = "ok",
        meta: dict[str, Any] | None = None,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO heartbeats (worker_name, last_seen_epoch, status, meta_json)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(worker_name) DO UPDATE SET
                last_seen_epoch = excluded.last_seen_epoch,
                status = excluded.status,
                meta_json = excluded.meta_json
            """,
            (
                worker_name,
                time.time(),
                status,
                json.dumps(meta or {}, ensure_ascii=False),
            ),
        )
        self._conn.commit()

    def read_heartbeat(self, worker_name: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM heartbeats WHERE worker_name = ?",
            (worker_name,),
        ).fetchone()
        if not row:
            return None
        data = dict(row)
        data["meta"] = json.loads(data.pop("meta_json"))
        return data
