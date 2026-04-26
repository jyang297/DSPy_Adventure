"""
DSPy RAG Module Using PostgreSQL Rules
========================================
Combines the PostgresHybridRetriever with a DSPy ChainOfThought module so
that retrieved rules automatically become LM context.

The module is also fine-tune-ready: every forward pass can optionally log
metric feedback back to the rule_feedback table (see schema.sql), which the
optimizer reads in fine_tune.py.

Quick example
-------------
    import dspy
    from rag_module import RulesRAG
    from retriever import PostgresHybridRetriever

    dspy.configure(lm=dspy.LM("openai/gpt-4o-mini"))

    retriever = PostgresHybridRetriever(
        dsn="postgresql://user:pass@localhost/mydb",
        k=4,
        alpha=0.7,
    )
    rag = RulesRAG(retriever=retriever)

    answer = rag(question="Can I return a product after 30 days?")
    print(answer.response)
    print(answer.cited_rules)   # list of rule names used
"""

from __future__ import annotations

from typing import Optional

import dspy
from retriever import PostgresHybridRetriever, RetrievedRule


# ---------------------------------------------------------------------------
# Signatures
# ---------------------------------------------------------------------------

class RuleBasedAnswer(dspy.Signature):
    """
    Answer the user's question strictly based on the provided rules.
    If the rules do not cover the question, say so clearly.
    Cite which rule(s) you relied on by their [Rule: name] identifier.
    """

    question: str = dspy.InputField(desc="The user's question.")
    rules_context: str = dspy.InputField(
        desc="Newline-separated retrieved rules formatted as [Rule: name] content."
    )
    response: str = dspy.OutputField(
        desc="A clear, concise answer grounded in the provided rules."
    )
    cited_rules: str = dspy.OutputField(
        desc="Comma-separated list of rule names cited (e.g. 'refund_policy, late_fee')."
    )


class RuleRanker(dspy.Signature):
    """
    Given a question and a set of candidate rules, select the most relevant
    rule names and explain why each is relevant.  Output rules in order of
    relevance, most relevant first.
    """

    question: str = dspy.InputField(desc="The user's question.")
    candidate_rules: str = dspy.InputField(
        desc="Newline-separated rules formatted as [Rule: name] content."
    )
    ranked_rule_names: str = dspy.OutputField(
        desc="Comma-separated rule names ordered by relevance."
    )
    reasoning: str = dspy.OutputField(
        desc="Brief explanation of why each rule was ranked this way."
    )


# ---------------------------------------------------------------------------
# Main RAG module
# ---------------------------------------------------------------------------

class RulesRAG(dspy.Module):
    """
    Production-style RAG module that:
      1. Retrieves relevant rules from PostgreSQL (hybrid pgvector + tsvector).
      2. Optionally re-ranks them with an LM call.
      3. Generates a grounded answer citing specific rules.

    Parameters
    ----------
    retriever : PostgresHybridRetriever  (or any dspy.Retrieve subclass)
    k         : Number of rules to retrieve (overrides retriever default).
    rerank    : If True, add an LM re-ranking step before answering.
    """

    def __init__(
        self,
        retriever: PostgresHybridRetriever,
        k: int = 5,
        rerank: bool = False,
    ):
        super().__init__()
        self.retriever = retriever
        self.k = k
        self.rerank = rerank

        self.answer = dspy.ChainOfThought(RuleBasedAnswer)

        if rerank:
            self.ranker = dspy.ChainOfThought(RuleRanker)

    def forward(self, question: str) -> dspy.Prediction:
        # --- Stage 1: Retrieve ---
        retrieval = self.retriever(question, k=self.k)
        rules: list[RetrievedRule] = retrieval.rules
        passages: list[str] = retrieval.passages

        # --- Stage 2: Optional re-rank ---
        if self.rerank and rules:
            context_for_ranker = "\n".join(passages)
            ranked = self.ranker(question=question, candidate_rules=context_for_ranker)
            # Re-order passages to match LM-ranked order
            ranked_names = [n.strip() for n in ranked.ranked_rule_names.split(",")]
            name_to_passage = {r.name: r.long_text for r in rules}
            passages = [
                name_to_passage[n] for n in ranked_names if n in name_to_passage
            ] or passages  # fallback to original if parsing fails

        # --- Stage 3: Generate answer ---
        rules_context = "\n".join(passages)
        prediction = self.answer(question=question, rules_context=rules_context)

        return dspy.Prediction(
            response=prediction.response,
            cited_rules=prediction.cited_rules,
            retrieved_rules=rules,
            rules_context=rules_context,
        )


# ---------------------------------------------------------------------------
# Feedback writer  (used by the fine-tune loop)
# ---------------------------------------------------------------------------

class FeedbackWriter:
    """
    Writes per-query metric scores back to the rule_feedback table so the
    optimizer can correlate which rules correlate with good / bad outputs.
    """

    def __init__(self, dsn: str):
        try:
            import psycopg2
        except ImportError as exc:
            raise ImportError("pip install psycopg2-binary") from exc
        self.dsn = dsn

    def log(
        self,
        rules: list[RetrievedRule],
        query_text: str,
        metric: float,
        notes: str = "",
    ) -> None:
        import psycopg2  # noqa: F811

        conn = psycopg2.connect(self.dsn)
        with conn.cursor() as cur:
            for rule in rules:
                cur.execute(
                    """
                    INSERT INTO rule_feedback (rule_id, query_text, metric, notes)
                    VALUES (%s, %s, %s, %s)
                    """,
                    (rule.id, query_text, metric, notes),
                )
        conn.commit()
        conn.close()
