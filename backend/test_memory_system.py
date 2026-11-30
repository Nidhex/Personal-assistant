import uuid
from datetime import datetime, timezone, timedelta
import pytest
from fastapi.testclient import TestClient

from backend.main import app
from backend.database import get_db, init_db
from backend.memory import (
    init_memory_tables,
    extract_key_facts_from_messages,
    generate_conversation_summary,
    prune_and_reset_memory,
    get_user_memory_context
)
from backend.agent import build_context

@pytest.fixture(autouse=True)
def setup_test_data():
    conn = get_db()
    init_db(conn=conn)
    init_memory_tables(conn)
    cursor = conn.cursor()

    try:
        # Clean up test tables
        cursor.execute("DELETE FROM messages WHERE user_id LIKE 'test_mem_%'")
        cursor.execute("DELETE FROM conversation_summaries WHERE user_id LIKE 'test_mem_%'")
        cursor.execute("DELETE FROM conversations WHERE user_id LIKE 'test_mem_%'")
        cursor.execute("DELETE FROM user_memory_facts WHERE user_id LIKE 'test_mem_%'")
        cursor.execute("DELETE FROM sessions WHERE user_id LIKE 'test_mem_%'")
        cursor.execute("DELETE FROM users WHERE id LIKE 'test_mem_%'")

        # Insert test users
        now_str = datetime.now(timezone.utc).isoformat()
        cursor.execute("INSERT OR REPLACE INTO users (id, email, name, created_at) VALUES ('test_mem_u1', 'u1@test.local', 'User One', ?)", (now_str,))
        cursor.execute("INSERT OR REPLACE INTO users (id, email, name, created_at) VALUES ('test_mem_u2', 'u2@test.local', 'User Two', ?)", (now_str,))

        # Insert sessions for API testing
        exp = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        cursor.execute("INSERT OR REPLACE INTO sessions (session_id, user_id, expires_at, created_at) VALUES ('sess_mem_u1', 'test_mem_u1', ?, ?)", (exp, now_str))
        cursor.execute("INSERT OR REPLACE INTO sessions (session_id, user_id, expires_at, created_at) VALUES ('sess_mem_u2', 'test_mem_u2', ?, ?)", (exp, now_str))

        conn.commit()
    finally:
        conn.close()
    yield

def test_fact_extraction_rules():
    sample_messages = [
        {"role": "user", "content": "Hello! My name is Alice and I work as a Data Scientist."},
        {"role": "assistant", "content": "Nice to meet you Alice!"},
        {"role": "user", "content": "I prefer dark mode and concise summaries. Also remember that my project deadline is December 25."},
    ]
    facts = extract_key_facts_from_messages(sample_messages)
    fact_texts = [f["fact"] for f in facts]

    assert any("Alice" in t for t in fact_texts)
    assert any("Data Scientist" in t for t in fact_texts)
    assert any("dark mode" in t for t in fact_texts)
    assert any("December 25" in t for t in fact_texts)

def test_prune_and_reset_memory_24h_lifecycle():
    conn = get_db()
    cursor = conn.cursor()

    conv_id = "conv_test_old"
    now = datetime.now(timezone.utc)
    old_time = (now - timedelta(hours=30)).isoformat()
    recent_time = (now - timedelta(hours=2)).isoformat()

    try:
        cursor.execute("INSERT INTO conversations (id, user_id, title, created_at, updated_at) VALUES (?, 'test_mem_u1', 'Test Conv', ?, ?)", (conv_id, old_time, old_time))
        
        # Message 1 (30 hours old - should be pruned and fact extracted)
        cursor.execute("""
            INSERT INTO messages (id, conversation_id, user_id, role, content, created_at)
            VALUES ('msg_old_1', ?, 'test_mem_u1', 'user', 'Please remember that exam is on Friday next week', ?)
        """, (conv_id, old_time))

        # Message 2 (2 hours old - should NOT be pruned)
        cursor.execute("""
            INSERT INTO messages (id, conversation_id, user_id, role, content, created_at)
            VALUES ('msg_recent_1', ?, 'test_mem_u1', 'user', 'What is the weather today?', ?)
        """, (conv_id, recent_time))

        conn.commit()
    finally:
        conn.close()

    # Execute 24-hour prune with dedicated connection
    stats = prune_and_reset_memory(user_id="test_mem_u1", max_age_hours=24)

    assert stats["pruned_messages"] == 1
    assert stats["extracted_facts"] >= 1
    assert stats["summaries_created"] == 1

    check_conn = get_db()
    check_cur = check_conn.cursor()
    try:
        # Check that recent message is still in database
        check_cur.execute("SELECT id FROM messages WHERE id = 'msg_recent_1'")
        assert check_cur.fetchone() is not None

        # Check that old message was pruned
        check_cur.execute("SELECT id FROM messages WHERE id = 'msg_old_1'")
        assert check_cur.fetchone() is None

        # Check memory facts
        check_cur.execute("SELECT fact FROM user_memory_facts WHERE user_id = 'test_mem_u1'")
        saved_facts = check_cur.fetchall()
        assert len(saved_facts) >= 1
        assert any("Friday next week" in f["fact"] for f in saved_facts)
    finally:
        check_conn.close()

