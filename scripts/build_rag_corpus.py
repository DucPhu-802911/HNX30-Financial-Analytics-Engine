"""Extract the regulation corpus from downloaded PDFs/HTML into data/rag/text/*.txt (+ sources.json).

Usage:
    python scripts/build_rag_corpus.py --raw-dir <folder with the downloaded files>

The raw files themselves are not committed (they are re-downloadable from the URLs in sources.json);
the extracted text is, so the index can be rebuilt and audited without network access.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import sys

_REPO = Path(__file__).resolve().parent.parent
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from rag.corpus import INTERNAL_DOCS, REGULATIONS, TEXT_DIR, extract_source, write_sources_json  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument(
        "--only",
        nargs="+",
        help="Extract only these regulation doc_ids (leave existing text snapshots untouched)",
    )
    args = parser.parse_args()
    TEXT_DIR.mkdir(parents=True, exist_ok=True)
    if args.only:
        by_id = {src.doc_id: src for src in REGULATIONS}
        unknown = sorted(set(args.only) - set(by_id))
        if unknown:
            raise SystemExit(f"Unknown regulation doc_id(s): {', '.join(unknown)}")
        targets = [by_id[doc_id] for doc_id in args.only]
    else:
        targets = list(REGULATIONS)
    for src in targets:
        text = extract_source(src, args.raw_dir)
        header = f"# {src.title} ({src.doc_number})\n# Nguồn: {src.url}\n# Truy cập: {src.accessed}\n\n"
        (TEXT_DIR / f"{src.doc_id}.txt").write_text(header + text + "\n", encoding="utf-8", newline="\n")
        print(f"{src.doc_id:24s} {len(text):>8,} chars")
    if not args.only:
        for src in INTERNAL_DOCS:  # snapshot: the index must not drift when the daily report is regenerated
            (TEXT_DIR / f"{src.doc_id}.txt").write_text(
                extract_source(src, None) + "\n", encoding="utf-8", newline="\n"
            )
            print(f"{src.doc_id:24s} snapshot")
    write_sources_json()
    print(f"[OK] {len(targets)} regulations -> {TEXT_DIR}")


if __name__ == "__main__":
    main()
