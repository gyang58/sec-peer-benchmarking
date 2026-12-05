"""
extract_spark.py — final_extract.py, scaled out with Spark on EMR.

Same ETL as final_extract.py (same SECTIONS, parse_filing, largest-gap
extract_section, build_doc), but:
  - Spark splits the manifest across the cluster, so many filings are parsed at once
  - output goes to S3 as JSON Lines (one document per line), NOT straight into
    MongoDB; load_to_mongo.py loads it afterwards in batches. If the job fails
    halfway, MongoDB is untouched and you just rerun.

Run on the EMR primary node:
    spark-submit extract_spark.py <manifest csv on S3> <output folder on S3>
e.g.
    spark-submit extract_spark.py \
        s3://YOUR-BUCKET/manifests/manifest_batch1.csv \
        s3://YOUR-BUCKET/processed_106/batch1

Writes:
    <output>/docs/    part-*.json   one MongoDB document per line
    <output>/report/  part-*.json   one line per filing: loaded / NO MATCH / ERROR

Changes from final_extract.py are marked  # SPARK:  or  # FIX:
"""
import json
import re
import sys

import boto3
from botocore import UNSIGNED
from botocore.config import Config
from bs4 import BeautifulSoup

BUCKET = "ice-peer-filings-emory-byang74"   # Bo's Emory bucket (Dec 3); the old Learner Lab bucket is being switched off
# FIX: each filing's bucket is now read from its s3_path in the manifest, so this is only a default
REGION = "us-east-1"

# which sections to extract per form: (section code, title, start pattern, end pattern)
# FIX: the separator after the item number can be ".", ":" or a dash
# ("Item 1. Business", "Item 1: Business" (MSCI), "Item 1 — Business")
# FIX (Dec 4): any mix of spaces and . : - \u2013 \u2014 between the item number and the title
# (Tradeweb writes "ITEM 2. \u2014 MANAGEMENT'S", two punctuation marks)
SEP = r"[\s.:\-\u2013\u2014]*"

SECTIONS = {
    "10-K": [
        ("Item 1",  "BUSINESS",     r"item\s*1" + SEP + r"business",
                                    r"item\s*1\s*\(?a\)?" + SEP + r"risk\s+factors"),
        ("Item 1A", "RISK FACTORS", r"item\s*1\s*\(?a\)?" + SEP + r"risk\s+factors",
                                    r"item\s*1\s*\(?b\)?" + SEP + r"unresolved"),
        # FIX (Dec 4): "quantitat" because MSCI splits the word ("Quantitat\nive"),
        # and Item 8 as a fallback end in case Item 7A is written some other way
        ("Item 7",  "MD&A",         r"item\s*7" + SEP + r"management",
                                    r"(item\s*7\s*\(?a\)?" + SEP + r"quantitat|item\s*8" + SEP + r"financial\s+statements)"),
    ],
    "10-Q": [   # Part I, Item 2 (MD&A) ends at Item 3 (or Item 4 if there's no Item 3)
        ("Item 2",  "MD&A",         r"item\s*2" + SEP + r"management",
                                    r"item\s*[34]" + SEP + r"(quantitat|controls)"),
        ("Item 5", "OTHER INFORMATION", r"item\s*5" + SEP + r"other\s+information",
                                        r"item\s*6" + SEP + r"exhibits"),
    ],
    # 8-Ks are stored whole (one document per filing), handled in process_filing
}

# SPARK: lxml is faster; fall back to Python's built-in parser if a node lacks it
try:
    import lxml  # noqa: F401
    PARSER = "lxml"
except ImportError:
    PARSER = "html.parser"


# ---- 2. Transform (unchanged from final_extract.py except the FIX lines) ----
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


