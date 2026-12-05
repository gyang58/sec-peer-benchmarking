# ICE peer benchmarking project - company names for chunk headers
# Bo Yang
#
# The chunk header (e.g. "Visa Inc. (V) | 10-K | FY2025 | Item 1A Risk Factors") is embedded with the
# text, so it should use the company's real name, not just the ticker. COMPANY_NAMES in
# chunk_filings.py only has the 12 focus peers; this writes company_names.csv (ticker,name) for every
# ticker in the sections file, using the SEC's official company list. chunk_filings.py reads it.
#
# Run:  python make_company_names.py others_sections.jsonl

import csv
import json
import sys

import requests

tickers = set()
with open(sys.argv[1]) as f:
    for line in f:
        tickers.add(json.loads(line)["ticker"])

sec = requests.get("https://www.sec.gov/files/company_tickers.json",
                   headers={"User-Agent": "Bo Yang byang74@emory.edu"}, timeout=60).json()
names = {row["ticker"].upper(): row["title"] for row in sec.values()}

with open("company_names.csv", "w", newline="") as f:
    writer = csv.writer(f)
    writer.writerow(["ticker", "name"])
    for t in sorted(tickers):
        writer.writerow([t, names.get(t, t)])

missing = sorted(t for t in tickers if t not in names)
print("saved company_names.csv for", len(tickers), "tickers")
if missing:
    print("not in the SEC list (ticker used as the name):", missing)
