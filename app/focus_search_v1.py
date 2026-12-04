"""
focus_search_v1.py — the numbers decide what to look for in the filings.

A question like "How much are ICE and its peers spending on investing?" embeds as
something generic, so the plain filing search returns whatever *sounds* similar (often
recent press releases). The SQL result already shows where the story is, e.g. ICE
-$10.4B in 2020 and -$8.8B in 2023. This module finds those big moves and writes one
targeted query per move ("ICE Intercontinental Exchange investing cash flow 2020
acquisition completed"), which the app runs filtered to that company and that fiscal
year, so the excerpts explain the figures the answer shows.

No AI and no database: pandas only, so the tests can check it directly.
"""
import pandas as pd

from chat_charts_v3 import profile, to_numbers, value_format
from companies_v1 import COMPANY_ALIASES

MAX_MOVES = 6            # targeted searches per answer (each one is a Qdrant query)
MOVES_PER_COMPANY = 2
MIN_SHARE = 0.25         # ignore moves smaller than 25% of the company's typical size

# words added to the query so it finds the cause, by what the metric is about
TOPICS = [
    (("investing", "acquisition", "acquired", "goodwill", "capex"),
     "acquisition completed purchase price"),
    (("repurchase", "buyback", "dividend", "shareholder"),
     "share repurchases dividends returned to shareholders"),
    (("debt", "borrowing", "notes"), "debt issued borrowing financing"),
    (("revenue", "sales"), "revenue increase drivers"),
    (("margin", "income", "profit", "expense", "cost", "cash flow"),
     "drivers of the change"),
]


def company_name(ticker):
    """Longest alias, e.g. ICE -> 'Intercontinental Exchange' (helps the embedding)."""
    aliases = COMPANY_ALIASES.get(ticker) or []
    return max(aliases, key=len).title() if aliases else ""


def _value_column(result, df):
    """The column the chart shows: the planner's y, else fact_value, else the first
    numeric value column."""
    values = profile(df)["values"]
    y = (result.get("chart") or {}).get("y")
    if y in values:
        return y
    if "fact_value" in values:
        return "fact_value"
    return values[0] if values else None


def _label(df, col):
    if col == "fact_value" and "metric_name" in df.columns and df["metric_name"].notna().any():
        return str(df["metric_name"].dropna().iloc[0])
    return col.replace("_", " ")


def _topic(label):
    lower = label.lower()
    for words, topic in TOPICS:
        if any(w in lower for w in words):
            return topic
    return "drivers of the change"


def find_moves(result, tickers=None, max_moves=MAX_MOVES, per_company=MOVES_PER_COMPANY):
    """The biggest moves in a SQL result: [{ticker, year, value, label, query}], largest
    first. Spiky or signed series (cash flows, margins) are scored by how far a year is
    from the company's median; steadily growing positive series (revenue) by how far a
    year's change is from the median change, so a jump year stands out and the year
    after a spike isn't flagged as a second move."""
    df = result.get("data")
    if df is None or not len(df) or not {"ticker", "fiscal_year"} <= set(df.columns):
        return []
    df = to_numbers(df)
    col = _value_column(result, df)
    if col is None:
        return []
    if col == "fact_value" and "metric_name" in df.columns and df["metric_name"].nunique() > 1:
        df = df[df["metric_name"] == df["metric_name"].dropna().iloc[0]]
    label = _label(df, col)
    percent = value_format(df, col) == "percent"

    moves = []
    for ticker, rows in df.groupby("ticker"):
        if tickers is not None and ticker not in tickers:
            continue
        series = (rows.assign(fiscal_year=pd.to_numeric(rows["fiscal_year"], errors="coerce"),
                              v=pd.to_numeric(rows[col], errors="coerce"))
                  .dropna(subset=["fiscal_year", "v"])
                  .groupby("fiscal_year")["v"].first().sort_index())
        if len(series) < 2:
            continue
        levels = percent or (series <= 0).any()
        scored = series if levels else series.diff().dropna()
        scale = scored.abs().median() or 1.0   # typical size of what is scored
        deviation = (scored - scored.median()).abs()
        picked = deviation[deviation >= MIN_SHARE * scale].nlargest(per_company)
        for year, score in picked.items():
            year = int(year)
            moves.append({
                "ticker": ticker, "year": year, "value": float(series[year]),
                "label": label, "score": float(score),
                "query": " ".join(p for p in [ticker, company_name(ticker), label,
                                              str(year), _topic(label)] if p)})
    # one metric for every company, so raw sizes compare across companies
    moves.sort(key=lambda m: -m["score"])
    return moves[:max_moves]


def merge_hits(targeted, general, limit=10):
    """Targeted hits first (they explain a figure), then the plain search; no repeats."""
    seen, merged = set(), []
    for h in list(targeted) + list(general):
        key = (h.get("accession_number"), (h.get("text") or "")[:120])
        if key in seen:
            continue
        seen.add(key)
        merged.append(h)
    return merged[:limit]
