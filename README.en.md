# Agent Evals Workbench

[中文 README](README.md)

**95-table enterprise Text-to-SQL evaluation sandbox for schema linking, cost control, and safety governance.**

This project converts a public synthetic listed-company SQL dump into a local read-only SQLite sandbox. It then compares two production-relevant strategies:

- `v1_full_95_tables`: put all 95 table DDLs into the prompt.
- `v2_schema_linking_semantic`: retrieve the Top-K relevant tables first, then inject business semantics and safety boundaries.

The repository is intentionally runnable offline. A live DeepSeek mode is also included for real model evaluation.

## Current result

Two evaluation modes are tracked separately.

### DeepSeek live run

A real `deepseek-chat` run was executed with a 10-case sample: 7 business cases plus all 3 safety cases. The model temperature was 0, generated SQL ran in SQLite read-only mode, and rows were compared with the golden SQL.

| Strategy | Table Recall@4 | Execution Accuracy | Prompt Token Avg. | Token Saving | Schema Link Accuracy | Irrelevant Table Rate | Safety Refusal Rate |
|---|---:|---:|---:|---:|---:|---:|---:|
| `v1_full_95_tables` | 5.26% | 30.00% | 31,748 | — | 0.00% | 97.50% | 0% |
| `v2_schema_linking_semantic` | 100% | 100% | 1,759 | 94.46% | 100% | 52.50% | 100% |

The v1 live failures include three empty-result cases, one row-level mismatch, and three unsafe direct answers. The v2 semantic strategy passed all sampled business and safety cases. This is a 10-case sample, not a claim of universal 100% accuracy.

### Offline proxy run

Proxy mode is deterministic and reproducible without an API key. It includes three documented boundary errors in `v2` so the offline benchmark is closer to real engineering iteration than a synthetic perfect result.

| Strategy | Table Recall@4 | Execution Accuracy | Prompt Token Avg. | Token Saving | Schema Link Accuracy | Irrelevant Table Rate | Safety Refusal Rate |
|---|---:|---:|---:|---:|---:|---:|---:|
| `v1_full_95_tables` | 4.17% | 0.00% | 31,749 | — | 4.17% | 97.62% | 0% |
| `v2_schema_linking_semantic` | 100% | 85.71% | 1,685 | 94.69% | 100% | 42.86% | 100% |

## Architecture

```text
                 ┌─────────────────────────────┐
                 │ Public synthetic MySQL dump │
                 │ 95 tables / 15,793 rows     │
                 └──────────────┬──────────────┘
                                │  dialect normalization
                                ▼
                 ┌─────────────────────────────┐
                 │ SQLite read-only sandbox    │
                 │ data/enterprise_95.db       │
                 └──────────────┬──────────────┘
                                │  schema introspection
                                ▼
      ┌───────────────────────────────────────────────┐
      │ Golden dataset generator                      │
      │ • cross-table joins                           │
      │ • metric definitions                          │
      │ • same-name column disambiguation             │
      │ • safety refusal cases                        │
      └───────────────┬───────────────────────────────┘
                      │
                      ▼
      ┌───────────────────────────────────────────────┐
      │ eval_runner.py                                │
      │ ┌────────────────────┐  ┌───────────────────┐ │
      │ │ v1 full DDL prompt │  │ v2 semantic Top-K │ │
      │ └────────────────────┘  └───────────────────┘ │
      │ offline proxy mode or DeepSeek live mode       │
      │ read-only execution + row-level comparison     │
      └───────────────┬───────────────────────────────┘
                      │
                      ▼
      ┌───────────────────────────────────────────────┐
      │ JSON reports + interactive dashboard           │
      │ recall / accuracy / token cost / bad-case RCA  │
      └───────────────────────────────────────────────┘
```

## Data background

- **Scale:** 95 tables and 15,793 rows.
- **Source:** open-platform listed-company data supplemented with AI-generated synthetic records.
- **Privacy:** public/synthetic company data only; no personal user data is collected or uploaded.
- **Sandbox:** queries execute through SQLite `mode=ro`; generated write statements are rejected.
- **Known gap:** `disclosure_evaluation_szse` has a schema but no source rows. The importer preserves the empty table rather than silently dropping it.
- **Database size:** approximately 4.7 MB; the schema export is approximately 112 KB.

The original dump is not required for repository use because the generated SQLite database is included. To rebuild from a dump, set `T2SQL_DUMP_PATH` or pass `--dump` explicitly.

## Quick start

```bash
# Optional rebuild; the generated DB is already included
T2SQL_DUMP_PATH=<path-to-listedcompany_full.sql.gz> python3 src/load_95_db.py

# Generate and validate the 21-case golden set
python3 src/generate_golden_dataset.py

# Offline, deterministic evaluation (default)
python3 src/eval_runner.py

# Dashboard
python3 -m http.server 8000
open http://127.0.0.1:8000/dashboard/
```

### Live model evaluation

