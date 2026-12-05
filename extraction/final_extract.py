import re
import boto3
import pymongo
from botocore import UNSIGNED
from botocore.config import Config
from bs4 import BeautifulSoup

BUCKET = "ice-peer-filings-byang74"         # copied the exact name from Bo
REGION = "us-east-1"
# NEW: KEY is now built per filing inside the loop (see section 5)
# KEY = "raw/ICE/10-K/2026-02-05.html"     # confirm with the listing in excel

# NEW: one row per filing (from Bo's manifest; hardcoded until it has real S3 keys)
FILINGS = [
    {"ticker": "ICE", "cik": 1571949, "form": "10-K", "filing_date": "2026-02-05", "accession_number": "0001571949-26-000004"},
    {"ticker": "ICE", "cik": 1571949, "form": "10-K", "filing_date": "2025-02-06", "accession_number": "0001571949-25-000003"},
    {"ticker": "ICE", "cik": 1571949, "form": "10-K", "filing_date": "2024-02-08", "accession_number": "0001571949-24-000007"},
    {"ticker": "ICE", "cik": 1571949, "form": "10-K", "filing_date": "2023-02-02", "accession_number": "0001571949-23-000006"},
]

# NEW: which sections to extract per form: (section code, title, start pattern, end pattern)
SECTIONS = {
    "10-K": [
        ("Item 1",  "BUSINESS",     r"item\s*1\.?\s*business",
                                    r"item\s*1\s*\(?a\)?\.?\s*risk\s+factors"),
        ("Item 1A", "RISK FACTORS", r"item\s*1\s*\(?a\)?\.?\s*risk\s+factors",
                                    r"item\s*1\s*\(?b\)?\.?\s*unresolved"),
        ("Item 7",  "MD&A",         r"item\s*7\.?\s*management",
                                    r"item\s*7\s*\(?a\)?\.?\s*quantitative"),
    ],
}

# ---- 1. Extract ----
s3 = boto3.client("s3", region_name=REGION, config=Config(signature_version=UNSIGNED))

for obj in s3.list_objects_v2(Bucket=BUCKET, Prefix="raw/ICE/").get("Contents", [])[:10]:
    print(obj["Key"])                    # check that KEY really exists

# ---- 2. Transform ----
def clean_text(text):
    text = text.replace("\xa0", " ")
    lines = []
    for line in text.splitlines():
        line = re.sub(r"\s+", " ", line).strip()
        if line and not re.fullmatch(r"\d+", line):
            lines.append(line)
    return "\n".join(lines).strip()


def table_placeholder(table):
    for row in table.find_all("tr"):
        cells = row.find_all(["th", "td"], recursive=False)
        columns = [
            re.sub(r"\s+", " ", cell.get_text(" ", strip=True)).strip()
            for cell in cells
        ]
        columns = [column for column in columns if column]
        if len(columns) > 1:
            return f"[Table omitted. Columns: {', '.join(columns)}]"
    return "[Table omitted.]"


# NEW: your table loop, wrapped in a function so it runs once per filing
def parse_filing(html):
    soup = BeautifulSoup(html, "lxml")
    for table in soup.find_all("table"):
        table_text = re.sub(r"\s+", " ", table.get_text(" ", strip=True)).strip()
        is_item_heading = re.match(
            r"^Item\s+\d+(?:\s*\(?[A-Z]\)?)?(?![A-Z0-9])",
            table_text,
            re.IGNORECASE,
        )
        if len(table.find_all("tr")) <= 2 and len(table_text) < 200 and is_item_heading:
            continue
        table.replace_with(table_placeholder(table))
    text = soup.get_text(separator="\n")
    return clean_text(text)


# NEW: your search + largest-gap loop, wrapped in a function so it runs once per section
def extract_section(text, start_pat, end_pat):
    starts = [m.start() for m in re.finditer(start_pat, text, re.IGNORECASE)]
    ends   = [m.start() for m in re.finditer(end_pat, text, re.IGNORECASE)]

    # debug (uncomment when a section shows NO MATCH):
    # print(len(starts), starts[:5])
    # print(len(ends), ends[:5])
    # for s in starts[:6]:
    #     print(repr(text[s:s+40]))

    # TODO: pick the REAL start and end, then slice
    best_start, best_end = 0, 0

    for s in starts:
        later_ends = [e for e in ends if e > s]          # ends that come after this start
        if later_ends and later_ends[0] - s > best_end - best_start:
            best_start, best_end = s, later_ends[0]      # keep the longest section found

    return text[best_start:best_end].strip()

# ---- 3. Build the document ----
# NEW: your document, with hardcoded values replaced by the filing row
def build_doc(row, key, section, title, section_text):
    return {
        "_id": f"{row['accession_number']}_{section.lower().replace(' ', '')}",   # NEW: e.g. ..._item1a
        "ticker": row["ticker"],
        "cik": row["cik"],
        "form": row["form"],
        "filing_date": row["filing_date"],
        "fiscal_year": int(row["filing_date"][:4]) - 1,   # NEW: assumes a December fiscal year
        "fp": "FY",                                        # NEW: 10-Ks only for now
        "accession_number": row["accession_number"],
        # All numbered items listed in this filing's table of contents.
        "items": [], # kept empty for 10-Ks and 10-Qs
        "section": section,
        "section_title": title,
        "text": section_text,
        "word_count": len(section_text.split()),
        "source_s3_path": f"s3://{BUCKET}/{key}",
    }

# ---- 4. Load ----
MONGO_HOST = '10.99.13.136'   ## using EC2 Private IPv4 addresses for AWS@Emory
## MONGO_HOST = '44.202.116.81'   ## using EC2 Public IPv4 addresses for AWS@Academy Learner Lab
MONGO_PORT = 27017
MONGO_DB_NAME = "gp_database"
MONGO_COLLECTION_NAME = "gp_collection"

conn_str = 'mongodb://<mongo-host>:<mongodb-ip>/'
conn_str = conn_str.replace('<mongo-host>', MONGO_HOST).replace('<mongodb-ip>', str(MONGO_PORT))
print('conn_str=' + conn_str)
client = pymongo.MongoClient(conn_str)

collection = client[MONGO_DB_NAME][MONGO_COLLECTION_NAME]

# ---- 5. NEW: loop over every filing × every section ----
for row in FILINGS:
    key = f"raw/{row['ticker']}/{row['form']}/{row['filing_date']}.html"   # confirm with the listing in excel
    html = s3.get_object(Bucket=BUCKET, Key=key)["Body"].read().decode("utf-8", errors="ignore")
    text = parse_filing(html)

    for section, title, start_pat, end_pat in SECTIONS.get(row["form"], []):
        section_text = extract_section(text, start_pat, end_pat)
        if not section_text:
            print("NO MATCH:", row["ticker"], row["form"], row["filing_date"], section)
            continue
        doc = build_doc(row, key, section, title, section_text)
        collection.replace_one({"_id": doc["_id"]}, doc, upsert=True)
        print(f"Extracted {doc['word_count']:,} words from {section}: {doc['_id']}")

print(collection.count_documents({}))
client.close()