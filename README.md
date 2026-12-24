<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/inboxpraveen/Cleanframe/main/docs/assets/Cover-dark.png">
    <img src="https://raw.githubusercontent.com/inboxpraveen/Cleanframe/main/docs/assets/Cover.png" alt="CleanFrame. Messy spreadsheets cleaned by a saved recipe. Replays run in pandas, with no model calls." width="100%">
  </picture>
</p>

<h1 align="center">CleanFrame</h1>

<p align="center">
  <b>Clean recurring data exports with Python and pandas.</b><br/>
  Save the steps as YAML, review the changes and reuse the recipe on the next file.
</p>

<p align="center">
  <a href="https://inboxpraveen.github.io/Cleanframe/"><b>▶ Try it in your browser</b></a> (nothing to install, your file never leaves the tab)
  &nbsp;·&nbsp; <code>pip install cleanframe-engine && cleanframe demo</code>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/inboxpraveen/Cleanframe/main/docs/assets/Hero-dark.png">
    <img src="https://raw.githubusercontent.com/inboxpraveen/Cleanframe/main/docs/assets/Hero.png" width="100%" alt="Real output of cleanframe demo: a messy customers CSV becomes clean data through a reviewable YAML recipe. Changed cells are highlighted, a row with an invalid email is held in quarantine, and next month's renamed column stops the replay."/>
  </picture>
</p>

<p align="center">
  <a href="https://pypi.org/project/cleanframe-engine/"><img src="https://img.shields.io/pypi/v/cleanframe-engine" alt="PyPI"/></a>
  <a href="https://github.com/inboxpraveen/Cleanframe/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-blue" alt="License"/></a>
  <a href="https://github.com/inboxpraveen/Cleanframe/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/inboxpraveen/Cleanframe/ci.yml?branch=main" alt="CI"/></a>
  <img src="https://img.shields.io/badge/python-3.10%2B-blue" alt="Python"/>
  <img src="https://img.shields.io/badge/LLM-optional-success" alt="LLM optional"/>
  <a href="https://github.com/inboxpraveen/Cleanframe/wiki"><img src="https://img.shields.io/badge/docs-wiki-informational" alt="Wiki"/></a>
  <a href="https://inboxpraveen.github.io/Cleanframe/"><img src="https://img.shields.io/badge/playground-in_browser-ff6f00" alt="Playground"/></a>
  <a href="https://github.com/inboxpraveen/Cleanframe/blob/main/docs/decisions.md"><img src="https://img.shields.io/badge/decision_models-Jev--style-8a2be2" alt="Decision models"/></a>
</p>

---

CleanFrame reads CSV, Excel, JSON, Parquet and Feather files, including
compressed `.csv.gz`/`.zip` exports. It can standardize dates,
parse amounts such as `₹1,20,000`, check email addresses and keep failed rows
in a separate file with the reason for each failure. You can review the steps
in a YAML recipe and commit it alongside your import job.

## Use it on the DataFrame you already have

```python
import cleanframe as cf

result = cf.clean(df)                                  # plan once, no API key needed
result.recipe.save("orders.recipe.yaml")               # review it, commit it

df = cf.apply_recipe(next_df, "orders.recipe.yaml").dataframe   # every run after that
```

`df` stays a normal pandas DataFrame. Your object is never modified. The index, row
order, `attrs` and the dtypes of untouched columns come back as they were, so
`source.join(result.dataframe)` still lines up. Column names are tidied
to `snake_case`; pass `options={"rename_columns": False}` to keep them. `result.diff.show()` lists every changed
cell, and `result.code` is the same cleaning as plain pandas if you ever want to stop
using CleanFrame.

## When the source changes

Replay stops before writing when the file no longer matches the recipe, and says what
changed. Accept what is fine and the recipe is patched. No model is called, and your own
edits to the recipe are kept.

```text
$ cleanframe apply march.csv --recipe orders.recipe.yaml
⚠ Schema drift detected in march.csv
  • Column "Discount" is new and unrecognised
$ cleanframe suggest march.csv --recipe orders.recipe.yaml --update --accept new_column:Discount
```

| What changed | What happens |
|---|---|
| A renamed column | One clear match is repointed by `suggest --update`; name the others with `--rename OLD=NEW` |
| A new, missing or entirely blank column, or a new type | Stops. `--accept KIND:COLUMN` repairs the recipe |
| A new date format | Stops. `suggest --update` adds the format |
| `1.200,50` where the recipe expects `1,200.50` | Stops. Never read as a wrong number |
| More blanks than when the recipe was planned | Reported. `--max-null-increase 0.1` turns it into a limit |
| `PUNE.` beside the `Pune` the recipe knows | Reported. `--accept unmapped_spelling` adds it |

## What's new in 0.9.0

