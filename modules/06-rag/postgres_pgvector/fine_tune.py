"""
Fine-Tuning DSPy Rules Stored in PostgreSQL
=============================================
This script shows how to use DSPy's optimizers (MIPROv2, BootstrapFewShot)
to improve a RulesRAG pipeline whose rules live in PostgreSQL.

There are TWO distinct things you might want to fine-tune:

  A) The LM prompts / few-shot examples inside DSPy modules
     -> Use dspy.MIPROv2 or dspy.BootstrapFewShot (standard DSPy workflow)
     -> Save the optimized program to disk, reload it later

  B) The rule CONTENT itself in PostgreSQL
     -> Use the FeedbackWriter to record which rules led to good/bad outputs
     -> Identify low-scoring rules and rewrite their content
     -> Re-embed the updated rules so future searches improve

This file demonstrates both approaches end-to-end.

Run
---
    python fine_tune.py \
        --dsn "postgresql://user:pass@localhost/mydb" \
        --trainset data/trainset.jsonl \
        --output optimized_rag.pkl
"""

from __future__ import annotations

import argparse
import json
import pickle
from pathlib import Path
from typing import Optional

import dspy
from retriever import PostgresHybridRetriever, openai_embedder
from rag_module import RulesRAG, FeedbackWriter


# ---------------------------------------------------------------------------
# 1. Dataset helpers
# ---------------------------------------------------------------------------

def load_trainset(path: str) -> list[dspy.Example]:
    """
    Load a JSONL file where each line is:
        {"question": "...", "answer": "..."}

    The 'answer' field is the gold answer used by the metric function.
    """
    examples = []
    with open(path) as f:
        for line in f:
            obj = json.loads(line)
            examples.append(
                dspy.Example(
                    question=obj["question"],
                    answer=obj.get("answer", ""),
                ).with_inputs("question")
            )
    return examples


# ---------------------------------------------------------------------------
# 2. Metric functions
# ---------------------------------------------------------------------------

def exact_match_metric(example: dspy.Example, prediction: dspy.Prediction, trace=None) -> float:
    """Simple exact-match metric (case-insensitive substring check)."""
    gold = example.answer.lower().strip()
    pred = prediction.response.lower().strip()
    return float(gold in pred or pred in gold)


def llm_judge_metric(example: dspy.Example, prediction: dspy.Prediction, trace=None) -> float:
    """
    Use an LM judge to score the prediction 0-1.
    Requires a second (weaker/cheaper) LM configured as dspy.settings.judge_lm.
    Falls back to exact_match if judge is not configured.
    """
    try:
        judge_lm = dspy.settings.judge_lm
    except AttributeError:
        return exact_match_metric(example, prediction, trace)

    class JudgeSignature(dspy.Signature):
        """
        Rate how well the response answers the question given the gold answer.
        Output a float between 0 (wrong) and 1 (perfect).
        """
        question: str = dspy.InputField()
        gold_answer: str = dspy.InputField()
        predicted_response: str = dspy.InputField()
        score: float = dspy.OutputField(desc="A float in [0, 1].")

    with dspy.context(lm=judge_lm):
        result = dspy.Predict(JudgeSignature)(
            question=example.question,
            gold_answer=example.answer,
            predicted_response=prediction.response,
        )
    try:
        return float(result.score)
    except (ValueError, TypeError):
        return 0.0


# ---------------------------------------------------------------------------
# 3. Approach A — Optimize DSPy prompts / few-shot examples
# ---------------------------------------------------------------------------

def optimize_prompts(
    rag: RulesRAG,
    trainset: list[dspy.Example],
    metric,
    output_path: str,
    num_candidates: int = 8,
) -> RulesRAG:
    """
    Use MIPROv2 to auto-optimize the instructions and few-shot examples
    inside the RulesRAG module.

    MIPROv2 will:
      - Propose candidate instructions for each Signature
      - Propose candidate few-shot demonstrations
      - Search over combinations using Bayesian optimization
      - Return the best-performing compiled program

    After this call, save the compiled program with pickle so you don't
    have to re-run the (expensive) optimization every time.
    """
    optimizer = dspy.MIPROv2(
        metric=metric,
        auto="light",           # "light" | "medium" | "heavy"
        num_candidates=num_candidates,
        verbose=True,
    )

    optimized_rag = optimizer.compile(
        rag,
        trainset=trainset,
        max_bootstrapped_demos=3,
        max_labeled_demos=4,
        requires_permission_to_run=False,
    )

    # Save the optimized program to disk
    with open(output_path, "wb") as f:
        pickle.dump(optimized_rag, f)

    print(f"Optimized program saved to {output_path}")
    return optimized_rag


def load_optimized_rag(path: str, retriever: PostgresHybridRetriever) -> RulesRAG:
    """Load a previously compiled RulesRAG from disk."""
    with open(path, "rb") as f:
        return pickle.load(f)


# ---------------------------------------------------------------------------
# 4. Approach B — Identify and rewrite low-scoring rules in PostgreSQL
# ---------------------------------------------------------------------------

def evaluate_rules(
    rag: RulesRAG,
    trainset: list[dspy.Example],
    metric,
    feedback_writer: FeedbackWriter,
) -> dict[str, float]:
    """
    Run the RAG pipeline over the trainset, collect per-rule scores,
    and write them back to rule_feedback.

    Returns a dict mapping rule_name -> avg_metric.
    """
    from collections import defaultdict

    rule_scores: dict[str, list[float]] = defaultdict(list)

    for example in trainset:
        prediction = rag(question=example.question)
        score = metric(example, prediction)

        # Write feedback for every retrieved rule
        feedback_writer.log(
            rules=prediction.retrieved_rules,
            query_text=example.question,
            metric=score,
        )

        for rule in prediction.retrieved_rules:
            rule_scores[rule.name].append(score)

    return {name: sum(scores) / len(scores) for name, scores in rule_scores.items()}


