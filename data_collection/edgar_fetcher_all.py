# ICE peer benchmarking project - filing text for ALL companies in the warehouse
# Bo Yang
#
# Same idea as edgar_fetcher.py, but for the 106 companies in the dashboard's peer groups,
# and for filings since 2009 (to match the financial data in RDS).
# Downloads each company's 10-K, 10-Q and 8-K filings from SEC EDGAR and saves them as
#     raw/{ticker}/{form}/{filing_date}.html
# Also writes manifest_all.csv with one row per filing.
#
# Extra things this version does, because this takes several hours:
#   - If it stops, just run it again: files that already exist are not downloaded again.
#   - manifest_all.csv is saved after every company, so progress is never lost.
#   - Tickers the SEC can't find are skipped and listed at the end.
#   - Big banks file thousands of documents a year, so their older filings are not in the
#     SEC's "recent" list. The script also reads the older pages the SEC points to.

import csv
import os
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
# companies that changed their SEC registrant (CIK) after a reorganization: their older
# filings are under the old CIK, so we also download those into the same ticker folder
#   BLK: BlackRock's new holding company (Oct 2024); older filings are under the old BlackRock CIK
#   APO: Apollo's new holding company (Jan 2022, Athene merger); older filings are under the old CIK
extra_ciks = {"BLK": [1364742], "APO": [1411494]}

forms = ["10-K", "10-Q", "8-K"]      # remove "8-K" to download much less
start_date = "2009-01-01"

# False = save files on this computer, True = upload to the S3 bucket below
SAVE_TO_S3 = False
bucket = "ice-peer-filings-byang74"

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
    print("    SEC name for CIK", cik, "->", data.get("name"))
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
                filings.append({"cik": cik, "form": page["form"][i],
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


# ---------- Step 1: find each company's CIK number ----------
ticker_data = get_from_sec("https://www.sec.gov/files/company_tickers.json").json()
cik_numbers = {}
for row in ticker_data.values():
    cik_numbers[row["ticker"].upper()] = int(row["cik_str"])

if SAVE_TO_S3:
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
        filings = []
        seen = set()
        for one_cik in [cik] + extra_ciks.get(ticker, []):
            for f in get_filing_list(one_cik):
                if f["acc"] not in seen:          # the same filing can be listed under both CIKs
                    seen.add(f["acc"])
                    filings.append(f)
    except Exception as error:
        print(f"[{number}/{len(tickers)}] {ticker}: could not get the filing list ({error})")
        failed.append(ticker)
        continue

    used_names = set()      # so two filings on the same day don't overwrite each other
    new_files = 0
    for f in filings:
        name = "raw/" + ticker + "/" + f["form"] + "/" + f["date"] + ".html"
        if name in used_names:
            name = "raw/" + ticker + "/" + f["form"] + "/" + f["date"] + "_" + f["acc"] + ".html"
        used_names.add(name)

        if SAVE_TO_S3:
            path = "s3://" + bucket + "/" + name
        else:
            path = os.path.abspath(name)

        # already downloaded in an earlier run? then skip it
        if not SAVE_TO_S3 and os.path.exists(name):
            manifest.append({"ticker": ticker, "cik": f["cik"], "form": f["form"],
                             "filing_date": f["date"], "accession_number": f["acc"],
                             "s3_path": path})
            continue

        doc_url = ("https://www.sec.gov/Archives/edgar/data/" + str(f["cik"]) + "/"
                   + f["acc"].replace("-", "") + "/" + f["doc"])
        try:
            html = get_from_sec(doc_url).content
        except Exception as error:
            print("    could not download", doc_url, "-", error)
            continue

        if SAVE_TO_S3:
            s3.put_object(Bucket=bucket, Key=name, Body=html, ContentType="text/html")
        else:
            os.makedirs(os.path.dirname(name), exist_ok=True)
            with open(name, "wb") as out:
                out.write(html)
        new_files = new_files + 1

        manifest.append({"ticker": ticker, "cik": f["cik"], "form": f["form"],
                         "filing_date": f["date"], "accession_number": f["acc"],
                         "s3_path": path})

    save_manifest(manifest)      # save progress after every company
    minutes = (time.time() - start_time) / 60
    print(f"[{number}/{len(tickers)}] {ticker} (CIK {cik}): {len(filings)} filings, "
          f"{new_files} new downloads  ({minutes:.0f} min so far)")

# ---------- Step 3: summary ----------
save_manifest(manifest)
print()
print("Done:", len(manifest), "filings ->", manifest_file)
print("Companies with filings:", len(set(r["ticker"] for r in manifest)))
if not_found:
    print("Not in the SEC ticker list:", ", ".join(not_found))
if failed:
    print("Could not get the filing list (run again to retry):", ", ".join(failed))
