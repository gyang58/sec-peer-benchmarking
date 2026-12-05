# ICE peer benchmarking project - add ICE's 2009-2013 filings (old CIK) to the manifest
# Bo Yang
#
# Before the NYSE Euronext deal in Nov 2013, ICE filed under its old holding company
# (IntercontinentalExchange, Inc., CIK 1174746). The new holding company (CIK 1571949) only has
# filings from 2013 on, so ICE's 2009-2013 10-K / 10-Q / 8-K filings were missing - the same
# two-CIK issue we fixed for BLK and APO.
#
# This downloads those filings into raw/ICE/..., adds them to manifest_all.csv (with report_date),
# and writes manifest_ice_old.csv with only the new rows, so Suwi can process just those.
#
# Run (in the folder that has manifest_all.csv and raw/):
#   python add_ice_old_cik.py
#   aws s3 sync raw/ICE s3://ice-peer-filings-emory-byang74/raw_106/ICE/
#   aws s3 cp manifest_all.csv s3://ice-peer-filings-emory-byang74/manifest_all.csv
#   aws s3 cp manifest_ice_old.csv s3://ice-peer-filings-emory-byang74/manifest_ice_old.csv

import os
import time

import pandas as pd
import requests

headers = {"User-Agent": "Bo Yang byang74@emory.edu"}   # the SEC requires a name and email
old_cik = 1174746
forms = ["10-K", "10-Q", "8-K"]
start_date = "2009-01-01"
s3_prefix = "s3://ice-peer-filings-emory-byang74/raw_106/"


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


manifest = pd.read_csv("manifest_all.csv")
known = set(manifest["accession_number"])
taken = set(manifest["s3_path"])        # so a new file never overwrites an existing one

data = get_from_sec("https://data.sec.gov/submissions/CIK" + str(old_cik).zfill(10) + ".json").json()
print("SEC name for CIK", old_cik, "->", data.get("name"))
pages = [data["filings"]["recent"]]
for extra in data["filings"].get("files", []):
    if extra["filingTo"] >= start_date:
        pages.append(get_from_sec("https://data.sec.gov/submissions/" + extra["name"]).json())

new_rows = []
for page in pages:
    for i in range(len(page["form"])):
        form, date, acc, doc = (page["form"][i], page["filingDate"][i],
                                page["accessionNumber"][i], page["primaryDocument"][i])
        if form not in forms or date < start_date or not doc or acc in known:
            continue
        name = "ICE/" + form + "/" + date + ".html"
        if s3_prefix + name in taken:
            name = "ICE/" + form + "/" + date + "_" + acc + ".html"
        taken.add(s3_prefix + name)
        known.add(acc)

        local = os.path.join("raw", name)
        if not os.path.exists(local):
            url = ("https://www.sec.gov/Archives/edgar/data/" + str(old_cik) + "/"
                   + acc.replace("-", "") + "/" + doc)
            html = get_from_sec(url).content
            os.makedirs(os.path.dirname(local), exist_ok=True)
            with open(local, "wb") as out:
                out.write(html)
        new_rows.append({"ticker": "ICE", "cik": old_cik, "form": form, "filing_date": date,
                         "accession_number": acc, "s3_path": s3_prefix + name,
                         "report_date": page["reportDate"][i] or None})

new = pd.DataFrame(new_rows, columns=manifest.columns)
new.to_csv("manifest_ice_old.csv", index=False)
pd.concat([manifest, new], ignore_index=True).to_csv("manifest_all.csv", index=False)

print(len(new), "ICE filings added (old CIK):")
if len(new):
    print(new["form"].value_counts().to_string())
    print("from", new["filing_date"].min(), "to", new["filing_date"].max())
print("manifest_all.csv now has", len(manifest) + len(new), "filings; new rows also in manifest_ice_old.csv")