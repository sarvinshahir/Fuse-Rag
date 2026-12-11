"""The SQLite conversation log: schema, writes, reads and exports.

The table is only ever created if missing and extended with new columns.
Existing rows are never rewritten or removed.
"""
import csv
import io
import json
import os
import sqlite3
from datetime import datetime

import settings

# Evaluation-ready record. Columns added after the original schema are created
# on fresh DBs here and back-filled on existing DBs by the migration below.
NEW_COLUMNS = {
    "selected_file": "TEXT",
    "rewritten_query": "TEXT",
    "retrieved_chunks": "TEXT",
    "source_files": "TEXT",
    "similarity_scores": "TEXT",
    "model": "TEXT",
    "latency_ms": "INTEGER",
    "user_feedback": "TEXT",
    "feedback_comment": "TEXT",
    "expected_answer": "TEXT",
    "evaluation_status": "TEXT DEFAULT 'unreviewed'",
}

# Field order used for /logs/export (both JSONL and CSV).
EXPORT_FIELDS = [
    "id", "username", "question", "rewritten_query", "answer",
    "folder_path", "selected_file", "retrieved_chunks", "source_files",
    "similarity_scores", "model", "timestamp", "latency_ms",
    "user_feedback", "feedback_comment", "expected_answer", "evaluation_status",
]

# Fields stored as JSON strings that should be expanded back to objects in JSONL.
JSON_FIELDS = {"retrieved_chunks", "source_files", "similarity_scores"}

# Captures the most recent logging failure so /debug/db can surface it.
LAST_LOG_ERROR = None


def connect():
    return sqlite3.connect(settings.DB_PATH)


def init_db():
    db_dir = os.path.dirname(settings.DB_PATH)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    conn = connect()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS conversations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL,
            question TEXT NOT NULL,
            rewritten_query TEXT,
            answer TEXT NOT NULL,
            folder_path TEXT,
            selected_file TEXT,
            sources TEXT,
            retrieved_chunks TEXT,
            source_files TEXT,
            similarity_scores TEXT,
            model TEXT,
            latency_ms INTEGER,
            user_feedback TEXT,
            feedback_comment TEXT,
            expected_answer TEXT,
            evaluation_status TEXT DEFAULT 'unreviewed',
            timestamp TEXT NOT NULL
        )
    """)

    # Migrate an existing conversations table without deleting old logs.
    existing_columns = {row[1] for row in conn.execute("PRAGMA table_info(conversations)")}
    for column, column_type in NEW_COLUMNS.items():
        if column not in existing_columns:
            conn.execute(f"ALTER TABLE conversations ADD COLUMN {column} {column_type}")

    conn.commit()
    conn.close()


def log_conversation(
    username, question, answer, folder_path, selected_file, sources,
    rewritten_query=None, retrieved_chunks=None, model=None, latency_ms=None
):
    """Insert one evaluation-ready record and return its row id (or None on failure)."""
    global LAST_LOG_ERROR
    try:
        retrieved_chunks = retrieved_chunks or []
        similarity_scores = [chunk.get("score") for chunk in retrieved_chunks]
        # Unique source filenames, order preserved.
        source_files = list(dict.fromkeys(
            chunk.get("filename") for chunk in retrieved_chunks if chunk.get("filename")
        ))

        conn = connect()
        cursor = conn.execute("""
            INSERT INTO conversations (
                username, question, rewritten_query, answer, folder_path,
                selected_file, sources, retrieved_chunks, source_files,
                similarity_scores, model, latency_ms, evaluation_status, timestamp
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            username,
            question,
            rewritten_query or "",
            answer,
            folder_path or "",
            selected_file or "",
            json.dumps(sources or [], ensure_ascii=False),
            json.dumps(retrieved_chunks, ensure_ascii=False),
            json.dumps(source_files, ensure_ascii=False),
            json.dumps(similarity_scores),
            model or "",
            latency_ms,
            "unreviewed",
            datetime.utcnow().isoformat()
        ))
        row_id = cursor.lastrowid
        conn.commit()
        conn.close()
        return row_id
    except Exception as e:
        LAST_LOG_ERROR = repr(e)
        print(f"Logging error: {e}")
        return None


def save_feedback(conversation_id, feedback, comment):
    """Returns how many rows were updated (0 means no such conversation)."""
    conn = connect()
    cursor = conn.execute(
        """UPDATE conversations
           SET user_feedback = ?,
               feedback_comment = COALESCE(?, feedback_comment)
           WHERE id = ?""",
        (feedback, comment, conversation_id)
    )
    conn.commit()
    updated = cursor.rowcount
    conn.close()
    return updated


def save_evaluation(conversation_id, expected_answer=None, evaluation_status=None):
    """Updates only the fields given. Returns None if neither was given,
    otherwise how many rows were updated."""
    updates = []
    values = []
    if expected_answer is not None:
        updates.append("expected_answer = ?")
        values.append(expected_answer)
    if evaluation_status is not None:
        updates.append("evaluation_status = ?")
        values.append(evaluation_status)
    if not updates:
        return None

    values.append(conversation_id)
    conn = connect()
    cursor = conn.execute(
        f"UPDATE conversations SET {', '.join(updates)} WHERE id = ?",
        values
    )
    conn.commit()
    updated = cursor.rowcount
    conn.close()
    return updated


# ── Reads and exports ─────────────────────────────────────
def fetch_all_rows(limit=None):
    conn = connect()
    conn.row_factory = sqlite3.Row
    sql = "SELECT * FROM conversations ORDER BY id DESC"
    if limit:
        sql += f" LIMIT {int(limit)}"
    rows = conn.execute(sql).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def rows_to_jsonl(rows):
    lines = []
    for r in rows:
        record = {}
        for field in EXPORT_FIELDS:
            value = r.get(field)
            if field in JSON_FIELDS and isinstance(value, str) and value:
                try:
                    value = json.loads(value)
                except (ValueError, TypeError):
                    pass
            record[field] = value
        lines.append(json.dumps(record, ensure_ascii=False))
    return "\n".join(lines)


def rows_to_csv(rows):
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=EXPORT_FIELDS, extrasaction="ignore")
    writer.writeheader()
    for r in rows:
        writer.writerow({field: r.get(field) for field in EXPORT_FIELDS})
    return buffer.getvalue()


def debug_info():
    """Which DB file is in use, its real schema, row count, and the last
    logging error (if any)."""
    db_dir = os.path.dirname(settings.DB_PATH) or "."
    info = {
        "db_path": settings.DB_PATH,
        "db_dir_exists": os.path.isdir(db_dir),
        "db_file_exists": os.path.isfile(settings.DB_PATH),
        "data_disk_mounted": os.path.isdir("/data"),
        "last_log_error": LAST_LOG_ERROR,
    }
    try:
        conn = connect()
        info["columns"] = [
            {"name": r[1], "type": r[2], "notnull": r[3], "default": r[4]}
            for r in conn.execute("PRAGMA table_info(conversations)")
        ]
        info["row_count"] = conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0]
        conn.close()
    except Exception as e:
        info["read_error"] = repr(e)
    return info
