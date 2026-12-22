# Getting started

CleanFrame profiles messy tabular data, proposes a cleanup **recipe** (YAML),
executes it with pure pandas, and lets you replay that recipe forever — with
schema-drift alerts when next month's file changes shape.

> **The LLM never touches your data. It only writes the plan.**

## Install

```bash
pip install cleanframe-engine
```

Optional extras:

```bash
pip install "cleanframe-engine[excel]"     # .xlsx / .xlsm
pip install "cleanframe-engine[parquet]"   # .parquet (pyarrow)
pip install "cleanframe-engine[detect]"    # better encoding suggestions (charset-normalizer)
pip install "cleanframe-engine[llm]"       # Anthropic + OpenAI SDKs
pip install "cleanframe-engine[mcp]"       # MCP server for AI agents
pip install "cleanframe-engine[all]"       # everything
```

Requires **Python 3.10+**. The distribution is `cleanframe-engine`; the import
package is `cleanframe` (`import cleanframe as cf`).

## 30-second CLI demo

No clone needed. The sample data ships inside the package:

```bash
cleanframe demo
```

It writes `./cleanframe-demo/`, profiles a messy file, cleans it into a recipe, shows the replay
**stopping** on next month's drifted file, and drafts the patch, printing each step's command.
Or try it in the browser with nothing installed: https://inboxpraveen.github.io/Cleanframe/

Step by step, on the demo files (or on any CSV):

```bash
cleanframe report cleanframe-demo/messy_customers.csv
```

Opens nothing automatically — it prints the path to an HTML report
(`cleanframe-demo/messy_customers.report.html`) plus a quality score. Add `--open` to
open it in a browser, or `-o PATH` to choose the output path. Then clean and save
artifacts:

```bash
cleanframe clean cleanframe-demo/messy_customers.csv \
  --schema cleanframe-demo/customer.schema.yaml \
  --mode auto \
  --out-dir out/
```

`--out-dir` creates the directory and fills in four artifact paths from the input
file's stem:

| File | Contents |
|------|----------|
| `out/messy_customers.recipe.yaml` | The recipe — the durable artifact to review and commit |
| `out/messy_customers.clean.csv` | Cleaned data |
| `out/messy_customers.py` | Standalone pandas script (no CleanFrame dependency) |
| `out/messy_customers.report.html` | HTML diff report |

An explicit `--recipe` / `--out` / `--code` / `--report` overrides the path
`--out-dir` would have chosen. Quarantined rows are **not** among them — see the
next step.

## Keep the rows that failed validation

The demo ends with:

```text
⚠ 1 row(s) quarantined (pass --quarantine FILE to save them).
```

That row is not lost and not in the clean output — it is held aside. Ask for it:

```bash
cleanframe clean cleanframe-demo/messy_customers.csv \
  --schema cleanframe-demo/customer.schema.yaml \
  --mode auto \
  --out-dir out/ \
  --quarantine out/quarantined.csv
```

```text
customer_name,signup_date,amount_inr,city,email,phone,_cf_quarantine_reason
charlie brown,2024-01-01,1200.0,Mumbai,not-an-email,08012345678,email:valid_email
```

The `_cf_quarantine_reason` column names the rule that held the row
(`not-an-email` fails `valid_email`). In Python the same rows are in
`result.quarantine`. This is the default for a failing rule — CleanFrame never
silently drops a row unless you write `on_fail: drop` yourself.

## 30-second Python demo

```python
import cleanframe as cf

result = cf.clean(
    "cleanframe-demo/messy_customers.csv",
    target_schema="cleanframe-demo/customer.schema.yaml",
    mode="review",  # review | auto | strict
)

result.diff.show()                              # cell-level before/after
result.recipe.save("customer.recipe.yaml")      # durable artifact
result.code.save("clean_customers.py")          # plain pandas, no CleanFrame dep
clean_df = result.dataframe                     # 5 rows
quarantine = result.quarantine                  # 1 row that failed validation
```

## Replay next month (no LLM)

```bash
cleanframe apply cleanframe-demo/next_month_customers.csv \
  --recipe customer.recipe.yaml \
  --out clean.csv
```

Add `--quarantine q.csv` here too; without it, `apply` prints the count and drops
the rows from the output. If columns renamed or formats drifted, `apply` stops
with exit code `3` rather than cleaning with a stale recipe:

```bash
cleanframe suggest cleanframe-demo/next_month_customers.csv \
  --recipe customer.recipe.yaml \
  --update
```

A change that needs your decision, such as a new or missing column, stays in the draft as
unresolved until you approve it with `--accept new_column:NAME` ([all options](CLI#suggest)).

Review the changes in `customer.recipe.patched.yaml`. The bundled example resolves
the renamed amount column and the new date format. Replay the reviewed draft:

```bash
cleanframe apply cleanframe-demo/next_month_customers.csv \
  --recipe customer.recipe.patched.yaml \
  --out clean.csv
```

## What "mode" means

| Mode | Confidence gate | Typical use |
|------|-----------------|-------------|
| `review` | ≥ 0.50 | Explore; review the recipe before trusting it |
| `auto` | ≥ 0.65 | Pipelines where proposals are usually safe |
| `strict` | ≥ 0.85 | Fail loud: missing columns, validation, drift |

## Next steps

- [Concepts](Concepts) — recipes, quarantine, drift
- [Production guide](Production-Guide) — large files, CI, safety
- [Recipe specification](Recipe-Specification) — edit recipes by hand
- [LLM planning](LLM-Planning) — optional AI-assisted planning
