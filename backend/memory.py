import os
import re
import uuid
import json
import logging
from datetime import datetime, timezone, timedelta
from typing import Optional, List, Dict, Any

from .database import get_db

logger = logging.getLogger("memory")

def init_memory_tables(conn: Any):
    """Initializes user_memory_facts and conversation_summaries tables."""
    cursor = conn.cursor() if hasattr(conn, "cursor") else conn

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS user_memory_facts (
        id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        workspace_id TEXT,
        fact TEXT NOT NULL,
        category TEXT DEFAULT 'general',
        source_date TEXT NOT NULL,
        created_at TEXT NOT NULL,
        FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
    )
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS conversation_summaries (
        id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        user_id TEXT NOT NULL,
        summary TEXT NOT NULL,
        period_start TEXT,
        period_end TEXT,
        created_at TEXT NOT NULL,
        FOREIGN KEY (conversation_id) REFERENCES conversations (id) ON DELETE CASCADE,
        FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
    )
    """)

    try:
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_user_mem_user_ws ON user_memory_facts(user_id, workspace_id);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_conv_summ_user ON conversation_summaries(conversation_id, user_id);")
    except Exception:
        pass

    if hasattr(conn, "commit"):
        conn.commit()


# Common patterns for detecting important facts/preferences/deadlines in user messages
FACT_PATTERNS = [
    # Preferences & Profile
    (r"(?i)\b(?:my name is|i am|call me)\s+([A-Za-z0-9_\- ]{2,30})", "User identity is \\1", "identity"),
    (r"(?i)\b(?:i prefer|my preference is|always use|prefer to)\s+([^.\n]{4,80})", "User prefers \\1", "preference"),
    (r"(?i)\b(?:i (?:work as|am a))\s+([^.\n]{3,60})", "User role: \\1", "profile"),
    (r"(?i)\b(?:my timezone is|i live in|based in)\s+([^.\n]{2,40})", "Location/Timezone: \\1", "profile"),
    
    # Direct instruction to remember
    (r"(?i)\b(?:remember that|please note that|keep in mind that|note that)\s+([^.\n]{4,120})", "\\1", "note"),
    
    # Deadlines & Exam Dates
    (r"(?i)\b(?:exam is on|deadline is|due on|due date is|target date is)\s+([^.\n]{4,80})", "Important deadline: \\1", "deadline"),
    (r"(?i)\b(?:working on|project name is|building)\s+([^.\n]{4,80})", "Active project/focus: \\1", "project"),
]

def extract_key_facts_from_messages(messages: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    """
    Extracts high-value facts, preferences, and deadlines from conversation turns.
    Uses pattern extraction so it operates with 100% reliability offline without requiring LLM tokens.
    """
    extracted = []
    seen = set()

    for msg in messages:
        if msg.get("role") != "user":
            continue
        text = str(msg.get("content", "")).strip()
        if not text:
            continue

        for pattern, template, category in FACT_PATTERNS:
            matches = re.finditer(pattern, text)
            for m in matches:
                fact_str = template
                for i in range(1, len(m.groups()) + 1):
                    fact_str = fact_str.replace(f"\\{i}", m.group(i).strip())
                
                clean_fact = re.sub(r"\s+", " ", fact_str).strip()
                if len(clean_fact) >= 5 and clean_fact.lower() not in seen:
                    seen.add(clean_fact.lower())
                    extracted.append({
                        "fact": clean_fact,
                        "category": category
                    })

    return extracted

def generate_conversation_summary(messages: List[Dict[str, Any]]) -> str:
    """Creates a compact bullet summary of pruned conversation turns."""
    user_points = []
    for m in messages:
        if m.get("role") == "user":
            c = str(m.get("content", "")).strip()
            if c:
                short = c[:90] + ("..." if len(c) > 90 else "")
                user_points.append(short)

    if not user_points:
        return "Routine check-in with assistant."

    sample = user_points[:4]
    return f"Discussed: {'; '.join(sample)}"

def prune_and_reset_memory(
    user_id: Optional[str] = None,
    max_age_hours: int = 24,
    conn: Optional[Any] = None
) -> Dict[str, Any]:
    """
    Executes 24-hour memory reset:
    1. Identifies chat messages older than max_age_hours (default 24).
    2. Extracts critical user facts, preferences, and deadlines into user_memory_facts.
    3. Generates a compact rolling summary into conversation_summaries.
    4. Safely prunes the raw message rows so context size remains bounded and fast.
    """
    owns_conn = False
    if conn is None:
        conn = get_db()
        owns_conn = True

    init_memory_tables(conn)
    cursor = conn.cursor() if hasattr(conn, "cursor") else conn

    cutoff_dt = datetime.now(timezone.utc) - timedelta(hours=max_age_hours)
    cutoff_iso = cutoff_dt.isoformat()

    stats = {
        "pruned_messages": 0,
        "extracted_facts": 0,
        "summaries_created": 0,
        "cutoff_timestamp": cutoff_iso
    }

    try:
        # Find distinct conversations with messages older than cutoff
        if user_id:
            cursor.execute("""
                SELECT DISTINCT conversation_id, user_id, workspace_id
                FROM messages
                WHERE user_id = ? AND created_at < ?
            """, (user_id, cutoff_iso))
        else:
            cursor.execute("""
                SELECT DISTINCT conversation_id, user_id, workspace_id
                FROM messages
                WHERE created_at < ?
            """, (cutoff_iso,))

        conv_rows = cursor.fetchall()
        now_str = datetime.now(timezone.utc).isoformat()

        for crow in conv_rows:
            conv_id = crow["conversation_id"] if isinstance(crow, dict) else crow[0]
            u_id = crow["user_id"] if isinstance(crow, dict) else crow[1]
            ws_id = crow["workspace_id"] if isinstance(crow, dict) else crow[2]

            # Fetch messages to be pruned
            cursor.execute("""
                SELECT id, role, content, created_at
                FROM messages
                WHERE conversation_id = ? AND user_id = ? AND created_at < ?
                ORDER BY created_at ASC
            """, (conv_id, u_id, cutoff_iso))
            old_messages = [dict(r) if isinstance(r, dict) else {"id": r[0], "role": r[1], "content": r[2], "created_at": r[3]} for r in cursor.fetchall()]

            if not old_messages:
                continue

            # 1. Extract and store key facts
            facts = extract_key_facts_from_messages(old_messages)
            for f in facts:
                # Deduplicate against existing facts
                cursor.execute("""
                    SELECT id FROM user_memory_facts
                    WHERE user_id = ? AND lower(fact) = lower(?)
                """, (u_id, f["fact"]))
                if not cursor.fetchone():
                    fact_id = f"fact_{uuid.uuid4().hex[:12]}"
                    cursor.execute("""
                        INSERT INTO user_memory_facts (
                            id, user_id, workspace_id, fact, category, source_date, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """, (fact_id, u_id, ws_id, f["fact"], f["category"], old_messages[0]["created_at"][:10], now_str))
                    stats["extracted_facts"] += 1

            # 2. Generate and store summary
            summary_text = generate_conversation_summary(old_messages)
            summary_id = f"sum_{uuid.uuid4().hex[:12]}"
            period_start = old_messages[0]["created_at"]
            period_end = old_messages[-1]["created_at"]

            cursor.execute("""
                INSERT INTO conversation_summaries (
                    id, conversation_id, user_id, summary, period_start, period_end, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (summary_id, conv_id, u_id, summary_text, period_start, period_end, now_str))
            stats["summaries_created"] += 1

            # 3. Prune old messages
            cursor.execute("""
                DELETE FROM messages
                WHERE conversation_id = ? AND user_id = ? AND created_at < ?
            """, (conv_id, u_id, cutoff_iso))
            stats["pruned_messages"] += len(old_messages)

        if hasattr(conn, "commit"):
            conn.commit()

        return stats
    finally:
        if owns_conn and hasattr(conn, "close"):
            conn.close()

def get_user_memory_context(user_id: str, workspace_id: Optional[str] = None, conn: Optional[Any] = None) -> Dict[str, Any]:
    """Retrieves stored memory facts and recent summaries to enrich agent context."""
    owns_conn = False
    if conn is None:
        conn = get_db()
        owns_conn = True

    init_memory_tables(conn)
    cursor = conn.cursor() if hasattr(conn, "cursor") else conn

    try:
        # Facts
        if workspace_id and workspace_id != "main":
            cursor.execute("""
                SELECT fact, category, created_at
                FROM user_memory_facts
                WHERE user_id = ? AND (workspace_id = ? OR workspace_id IS NULL)
                ORDER BY created_at DESC LIMIT 15
            """, (user_id, workspace_id))
        else:
            cursor.execute("""
                SELECT fact, category, created_at
                FROM user_memory_facts
                WHERE user_id = ?
                ORDER BY created_at DESC LIMIT 15
            """, (user_id,))

        facts = [dict(r) if isinstance(r, dict) else {"fact": r[0], "category": r[1], "created_at": r[2]} for r in cursor.fetchall()]

        # Summaries
        cursor.execute("""
            SELECT summary, period_end
            FROM conversation_summaries
            WHERE user_id = ?
            ORDER BY created_at DESC LIMIT 5
        """, (user_id,))
        summaries = [dict(r) if isinstance(r, dict) else {"summary": r[0], "period_end": r[1]} for r in cursor.fetchall()]

        return {
            "key_facts": facts,
            "recent_summaries": summaries
        }
    finally:
        if owns_conn and hasattr(conn, "close"):
            conn.close()
