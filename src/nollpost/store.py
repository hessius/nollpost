"""SQLite persistence for tallies, sender memory, safety tray, and missed unsubscribes."""

from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from nollpost.mail_bridge import parse_sender_parts

STAT_KEYS = (
    "total_unsubscribed",
    "total_archived",
    "total_declined",
    "total_opened",
    "unique_senders_unsubscribed",
)

ARCHIVE_LOG_ACTIONS = frozenset({
    "archive",
    "archive_and_unsub",
    "decline_and_archive",
    "send_decline_and_archive",
    "sweep_archive",
})


def is_action_undoable(row: dict[str, Any]) -> bool:
    """Return True when an action_log entry represents an active archived message that can be restored."""
    if row.get("undone_at") or row.get("status") != "ok":
        return False
    act = str(row.get("action") or "")
    if act in ARCHIVE_LOG_ACTIONS:
        return True
    if act == "mark_unsubscribed" and (
        bool(row.get("archive_mailbox")) or "& archived to " in str(row.get("detail") or "").lower()
    ):
        return True
    return False


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_iso_utc(iso_ts: Optional[str]) -> Optional[datetime]:
    if not iso_ts:
        return None
    raw = str(iso_ts).strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def days_since_iso(iso_ts: Optional[str]) -> Optional[int]:
    dt = _parse_iso_utc(iso_ts)
    if dt is None:
        return None
    delta = datetime.now(timezone.utc) - dt
    return max(0, int(delta.total_seconds() // 86400))


def hours_since_iso(iso_ts: Optional[str]) -> Optional[float]:
    dt = _parse_iso_utc(iso_ts)
    if dt is None:
        return None
    delta = datetime.now(timezone.utc) - dt
    return max(0.0, delta.total_seconds() / 3600.0)


@dataclass
class SenderMemoryRecord:
    sender_key: str
    display_name: str
    preferred_action: Optional[str]
    keep_subscribed: bool
    unsubscribed_at: Optional[str]
    unsub_count: int
    last_seen_at: str


class TriageStore:
    """Thread-safe SQLite store backing nollpost state."""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(self.db_path, timeout=30.0, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._init_schema()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                yield self._db
                self._db.commit()
            except Exception:
                self._db.rollback()
                raise

    def _init_schema(self) -> None:
        with self._conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS stats (
                    key TEXT PRIMARY KEY,
                    value INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS sender_memory (
                    sender_key TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL DEFAULT '',
                    preferred_action TEXT,
                    keep_subscribed INTEGER NOT NULL DEFAULT 0,
                    unsubscribed_at TEXT,
                    unsub_count INTEGER NOT NULL DEFAULT 0,
                    last_seen_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS opened_tray (
                    message_uid TEXT PRIMARY KEY,
                    account TEXT NOT NULL,
                    mailbox TEXT NOT NULL,
                    internal_id TEXT NOT NULL,
                    rfc_message_id TEXT NOT NULL DEFAULT '',
                    subject TEXT NOT NULL,
                    sender TEXT NOT NULL,
                    opened_target TEXT NOT NULL,
                    opened_at TEXT NOT NULL,
                    swept_at TEXT,
                    dismissed INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS missed_unsubscribes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account TEXT NOT NULL,
                    mailbox TEXT NOT NULL,
                    internal_id TEXT NOT NULL,
                    rfc_message_id TEXT NOT NULL DEFAULT '',
                    sender TEXT NOT NULL,
                    sender_domain TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    failure_reason TEXT NOT NULL,
                    candidate_links_json TEXT NOT NULL,
                    headers_snapshot TEXT NOT NULL,
                    footer_html_snapshot TEXT NOT NULL,
                    final_url TEXT NOT NULL DEFAULT '',
                    screenshot_path TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    resolved INTEGER NOT NULL DEFAULT 0,
                    resolved_note TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS action_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    account TEXT NOT NULL,
                    internal_id TEXT NOT NULL,
                    sender TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    action TEXT NOT NULL,
                    status TEXT NOT NULL,
                    detail TEXT NOT NULL DEFAULT '',
                    archive_mailbox TEXT NOT NULL DEFAULT '',
                    rfc_message_id TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT 'manual',
                    undone_at TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS app_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS extracted_cache (
                    cache_key TEXT PRIMARY KEY,
                    extracted_json TEXT NOT NULL,
                    cached_at TEXT NOT NULL
                );
                """
            )
            existing_cols = {
                r["name"] for r in conn.execute("PRAGMA table_info(action_log)").fetchall()
            }
            if "archive_mailbox" not in existing_cols:
                conn.execute("ALTER TABLE action_log ADD COLUMN archive_mailbox TEXT NOT NULL DEFAULT ''")
            if "rfc_message_id" not in existing_cols:
                conn.execute("ALTER TABLE action_log ADD COLUMN rfc_message_id TEXT NOT NULL DEFAULT ''")
            if "source" not in existing_cols:
                conn.execute("ALTER TABLE action_log ADD COLUMN source TEXT NOT NULL DEFAULT 'manual'")
            if "undone_at" not in existing_cols:
                conn.execute("ALTER TABLE action_log ADD COLUMN undone_at TEXT")
            for key in STAT_KEYS:
                conn.execute(
                    "INSERT OR IGNORE INTO stats (key, value) VALUES (?, 0)",
                    (key,),
                )

    def get_stats(self) -> dict[str, int]:
        with self._conn() as conn:
            rows = conn.execute("SELECT key, value FROM stats").fetchall()
            result = {k: 0 for k in STAT_KEYS}
            for row in rows:
                result[row["key"]] = int(row["value"])
            missed_count = conn.execute(
                "SELECT COUNT(*) AS cnt FROM missed_unsubscribes WHERE resolved = 0"
            ).fetchone()["cnt"]
            result["missed_unsub_pending"] = int(missed_count)
            return result

    def increment_stat(self, key: str, delta: int = 1) -> None:
        if delta <= 0:
            return
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO stats (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = value + excluded.value",
                (key, delta),
            )

    @staticmethod
    def normalize_sender_key(sender_email: str, sender_domain: str = "") -> str:
        cleaned = sender_email.strip().lower()
        if cleaned:
            return cleaned
        return sender_domain.strip().lower()

    def get_sender_memory(self, sender_email: str, sender_domain: str = "") -> Optional[SenderMemoryRecord]:
        key = self.normalize_sender_key(sender_email, sender_domain)
        if not key:
            return None
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM sender_memory WHERE sender_key = ?",
                (key,),
            ).fetchone()
            if not row:
                return None
            return SenderMemoryRecord(
                sender_key=row["sender_key"],
                display_name=row["display_name"],
                preferred_action=row["preferred_action"],
                keep_subscribed=bool(row["keep_subscribed"]),
                unsubscribed_at=row["unsubscribed_at"],
                unsub_count=int(row["unsub_count"]),
                last_seen_at=row["last_seen_at"],
            )

    def record_sender_preference(
        self,
        sender_email: str,
        display_name: str,
        preferred_action: Optional[str],
        keep_subscribed: bool,
        sender_domain: str = "",
    ) -> None:
        key = self.normalize_sender_key(sender_email, sender_domain)
        if not key:
            return
        now = utc_now_iso()
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO sender_memory (
                    sender_key, display_name, preferred_action, keep_subscribed,
                    unsubscribed_at, unsub_count, last_seen_at
                ) VALUES (?, ?, ?, ?, NULL, 0, ?)
                ON CONFLICT(sender_key) DO UPDATE SET
                    display_name = CASE WHEN excluded.display_name != '' THEN excluded.display_name ELSE sender_memory.display_name END,
                    preferred_action = excluded.preferred_action,
                    keep_subscribed = excluded.keep_subscribed,
                    unsubscribed_at = CASE WHEN excluded.keep_subscribed = 1 THEN NULL ELSE sender_memory.unsubscribed_at END,
                    last_seen_at = excluded.last_seen_at
                """,
                (key, display_name, preferred_action, 1 if keep_subscribed else 0, now),
            )

    def record_unsubscribed(
        self,
        sender_email: str,
        display_name: str = "",
        sender_domain: str = "",
    ) -> bool:
        """Record successful unsub; returns True if this is the first time for sender."""
        key = self.normalize_sender_key(sender_email, sender_domain)
        now = utc_now_iso()
        with self._conn() as conn:
            existing = (
                conn.execute(
                    "SELECT unsub_count FROM sender_memory WHERE sender_key = ?",
                    (key,),
                ).fetchone()
                if key
                else None
            )
            first_time = existing is None or int(existing["unsub_count"]) == 0
            if key:
                conn.execute(
                    """
                    INSERT INTO sender_memory (
                        sender_key, display_name, preferred_action, keep_subscribed,
                        unsubscribed_at, unsub_count, last_seen_at
                    ) VALUES (?, ?, NULL, 0, ?, 1, ?)
                    ON CONFLICT(sender_key) DO UPDATE SET
                        display_name = CASE WHEN excluded.display_name != '' THEN excluded.display_name ELSE sender_memory.display_name END,
                        preferred_action = NULL,
                        keep_subscribed = 0,
                        unsubscribed_at = excluded.unsubscribed_at,
                        unsub_count = sender_memory.unsub_count + 1,
                        last_seen_at = excluded.last_seen_at
                    """,
                    (key, display_name, now, now),
                )
            conn.execute(
                "UPDATE stats SET value = value + 1 WHERE key = 'total_unsubscribed'"
            )
            if first_time:
                conn.execute(
                    "UPDATE stats SET value = value + 1 WHERE key = 'unique_senders_unsubscribed'"
                )
            return first_time

    def list_sender_memory(
        self,
        *,
        search: str = "",
        filter_kind: str = "all",
    ) -> list[dict[str, Any]]:
        """Return learned sender rules and unsubscribe history ordered by last_seen_at DESC."""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM sender_memory ORDER BY last_seen_at DESC, sender_key ASC"
            ).fetchall()
        needle = search.strip().lower()
        out: list[dict[str, Any]] = []
        for row in rows:
            pref = row["preferred_action"]
            keep = bool(row["keep_subscribed"])
            unsub_at = row["unsubscribed_at"]
            unsub_cnt = int(row["unsub_count"])
            if filter_kind == "always_keep" and pref != "always_keep":
                continue
            elif filter_kind == "auto_archive" and pref != "auto_archive":
                continue
            elif filter_kind == "archive" and pref != "archive":
                continue
            elif filter_kind == "mark_read" and pref != "mark_read":
                continue
            elif filter_kind == "unsubscribed" and not (unsub_at or unsub_cnt > 0):
                continue
            elif filter_kind == "learned" and not (pref or keep):
                continue
            key = row["sender_key"]
            disp = row["display_name"]
            if needle and needle not in key.lower() and needle not in disp.lower():
                continue
            out.append({
                "sender_key": key,
                "display_name": disp,
                "preferred_action": pref,
                "keep_subscribed": keep,
                "unsubscribed_at": unsub_at,
                "unsub_count": unsub_cnt,
                "last_seen_at": row["last_seen_at"],
            })
        return out

    def delete_sender_memory(self, sender_keys: list[str]) -> int:
        """Delete entries from sender_memory in SQLite-safe chunks and return deleted row count."""
        cleaned = list(dict.fromkeys(self.normalize_sender_key(k) for k in sender_keys if str(k).strip()))
        if not cleaned:
            return 0
        total = 0
        with self._conn() as conn:
            for idx in range(0, len(cleaned), 500):
                chunk = cleaned[idx : idx + 500]
                placeholders = ",".join("?" for _ in chunk)
                cur = conn.execute(
                    f"DELETE FROM sender_memory WHERE sender_key IN ({placeholders})",
                    chunk,
                )
                total += int(cur.rowcount)
        return total

    def add_opened_tray_item(
        self,
        *,
        message_uid: str,
        account: str,
        mailbox: str,
        internal_id: str,
        rfc_message_id: str,
        subject: str,
        sender: str,
        opened_target: str,
    ) -> None:
        now = utc_now_iso()
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO opened_tray (
                    message_uid, account, mailbox, internal_id, rfc_message_id,
                    subject, sender, opened_target, opened_at, swept_at, dismissed
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0)
                ON CONFLICT(message_uid) DO UPDATE SET
                    opened_target = excluded.opened_target,
                    opened_at = excluded.opened_at,
                    swept_at = NULL,
                    dismissed = 0
                """,
                (
                    message_uid,
                    account,
                    mailbox,
                    internal_id,
                    rfc_message_id,
                    subject,
                    sender,
                    opened_target,
                    now,
                ),
            )

    def list_active_tray(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM opened_tray
                WHERE swept_at IS NULL AND dismissed = 0
                ORDER BY opened_at DESC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def mark_tray_swept(self, message_uids: list[str]) -> None:
        if not message_uids:
            return
        now = utc_now_iso()
        with self._conn() as conn:
            placeholders = ",".join("?" for _ in message_uids)
            conn.execute(
                f"UPDATE opened_tray SET swept_at = ? WHERE message_uid IN ({placeholders})",
                [now, *message_uids],
            )

    def dismiss_tray_items(self, message_uids: list[str]) -> None:
        if not message_uids:
            return
        with self._conn() as conn:
            placeholders = ",".join("?" for _ in message_uids)
            conn.execute(
                f"UPDATE opened_tray SET dismissed = 1 WHERE message_uid IN ({placeholders})",
                message_uids,
            )

    def prune_tray_not_in_inbox(self, active_inbox_uids: set[str]) -> None:
        """Auto-clear tray items that were already moved out of INBOX in Mail.app."""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT message_uid FROM opened_tray WHERE swept_at IS NULL AND dismissed = 0"
            ).fetchall()
            gone = [r["message_uid"] for r in rows if r["message_uid"] not in active_inbox_uids]
            if gone:
                placeholders = ",".join("?" for _ in gone)
                conn.execute(
                    f"UPDATE opened_tray SET dismissed = 1 WHERE message_uid IN ({placeholders})",
                    gone,
                )

    def enqueue_missed_unsubscribe(
        self,
        *,
        account: str,
        mailbox: str,
        internal_id: str,
        rfc_message_id: str,
        sender: str,
        sender_domain: str,
        subject: str,
        stage: str,
        failure_reason: str,
        candidate_links: list[dict[str, str]],
        headers_snapshot: str,
        footer_html_snapshot: str,
        final_url: str = "",
        screenshot_path: str = "",
    ) -> int:
        """Store a missed/failed unsubscribe case for parser improvement, deduplicating unresolved repeats."""
        now = utc_now_iso()
        links_json = json.dumps(candidate_links, ensure_ascii=False)
        with self._conn() as conn:
            if rfc_message_id:
                dup = conn.execute(
                    "SELECT id FROM missed_unsubscribes "
                    "WHERE account = ? AND rfc_message_id = ? AND resolved = 0",
                    (account, rfc_message_id),
                ).fetchone()
            else:
                dup = conn.execute(
                    "SELECT id FROM missed_unsubscribes "
                    "WHERE account = ? AND sender_domain = ? AND subject = ? AND resolved = 0",
                    (account, sender_domain, subject),
                ).fetchone()
            if dup:
                row_id = int(dup["id"])
                conn.execute(
                    """
                    UPDATE missed_unsubscribes
                    SET stage = ?, failure_reason = ?, candidate_links_json = ?,
                        final_url = CASE WHEN ? != '' THEN ? ELSE final_url END,
                        screenshot_path = CASE WHEN ? != '' THEN ? ELSE screenshot_path END
                    WHERE id = ?
                    """,
                    (
                        stage,
                        failure_reason,
                        links_json,
                        final_url,
                        final_url,
                        screenshot_path,
                        screenshot_path,
                        row_id,
                    ),
                )
                return row_id

            cur = conn.execute(
                """
                INSERT INTO missed_unsubscribes (
                    account, mailbox, internal_id, rfc_message_id, sender, sender_domain,
                    subject, stage, failure_reason, candidate_links_json,
                    headers_snapshot, footer_html_snapshot, final_url, screenshot_path,
                    created_at, resolved, resolved_note
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, '')
                """,
                (
                    account,
                    mailbox,
                    internal_id,
                    rfc_message_id,
                    sender,
                    sender_domain,
                    subject,
                    stage,
                    failure_reason,
                    links_json,
                    headers_snapshot,
                    footer_html_snapshot,
                    final_url,
                    screenshot_path,
                    now,
                ),
            )
            return int(cur.lastrowid)

    def list_missed_unsubscribes(self, include_resolved: bool = False) -> list[dict[str, Any]]:
        with self._conn() as conn:
            if include_resolved:
                rows = conn.execute(
                    "SELECT * FROM missed_unsubscribes ORDER BY resolved ASC, id DESC"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM missed_unsubscribes WHERE resolved = 0 ORDER BY id DESC"
                ).fetchall()
            out = []
            for row in rows:
                d = dict(row)
                try:
                    d["candidate_links"] = json.loads(d.pop("candidate_links_json", "[]"))
                except json.JSONDecodeError:
                    d["candidate_links"] = []
                out.append(d)
            return out

    def get_missed_unsubscribe(self, missed_id: int) -> Optional[dict[str, Any]]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM missed_unsubscribes WHERE id = ?",
                (missed_id,),
            ).fetchone()
            if not row:
                return None
            d = dict(row)
            try:
                d["candidate_links"] = json.loads(d.pop("candidate_links_json", "[]"))
            except json.JSONDecodeError:
                d["candidate_links"] = []
            return d

    def resolve_missed_unsubscribe(self, missed_id: int, note: str = "") -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE missed_unsubscribes SET resolved = 1, resolved_note = ? WHERE id = ?",
                (note, missed_id),
            )

    def resolve_missed_for_message(
        self,
        *,
        account: str = "",
        internal_id: str = "",
        sender_domain: str = "",
        note: str = "Marked as unsubscribed by user",
    ) -> int:
        total = 0
        with self._conn() as conn:
            if account and internal_id:
                cur = conn.execute(
                    """
                    UPDATE missed_unsubscribes
                    SET resolved = 1, resolved_note = ?
                    WHERE resolved = 0 AND account = ? AND internal_id = ?
                    """,
                    (note, account, str(internal_id)),
                )
                total += max(0, int(cur.rowcount))
            if sender_domain:
                cur = conn.execute(
                    """
                    UPDATE missed_unsubscribes
                    SET resolved = 1, resolved_note = ?
                    WHERE resolved = 0 AND lower(sender_domain) = ?
                    """,
                    (note, sender_domain.strip().lower()),
                )
                total += max(0, int(cur.rowcount))
        return total

    def log_action(
        self,
        *,
        run_id: str,
        account: str,
        internal_id: str,
        sender: str,
        subject: str,
        action: str,
        status: str,
        detail: str = "",
        archive_mailbox: str = "",
        rfc_message_id: str = "",
        source: str = "manual",
    ) -> int:
        norm_source = "auto" if str(source or "").strip().lower() == "auto" else "manual"
        with self._conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO action_log (
                    run_id, account, internal_id, sender, subject, action, status,
                    detail, archive_mailbox, rfc_message_id, source, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    account,
                    internal_id,
                    sender,
                    subject,
                    action,
                    status,
                    detail,
                    archive_mailbox,
                    rfc_message_id,
                    norm_source,
                    utc_now_iso(),
                ),
            )
            return int(cur.lastrowid)

    def get_app_state(self, key: str, default: str = "") -> str:
        with self._conn() as conn:
            row = conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def set_app_state(self, key: str, value: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO app_state (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )

    def has_auto_failure(
        self,
        account: str,
        internal_id: str,
        rfc_message_id: str,
        action: str,
    ) -> bool:
        """Return True if auto-triage already failed on this message+action."""
        with self._conn() as conn:
            if rfc_message_id:
                row = conn.execute(
                    """
                    SELECT 1 FROM action_log
                    WHERE source = 'auto'
                      AND action = ?
                      AND status != 'ok'
                      AND ((account = ? AND internal_id = ?) OR (account = ? AND rfc_message_id = ?))
                    LIMIT 1
                    """,
                    (action, account, str(internal_id), account, rfc_message_id),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT 1 FROM action_log
                    WHERE source = 'auto'
                      AND action = ?
                      AND status != 'ok'
                      AND account = ? AND internal_id = ?
                    LIMIT 1
                    """,
                    (action, account, str(internal_id)),
                ).fetchone()
            return row is not None

    @staticmethod
    def _summarize_auto_rows(rows: list[dict[str, Any]]) -> dict[str, int]:
        declined = 0
        archived = 0
        failed = 0
        for row in rows:
            st = str(row.get("status") or "")
            act = str(row.get("action") or "")
            if st != "ok":
                failed += 1
            elif act in ("decline_and_archive", "send_decline_and_archive"):
                declined += 1
            else:
                archived += 1
        return {"archived": archived, "declined": declined, "failed": failed}

    def _build_auto_status_payload(self, conn: sqlite3.Connection) -> dict[str, Any]:
        ack_raw = conn.execute("SELECT value FROM app_state WHERE key = 'auto_digest_ack_log_id'").fetchone()
        ack_log_id = int(ack_raw["value"]) if ack_raw and str(ack_raw["value"]).isdigit() else 0
        rows = conn.execute(
            "SELECT * FROM action_log WHERE source = 'auto' AND id > ? ORDER BY id DESC",
            (ack_log_id,),
        ).fetchall()
        items: list[dict[str, Any]] = []
        unsub_at_cache: dict[str, Optional[str]] = {}
        for r in rows:
            d = dict(r)
            d["can_undo_archive"] = is_action_undoable(d)

            sender_email, sender_domain = parse_sender_parts(str(d.get("sender") or ""))
            sender_key = self.normalize_sender_key(sender_email, sender_domain)
            unsub_at: Optional[str] = None
            if sender_key:
                if sender_key not in unsub_at_cache:
                    mem_row = conn.execute(
                        "SELECT unsubscribed_at FROM sender_memory WHERE sender_key = ?",
                        (sender_key,),
                    ).fetchone()
                    unsub_at_cache[sender_key] = mem_row["unsubscribed_at"] if mem_row else None
                unsub_at = unsub_at_cache[sender_key]
            unsub_dt = _parse_iso_utc(unsub_at)
            row_dt = _parse_iso_utc(d.get("created_at"))
            already_unsubbed = bool(unsub_dt and row_dt and unsub_dt >= row_dt)

            unsub_url = ""
            unsub_method = ""
            if d.get("status") == "ok" and d.get("action") == "archive":
                cached = self._find_cached_extraction_conn(
                    conn,
                    str(d.get("account") or ""),
                    str(d.get("internal_id") or ""),
                    str(d.get("rfc_message_id") or ""),
                )
                ut = cached.get("unsub_target") if isinstance(cached, dict) else None
                if isinstance(ut, dict):
                    unsub_url = str(ut.get("url") or "").strip()
                    unsub_method = str(ut.get("kind") or "").strip()

            d["unsubscribed"] = already_unsubbed
            d["can_unsubscribe"] = bool(
                d.get("status") == "ok"
                and d.get("action") == "archive"
                and unsub_url
                and not already_unsubbed
            )
            d["unsub_url"] = unsub_url
            d["unsub_method"] = unsub_method
            items.append(d)
        max_log_id = max((int(r["id"]) for r in items), default=ack_log_id)

        def _state(k: str, default: str = "") -> str:
            row = conn.execute("SELECT value FROM app_state WHERE key = ?", (k,)).fetchone()
            return str(row["value"]) if row else default

        raw_warnings = _state("auto_last_warnings", "[]")
        try:
            warnings = json.loads(raw_warnings)
            if not isinstance(warnings, list):
                warnings = []
        except json.JSONDecodeError:
            warnings = []
        raw_last_summary = _state("auto_last_summary", "")
        try:
            last_summary = json.loads(raw_last_summary) if raw_last_summary else None
        except json.JSONDecodeError:
            last_summary = None
        if not isinstance(last_summary, dict):
            last_summary = self._summarize_auto_rows(items)

        return {
            "unseen_count": len(items),
            "ack_log_id": ack_log_id,
            "max_log_id": max_log_id,
            "last_run_at": _state("auto_last_run_at", ""),
            "last_status": _state("auto_last_status", "never"),
            "last_error": _state("auto_last_error", ""),
            "last_warnings": warnings,
            "last_summary": last_summary,
            "summary": self._summarize_auto_rows(items),
            "items": items,
        }

    @contextmanager
    def _status_file_lock(self, status_file: Optional[Path]) -> Iterator[None]:
        if status_file is None:
            yield
            return
        status_file.parent.mkdir(parents=True, exist_ok=True)
        lock_path = status_file.parent / f".{status_file.name}.lock"
        fh = lock_path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            fh.close()

    def write_auto_status_file(self, status_file: Optional[Path]) -> None:
        if status_file is None:
            return
        with self._lock:
            with self._status_file_lock(status_file):
                self._write_auto_status_file_locked(status_file)

    def _write_auto_status_file_locked(self, status_file: Path) -> None:
        with self._conn() as conn:
            digest = self._build_auto_status_payload(conn)
        marker = {
            "unseen_count": digest["unseen_count"],
            "ack_log_id": digest["ack_log_id"],
            "max_log_id": digest["max_log_id"],
            "last_run_at": digest["last_run_at"],
            "last_status": digest["last_status"],
            "last_error": digest["last_error"],
            "last_warnings": digest["last_warnings"],
            "last_summary": digest["last_summary"],
        }
        status_file.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(status_file.parent),
            prefix=".auto_status.",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(marker, ensure_ascii=False, indent=2))
            os.replace(tmp_name, status_file)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def record_auto_run_status(
        self,
        *,
        status: str,
        summary: dict[str, int],
        error: str = "",
        warnings: Optional[list[str]] = None,
        status_file: Optional[Path] = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self._lock:
            with self._status_file_lock(status_file):
                with self._conn() as conn:
                    pairs = (
                        ("auto_last_run_at", now),
                        ("auto_last_status", status),
                        ("auto_last_error", error),
                        ("auto_last_warnings", json.dumps(list(warnings or []), ensure_ascii=False)),
                        ("auto_last_summary", json.dumps(summary, ensure_ascii=False)),
                    )
                    for k, v in pairs:
                        conn.execute(
                            "INSERT INTO app_state (key, value) VALUES (?, ?) "
                            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                            (k, v),
                        )
                    digest = self._build_auto_status_payload(conn)
                if status_file is not None:
                    self._write_auto_status_file_locked(status_file)
                return digest

    def get_auto_digest(self, limit: int = 100) -> dict[str, Any]:
        capped = max(1, min(500, int(limit)))
        with self._conn() as conn:
            digest = self._build_auto_status_payload(conn)
        digest["items"] = digest["items"][:capped]
        return digest

    def ack_auto_digest(
        self,
        *,
        max_log_id: Optional[int] = None,
        status_file: Optional[Path] = None,
    ) -> dict[str, Any]:
        with self._lock:
            with self._status_file_lock(status_file):
                with self._conn() as conn:
                    ack_raw = conn.execute("SELECT value FROM app_state WHERE key = 'auto_digest_ack_log_id'").fetchone()
                    cur_ack = int(ack_raw["value"]) if ack_raw and str(ack_raw["value"]).isdigit() else 0
                    latest_row = conn.execute(
                        "SELECT COALESCE(MAX(id), 0) AS max_id FROM action_log WHERE source = 'auto'"
                    ).fetchone()
                    latest_auto_id = int(latest_row["max_id"]) if latest_row else 0
                    target = min(latest_auto_id, int(max_log_id)) if max_log_id is not None else latest_auto_id
                    new_ack = max(cur_ack, target)
                    for k, v in (
                        ("auto_digest_ack_log_id", str(new_ack)),
                        ("auto_digest_ack_at", utc_now_iso()),
                        ("auto_last_warnings", "[]"),
                    ):
                        conn.execute(
                            "INSERT INTO app_state (key, value) VALUES (?, ?) "
                            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                            (k, v),
                        )
                    digest = self._build_auto_status_payload(conn)
                if status_file is not None:
                    self._write_auto_status_file_locked(status_file)
                return digest

    def get_action_log_entry(self, entry_id: int) -> Optional[dict[str, Any]]:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM action_log WHERE id = ?", (entry_id,)).fetchone()
            if not row:
                return None
            d = dict(row)
            d["can_undo_archive"] = is_action_undoable(d)
            return d

    def list_action_log(
        self,
        *,
        status: str = "all",
        run_id: str = "",
        search: str = "",
        source: str = "all",
        limit: int = 200,
    ) -> dict[str, Any]:
        """Return recent action_log items (filtered in SQL) plus batch run summaries."""
        capped = max(1, min(500, int(limit)))
        needle = search.strip().lower()
        status_filt = status.strip().lower()
        source_filt = source.strip().lower()
        run_filt = run_id.strip()

        where_clauses: list[str] = []
        params: list[Any] = []
        if status_filt and status_filt != "all":
            where_clauses.append("lower(status) = ?")
            params.append(status_filt)
        if source_filt in ("auto", "manual"):
            where_clauses.append("lower(source) = ?")
            params.append(source_filt)
        if run_filt:
            where_clauses.append("run_id = ?")
            params.append(run_filt)
        if needle:
            escaped = self._escape_like(needle)
            like_pat = f"%{escaped}%"
            where_clauses.append(
                "(lower(sender) LIKE ? ESCAPE '\\' OR lower(subject) LIKE ? ESCAPE '\\' "
                "OR lower(action) LIKE ? ESCAPE '\\' OR lower(detail) LIKE ? ESCAPE '\\' "
                "OR lower(account) LIKE ? ESCAPE '\\' OR lower(run_id) LIKE ? ESCAPE '\\')"
            )
            params.extend([like_pat] * 6)

        where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

        with self._conn() as conn:
            item_rows = conn.execute(
                f"SELECT * FROM action_log {where_sql} ORDER BY id DESC LIMIT ?",
                [*params, capped],
            ).fetchall()
            run_rows = conn.execute(
                """
                SELECT
                    run_id,
                    MAX(created_at) AS created_at,
                    COUNT(*) AS total,
                    SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END) AS ok,
                    SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed,
                    SUM(CASE WHEN status = 'blocked_captcha' THEN 1 ELSE 0 END) AS blocked_captcha,
                    SUM(CASE WHEN status = 'drafted' THEN 1 ELSE 0 END) AS drafted
                FROM action_log
                GROUP BY run_id
                ORDER BY MAX(id) DESC
                LIMIT 50
                """
            ).fetchall()

        items: list[dict[str, Any]] = []
        for r in item_rows:
            d = dict(r)
            d["can_undo_archive"] = is_action_undoable(d)
            items.append(d)

        runs = [
            {
                "run_id": r["run_id"],
                "created_at": r["created_at"],
                "total": int(r["total"] or 0),
                "ok": int(r["ok"] or 0),
                "failed": int(r["failed"] or 0),
                "blocked_captcha": int(r["blocked_captcha"] or 0),
                "drafted": int(r["drafted"] or 0),
            }
            for r in run_rows
        ]
        return {"items": items, "runs": runs}

    def mark_action_undone(self, entry_id: int, detail_note: str = "Restored to INBOX") -> bool:
        now = utc_now_iso()
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM action_log WHERE id = ?", (entry_id,)).fetchone()
            if not row or row["undone_at"]:
                return False
            existing_detail = str(row["detail"] or "").strip()
            new_detail = f"{existing_detail} [{detail_note}]" if existing_detail else detail_note
            cur = conn.execute(
                "UPDATE action_log SET undone_at = ?, detail = ? WHERE id = ? AND undone_at IS NULL",
                (now, new_detail, entry_id),
            )
            if cur.rowcount == 0:
                return False
            conn.execute(
                """
                INSERT INTO action_log (
                    run_id, account, internal_id, sender, subject, action, status,
                    detail, archive_mailbox, rfc_message_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"undo-{entry_id}",
                    row["account"],
                    row["internal_id"],
                    row["sender"],
                    row["subject"],
                    "undo_archive",
                    "ok",
                    detail_note,
                    row["archive_mailbox"],
                    row["rfc_message_id"],
                    now,
                ),
            )
            return True

    @staticmethod
    def _escape_like(value: str) -> str:
        return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    @classmethod
    def _find_cached_extraction_conn(
        cls,
        conn: sqlite3.Connection,
        account: str,
        internal_id: str,
        rfc_message_id: str = "",
    ) -> Optional[dict[str, Any]]:
        acct = str(account or "").strip()
        iid = str(internal_id or "").strip()
        raw_rfc = str(rfc_message_id or "").strip()
        rfc_clean = raw_rfc.strip("<> ").strip()
        if not acct or (not iid and not rfc_clean):
            return None

        esc = cls._escape_like
        patterns: list[str] = []
        if iid and rfc_clean:
            patterns.append(f"%:{esc(acct)}:{esc(iid)}:{esc(rfc_clean)}")
            if raw_rfc and raw_rfc != rfc_clean:
                patterns.append(f"%:{esc(acct)}:{esc(iid)}:{esc(raw_rfc)}")
        if rfc_clean:
            patterns.append(f"%:{esc(acct)}:%:{esc(rfc_clean)}")
            if raw_rfc and raw_rfc != rfc_clean:
                patterns.append(f"%:{esc(acct)}:%:{esc(raw_rfc)}")
        if iid:
            patterns.append(f"%:{esc(acct)}:{esc(iid)}:%")

        for pat in patterns:
            row = conn.execute(
                "SELECT extracted_json FROM extracted_cache "
                "WHERE cache_key LIKE ? ESCAPE '\\' ORDER BY cached_at DESC LIMIT 1",
                (pat,),
            ).fetchone()
            if not row:
                continue
            try:
                parsed = json.loads(row["extracted_json"])
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                return parsed
        return None

    def find_cached_extraction(
        self,
        account: str,
        internal_id: str,
        rfc_message_id: str = "",
    ) -> Optional[dict[str, Any]]:
        with self._conn() as conn:
            return self._find_cached_extraction_conn(conn, account, internal_id, rfc_message_id)

    def get_cached_extraction(self, cache_key: str) -> Optional[dict[str, Any]]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT extracted_json FROM extracted_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
            if not row:
                return None
            try:
                return json.loads(row["extracted_json"])
            except json.JSONDecodeError:
                return None

    def set_cached_extraction(self, cache_key: str, extracted_dict: dict[str, Any]) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO extracted_cache (cache_key, extracted_json, cached_at)
                VALUES (?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    extracted_json = excluded.extracted_json,
                    cached_at = excluded.cached_at
                """,
                (cache_key, json.dumps(extracted_dict, ensure_ascii=False), utc_now_iso()),
            )
