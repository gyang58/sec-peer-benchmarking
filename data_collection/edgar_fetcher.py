# ICE peer benchmarking project - filing text
# Bo Yang
#
# Downloads the 10-K, 10-Q and 8-K filings for ICE and its peers from SEC EDGAR.
# Each filing is saved as raw/{ticker}/{form}/{filing_date}.html
# (locally, or in S3 if SAVE_TO_S3 = True).
# Also writes manifest.csv with one row per filing, for the parser.

import csv
import os
import time

import requests

# ---------- settings ----------
tickers = ["ICE", "CME", "NDAQ", "CBOE"]
forms = ["10-K", "10-Q", "8-K"]
start_date = "2023-01-01"

# False = save files on this computer, True = upload to the S3 bucket below
SAVE_TO_S3 = False
bucket = "your-bucket-name"

# the SEC requires a name and email in the User-Agent
headers = {"User-Agent": "Bo Yang byang74@emory.edu", "Accept-Encoding": "gzip, deflate"}
# ------------------------------


def get_from_sec(url):
    # the SEC allows at most 10 requests per second, so wait a little before each one
    # if the SEC says "too many requests" (429) or "busy" (503), wait and try again (3 tries)
    for attempt in range(3):
        time.sleep(0.15)
        r = requests.get(url, headers=headers, timeout=60)
        if r.status_code == 200:
            return r
        if r.status_code == 429 or r.status_code == 503:
            time.sleep(2 * (attempt + 1))
        else:
            r.raise_for_status()
    raise RuntimeError("Failed after 3 tries: " + url)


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
used_names = []   # file names already used, so two filings on the same day don't overwrite each other

for ticker in tickers:
    cik = cik_numbers[ticker]

    # list of the company's filings (the CIK has to be 10 digits with leading zeros)
    url = "https://data.sec.gov/submissions/CIK" + str(cik).zfill(10) + ".json"
    recent = get_from_sec(url).json()["filings"]["recent"]

    filings = []
    for i in range(len(recent["form"])):
        if recent["form"][i] in forms and recent["filingDate"][i] >= start_date:
            filings.append(i)
    print(ticker, "(CIK", str(cik) + "):", len(filings), "filings")

    count = 0
    for i in filings:
        form = recent["form"][i]
        date = recent["filingDate"][i]
        acc = recent["accessionNumber"][i]

        # link to the filing's main document
        doc_url = ("https://www.sec.gov/Archives/edgar/data/" + str(cik) + "/"
                   + acc.replace("-", "") + "/" + recent["primaryDocument"][i])

        name = "raw/" + ticker + "/" + form + "/" + date + ".html"
        if name in used_names:
            name = "raw/" + ticker + "/" + form + "/" + date + "_" + acc + ".html"
        used_names.append(name)

        html = get_from_sec(doc_url).content

        if SAVE_TO_S3:
            s3.put_object(Bucket=bucket, Key=name, Body=html, ContentType="text/html")
            path = "s3://" + bucket + "/" + name
        else:
            os.makedirs(os.path.dirname(name), exist_ok=True)
            with open(name, "wb") as f:
                f.write(html)
            path = os.path.abspath(name)

        manifest.append({"ticker": ticker, "cik": cik, "form": form, "filing_date": date,
                         "accession_number": acc, "s3_path": path})

        count = count + 1
        if count % 25 == 0:
            print("  " + str(count) + "/" + str(len(filings)) + " done")

# ---------- Step 3: write the manifest ----------
with open("manifest.csv", "w", newline="") as f:
    writer = csv.DictWriter(f, fieldnames=["ticker", "cik", "form", "filing_date",
                                           "accession_number", "s3_path"])
    writer.writeheader()
    writer.writerows(manifest)

print("Done:", len(manifest), "filings -> manifest.csv")