A cleaned DataFrame keeps its index and text dtypes. Recipes can be repaired after a
change with `--accept` and `--rename`. This release also fixes values that earlier
versions could get wrong without a warning, such as `$1.5M` read as `1.5` and `₹500/-`
read as `-500`. The [release notes](https://github.com/inboxpraveen/Cleanframe/releases/tag/v0.9.0)
list what to check before upgrading.

## Try it on the bundled customer file

```bash
python -m pip install cleanframe-engine
cleanframe demo
cleanframe apply cleanframe-demo/messy_customers.csv --recipe cleanframe-demo/customer.recipe.yaml --dry-run --max-quarantined 1 --json
```

The demo creates a `cleanframe-demo` directory with the sample data, recipe,
reports and generated pandas code. The preview reads six rows. Five pass and
one has an invalid email. Change the limit to `--max-quarantined 0` to see
the command exit with code 4. The JSON field `violations` shows the limit and
the observed count.

To save both files, keep the limit on the write command.

```bash
cleanframe apply cleanframe-demo/messy_customers.csv --recipe cleanframe-demo/customer.recipe.yaml --out clean.csv --quarantine held.csv --max-quarantined 1
```

## Python example

```python
import cleanframe as cf

result = cf.apply_recipe(
    "cleanframe-demo/messy_customers.csv",
    "cleanframe-demo/customer.recipe.yaml",
    gate=cf.QualityGate(min_rows_out=5, max_quarantined=1, max_parse_losses=0),
)
print(result.replay_counts())
result.diff.show()
```

To create a recipe for a different file, run `cleanframe clean vendor.csv --out-dir review`.
Inspect the generated YAML and HTML report before scheduling the import.
In particular, check that similar category names refer to the same thing
and that each input column maps to the right field. Use `--text` to keep
identifiers such as `000123` intact.

A schema change stops replay with exit code 3. To try this, use
`cleanframe-demo/next_month_customers.csv` with the original recipe.
The demo also writes a proposed update to `customer.recipe.patched.yaml`.

## Documentation

| | |
|--|--|
| **[Wiki (full docs)](https://github.com/inboxpraveen/Cleanframe/wiki)** | Getting started, API, recipe/schema specs, production guide |
| **[docs/](https://github.com/inboxpraveen/Cleanframe/tree/main/docs)** | Same guides in-repo |
| **[CONTRIBUTING.md](https://github.com/inboxpraveen/Cleanframe/blob/main/CONTRIBUTING.md)** | Invariants + how to add detectors/ops |
| **[SECURITY.md](https://github.com/inboxpraveen/Cleanframe/blob/main/SECURITY.md)** | Vulnerability reporting |
| **[CHANGELOG.md](https://github.com/inboxpraveen/Cleanframe/blob/main/CHANGELOG.md)** | Release notes |

## Optional decision models

CleanFrame uses local rules by default. For ambiguous values, a decision
model can propose whether to merge two labels, treat a token as missing,
or map a column to a schema field. For example, `BLR` could mean a city
or an airport code. The right choice depends on your file.

```bash
cleanframe clean vendor.csv --decide typesafe/jev-latest --llm-exposure sample
```

- **New model proposals need p ≥ 0.9 by default** (`decision_threshold`). Lower-confidence aliases,
  null conversions and schema matches stay suggestions. A model can also veto a typo merge.
  Existing rules can still merge look-alike labels in review or auto mode. Inspect these mappings
  before committing the recipe.
- **Asked once, at planning time.** Accepted answers become ordinary recipe ops (`normalize_values`,
  `to_na`, `rename_to`), and every answer is logged in `recipe.meta.decisions`. Replay makes zero AI calls.
- **Privacy follows `llm_exposure`.** Category values are sent only under `sample`, and only for columns
  whose values repeat. Dates and numbers are never asked: they stay with the deterministic parsers.
- Backends: `typesafe/…`, `openrouter/typesafe/…`, Liquid AI's `openrouter/liquid/d1-ultra`,
  self-hosted `systemone/…`, offline `rules`, or any `--llm` spec. No SDK is needed.

[CleanBench](https://github.com/inboxpraveen/Cleanframe/blob/main/bench/README.md)
measures how often a proposed edit is correct. A single decision can change
many cells. On the public scenarios, the rules alone fixed 68 cells and
changed 16 incorrectly. Review new mappings before replay.

| On CleanBench (60 scenarios, 436 fixable cells) | Accuracy | Safe-apply precision | Cells fixed / corrupted |
|---|---|---|---|
| `openrouter/z-ai/glm-5.3-flash` | 98.1% | 100.0% | 375 / 0 |
| `openrouter/minimax/minimax-m3.1-flash` | 97.0% | 100.0% | 386 / 0 |
| `openrouter/liquid/d1-ultra` (decision model, 486 ms) | 97.1% | 100.0% | 292 / 6 |
| CleanFrame's rules alone | 54.6% | 87.5% | 68 / 16 |

All eight systems, with latency and cost (measured with CleanFrame 0.8.0): [bench/LEADERBOARD.md](https://github.com/inboxpraveen/Cleanframe/blob/main/bench/LEADERBOARD.md).

## What a model can see

The default rules and all recipe replays run locally without an API key.
If you enable a model, the default `metadata` setting shares column names,
types, statistics and value patterns. Use `llm_exposure="sample"` only
when you can share sample values with the provider.

The [installation guide](https://github.com/inboxpraveen/Cleanframe/blob/main/docs/installation.md)
lists provider settings and environment variables. `max_tokens_budget`
checks estimated usage before each call and reported usage afterward.
A provider may bill a call that exceeds the estimate.

## What it cleans

| Problem | Example |
|---|---|
| Invisible characters | zero-width spaces, BOMs, non-breaking spaces and decomposed accents (`café` typed two ways) → one normalised form |
| Column names | `Cust Name`, `customer_name`, `CustomerName` → `customer_name` |
| Date formats | `12/01/24`, `1 Jan 2024`, `2024-01-01` → ISO dates |
| Currency & numbers | `₹1,20,000`, `$1,200`, `-$5`, `(1,200)`, `1.234,56`, `1 234,56`, `₹500/-`, `1200 INR` → typed floats (+ a currency column); a value whose grouping is invalid or ambiguous becomes a *counted, warned* null, never a guess. `$1.5M` and `5 lakh` are left as text and reported |
| Category variants | `Bengaluru` / `bengaluru ` / `BENGALURU` and typos (`Banglore`, one edit away) → one canonical value; look-alikes such as `Austria`/`Australia` stay apart; abbreviations such as `BLR` need a seed map or a [decision model](https://github.com/inboxpraveen/Cleanframe/blob/main/docs/decisions.md) |
| Emails & phones | validation, normalization, `00`/`+` international prefixes, optional default country code |
| Duplicates | exact duplicates are dropped (tracked in the diff); fuzzy near-duplicates and key collisions are *reported* with keep/drop proposals for you to act on |
| Missing values | detected and explained; strategies proposed, never silently applied |
| Units | `5kg`, `5000 g`, `5 KG` → normalized |
| Schema mapping | messy file → your target schema, with confidence scores |
| Outliers | flagged for review with supporting values |

## Running scheduled imports

- Replay row-independent recipes with `--chunksize 100000` for large CSV, Parquet,
  Feather or JSON Lines files. Plan on a sample first with `clean --sample-rows N`.
  A quality gate checks the entire file, including the last chunk.
- For an Excel workbook, each processed sheet must pass its own checks.
  Keep the original workbook if you need its formatting or formulas.
- The diff stores up to 100,000 cell examples by default. Column totals
  include every change. A later fill cannot hide a parse failure.
- `--json` writes one summary to stdout. Exit code 3 means schema drift
  stopped replay. Exit code 4 means a validation or batch limit failed.
- Keep the input and use a separate output directory for each run. Each
  file is replaced independently. Standalone pandas exports omit the runtime
  gate and drift checks.

See the [production guide](https://github.com/inboxpraveen/Cleanframe/wiki/Production-Guide)
for limits, workbook behavior and error handling.

## Data CI on GitHub

Fail a pull request when a data file drifts from its committed recipe:

```yaml
- uses: actions/checkout@v7
- uses: inboxpraveen/Cleanframe/action@v0.9.0
  with:
    files: data/incoming/*.csv
    recipe: recipes/customer.recipe.yaml
    max-quarantined: "0"
```

The Action reports the result for each file. Omit `out-dir` for a dry run.
The [Action guide](https://github.com/inboxpraveen/Cleanframe/blob/main/docs/github-action.md)
lists the available inputs and outputs.

## Agent integrations

The MCP server lets an agent profile a file, suggest a recipe and check
for drift. Save the recipe in the repository so another person can review it.

```bash
npx skills add inboxpraveen/Cleanframe          # Install the recipe skill
pip install "cleanframe-engine[mcp]"            # MCP server: profile, suggest, apply, drift, explain, export
claude mcp add cleanframe -- cleanframe-mcp
```

See the [MCP setup guide](https://github.com/inboxpraveen/Cleanframe/blob/main/docs/agents.md) for client configuration.
Tools: `profile_data`, `suggest_recipe`, `apply_recipe`, `check_drift`, `explain_recipe`, `list_capabilities`,
`export_code`. There is no LLM inside the server, the input file is never overwritten, and drift stops the replay.

<!-- mcp-name: io.github.inboxpraveen/cleanframe -->

## Example recipe

```yaml
# customer.recipe.yaml
version: 1
# source_fingerprint: {...}   ← stamped automatically; drives drift detection
columns:
  "Customer Name":
    rename_to: customer_name
    ops: [strip_whitespace, title_case]
  "Signup Date":
    rename_to: signup_date
    parse_date: {dayfirst: true, allowed: ["%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d"]}
  "Amount":
    rename_to: amount_inr
    currency: INR
    ops: [parse_number]
  "City":
    rename_to: city
    normalize_values: {Bengaluru: Bangalore, BLR: Bangalore, Bombay: Mumbai}
  "Email":
    rename_to: email
    ops: [strip_whitespace, normalize_email]
validate:
  - {column: email, check: valid_email, on_fail: quarantine}
  - {column: amount_inr, check: ">= 0", on_fail: quarantine}
```

A worked example ships in [`examples/`](https://github.com/inboxpraveen/Cleanframe/tree/main/examples) (`messy_customers.csv`,
`customer.schema.yaml`, `customer.recipe.yaml`).

You can review the recipe in a pull request, replay it in a scheduled job
or use `result.code` to export the transforms as plain pandas.

## Architecture

```
CSV / Excel / DataFrame
   │
   ▼
Profiler ─→ Issue Detectors ─→ [Decisions] ─→ Planner ──────────→ Recipe (YAML)
             (deterministic)    (optional:      (rules, or            │
                                 typed Qs to     LLM-assisted)        ▼
                                 Jev / an LLM,                Executor (pure pandas)
                                 gated p ≥ 0.9)
                                                      │
                                                      ▼
                                        Validator · Cell-diff · HTML report
```

You can register a custom operation and detector in Python.

```python
@cf.register_op("normalize_iban", streamable=True,
                codegen=lambda p, col: [f"df[{col!r}] = df[{col!r}].str.replace(' ', '').str.upper()"])
def normalize_iban(series: pd.Series) -> pd.Series:
    return series.str.replace(" ", "").str.upper()

@cf.detector("iban")
def detect_iban(series: pd.Series) -> cf.Issues: ...   # propose cf.Op("normalize_iban")
```

Package it under the `cleanframe.plugins` entry-point group and `cleanframe apply` in CI
finds it. See the [plugin guide](https://github.com/inboxpraveen/Cleanframe/wiki/Plugins).

## Install

```bash
pip install cleanframe-engine
pip install "cleanframe-engine[excel]"      # Excel
pip install "cleanframe-engine[parquet]"    # Parquet and Feather
pip install "cleanframe-engine[llm]"        # Anthropic + OpenAI SDKs
pip install "cleanframe-engine[mcp]"        # MCP server for AI agents
pip install "cleanframe-engine[all]"
# decision models (decide=) need no extra: the System One protocol uses the standard library

# straight from git
pip install "cleanframe-engine @ git+https://github.com/inboxpraveen/Cleanframe"
```

Python 3.10+. The distribution is [`cleanframe-engine`](https://pypi.org/project/cleanframe-engine/). The import package is
`cleanframe` (`import cleanframe as cf`), and the CLI is `cleanframe` (or
`python -m cleanframe`).

## Contributing

The [contributor guide](https://github.com/inboxpraveen/Cleanframe/blob/main/CONTRIBUTING.md)
covers detectors, operations and tests. If you report a parsing issue, include a
small example with invented values and the output you expected.

## Sponsoring

CleanFrame is free under the Apache 2.0 license.
[Sponsorship](https://github.com/sponsors/inboxpraveen) funds new detectors,
benchmark runs and fixes for data import problems.

| Tier | What you get |
|---|---|
| **$5/mo** | Your name in the sponsors list |
| **$25/mo** | Your name and a link in this README. Issues you open are looked at first |
| **$100/mo** for patches on demand | I build the recipe for one recurring file (a vendor export, a settlement report, a CRM dump). You own it and run it. When the format changes, I patch it within 3 business days |
| **$150/mo** for company sponsorship | A short section near the top of this README with your logo, a link and two or three lines you write, plus a mention in the release notes |
| **$200/mo** for a monthly run | Patch on demand, plus I run the recipe on each new file and send the cleaned output with a cell-level diff, and one custom detector per quarter. Your data stays on my machine, is never shared or used for training, and is deleted after 30 days |
| **$250** for a one-time recipe build | Send one file. You get a schema and a complete recipe committed to your repo, the cleaned output with a report and a diff of every changed cell, a 30-minute handover call, and 30 days of support |

The [Sponsors page](https://github.com/sponsors/inboxpraveen) has the current tiers and terms.

There is a longer write-up of this project on [my portfolio](https://inboxpraveen.github.io/projects/project-14.html).
