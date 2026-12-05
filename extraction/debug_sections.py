"""
debug_sections.py — why does a section come back NO MATCH?

Runs on the EMR primary node (plain python3, not spark-submit). Takes the first
filing in the manifest for a company + form, parses it exactly like
extract_spark.py, and prints:
  - how many start / end matches each section pattern found
  - every line in the filing that starts with "Item <number>", so you can see
    how this company actually writes its headings

Usage:
    hadoop fs -get -f $B/scripts/extract_spark.py .
    python3 debug_sections.py <manifest csv on S3> <TICKER> <FORM>
e.g.
    python3 debug_sections.py $B/manifests/manifest_batch1.csv MKTX 10-K
"""
import csv
import io
import re
import sys

import boto3

import extract_spark as ex   # same parse_filing / SECTIONS as the Spark job

manifest_path, ticker, form = sys.argv[1], sys.argv[2], sys.argv[3]
s3 = boto3.client("s3", region_name=ex.REGION)

bucket, key = manifest_path.replace("s3://", "").split("/", 1)
rows = list(csv.DictReader(io.StringIO(
    s3.get_object(Bucket=bucket, Key=key)["Body"].read().decode("utf-8-sig"))))
row = next(r for r in rows if r["ticker"] == ticker and r["form"] == form)
filing_key = row["s3_path"].replace(f"s3://{ex.BUCKET}/", "")
print("Filing:", filing_key)

html = s3.get_object(Bucket=ex.BUCKET, Key=filing_key)["Body"].read().decode("utf-8", errors="ignore")
text = ex.parse_filing(html)
print("Characters after parsing:", len(text))

for section, title, start_pat, end_pat in ex.SECTIONS.get(form, []):
    starts = list(re.finditer(start_pat, text, re.IGNORECASE))
    ends = list(re.finditer(end_pat, text, re.IGNORECASE))
    found = ex.extract_section(text, start_pat, end_pat)
    print(f"\n{section}: {len(starts)} starts, {len(ends)} ends, "
          f"{len(found.split())} words extracted")

print("\nLines that look like headings (first 40):")
for line in [l for l in text.splitlines() if re.match(r"^\s*item\b", l, re.IGNORECASE)][:40]:
    print("   ", repr(line[:90]))
