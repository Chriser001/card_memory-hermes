"""
card-memory: 分层记忆卡片存储层。

SQLite + FTS5，两张表（entries + entry_contents），
唯一 ID 关联，自动同步全文索引。
"""

import os
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# Default DB path (resolved relative to plugin.yaml)
_DEFAULT_DB = "~/.hermes/card-memory/cards.db"


def _resolve_path(p: str) -> str:
    return str(Path(p).expanduser().resolve())


def _ensure_dir(path: str):
    Path(path).parent.mkdir(parents=True, exist_ok=True)


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ── Schema ──────────────────────────────────────────────────────────────

_SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    title           TEXT UNIQUE NOT NULL,
    category        TEXT NOT NULL DEFAULT '',
    source          TEXT NOT NULL DEFAULT 'user',
    stale           INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL,
    modified_at     TEXT NOT NULL,
    last_queried_at TEXT
);

CREATE TABLE IF NOT EXISTS entry_contents (
    id              INTEGER PRIMARY KEY,
    content         TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    modified_at     TEXT NOT NULL,
    FOREIGN KEY (id) REFERENCES entries(id) ON DELETE CASCADE
);

CREATE VIRTUAL TABLE IF NOT EXISTS entries_fts USING fts5(
    title, content, content=entry_contents, content_rowid=id
);

-- Triggers: keep FTS5 in sync
CREATE TRIGGER IF NOT EXISTS card_memory_fts_ai AFTER INSERT ON entry_contents BEGIN
    INSERT INTO entries_fts(rowid, title, content)
    SELECT new.id, entries.title, new.content
    FROM entries WHERE entries.id = new.id;
END;

CREATE TRIGGER IF NOT EXISTS card_memory_fts_ad AFTER DELETE ON entry_contents BEGIN
    INSERT INTO entries_fts(entries_fts, rowid, title, content)
    VALUES('delete', old.id, '', '');
END;

CREATE TRIGGER IF NOT EXISTS card_memory_fts_au AFTER UPDATE ON entry_contents BEGIN
    INSERT INTO entries_fts(entries_fts, rowid, title, content)
    VALUES('delete', old.id, '', '');
    INSERT INTO entries_fts(rowid, title, content)
    SELECT new.id, entries.title, new.content
    FROM entries WHERE entries.id = new.id;
