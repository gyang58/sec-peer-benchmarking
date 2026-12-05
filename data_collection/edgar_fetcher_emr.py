# ICE peer benchmarking project - filing text for ALL companies, run on AWS EMR
# Bo Yang
#
# Same as edgar_fetcher_all.py, but meant to run on AWS EMR (Emory account), as an EMR step
# started by run.sh:
#   - each filing goes straight into S3:  s3://ice-peer-filings-emory-byang74/raw_106/{ticker}/{form}/{filing_date}.html
#   - files already in S3 are skipped, so it can be stopped and restarted any time
#   - manifest_all.csv is saved locally AND copied to S3 after every company
# The EMR machine's IAM role gives it S3 access, so no access keys are needed.
#
# Run: as an EMR step (see run.sh), or on the master node with
#   pip3 install --user requests boto3
#   nohup python3 -u edgar_fetcher_emr.py > fetch.log 2>&1 &

import csv
import time

import requests

# ---------- settings ----------
# the 106 companies from PEER_GROUPS in ice_rds_app_v3_scaled.py
tickers = [
    # exchanges and trading
    "ICE", "CME", "NDAQ", "CBOE", "MKTX", "TW", "BGC", "VIRT",
    # financial data and analytics
    "SPGI", "MCO", "MSCI", "FDS", "VRSK", "EFX", "FICO",
    # financial software and lending technology
    "BLND", "NCNO", "BR", "SSNC", "FIS", "FISV", "JKHY", "QTWO", "ALKT", "DAVE",
    # payments and transaction networks
    "V", "MA", "AXP", "PYPL", "XYZ", "GPN", "FOUR", "FLY", "PAYO",
    "EEFT", "WU", "RELY", "CPAY", "WEX", "RPAY", "ACIW",
    # brokerage and investment banking
    "SCHW", "IBKR", "HOOD", "LPLA", "RJF", "SF", "JEF", "PIPR", "PJT",
    "EVR", "MC", "GS", "MS",
    # asset management and custody
    "BLK", "STT", "NTRS", "TROW", "BEN", "IVZ", "AMG", "APAM",
    "VCTR", "FHI", "SEIC", "AB", "WT",
    # alternative investment managers
    "BX", "KKR", "APO", "ARES", "CG", "TPG", "OWL", "HLNE", "STEP",
    # mortgage origination, servicing and property information
    "RKT", "UWMC", "PFSI", "LDI", "FNF", "FAF", "STC", "NMIH",
    "ESNT", "RDN", "MTG", "ACT",
    # banking and credit
    "JPM", "BAC", "C", "WFC", "USB", "PNC", "TFC", "COF", "FITB", "RF",
    "CFG", "KEY", "HBAN", "MTB", "ALLY", "SYF", "SOFI", "UPST",
]
forms = ["10-K", "10-Q", "8-K"]      # remove "8-K" to download much less
start_date = "2009-01-01"

bucket = "ice-peer-filings-emory-byang74"
s3_folder = "raw_106"

manifest_file = "manifest_all.csv"

# the SEC requires a name and email in the User-Agent
headers = {"User-Agent": "Bo Yang byang74@emory.edu", "Accept-Encoding": "gzip, deflate"}
# ------------------------------


def get_from_sec(url):
    # the SEC allows at most 10 requests per second, so wait a little before each one
    # if the SEC says "too many requests" (429) or "busy" (503), wait and try again
    for attempt in range(5):
        time.sleep(0.15)
        try:
            r = requests.get(url, headers=headers, timeout=60)
        except requests.exceptions.RequestException:
            time.sleep(5 * (attempt + 1))      # network hiccup: wait and retry
            continue
        if r.status_code == 200:
            return r
        if r.status_code == 429 or r.status_code == 503:
            time.sleep(5 * (attempt + 1))
        else:
            r.raise_for_status()
    raise RuntimeError("Failed after 5 tries: " + url)