def test_memory_context_injection_in_build_context():
    conn = get_db()
    cursor = conn.cursor()
    now_str = datetime.now(timezone.utc).isoformat()

    try:
        cursor.execute("INSERT INTO conversations (id, user_id, title, created_at, updated_at) VALUES ('conv_x', 'test_mem_u1', 'Conv X', ?, ?)", (now_str, now_str))
        cursor.execute("""
            INSERT INTO user_memory_facts (id, user_id, fact, category, source_date, created_at)
            VALUES ('f_1', 'test_mem_u1', 'User prefers bullet points', 'preference', '2026-11-20', ?)
        """, (now_str,))
        cursor.execute("""
            INSERT INTO conversation_summaries (id, conversation_id, user_id, summary, period_start, period_end, created_at)
            VALUES ('s_1', 'conv_x', 'test_mem_u1', 'Discussed quarterly roadmap goals', ?, ?, ?)
        """, (now_str, now_str, now_str))
        conn.commit()
    finally:
        conn.close()

    ctx = build_context(user_id="test_mem_u1")
    assert "key_facts" in ctx
    assert len(ctx["key_facts"]) >= 1
    assert any("bullet points" in f["fact"] for f in ctx["key_facts"])
    assert "recent_summaries" in ctx
    assert any("roadmap" in s["summary"] for s in ctx["recent_summaries"])

def test_multi_user_memory_isolation():
    conn = get_db()
    cursor = conn.cursor()
    now_str = datetime.now(timezone.utc).isoformat()

    try:
        cursor.execute("INSERT INTO user_memory_facts (id, user_id, fact, category, source_date, created_at) VALUES ('f_u1', 'test_mem_u1', 'Secret data for U1', 'note', '2026-11-20', ?)", (now_str,))
        cursor.execute("INSERT INTO user_memory_facts (id, user_id, fact, category, source_date, created_at) VALUES ('f_u2', 'test_mem_u2', 'Secret data for U2', 'note', '2026-11-20', ?)", (now_str,))
        conn.commit()
    finally:
        conn.close()

    mem_u1 = get_user_memory_context("test_mem_u1")
    mem_u2 = get_user_memory_context("test_mem_u2")

    u1_facts = [f["fact"] for f in mem_u1["key_facts"]]
    u2_facts = [f["fact"] for f in mem_u2["key_facts"]]

    assert "Secret data for U1" in u1_facts
    assert "Secret data for U2" not in u1_facts

    assert "Secret data for U2" in u2_facts
    assert "Secret data for U1" not in u2_facts

def test_memory_api_endpoints():
    client = TestClient(app)
    headers = {"Cookie": "session_id=sess_mem_u1"}

    # 1. Fetch facts
    resp = client.get("/api/agent/memory/facts", headers=headers)
    assert resp.status_code == 200
    data = resp.json()
    assert "key_facts" in data

    # 2. Trigger prune
    resp_prune = client.post("/api/agent/memory/prune", json={"max_age_hours": 24}, headers=headers)
    assert resp_prune.status_code == 200
    assert resp_prune.json()["success"] is True

    # 3. Insert and delete fact
    conn = get_db()
    now_str = datetime.now(timezone.utc).isoformat()
    try:
        conn.execute("INSERT INTO user_memory_facts (id, user_id, fact, source_date, created_at) VALUES ('fact_del', 'test_mem_u1', 'To be deleted', '2026-11-20', ?)", (now_str,))
        conn.commit()
    finally:
        conn.close()

    del_resp = client.delete("/api/agent/memory/facts/fact_del", headers=headers)
    assert del_resp.status_code == 200
    assert del_resp.json()["success"] is True
