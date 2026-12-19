# RAG Retrieval Evaluation

Labelled set: **35** Vietnamese/English questions about margin trading, price bands, trading rules, the Securities Law and the platform's own methodology (`data/rag/eval/questions.jsonl`). Relevance is labelled at article/section level.
Index: **597** chunks, `gemini-embedding-001` (768d), corpus hash `1c4ce8a8f73af405`.

| Retriever | Hit@1 | Hit@3 | Hit@5 | MRR@10 | p50 latency (ms) |
|---|---:|---:|---:|---:|---:|
| BM25 (syllable uni+bigrams, diacritic folding) | 62.9% | 71.4% | 74.3% | 0.681 | 1.5 |
| Dense vector (Qdrant, cosine) | 88.6% | 100.0% | 100.0% | 0.938 | 4.9 |
| Hybrid (Reciprocal Rank Fusion) | 68.6% | 80.0% | 88.6% | 0.767 | 5.4 |

Latency excludes the query-embedding API call (cached vectors); it measures local ranking only.

## Per-question rank of the first relevant chunk (— = not in top 10)

| # | Topic | Question | bm25 | vector | hybrid |
|---|---|---|---:|---:|---:|
| q01 | margin | Giao dịch ký quỹ chứng khoán được định nghĩa như thế nào? | 8 | 1 | 3 |
| q02 | margin | Công ty chứng khoán được cho vay ký quỹ tối đa bao nhiêu so với vốn chủ sở hữu? | 1 | 1 | 1 |
| q03 | margin | Những loại chứng khoán nào đủ điều kiện để mua bằng tiền vay ký quỹ? | — | 2 | 7 |
| q04 | margin | Tỷ lệ ký quỹ ban đầu tối thiểu mà nhà đầu tư phải đáp ứng là bao nhiêu? | 1 | 1 | 1 |
| q05 | margin | Khi tỷ lệ ký quỹ của khách hàng giảm xuống dưới mức duy trì thì công ty chứng khoán phải làm gì? | 1 | 1 | 1 |
| q06 | margin | Nếu nhà đầu tư không nộp thêm tiền khi bị call margin, tài sản thế chấp bị xử lý ra sao? | 1 | 1 | 1 |
| q07 | margin | Hợp đồng mở tài khoản giao dịch ký quỹ cần có những nội dung bắt buộc nào? | 1 | 1 | 1 |
| q08 | margin | Nhà đầu tư nước ngoài có được phép giao dịch ký quỹ tại Việt Nam không? | 1 | 1 | 1 |
| q09 | margin | Một nhà đầu tư được mở bao nhiêu tài khoản ký quỹ tại mỗi công ty chứng khoán? | 3 | 3 | 3 |
| q10 | margin | Thời hạn khoản vay ký quỹ, lãi suất và cách tính tiền lãi được quy định thế nào? | 1 | 1 | 1 |
| q11 | margin | Ai lựa chọn và công bố danh sách cổ phiếu được phép giao dịch ký quỹ? | 1 | 1 | 1 |
| q12 | margin | Công ty chứng khoán có nghĩa vụ báo cáo gì về hoạt động cho vay ký quỹ? | 1 | 1 | 1 |
| q13 | price_band | Biên độ dao động giá cổ phiếu trong ngày trên sàn HOSE là bao nhiêu? | 1 | 2 | 2 |
| q14 | price_band | Cổ phiếu niêm yết trên Sở giao dịch Hà Nội được phép tăng giảm tối đa bao nhiêu phần trăm mỗi phiên? | — | 1 | 8 |
| q15 | price_band | bien do gia ngay giao dich dau tien cua co phieu moi niem yet tren HOSE | 1 | 1 | 1 |
| q16 | price_band | Giá trần và giá sàn của một mã cổ phiếu được tính như thế nào? | 1 | 1 | 1 |
| q17 | trading | Giá tham chiếu của cổ phiếu được xác định ra sao? | 1 | 1 | 1 |
| q18 | trading | Các phiên giao dịch trong ngày tại HOSE diễn ra vào những khung giờ nào? | — | 1 | 4 |
| q19 | trading | Một lô chẵn cổ phiếu trên HOSE gồm bao nhiêu cổ phiếu và bước giá là bao nhiêu? | 2 | 1 | 1 |
| q20 | trading | Trên HOSE có những loại lệnh nào như ATO, ATC, LO, MP? | 1 | 1 | 1 |
| q21 | trading | Lệnh MTL, MOK, MAK được dùng trong phiên nào trên sàn HNX? | 1 | 1 | 1 |
| q22 | trading | Chu kỳ thanh toán giao dịch chứng khoán trên HNX là bao lâu? | — | 1 | 4 |
| q23 | trading | Giao dịch cổ phiếu lô lẻ tại HNX được quy định như thế nào? | 1 | 1 | 1 |
| q24 | trading | Cơ chế ngắt mạch thị trường chứng khoán là gì? | 1 | 1 | 1 |
| q25 | trading | Nhà đầu tư được mua và bán cùng một mã trong ngày (T+0) khi nào? | 5 | 2 | 4 |
| q26 | trading | Short selling có bảo đảm được quy định ra sao ở Việt Nam? | — | 1 | 2 |
| q27 | law | Luật Chứng khoán 2019 nghiêm cấm những hành vi nào trong hoạt động chứng khoán? | 2 | 1 | 1 |
| q28 | internal | What bad-event label is used to validate the margin risk scorecard out of sample? | 1 | 1 | 1 |
| q29 | internal | Sáu yếu tố rủi ro dùng để tính điểm rủi ro ký quỹ là những yếu tố nào? | — | 1 | — |
| q30 | internal | ADTV 20 ngày được tính từ dữ liệu nào trong hệ thống? | 6 | 1 | 1 |
| q31 | internal | Dòng dữ liệu OHLCV sai được đưa vào quarantine theo những quy tắc kiểm tra nào? | — | 1 | 6 |
| q32 | margin | Theo Quyết định 1205/QĐ-UBCK, khi nào công ty niêm yết vi phạm pháp luật về thuế hoặc bị khởi tố bị can thì chứng khoán không đủ điều kiện giao dịch ký quỹ? | 1 | 1 | 1 |
| q33 | disclosure | Thời hạn công bố báo cáo tài chính năm đã kiểm toán và báo cáo tài chính bán niên đã soát xét của tổ chức niêm yết là bao lâu? | 1 | 1 | 1 |
| q34 | disclosure | Tổ chức niêm yết phải công bố thông tin bất thường trong thời hạn 24 giờ khi xảy ra những sự kiện nào? | 1 | 1 | 1 |
| q35 | trading | Thông tư 68/2024/TT-BTC sửa đổi quy định về giao dịch mua cổ phiếu không yêu cầu có đủ tiền khi đặt lệnh của nhà đầu tư tổ chức nước ngoài như thế nào? | 1 | 1 | 1 |

