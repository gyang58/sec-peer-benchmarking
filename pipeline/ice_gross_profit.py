# ICE gross profit supplement
# Bo Yang
#
# ICE does not report a "cost of revenue". Its gross profit is reported as
# "Revenues, less transaction-based expenses" under a custom tag
# (RevenuesLessTransactionBasedExpenses), which the SEC Company Facts API (our RDS
# warehouse) does not include. The quarterly Financial Statement Data Sets in
# fsds_zips/ do include custom tags, so this script pulls the value from there.
#
# Output: gross_profit_supplement.csv (ticker, period_end_year, gross_profit, source)
# Put this file next to the Streamlit app.

import glob
import zipfile

import pandas as pd

ICE_CIK = 1571949
TAG = "RevenuesLessTransactionBasedExpenses"

pieces = []
for path in sorted(glob.glob("fsds_zips/*.zip")):
    z = zipfile.ZipFile(path)

    # ICE's 10-K filings in this quarter
    sub = pd.read_csv(z.open("sub.txt"), sep="\t", dtype=str)
    sub = sub[(sub["cik"].astype(int) == ICE_CIK) & (sub["form"] == "10-K")]
    if len(sub) == 0:
        continue

    # num.txt is big, so read it 1 million rows at a time
    for chunk in pd.read_csv(z.open("num.txt"), sep="\t", dtype=str, chunksize=1000000,
                             encoding="latin-1", on_bad_lines="skip"):
        chunk = chunk[chunk["adsh"].isin(sub["adsh"]) & (chunk["tag"] == TAG)
                      & (chunk["qtrs"] == "4")]                  # full-year values only
        if "segments" in chunk.columns:
            chunk = chunk[chunk["segments"].isna()]              # company total only
        if "coreg" in chunk.columns:
            chunk = chunk[chunk["coreg"].isna()]
        pieces.append(chunk.merge(sub[["adsh", "filed"]], on="adsh"))
    z.close()

data = pd.concat(pieces)
data["period_end_year"] = data["ddate"].str[:4].astype(int)
data["gross_profit"] = data["value"].astype(float)

# a 10-K repeats the two prior years, so keep the value from the newest filing
data = data.sort_values("filed").drop_duplicates("period_end_year", keep="last")

out = pd.DataFrame({
    "ticker": "ICE",
    "period_end_year": data["period_end_year"],
    "gross_profit": data["gross_profit"],
    "source": "Revenues less transaction-based expenses (SEC FSDS, custom ICE tag)",
}).sort_values("period_end_year")
out.to_csv("gross_profit_supplement.csv", index=False)

print(out[["period_end_year", "gross_profit"]].to_string(index=False))
print("saved gross_profit_supplement.csv")