# table loop, wrapped in a function so it runs once per filing
def parse_filing(html):
    # FIX: some 2009-2010 filings are plain text even though the file ends in .html.
    # Strip any SGML/HTML tags and clean the text directly instead of parsing HTML.
    if not re.search(r"<(html|body|div|p|table|font)\b", html[:20000], re.IGNORECASE):
        text = re.sub(r"<[^>]+>", " ", html)
        text = re.sub(r"\b([Ii])[\s\xa0]*\n[\s\xa0]*(tem|TEM)\b", r"\1\2", text)
        return clean_text(text)
    soup = BeautifulSoup(html, PARSER)
    # FIX: drop hidden inline-XBRL metadata ("false / 2026-10-29 / iso4217:USD ...")
    # that sat at the top of our 8-K text. A reader never sees it; get_text() did.
    for tag in soup(["script", "style"]):
        tag.decompose()
    for tag in soup.find_all(["ix:header", "ix:hidden"]):
        tag.decompose()
    for tag in soup.find_all(style=lambda s: s and "display:none" in s.replace(" ", "").lower()):
        tag.decompose()
    for table in soup.find_all("table"):
        table_text = re.sub(r"\s+", " ", table.get_text(" ", strip=True)).strip()
        is_item_heading = re.match(
            r"^Item\s+\d+(?:\s*\(?[A-Z]\)?)?(?![A-Z0-9])",
            table_text,
            re.IGNORECASE,
        )
        if len(table.find_all("tr")) <= 2 and len(table_text) < 200 and is_item_heading:
            continue
        # FIX: some companies (e.g. MarketAxess, S&P Global) put a heading in a small
        # table where "Item 7" and "Management's Discussion..." sit in separate cells,
        # or the cell text doesn't start with "Item". Keep such short tables as text
        # (one cell per line) instead of replacing them with a placeholder.
        if (len(table.find_all("tr")) <= 3 and len(table_text) < 200
                and re.search(r"\bitem\s*\d+[a-c]?\b", table_text, re.IGNORECASE)):
            cells = [re.sub(r"\s+", " ", c.get_text(" ", strip=True))
                     for c in table.find_all(["td", "th"])]
            table.replace_with("\n" + "\n".join(c for c in cells if c) + "\n")
            continue
        table.replace_with(table_placeholder(table))
    text = soup.get_text(separator="\n")
    # FIX: MarketAxess styles the first letter of each heading separately
    # (<span>I</span><span>tem 7.</span>), so get_text() split it into "I\ntem 7.".
    # Glue the "I" back on so "Item" can be found.
    text = re.sub(r"\b([Ii])[\s\xa0]*\n[\s\xa0]*(tem|TEM)\b", r"\1\2", text)
    return clean_text(text)


# search + largest-gap loop, wrapped in a function so it runs once per section
def extract_section(text, start_pat, end_pat):
    starts = [m.start() for m in re.finditer(start_pat, text, re.IGNORECASE)]
    ends   = [m.start() for m in re.finditer(end_pat, text, re.IGNORECASE)]

    best_start, best_end = 0, 0
    for s in starts:
        later_ends = [e for e in ends if e > s]          # ends that come after this start
        if later_ends and later_ends[0] - s > best_end - best_start:
            best_start, best_end = s, later_ends[0]      # keep the longest section found

    return text[best_start:best_end].strip()


# turn Excel-style "2/5/2026" into "2026-02-05"; leave "2026-02-05" as is
def normalize_date(d):
    d = str(d).strip()
    if "/" in d:
        month, day, year = d.split("/")
        return f"{year}-{int(month):02d}-{int(day):02d}"
    return d[:10]


# fiscal_year and fp by form
def fiscal_info(form, filing_date, report_date=None):
    # FIX: with 106 companies, not every fiscal year ends in December (e.g. FactSet
    # ends in August, nCino in January). If the manifest has the period the filing
    # covers (report_date), use its year; otherwise fall back to the old rule.
    if report_date:
        year = int(normalize_date(report_date)[:4])
        if form == "10-K":
            return year, "FY"
        if form == "10-Q":
            return year, None        # quarter number depends on each company's fiscal year
    year, month = int(filing_date[:4]), int(filing_date[5:7])
    if form == "10-K":
        # FIX: filed Jan-Jun -> covers last year (Dec year-ends, e.g. ICE filed Feb 2026 = FY2025);
        # filed Jul-Dec -> covers this year (e.g. FactSet, August year-end, files in October)
        return (year - 1 if month <= 6 else year), "FY"
    if form == "10-Q":
        fp = "Q1" if month <= 6 else ("Q2" if month <= 9 else "Q3")
        return year, fp                       # filed Apr/May = Q1, Jul/Aug = Q2, Oct/Nov = Q3
    return year, None                         # 8-K: event filing, no fiscal period


