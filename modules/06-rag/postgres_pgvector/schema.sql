-- =============================================================================
-- DSPy + PostgreSQL: Rules Table with pgvector + tsvector
-- =============================================================================
-- Install extensions first:
--   CREATE EXTENSION IF NOT EXISTS vector;   -- pgvector
--   CREATE EXTENSION IF NOT EXISTS pg_trgm;  -- optional: fuzzy matching

-- -----------------------------------------------------------------------------
-- 1. RULES TABLE
--    Each row is one "rule" your LM pipeline can retrieve.
--    embedding  -> pgvector column for semantic (dense) search
--    search_vec -> tsvector column for keyword (sparse) search
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS rules (
    id          SERIAL PRIMARY KEY,
    name        TEXT        NOT NULL UNIQUE,          -- human-readable identifier
    content     TEXT        NOT NULL,                 -- the rule text fed to the LM
    category    TEXT,                                 -- optional grouping tag
    embedding   VECTOR(1536),                         -- OpenAI ada-002 / text-embedding-3-small
    search_vec  TSVECTOR    GENERATED ALWAYS AS (
                    to_tsvector('english', coalesce(name,'') || ' ' || coalesce(content,''))
                ) STORED,                             -- auto-maintained full-text index
    score       FLOAT       DEFAULT 0.0,              -- DSPy optimizer writes back here
    version     INT         DEFAULT 1,                -- bump on each fine-tune cycle
    created_at  TIMESTAMPTZ DEFAULT now(),
    updated_at  TIMESTAMPTZ DEFAULT now()
);

-- -----------------------------------------------------------------------------
-- 2. INDEXES
-- -----------------------------------------------------------------------------
-- Semantic search: HNSW index (fast ANN, needs pgvector >= 0.5)
CREATE INDEX IF NOT EXISTS rules_embedding_hnsw
    ON rules USING hnsw (embedding vector_cosine_ops)
    WITH (m = 16, ef_construction = 64);

-- Keyword search: GIN index on the generated tsvector
CREATE INDEX IF NOT EXISTS rules_search_vec_gin
    ON rules USING gin (search_vec);

-- Category filter (used together with both search types)
CREATE INDEX IF NOT EXISTS rules_category_idx ON rules (category);

-- -----------------------------------------------------------------------------
-- 3. HELPER FUNCTION: hybrid_search
--    Combines pgvector cosine similarity with tsvector BM25-style rank.
--    Returns top-k rules ranked by a weighted blend.
--
--    Parameters
--    ----------
--    query_embedding : VECTOR  - dense vector of the user query
--    query_text      : TEXT    - raw text of the user query
--    k               : INT     - number of results to return
--    alpha           : FLOAT   - weight for semantic score (1-alpha -> keyword)
--    filter_category : TEXT    - optional category filter (NULL = no filter)
-- -----------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION hybrid_search(
    query_embedding  VECTOR,
    query_text       TEXT,
    k                INT     DEFAULT 5,
    alpha            FLOAT   DEFAULT 0.7,
    filter_category  TEXT    DEFAULT NULL
)
RETURNS TABLE (
    id          INT,
    name        TEXT,
    content     TEXT,
    category    TEXT,
    score       FLOAT,
    semantic_score FLOAT,
    keyword_score  FLOAT
)
LANGUAGE sql STABLE AS $$
    SELECT
        r.id,
        r.name,
        r.content,
        r.category,
        r.score,
        -- cosine similarity: 1 = identical, 0 = orthogonal
        (1 - (r.embedding <=> query_embedding))::FLOAT              AS semantic_score,
        ts_rank_cd(r.search_vec, plainto_tsquery('english', query_text))::FLOAT AS keyword_score
    FROM rules r
    WHERE
        (filter_category IS NULL OR r.category = filter_category)
        AND r.embedding IS NOT NULL
    ORDER BY
        -- weighted blend: alpha * semantic + (1-alpha) * keyword
        alpha * (1 - (r.embedding <=> query_embedding))
        + (1 - alpha) * ts_rank_cd(r.search_vec, plainto_tsquery('english', query_text))
        DESC
    LIMIT k;
$$;

-- -----------------------------------------------------------------------------
-- 4. FINE-TUNE FEEDBACK TABLE
--    DSPy optimizer writes metric scores here after each evaluation.
--    The update_rule_score() trigger refreshes rules.score automatically.
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS rule_feedback (
    id          SERIAL PRIMARY KEY,
    rule_id     INT         REFERENCES rules(id) ON DELETE CASCADE,
    query_text  TEXT,
    metric      FLOAT,                              -- e.g. exact_match, F1
    notes       TEXT,
    created_at  TIMESTAMPTZ DEFAULT now()
);

CREATE OR REPLACE FUNCTION update_rule_score()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    UPDATE rules
    SET score      = (SELECT AVG(metric) FROM rule_feedback WHERE rule_id = NEW.rule_id),
        updated_at = now()
    WHERE id = NEW.rule_id;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE TRIGGER trg_update_rule_score
    AFTER INSERT ON rule_feedback
    FOR EACH ROW EXECUTE FUNCTION update_rule_score();
