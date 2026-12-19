"""Legal-structure-aware chunking with citation metadata.

* Vietnamese legal texts: one chunk per `Điều N.`; long articles are split on clause boundaries
  (`1.`, `2.` ...) and every part repeats the article header, so a retrieved chunk is self-contained.
  A line counts as an article heading only when its number continues the sequence (N = previous + 1),
  so in-text references such as "theo quy định tại Điều 9." never open a fake article.
  A promulgating decision (Điều 1-3) followed by the regulation it issues ("QUY CHẾ ...", restarting at
  Điều 1) becomes two parts, cited as "87/QĐ-UBCK, Quyết định, Điều 1" / "87/QĐ-UBCK, Quy chế, Điều 9".
* Section-numbered summaries (HOSE/HNX trading rules): split on top-level `1.` / `2.` sections.
* Markdown (internal docs): split on `#`/`##`/`###` headings.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import re
from typing import Dict, List, Optional, Sequence, Tuple

MAX_CHARS = 1800      # ~480 tokens of Vietnamese (measured ~3.75 chars/token with Gemini)
MIN_CHARS = 120       # fragments shorter than this are merged into the previous chunk

_ARTICLE = re.compile(r"^\s*Điều\s+(\d+)([a-zđ]?)\s*\.\s*(.*)$")
_CHAPTER = re.compile(r"^\s*(Chương\s+[IVXLCDM\d]+)\b[\s.:-]*(.*)$", re.IGNORECASE)
# "29. Môi giới ..." or a bare "29." line whose term follows on the next line (Luật Chứng khoán Điều 4).
_CLAUSE = re.compile(r"^\s*(\d{1,2})\.(?:\s+\S|\s*$)")
_AMEND_CLAUSE = re.compile(r"^\s*(\d{1,2})\.\s+(?:Sửa đổi|Bổ sung|Bãi bỏ|Thay thế)\b")
_QUOTED_ARTICLE = re.compile(r'^\s*[“"]\s*Điều\s+\d+[a-zđ]?\s*\.')
_SUB_CLAUSE = re.compile(r'^\s*[“"]?\s*(\d{1,2})\.\s+\S')
# "Phụ lục số 1 : Mẫu ..." / "Phụ lục số 2. Mẫu ..." are annex headings; "Phụ lục số 01 của Quy chế này."
# (a wrapped in-text reference) is not, so the numbered form needs ":"/"." or end of line after it.
_ANNEX_NUMBERED = r"Phụ lục\s+số\s+\d+\s*(?:[:.]|$)"
_ANNEX_START = re.compile(rf"^\s*(?:Nơi nhận:|{_ANNEX_NUMBERED}|Phụ lục\s+[IVXLCDM\d]+\s*(?:[:.\-–]|$)|PHỤ LỤC\b)")
_ANNEX_LABEL = re.compile(r"^\s*(?:Phụ lục|PHỤ LỤC)\s*(?:số\s+)?([IVXLCDM]+|\d+)?\b")
_LETTER_ITEM = re.compile(r"^\s*[a-zđ]\)\s")
_LEADIN_MAX = 500      # lead-ins up to this size fit the normal budget
_LEADIN_EXTRA = 150    # longer lead-ins (e.g. TT96 Điều 33 khoản 1, ~1500 chars) may stretch the chunk by this much
_LEADIN_MIN_ITEM = 250
_LEADIN_HARD_EXTRA = 190  # absolute stretch for lead-in + one whole item (header included: <= MAX_CHARS + 200)
_SECTION = re.compile(r"^\s*(\d{1,2})\.\s+(\S.*)$")
_MD_HEADING = re.compile(r"^(#{1,3})\s+(.*)$")
_PART_TITLE = re.compile(r"^\s*(QUY CHẾ|QUY ĐỊNH|ĐIỀU LỆ|PHỤ LỤC)\b")

Article = Tuple[int, str, str, str, List[str], int, str]  # no, suffix, title, chapter, body, part, part_label


@dataclass
class Chunk:
    chunk_id: str
    doc_id: str
    text: str                 # text that is embedded / BM25-indexed (header + body)
    citation: str             # human citation, e.g. "87/QĐ-UBCK, Quy chế, Điều 9, khoản 1–3"
    article: Optional[str] = None
    article_title: Optional[str] = None
    clauses: Optional[str] = None
    chapter: Optional[str] = None
    section: Optional[str] = None

    def to_dict(self) -> Dict[str, Optional[str]]:
        return asdict(self)


def _strip_source_header(text: str) -> str:
    return "\n".join(l for l in text.splitlines() if not l.startswith("# Nguồn:") and not l.startswith("# Truy cập:"))


def _split_articles(lines: Sequence[str]) -> Tuple[List[str], List[Article], List[Tuple[str, List[str]]]]:
    """Split into preamble, articles and annexes.

    Annexes ("Phụ lục I", the "Nơi nhận:" distribution block that precedes them) are NOT appended to
    the preceding article: they used to be cited as e.g. "Điều 41" / "Điều 5, khoản 3". An annex that
    turns out to restart article numbering ("Điều 1." under a PHỤ LỤC part title) falls back to the
    existing part logic.
    """
    preamble: List[str] = []
    articles: List[Article] = []
    annexes: List[Tuple[str, List[str]]] = []
    in_annex = False
    awaiting_chapter_title = False
    last_no = 0
    chapter = pending_chapter = ""
    part, part_label, pending_part = 0, "", ""
    for line in lines:
        if articles and _ANNEX_START.match(line):
            lm = _ANNEX_LABEL.match(line)
            if not lm and in_annex and annexes and annexes[-1][0] != "Nơi nhận":
                # "Nơi nhận:" inside an annex belongs to that annex's form (recipients, signature
                # block), not to the decision's distribution list: keep it in the annex.
                annexes[-1][1].append(line)
                continue
            if lm:
                num = lm.group(1)
                num = str(int(num)) if num and num.isdigit() else num
                label = f"Phụ lục {num}" if num else "Phụ lục"
                annexes.append((label, [line]))
                if not pending_part or pending_part.startswith("Phụ lục"):
                    # If articles restart (Điều 1) inside this annex it is regulation text cited as
                    # "<doc>, Phụ lục II, Điều 1"; each new annex heading replaces the previous annex
                    # label, and a later upper-case title (QUY CHẾ ...) may refine it.
                    pending_part = label
                    pending_chapter = ""
            else:
                annexes.append(("Nơi nhận", [line]))  # distribution list: kept out of articles, not indexed
            in_annex = True
            continue
        if in_annex:
            # Once an attached regulation has begun (part title seen), its chapter headings are
            # structure, not annex text: keep them for the restarted articles.
            if pending_part and not pending_part.startswith("Phụ lục"):
                cm_a = _CHAPTER.match(line)
                if cm_a and len(line) < 160:
                    pending_chapter = " ".join(p for p in (cm_a.group(1).strip(), cm_a.group(2).strip()) if p)
                    awaiting_chapter_title = not cm_a.group(2).strip()
                    annexes[-1][1].append(line)
                    continue
                if awaiting_chapter_title and len(line) < 400 and line.strip().upper() == line.strip() \
                        and not _ARTICLE.match(line):
                    pending_chapter = f"{pending_chapter} {line.strip()}"
                    annexes[-1][1].append(line)
                    continue
                awaiting_chapter_title = False
            # A part title ("QUY CHẾ ...") inside an annex/distribution block announces a new body of
            # articles (e.g. a decision followed by the regulation it issues): remember it.
            pt = _PART_TITLE.match(line)
            if pt and line.strip().upper() == line.strip() and pt.group(1) != "PHỤ LỤC" and (pending_part == "" or pending_part.startswith("Phụ lục")):
                pending_part = {"QUY CHẾ": "Quy chế", "QUY ĐỊNH": "Quy định", "ĐIỀU LỆ": "Điều lệ"}[pt.group(1)]
                pending_chapter = ""
            am = _ARTICLE.match(line)
            if am and int(am.group(1)) == 1 and pending_part:
                # Articles restart inside a PHỤ LỤC part: it is regulation text, not a form annex.
                if annexes and annexes[-1][0] != "Nơi nhận" and len(annexes[-1][1]) <= 3:
                    annexes.pop()
                in_annex = False
            else:
                annexes[-1][1].append(line)
                continue
        m = _ARTICLE.match(line)
        if m:
            no = int(m.group(1))
            restart = no == 1 and last_no >= 1 and bool(pending_part)
            if restart:
                if all(a[5] == 0 and not a[6] for a in articles):
                    articles[:] = [a[:6] + ("Quyết định",) for a in articles]
                part, part_label, pending_part = part + 1, pending_part, ""
                chapter = ""  # pending_chapter holds a chapter declared after the part title, if any
            if restart or no == last_no + 1 or (last_no == 0 and no == 1) or (m.group(2) and no == last_no):
                last_no = no
                chapter = pending_chapter or chapter
                articles.append((no, m.group(2), m.group(3).strip(), chapter, [], part, part_label))
                continue
        # Keep the FIRST title after the last article ("QUY CHẾ ..."), not a later chapter title
        # such as "QUY ĐỊNH CHUNG".
        # (A title line right after "Chương N" is the chapter's title, never a new part.)
        if articles and not pending_part and not awaiting_chapter_title and _PART_TITLE.match(line) \
                and line.strip().upper() == line.strip():
            pending_part = {"QUY CHẾ": "Quy chế", "QUY ĐỊNH": "Quy định", "ĐIỀU LỆ": "Điều lệ",
                            "PHỤ LỤC": "Phụ lục"}[_PART_TITLE.match(line).group(1)]
            pending_chapter = ""
        cm = _CHAPTER.match(line)
        if cm and len(line) < 160:
            pending_chapter = " ".join(p for p in (cm.group(1).strip(), cm.group(2).strip()) if p)
            awaiting_chapter_title = not cm.group(2).strip()
            continue
        if awaiting_chapter_title:
            # "Chương II" with its title on the following line(s) ("QUY ĐỊNH CHUNG", possibly wrapped):
            # consecutive upper-case lines belong to the chapter, not to the end of the previous article.
            if len(line) < 400 and line.strip().upper() == line.strip() and not _ARTICLE.match(line) \
                    and not _CHAPTER.match(line):
                pending_chapter = f"{pending_chapter} {line.strip()}"
                continue
            awaiting_chapter_title = False
        if articles:
            articles[-1][4].append(line)
        else:
            preamble.append(line)
    return preamble, articles, annexes


def _group(parts: List[Tuple[str, str]], max_chars: int) -> List[Tuple[str, str]]:
    """Greedy-pack (label, text) parts into blocks of at most max_chars; labels become a range."""
    blocks: List[Tuple[List[str], List[str]]] = []
    for label, text in parts:
        if blocks and sum(len(t) for t in blocks[-1][1]) + len(text) <= max_chars:
            blocks[-1][0].append(label)
            blocks[-1][1].append(text)
        else:
            blocks.append(([label], [text]))
    out: List[Tuple[str, str]] = []
    for labels, texts in blocks:
        first, last = labels[0], labels[-1]
        # Clause numbers can restart inside an article (annexes, nested lists): only show a range when it
        # actually increases, otherwise cite the first clause.
        ascending = first.isdigit() and last.isdigit() and int(last) > int(first)
        rng = f"{first}–{last}" if ascending else first
        out.append((rng, "\n".join(texts)))
    return out


def _split_long(text: str, budget: int) -> List[str]:
    out: List[str] = []
    while len(text) > budget:
        cut = max(text.rfind("\n", 0, budget), text.rfind("; ", 0, budget), text.rfind(". ", 0, budget))
        cut = cut if cut > budget // 2 else budget
        out.append(text[:cut].strip())
        text = text[cut:].strip()
    if text:
        out.append(text)
    return out


def _split_with_leadin(lines: List[str], budget: int) -> List[str]:
    """Split a long clause on its lettered items (a), b) ...), repeating the clause lead-in.

    The lead-in carries the rule the items depend on (e.g. TT96 Điều 11 khoản 1: "... trong thời hạn
    24 giờ, kể từ khi xảy ra một trong các sự kiện sau đây:"); without it a continuation chunk
    lists events with no deadline.
    """
    full = "\n".join(lines).strip()
    lead = lines[0].strip()
    rest = lines[1:]
    # The lead-in states the conditions the items depend on (thresholds, scope), so it is repeated even
    # when long; such chunks may exceed the normal budget by _LEADIN_EXTRA (still <= MAX_CHARS + 200).
    lead_budget = budget if len(lead) <= _LEADIN_MAX else budget + _LEADIN_EXTRA
    sub_budget = lead_budget - len(lead) - 1
    if not rest or sub_budget < _LEADIN_MIN_ITEM or not any(_LETTER_ITEM.match(l) for l in rest):
        return _split_long(full, budget)
    items: List[List[str]] = []
    for line in rest:
        if _LETTER_ITEM.match(line) or not items:
            items.append([line])
        else:
            items[-1].append(line)
    # A lettered item is one obligation with its exceptions ("...; ngoại trừ ..."): keep it whole when
    # lead-in + item still fit the hard cap, splitting only items that cannot fit at all.
    hard_item = budget + _LEADIN_HARD_EXTRA - len(lead) - 1
    pieces: List[Tuple[str, str]] = []
    for item in items:
        text = "\n".join(item).strip()
        if len(text) <= hard_item:
            pieces.append(("", text))
        else:
            for piece in _split_long(text, hard_item):
                pieces.append(("", piece))
    return [f"{lead}\n{packed}" for _, packed in _group(pieces, sub_budget)]


def _split_nested_amendment(lines: List[str], budget: int) -> List[str]:
    """Split a long amending clause on nested quoted-clause boundaries while repeating its lead-in."""
    full = "\n".join(lines).strip()
    if len(full) <= budget:
        return [full]
    if not _AMEND_CLAUSE.match(lines[0]):
        return _split_with_leadin(lines, budget)
    prefix_n = 2 if len(lines) > 1 and _QUOTED_ARTICLE.match(lines[1]) else 1
    prefix = "\n".join(lines[:prefix_n]).strip()
    body_lines = lines[prefix_n:]
    sub_budget = budget - len(prefix) - 1
    if not body_lines or sub_budget < 200:
        return _split_long(full, budget)
    sub_blocks: List[List[str]] = []
    for line in body_lines:
        if _SUB_CLAUSE.match(line) or not sub_blocks:
            sub_blocks.append([line])
        else:
            sub_blocks[-1].append(line)
    pieces: List[Tuple[str, str]] = []
    for block_lines in sub_blocks:
        for piece in _split_long("\n".join(block_lines).strip(), sub_budget):
            pieces.append(("", piece))
    return [f"{prefix}\n{packed}" for _, packed in _group(pieces, sub_budget)]


def _clause_parts(body: List[str], budget: int) -> List[Tuple[str, str]]:
    parts: List[Tuple[str, List[str]]] = []
    expected = 1
    quote_depth = 0
    in_annex = False
    for line in body:
        if parts and _ANNEX_START.match(line):
            in_annex = True
        m = _CLAUSE.match(line)
        is_amend = bool(_AMEND_CLAUSE.match(line))
        if not in_annex and m and int(m.group(1)) == expected and (quote_depth == 0 or is_amend):
            parts.append((m.group(1), [line]))
            expected += 1
            if is_amend:
                quote_depth = 0
        elif not parts:
            parts.append(("0", [line]))
        else:
            parts[-1][1].append(line)
        quote_depth = max(0, quote_depth + line.count("“") - line.count("”"))
    out: List[Tuple[str, str]] = []
    for label, lines in parts:
        for piece in _split_nested_amendment(lines, budget):
            out.append((label, piece))
    return out


def _paragraphs(text: str) -> List[str]:
    return [p.strip() for p in re.split(r"\n(?=\S)", text) if p.strip()]


def _pack_text(text: str, budget: int) -> List[str]:
    pieces: List[str] = []
    for para in _paragraphs(text) or [text]:
        pieces.extend(_split_long(para, budget))
    return [b for _, b in _group([("", p) for p in pieces], budget)]


def _unique_ids(chunks: List[Chunk]) -> List[Chunk]:
    """Hard-split clauses share a label; suffix repeats so every chunk id is unique and stable."""
    seen: Dict[str, int] = {}
    for c in chunks:
        n = seen.get(c.chunk_id, 0)
        seen[c.chunk_id] = n + 1
        if n:
            c.chunk_id = f"{c.chunk_id}#{n + 1}"
    return chunks


_KHOAN_RANGE = re.compile(r"^khoản (\d+)(?:–(\d+))?$")


def _extend_clause_range(prev: Chunk, nxt: Chunk) -> bool:
    """When a small chunk of the NEXT clause is merged, widen the label, id and citation ("1–12" -> "1–13").
    Returns False when the clauses are not contiguous (then the chunks stay separate)."""
    if prev.clauses == nxt.clauses:
        return True
    a, b = _KHOAN_RANGE.match(prev.clauses or ""), _KHOAN_RANGE.match(nxt.clauses or "")
    if not a or not b:
        return False
    p_first, p_last = int(a.group(1)), int(a.group(2) or a.group(1))
    n_first, n_last = int(b.group(1)), int(b.group(2) or b.group(1))
    if n_first != p_last + 1:
        return False
    old_rng = f"{p_first}–{p_last}" if p_last != p_first else f"{p_first}"
    new_rng = f"{p_first}–{n_last}"
    prev.clauses = f"khoản {new_rng}"
    if prev.citation.endswith(f"khoản {old_rng}"):
        prev.citation = prev.citation[: -len(old_rng)] + new_rng
    if prev.chunk_id.endswith(f":{old_rng}"):
        prev.chunk_id = prev.chunk_id[: -len(old_rng)] + new_rng
    return True


def _merge_small(chunks: List[Chunk]) -> List[Chunk]:
    merged: List[Chunk] = []
    for c in chunks:
        body = c.text.split("\n", 1)[-1]
        if merged and len(body) < MIN_CHARS and merged[-1].doc_id == c.doc_id and merged[-1].article == c.article \
                and merged[-1].section == c.section and len(merged[-1].text) + len(body) <= MAX_CHARS + MIN_CHARS \
                and _extend_clause_range(merged[-1], c):
            merged[-1].text += "\n" + body
            continue
        merged.append(c)
    return merged


def _finish(chunks: List[Chunk]) -> List[Chunk]:
    return _unique_ids(_merge_small(chunks))


def chunk_legal(doc_id: str, doc_number: str, text: str, short_name: str) -> List[Chunk]:
    lines = [l for l in _strip_source_header(text).splitlines() if l.strip()]
    preamble, articles, annexes = _split_articles(lines)
    chunks: List[Chunk] = []
    pre = "\n".join(preamble).strip()
    for i, block in enumerate(_pack_text(pre, MAX_CHARS) if pre else []):
        chunks.append(Chunk(f"{doc_id}:preamble:{i}", doc_id, f"{short_name}\n{block}", f"{doc_number}, phần mở đầu"))
    for no, suffix, title, chapter, body, part, part_label in articles:
        art = f"Điều {no}{suffix}"
        where = f"{part_label}, {art}" if part_label else art
        key = f"p{part}:{art}" if part_label else art
        header = f"{short_name} — {where}. {title}".strip()
        body_text = "\n".join(body).strip()
        if len(header) + len(body_text) + 1 <= MAX_CHARS:
            chunks.append(Chunk(f"{doc_id}:{key}", doc_id, f"{header}\n{body_text}".strip(), f"{doc_number}, {where}",
                                where, title, None, chapter or None))
            continue
        budget = MAX_CHARS - len(header) - 1
        for rng, block in _group(_clause_parts(body, budget), budget):
            # "0" is the article's lead-in text before clause 1; it is covered by the header context.
            rng = "1" + rng[1:] if rng.startswith("0–") else rng
            clause = None if rng == "0" else f"khoản {rng}"
            cite = f"{doc_number}, {where}" + (f", {clause}" if clause else "")
            chunks.append(Chunk(f"{doc_id}:{key}:{rng}", doc_id, f"{header}\n{block}", cite, where, title, clause,
                                chapter or None))
    seen_annex: Dict[str, int] = {}
    for label, annex_lines in annexes:
        if label == "Nơi nhận":
            continue
        n = seen_annex.get(label, 0)
        seen_annex[label] = n + 1
        key = label.replace(" ", "_") + (f"_{n + 1}" if n else "")
        header = f"{short_name} — {label}"
        first = annex_lines[0]
        lm = _ANNEX_LABEL.match(first)
        # Keep the heading line when it carries the annex title ("Phụ lục số 1 : Mẫu báo cáo ...").
        has_title = bool(lm and first[lm.end():].strip(" :.-\t"))
        body_lines = annex_lines if has_title or len(annex_lines) == 1 else annex_lines[1:]
        body_text = "\n".join(body_lines).strip()
        for i, block in enumerate(_pack_text(body_text, MAX_CHARS - len(header) - 1) if body_text else []):
            chunks.append(Chunk(f"{doc_id}:annex:{key}:{i}", doc_id, f"{header}\n{block}", f"{doc_number}, {label}",
                                None, None, None, None, label))
    return _finish(chunks)


def chunk_sections(doc_id: str, doc_number: str, text: str, short_name: str) -> List[Chunk]:
    """Top-level numbered sections (`1. Phương thức giao dịch`), packed under the size budget."""
    lines = [l for l in _strip_source_header(text).splitlines() if l.strip()]
    sections: List[Tuple[str, str, List[str]]] = []
    expected = 1
    for line in lines:
        m = _SECTION.match(line)
        if m and int(m.group(1)) == expected and len(m.group(2)) < 140:
            sections.append((m.group(1), m.group(2).strip(), []))
            expected += 1
        elif sections:
            sections[-1][2].append(line)
        else:
            sections.append(("0", "Mở đầu", [line]))
    chunks: List[Chunk] = []
    for no, title, body in sections:
        header = f"{short_name} — Mục {no}. {title}"
        for i, block in enumerate(_pack_text("\n".join(body), MAX_CHARS - len(header) - 1)):
            chunks.append(Chunk(f"{doc_id}:muc{no}:{i}", doc_id, f"{header}\n{block}", f"{doc_number}, Mục {no} ({title})",
                                section=f"Mục {no}. {title}"))
    return _finish(chunks)


def chunk_markdown(doc_id: str, title: str, text: str) -> List[Chunk]:
    sections: List[Tuple[str, List[str]]] = []
    for line in text.splitlines():
        m = _MD_HEADING.match(line)
        if m:
            sections.append((m.group(2).strip(), []))
        elif sections:
            sections[-1][1].append(line)
        elif line.strip():
            sections.append((title, [line]))
    chunks: List[Chunk] = []
    for i, (heading, body) in enumerate(sections):
        body_text = "\n".join(body).strip()
        if not body_text:
            continue
        header = f"{title} — {heading}"
        for j, block in enumerate(_pack_text(body_text, MAX_CHARS - len(header) - 1)):
            chunks.append(Chunk(f"{doc_id}:s{i}:{j}", doc_id, f"{header}\n{block}", f"{title}, mục \"{heading}\"",
                                section=heading))
    return _finish(chunks)


def chunk_document(doc: Dict[str, str], text: str) -> List[Chunk]:
    """Pick the chunker from the document's structure."""
    short = doc["doc_number"] if doc["doc_number"] not in ("—", "") else doc["title"]
    if doc["kind"] == "internal":
        return chunk_markdown(doc["doc_id"], doc["title"], text)
    if sum(1 for line in text.splitlines() if _ARTICLE.match(line)) >= 3:
        return chunk_legal(doc["doc_id"], doc["doc_number"], text, short)
    return chunk_sections(doc["doc_id"], short, text, short)