## Daily Risk Memo Evaluation

6 real trading days (`data/rag/eval/memo_eval_days.jsonl`), mode **offline** (`scripts/eval_memo.py`, run 2026-12-19 22:47). Inputs come from the EOD pipeline dry run (committed full-market data, official lists, disclosures, synthetic 5,000-account book); expected facts are computed independently from the committed CSVs at each date.

| Metric | Value |
|---|---:|
| Numeric grounding pass rate | 100% |
| Citation precision (cited refs that are regulations) | 100% |
| Expected regulation recall | 60% |
| Section completeness | 100% |
| Fact recall (fact in memo facts and stated in text) | 100% |
| Fallback rate | 0% |
| PII leaks | 0 |
| Memo build latency median / max | 125.0 ms / 219.0 ms |

| Day | Source | Grounding | Citation precision | Regulation recall | Fact recall | Cited documents |
|---|---|---|---:|---:|---:|---|
| 2024-01-05 | deterministic_template | pass | 100% | 60% | 100% | qd1205_2017_ubck, qd87_2017_ubck, tt120_2020 |
| 2024-04-03 | deterministic_template | pass | 100% | 60% | 100% | qd87_2017_ubck, tt120_2020, tt96_2020 |
| 2024-09-05 | deterministic_template | pass | 100% | 60% | 100% | qd87_2017_ubck, tt120_2020, tt96_2020 |
| 2025-01-08 | deterministic_template | pass | 100% | 60% | 100% | qd1205_2017_ubck, qd87_2017_ubck, tt120_2020 |
| 2025-04-03 | deterministic_template | pass | 100% | 60% | 100% | qd87_2017_ubck, tt120_2020, tt96_2020 |
| 2026-03-31 | deterministic_template | pass | 100% | 60% | 100% | qd87_2017_ubck, tt120_2020, tt96_2020 |

Offline mode only: the Gemini drafting path is off by default (`memo.llm_enabled: false`), so no live numbers are reported. The committed marginability model was trained on list labels announced up to 2026-10-08, so its scores are withheld from every evaluated session (proposals are built without model scores, never with a model that saw later labels). The synthetic book is stressed: most accounts are in warning on every evaluated day, so the call figures test grounding, not realism.

## Live agent evaluation (Gemini, free tier)

10 questions mixing data tools and regulation search (`scripts/eval_agent_live.py`, run 2026-12-06 06:42, models: gemini-flash-lite-latest).

| Metric | Value |
|---|---:|
| Numeric-guard pass rate (final answers) | 100% |
| Answers fixed by the one repair turn | 1 |
| Answers replaced by the deterministic fallback | 0 |
| Tool-selection accuracy (all required tools called) | 100% |
| Citation rate when a regulation was needed | 100% |
| Median / max end-to-end latency | 2.875 s / 3.43 s |
| Median tokens per answer (prompt + output) | 3873.5 |
| API errors | 0 |

| Question | Tools called | Guard | Citations | Latency |
|---|---|---|---:|---:|
| Hạn mức cho vay giao dịch ký quỹ của công ty chứng khoán được quy định thế nào? | search_regulations | PASS | 4 | 3.29 s |
| Biên độ dao động giá trên HNX là bao nhiêu và văn bản nào quy định? | search_regulations | PASS | 4 | 2.83 s |
| Nhà đầu tư nước ngoài có được giao dịch ký quỹ không? | search_regulations | PASS | 4 | 2.91 s |
| Top 5 mã rủi ro cao nhất trên sàn HNX hôm nay và tỷ lệ ký quỹ đề xuất? | top_risk | PASS | 0 | 2.62 s |
| Điểm rủi ro và hạng của HPG là bao nhiêu, yếu tố nào chi phối? | get_scorecard | PASS | 0 | 2.46 s |
| Nếu thị trường giảm 15% kèm 3 phiên khóa sàn thì bao nhiêu tài khoản bị call margin? | run_stress_test | PASS | 0 | 3.35 s |
| Hôm nay có những cảnh báo rủi ro mức HIGH nào? | get_alerts | PASS | 0 | 2.84 s |
| SHS đang ở hạng nào, và theo quy định chứng khoán nào được phép giao dịch ký quỹ? | get_scorecard, search_regulations | PASS | 4 | 3.43 s |
| What is the daily price limit on HOSE, and how many accounts are force-sold in a 10% market drop? | search_regulations, run_stress_test | PASS | 4 | 3.09 s |
| Tỷ lệ ký quỹ ban đầu tối thiểu là bao nhiêu? | search_regulations | PASS | 4 | 2.84 s |