def get_filing_list(cik):
    # all of the company's filings since start_date, newest first
    data = get_from_sec("https://data.sec.gov/submissions/CIK" + str(cik).zfill(10) + ".json").json()
    pages = [data["filings"]["recent"]]

    # older filings are in extra pages; only read the ones that reach back past start_date
    for extra in data["filings"].get("files", []):
        if extra["filingTo"] >= start_date:
            pages.append(get_from_sec("https://data.sec.gov/submissions/" + extra["name"]).json())

    filings = []
    for page in pages:
        for i in range(len(page["form"])):
            # very old filings sometimes list no main document; skip those
            if page["form"][i] in forms and page["filingDate"][i] >= start_date \
                    and page["primaryDocument"][i]:
                filings.append({"form": page["form"][i],
                                "date": page["filingDate"][i],
                                "acc": page["accessionNumber"][i],
                                "doc": page["primaryDocument"][i]})
    return filings


def save_manifest(rows):
    with open(manifest_file, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["ticker", "cik", "form", "filing_date",
                                               "accession_number", "s3_path"])
        writer.writeheader()
        writer.writerows(rows)
    s3.upload_file(manifest_file, bucket, manifest_file)      # s3://bucket/manifest_all.csv


def files_already_in_s3(ticker):
    # every key already stored under raw_106/{ticker}/
    keys = set()
    pages = s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=s3_folder + "/" + ticker + "/")
    for page in pages:
        for obj in page.get("Contents", []):
            keys.add(obj["Key"])
    return keys


# ---------- Step 1: find each company's CIK number ----------
ticker_data = get_from_sec("https://www.sec.gov/files/company_tickers.json").json()
cik_numbers = {}
for row in ticker_data.values():
    cik_numbers[row["ticker"].upper()] = int(row["cik_str"])

import boto3
s3 = boto3.client("s3")

# ---------- Step 2: download every filing ----------
manifest = []
not_found = []
failed = []
start_time = time.time()

for number, ticker in enumerate(tickers, 1):
    if ticker not in cik_numbers:
        print(f"[{number}/{len(tickers)}] {ticker}: not found in the SEC ticker list, skipped")
        not_found.append(ticker)
        continue
    cik = cik_numbers[ticker]

    try:
        filings = get_filing_list(cik)
    except Exception as error:
        print(f"[{number}/{len(tickers)}] {ticker}: could not get the filing list ({error})")
        failed.append(ticker)
        continue

    existing = files_already_in_s3(ticker)
    used_names = set()      # so two filings on the same day don't overwrite each other
    new_files = 0
    for f in filings:
        name = ticker + "/" + f["form"] + "/" + f["date"] + ".html"
        if name in used_names:
            name = ticker + "/" + f["form"] + "/" + f["date"] + "_" + f["acc"] + ".html"
        used_names.add(name)
        key = s3_folder + "/" + name
        row = {"ticker": ticker, "cik": cik, "form": f["form"], "filing_date": f["date"],
               "accession_number": f["acc"], "s3_path": "s3://" + bucket + "/" + key}

        if key in existing:                 # already uploaded in an earlier run
            manifest.append(row)
            continue

        doc_url = ("https://www.sec.gov/Archives/edgar/data/" + str(cik) + "/"
                   + f["acc"].replace("-", "") + "/" + f["doc"])
        try:
            html = get_from_sec(doc_url).content
        except Exception as error:
            print("    could not download", doc_url, "-", error)
            continue

        s3.put_object(Bucket=bucket, Key=key, Body=html, ContentType="text/html")
        new_files = new_files + 1
        manifest.append(row)

    save_manifest(manifest)      # save progress after every company
    minutes = (time.time() - start_time) / 60
    print(f"[{number}/{len(tickers)}] {ticker} (CIK {cik}): {len(filings)} filings, "
          f"{new_files} new downloads  ({minutes:.0f} min so far)")

# ---------- Step 3: summary ----------
save_manifest(manifest)
print()
print("Done:", len(manifest), "filings ->", manifest_file, "and s3://" + bucket + "/" + manifest_file)
print("Companies with filings:", len(set(r["ticker"] for r in manifest)))
if not_found:
    print("Not in the SEC ticker list:", ", ".join(not_found))
if failed:
    print("Could not get the filing list (run again to retry):", ", ".join(failed))
