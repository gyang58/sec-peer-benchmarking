import pandas as pd

m = pd.read_csv("manifest_all.csv")
m = m[m.ticker != "FLY"]
p = ["ICE", "CME", "NDAQ", "CBOE", "SPGI", "MCO", "MSCI", "FDS", "TW", "MKTX", "BLND", "NCNO"]
docs = {"10-K": 3, "10-Q": 2, "8-K": 1}
chunks = {"10-K": 105, "10-Q": 42, "8-K": 4}

def row(name, f):
    c = f.form.value_counts()
    d = sum(c.get(k, 0) * v for k, v in docs.items())
    ch = sum(c.get(k, 0) * v for k, v in chunks.items())
    print(f"{name:34} filings={len(f):6,}  docs={d:7,}  ~chunks={ch:8,}  ~embed_hrs={ch/34000:5.1f}")

kq = m.form.isin(["10-K", "10-Q"])
row("B. Focus, 10-K+10-Q, all years", m[m.ticker.isin(p) & kq])
row("C. Focus, all forms, all years", m[m.ticker.isin(p)])
row("D. All companies, 10-K+10-Q", m[kq])
row("E. Everything", m)
print(m.form.value_counts())