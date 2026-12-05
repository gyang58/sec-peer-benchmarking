# ICE peer benchmarking project - chunking filing sections for Qdrant
# Bo Yang
#
# Reads the MongoDB section documents (all_sections.jsonl, one JSON document per line)
# and writes two chunk files, one per chunking strategy, so we can compare them:
#
#   chunks_section.jsonl  strategy A: chunks never cross a section; split at sub-headings,
#                         then whole paragraphs are grouped into ~350-400 token chunks
#   chunks_fixed.jsonl    strategy B: plain sliding window (~400 tokens, ~60 overlap),
#                         same cleaned text, no attention to structure
#
# Each output line has:
#   chunk_id    unique id, e.g. "0001571949-26-000004_item1a::section::0007"
#   point_id    UUID made from chunk_id (Qdrant point ids must be UUIDs or integers)
#   embed_text  context header + chunk text (this is what gets embedded)
#   payload     what is stored in Qdrant with the vector (chunk text is in payload["text"])
#
# Run:  python chunk_filings.py all_sections.jsonl
# Optional: --tickers ICE  (only some companies)

import argparse
import json
import re
import uuid

# ---------- settings ----------
MODEL_NAME = "BAAI/bge-small-en-v1.5"   # model reads at most 512 tokens
TARGET_TOKENS = 380      # strategy A: aim for this many tokens per chunk
MAX_TOKENS = 450         # strategy A: hard cap (leaves room for the header under 512)
MIN_TOKENS = 80          # strategy A: smaller pieces are merged into a neighbour
OVERLAP_TOKENS = 60      # how much of the end of one chunk is repeated at the start of the next
FIXED_WINDOW_TOKENS = 400  # strategy B window
FIXED_OVERLAP_TOKENS = 60  # strategy B overlap

COMPANY_NAMES = {"ICE": "Intercontinental Exchange", "CME": "CME Group",
                 "NDAQ": "Nasdaq", "CBOE": "Cboe Global Markets",
                 "SPGI": "S&P Global", "MCO": "Moody's", "MSCI": "MSCI",
                 "FDS": "FactSet", "TW": "Tradeweb", "MKTX": "MarketAxess",
                 "BLND": "Blend Labs", "NCNO": "nCino"}   # the 12 focus peers
# names for every other company come from company_names.csv (ticker,name), made by
# make_company_names.py from the SEC's company list; the 12 above take priority
import csv as _csv
import os as _os
if _os.path.exists("company_names.csv"):
    with open("company_names.csv") as _f:
        for _row in _csv.DictReader(_f):
            COMPANY_NAMES.setdefault(_row["ticker"], _row["name"])
SECTION_LABELS = {("10-K", "Item 1"): "Item 1 Business",
                  ("10-K", "Item 1A"): "Item 1A Risk Factors",
                  ("10-K", "Item 7"): "Item 7 MD&A",
                  ("10-Q", "Item 2"): "Item 2 MD&A",
                  ("10-Q", "Item 5"): "Item 5 Other Information"}
UUID_NAMESPACE = uuid.UUID("6f1c2b1e-9a4d-4c55-9a0e-1c3b6a7d2e10")   # fixed, so ids are stable
# ------------------------------


# ---------- token counting ----------
# Uses the real bge tokenizer when `transformers` is installed (it comes with
# sentence-transformers). Otherwise uses an estimate of 1.3 tokens per word.
try:
    from transformers import AutoTokenizer
    _tok = AutoTokenizer.from_pretrained(MODEL_NAME)
    _tok.model_max_length = 10 ** 6      # we only count tokens here, so skip the 512 warning

    def count_tokens(text):
        return len(_tok.encode(text, add_special_tokens=False))

    def word_token_counts(words):
        return [len(ids) for ids in _tok(words, add_special_tokens=False)["input_ids"]]
    TOKENIZER = "bge tokenizer"
except Exception:
    def count_tokens(text):
        return int(len(text.split()) * 1.3) + 1

    def word_token_counts(words):
        return [1.3] * len(words)
    TOKENIZER = "estimate (1.3 tokens per word)"


