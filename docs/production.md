# Production guide

CleanFrame is designed for **repeatable pipelines**, not one-off notebooks.
This page covers scale, safety, and operational practices for production datasets.

## Recommended pipeline shape

```text
1. One-time (or rare):  cf.clean(...) → review recipe in PR → commit YAML
2. Every file:          cf.apply_recipe(...) with on_drift="error"
3. On DriftError:       cf.suggest_update(..., accept=[...]) → human review → merge
```

Never call an LLM on every nightly batch. Plan once; replay forever.

Replay the reviewed draft against a known batch before merging it. A draft
with `meta.unresolved_drift` still stops on the incoming file. Restore the
expected input or update the contract and review the new recipe.

## When the source changes

Replay compares each file with the recipe's fingerprint and stops before anything is written.
`suggest` shows the findings; `--update` writes a patched recipe for you to review.

```bash
cleanframe suggest march.csv --recipe orders.recipe.yaml                       # what changed
cleanframe suggest march.csv --recipe orders.recipe.yaml --update \
    --accept new_column:Discount --rename Qty=Units --in-place                  # repair it
cleanframe apply march.csv --recipe orders.recipe.yaml --out march.clean.csv
```

Approve findings by name. An unnamed finding keeps stopping replay, so accepting a new column
cannot also hide a missing one. After `dtype_change` or `blank_column` is accepted, the original
layout still passes, so one odd file does not break the next normal one. The patch changes only
what you accepted: hand edits and other columns stay as they are, and no model is called.

What drift checks cannot see, because the file still looks valid:

- a scale change, such as an amount that switches from rupees to paise;
- a switch between `05/06/2024` as 5 June and as 6 May when no day in the file is above 12;
- a value that is well formed but wrong.

Use validation rules (`">= 0"`, `"<= 100000"`, `in`) and a gate for those.

## Check a batch before publishing

Run the whole recipe locally without writing cleaned data, a report or a
quarantine file. This example uses the files in the source checkout.

```bash
cleanframe apply examples/messy_customers.csv --recipe examples/customer.recipe.yaml --dry-run --min-rows-out 5 --max-quarantined 1 --max-parse-losses 0 --json
```

The sample produces five clean rows, one quarantined row and zero parse losses.
Change `--max-quarantined` to `0` to see exit `4` and the observed count in
`violations`. To publish a real batch, remove `--dry-run`, keep the limits on the
write command, and choose `--out` and `--quarantine` paths. Replay checks the
actual batch on every invocation. The preview does not test destination
permissions or file serialization.

```python
import cleanframe as cf

gate = cf.QualityGate(min_rows_out=5, max_quarantine_rate=0.20, max_parse_losses=0)
result = cf.apply_recipe(
    "examples/messy_customers.csv", "examples/customer.recipe.yaml", gate=gate
)
print(result.replay_counts())
```

`max_null_increase=0.1` also fails a batch in which any column's blank share rose by more
than 10 points above the share recorded in the recipe. It needs the drift check and a recipe
with `null_share` (saved by 0.9.0 or later).

Each limit is optional and inclusive. A row failing multiple quarantine checks
counts once. The rate divides those rows by the input row count and is zero
for empty input. Set `min_rows_out=1` to reject empty results. A failed gate
raises `cf.QualityGateFailure`, a subclass of `cf.ValidationFailure` with
`counts`, `violations` and an optional `sheet`. A caller can also use
`gate.check(result)` after `cf.clean`. Limits belong to the calling job and
leave saved recipes and standalone pandas exports unchanged.

`stream_apply(..., gate=gate)` checks totals across all chunks before replacing
either destination. Use `out_path=None` to skip writing altogether. For
`apply_workbook(..., gate=gate)`, each processed sheet must pass independently.
Untouched tabs cannot hide an empty processed sheet. If no recipe sheet matches,
an enabled limit stops replay even with `--force`. Ordinary validation and
drift stops still take precedence. See the [GitHub Action](github-action.md)
for the equivalent inputs.

### Review meaning before scheduling

The rules planner can merge distinct words that differ by one letter or pick
the wrong source for a similarly named field. Review `normalize_values` and
`rename_to` before committing a recipe. For sensitive data, start with
`clean(..., mode="strict")` and explicitly declare [schema aliases](schema-spec.md).
Strict replay still runs the transforms already approved in the YAML.
Counts alone cannot establish that two labels mean the same thing.

