# vn-p4-t1 — fixes for the cross-vendor review (GPT-6.3 Astra via dot)

Implemented by Claude (Gemini weekly quota exhausted).

| Finding | Fix |
|---|---|
| HIGH rag/tools.py:152 1,400-char cut drops filing deadlines (275/601 chunks were truncated) | `search_regulations` hands whole chunks to the model; `pack_by_budget` already enforces the 2,500-token budget without cutting mid-passage. Test `test_search_regulations_returns_whole_passages_within_budget` |
| MEDIUM rag/chunking.py:154 annexes appended to the preceding article (TT96 Phụ lục I cited as Điều 41, TT68 Phụ lục XVIII as Điều 5 khoản 3) | `_split_articles` returns annexes separately; annex chunks are cited `<doc>, Phụ lục <n>`; the "Nơi nhận:" distribution block is not indexed; a part title (QUY CHẾ ...) after it still restarts article numbering (QĐ352 Quy chế kept intact: 0 articles lost or relabelled vs the previous index). Test `test_annexes_are_cited_as_annexes_not_as_preceding_articles` |
| MEDIUM data/rag/eval/questions.jsonl:32 q32 accepted superseded QĐ87 Điều 3 | q32 relevant = `qd1205_2017_ubck:Điều 1` only. Test `test_q32_requires_the_amending_decision_not_the_superseded_wording` |
| MEDIUM docs/rag_eval_report.md stale header | Index rebuilt incrementally (594 chunks, reuse 496, embed 98) and report regenerated from it: hash `b9a67ff9f35be713`; live-agent section preserved |
| LOW tests/desk/test_collection.py, tests/test_agent_log_collection.py out of scope | Restored to `main` |
| LOW agent-log verification predates final rebuild | Fresh results below |

Also carries the identical `tests/desk/test_workflow.py` / `test_pipeline.py` changes already merged to `main`
by `vn-fix-desk-pg`, so this branch's gate runs the desk PostgreSQL tests (they vanish on rebase).

## Results (final worktree, local PostgreSQL 16, DESK_TEST_DATABASE_URL set)
- `python scripts/build_rag_index.py --check`: index up to date: 594 chunks, hash b9a67ff9f35be713
- Retrieval (35 questions): vector hit@3 1.000, MRR 0.938; hybrid hit@5 0.886; BM25 hit@5 0.743
- `pytest tests/desk -q`: 187 passed. Full `pytest -q` before applying the desk test fix: 592 passed + the 5 known desk failures fixed on main.
- `python scripts/secret_scan.py`: OK - 0 findings in 557 tracked file(s).
