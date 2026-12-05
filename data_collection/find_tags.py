import sys
import zipfile

import pandas as pd

cik, keyword = int(sys.argv[1]), sys.argv[2].lower()
zpath = sys.argv[3] if len(sys.argv) > 3 else "fsds_zips/2026q1.zip"

with zipfile.ZipFile(zpath) as z:
    sub = pd.read_csv(z.open("sub.txt"), sep="\t", dtype=str)
    sub = sub[(sub["cik"].astype(int) == cik) & (sub["form"] == "10-K")]
    if sub.empty:
        sys.exit(f"No 10-K for CIK {cik} in {zpath}")
    adsh, period, name = sub.iloc[0][["adsh", "period", "name"]]
    hits = []
    for chunk in pd.read_csv(z.open("num.txt"), sep="\t", dtype=str, chunksize=1_000_000,
                             encoding="latin-1", on_bad_lines="skip"):
        c = chunk[(chunk["adsh"] == adsh) & (chunk["ddate"] == period)]
        c = c[c["tag"].str.lower().str.contains(keyword)]
        for col in ("segments", "coreg"):
            if col in c.columns:
                c = c[c[col].isna()]
        hits.append(c)

res = pd.concat(hits)[["tag", "qtrs", "value"]].drop_duplicates()
res["value"] = res["value"].astype(float).map("{:,.0f}".format)
print(f"{name}  10-K period {period}  tags containing '{keyword}':")
print(res.sort_values("tag").to_string(index=False))