## Scale & memory

| Concern | Default behaviour | Knob |
|---------|-------------------|------|
| Detector scans | Sample first 50k non-null values / column | `DETECTOR_SAMPLE_CAP` in `_util` |
| Cell diff detail | Store ≤ 100k changes; counts stay exact | `options={"max_diff_changes": N}` or `None` |
| Executor | Snapshots the op-touched columns for the diff, so the peak is the frame **plus** those columns, about 2.2× the frame when most columns are cleaned (measured: 3M rows, 4.8 GB peak for a 2.1 GB frame); far less when few are touched | Process one file at a time; use `stream_apply` for row-independent recipes; chunk upstream otherwise |
| Streaming replay | Peak memory bounded by chunk, not file size (measured: 1M rows, 8 columns, 100 MB CSV → Parquet, about 240 MB peak, 18 s) | `stream_apply(..., chunksize=N)` / CLI `apply --chunksize N` |
| Planning a huge file | `clean` holds the whole file (measured: 1M rows, 100 MB CSV, about 700 MB peak, 27 s) | `clean(..., sample_rows=N)` / CLI `clean --sample-rows N`, then stream the replay. Measured on 1M rows with a 50,000-row sample, including the streamed pass that records the whole file's types: Parquet about 115 MB added memory, 2.5 s; CSV about 75 MB, 5 s; JSON Lines about 200 MB, 6.5 s |
| LLM prompt | Compact JSON; long-text patterns capped at 40 characters (a 300-column file is about 10k tokens) | `llm_exposure="metadata"` sends no cell values |
| Profiling | Pattern sample capped at 5k | Built-in |
| LLM SAMPLE | Cap 10k before shuffle | Built-in |

```python
result = cf.clean(df, mode="auto", options={"max_diff_changes": 10_000})
# or unlimited detail (can OOM on huge dirty frames):
result = cf.clean(df, options={"max_diff_changes": None})
```

**Practical guidance**

- Prefer Parquet over CSV for multi-million-row files (`pip install "cleanframe-engine[parquet]"`).
- Plan on a sample with `sample_rows=` (CLI `--sample-rows`), commit the recipe, and
  stream the full file. Do not use `nrows=` for this: `nrows` is recorded in the
  recipe, so the replay would also stop after N rows.
- Do not keep `result.diff.changes` in memory longer than needed. Use
  `result.diff.summary()` for metrics.

### Out-of-core streaming

Use `stream_apply(recipe, in_path, out_path, chunksize=100_000)` or
`cleanframe apply FILE --recipe R --chunksize 100000` for large files. Streaming
reads CSV/TSV, Parquet, Feather/Arrow and JSON Lines (CSV and JSON Lines may be
compressed) and writes CSV/TSV, JSON Lines, Parquet or Feather, chosen by the output
file's extension. Parquet and Feather output are staged as compressed Arrow files
beside the output, so a column that is empty in the first chunk still gets the type
later chunks give it, and are then written in row groups of about 128,000 rows. CSV
output with a datetime or timedelta column from Parquet/Feather input is staged too
(as pickled chunks), because pandas picks the column's text format (bare dates, or
times with fractional seconds) from all of its values. Staging needs temporary disk
beside the output of roughly the output's size. Nothing is left behind if the run
fails or a quality gate stops it.

Measured on 1M rows and 9 columns from Parquet with `chunksize=100000`: Parquet
output 5.5 s and about 230 MB of added memory; CSV output 7.7 s; CSV output with a
timestamp column 10.4 s, 240 MB, and about 140 MB of staging on disk.

Peak memory depends on chunk size and column count. With five columns and
50,000 rows per chunk, a 600,000-row test peaked at about 270 MB. Measure
your own files before setting a memory budget.

Only row-independent recipes can stream. Run `check_streamable(recipe)` to
identify steps that need the whole file, such as deduplication, inferred date
formats, forward fills and uniqueness checks.

