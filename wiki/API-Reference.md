# Python API reference

Import the public surface as:

```python
import cleanframe as cf
```

Full export list: `cf.__all__`. Below are the calls most applications use.

---

## `cf.clean(data, **kwargs) → CleanResult`

Profile, plan, and clean.

| Parameter | Type | Default | Notes |
|-----------|------|---------|-------|
| `data` | DataFrame \| path | required | CSV/TSV/Excel/Parquet/Feather/JSON, plain or compressed, via `read_frame` |
| `target_schema` / `schema` | Schema \| path \| dict | `None` | Drives mapping + validations |
| `llm` | `None` \| `"provider/model"` \| client | `None` | Rules-only when omitted |
| `mode` | `"review"` \| `"auto"` \| `"strict"` | `"review"` | |
| `options` | `dict` \| `None` | `None` | Detector knobs + `max_diff_changes` |
| `planner` | Planner \| `None` | `None` | Custom planner object with a `.plan()` method |
| `max_tokens_budget` | int \| None | `None` | Token cap for all model calls of the run (`llm=` and `decide=`, every sheet of a workbook) |
| `llm_exposure` | `"metadata"` \| `"sample"` \| `"none"` | `"metadata"` | What the model may see |
| `llm_fallback` | `bool` | `True` | `False` raises instead of degrading to the rules planner when an LLM or decision call fails |
| `decide` | `None` \| spec \| client | `None` | Decision backend for judgment calls: `"typesafe/jev-latest"`, `"openrouter/typesafe/jev-1.14"`, `"openrouter/liquid/d1-ultra"`, `"systemone/<model>"`, `"rules"`, an LLM spec, or an object with `.decide()`. Not combinable with `llm=`. See [Decision models](Decision-Models) |
| `decision_threshold` | `float` | `0.9` | Probability an answer needs before it changes data (the mode's threshold applies when higher) |
| `max_decisions` | `int` | `200` | Cap on questions asked |
| `source` | `str` \| `None` | `None` | Label recorded in the recipe / report for a DataFrame input |
| `sheet` | `str` \| `int` \| `None` | `None` | Excel sheet name, or 0-based index (file input) |
| `columns` | `list[str]` \| `None` | `None` | `usecols` filter in file order |
| `nrows` | `int` \| `None` | `None` | Read only the first N data rows (file input). Recorded in the recipe, so replay reads the same N rows |
| `sample_rows` | `int` \| `None` | `None` | Plan on the first N data rows of a large file. Not recorded: replay reads every row. The returned frame, diff and report cover the sample; one more pass records the whole file's column types, and values the sample never showed raise a `CleanFrameWarning` and stop replay as drift |
| `skiprows` | `int` \| `list[int]` \| `None` | `None` | Data rows to drop. An integer drops the first N and keeps the header, a list names 1-based data rows. Diff `row_id` is slice-relative |
| `header_row` | `int` \| `None` | `None` | 0-based line (CSV) / row (Excel) that holds the column names, for files with title rows above the header. Everything above it is skipped; recorded in the recipe `read:` section |
| `correct_format` | `bool` | `True` | CSV encoding + delimiter auto-detect, pinned to `read:`; ambiguous delimiter raises (CLI `--no-correct`) |
| `text` | `bool` | `False` | Read fields as text to keep leading zeros, literal `NA`/`None` text, `1e5` exact |
| `sep` | `str` \| `None` | `None` | Field delimiter, overriding auto-detection |
| `encoding` | `str` \| `None` | `None` | File encoding, overriding auto-detection |

`sheet` / `columns` / `nrows` / `skiprows` / `header_row` are also accepted by `report`, `apply_recipe`, `suggest_update`, `infer_schema`; `text` / `sep` / `encoding` by `report`, `apply_recipe`, `infer_schema`; `correct_format` by `report` and `infer_schema`. On a DataFrame input `columns` projects while `sheet` / `nrows` / `skiprows` / `header_row` raise (file-only).

`llm_exposure="none"` plans with the rules planner and makes no network call, even when `llm=` is set.

```python
result = cf.clean(df, target_schema="schema.yaml", mode="auto")
result.dataframe
result.recipe
result.diff
result.quarantine
result.issues
result.quality
result.log
result.code          # CodeArtifact with standalone pandas code
result.decisions     # DecisionLog when decide= was used: .summary(), .records
```

`result.quality` is scored from the detectors alone, so it never depends on a decision backend.

### What comes back

`result.dataframe` is your frame with the recipe applied:

- **Index:** a DataFrame you pass in keeps its own labels (names, dates, a MultiIndex, duplicates) on
  `result.dataframe` and `result.quarantine`. Rows that were dropped leave gaps, so the result can still be joined
  to its source. A file, or a frame with the default index, has row positions `0..n-1`.
- **Row references:** `diff.row_id` and `diff.dropped_rows` are always positions in the input. Use `df.iloc[row_id]`.
- **Dtypes:** untouched columns keep theirs. Cleaned text in a `string` or Arrow text column stays that dtype.
  Parsed numbers become `float64`.
- **Your input** is never modified.
- **Files hold no index.** `write_frame` warns when a named index would be lost; call `.reset_index()` first to keep it.

Useful `options` keys:

| Key | Effect |
|-----|--------|
| `max_diff_changes` | Cap stored cell diffs (`None` = unlimited; default 100_000) |
| `dayfirst` | Date ambiguity preference for the dates detector |
| `phone_country_code` | Default country code for phone normalisation |
| `region` | Alias for `phone_country_code` |
| `category_map` | Seed alias map `{column: {variant: canonical}}` |
| `rename_columns` | `False` skips the automatic snake_case pass over every column; detector- and schema-proposed renames still apply (default `True`) |

---

## Demo data

`cleanframe.demo.demo_file(name)` returns the path of a bundled sample (`"messy_customers.csv"`,
`"customer.schema.yaml"`, `"next_month_customers.csv"`); `cleanframe.demo.run_demo(dir)` runs the
guided demo that `cleanframe demo` narrates.

---

## `cf.report(data, **kwargs) → Report`

Profile + detect only; returns an HTML report object. Takes `schema`, `options`, `source`, the selection arguments, and `correct_format` / `text` / `sep` / `encoding`.

```python
rep = cf.report("data.csv")
rep.save("report.html")
html = rep.html
rep.quality
```

---

## `cf.apply_recipe(data, recipe, **kwargs) → CleanResult`

Replay without re-planning.

| Parameter | Default | Notes |
|-----------|---------|-------|
| `check_drift` | `True` | Compare fingerprint |
| `on_drift` | `"error"` | `"error"` \| `"warn"` \| `"ignore"`; anything else raises rather than silently disabling the guard |
| `gate` | `None` | A [`cf.QualityGate`](Production-Guide#check-a-batch-before-publishing) checked on the completed result |
| `mode` | `"review"` | `strict` always raises on drift |
| `source` | `None` | Label for a DataFrame input |
| `sheet` / `columns` / `nrows` / `skiprows` / `header_row` | `None` | Override the recipe's recorded `read:` selection |
| `text` / `sep` / `encoding` | `False` / `None` / `None` | Override the recipe's recorded `read:` format |

The recipe's `read:` binding is re-applied when `data` is a path; explicit call arguments win over it.

`result.replay_counts()` returns row totals, exact changes by output column and
parse losses by source column. Both `clean` and `apply_recipe` expose
`result.parse_losses` and `result.diff.change_counts`. These counts remain
available when no cell samples are stored.

The returned frame has the input's index minus the rows removed by `dedup` or quarantined by validation, as described in [What comes back](#what-comes-back). Call `.reset_index(drop=True)` for a fresh `0..n-1`.

Drift also covers **number formats**: if a column the recipe parses with `parse_number` receives values that no longer fit its `decimal`/`thousands` convention (a European `€1.200,50` against a `.`-decimal recipe), replay stops with a `number_format_drift` finding instead of producing a wrong number.

---

## `cf.suggest_update(data, recipe, *, accept=None, renames=None, out=None, **kwargs) → (Recipe, DriftReport)`

```python
fixed, report = cf.suggest_update(
    "march.csv", "orders.recipe.yaml",
    accept=["new_column:Discount", "dtype_change:Qty"],   # or a kind on its own: "new_column"
    renames={"Qty": "Units"},                             # headers whose names do not match
    out="orders.recipe.yaml",
)
```

| `accept=` kind | What the patch does |
|---|---|
| `new_column` | Plans the new columns with the local rules and adds them. Other columns are not re-planned |
| `missing_column` | Removes the column, its checks and its place in `read.columns`. Refused for a dedup key or a required column |
| `dtype_change` | Expects the new type as well as the old one |
| `blank_column` | Allows the column to be entirely blank |
| `null_rate_change` | Records the new share of blanks |
| `format_drift` | Records dates the recipe cannot parse (`TBD`, `31/02/2024`) as known. They stay unparsed |
| `unmapped_spelling` | Adds the new spellings to `normalize_values` |

Nothing outside `accept` is approved: the rest stays in `patched.meta["unresolved_drift"]` and keeps stopping replay.
The recipe you pass in is not changed, and no model is called.

Without `accept`, only mechanical drift patches are made (repoint renamed columns, extend date formats). Date formats are learned **only from the values the recipe cannot parse today**, so a value that already parses is never re-read differently; if no known format fits the new values the patch says so instead of guessing. Number-format drift is reported but not auto-patched. Set the op's `decimal`/`thousands` yourself. Also takes `source`, `sheet`, `columns`, `nrows`, `skiprows`, `header_row`; the recipe's recorded `read:` binding is re-applied so a workbook or `;`-separated file is read the way it was planned. `out=` writes the patched recipe.

A rename needs one missing source and one unambiguous replacement. The draft
keeps the original output name and validation rules. Check
`patched.meta.get("unresolved_drift", [])` for changes that still need review.
They continue to stop default replay. Restore the expected input, or review and
re-plan for the new contract. The CLI writes the draft and exits `3` while any
blocking finding remains.

If a recipe selects specific columns and one disappears, pass the complete
replacement selection with `columns=[...]` (CLI `suggest --columns ...`).
The draft records a matched replacement in its `read.columns` so subsequent
replays use the reviewed projection.

---

## `cf.infer_schema(df, name=None, **kwargs) → Schema`

Draft schema from observed types / categories. Takes the selection arguments plus `correct_format`, `text`, `sep`, `encoding`.

---

## `cf.execute(recipe, df, mode=..., max_diff_changes=...) → ExecutionResult`

Low-level deterministic replay (used by `clean` / `apply_recipe`).

---

## `cf.generate_code(recipe, func_name="clean", *, allow_partial=False) → str`

Render a recipe to a standalone pandas module defining `func_name(df)`. Raises when the recipe uses a custom op or check the exporter cannot reproduce; `allow_partial=True` accepts a partial export whose gaps are marked with `# NOTE` comments.

---

## Multi-sheet workbooks

Clean every sheet of an `.xlsx` independently. Each sheet gets a recipe and diff.

| Call | Returns | Notes |
|------|---------|-------|
| `cf.clean_workbook(data, *, sheets=None, target_schema=None, schema=None, llm=None, mode="review", options=None, **clean_kwargs)` | `WorkbookResult` | `sheets=` limits which tabs; `**clean_kwargs` forward to `clean` |
| `cf.apply_workbook(data, recipe, *, mode="review", check_drift=True, on_drift="error", gate=None)` | `WorkbookResult` | Replay a `WorkbookRecipe` and check limits on each processed sheet |
| `cf.read_workbook(path, sheets=None)` | `dict[str, DataFrame]` | |
| `cf.load_recipe(path)` | `Recipe` \| `WorkbookRecipe` | Auto-detects a `sheets:` block |

```python
wb = cf.clean_workbook("book.xlsx", target_schema="schema.yaml")
wb.sheets            # dict name -> CleanResult
wb.untouched         # dict name -> DataFrame, the sheets left unchanged
wb.frames            # dict name -> DataFrame, cleaned sheets only
wb.sheet_order       # sheet names in workbook order
wb.recipe            # WorkbookRecipe
wb.summary()
wb.save_recipe("book.recipe.yaml")
wb.save_data("out.xlsx")             # every sheet to one .xlsx; refuses to overwrite the source (overwrite=True to force)
```

`save_data` writes cleaned sheets where cleaned and the untouched originals otherwise, in `sheet_order`.

`WorkbookRecipe` is a YAML file using `version: 2` with a top-level `sheets:` mapping (sheet name -> a normal recipe); exposes `.sheets`, `.save(path)`, `.load(path)`. A per-sheet recipe never carries its own `read.sheet`. Its mapping key is the sheet name.

A multi-sheet workbook with no sheet selected raises `CleanFrameError` listing the sheet names when read as a single table. The CLI auto-routes a multi-sheet `.xlsx` to workbook mode.

---

## Out-of-core streaming

Replay a **row-independent** recipe over a large file in chunks. Use `chunksize` to control peak memory.

| Input | Output |
|-------|--------|
| CSV/TSV, plain or `.gz`/`.bz2`/`.xz`/`.zst`/`.zip` | CSV/TSV, plain or compressed |
| Parquet, Feather/Arrow IPC (needs `[parquet]`) | Parquet, Feather (needs `[parquet]`) |
| JSON Lines (`.jsonl`/`.ndjson`), plain or compressed | JSON Lines, plain or compressed |

The output format follows `out_path`'s extension. A `.json` array and Excel cannot be
streamed. Streamed output equals a whole-file `apply_recipe` replay: the first pass
learns the types a whole-file read gives (an integer column with a blank anywhere is
float, a boolean column with a blank holds `True`/`False`/missing), and the second
pass writes with those types.

```python
summary = cf.stream_apply(recipe, "big.csv", "clean.csv", chunksize=100_000)
cf.stream_apply(recipe, "events.parquet", "events.clean.parquet")
cf.stream_apply(recipe, "export.csv.gz", "clean.jsonl.gz")
summary.rows_in, summary.rows_out, summary.changed_cells
summary.rows_dropped, summary.rows_quarantined, summary.chunks
print(summary.render())
```

| Parameter | Default | Notes |
|-----------|---------|-------|
| `chunksize` | `100_000` | Peak memory ≈ one chunk |
| `out_path` | Required | Pass `None` for a dry run. Omit `quarantine_path` in that case |
| `gate` | `None` | Check a `cf.QualityGate` once across all chunks before publishing either output |
| `mode` | `"review"` | |
| `check_drift` / `on_drift` | `True` / `"error"` | Check drift before output. Number-format detection samples up to 20,000 non-null values per relevant text column |
| `quarantine_path` | `None` | Where to write quarantined rows; without it they are counted and warned about, not saved |

`summary.replay_counts()` uses the same keys as `CleanResult.replay_counts()`.
`summary.drift` holds the drift report when checked.

`cf.check_streamable(recipe)` checks whether each step can run independently in chunks.
It raises `CleanFrameError` for `dedup`, non-constant `fill_na`, casts to `category`,
`datetime` or `date`, `parse_date` with inferred inputs or raw datetime output,
the `unique` validator, and custom operations without an explicit streaming declaration.

CLI: `cleanframe apply FILE --recipe R --chunksize N [--out O]` streams; global-op recipes print a clear refusal.

To plan on a sample of a file too big to load and then replay all of it:

```python
result = cf.clean("big.csv", sample_rows=200_000)   # plans on the first 200,000 rows
result.recipe.save("big.recipe.yaml")              # no row limit in read:
cf.stream_apply("big.recipe.yaml", "big.csv", "big.clean.parquet")
```

---

## IO

Formats follow the file name. Reading accepts `.csv`/`.tsv`/`.txt`/`.dat`,
`.xlsx`/`.xlsm`/`.xls`, `.parquet`, `.feather`/`.arrow` (Arrow IPC file or stream format),
`.json` and `.jsonl`/`.ndjson`.
CSV and JSON may be compressed: `orders.csv.gz`, `.bz2`, `.xz`, `.zst` (needs
`zstandard` before Python 3.14) or `.zip` (one data file; macOS `__MACOSX` entries are
ignored, and `export.zip` takes its format from the file inside). Writing accepts the
same formats except `.xls` and `.xlsm`. Compressed output is reproducible byte for byte
(gzip headers carry no timestamp), and JSON output writes datetimes as ISO 8601 text and
at most 15 decimals. CSV, Parquet and Feather keep every digit.

A whole number above 2^53 in a column with blanks reads as `Int64`, because a float would
change its last digits. Smaller numbers beside blanks read as `float64`, as pandas does.
`parse_number` always returns `float64`: keep long IDs as text or `Int64` instead of parsing them.

```python
cf.read_frame("data.parquet")
cf.read_frame("orders.csv.gz")                # decompressed on the fly
cf.write_frame(df, "out.jsonl.gz")
cf.read_frame("data.csv", text=True)          # every field verbatim
cf.read_frame("data.csv", blank_lines=2)      # empty lines above the header
cf.write_frame(df, "out.csv")                 # formula-safe by default
cf.write_frame(df, "out.csv", sanitize_csv=False)
cf.write_frame(df, "out.csv", source="in.csv", overwrite=True)
```

| Parameter | Function | Default | Notes |
|-----------|----------|---------|-------|
| `sheet` / `columns` / `nrows` / `skiprows` | `read_frame` | `None` | As for `clean` |
| `blank_lines` | `read_frame` | `0` | Empty lines to skip above the header row |
| `text` | `read_frame` | `False` | Read every field as a string (CSV/Excel) |
| `sanitize_csv` | `write_frame` | `True` | Escape cells that look like spreadsheet formulas |
| `source` | `write_frame` | `None` | The path the data was read from |
| `overwrite` | `write_frame` | `False` | Required to write back over `source` |

`write_frame` refuses to overwrite the file named by `source=` unless `overwrite=True`, and writes through a temporary sibling that is moved into place, so a failure leaves the previous file intact rather than truncated.

---

## Plugins

```python
@cf.detector("iban", priority=45)
def detect_iban(series, ctx): ...

@cf.register_op("my_op", scope="column", streamable=True,
                codegen=lambda params, col: [f"df[{col!r}] = df[{col!r}].str.strip()"])
def my_op(series, **params): ...

@cf.validator("valid_iban")
def _(series): ...

cf.load_plugins(["my_pkg.cleanframe_plugin"])   # import plugin modules (idempotent)
```

`register_op(..., codegen=, helpers=, streamable=)` are opt-in: an op that declares neither is refused by
`result.code` and by `stream_apply` rather than silently mishandled. `cf.load_plugins(modules=(), *, discover=True)`
imports the named modules plus every installed `cleanframe.plugins` entry point and everything in
`CLEANFRAME_PLUGINS`. See the [plugin guide](Plugins), [Detectors & ops](Detectors-and-Ops) and
[`CONTRIBUTING.md`](https://github.com/inboxpraveen/Cleanframe/blob/main/CONTRIBUTING.md).

The library logs through the standard `logging` module under the `cleanframe` logger (a `NullHandler` by default):

```python
import logging
logging.getLogger("cleanframe").setLevel(logging.INFO)   # or run the CLI with --verbose
```

---

## Other exports

The remaining names in `cf.__all__`:

| Name | What it is |
|------|------------|
| `__version__` | Installed version string |
| `Mode` | Enum of `review` / `auto` / `strict` |
| `Severity` | Ordered severity for detected issues and validation results |
| `Op` | One step of a recipe: an op `name` plus its `params` |
| `LLMExposure` | Enum of how much data an LLM planner may see: `none` / `metadata` / `sample` |
| `Issue` | One detected problem, optionally with a proposed fix |
| `Issues` | Ordered, list-like collection of `Issue` (`result.issues`) |
| `Proposal` | A replayable fix for an issue: an optional rename plus ops |
| `DetectorContext` | What a detector receives: `df`, `series`, `column`, `profile`, `column_profile`, `schema`, `options` |
| `run_detectors(df, *, profile=, schema=, options=, only=)` | Run every applicable detector and return the aggregated `Issues` |
| `list_detectors()` | Registered detector names |
| `list_ops(scope=None)` | Registered op names, optionally filtered to `column` or `frame` |
| `list_validators()` | Registered validator names |
| `profile_dataframe(df)` | Profile every column plus frame-level facts (row count, duplicate rows) |
| `DataFrameProfile` | The column profiles plus those frame-level facts |
| `ColumnProfile` | Read-only statistics and a semantic-type guess for one column |
| `ColumnRecipe` | The plan for one source column: an optional rename plus ordered ops |
| `ValidationRule` | One post-clean check with a failure policy |
| `SchemaColumn` | One column of a target schema: name, logical type, constraints |
| `RulesPlanner` | Default planner. Runs locally without a model |
| `LLMPlanner` | Planner that asks an LLM for the recipe |
| `get_client(spec)` | Resolve a `"provider/model"` string to an LLM client |
| `list_providers()` | Canonical LLM provider names |
| `plan_recipe(df, ...)` | Profile + detect + plan in one call, rules planner by default |
| `CellDiff` | Structured record of everything a recipe changed (`result.diff`) |
| `CellChange` | One change: `row_id`, `column`, `before`, `after` |
| `compute_diff(original, cleaned, lineage, ...)` | Build a `CellDiff` from a before/after pair |
| `detect_drift(df, recipe, *, source=None)` | Compare an incoming frame against a recipe's expectations |
| `DriftFinding` | One drift observation: `kind`, `message`, `severity`, `column`, `suggestion`, `evidence` |
| `quality_score(profile, issues)` | Score a profile + issues into a `QualityScore` |
| `QualityScore` | `score`, `grade`, `label`, `color`, `penalty` (`result.quality`) |
| `StreamSummary` | Counts from a streamed replay (no cell-level diff is kept) |

---

## Errors

`CleanFrameError` is the base class for every error CleanFrame raises deliberately, so `except cf.CleanFrameError` catches all of them without swallowing unrelated bugs.

| Exception | When |
|-----------|------|
| `CleanFrameError` | Base / IO |
| `RecipeError` | Invalid recipe / check |
| `OpError` | Op params / execution |
| `ExecutionError` | Strict missing column, rename clash |
| `ValidationFailure` | `on_fail=error` / strict; carries `.failures` |
| `QualityGateFailure` | A batch limit failed. Carries `.violations`, `.counts`, `.sheet` and `.sheet_counts` |
| `DriftError` | Schema drift on apply; carries `.report` |
| `SchemaError` | Bad schema YAML |
| `LLMError` | LLM path (may fall back to rules) |
| `BudgetExceeded` | Subclass of `LLMError` for a planning request that exceeds `max_tokens_budget` |
| `OutputError` | An output file could not be written (bad path, permissions, missing engine, or an in-place overwrite without `overwrite=True`) |

## Warnings

Every advisory CleanFrame emits uses the `CleanFrameWarning` category, so callers can filter them in one line:

```python
import warnings
import cleanframe as cf
warnings.simplefilter("ignore", cf.CleanFrameWarning)
```
