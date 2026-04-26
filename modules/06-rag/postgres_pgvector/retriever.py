"""
PostgreSQL Hybrid Retriever for DSPy
=====================================
Implements a DSPy-compatible retriever that queries PostgreSQL using:
  - pgvector  -> semantic / dense search (cosine similarity on embeddings)
  - tsvector  -> keyword / sparse search (BM25-style full-text ranking)

Both signals are blended by the hybrid_search() SQL function defined in
schema.sql.  The retriever is drop-in compatible with dspy.Retrieve so it
can be used inside any dspy.Module.forward() method.

Usage
-----
    retriever = PostgresHybridRetriever(
        dsn="postgresql://user:pass@localhost/mydb",
        embedder=OpenAIEmbedder(),   # or any callable: text -> list[float]
        k=5,
        alpha=0.7,                   # 0=pure keyword, 1=pure semantic
    )

    # Inside a dspy.Module:
    docs = retriever(query="What are the refund policy rules?")
    # docs is a list of dspy.Prediction objects with .long_text attribute
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Callable, Optional

import dspy

# psycopg2 is the standard sync Postgres driver.
# Install:  pip install psycopg2-binary pgvector
try:
    import psycopg2
    import psycopg2.extras
    from pgvector.psycopg2 import register_vector
except ImportError as exc:
    raise ImportError(
        "Install Postgres dependencies:\n"
        "  pip install psycopg2-binary pgvector"
    ) from exc


# ---------------------------------------------------------------------------
# Embedder helpers
# ---------------------------------------------------------------------------

def openai_embedder(model: str = "text-embedding-3-small") -> Callable[[str], list[float]]:
    """Returns a callable that embeds a string with the OpenAI API."""
    try:
        from openai import OpenAI
    except ImportError as exc:
        raise ImportError("pip install openai") from exc

    client = OpenAI()

    def embed(text: str) -> list[float]:
        response = client.embeddings.create(input=[text], model=model)
        return response.data[0].embedding

    return embed


def dspy_embedder() -> Callable[[str], list[float]]:
    """
    Uses dspy.Embedder if available (DSPy >= 2.5).
    Falls back to the configured LM's embedding endpoint.
    """
    embedder = dspy.Embedder("openai/text-embedding-3-small")

    def embed(text: str) -> list[float]:
        return embedder([text])[0].tolist()

    return embed


# ---------------------------------------------------------------------------
# Retriever
# ---------------------------------------------------------------------------

@dataclass
class RetrievedRule:
    """A single rule returned by the retriever."""
    id: int
    name: str
    content: str
    category: Optional[str]
    db_score: float          # score stored in DB (from previous fine-tune runs)
    semantic_score: float
    keyword_score: float

    @property
    def long_text(self) -> str:
        """Formatted string passed to the LM as context."""
        parts = [f"[Rule: {self.name}]"]
        if self.category:
            parts.append(f"(Category: {self.category})")
        parts.append(self.content)
        return " ".join(parts)


class PostgresHybridRetriever(dspy.Retrieve):
    """
    DSPy retriever backed by PostgreSQL hybrid search.

    Parameters
    ----------
    dsn         : PostgreSQL connection string.
    embedder    : Callable that converts a query string to a list[float].
                  Default: uses dspy_embedder() (requires DSPy >= 2.5).
    k           : Number of rules to retrieve.
    alpha       : Blend weight: 1.0 = semantic only, 0.0 = keyword only.
    category    : Optional category filter applied at the SQL level.
    """

    def __init__(
        self,
        dsn: str,
        embedder: Optional[Callable[[str], list[float]]] = None,
        k: int = 5,
        alpha: float = 0.7,
        category: Optional[str] = None,
    ):
        super().__init__(k=k)
        self.dsn = dsn
        self.embedder = embedder or dspy_embedder()
        self.alpha = alpha
        self.category = category
        self._conn: Optional[psycopg2.extensions.connection] = None

    # ------------------------------------------------------------------
    # Connection management
    # ------------------------------------------------------------------

    def _get_conn(self) -> psycopg2.extensions.connection:
        if self._conn is None or self._conn.closed:
            self._conn = psycopg2.connect(self.dsn)
            register_vector(self._conn)
        return self._conn

    def close(self):
        if self._conn and not self._conn.closed:
            self._conn.close()

    # ------------------------------------------------------------------
    # Core retrieval
    # ------------------------------------------------------------------

    def forward(self, query_or_queries: str | list[str], k: Optional[int] = None) -> dspy.Prediction:
        """
        dspy.Retrieve.forward() interface.
        Returns dspy.Prediction(passages=[...]) where each passage is a string.
        """
        queries = [query_or_queries] if isinstance(query_or_queries, str) else query_or_queries
        k = k or self.k

        all_passages: list[str] = []
        all_rules: list[RetrievedRule] = []

        for query in queries:
            rules = self._search(query, k)
            all_rules.extend(rules)
            all_passages.extend(r.long_text for r in rules)

        # DSPy's built-in Retrieve returns a Prediction with a 'passages' key.
        # We attach the raw rules too so modules can access metadata.
        return dspy.Prediction(passages=all_passages, rules=all_rules)

    def _search(self, query: str, k: int) -> list[RetrievedRule]:
        embedding = self.embedder(query)
        conn = self._get_conn()

        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT id, name, content, category, score,
                       semantic_score, keyword_score
                FROM hybrid_search(
                    %s::vector,   -- query_embedding
                    %s,           -- query_text
                    %s,           -- k
                    %s,           -- alpha
                    %s            -- filter_category (NULL = no filter)
                )
                """,
                (embedding, query, k, self.alpha, self.category),
            )
            rows = cur.fetchall()

        return [
            RetrievedRule(
                id=row["id"],
                name=row["name"],
                content=row["content"],
                category=row["category"],
                db_score=row["score"] or 0.0,
                semantic_score=row["semantic_score"] or 0.0,
                keyword_score=row["keyword_score"] or 0.0,
            )
            for row in rows
        ]

    # ------------------------------------------------------------------
    # Embedding management helpers
    # ------------------------------------------------------------------

    def upsert_rule_embedding(self, rule_id: int, text: str) -> None:
        """Compute and store an embedding for an existing rule row."""
        embedding = self.embedder(text)
        conn = self._get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE rules SET embedding = %s WHERE id = %s",
                (embedding, rule_id),
            )
        conn.commit()

    def backfill_embeddings(self) -> int:
        """
        Compute embeddings for all rules that have embedding IS NULL.
        Returns the number of rows updated.
        """
        conn = self._get_conn()
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT id, name, content FROM rules WHERE embedding IS NULL")
            rows = cur.fetchall()

        updated = 0
        for row in rows:
            text = f"{row['name']} {row['content']}"
            self.upsert_rule_embedding(row["id"], text)
            updated += 1

        return updated