Streaming first scans the input, then replays the recipe. Chunked reads must agree on column types, or a
later chunk can infer a different type from an earlier one and render the same
value differently (`2` vs `2.0`). The first pass is a bounded-memory scan that
learns the types a whole-frame read would infer (an integer column with a blank
anywhere becomes float, or `Int64` when a float would round a value; text anywhere makes the
column text) and checks schema
and date-format drift across **every** row, so a drifted file, or a blank
beyond the first 200 rows, is refused with a `DriftError` exactly as
`apply_recipe` would, before any output exists. The second pass cleans and
writes, with those types pinned, so the streamed file is byte-identical to a
whole-frame replay in every drift mode (including `on_drift="warn"` /
`check_drift=False`). When a result's type depends on the whole file (`round` giving whole
numbers in one chunk and decimals in the next), one more pass runs with that type fixed. A value that cannot be read is a `CleanFrameError` naming
the chunk, never a raw pandas exception. A CSV column of booleans with blanks
streams as `True`/`False`/missing, as a whole-file read gives it. A column that mixes
booleans with other text across chunks has no chunk-independent equivalent and is
refused (run it whole-frame). Parquet and Feather keep their stored types; an
integer column with a null anywhere becomes float in every chunk, and a categorical
column keeps the whole file's categories. JSON Lines types follow the whole file
too: a key that first appears late in the file is still a column of every chunk.

For `parse_number`, replay also checks the first 20,000 non-null values of each
relevant text column for a changed decimal or thousands convention. The streaming
reader examines that sample using the final column types, before opening its output.
`parse_date` keeps each timestamp's local clock when dropping a time zone, including
when successive rows have different offsets. Streamed dates need explicit input
formats and a text output format. Use whole-frame replay for raw datetime output.
Cleaned data and quarantine may each be CSV/TSV, JSON Lines, Parquet or Feather.

The output file is written to a temporary sibling and moved into place only
after the whole stream succeeds; a quarantine file is written **only** when you
pass `quarantine_path` (CLI `--quarantine`). Otherwise quarantined rows are
counted and a warning says they were not saved, exactly like `apply`. The
quarantine is moved into place just before the output, and put back as it was if
the output cannot be moved (a file locked by another program), so the two files on
disk always come from the same run.

Parquet and Feather output are byte-identical to a whole-file write too, whatever
the chunk size: both write Parquet row groups of 131,072 rows and Feather record
batches of 65,536 rows, and store no pandas index. Arrow files in the IPC *stream*
format (what `pyarrow.ipc.new_stream` and Arrow Flight write) are read like Feather
files, whole or streamed.

Compressed CSV input is decompressed once per pass over the file (the format check,
the read and the inference check each make one). On 1M rows (99 MB, 11 MB gzipped)
planning took 29.3 s for the plain file and for its `.gz` and `.zst` copies alike.

### Multi-sheet Excel & format auto-correction

