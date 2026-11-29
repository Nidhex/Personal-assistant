-- Migration 0003: 24-Hour Memory Reset, Extracted Facts, and Conversation Summaries

CREATE TABLE IF NOT EXISTS user_memory_facts (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    workspace_id TEXT,
    fact TEXT NOT NULL,
    category TEXT DEFAULT 'general',
    source_date TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
);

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
);

CREATE INDEX IF NOT EXISTS idx_user_mem_user_ws ON user_memory_facts(user_id, workspace_id);
CREATE INDEX IF NOT EXISTS idx_conv_summ_user ON conversation_summaries(conversation_id, user_id);