# ---- 3. Build the document ----
def build_doc(row, key, section, title, section_text, items):
    filing_date = normalize_date(row["filing_date"])
    fiscal_year, fp = fiscal_info(row["form"], filing_date,
                                  row.get("report_date") or row.get("reportDate"))
    return {
        "_id": f"{row['accession_number']}_{section.lower().replace(' ', '')}",   # e.g. ..._item1a
        "ticker": row["ticker"],
        "cik": int(float(row["cik"])),                                        # CSV gives text
        "form": row["form"],
        "filing_date": filing_date,
        "fiscal_year": fiscal_year,
        "fp": fp,
        "accession_number": row["accession_number"],
        # All numbered items listed in this filing's table of contents.
        "items": items, # kept empty for 10-Ks and 10-Qs
        "section": section,
        "section_title": title,
        "text": section_text,
        "word_count": len(section_text.split()),
        "source_s3_path": row["s3_path"],             # FIX: exact path from the manifest
        "is_exhibit": False,       # FIX: every document has the same fields as the exhibits
        "exhibit_url": None,
    }


def manifest_items(row):
    """SPARK: official 8-K item codes from the manifest, if it has them ("2.02;9.01")."""
    raw = row.get("items")
    if not raw or str(raw).lower() == "nan":
        return []
    return sorted(set(re.findall(r"\d+\.\d{2}", str(raw))))


def parse_exhibit(html):
    """NEW: like parse_filing, but tables are KEPT as text, one row per line with
    cells separated by " | ". In an EX-99.1 earnings release the numbers live in the
    tables, so dropping them would throw away the answer (same rule as load_exhibits.py)."""
    if not re.search(r"<(html|body|div|p|table|font)\b", html[:20000], re.IGNORECASE):
        return clean_text(re.sub(r"<[^>]+>", " ", html))
    soup = BeautifulSoup(html, PARSER)
    for tag in soup(["script", "style"]):
        tag.decompose()
    for tag in soup.find_all(["ix:header", "ix:hidden"]):
        tag.decompose()
    for tag in soup.find_all(style=lambda s: s and "display:none" in s.replace(" ", "").lower()):
        tag.decompose()
    for table in soup.find_all("table"):
        rows = []
        for tr in table.find_all("tr"):
            cells = [" ".join(td.get_text(" ").split()) for td in tr.find_all(["td", "th"])]
            cells = [c for c in cells if c and c != "$"]
            if cells:
                rows.append(" | ".join(cells))
        table.replace_with("\n" + "\n".join(rows) + "\n")
    text = soup.get_text(separator="\n")
    text = re.sub(r"\b([Ii])[\s\xa0]*\n[\s\xa0]*(tem|TEM)\b", r"\1\2", text)
    return clean_text(text)


