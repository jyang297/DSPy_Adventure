# DSPy + PostgreSQL: pgvector & tsvector Hybrid Retrieval with Fine-Tuning

This module shows how to store rules in PostgreSQL and use DSPy to retrieve
and fine-tune them using both **semantic search** (pgvector) and **keyword
search** (tsvector).

---

## Architecture

```
User question
     │
     ▼
PostgresHybridRetriever
 ├─ embed(question) ──► pgvector cosine similarity  ─┐
 └─ plainto_tsquery ──► tsvector BM25 rank           ─┤
                                                       ▼
                                              weighted blend (alpha)
                                                       │
                                                 top-k rules
                                                       │
                                                       ▼
                                           RulesRAG.forward()
                                    ┌────────────────────────────┐
                                    │ ChainOfThought(             │
                                    │   RuleBasedAnswer)          │
                                    │  question + rules_context   │
                                    │       → response            │
                                    │       → cited_rules         │
                                    └────────────────────────────┘
```

---

## Files

| File | Purpose |
|------|---------|
| `schema.sql` | PostgreSQL schema: rules table, HNSW index, GIN index, `hybrid_search()` function, feedback table |
| `retriever.py` | `PostgresHybridRetriever` — DSPy-compatible retriever using hybrid search |
| `rag_module.py` | `RulesRAG` — DSPy module that retrieves rules and generates grounded answers |
| `fine_tune.py` | Fine-tuning loop: MIPROv2 prompt optimization + automatic rule rewriting |

---

## Setup

### 1. Install dependencies

```bash
pip install dspy-ai psycopg2-binary pgvector openai
```

### 2. Enable PostgreSQL extensions

```sql
CREATE EXTENSION IF NOT EXISTS vector;  -- pgvector
```

### 3. Create the schema

```bash
psql $DATABASE_URL -f schema.sql
```

### 4. Insert your rules

```sql
INSERT INTO rules (name, content, category) VALUES
  ('refund_policy',  'Customers may return items within 30 days for a full refund.', 'returns'),
  ('late_fee',       'Accounts overdue by more than 10 days incur a 5% late fee.',   'billing'),
  ('data_retention', 'User data is retained for 7 years per regulatory requirement.', 'compliance');
```

### 5. Backfill embeddings

```bash
python fine_tune.py \
  --dsn "postgresql://user:pass@localhost/mydb" \
  --trainset data/trainset.jsonl \
  --backfill \
  --output optimized_rag.pkl
```

---

## Usage

### Basic retrieval + generation

```python
import dspy
from retriever import PostgresHybridRetriever, openai_embedder
from rag_module import RulesRAG

dspy.configure(lm=dspy.LM("openai/gpt-4o-mini"))

retriever = PostgresHybridRetriever(
    dsn="postgresql://user:pass@localhost/mydb",
    embedder=openai_embedder(),
    k=4,
    alpha=0.7,   # 70% semantic, 30% keyword
)
rag = RulesRAG(retriever=retriever, rerank=False)

result = rag(question="Can I return a product after 30 days?")
print(result.response)
print(result.cited_rules)
```

### Load a pre-compiled (fine-tuned) program

```python
from fine_tune import load_optimized_rag

rag = load_optimized_rag("optimized_rag.pkl", retriever)
result = rag(question="What happens if I pay late?")
```

---

## Fine-Tuning

### Trainset format (data/trainset.jsonl)

```jsonl
{"question": "Can I return a product after 30 days?", "answer": "No, the return window is 30 days."}
{"question": "What is the late payment fee?", "answer": "5% if overdue by more than 10 days."}
```

### Run the fine-tune loop

```bash
python fine_tune.py \
  --dsn "postgresql://user:pass@localhost/mydb" \
  --trainset data/trainset.jsonl \
  --output optimized_rag.pkl \
  --alpha 0.7 \
  --k 5 \
  --iterations 2
```

Each iteration:
1. Evaluates every rule against your trainset and writes scores to `rule_feedback`
2. Rewrites rules whose average score is below 0.5 using an LM call
3. Re-embeds the updated rules so future pgvector searches reflect the new text
4. Runs MIPROv2 to optimize the DSPy module's instructions and few-shot examples

---

## Tuning the alpha parameter

`alpha` controls the semantic vs. keyword blend in `hybrid_search()`:

| alpha | Behavior |
|-------|----------|
| `1.0` | Pure semantic (pgvector only) — good for paraphrased queries |
| `0.7` | Default blend — works well for most rule retrieval tasks |
| `0.5` | Equal weight — balanced |
| `0.0` | Pure keyword (tsvector only) — good for exact term matching |

You can treat `alpha` as a DSPy hyperparameter and optimize it:

```python
# Sweep alpha values and pick the best one
for alpha in [0.3, 0.5, 0.7, 0.9]:
    retriever.alpha = alpha
    scores = [exact_match_metric(ex, rag(question=ex.question)) for ex in devset]
    print(f"alpha={alpha}  avg_score={sum(scores)/len(scores):.3f}")
```

---

## How the feedback loop improves retrieval

```
trainset evaluation
       │
       ▼
rule_feedback table  ◄── INSERT per (rule, query, metric)
       │
       ▼  (trigger)
rules.score          ◄── UPDATE avg(metric) per rule
       │
       ▼
fine_tune.py         ──► rewrite_low_scoring_rules()
       │                   └── UPDATE rules SET content = <LM rewrite>
       ▼                   └── UPDATE rules SET embedding = <new vector>
MIPROv2              ──► optimize DSPy module instructions
       │
       ▼
optimized_rag.pkl    ──► deploy to production
```

---

## Key design decisions

- **HNSW index** (not IVFFlat) for pgvector: faster query time, no training step required, better recall at low k values.
- **GENERATED ALWAYS AS** for `search_vec`: the tsvector is automatically maintained by PostgreSQL on every INSERT/UPDATE, so you never need to remember to update it.
- **Two-table design** (`rules` + `rule_feedback`): keeps the hot retrieval path fast while accumulating fine-tune signal separately.
- **DSPy serialization with pickle**: the compiled program stores optimized instructions and few-shot examples that are independent of the database, so you can deploy them to any environment that has access to the same DB.