- `cf.clean_workbook(...)` cleans each sheet independently (one Recipe + diff per sheet); `cf.apply_workbook(...)` replays a `WorkbookRecipe` (`version: 2` YAML with a `sheets:` mapping). `read_frame`/`clean`/`apply` on a multi-sheet workbook with no `sheet=` selected raise, listing the available tabs.
- Read-time format auto-correction is on by default (`correct_format=True`; CLI `--no-correct`): CSV-family encoding (utf-8 → cp1252) and delimiter (`, ; \t |`) are detected, warned, and pinned into the recipe `read:` section for byte-stable replay; an ambiguous delimiter raises, and so does a file whose bytes look like Shift-JIS / GBK / Big5 / EUC-KR / Cyrillic (see [Awkward file shapes](#awkward-file-shapes)).

## Read-time type inference

pandas coerces values **while reading**, before CleanFrame ever sees them, so no
diff can show the change:

| In the file | Read as | Effect |
|-------------|---------|--------|
| `01234` | `1234` | ZIP / account number loses its leading zeros |
| `NA`, `None` | `NaN` | A literal text value becomes missing |
| `1e5` | `100000.0` | Rewritten |
| `TRUE` | `True` | Text becomes a boolean |

`clean` and `report` detect this: they re-read a bounded verbatim slice of the
CSV-family file (the first 200 rows) and compare it to what pandas produced, then
warn naming the affected columns and the value that changed:

```text
⚠ pandas type inference changed values while reading (Phone: 'N/A' was read as a
  missing value). Pass text=True to read every field verbatim.
```

`text=True` (CLI `--text`) keeps leading zeros, literal `NA` and `None`, and values such as `1e5` intact.
The choice is recorded as `text: true` in the recipe's `read:` section, so
`apply_recipe` replays the same read. **Recommend `--text` for any file with
identifier-like columns** (ZIP codes, account numbers, phone numbers, SKUs,
leading-zero part numbers), where a "number" is really a label.

## Awkward file shapes

**Non-UTF-8 files.** A file that is not valid UTF-8 is read as cp1252 (Excel's Western
"Save as CSV"). If its bytes instead look like Shift-JIS, GBK, Big5, EUC-KR or a Cyrillic
code page, decoding them as a Western codec would produce garbled text, so `clean`/`report`
**refuse** and list likely encodings:

```text
✗ sjis.csv is not UTF-8 and its bytes look like a multi-byte or non-Latin encoding … Likely
  encodings: cp932, gb18030, big5. Pass encoding=... (CLI --encoding) to choose one.
```

Pass `encoding="shift_jis"` (`--encoding shift_jis`); the choice is pinned into the recipe's
`read:` section. The decision uses a fixed, deterministic byte heuristic;
`pip install "cleanframe-engine[detect]"` (charset-normalizer) only improves the *ranking* of
candidates in that message. A file with too few non-ASCII bytes to tell (a couple of stray
bytes) is still read as latin-1, with a warning saying so.

**Title rows above the header.** `header_row=N` (CLI `--header-row N`) names the 0-based line
that holds the column names (CSV) or row (Excel); everything above it is skipped and the
setting is recorded in the recipe's `read:` section, so `apply` replays it. When a header
looks wrong (an "empty column name" error, or an Excel sheet whose columns are mostly
`Unnamed: N`) the message suggests a value for you to review. The suggestion
is the last row of text labels above the first row holding a number or date, so it never
points at a data row; a header split over two rows (merged cells, pivot output) is named as
such.

**Excel's `sep=;` line.** A CSV whose first line is `sep=;` (Excel writes and reads it to
name the delimiter) is read with that delimiter and the line is skipped; both are pinned in
the recipe's `read:` section.

**Exports joined together.** Rows that repeat the header row are warned about with the
`skiprows=[...]` (CLI `--skiprows 81,`) that skips them. They would otherwise be cleaned as
data. **JSON and JSON Lines** preserve quoted identifiers and date strings, numeric
values, booleans and nulls on read. Use `.jsonl` or `.ndjson` for one record
per line. JSON Lines saved as `.json` are also recognized on read. A file that is not a
workbook, such as an HTML table saved as `.xls`, gets a specific error. CleanFrame
also identifies password-protected workbooks and ZIP files missing workbook parts.

**Things CleanFrame warns about but never changes.** Rows with fewer fields than the header
(read as empty cells), a last row that is a `Total` / `Subtotal` / `Grand total` footer,
Excel formulas that were never calculated (no cached value) and Excel merged ranges (only the
top-left cell keeps its value). That check streams the sheet's XML out of the archive, so it
costs well under a tenth of pandas' own read; before 0.6.0 it loaded the workbook twice and
needed 1.6 GB for a 9 MB file. A NUL byte inside a CSV is refused, because the parser would
silently truncate the value there. `skiprows` past the end of the data raises instead of
returning an empty frame. Writing a workbook back keeps hidden sheets hidden.

## Writing output safely

- Writing output over the input file is **refused** by default because the original would be
  destroyed before anyone can review the diff. `overwrite=True` (CLI
  `--overwrite`) accepts that loss, for a streamed replay as well as for cleaned
  data, quarantine and workbook writes.
- Writers reserve a unique temporary file beside each destination. Each file
  is replaced atomically. A group of files is not one transaction, so a disk
  error during publication can leave different outputs from different runs.
  For a multi-file handoff, publish a separate directory per successful batch.
- When zero rows are quarantined, an existing quarantine file from a previous
  batch can remain in place. Use the current run's `outputs` and
  `rows_quarantined` fields to decide which files to consume.
- Output paths are validated before any work starts, so a bad path fails
  immediately instead of after a long clean.

## Values an op could not parse

When a transform turns a present value into a missing one, CleanFrame counts
the affected cell once in `result.parse_losses` under its source column, even
if a later `fill_na` replaces the missing value. Intentional `to_na` conversions
are excluded. `result.diff.change_counts` gives final edit counts by output
column, including changes beyond the detail cap. A parse loss also appears in
`result.log` and raises a warning.

```text
⚠ values became missing because an op could not parse them: Phone (1)
```

Treat a non-zero count as a signal that the op's parameters (date `formats`,
`decimal`/`thousands`, unit family) do not match the data, or that the column
holds values worth quarantining rather than nulling.

