# vn-p4-t3 — fixes for cross-vendor review round 3 (GPT-6.3 Astra via dot)

Implemented by Claude (Gemini weekly quota exhausted). Each finding has a regression test in
`tests/desk/test_memo_generation.py` (section "Cross-vendor review round 3").

| Finding | Fix |
|---|---|
| HIGH memo.py:374 1-char non-numeric account IDs skipped | `_reject_unsupported_account_ids`: memo build fails closed (cannot be redacted without corrupting tier letters) |
| HIGH memo.py:1666 numeric ID = section number flags template heading | PII scan runs on section bodies only, with valid `[n]` markers stripped; template prose requires an account cue before a numeric ID (`numeric_requires_cue`); LLM output still strict |
| HIGH memo.py:1858 rejected_numbers can carry an account ID | `_scrub_diagnostics` on every returned diagnostic list (fallback and insufficient-evidence paths) |
| HIGH memo.py:1058 no regulation sources -> unfiltered retrieval | No regulation docs -> no citations (insufficient evidence); every retained hit must be a regulation source |
| HIGH memo.py:1328 numeric guard not bound to measures | `collect_bound_measure_values` + `_bound_measure_violations`: counts next to "gọi ký quỹ" / "giải chấp" / "thiếu dữ liệu" must equal a value of that measure (total, per exchange, previous) |
| HIGH memo.py:759 unpriced account reads as shortfall reduction | Delta withheld unless the same accounts are unpriced on both sessions; `shortfall_scope` labels priced-only subtotals; memo says "chưa so sánh được" |
| MEDIUM memo.py:691 decisions without session attribution | Linked decisions need a current-session proposal; unlinked need explicit session date; others reported as `unattributed_decision_count` |
| MEDIUM memo.py:478 undated / week-old previous snapshot | Undated rows rejected for the current snapshot; previous snapshot must be the expected previous session (`prev_session_date`, default previous weekday) else comparison unavailable with a reason; current-day/mixed still raise |
| MEDIUM memo.py:570 unknown action counted as no_change but listed | Action normalized once (`action_normalized`), same value for counts and `top_actionable`; `invalid_action_count` |
| MEDIUM memo.py:769 truthiness of "false" | `_parse_bool_flag` strict parse; unparseable flag -> row counted as data missing |
| MEDIUM memo.py:1202 default retriever disables embeddings | `_default_memo_retriever`: Gemini query embeddings when a key exists (retriever already degrades to BM25 per query) |
| MEDIUM memo.py:1368 citation existence only | `_CLAIM_SUPPORT_TOPICS`: eligibility / maintenance-ratio / force-sell claims must cite a passage about that topic |
| MEDIUM memo.py:1409 any 1205/QĐ-UBCK passage = eligibility | Selected by passage content (`_ELIGIBILITY_PASSAGE_RE`), never by document number |
| MEDIUM memo.py:1570 4 dp facts printed at 2 dp | `_fmt_bn` prints the facts' precision (min 2 dp); 1 million VND shows as 0.001 tỷ VND |

Also carries the identical `tests/desk/test_workflow.py` / `test_pipeline.py` changes of `vn-fix-desk-pg`
(5 pre-existing PostgreSQL desk test failures) so this branch's gate runs the desk DB tests; they
disappear on rebase once that fix is on main.

## Results (local PostgreSQL 16, DESK_TEST_DATABASE_URL set)
- `pytest -q`: 637 passed, 0 failed.
- `python scripts/secret_scan.py`: OK - 0 findings in 559 tracked file(s).
