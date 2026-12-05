# ICE peer benchmarking project - download 8-K exhibits (press releases, merger agreements)
# Bo Yang
#
# For every 8-K of the 12 focus peers in manifest_all.csv, reads the filing's index page on EDGAR,
# finds the exhibits whose type is EX-99.x (press releases / other announcements) or EX-2.1
# (merger or acquisition agreement), and downloads them. Writes manifest_exhibits.csv.
#
# Resumable: files already in exhibits/ are not downloaded again, and the manifest is saved after
# each company, so if the SEC or the Wi-Fi drops, just run it again.
#
# Run (in the folder that has manifest_all.csv):
#   python fetch_exhibits.py
#   aws s3 sync exhibits s3://ice-peer-filings-emory-byang74/exhibits_12/
#   aws s3 cp manifest_exhibits.csv s3://ice-peer-filings-emory-byang74/manifest_exhibits.csv

import os
import re
import time

import pandas as pd
import requests

headers = {"User-Agent": "Bo Yang byang74@emory.edu"}   # the SEC requires a name and email
focus_tickers = ["ICE", "CME", "NDAQ", "CBOE", "SPGI", "MCO", "MSCI", "FDS", "TW", "MKTX", "BLND", "NCNO"]
bucket = "ice-peer-filings-emory-byang74"
s3_folder = "exhibits_12"
local_folder = "exhibits"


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
        if r.status_code == 404:
            return None
        time.sleep(5 * (attempt + 1))
    return None


def strip_tags(html):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html)).replace("&nbsp;", " ").strip()


def wanted(exhibit_type):
    t = exhibit_type.upper().replace(" ", "")
    return t.startswith("EX-99") or t == "EX-2.1"


def exhibits_in_filing(cik, acc):
    # the index page has a table: Seq | Description | Document | Type | Size
    acc_nodash = acc.replace("-", "")
    page = get_from_sec("https://www.sec.gov/Archives/edgar/data/" + str(cik) + "/" + acc_nodash
                        + "/" + acc + "-index.htm")
    if page is None:
        return None
    found = []
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", page.text, re.S | re.I):
        cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.S | re.I)
        if len(cells) < 4:
            continue
        link = re.search(r'href="([^"]+)"', cells[2])
        exhibit_type = strip_tags(cells[3])
        if not link or not wanted(exhibit_type):
            continue
        file_name = link.group(1).replace("/ix?doc=", "").split("/")[-1]
        if not file_name.lower().endswith((".htm", ".html", ".txt")):
            continue                                   # skip pdfs and images
        found.append({"exhibit_type": exhibit_type, "description": strip_tags(cells[1]),
                      "file_name": file_name,
                      "exhibit_url": "https://www.sec.gov/Archives/edgar/data/" + str(cik) + "/"
                                     + acc_nodash + "/" + file_name})
    return found


manifest = pd.read_csv("manifest_all.csv")
eight_ks = manifest[(manifest["form"] == "8-K") & (manifest["ticker"].isin(focus_tickers))]
print(len(eight_ks), "8-Ks for the 12 focus peers")

rows, failed = [], []
for ticker in focus_tickers:
    filings = eight_ks[eight_ks["ticker"] == ticker]
    n_before = len(rows)
    for f in filings.itertuples():
        exhibits = exhibits_in_filing(f.cik, f.accession_number)
        if exhibits is None:
            failed.append(f.accession_number)
            continue
        for e in exhibits:
            ext = os.path.splitext(e["file_name"])[1].lower()
            name = (ticker + "/" + f.filing_date + "_" + f.accession_number + "_"
                    + e["exhibit_type"].replace(" ", "") + ext)
            path = os.path.join(local_folder, name)
            if not os.path.exists(path):
                doc = get_from_sec(e["exhibit_url"])
                if doc is None:
                    failed.append(e["exhibit_url"])
                    continue
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "wb") as out:
                    out.write(doc.content)
            rows.append({"ticker": ticker, "cik": f.cik, "form": "8-K", "filing_date": f.filing_date,
                         "accession_number": f.accession_number,
                         "report_date": getattr(f, "report_date", None),
                         "exhibit_type": e["exhibit_type"], "description": e["description"],
                         "s3_path": "s3://" + bucket + "/" + s3_folder + "/" + name,
                         "exhibit_url": e["exhibit_url"]})
    pd.DataFrame(rows).to_csv("manifest_exhibits.csv", index=False)   # save after each company
    print(f"{ticker:<5} {len(filings):>4} 8-Ks  -> {len(rows) - n_before:>4} exhibits")

print()
print("Done:", len(rows), "exhibits from", len(eight_ks), "8-Ks; saved manifest_exhibits.csv")
if failed:
    print(len(failed), "failed (run the script again to retry):", failed[:5])