END;
"""


# ── Store ───────────────────────────────────────────────────────────────

class CardStore:
    """Thread-safe card memory store."""

    def __init__(self, db_path: str = _DEFAULT_DB):
        path = _resolve_path(db_path)
        _ensure_dir(path)
        self._path = path
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._init_schema()

    def _init_schema(self):
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def _execute(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        return self._conn.execute(sql, params)

    def _commit(self):
        self._conn.commit()

    # ── CRUD ──

    def add(self, title: str, content: str, category: str = "",
            source: str = "user") -> int:
        """Add a new card. Returns the new ID."""
        now = _now()
        cur = self._execute(
            "INSERT INTO entries (title, category, source, created_at, modified_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (title, category, source, now, now),
        )
        eid = cur.lastrowid
        self._execute(
            "INSERT INTO entry_contents (id, content, created_at, modified_at) "
            "VALUES (?, ?, ?, ?)",
            (eid, content, now, now),
        )
        self._commit()
        return eid

    def read(self, title: str) -> Optional[Dict[str, Any]]:
        """Read card by title. Updates last_queried_at."""
        row = self._execute(
            "SELECT e.id, e.title, e.category, e.source, e.stale, "
            "       e.created_at, e.modified_at, e.last_queried_at, "
            "       c.content "
            "FROM entries e "
            "JOIN entry_contents c ON c.id = e.id "
            "WHERE e.title = ?",
            (title,),
        ).fetchone()
        if not row:
            return None
        # Update last_queried_at
        now = _now()
        self._execute(
            "UPDATE entries SET last_queried_at = ? WHERE id = ?",
            (now, row[0]),
        )
        self._commit()
        return {
            "id": row[0],
            "title": row[1],
            "category": row[2],
            "source": row[3],
            "stale": bool(row[4]),
            "created_at": row[5],
            "modified_at": row[6],
            "last_queried_at": now,
            "content": row[8],
        }

    def read_by_id(self, card_id: int) -> Optional[Dict[str, Any]]:
        """Read card by ID."""
        row = self._execute(
            "SELECT e.id, e.title, e.category, e.source, e.stale, "
            "       e.created_at, e.modified_at, e.last_queried_at, "
            "       c.content "
            "FROM entries e "
            "JOIN entry_contents c ON c.id = e.id "
            "WHERE e.id = ?",
            (card_id,),
        ).fetchone()
        if not row:
            return None
        return {
            "id": row[0],
            "title": row[1],
            "category": row[2],
            "source": row[3],
            "stale": bool(row[4]),
            "created_at": row[5],
            "modified_at": row[6],
            "last_queried_at": row[7],
            "content": row[8],
        }

    def update(self, title: str, new_title: str = None,
               content: str = None, category: str = None,
               source: str = None, stale: bool = None) -> bool:
        """Update a card. Returns True if found and updated."""
        now = _now()
        card = self._execute(
            "SELECT id FROM entries WHERE title = ?", (title,)
        ).fetchone()
        if not card:
            return False
        eid = card[0]

        fields_e = []
        params_e = []
        if new_title is not None:
            fields_e.append("title = ?")
            params_e.append(new_title)
        if category is not None:
            fields_e.append("category = ?")
            params_e.append(category)
        if source is not None:
            fields_e.append("source = ?")
            params_e.append(source)
        if stale is not None:
            fields_e.append("stale = ?")
            params_e.append(1 if stale else 0)
        if fields_e:
            fields_e.append("modified_at = ?")
            params_e.append(now)
            params_e.append(eid)
            self._execute(
                f"UPDATE entries SET {', '.join(fields_e)} WHERE id = ?",
                tuple(params_e),
            )

        if content is not None:
            self._execute(
                "UPDATE entry_contents SET content = ?, modified_at = ? WHERE id = ?",
                (content, now, eid),
            )
        else:
            self._execute(
                "UPDATE entry_contents SET modified_at = ? WHERE id = ?",
                (now, eid),
            )

        self._commit()
        return True

    def delete(self, title: str) -> bool:
        """Delete a card by title. Cascade to contents + FTS. Returns True if found."""
        row = self._execute(
            "SELECT id FROM entries WHERE title = ?", (title,)
        ).fetchone()
        if not row:
            return False
        self._execute("DELETE FROM entries WHERE id = ?", (row[0],))
        self._commit()
        return True

    def list_titles(self, category: str = None, stale: bool = None,
                    sort: str = "modified_at") -> List[Dict[str, Any]]:
        """List all card summaries (lightweight, no content)."""
        where = []
        params = []
        if category:
            where.append("category = ?")
            params.append(category)
        if stale is not None:
            where.append("stale = ?")
            params.append(1 if stale else 0)
        if sort not in ("created_at", "modified_at", "last_queried_at", "title"):
            sort = "modified_at"
        sql = ("SELECT id, title, category, source, stale, "
               "       created_at, modified_at, last_queried_at "
               "FROM entries")
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += f" ORDER BY {sort} DESC"
        rows = self._execute(sql, tuple(params)).fetchall()
        return [
            {
                "id": r[0],
                "title": r[1],
                "category": r[2],
                "source": r[3],
                "stale": bool(r[4]),
                "created_at": r[5],
                "modified_at": r[6],
                "last_queried_at": r[7],
            }
            for r in rows
        ]

    def search(self, query: str, limit: int = 10) -> List[Dict[str, Any]]:
        """FTS5 full-text search on title + content. Returns top matches.
        Falls back to LIKE search for CJK/non-FTS5 queries.
        """
        # Try FTS5 MATCH first
        try:
            rows = self._execute(
                "SELECT e.id, e.title, e.category, e.source, e.stale, "
                "       e.created_at, e.modified_at, e.last_queried_at, "
                "       snippet(entries_fts, 0, '<mark>', '</mark>', '...', 40) AS snippet "
                "FROM entries e "
                "JOIN entries_fts f ON f.rowid = e.id "
                "WHERE entries_fts MATCH ? "
                "ORDER BY rank "
                "LIMIT ?",
                (query, limit),
            ).fetchall()
        except sqlite3.OperationalError:
            rows = []

        # Fall back to LIKE when FTS5 returns nothing (e.g. CJK queries)
        if not rows:
            like_q = f"%{query}%"
            rows = self._execute(
                "SELECT e.id, e.title, e.category, e.source, e.stale, "
                "       e.created_at, e.modified_at, e.last_queried_at, "
                "       substr(c.content, 1, 200) AS snippet "
                "FROM entries e "
                "JOIN entry_contents c ON c.id = e.id "
                "WHERE e.title LIKE ? OR c.content LIKE ? "
                "ORDER BY e.modified_at DESC "
                "LIMIT ?",
                (like_q, like_q, limit),
            ).fetchall()
        return [
            {
                "id": r[0],
                "title": r[1],
                "category": r[2],
                "source": r[3],
                "stale": bool(r[4]),
                "created_at": r[5],
                "modified_at": r[6],
                "last_queried_at": r[7],
                "snippet": r[8],
            }
            for r in rows
        ]

    def stats(self) -> Dict[str, Any]:
        """Get store statistics."""
        total = self._execute("SELECT COUNT(*) FROM entries").fetchone()[0]
        stale = self._execute("SELECT COUNT(*) FROM entries WHERE stale = 1").fetchone()[0]
        cats = self._execute(
            "SELECT category, COUNT(*) FROM entries GROUP BY category ORDER BY 2 DESC"
        ).fetchall()
        return {
            "total": total,
            "stale": stale,
            "categories": {r[0] or "(none)": r[1] for r in cats},
            "db_path": self._path,
        }

    def get_all_titles_with_content(self) -> List[Dict[str, Any]]:
        """Return all titles + first 300 chars of content for Dream analysis."""
        rows = self._execute(
            "SELECT e.id, e.title, e.category, e.stale, e.modified_at, "
            "       substr(c.content, 1, 300) AS preview "
            "FROM entries e "
            "JOIN entry_contents c ON c.id = e.id "
            "ORDER BY e.modified_at DESC"
        ).fetchall()
        return [
            {
                "id": r[0],
                "title": r[1],
                "category": r[2],
                "stale": bool(r[3]),
                "modified_at": r[4],
                "preview": r[5],
            }
            for r in rows
        ]

    def close(self):
        self._conn.close()