# ICE peer benchmarking project - 8-K exhibits (press releases)
# Bo Yang
#
# edgar_fetcher.py only saved each filing's main document. For 8-Ks, the main
# document usually just says the details are "furnished as Exhibit 99.1", and the
# deal rationale lives in that press release. This script adds the missing exhibits.
#
# What it does:
#   1. Reads manifest.csv (from edgar_fetcher.py) and keeps the 8-K rows.
#   2. Looks up each 8-K's item codes from the SEC submissions JSON
#      and keeps only deal-related 8-Ks (items in wanted_items below).
#   3. Opens each filing's index page, finds the EX-99.x exhibits, and downloads them
#      as raw/{ticker}/8-K/{filing_date}_{accession}_{exhibit}.html
#      (locally, or in S3 if SAVE_TO_S3 = True).
#   4. Writes manifest_exhibits.csv with one row per exhibit, for the parser.
#      It also writes manifest_8k_items.csv: every 8-K with its item codes.
#
# Run it in the same folder as manifest.csv. Needs: pip install requests beautifulsoup4

import csv
import os
import time

import requests
from bs4 import BeautifulSoup

# ---------- settings ----------
# 1.01 = material agreement (deal signed), 2.01 = acquisition completed,
# 7.01 / 8.01 = other announcements (deal press releases are often furnished under these)
wanted_items = ["1.01", "2.01", "7.01", "8.01"]

# EX-99.1 is usually the press release, EX-99.2 often an investor presentation.
# EX-2.1 (the merger agreement itself) is long legal text, so it is skipped.
wanted_exhibit_prefix = "EX-99"

# False = save files on this computer, True = upload to the S3 bucket below
SAVE_TO_S3 = True
bucket = "ice-peer-filings-byang74"

# the SEC requires a name and email in the User-Agent
headers = {"User-Agent": "Bo Yang byang74@emory.edu", "Accept-Encoding": "gzip, deflate"}
# ------------------------------


def get_from_sec(url):
    # same as in edgar_fetcher.py: stay under 10 requests per second, retry on 429 / 503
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


def find_exhibits(index_html):
    # The filing index page has a table "Document Format Files" with columns
    # Seq | Description | Document | Type | Size. Return (type, link) for each EX-99.x row.
    soup = BeautifulSoup(index_html, "html.parser")
    table = soup.find("table", attrs={"summary": "Document Format Files"})
    if table is None:
        return []

    exhibits = []
    for row in table.find_all("tr"):
        cells = row.find_all("td")
        if len(cells) < 4:
            continue   # header row
        doc_type = cells[3].get_text(strip=True).upper()
        link = cells[2].find("a")
        if link is None or not doc_type.startswith(wanted_exhibit_prefix):
            continue
        href = link["href"]
        # inline-XBRL documents link through the viewer: /ix?doc=/Archives/...
        if href.startswith("/ix?doc="):
            href = href[len("/ix?doc="):]
        exhibits.append((doc_type, "https://www.sec.gov" + href))
    return exhibits


def is_deal_related(items_text):
    # items_text looks like "2.01,9.01"
    items = [x.strip() for x in items_text.split(",") if x.strip() != ""]
    for item in items:
        if item in wanted_items:
            return True
    return False


if __name__ == "__main__":
    # ---------- Step 1: read the 8-K rows from manifest.csv ----------
    with open("manifest.csv", newline="") as f:
        eightks = [row for row in csv.DictReader(f) if row["form"] == "8-K"]
    print(len(eightks), "8-Ks in manifest.csv")

    # ---------- Step 2: item codes for every 8-K, from the submissions JSON ----------
    items_by_acc = {}
    for cik in sorted(set(row["cik"] for row in eightks)):
        url = "https://data.sec.gov/submissions/CIK" + str(cik).zfill(10) + ".json"
        recent = get_from_sec(url).json()["filings"]["recent"]
        for i in range(len(recent["accessionNumber"])):
            items_by_acc[recent["accessionNumber"][i]] = recent["items"][i]

    for row in eightks:
        row["items"] = items_by_acc.get(row["accession_number"], "")

    with open("manifest_8k_items.csv", "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(eightks[0].keys()))
        writer.writeheader()
        writer.writerows(eightks)

    deal_8ks = [row for row in eightks if is_deal_related(row["items"])]
    print(len(deal_8ks), "of them have items in", wanted_items)

    if SAVE_TO_S3:
        import boto3
        s3 = boto3.client("s3")

    # ---------- Step 3: download the EX-99.x exhibits ----------
    exhibit_manifest = []
    no_exhibits = 0

    for count, row in enumerate(deal_8ks, start=1):
        acc = row["accession_number"]
        index_url = ("https://www.sec.gov/Archives/edgar/data/" + str(row["cik"]) + "/"
                     + acc.replace("-", "") + "/" + acc + "-index.htm")
        exhibits = find_exhibits(get_from_sec(index_url).text)
        if len(exhibits) == 0:
            no_exhibits = no_exhibits + 1

        for doc_type, doc_url in exhibits:
            # e.g. raw/ICE/8-K/2026-02-05_0001104659-26-010646_ex99-1.html
            exhibit_tag = doc_type.lower().replace(".", "-")
            name = ("raw/" + row["ticker"] + "/8-K/" + row["filing_date"] + "_" + acc
                    + "_" + exhibit_tag + ".html")
            html = get_from_sec(doc_url).content

            if SAVE_TO_S3:
                s3.put_object(Bucket=bucket, Key=name, Body=html, ContentType="text/html")
                path = "s3://" + bucket + "/" + name
            else:
                os.makedirs(os.path.dirname(name), exist_ok=True)
                with open(name, "wb") as f:
                    f.write(html)
                path = os.path.abspath(name)

            exhibit_manifest.append({"ticker": row["ticker"], "cik": row["cik"], "form": "8-K",
                                     "filing_date": row["filing_date"],
                                     "accession_number": acc, "items": row["items"],
                                     "exhibit_type": doc_type, "source_url": doc_url,
                                     "s3_path": path})

        if count % 10 == 0:
            print("  " + str(count) + "/" + str(len(deal_8ks)) + " done")

    # ---------- Step 4: write the exhibit manifest ----------
    with open("manifest_exhibits.csv", "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["ticker", "cik", "form", "filing_date",
                                               "accession_number", "items", "exhibit_type",
                                               "source_url", "s3_path"])
        writer.writeheader()
        writer.writerows(exhibit_manifest)

    print("Done:", len(exhibit_manifest), "exhibits -> manifest_exhibits.csv")
    print(no_exhibits, "deal-related 8-Ks had no EX-99 exhibit (normal for some 1.01 / 2.01 filings)")
