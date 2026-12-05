# ICE peer benchmarking project - put manifest_exhibits.csv in the original column format
# Bo Yang
#
# fetch_8k_exhibits.py (the first version, 4 companies) wrote these columns:
#   ticker, cik, form, filing_date, accession_number, items, exhibit_type, source_url, s3_path
# fetch_exhibits.py (12 companies) names the link column exhibit_url and has no items column.
# This adds items (the 8-K item codes, e.g. "2.01,9.01", from each company's SEC filing list),
# renames exhibit_url -> source_url and puts the columns in the original order
# (report_date and description are kept at the end as extra columns).
#
# Run after fetch_exhibits.py:   python fix_exhibit_manifest.py

import time

import pandas as pd
import requests

headers = {"User-Agent": "Bo Yang byang74@emory.edu"}


def get_from_sec(url):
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


ex = pd.read_csv("manifest_exhibits.csv")
if "exhibit_url" in ex.columns:
    ex = ex.rename(columns={"exhibit_url": "source_url"})

# accession number -> 8-K item codes, from each CIK's filing list (incl. older pages)
items = {}
for cik in sorted(ex["cik"].unique()):
    data = get_from_sec("https://data.sec.gov/submissions/CIK" + str(cik).zfill(10) + ".json").json()
    pages = [data["filings"]["recent"]]
    for extra in data["filings"].get("files", []):
        if extra["filingTo"] >= "2009-01-01":
            pages.append(get_from_sec("https://data.sec.gov/submissions/" + extra["name"]).json())
    for page in pages:
        for acc, it in zip(page["accessionNumber"], page.get("items", [])):
            items[acc] = it
ex["items"] = ex["accession_number"].map(items)

first = ["ticker", "cik", "form", "filing_date", "accession_number", "items", "exhibit_type",
         "source_url", "s3_path"]
ex = ex[first + [c for c in ex.columns if c not in first]]
ex.to_csv("manifest_exhibits.csv", index=False)
print("saved manifest_exhibits.csv:", len(ex), "exhibits,", ex["items"].notna().sum(), "with item codes")
print(ex.groupby("ticker").size().to_string())