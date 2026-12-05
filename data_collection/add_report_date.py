# ICE peer benchmarking project - add report_date to manifest_all.csv
# Bo Yang
#
# The SEC lists a "period of report" (reportDate) for every filing:
#   10-K / 10-Q -> the last day of the fiscal year / quarter the filing covers
#   8-K         -> the date of the event being reported
# Suwi's extraction script uses this column (if present) to set fiscal_year correctly,
# instead of guessing it from the filing date (wrong for companies like nCino whose
# fiscal year does not end in December).
#
# This only reads each company's filing list from the SEC (about 110 requests, a few
# minutes). It does not download any filings again.
#
# Run (in the folder that has manifest_all.csv):
#   python add_report_date.py
#   aws s3 cp manifest_all.csv s3://ice-peer-filings-emory-byang74/manifest_all.csv

import time

import pandas as pd
import requests

headers = {"User-Agent": "Bo Yang byang74@emory.edu"}   # the SEC requires a name and email
start_date = "2009-01-01"


def get_from_sec(url):
    # stay under the SEC limit of 10 requests per second, retry if the SEC is busy
    for attempt in range(5):
        time.sleep(0.15)
        try:
            r = requests.get(url, headers=headers, timeout=60)
        except requests.exceptions.RequestException:
            time.sleep(5 * (attempt + 1))
            continue
        if r.status_code == 200:
            return r
        time.sleep(5 * (attempt + 1))
    raise RuntimeError("Failed after 5 tries: " + url)


manifest = pd.read_csv("manifest_all.csv", dtype={"cik": int})
print(len(manifest), "filings,", manifest["cik"].nunique(), "CIKs")

# accession number -> period of report, for every CIK in the manifest
report_dates = {}
for n, cik in enumerate(sorted(manifest["cik"].unique()), 1):
    data = get_from_sec("https://data.sec.gov/submissions/CIK" + str(cik).zfill(10) + ".json").json()
    pages = [data["filings"]["recent"]]
    for extra in data["filings"].get("files", []):          # older filings are in extra pages
        if extra["filingTo"] >= start_date:
            pages.append(get_from_sec("https://data.sec.gov/submissions/" + extra["name"]).json())
    for page in pages:
        for acc, rep in zip(page["accessionNumber"], page["reportDate"]):
            if rep:
                report_dates[acc] = rep
    if n % 20 == 0:
        print("  ", n, "CIKs done")

manifest["report_date"] = manifest["accession_number"].map(report_dates)
manifest.to_csv("manifest_all.csv", index=False)

print()
print("Saved manifest_all.csv with a report_date column")
print("Filings without a report_date, by form:")
print(manifest[manifest["report_date"].isna()]["form"].value_counts().to_string())
