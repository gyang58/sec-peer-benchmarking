# ICE peer benchmarking project - financial data
# Bo Yang
#
# Gets financial numbers for ICE and its peers from the SEC Financial Statement Data Sets
# (https://www.sec.gov/data-research/sec-markets-data/financial-statement-data-sets).
# The SEC posts one zip file per quarter. Each zip has:
#   sub.txt = one row per filing (company, form, period, ...)
#   num.txt = one row per number in the financial statements (very big file)
#
# Output:
#   financials_long.csv = one row per company / period / metric
#   financials_wide.csv = one row per company / period, metrics as columns
#
# Note: a 10-K is in the zip of the quarter it was filed
# (for example the FY2024 10-K was filed in Feb 2025, so it is in 2025q1.zip)

import os
import time
import zipfile

import pandas as pd
import requests

# set this to True the first time to download the zip files
DOWNLOAD = False

quarters = ["2023q1", "2023q2", "2023q3", "2023q4",
            "2024q1", "2024q2", "2024q3", "2024q4",
            "2025q1", "2025q2", "2025q3", "2025q4",
            "2026q1"]

zip_folder = "fsds_zips"

# companies we compare (CIK number -> ticker)
companies = {
    1571949: "ICE",
    1156375: "CME",
    1120193: "NDAQ",
    1374310: "CBOE",
}

# metric -> possible XBRL tags
# (companies use different tags for the same thing, so we use the first one we find)
metrics = {
    "revenue": ["Revenues", "RevenuesNetOfInterestExpense",
                "RevenueFromContractWithCustomerExcludingAssessedTax",
                "RevenueFromContractWithCustomerIncludingAssessedTax"],
    "operating_income": ["OperatingIncomeLoss"],
    "net_income": ["NetIncomeLoss", "ProfitLoss"],
    "eps_diluted": ["EarningsPerShareDiluted"],
    "operating_cf": ["NetCashProvidedByUsedInOperatingActivities"],
    "total_assets": ["Assets"],
    "equity": ["StockholdersEquity"],
    "long_term_debt": ["LongTermDebt", "LongTermDebtNoncurrent", "UnsecuredLongTermDebt"],
}

# balance sheet items are a point in time (qtrs = 0), the others cover a period
balance_sheet_metrics = ["total_assets", "equity", "long_term_debt"]


# ---------- Step 1: download the zip files ----------
if DOWNLOAD:
    os.makedirs(zip_folder, exist_ok=True)
    for q in quarters:
        path = zip_folder + "/" + q + ".zip"
        if os.path.exists(path):
            continue
        url = "https://www.sec.gov/files/dera/data/financial-statement-data-sets/" + q + ".zip"
        print("downloading", url)
        # the SEC requires a name and email in the User-Agent
        r = requests.get(url, headers={"User-Agent": "Bo Yang byang74@emory.edu"}, timeout=300)
        r.raise_for_status()
        with open(path, "wb") as f:
            f.write(r.content)
        time.sleep(1)


# ---------- Step 2: read one zip and pull out our numbers ----------
def read_zip(path):
    # list of every tag we are looking for
    all_tags = []
    for tag_list in metrics.values():
        all_tags = all_tags + tag_list

    z = zipfile.ZipFile(path)

    # filings: keep only our companies' 10-K and 10-Q
    sub = pd.read_csv(z.open("sub.txt"), sep="\t", dtype=str)
    sub = sub[["adsh", "cik", "name", "form", "period", "fy", "fp", "filed"]]
    sub["cik"] = sub["cik"].astype(int)
    sub = sub[sub["cik"].isin(list(companies)) & sub["form"].isin(["10-K", "10-Q"])]
    if len(sub) == 0:
        return pd.DataFrame()

    # numbers: num.txt is too big to load at once, so read it 1 million rows at a time
    pieces = []
    for chunk in pd.read_csv(z.open("num.txt"), sep="\t", dtype=str, chunksize=1000000,
                             encoding="latin-1", on_bad_lines="skip"):
        chunk = chunk[chunk["adsh"].isin(sub["adsh"]) & chunk["tag"].isin(all_tags)]
        # keep company totals only (no segment or co-registrant numbers)
        if "segments" in chunk.columns:
            chunk = chunk[chunk["segments"].isna()]
        if "coreg" in chunk.columns:
            chunk = chunk[chunk["coreg"].isna()]
        pieces.append(chunk[["adsh", "tag", "ddate", "qtrs", "uom", "value"]])
    z.close()

    num = pd.concat(pieces)
    num = num.merge(sub, on="adsh")
    num["qtrs"] = num["qtrs"].astype(int)
    num["value"] = num["value"].astype(float)

    # filings also show last year's numbers, keep only the current period
    num = num[num["ddate"] == num["period"]]

    rows = []
    for metric in metrics:
        for adsh, filing in num.groupby("adsh"):
            form = filing["form"].iloc[0]

            # how many quarters the number should cover
            if metric in balance_sheet_metrics:
                qtrs = 0
            elif form == "10-K":
                qtrs = 4
            else:
                qtrs = 1
            filing = filing[filing["qtrs"] == qtrs]

            # use the first tag this company actually reported
            for tag in metrics[metric]:
                match = filing[filing["tag"] == tag]
                if len(match) > 0:
                    r = match.iloc[0]
                    rows.append({"ticker": companies[r["cik"]], "cik": r["cik"], "form": form,
                                 "fy": r["fy"], "fp": r["fp"], "period_end": r["period"],
                                 "filed": r["filed"], "adsh": adsh, "metric": metric,
                                 "tag": tag, "value": r["value"]})
                    break
    return pd.DataFrame(rows)


# ---------- Step 3: combine all quarters ----------
zip_files = sorted(f for f in os.listdir(zip_folder) if f.endswith(".zip"))

results = []
for f in zip_files:
    results.append(read_zip(zip_folder + "/" + f))
long = pd.concat(results, ignore_index=True)

# a filing can appear in more than one zip, keep the latest one
long = long.drop_duplicates(["ticker", "form", "period_end", "metric"], keep="last")
long.sort_values(["ticker", "period_end", "metric"]).to_csv("financials_long.csv", index=False)


# ---------- Step 4: wide table + ratios ----------
wide = long.pivot_table(index=["ticker", "form", "fy", "fp", "period_end"],
                        columns="metric", values="value", aggfunc="first")
wide = wide.reset_index().sort_values(["ticker", "form", "period_end"])

wide["operating_margin"] = wide["operating_income"] / wide["revenue"]
wide["net_margin"] = wide["net_income"] / wide["revenue"]

# revenue growth vs. last year (annual 10-K rows only)
annual = wide["form"] == "10-K"
wide.loc[annual, "revenue_growth_yoy"] = wide[annual].groupby("ticker")["revenue"].pct_change()

wide.to_csv("financials_wide.csv", index=False)

print(len(long), "facts from", len(zip_files), "quarters -> financials_long.csv, financials_wide.csv")

# check that every company has all 8 metrics
for (ticker, form), group in long.groupby(["ticker", "form"]):
    n = group["metric"].nunique()
    if n < len(metrics):
        print("Missing metrics:", ticker, form, len(metrics) - n)