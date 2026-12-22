# CLI reference

Entry point: `cleanframe` (console script from `cleanframe.cli:main`). `python -m cleanframe ...` is an equivalent alias for every invocation below.

```bash
cleanframe --help
cleanframe --version
cleanframe <subcommand> --help
```

## Global flags

Accepted by every subcommand:

| Flag | Meaning |
|------|---------|
| `--verbose`, `-v` | Print the run log: skipped columns, quarantine reasons, values an op could not parse (emitted by `clean` and `apply`), and turn on the library's `logging` output at INFO |
| `--json` | Print **one** machine-readable JSON summary on stdout; every human-readable line moves to stderr (see [`--json`](#--json-run-summary)) |
| `--plugin MODULE` | Import `MODULE` first so its custom ops/detectors are available (repeatable) |
| `--no-plugins` | Do not auto-load installed `cleanframe.plugins` entry points or `CLEANFRAME_PLUGINS`, also when a recipe names an unknown op |
| `--debug` | Print a traceback on an internal error instead of a one-line message; the `CLEANFRAME_DEBUG=1` environment variable does the same |
| `--help`, `-h` | Show usage |

`cleanframe --version` prints the installed version.

## Read flags

Accepted by `report`, `clean`, `infer-schema`:

| Flag | Meaning |
|------|---------|
| `--sep SEP` | Field delimiter, overriding auto-detection |
| `--encoding ENC` | File encoding, overriding auto-detection |
| `--text` | Read every field verbatim: keeps leading zeros, literal `NA`/`None` text, and `1e5` exact |
| `--no-correct` | Disable read-time encoding/delimiter auto-detection |

`apply` accepts `--sep`, `--encoding` and `--text`; there they override the recipe's `read:` section. `apply` has no `--no-correct`.

## Selection flags

Accepted by `report`, `clean`, `apply`, `suggest`, `infer-schema`:

| Flag | Meaning |
|------|---------|
| `--sheet NAME` | Excel sheet by name; `#N` selects the 0-based positional index (e.g. `--sheet '#0'`). A bare number is a sheet *name*, not an index |
| `--columns A,B,C` | Read a subset of columns (filter; keeps file order) |
| `--nrows N` | Read only the first N data rows |
| `--skiprows N` | Skip the first N data rows; `N,M,...` (any comma, e.g. `81,`) skips those 1-based data rows instead. The header row is always kept |
| `--header-row N` | The 0-based line the header is on, when title rows sit above it (recorded in the recipe `read:` section) |

`--skiprows` and `--nrows` count *data rows* for CSV, Excel, Parquet and JSON. A negative value is a usage error. Under `--skiprows`/`--nrows` the diff's `row_id` is relative to the loaded slice.

## `demo`

A guided run on sample data that ships inside the package, so it works right after
`pip install cleanframe-engine`, with no clone and no API key. It copies three files into
`--out-dir`, then profiles the messy file, cleans it into a recipe, replays the recipe on next
month's file (which has drifted, so the replay **stops**), and drafts the patch that makes it
replay cleanly. Every step prints the equivalent command.

```bash
cleanframe demo                      # writes ./cleanframe-demo/
cleanframe demo --out-dir /tmp/cf --open
```

| Flag | Meaning |
|------|---------|
| `--out-dir DIR` | Where to write the sample files and outputs (default `./cleanframe-demo`) |
| `--overwrite` | Replace the files of an earlier demo run (refused otherwise) |
| `--open` | Open the profiling report in a browser |

## `mcp`

Serve CleanFrame's agent tools over the Model Context Protocol on stdio, for Claude Code,
Claude Desktop, Cursor, VS Code, Codex and other MCP clients. Needs the extra:
`pip install "cleanframe-engine[mcp]"`. Equivalent to the `cleanframe-mcp` script; `--plugin` and
`--no-plugins` work as for every command. `--json` is refused, because stdout is the protocol
channel. See [AI agents](AI-Agents).

```bash
claude mcp add cleanframe -- cleanframe mcp
```

## `report`

Profile a file and write an HTML report (no transforms applied).

```bash
cleanframe report examples/messy_customers.csv
cleanframe report data.csv --schema examples/customer.schema.yaml -o report.html
```

| Flag | Meaning |
|------|---------|
| `--out PATH`, `-o` | Output `.html` (default: `<file>.report.html`) |
| `--schema PATH` | Target schema YAML (adds mapping diagnostics) |
| `--open` | Open the report in a browser |

Also takes the read and selection flags.

## `clean`

Full pipeline: profile → detect → plan → execute → save artifacts.

```bash
cleanframe clean examples/messy_customers.csv \
  --schema examples/customer.schema.yaml \
  --mode auto \
  --out-dir out/
```

| Flag | Meaning |
|------|---------|
| `--recipe PATH` | Recipe output (default: `<file>.recipe.yaml`) |
| `--out PATH`, `-o` | Cleaned data output (csv/tsv/xlsx/parquet/feather/json/jsonl; CSV and JSON may end in .gz/.bz2/.xz/.zst/.zip) |
| `--sample-rows N` | Plan on the first N data rows; the recipe keeps no row limit (see [Streaming mode](#streaming-mode)) |
| `--out-dir DIR` | Write recipe, cleaned data, code and report into `DIR` |
| `--code PATH` | Export standalone pandas to this `.py` |
| `--report PATH` | Write an HTML diff report here |
| `--quarantine PATH` | Write quarantined rows to this file |
| `--schema PATH` | Target schema YAML |
| `--llm provider/model` | LLM planner, e.g. `anthropic/claude-sonnet-4-6`, `openrouter/anthropic/claude-sonnet-4`, `groq/llama-3.3-70b-versatile` |
| `--max-tokens N` | Token cap for all `--llm` and `--decide` calls of the run |
| `--llm-exposure none\|metadata\|sample` | What the LLM may see (default: `metadata`, which excludes raw cells) |
| `--no-llm-fallback` | Fail instead of degrading to the rules planner when an LLM or decision call fails |
| `--decide SPEC` | Decision backend for the judgment calls rules leave open: `typesafe/jev-latest`, `openrouter/typesafe/jev-1.14`, `openrouter/liquid/d1-ultra`, `systemone/MODEL`, `rules`, or any `--llm` spec (see [Decision models](Decision-Models)). Category questions need `--llm-exposure sample` |
| `--decision-threshold P` | Probability a decision needs before it changes data (default `0.9`; the mode's threshold applies if higher) |
| `--max-decisions N` | Most questions to ask the decision backend (default `200`) |
| `--mode review\|auto\|strict` | Confidence / failure policy (see [Modes](#modes)) |
| `--overwrite` | Allow writing output over the input file (loses the original) |

Also takes the read and selection flags.

The recipe is always written; cleaned data, code, report and quarantine only when their flag is given. Re-running over unchanged input regenerates the same recipe bytes and is fine, but if the file at the recipe path **differs** from the recipe just planned (you hand-edited it, or it is from an older version) `clean` refuses and asks for `--overwrite` (or a different `--recipe`), so an edit is never lost silently. An explicit `--recipe`/`--out`/`--code`/`--report` overrides the path `--out-dir` would have chosen.

A multi-sheet `.xlsx` auto-routes to workbook mode: `cleanframe clean file.xlsx` cleans every sheet; `cleanframe apply file.xlsx --recipe wb.yaml` replays a workbook recipe across sheets.

## `apply`

Replay a saved recipe (deterministic, no LLM).

```bash
cleanframe apply new.csv --recipe customer.recipe.yaml --out clean.csv
cleanframe apply new.csv --recipe customer.recipe.yaml --force   # ignore drift (dangerous)
```

| Flag | Meaning |
|------|---------|
| `--recipe PATH` | Required recipe YAML to replay |
| `--out PATH`, `-o` | Cleaned data output (default: `<file>.clean.csv`, or `.clean.xlsx` for a workbook recipe) |
| `--report PATH` | Write an HTML diff report here |
| `--quarantine PATH` | Write quarantined rows to this file |
| `--mode review\|auto\|strict` | Execution mode (see [Modes](#modes)) |
| `--no-drift-check` | Skip the schema-drift check |
| `--force` | Apply even when schema drift is detected (`on_drift=ignore`); `--mode strict` stops regardless |
| `--overwrite` | Allow writing output over the input file (loses the original) |
| `--chunksize N` | Stream the file in chunks of N rows (out-of-core; row-independent recipes only). Reads CSV/TSV, Parquet, Feather and JSON Lines, plain or compressed; writes the format of `--out`. N must be 1 or more |
| `--dry-run` | Run the full replay and checks without writing files. Incompatible with `--out`, `--report`, `--quarantine` and `--overwrite` |
| `--min-rows-out N` | Require at least N cleaned rows |
| `--max-quarantined N` | Allow at most N distinct quarantined rows |
| `--max-quarantine-rate F` | Allow at most fraction F of input rows in quarantine (0 to 1) |
| `--max-parse-losses N` | Allow at most N source cells lost during transforms, including later fills |
| `--max-null-increase F` | Allow the blank share of any column to rise by at most F (0 to 1) above the share recorded in the recipe |

Also takes the selection flags plus `--sep`, `--encoding`, `--text`.

[Batch limits](Production-Guide#check-a-batch-before-publishing) are optional. They apply
to the full file across chunks or to each processed workbook sheet. A breach
returns exit `4` before publishing the output. `--force` only affects drift.

## `suggest`

Detect drift and optionally write a patched recipe.

```bash
cleanframe suggest new.csv --recipe customer.recipe.yaml
cleanframe suggest new.csv --recipe customer.recipe.yaml --update -o patched.recipe.yaml
cleanframe suggest new.csv --recipe customer.recipe.yaml --update --accept new_column:Tax --rename Qty=Units
```

| Flag | Meaning |
|------|---------|
| `--recipe PATH` | Required recipe YAML to check |
| `--update` | Write a patched recipe |
| `--out PATH`, `-o` | Where to write the patched recipe (default: `<recipe>.patched.yaml`) |
| `--in-place` | With `--update`, overwrite the recipe file |
| `--accept KIND[:COLUMN]` | With `--update`, approve a finding and repair the recipe for it. Repeatable. Kinds: `new_column`, `missing_column`, `dtype_change`, `blank_column`, `null_rate_change`, `format_drift`, `unmapped_spelling` ([what each does](API-Reference#cfsuggest_updatedata-recipe--acceptnone-renamesnone-outnone-kwargs--recipe-driftreport)) |
| `--rename OLD=NEW` | With `--update`, say which new column replaces a missing one. Repeatable |

Also takes the selection flags.

Finding drift exits `3`. With `--update`, the command writes a draft and exits
`0` when it resolves every blocking finding. A partial draft exits `3` and
lists the remaining column names and finding kinds in `--json` as `unresolved_drift`.

## `infer-schema`

Draft a target schema from data.

```bash
cleanframe infer-schema examples/messy_customers.csv -o examples/customer.schema.yaml
```

| Flag | Meaning |
|------|---------|
| `--out PATH`, `-o` | Schema output (default: `<file>.schema.yaml`) |
| `--name NAME` | Schema name |

Also takes the read and selection flags.

## `detectors` / `ops`

List registered plugins (built-ins + any you imported).

```bash
cleanframe detectors
cleanframe ops
```

## Modes

| `--mode` | Meaning |
|----------|---------|
| `review` | Default. Surface everything for approval |
| `auto` | Unattended: only higher-confidence fixes |
| `strict` | Fail on drift or validation failure |

## Output paths

Output paths are validated before any work starts, so a bad path fails immediately rather than after a long clean.

`--overwrite` applies to every output they write: without it, writing an output over the input file is refused and nothing is written. `report` and `infer-schema` also refuse to write over their input; they have no `--overwrite`.

## Workbook mode

A multi-sheet `.xlsx`/`.xlsm`/`.xls` with no `--sheet` is cleaned tab by tab into one workbook recipe. These flags are refused there:

| Subcommand | Refused in workbook mode |
|------------|--------------------------|
| `clean` | `--code`, `--report`, `--quarantine`, `--nrows`, `--skiprows`, `--sep`, `--encoding`, `--text` |
| `apply` | `--report`, `--quarantine`, `--sheet`, `--columns`, `--nrows`, `--skiprows`, `--sep`, `--encoding`, `--text` |

In workbook mode `--out-dir` writes the recipe and one rewritten `.xlsx`; there is no per-sheet code or report. Pass `--sheet` to treat one tab as a single sheet instead.

Every name in a workbook recipe's `sheets` mapping is required on replay. A missing or renamed tab raises `missing_sheet` (exit 3) and lists the incoming sheet names. Restore the tab or review and edit its key in the workbook recipe. For a change inside a tab, inspect that tab's recipe and the reported column. Extra tabs pass through. Use `--force` to keep the available tabs and record the drift. Strict mode still stops.

## Streaming mode

`apply --chunksize N` streams the input out of core. Input may be CSV/TSV, Parquet,
Feather/Arrow or JSON Lines, and CSV or JSON Lines may be compressed (`.gz`, `.bz2`,
`.xz`, `.zst`, `.zip`). The output format follows `--out`: `.csv`/`.tsv`,
`.jsonl`, `.parquet` or `.feather`, and text formats may end in a compression suffix.
Excel and `.json` arrays need the whole result and are refused.

For a file too large to plan in memory, plan on a sample and stream the replay:

```bash
cleanframe clean big.csv.gz --sample-rows 200000 --out-dir review
cleanframe apply big.csv.gz --recipe review/big.recipe.yaml --chunksize 100000 --out big.clean.parquet
```

Unlike `--nrows`, `--sample-rows` is not recorded in the recipe, so the replay reads
every row. After planning, one more pass over the whole file (bounded memory for CSV,
Parquet, Feather and JSON Lines; a full read for Excel) records the file's column types
and row count. A blank past the sample that turns integers into floats is therefore not
drift. Values the sample never showed (text or `2.5` in an integer column, a new column)
are printed as a warning when you plan, and replaying the recipe stops with drift before
anything is written. A new date format past the sample is drift as well. `--report`, the selection flags (`--sheet`, `--columns`, `--nrows`, `--skiprows`) and the read flags (`--sep`, `--encoding`, `--text`) are refused: the recipe's `read:` section governs how the file is read and sliced.

## `--json` run summary

With `--json`, stdout carries one JSON object on success and on failure. All the usual
human-readable output goes to stderr, so `cleanframe ... --json | jq` is safe in a pipeline:

```json
{
  "cleanframe_version": "0.9.0",
  "command": "apply",
  "input": "incoming.csv",
  "status": "ok",
  "exit_code": 0,
  "outputs": {"data": "clean.csv"},
  "rows_out": 5,
  "rows_quarantined": 1,
  "diff": {"changed_cells": 21, "rows_dropped": 1, "rows_before": 6, "rows_after": 5},
  "drift": {"has_drift": false, "findings": []},
  "warnings": []
}
```

`status` is one of `ok`, `drift`, `validation_failed`, `error`, `usage_error`. A failure adds `"error": {"type", "message"}`; a
drift stop adds the findings (`kind`, `severity`, `column`, `message`). Fields depend on the command
(`quality` for `report`, `chunks` and row counts for `apply --chunksize`, `sheets` for workbooks, `decisions` for
`clean --decide`). A usage error (exit `2`) still prints one object, with `"command": null`,
`"status": "usage_error"`, the argparse message in `error.message`, and no `input` key.

Single-table runs report `rows_in`, `rows_out`, `rows_dropped` (including quarantine),
`rows_quarantined`, `changed_cells`, `changes_by_column` (output names) and
`parse_losses` (source names). A preview has `dry_run: true` and empty `outputs`.
When limits fail, `violations` lists each `limit`, `threshold` and `actual` value.

Workbook `sheet_summaries` identify processed and untouched tabs. Processed tabs
carry the same counts and their drift findings. Successful workbook totals include
rows passed through untouched. The `sheets` list names only processed tabs.
A gate failure names the first `failed_sheet`, reports counts for each processed
sheet and totals the changed cells and quarantined rows across those sheets.
Top-level drift findings identify their `sheet`, including a required tab that
disappeared. `drift` is null when the check was skipped.

## Exit codes

| Code | Meaning |
|------|---------|
| `0` | Success |
| `1` | Data, recipe or output error |
| `2` | Usage error (bad or missing arguments) |
| `3` | Stopped on schema drift |
| `4` | Validation failed under an erroring policy |
| `70` | Internal error. Re-run with `--debug` for a traceback |
| `130` | Interrupted |

`suggest` exits `3` for detected drift, including unresolved findings after `--update`.