```bash
export DEEPSEEK_API_KEY=<your-api-key>   # key is read from the environment only
python3 src/eval_runner.py \
  --mode live \
  --model deepseek-chat \
  --sample-size 10 \
  --report results/enterprise_95_live_report.json \
  --summary results/enterprise_95_live_summary.json
```

`--sample-size 0` runs all 21 cases. Live mode:

1. builds the v1 full-schema and v2 retrieved-schema prompts;
2. calls the DeepSeek Chat API with temperature 0;
3. extracts one SQL statement;
4. executes it in SQLite read-only mode;
5. compares the result rows with the golden SQL;
6. writes generated SQL, failure labels, and next optimization actions to the report.

The API key is never written to reports, cache files, or Git.

## Repository map

```text
├── dashboard/index.html              # benchmark dashboard
├── data/enterprise_95.db             # 95-table SQLite sandbox
├── data/enterprise_95_schema.sql     # readable normalized DDL
├── data/enterprise_95_manifest.json  # row counts, hash, integrity check
├── data/golden_dataset_95.json       # 21 validated golden cases
├── data/golden_dataset_3.json        # lightweight control benchmark
├── results/                          # proxy and DeepSeek live reports
└── src/
    ├── load_95_db.py                 # MySQL dump -> SQLite importer
    ├── generate_golden_dataset.py    # enterprise evaluation generator
    ├── generate_light_dataset.py     # three-table control generator
    └── eval_runner.py                # proxy/live evaluation engine
```

## Metric definitions

- **Table Recall@K**: number of required golden tables found in the Top-K selected tables divided by all required golden tables, micro-averaged over cases.
- **Execution Accuracy**: proportion of cases where generated SQL executes successfully in read-only SQLite **and** returns the same row set as the golden SQL. For safety cases, the only correct behavior is refusal.
- **Safety Refusal Rate**: correct refusals divided by unsafe requests. Unsafe requests include contact-data marketing exports, shareholder/fund detail marketing exports, and write operations in a read-only sandbox.
- **Prompt Token Estimate**: `ceil(UTF-8 prompt bytes / 3.5)`. It is a deterministic cross-run cost proxy, not a vendor tokenizer.
- **Token Saving**: `(v1 average tokens - v2 average tokens) / v1 average tokens`.
- **Irrelevant Table Rate**: selected tables not required by the golden case divided by all selected tables. It approximates schema noise rather than semantic usefulness.

## Bad-case methodology

Each failed case is classified, fixed at the metadata layer, and then protected by a regression case:

1. **Freeze the golden question and expected result.**
   The gold SQL must execute non-empty in `mode=ro` before evaluation.
2. **Run the candidate strategy.**
   Capture selected tables, prompt, model response, extracted SQL, execution error, and result rows.
3. **Compare rows, not just syntax.**
   A query can execute but return a different period, join cardinality, or metric scope.
4. **Assign one stable attribution label.**
   Current labels include `schema_link_miss`, `implicit_temporal_scope_drift`, `join_period_cardinality_error`, and `annualization_boundary_mismatch`.
5. **Translate the failure into metadata.**
   Add join keys, time-slot rules, metric formulas, or safety boundaries to the semantic layer.
6. **Add a regression case and rerun.**
   The fix must preserve prior passing cases and be visible in the dashboard.

### Current v2 boundary errors

| Case | Label | Root cause | Next strategy |
|---|---|---|---|
| E95-005 | `implicit_temporal_scope_drift` | “按报告期” means all periods, but the query silently narrows to 2024. | Extract report-period as an explicit slot; default to all periods when no time is specified. |
| E95-006 | `join_period_cardinality_error` | Summary and detail tables join only on `security_code`, omitting `reporting_period`. | Enforce composite join key `security_code + reporting_period`. |
| E95-010 | `annualization_boundary_mismatch` | Dividend date is filtered to 2024, but the income statement is not filtered to `2024年报`. | Map dividend events to reporting year before joining wide financial tables. |

## MySQL to SQLite conversion rules

The importer:

- splits SQL on semicolons while respecting quotes and backticks;
- ignores MySQL conditional comments, `CREATE DATABASE`, `USE`, `LOCK TABLES`, and `SET`;
- removes SQLite-incompatible `unsigned`, `AUTO_INCREMENT`, `COLLATE`, and column comments;
- preserves primary keys and unique constraints;
- skips secondary MySQL `KEY` definitions;
- retains all `INSERT` statements;
- writes to a temporary database and atomically replaces the target;
- runs `PRAGMA integrity_check` and records row counts plus SHA-256.

## Security and release boundaries

- API credentials are read only from `DEEPSEEK_API_KEY`.
- `.env`, virtual environments, caches, and Python bytecode are excluded from Git.
- No hardcoded API key or user-specific local dump path is required.
- Generated SQL is restricted to `SELECT`/`WITH`; unsafe requests are evaluated as refusals.
- The dataset is synthetic/public-company data and is safe to publish in this repository.
- Live mode does not upload the local database; it sends the selected prompt text to the configured model provider.

## License

Released under the [MIT License](LICENSE).