def rewrite_low_scoring_rules(
    dsn: str,
    rule_scores: dict[str, float],
    threshold: float = 0.5,
    retriever: Optional[PostgresHybridRetriever] = None,
) -> list[str]:
    """
    For every rule whose average score is below `threshold`, use the LM to
    suggest a rewrite, then update the rule content in PostgreSQL and
    re-embed it.

    Returns a list of rule names that were rewritten.
    """
    import psycopg2
    import psycopg2.extras

    low_scoring = [name for name, score in rule_scores.items() if score < threshold]
    if not low_scoring:
        print("No low-scoring rules found.")
        return []

    class RuleRewriter(dspy.Signature):
        """
        The current rule is not helping the AI answer questions correctly.
        Rewrite it to be clearer, more specific, and more useful.
        Keep the same factual intent but improve clarity and coverage.
        """
        rule_name: str = dspy.InputField()
        current_content: str = dspy.InputField()
        rewritten_content: str = dspy.OutputField(
            desc="Improved rule text. Same facts, better phrasing."
        )

    rewriter = dspy.ChainOfThought(RuleRewriter)

    conn = psycopg2.connect(dsn)
    updated = []

    for rule_name in low_scoring:
        # Fetch current content
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT id, content FROM rules WHERE name = %s", (rule_name,))
            row = cur.fetchone()

        if not row:
            continue

        result = rewriter(rule_name=rule_name, current_content=row["content"])
        new_content = result.rewritten_content

        # Update rule content + bump version
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE rules
                SET content = %s, version = version + 1, updated_at = now()
                WHERE id = %s
                """,
                (new_content, row["id"]),
            )
        conn.commit()
        print(f"Rewrote rule '{rule_name}'")

        # Re-embed the updated rule so future searches use new content
        if retriever:
            retriever.upsert_rule_embedding(row["id"], f"{rule_name} {new_content}")

        updated.append(rule_name)

    conn.close()
    return updated


# ---------------------------------------------------------------------------
# 5. Full fine-tune loop (combines A + B)
# ---------------------------------------------------------------------------

def fine_tune_loop(
    dsn: str,
    trainset: list[dspy.Example],
    output_path: str,
    alpha: float = 0.7,
    k: int = 5,
    iterations: int = 2,
) -> RulesRAG:
    """
    Iterative fine-tune loop:
      Iteration 1:
        1. Run evaluation to score all rules (Approach B step 1)
        2. Rewrite low-scoring rules and re-embed them (Approach B step 2)
        3. Optimize DSPy prompts with MIPROv2 (Approach A)
      Iteration 2+:
        Repeat — rules are now updated, prompts from iteration 1 are the
        starting point, so each iteration compounds improvements.
    """
    dspy.configure(lm=dspy.LM("openai/gpt-4o-mini"))  # adjust to your LM

    embedder = openai_embedder()
    retriever = PostgresHybridRetriever(dsn=dsn, embedder=embedder, k=k, alpha=alpha)
    feedback_writer = FeedbackWriter(dsn=dsn)
    rag = RulesRAG(retriever=retriever, k=k, rerank=False)

    for i in range(iterations):
        print(f"\n=== Fine-tune iteration {i + 1}/{iterations} ===")

        # Step 1: Evaluate rules
        rule_scores = evaluate_rules(rag, trainset, exact_match_metric, feedback_writer)
        print("Rule scores:", rule_scores)

        # Step 2: Rewrite low-scoring rules
        rewritten = rewrite_low_scoring_rules(dsn, rule_scores, retriever=retriever)
        if rewritten:
            print(f"Rewrote {len(rewritten)} rule(s): {rewritten}")

        # Step 3: Optimize DSPy prompts
        iter_output = output_path.replace(".pkl", f"_iter{i+1}.pkl")
        rag = optimize_prompts(rag, trainset, exact_match_metric, iter_output)

    return rag


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Fine-tune DSPy RulesRAG with PostgreSQL")
    parser.add_argument("--dsn", required=True, help="PostgreSQL DSN")
    parser.add_argument("--trainset", required=True, help="Path to JSONL trainset")
    parser.add_argument("--output", default="optimized_rag.pkl", help="Output path for compiled program")
    parser.add_argument("--alpha", type=float, default=0.7, help="Semantic vs keyword blend (0-1)")
    parser.add_argument("--k", type=int, default=5, help="Number of rules to retrieve")
    parser.add_argument("--iterations", type=int, default=2, help="Fine-tune iterations")
    parser.add_argument("--backfill", action="store_true", help="Backfill missing embeddings first")
    args = parser.parse_args()

    trainset = load_trainset(args.trainset)
    print(f"Loaded {len(trainset)} training examples.")

    if args.backfill:
        embedder = openai_embedder()
        retriever = PostgresHybridRetriever(dsn=args.dsn, embedder=embedder)
        n = retriever.backfill_embeddings()
        print(f"Backfilled {n} embeddings.")
        retriever.close()

    final_rag = fine_tune_loop(
        dsn=args.dsn,
        trainset=trainset,
        output_path=args.output,
        alpha=args.alpha,
        k=args.k,
        iterations=args.iterations,
    )
    print("\nDone. Load the final program with:")
    print(f"  rag = load_optimized_rag('{args.output}', retriever)")
