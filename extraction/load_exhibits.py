"""
load_exhibits.py — load the 76 8-K exhibits (EX-99.1 press releases, EX-2.1 deal
agreements, ...) from S3 into MongoDB, next to the 8-K documents already there.

Run it on EC2, in the same folder as manifest_exhibits.csv:
    python3 load_exhibits.py            # DRY RUN: parse and report, write nothing
    python3 load_exhibits.py --write    # actually upsert into MongoDB

Design decision: each exhibit COPIES the metadata of its parent 8-K document
(ticker, company, form, fiscal_year, filing_date, items, sec_url, ...), found by
accession_number. That way exhibits have exactly the same fields as everything
Bo already chunks, and we don't have to re-create fiscal-year logic here.
"""
import io
import sys

import boto3
import pandas as pd
from bs4 import BeautifulSoup
from pymongo import MongoClient

BUCKET = "ice-peer-filings-byang74"
MANIFEST = "manifest_exhibits.csv"
MONGO_URI = "mongodb://localhost:27017"     # same MongoDB the 307 documents are in
DB_NAME, COLLECTION = "gp_database", "gp_collection"

# Field that holds the document text in our MongoDB documents.
# CHECK THIS against the printout in Step 0 before running with --write.
TEXT_FIELD = "text"

WRITE = "--write" in sys.argv


def s3_key(s3_path):
    """'s3://ice-peer-filings-byang74/filings/x.htm' -> 'filings/x.htm' (same rule as final_extract.py)."""
    return s3_path.replace(f"s3://{BUCKET}/", "").lstrip("/")


def clean_text(text):
    """Same cleaning as final_extract.py: drop blank and digit-only lines
    (page numbers), collapse spaces inside a line, keep the line breaks."""
    lines = []
    for line in text.splitlines():
        line = " ".join(line.split())
        if not line or line.replace(".", "").replace(",", "").isdigit():
            continue
        lines.append(line)
    return "\n".join(lines)


def html_to_text(raw_bytes):
    soup = BeautifulSoup(raw_bytes, "lxml")
    for tag in soup(["script", "style"]):
        tag.decompose()
    # Decision: unlike the 10-K sections, KEEP tables as text, one row per line,
    # cells separated by " | ". In an EX-99.1 earnings release the numbers live in
    # the tables, so dropping them would throw away the answer.
    for table in soup.find_all("table"):
        rows = []
        for tr in table.find_all("tr"):
            cells = [" ".join(td.get_text(" ").split()) for td in tr.find_all(["td", "th"])]
            cells = [c for c in cells if c and c != "$"]
            if cells:
                rows.append(" | ".join(cells))
        table.replace_with("\n" + "\n".join(rows) + "\n")
    return soup.get_text("\n")


def main():
    manifest = pd.read_csv(MANIFEST)
    print(f"{len(manifest)} exhibits in {MANIFEST}")
    print(manifest.groupby("ticker").size().to_string(), "\n")

    s3 = boto3.client("s3")
    collection = MongoClient(MONGO_URI)[DB_NAME][COLLECTION]

    loaded, problems = 0, []
    for row in manifest.itertuples(index=False):
        label = f"{row.ticker} {row.accession_number} {row.exhibit_type}"

        # 1. Parent 8-K document already in MongoDB
        parent = collection.find_one({"accession_number": row.accession_number})
        if parent is None:
            problems.append((label, "no parent 8-K in MongoDB"))
            continue

        # 2. Download from S3
        key = s3_key(row.s3_path)
        try:
            raw = s3.get_object(Bucket=BUCKET, Key=key)["Body"].read()
        except Exception as error:
            problems.append((label, f"S3 download failed: {error}"))
            continue

        # 3. Parse (HTML or plain text; anything else is skipped and reported)
        lower = key.lower()
        if lower.endswith((".htm", ".html")):
            text = html_to_text(raw)
        elif lower.endswith(".txt"):
            text = raw.decode("utf-8", errors="ignore")
        else:
            problems.append((label, f"unsupported file type: {key}"))
            continue
        text = clean_text(text)
        if len(text) < 200:
            problems.append((label, f"only {len(text)} characters after cleaning"))
            continue

        # 4. Build the document: parent's metadata + this exhibit's text
        doc = {k: v for k, v in parent.items() if k not in ("_id", TEXT_FIELD)}
        doc.update({
            "_id": f"{row.accession_number}_{row.exhibit_type}",
            "section": row.exhibit_type,                 # e.g. EX-99.1
            "section_title": f"Exhibit {row.exhibit_type.replace('EX-', '')}",
            "is_exhibit": True,
            "source_s3_path": row.s3_path,
            "exhibit_url": row.source_url,
            TEXT_FIELD: text,
        })

        if WRITE:
            collection.replace_one({"_id": doc["_id"]}, doc, upsert=True)
        loaded += 1
        print(f"OK   {label}  ({len(text):,} chars)")

    print(f"\n{'Loaded' if WRITE else 'Would load'} {loaded} of {len(manifest)} exhibits.")
    if problems:
        print(f"\n{len(problems)} problems:")
        for label, reason in problems:
            print(f"  {label}: {reason}")
    if not WRITE:
        print("\nDry run only. Re-run with --write to save to MongoDB.")


if __name__ == "__main__":
    main()