# ---------- step 1: repair line breaks into paragraphs ----------
TERMINAL_END = re.compile(r"[.!?:;][\"”’)\]]*$")
CONNECTOR_END = re.compile(
    r"(,|\(|“|\"|‘|-|—|–|\$|/)$|\b(and|or|nor|the|of|a|an|to|in|with|for|by|on|as|at|from|its|our|"
    r"their|his|her|that|which|who|under|per|between|into|than|such|including|is|are|was|were|be|"
    r"been|has|have|had|will|may|could|would|should|not|this|these|those|we|us|each|any|all|both|"
    r"if|when|while|whether|upon|over|through|against|among|about|after|before|during|within|"
    r"without|other|certain|approximately|our)$",
    re.IGNORECASE)
CONTINUE_START = re.compile(r"^([a-z]|[,.;:)\]”’%]|\d)")
NO_SPACE_BEFORE = re.compile(r"^[,.;:)\]”’%]")
NO_SPACE_AFTER = re.compile(r"[(\[“‘$]$")
BULLET_ONLY = re.compile(r"^(•|●|◦|▪|■|–|—|-|\*|\(\w{1,4}\)|\d{1,2}\.)$")
TABLE_LINE = re.compile(r"^\[Table omitted\.?(.*)\]$")
JUNK_LINE = re.compile(r"^(Table of Contents|\d{1,3}|Page \d+|[-–—]\s*\d{1,3}\s*[-–—]|S-\d{1,3}"
                       r"|EX-\d{1,3}(\.\d{1,2})?|Exhibit \d{1,3}(\.\d{1,2})?|\S+\.html?|PRESS RELEASE)$",
                       re.IGNORECASE)   # last line: exhibit header junk ("EX-99.1", "d116245dex991.htm")


def join(a, b):
    if NO_SPACE_BEFORE.match(b) or NO_SPACE_AFTER.search(a):
        return a + b
    return a + " " + b


INVISIBLE = re.compile("[​‌‍⁠﻿­]")


def useful_table_line(line):
    # keep "[Table omitted. Columns: ...]" only if the column names say something
    table = TABLE_LINE.match(line)
    columns = [c.strip() for c in table.group(1).replace("Columns:", "").split(",")]
    return any(re.search(r"[A-Za-z]{3,}", c) for c in columns)


def to_paragraphs(text):
    paragraphs = []
    pending_bullet = None
    for raw in text.split("\n"):
        line = " ".join(INVISIBLE.sub("", raw).split())   # drop zero-width characters, collapse spaces
        if line == "" or JUNK_LINE.match(line):
            continue
        if TABLE_LINE.match(line):
            if not useful_table_line(line):
                continue                      # "[Table omitted.]" or blank column names say nothing
            if paragraphs and not is_heading(paragraphs[-1]):
                paragraphs[-1] = paragraphs[-1] + "\n" + line   # keep the table note with its paragraph
            else:
                paragraphs.append(line)
            continue
        if BULLET_ONLY.match(line):
            pending_bullet = "•" if not line.startswith("(") and not line[0].isdigit() else line
            continue
        if pending_bullet:
            paragraphs.append(pending_bullet + " " + line)
            pending_bullet = None
            continue
        if paragraphs and "[Table omitted" not in paragraphs[-1]:
            prev = paragraphs[-1]
            if not TERMINAL_END.search(prev) and (CONTINUE_START.match(line) or CONNECTOR_END.search(prev)):
                paragraphs[-1] = join(prev, line)
                continue
        paragraphs.append(line)
    return paragraphs


# ---------- step 2: find headings ----------
def word_count(s):
    return len(s.split())


def is_heading(p):
    if p.startswith("•") or TABLE_LINE.match(p):
        return False
    words = word_count(p)
    if words == 0 or words > 14:
        return False
    if not (p[0].isupper() or p[0].isdigit()):
        return False
    if p.isupper():
        return True                            # e.g. "BUSINESS AND INDUSTRY"
    if not TERMINAL_END.search(p):
        return True                            # e.g. "Recent Developments"
    if words <= 4 and p.endswith("."):
        return True                            # e.g. "Options.", "Item 1.01."
    return False


SENTENCE_SPLIT = re.compile(r"(?:(?<=[.!?])|(?<=[.!?][\"”’)]))\s+(?=[A-Z“\"(])")