# ---- SPARK: one filing in, (documents, report line) out ----
def process_filing(s3, row):
    # FIX: bucket and key both come from the manifest's s3_path, so old and new
    # manifests (different buckets) both work
    bucket, key = row["s3_path"].replace("s3://", "").split("/", 1)
    label = {"ticker": row["ticker"], "form": row.get("exhibit_type") or row["form"],
             "filing_date": str(row["filing_date"]), "key": key}
    exhibit = str(row.get("exhibit_type") or "").strip()   # NEW: set only in an exhibits manifest
    try:
        html = s3.get_object(Bucket=bucket, Key=key)["Body"].read().decode("utf-8", errors="ignore")
        text = parse_exhibit(html) if exhibit else parse_filing(html)
    except Exception as e:                    # skip a bad file instead of stopping the run
        return [], [dict(label, status="ERROR", detail=str(e)[:200])]

    # NEW: 8-K exhibits (EX-99.1 press releases, EX-2.1 deal agreements, ...).
    # Same fields as load_exhibits.py, built from the manifest row instead of
    # looking up the parent 8-K in MongoDB (Spark workers can't reach MongoDB).
    if exhibit:
        if len(text) < 200:
            return [], [dict(label, status="NO MATCH", detail=f"{exhibit}: only {len(text)} characters")]
        doc = build_doc(row, key, exhibit, f"Exhibit {exhibit.replace('EX-', '')}", text,
                        manifest_items(row))
        doc["_id"] = f"{row['accession_number']}_{exhibit}"
        doc["form"] = "8-K"                       # searched together with its parent 8-K
        doc["is_exhibit"] = True
        doc["exhibit_url"] = row.get("source_url") or None
        return [doc], [dict(label, status="LOADED", detail=exhibit)]

    if row["form"] == "8-K":                  # 8-Ks stored whole, with their item codes
        items = manifest_items(row) or sorted(set(
            re.findall(r"item\s*(\d+\.\d{2})", text, re.IGNORECASE)))
        doc = build_doc(row, key, "8-K", "CURRENT REPORT", text, items)
        return [doc], [dict(label, status="LOADED", detail="8-K")]

    docs, report = [], []
    for section, title, start_pat, end_pat in SECTIONS.get(row["form"], []):
        section_text = extract_section(text, start_pat, end_pat)
        if not section_text:
            report.append(dict(label, status="NO MATCH", detail=section))
            continue
        docs.append(build_doc(row, key, section, title, section_text, []))
        report.append(dict(label, status="LOADED", detail=section))
    return docs, report


def process_partition(rows):
    """SPARK: runs on a worker. One S3 client per partition (not per filing)."""
    # FIX: on EMR, use the cluster's own AWS role (signed requests) instead of
    # UNSIGNED. The EMR nodes have two copies of botocore, and the UNSIGNED setting
    # from one copy isn't recognized by the other ("'UNSIGNED' object has no
    # attribute 'split'"). Bo's bucket is public, so a signed read works too.
    try:
        s3 = boto3.client("s3", region_name=REGION)
    except Exception:
        s3 = boto3.client("s3", region_name=REGION, config=Config(signature_version=UNSIGNED))
    for row in rows:
        docs, report = process_filing(s3, row)
        for doc in docs:
            yield ("doc", json.dumps(doc))
        for line in report:
            yield ("report", json.dumps(line))


def main(manifest_path, output_path):
    from pyspark.sql import SparkSession
    spark = SparkSession.builder.appName("ice-filings-extract").getOrCreate()

    # The manifest is small: read it on the primary node, then spread the rows out
    manifest = (spark.read.option("header", True).csv(manifest_path).toPandas()
                .fillna("").to_dict("records"))
    print("Filings in manifest:", len(manifest))

    # ~4 filings per task keeps every core busy without too many tiny tasks
    slices = max(1, min(len(manifest) // 4, 400))
    results = (spark.sparkContext.parallelize(manifest, slices)
               .mapPartitions(process_partition)
               .persist())               # used twice below; parse each filing only once

    results.filter(lambda r: r[0] == "doc").map(lambda r: r[1]) \
        .saveAsTextFile(f"{output_path}/docs")
    results.filter(lambda r: r[0] == "report").map(lambda r: r[1]) \
        .saveAsTextFile(f"{output_path}/report")

    # summary for the meeting
    counts = (results.filter(lambda r: r[0] == "report")
              .map(lambda r: (json.loads(r[1])["status"], 1))
              .reduceByKey(lambda a, b: a + b).collectAsMap())
    n_docs = results.filter(lambda r: r[0] == "doc").count()
    print("\n==== SUMMARY ====")
    print("Filings in manifest:", len(manifest))
    print("Documents written:", n_docs)
    for status, n in sorted(counts.items()):
        print(f"  {status}: {n}")
    print("Output:", output_path)
    spark.stop()


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("usage: spark-submit extract_spark.py <manifest csv> <output folder>")
    main(sys.argv[1], sys.argv[2])