## Warnings

Every advisory CleanFrame raises uses the `CleanFrameWarning` category (a
`UserWarning` subclass), so it can be routed or silenced as a group:

```python
import warnings
import cleanframe as cf

warnings.simplefilter("ignore", cf.CleanFrameWarning)          # silence all
warnings.simplefilter("error", cf.CleanFrameWarning)           # or make them fatal
```

The CLI renders them as one `⚠ …` line on stderr.

## Safety defaults

| Guard | Default | Disable? |
|-------|---------|----------|
| CSV formula escaping | On (`sanitize_csv=True`) | `write_frame(..., sanitize_csv=False)` |
| Regex length / nested quantifiers | Reject dangerous patterns | Edit recipe to safer patterns |
| Drift on apply | `on_drift="error"` | `"warn"` / `"ignore"` / CLI `--force` |
| Missing recipe columns | Warn + skip (non-strict) | `mode="strict"` to fail |
| Overwriting the input file | Refused | `overwrite=True` / CLI `--overwrite` (also for streaming) |
| LLM fallback | Warn + rules planner | `llm_fallback=False` / CLI `--no-llm-fallback` to raise |
| Read-time inference losses | Warn, naming the columns | `text=True` / CLI `--text` to read verbatim |

### CSV formula injection

Cells starting with `=`, `+`, `-`, `@`, tab, or CR are prefixed with `'` on
CSV/TSV export so Excel/Sheets treat them as text. Signed numbers are left alone, since
Excel reads them as numbers: `-1.5`, `-1,234.50`, `-3.5%`, `+919876543210`. A phone number
written with spaces (`+44 20 7946 0958`) is still escaped, because Excel would evaluate it.
Keep this enabled when exports may be opened by humans.

### Untrusted recipes

Treat third-party recipe YAML like untrusted config. Review ops (especially
`replace` regexes and `drop` validations) before applying to sensitive data.

## Modes in production

| Environment | Suggested mode |
|-------------|----------------|
| Interactive cleanup | `review` |
| Scheduled ETL with reviewed recipe | `apply_recipe` + `auto` or `strict` |
| Regulated / financial | `strict` + quarantine review workflow |

## Observability

- Inspect `result.log` for skips, quarantine counts, parse losses, truncated diffs.
- `recipe.meta["llm_fallback"]` records degraded LLM planning;
  `recipe.meta["llm_blocked_ops"]` records `fill_na` / `drop_columns` stripped from an LLM plan (every mode).
- `result.quality.score` is a reporting heuristic. It cannot establish compliance.
- Wire `warnings` into your logging framework (filter on `CleanFrameWarning`).

## CLI exit codes

Branch on these in a scheduler or CI job rather than parsing stdout:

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

## CI pattern

```yaml
# GitHub Actions
- run: pip install cleanframe-engine
- name: Replay the committed recipe
  run: >
    cleanframe apply fixtures/incoming.csv --recipe recipes/customer.recipe.yaml
    --out out/clean.csv --mode strict --json > out/summary.json
# exit 3 = drift (also number-format drift such as 1.200,50 vs 1,200.50)
# exit 4 = a validation with on_fail: error failed, or --mode strict met any failure
# Without --mode strict a plain validation failure QUARANTINES the rows and exits 0.
```

`out/summary.json` is one JSON object (status, exit code, row counts, drift findings, warnings) you can
assert on or post to a dashboard; see [`--json`](cli.md#--json-run-summary). Library code logs through the
standard `logging` module under the `cleanframe` logger (silent unless you configure it; `--verbose` turns it on),
so run summaries land in your normal log pipeline rather than only on stderr.

Commit recipes next to dbt/Airflow code. Review recipe diffs in PRs like code.

On GitHub, the [GitHub Action](github-action.md) wraps this pattern: it replays every matching file,
fails the check on drift or a failing validation, and writes a per-file job-summary table.

## What CleanFrame will not do

- Silently fill missing values (`fill_na` is human-authored only)
- Auto-"fix" outliers
- Delete validation failures without an explicit `on_fail: drop`
- Guarantee identical float bit-patterns across pandas/numpy versions (use
  tolerance checks in tests if needed)

## Typing

CleanFrame ships `py.typed` and inline annotations for editors / mypy.