def is_risk_heading(p, next_p):
    # In Item 1A each risk factor starts with a one- or two-sentence heading line
    if p.startswith("•") or not p.endswith(".") or next_p is None:
        return False
    words = word_count(p)
    return 8 <= words <= 70 and len(SENTENCE_SPLIT.split(p)) <= 2 and word_count(next_p) > words


ITEM_8K = re.compile(r"^Item\s*\d{1,2}\.\d{2}\.?", re.IGNORECASE)


def trim_8k(paragraphs):
    # drop the cover page (before the first "Item x.xx"), the signature block,
    # and Item 9.01 (the exhibit list)
    start = next((i for i, p in enumerate(paragraphs) if ITEM_8K.match(p)), None)
    if start is None:
        return paragraphs
    kept, skipping = [], False
    for p in paragraphs[start:]:
        if re.match(r"^SIGNATURES?\b", p, re.IGNORECASE):
            break
        if ITEM_8K.match(p):
            skipping = p.lower().replace(" ", "").startswith("item9.01")
        if not skipping:
            kept.append(p)
    return kept


def clean_paragraphs(doc):
    paragraphs = to_paragraphs(doc["text"])
    if doc["form"] == "8-K":
        paragraphs = trim_8k(paragraphs)
    # a short label ending in ":" (e.g. "• Exchanges:") belongs with the paragraph after it
    # and an 8-K item line ("Item 1.01.") joins its title ("Entry into a Material Definitive Agreement.")
    merged = []
    for p in paragraphs:
        if merged and merged[-1].endswith(":") and word_count(merged[-1]) <= 8 and not TABLE_LINE.match(p):
            merged[-1] = merged[-1] + " " + p
        elif merged and doc["form"] == "8-K" and ITEM_8K.match(merged[-1]) and word_count(merged[-1]) <= 3 \
                and word_count(p) <= 15 and not ITEM_8K.match(p):
            merged[-1] = merged[-1].rstrip(".") + " " + p
        else:
            merged.append(p)
    return merged


def group_by_heading(doc, paragraphs):
    # returns a list of (subheading, [paragraphs]) groups
    groups = []
    top, sub = "", ""
    current = []
    for i, p in enumerate(paragraphs):
        next_p = paragraphs[i + 1] if i + 1 < len(paragraphs) else None
        heading = is_heading(p)
        risk = doc["section"] == "Item 1A" and not heading and is_risk_heading(p, next_p)
        item_8k = doc["form"] == "8-K" and ITEM_8K.match(p)
        if heading or risk or item_8k:
            if current:
                groups.append((" > ".join(x for x in [top, sub] if x), current))
                current = []
            if item_8k:
                top, sub = p, ""
            elif p.upper().startswith("ITEM "):
                pass                                      # the section's own title line
            elif heading and p.isupper():
                top, sub = p.title(), ""
            elif risk:
                sub = p
                current.append(p)                         # keep the risk heading in the text
            else:
                sub = p
            continue
        current.append(p)
    if current:
        groups.append((" > ".join(x for x in [top, sub] if x), current))
    return groups


# ---------- step 3: pack paragraphs into chunks ----------
def split_long(paragraph):
    # a paragraph over MAX_TOKENS is split by sentences (and very long sentences by words)
    pieces = []
    for sentence in SENTENCE_SPLIT.split(paragraph):
        if count_tokens(sentence) <= MAX_TOKENS:
            pieces.append(sentence)
        else:
            words = sentence.split()
            step = 250
            for k in range(0, len(words), step):
                pieces.append(" ".join(words[k:k + step]))
    # regroup sentences into pieces that fit
    out, buf = [], ""
    for s in pieces:
        candidate = (buf + " " + s).strip()
        if buf and count_tokens(candidate) > TARGET_TOKENS:
            out.append(buf)
            buf = s
        else:
            buf = candidate
    if buf:
        out.append(buf)
    return out


def tail_for_overlap(text):
    # last sentences of a chunk, up to OVERLAP_TOKENS, repeated at the start of the next chunk
    sentences = SENTENCE_SPLIT.split(text.split("\n")[-1])
    tail = ""
    for s in reversed(sentences):
        candidate = (s + " " + tail).strip()
        if count_tokens(candidate) > OVERLAP_TOKENS:
            break
        tail = candidate
    return tail


