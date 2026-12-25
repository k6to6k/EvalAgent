# Test asset configuration (R5)

No production or test module hard-codes a machine-specific absolute path.  The
tests that need the historical FastGPT shared database or external KB/model
assets use environment variables and **skip with a clear reason** when the
asset is absent; they never silently fall back to a different database.

| Variable | Used by | Meaning |
|---|---|---|
| `OPENKB_EVAL_FASTGPT_HISTORY_DB` | `test_p05_anchor_and_live_wiring.py`, `test_p06_comparability_and_ingest.py`, `test_b_local_alignment_r2.py` | Read-only copy of the FastGPT shared history DB (`shared_v13.sqlite3`) used for T0/T2 and 0010/0013 checks. |
| `OPENKB_EVAL_TEST_ASSET_ROOT` | `tests/support/__init__.py` | Optional asset root containing `kb/` and `models/` (defaults to repo root). |
| `OPENKB_EVAL_PROBE_TOKEN` / `OPENKB_EVAL_PROBE_SERVICE_TOKEN` / `OPENKB_EVALAGENT_PROBE_TOKEN` | probe client / metrics runner / live services | Token env compatibility; explicit token/env hierarchy is documented in `03_验证记录/U3_U4`. |

## FastGPT history copy used for this round

The raw database is external/read-only and is not shipped in the handoff.  A
copy with known hashes is kept outside the handoff under
`_b_local_alignment_1222/inputs/data/eval/agent_input/shared_v13.sqlite3`
(the SHA256 is recorded in `02_inputs/SHA256SUMS.txt`).  To run the history
tests:

```powershell
$env:OPENKB_EVAL_FASTGPT_HISTORY_DB = '<read-only copy of shared_v13.sqlite3>'
python -B -m pytest -q tests/unit/evolve/test_p06_comparability_and_ingest.py `
  tests/unit/evolve/test_b_local_alignment_r2.py
```

Without the variable, the history-dependent tests skip.  The new real
FastGPT runs (`RUN-20261221-0010`, `RUN-20261221-0013`) are in the copied
report store; `scripts/acceptance/b_local_alignment_evidence.py` reads both
databases read-only and emits counts/reasons only (no raw question/answer or
document text).

## External KB/models

`OPENKB_EVAL_TEST_ASSET_ROOT` can point at a directory whose `kb/wiki_zh`,
`kb/demo_kb` and `models/bge-base-zh-v1.5` are the same frozen assets described
by the previous handoff (`asset_manifest.json`).  Tests that need them skip
when the asset root is absent; no absolute `D:\...` path is required.
