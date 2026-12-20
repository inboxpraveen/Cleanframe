# CleanBench leaderboard

Data-cleaning decisions by decision models, scored inside CleanFrame's real pipeline.
What the columns mean and how to add a row: [bench/README.md](README.md).

Public split: 60 scenarios, 299 questions (dataset `sha256:b018fd41383b`, CleanFrame 0.8.0). Sorted by safe-apply precision, then accuracy. Always giving each family's most common gold answer would score 53.3% accuracy (the majority floor).

## Public split

| # | System | Model reported | Calibrated? | Accuracy (95% CI) | Safe-apply precision | Coverage@0.9 | ECE | Brier | Cells fixed / corrupted | p50 latency | $ / 1k decisions |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | `openrouter/z-ai/glm-5.3-flash` | `llm:z-ai/glm-5.3-flash` | no | 98.1% (96.8–99.2) | 100.0% (123/123) | 78.6% | 0.037 | 0.054 | 375 / 0 (of 436) | 2.00 s | $0.0894 |
| 2 | `openrouter/qwen/qwen3.8-flash` | `llm:qwen/qwen3.8-flash` | no | 97.9% (96.5–99.2) | 100.0% (121/121) | 76.8% | 0.019 | 0.053 | 369 / 0 (of 436) | 8.91 s | $0.2604 |
| 3 | `openrouter/xiaomi/mimo-v2.6-flash` | `llm:xiaomi/mimo-v2.6-flash` | no | 97.5% (94.5–99.2) | 100.0% (121/121) | 71.8% | 0.053 | 0.048 | 361 / 0 (of 436) | 1.44 s | $0.0735 |
| 4 | `openrouter/liquid/d1-ultra` | `liquid/d1-ultra-20261015` | yes | 97.1% (93.4–100.0) | 100.0% (122/122) | 76.8% | 0.100 | 0.021 | 292 / 6 (of 436) | 486 ms | $0.0061 |
| 5 | `openrouter/minimax/minimax-m3.1-flash` | `llm:minimax/minimax-m3.1-flash` | no | 97.0% (93.2–99.5) | 100.0% (127/127) | 83.4% | 0.049 | 0.026 | 386 / 0 (of 436) | 1.53 s | $0.1016 |
| 6 | `openrouter/deepseek/deepseek-v4-flash-0731` | `llm:deepseek/deepseek-v4-flash-0731` | no | 97.8% (96.3–99.0) | 99.2% (132/133) | 82.1% | 0.020 | 0.052 | 382 / 9 (of 436) | 3.12 s | $0.0844 |
| 7 | `openrouter/qwen/qwen3.7-flash` | `llm:qwen/qwen3.7-flash` | no | 92.1% (86.2–97.8) | 98.6% (144/146) | 85.5% | 0.023 | 0.039 | 395 / 5 (of 436) | 15.63 s | $0.0681 |
| 8 | `rules` | `rules` | no | 54.6% (46.9–62.2) | 87.5% (28/32) | 25.0% | 0.273 | 0.388 | 68 / 16 (of 436) | 0.03 ms | $0 (offline) |

* **Accuracy**: the answer is in the gold set; macro-average of the four question families; an unanswered question counts as wrong. 95% CI resamples whole scenarios.
* **Safe-apply precision**: of the answers CleanFrame would act on to change data (p ≥ 0.9; a typo merge goes ahead unless vetoed), the share that were right - with (right/applied). Read it next to coverage: applying nothing is not a score.
* **Coverage@0.9**: of the questions whose right answer changes data, the share changed correctly (macro over families).
* **Cells fixed / corrupted (of possible)**: cells the cleaned output changed to a gold-correct value / to a wrong one, in the columns and schema fields the system was asked about. *Possible* is what perfect answers fix.
* Label-only or uncalibrated systems are scored on the probabilities they report, as given.

For comparison, CleanFrame **without** a decision model (`decide=None`) fixes 68 and corrupts 16 of the same cells (perfect answers fix 436 and corrupt 0).

### By question family

| System | alias: accuracy | alias: wrong / applied | typo merge: accuracy | typo merge: wrong / applied | null token: accuracy | null token: wrong / applied | schema: accuracy | schema: wrong / applied |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `openrouter/z-ai/glm-5.3-flash` | 92.5% | 0 / 50 | 100.0% | 0 / 28 | 100.0% | 0 / 9 | 100.0% | 0 / 36 |
| `openrouter/qwen/qwen3.8-flash` | 91.5% | 0 / 48 | 100.0% | 0 / 28 | 100.0% | 0 / 8 | 100.0% | 0 / 37 |
| `openrouter/xiaomi/mimo-v2.6-flash` | 94.5% | 0 / 53 | 100.0% | 0 / 28 | 95.7% | 0 / 5 | 100.0% | 0 / 35 |
| `openrouter/liquid/d1-ultra` | 99.5% | 0 / 62 | 100.0% | 0 / 28 | 91.3% | 0 / 11 | 97.7% | 0 / 21 |
| `openrouter/minimax/minimax-m3.1-flash` | 96.5% | 0 / 50 | 100.0% | 0 / 28 | 91.3% | 0 / 11 | 100.0% | 0 / 38 |
| `openrouter/deepseek/deepseek-v4-flash-0731` | 91.0% | 1 / 58 | 100.0% | 0 / 28 | 100.0% | 0 / 9 | 100.0% | 0 / 38 |
| `openrouter/qwen/qwen3.7-flash` | 94.5% | 2 / 72 | 100.0% | 0 / 28 | 73.9% | 0 / 9 | 100.0% | 0 / 37 |
| `rules` | 59.4% | 0 / 0 | 87.5% | 4 / 32 | 39.1% | 0 / 0 | 32.6% | 0 / 0 |

### Pending: run with your API key

No numbers are shown for systems nobody has run. Each row below is one command (see [bench/README.md](README.md#running-a-system)); open a PR with the results JSON.

| System | Key | Command |
|---|---|---|
| TypeSafe Jev (direct) | `TYPESAFE_API_KEY` | `python -m bench.cleanbench run --system typesafe/jev-latest` |
| TypeSafe Jev via OpenRouter | `OPENROUTER_API_KEY` | `python -m bench.cleanbench run --system openrouter/typesafe/jev-1.14` |
| Claude (LLM adapter) | `ANTHROPIC_API_KEY` | `python -m bench.cleanbench run --system anthropic/claude-sonnet-4-6` |
| OpenAI (LLM adapter) | `OPENAI_API_KEY` | `python -m bench.cleanbench run --system openai/gpt-4o-mini` |
| Open System One model, self-hosted | `SYSTEMONE_BASE_URL` | `python -m bench.cleanbench run --system systemone/<model>` |

## Held-out split

_Run by the maintainers on submitted systems; the held-out file is never published (see [bench/README.md](README.md#held-out-split))._