SOFT_MIN_TOKENS = 200    # a heading starts a new chunk only if the current chunk has at least this much


def section_chunks(doc):
    # Walk the section group by group. A heading closes the current chunk if it already has
    # SOFT_MIN_TOKENS; otherwise the short subsection continues into the next one (its heading
    # stays in the text as a line). Inside a subsection, paragraphs are packed up to
    # TARGET_TOKENS, and the next chunk repeats the last ~OVERLAP_TOKENS.
    chunks = []                       # [subheading, [lines], tokens]
    current = None

    def close():
        nonlocal current
        if current and current[1]:
            chunks.append(current)
        current = None

    for subheading, paragraphs in group_by_heading(doc, clean_paragraphs(doc)):
        units = []
        last_part = subheading.split(" > ")[-1] if subheading else ""
        if last_part and not (paragraphs and paragraphs[0] == last_part):
            units.append(last_part)                    # keep the heading as a line in the text
        for p in paragraphs:
            units.extend(split_long(p) if count_tokens(p) > MAX_TOKENS else [p])

        if current and current[2] >= SOFT_MIN_TOKENS:
            close()                                    # heading boundary: start fresh, no overlap
        if current is None:
            current = [subheading, [], 0]

        queue = list(units)
        while queue:
            u = queue.pop(0)
            t = count_tokens(u)
            if current[1] and current[2] < MIN_TOKENS and current[2] + t > MAX_TOKENS:
                # the chunk so far is tiny (e.g. just a risk heading) and the next paragraph is long:
                # split that paragraph into sentences so the heading stays with its text
                sentences = SENTENCE_SPLIT.split(u)
                if len(sentences) > 1:
                    queue = sentences + queue
                    continue
            if current[1] and current[2] + t > TARGET_TOKENS and \
                    (current[2] >= MIN_TOKENS or current[2] + t > MAX_TOKENS):
                previous_text = "\n".join(current[1])
                close()
                overlap = tail_for_overlap(previous_text)
                current = [subheading, [], 0]
                if overlap and count_tokens(overlap) + t <= MAX_TOKENS:
                    current[1].append(overlap)
                    current[2] = count_tokens(overlap)
            current[1].append(u)
            current[2] += t
    close()

    # a final piece that is still tiny joins the chunk before it
    if len(chunks) > 1 and chunks[-1][2] < MIN_TOKENS and chunks[-2][2] + chunks[-1][2] <= MAX_TOKENS:
        chunks[-2][1].extend(chunks[-1][1])
        chunks[-2][2] += chunks[-1][2]
        chunks.pop()
    return [(sub, "\n".join(lines)) for sub, lines, _ in chunks]


def fixed_chunks(doc):
    # windows of FIXED_WINDOW_TOKENS real tokens, cut at word boundaries, each new window
    # starting FIXED_OVERLAP_TOKENS before the previous one ended
    words = " ".join(clean_paragraphs(doc)).split()
    if not words:          # empty section (nothing left after cleaning)
        return []
    sizes = word_token_counts(words)
    chunks, start = [], 0
    while start < len(words):
        end, total = start, 0
        while end < len(words) and (total + sizes[end] <= FIXED_WINDOW_TOKENS or end == start):
            total += sizes[end]
            end += 1
        chunks.append(("", " ".join(words[start:end])))
        if end >= len(words):
            break
        back, overlap = end, 0
        while back > start + 1 and overlap + sizes[back - 1] <= FIXED_OVERLAP_TOKENS:
            back -= 1
            overlap += sizes[back]
        start = back
    return chunks


# ---------- step 4: header + payload ----------
def header(doc, subheading):
    name = COMPANY_NAMES.get(doc["ticker"], doc["ticker"])
    if doc["form"] == "10-K":
        period = "FY" + str(doc["fiscal_year"])
    elif doc["form"] == "10-Q":
        period = str(doc["fp"]) + " " + str(doc["fiscal_year"])
    else:
        period = "filed " + doc["filing_date"]
    section = SECTION_LABELS.get((doc["form"], doc["section"]), doc["section"])
    parts = [name + " (" + doc["ticker"] + ")", doc["form"], period]
    if doc["form"] != "8-K":
        parts.append(section)
    elif str(doc["section"]).upper().startswith("EX-"):
        parts.append(doc["section"].upper() + " press release / exhibit")   # e.g. EX-99.1
    if subheading:
        parts.append(subheading[:150])
    return " | ".join(parts)


def sec_url(doc):
    acc = doc["accession_number"]
    return ("https://www.sec.gov/Archives/edgar/data/" + str(doc["cik"]) + "/"
            + acc.replace("-", "") + "/" + acc + "-index.htm")


def section_group(doc):
    # which kind of question a section answers, so the app can search only the right sections
    #   results  - MD&A (10-K Item 7, 10-Q Item 2) and 8-K press releases (EX-99.x): "why did X change?"
    #   strategy - 10-K Item 1 Business: "how does X describe its business / strategy?"
    #   risks    - 10-K Item 1A Risk Factors
    #   deals    - merger / acquisition agreements (EX-2.1)
    #   events   - the 8-K itself (leadership changes, deal announcements, other events)
    #   other    - anything else (e.g. 10-Q Item 5 Other Information)
    section = str(doc["section"]).upper().replace(" ", "")
    form = doc["form"]
    if section.startswith("EX-99"):
        return "results"
    if section.startswith("EX-2"):
        return "deals"
    if (form == "10-K" and section == "ITEM7") or (form == "10-Q" and section == "ITEM2"):
        return "results"
    if form == "10-K" and section == "ITEM1":
        return "strategy"
    if section == "ITEM1A":
        return "risks"
    if form == "8-K":
        return "events"
    return "other"


def build_records(doc, strategy, chunks):
    records = []
    for i, (subheading, text) in enumerate(chunks):
        chunk_id = doc["_id"] + "::" + strategy + "::" + str(i).zfill(4)
        head = header(doc, subheading)
        fp = doc.get("fp")
        records.append({
            "chunk_id": chunk_id,
            "point_id": str(uuid.uuid5(UUID_NAMESPACE, chunk_id)),
            "embed_text": head + "\n" + text,
            "payload": {
                "text": text,
                "header": head,
                "mongo_id": doc["_id"],
                "chunk_id": chunk_id,
                "chunk_index": i,
                "n_chunks": len(chunks),
                "strategy": strategy,
                "ticker": doc["ticker"],
                "company": COMPANY_NAMES.get(doc["ticker"], doc["ticker"]),
                "form": doc["form"],
                "fiscal_year": int(doc["fiscal_year"]) if doc.get("fiscal_year") else None,
                "fp": fp if isinstance(fp, str) else None,
                "section": doc["section"],
                "section_group": section_group(doc),
                "section_title": doc.get("section_title"),
                "subheading": subheading or None,
                "items": doc.get("items") or [],
                "filing_date": doc["filing_date"],
                "filing_date_int": int(doc["filing_date"].replace("-", "")),
                "accession_number": doc["accession_number"],
                "source_s3_path": doc.get("source_s3_path"),
                "sec_url": doc.get("exhibit_url") or sec_url(doc),   # exhibits link straight to the press release
                "token_count": count_tokens(text),
            },
        })
    return records


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("input", help="all_sections.jsonl exported from MongoDB")
    parser.add_argument("--tickers", nargs="*", help="only these tickers, e.g. --tickers ICE")
    parser.add_argument("--out-prefix", default="chunks", help="output file prefix")
    args = parser.parse_args()

    with open(args.input) as f:
        docs = [json.loads(line) for line in f if line.strip()]
    if args.tickers:
        docs = [d for d in docs if d["ticker"] in args.tickers]
    print("token counting:", TOKENIZER)
    print(len(docs), "section documents")

    for strategy, make in [("section", section_chunks), ("fixed", fixed_chunks)]:
        records = []
        for doc in docs:
            records.extend(build_records(doc, strategy, make(doc)))
        path = args.out_prefix + "_" + strategy + ".jsonl"
        with open(path, "w") as f:
            for r in records:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        sizes = sorted(r["payload"]["token_count"] for r in records)
        print(strategy + ":", len(records), "chunks ->", path,
              "| tokens min/median/max:", sizes[0], sizes[len(sizes) // 2], sizes[-1])
