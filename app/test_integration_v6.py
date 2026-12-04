"""
test_integration_v6.py — offline checks for the chat -> SQL -> chart integration on
the SCALED warehouse (sec_benchmark_test).

No RDS, VPN, OpenAI or Qdrant needed: an in-memory SQLite copy of fact_metric_annual,
dim_canonical_metric and dim_company stands in for MySQL.

    python test_integration_v6.py

v6 (from v5): checks sql_agent_v7's new templates (gross_margin with ICE's supplement,
fcf_margin, cash_use, margin_of), the margin / free-cash-flow / capital-allocation routing,
and the Cost of Revenue metric added by add_cost_of_revenue_v1.sql.

v5 (from v4): uses the REAL canonical metric names from dim_canonical_metric (all 59,
so synonym resolution is tested against the live list) and checks the v6 fixes: debt,
capex, buybacks, dividends per share, names with ')' / '&', no pie for
'Share-Based Compensation', 'gross margin' not treated as operating margin.

v4 (from v3): the stand-in is the scaled schema. New checks:
  - list_metrics / year_bounds / templates run against fact_metric_annual
  - balance-sheet values on a non-December fiscal year end (FactSet, August)
  - a year-end balance whose newest filing is a 10-Q is kept; mid-year ones are not
  - ticker matching across ~100 companies: 'C' / 'MA' only in capitals, 'c-suite' and
    'key risks' don't match, names like Moody's / JPMorgan / S&P Global do
  - 'Net income' -> 'Net Income Attributable to Parent'; EPS keeps unit USD/shares
  - Open in Dashboard switches the peer group when a ticker isn't offered
  - generated SQL using v_metric_resolved is rejected
"""
import json
import re
import sqlite3
import sys
import types
from datetime import date
from decimal import Decimal

try:
    import streamlit  # noqa: F401
except ImportError:
    st = types.ModuleType("streamlit")
    st.cache_data = lambda *a, **k: (lambda f: f)
    sys.modules["streamlit"] = st
try:
    import mysql.connector  # noqa: F401
except ImportError:
    mysql = types.ModuleType("mysql")
    mysql.connector = types.ModuleType("mysql.connector")
    mysql.connector.Error = Exception
    sys.modules["mysql"], sys.modules["mysql.connector"] = mysql, mysql.connector

import pandas as pd

import chat_charts_v3 as chat_charts
import companies_v1 as companies
import focus_search_v1 as focus_search
import sql_agent_v7 as sql_agent

SELECTED = ["ICE", "NDAQ", "CME", "CBOE"]
YEARS = (2022, 2026)
DB = {"host": "x", "user": "x", "password": "x", "database": "sec_benchmark_test"}

NET_INCOME = "Net Income Attributable to Parent"
EQUITY = "Stockholders Equity Attributable to Parent"
# The live dim_canonical_metric list (name|tier), Dec 2026. Rows exist only for some.
CANONICAL_TEXT = """
Acquisition Spending Net of Cash Acquired|1
Capex - Capitalized Software|1
Capex - PP&E|1
Cash and Cash Equivalents|1
Commercial Paper|1
Common Stock Repurchases|1
Depreciation and Amortization|1
Diluted EPS|1
Dividends Paid|1
Interest Expense|1
Long-Term Debt Current|1
Long-Term Debt Noncurrent|1
Net Income Attributable to Parent|1
Operating Cash Flow|1
Operating Expenses|1
Operating Income|1
Revenue|1
Short-Term Debt|1
Stockholders Equity Attributable to Parent|1
Acquisition-Related Costs|2
Basic EPS|2
Debt Current|2
Dividends Per Share Declared|2
Financing Cash Flow|2
Goodwill|2
Income Tax Expense|2
Investing Cash Flow|2
Long-Term Debt Total|2
Net Income Including Noncontrolling Interests|2
Pretax Income|2
SG&A Expense|2
Share-Based Compensation|2
Shares Outstanding (Cover Page)|2
Total Assets|2
Total Costs and Expenses|2
Total Liabilities|2
Weighted Average Diluted Shares|2
Cash Including Restricted Cash|3
Effective Income Tax Rate|3
Employees|3
Finite-Lived Intangible Assets Net|3
Goodwill Acquired|3
Goodwill Impairment|3
Gross Profit|3
Income Taxes Paid|3
Intangible Asset Amortization|3
Net Income Attributable to Noncontrolling Interests|3
Operating Lease Expense|3
Operating Lease Liabilities|3
Operating Lease Right-of-Use Assets|3
Pretax Income Before Equity Method Investments|3
Property Plant and Equipment Net|3
Public Float (Cover Page)|3
R&D Expense|3
Restructuring Charges|3
Retained Earnings|3
Total Equity Including Noncontrolling Interests|3
Total Liabilities and Equity|3
Weighted Average Basic Shares|3
Cost of Revenue|1
"""
CANONICAL = [(n, int(tier)) for n, tier in
             (line.split("|") for line in CANONICAL_TEXT.strip().splitlines())]

REVENUE = {   # ticker -> {year: revenue}; FDS has an August fiscal year end
    "ICE": {2022: 9.6e9, 2023: 9.9e9, 2024: 11.8e9, 2025: 12.6e9},
    "NDAQ": {2022: 6.2e9, 2023: 6.1e9, 2024: 7.4e9, 2025: 8.1e9},
    "CME": {2022: 5.0e9, 2023: 5.6e9, 2024: 6.1e9, 2025: 6.5e9},
    "CBOE": {2022: 3.9e9, 2023: 3.8e9, 2024: 4.1e9, 2025: 4.6e9},
    "C": {2022: 75.3e9, 2023: 78.5e9, 2024: 81.1e9, 2025: 84.0e9},
    "FDS": {2022: 1.8e9, 2023: 2.1e9, 2024: 2.2e9, 2025: 2.3e9},
}
NAMES = {"ICE": "Intercontinental Exchange", "NDAQ": "Nasdaq", "CME": "CME Group",
         "CBOE": "Cboe Global Markets", "C": "Citigroup", "FDS": "FactSet"}


# ---------------------------------------------------------------------------
# SQLite stand-in for the scaled warehouse
# ---------------------------------------------------------------------------
def make_db():
    con = sqlite3.connect(":memory:")
    con.create_function("YEAR", 1, lambda d: int(d[:4]))
    con.create_function("DATEDIFF", 2, lambda a, b: None if a is None or b is None
                        else (date.fromisoformat(a) - date.fromisoformat(b)).days)
    con.executescript("""
        CREATE TABLE dim_company(company_id INTEGER PRIMARY KEY, cik TEXT, ticker TEXT,
                                 company_name TEXT);
        CREATE TABLE dim_canonical_metric(canonical_id INTEGER PRIMARY KEY,
                                          canonical_name TEXT, tier INT, note TEXT);
        CREATE TABLE fact_metric_annual(fact_id INTEGER, company_id INT, ticker TEXT,
            company_name TEXT, canonical_id INT, canonical_name TEXT, tier INT, unit TEXT,
            period_start TEXT, period_end TEXT, fact_value REAL, source_tag TEXT,
            priority INT, accession_number TEXT, form TEXT, filing_date TEXT,
            fiscal_year INT, fiscal_period TEXT, PRIMARY KEY (fact_id, canonical_id));
    """)
    con.executemany("INSERT INTO dim_canonical_metric VALUES (?,?,?,NULL)",
                    [(i + 1, n, t) for i, (n, t) in enumerate(CANONICAL)])
    cid = {n: i + 1 for i, (n, _) in enumerate(CANONICAL)}
    rows = []

    def add(c, t, metric, unit, start, end, value, form, filed):
        rows.append((len(rows) + 1, c, t, NAMES[t], cid[metric], metric, 1, unit,
                     start, end, value, "tag", 1, f"{t}-{filed}", form, filed,
                     int(filed[:4]), "FY"))

    for c, t in enumerate(REVENUE, start=1):
        con.execute("INSERT INTO dim_company VALUES (?,?,?,?)", (c, f"{c:010d}", t, NAMES[t]))
        for y, rev in REVENUE[t].items():
            if t == "FDS":                       # Sep 1 (y-1) .. Aug 31 (y)
                start, end, filed = f"{y - 1}-09-01", f"{y}-08-31", f"{y}-10-20"
            else:
                start, end, filed = f"{y}-01-01", f"{y}-12-31", f"{y + 1}-02-10"
            add(c, t, "Revenue", "USD", start, end, rev, "10-K", filed)
            if t != "C":                          # banks: no Operating Income
                add(c, t, "Operating Income", "USD", start, end, rev * 0.5, "10-K", filed)
            add(c, t, NET_INCOME, "USD", start, end, rev * 0.3, "10-K", filed)
            add(c, t, "Diluted EPS", "USD/shares", start, end, rev / 1e9, "10-K", filed)
            # Year-end equity whose newest filing is the NEXT 10-Q (kept: on a year end)
            add(c, t, EQUITY, "USD", None, end, rev * 2, "10-Q",
                f"{int(end[:4]) + 1}-05-01" if t != "FDS" else f"{y}-12-15")
            # Mid-year balance from a 10-Q (dropped: not a fiscal year end). For FDS this
            # is Nov 30, LATER in the calendar year than its Aug 31 year end.
            mid = f"{y}-09-30" if t != "FDS" else f"{y}-11-30"
            add(c, t, EQUITY, "USD", None, mid, 1.0, "10-Q", f"{y}-12-20")
            # v6: metrics for the executive charts
            add(c, t, "Operating Cash Flow", "USD", start, end, rev * 0.4, "10-K", filed)
            add(c, t, "Capex - PP&E", "USD", start, end, -rev * 0.05, "10-K", filed)
            add(c, t, "Capex - Capitalized Software", "USD", start, end, rev * 0.03, "10-K", filed)
            add(c, t, "Acquisition Spending Net of Cash Acquired", "USD", start, end,
                rev * (1.0 if (t, y) == ("ICE", 2023) else 0.01), "10-K", filed)
            add(c, t, "Common Stock Repurchases", "USD", start, end, rev * 0.1, "10-K", filed)
            add(c, t, "Dividends Paid", "USD", start, end, rev * 0.05, "10-K", filed)
            add(c, t, "Pretax Income", "USD", start, end, rev * 0.4, "10-K", filed)
            if t in ("NDAQ", "CBOE"):        # exchanges that tag cost of revenue
                add(c, t, "Cost of Revenue", "USD", start, end, rev * 0.45, "10-K", filed)
            if t == "NDAQ":                  # also reports gross profit (cost of revenue wins)
                add(c, t, "Gross Profit", "USD", start, end, rev * 0.5, "10-K", filed)
            if t == "FDS":                   # reports gross profit only
                add(c, t, "Gross Profit", "USD", start, end, rev * 0.52, "10-K", filed)
            # A 9-month 10-Q flow that must be ignored
            add(c, t, "Revenue", "USD", start, f"{y}-09-30", rev * 0.75, "10-Q", f"{y}-11-01")
    con.executemany("INSERT INTO fact_metric_annual VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    rows)
    return con


CON = make_db()


def sqlite_run(db, sql, params=None):
    """Stand-in for sql_agent._run: MySQL %(name)s placeholders -> SQLite :name."""
    sql = re.sub(r"%\((\w+)\)s", r":\1", sql)
    cur = CON.execute(sql, params or {})
    cols = [c[0] for c in cur.description]
    rows = [tuple(Decimal(str(v)) if isinstance(v, float) else v for v in r)
            for r in cur.fetchall()]
    df = pd.DataFrame(rows, columns=cols)
    df.attrs["truncated"] = False
    return df


sql_agent._run = sqlite_run


def run_template(*args):
    template_id, params_json = args[-2], args[-1]
    sql, qp = sql_agent.build_template_sql(template_id, json.loads(params_json))
    return sqlite_run(None, sql, qp), sql


sql_agent.run_template = run_template
METRICS = sql_agent.list_metrics("x", "x", "x", "x")


# ---------------------------------------------------------------------------
# 1. Companies and metrics
# ---------------------------------------------------------------------------
def test_companies_and_metrics():
    # Tier order, then name; metrics with no annual rows (Goodwill, OCF here) are left out
    assert METRICS == [
        "Acquisition Spending Net of Cash Acquired", "Capex - Capitalized Software",
        "Capex - PP&E", "Common Stock Repurchases", "Cost of Revenue", "Diluted EPS",
        "Dividends Paid", NET_INCOME, "Operating Cash Flow", "Operating Income", "Revenue",
        EQUITY, "Pretax Income", "Gross Profit"], METRICS

    f = companies.find_tickers
    assert f("Compare C and JPM net income") == ["C", "JPM"]
    assert f("What is the c-suite pay at ICE?") == ["ICE"]
    assert f("key risks for ice and nasdaq") == ["ICE", "NDAQ"]
    assert f("Show Moody's and S&P Global revenue") == ["MCO", "SPGI"]
    assert f("Visa vs Mastercard eps") == ["MA", "V"]
    assert f("How does Citigroup compare with KEY?") == ["C", "KEY"]
    assert f("how big is jpmorgan vs goldman") == ["GS", "JPM"]
    assert f("ma and c") == []                       # lowercase short tickers: ignored
    assert f("REVENUE FOR CME") == ["CME"]           # all caps: no stray 1-2 letter tickers
    assert f("show cme, cboe and spgi") == ["CME", "CBOE", "SPGI"]

    assert sql_agent.resolve_metric("Net Income", METRICS) == NET_INCOME
    assert sql_agent.resolve_metric("Total Assets", METRICS) is None   # no rows here

    # Same colour for a company whatever else is selected
    assert companies.ticker_color("ICE") == "#2563EB"
    assert companies.ticker_color("JPM") == companies.ticker_color("JPM")
    # Open in Dashboard: keep the group when it offers the tickers, else All companies
    assert companies.group_for(["ICE", "CME"], "ICE and original trading peers") == \
        "ICE and original trading peers"
    assert companies.group_for(["ICE", "JPM"], "ICE and original trading peers") == \
        companies.ALL_COMPANIES
    assert companies.group_for(["ICE", "JPM"], "Banking and credit ecosystem") == \
        "Banking and credit ecosystem"                 # core peers stay in every group
    print("companies + metric names: ok")


# ---------------------------------------------------------------------------
# 2. Keyword planner
# ---------------------------------------------------------------------------
def check_plan(question, template, tickers=None, years=None, metric=None):
    p = sql_agent.rule_plan(question, METRICS, SELECTED, YEARS)
    assert p["template"] == template, (question, p)
    if tickers is not None:
        assert p["params"]["tickers"] == tickers, (question, p["params"])
    if years is not None:
        assert (p["params"]["year_from"], p["params"]["year_to"]) == years, (question, p)
    if metric is not None:
        assert p["params"].get("metric") == metric, (question, p)


def test_planner():
    check_plan("Which company grew revenue fastest in the most recent year, and why?",
               "yoy_growth", SELECTED, YEARS, "Revenue")
    check_plan("How do operating margins compare across ICE and its peers since 2022?",
               "operating_margin", SELECTED, (2022, sql_agent.LATEST_YEAR))
    check_plan("How has ICE's revenue changed since 2022, and what drove it?",
               "metric_by_year", ["ICE"], (2022, sql_agent.LATEST_YEAR), "Revenue")
    check_plan("ICE revenue from 2023 to date", "metric_by_year", ["ICE"], (2023, sql_agent.LATEST_YEAR))
    check_plan("ICE revenue 2023 to now", "metric_by_year", ["ICE"], (2023, sql_agent.LATEST_YEAR))
    check_plan("ICE revenue to date", "metric_by_year", ["ICE"], (YEARS[0], sql_agent.LATEST_YEAR))
    check_plan("ICE revenue from 2023", "metric_by_year", ["ICE"], (2023, YEARS[1]))
    # one parser for the SQL side and the filing search
    L = sql_agent.LATEST_YEAR
    for question, years in [
            ("How much are ICE and its peers spending on investing? Since 2020", (2020, L, True)),
            ("How has Nasdaq performed since the acquisition of Calypso in 2020?", (2020, L, True)),
            ("From the acquisition of Calypso in 2020 to now, how has Nasdaq done?",
             (2020, L, True)),
            ("ICE revenue in 2024", (2024, 2024, True)),
            ("What drove ICE's revenue?", (YEARS[0], YEARS[1], False))]:
        assert sql_agent.question_years(question, YEARS) == years, (question, years)
    check_plan("How much did Nasdaq and CME revenue grow from 2022 to 2025?",
               "change_between_years", ["NDAQ", "CME"], (2022, 2025), "Revenue")
    check_plan("Who had the highest net income in 2024?",
               "rank_in_year", SELECTED, (2024, 2024), NET_INCOME)
    check_plan("Compare Citigroup and ICE profit 2023-2025",
               "metric_by_year", ["ICE", "C"], (2023, 2025), NET_INCOME)
    check_plan("ICE diluted EPS over time", "metric_by_year", ["ICE"], metric="Diluted EPS")
    check_plan("How has stockholders' equity changed for CME since 2023?",
               "metric_by_year", ["CME"], (2023, sql_agent.LATEST_YEAR), EQUITY)
    check_plan("How does FactSet's revenue compare with ICE and its peers?",
               "metric_by_year", SELECTED + ["FDS"], metric="Revenue")
    # Dashboard "Ask" text for a non-core selection
    check_plan("How has revenue changed for ICE, C, FDS from 2022 to 2025, and what drove it?",
               "metric_by_year", ["ICE", "C", "FDS"], (2022, 2025), "Revenue")
    # Metric explorer "Ask" text uses the exact canonical name
    check_plan(f"How has {NET_INCOME} changed for ICE, C from 2022 to 2025, and what "
               "explains the differences?", "metric_by_year", ["ICE", "C"], (2022, 2025),
               NET_INCOME)
    check_plan("Which of ICE, MA, V grew revenue fastest from 2022 to 2025, and why?",
               "yoy_growth", ["ICE", "MA", "V"], (2022, 2025), "Revenue")
    p = sql_agent.rule_plan("What reasons did ICE give for acquiring Black Knight?",
                            METRICS, SELECTED, YEARS)
    assert p["needs_data"] is False, p
    print("planner: ok")


# ---------------------------------------------------------------------------
# 2b. Every synonym against the REAL canonical list (v6 fixes)
# ---------------------------------------------------------------------------
ALL_NAMES = [n for n, _ in CANONICAL]


def plan_all(question):
    p = sql_agent.rule_plan(question, ALL_NAMES, SELECTED, YEARS)
    return p["template"], (p.get("params") or {}).get("metric"), p.get("chart")


def test_real_metric_names():
    # Every synonym key resolves to a metric that really exists
    for key, (candidates, _) in sql_agent.METRIC_SYNONYMS.items():
        name = sql_agent.resolve_metric(key, ALL_NAMES)
        assert name in ALL_NAMES and name == candidates[0], (key, name)

    expect = {
        "Show ICE debt since 2020": "Long-Term Debt Total",
        "ICE long-term debt": "Long-Term Debt Total",
        "ICE long-term debt current": "Long-Term Debt Current",   # exact name still works
        "ICE capex": "Capex - PP&E",
        "ICE capitalized software": "Capex - Capitalized Software",
        "ICE buybacks": "Common Stock Repurchases",
        "Show ICE dividends": "Dividends Paid",
        "Show ICE dividends per share": "Dividends Per Share Declared",
        "ICE shares outstanding (cover page)": "Shares Outstanding (Cover Page)",
        "ICE SG&A": "SG&A Expense",
        "ICE R&D": "R&D Expense",
        "ICE stock-based compensation": "Share-Based Compensation",
        "ICE cash": "Cash and Cash Equivalents",
        "ICE operating cash flow": "Operating Cash Flow",
        "ICE investing cash flow": "Investing Cash Flow",
        "ICE effective tax rate": "Effective Income Tax Rate",
        "ICE income taxes paid": "Income Taxes Paid",                # exact name beats "income taxes"
        "ICE stockholders equity": EQUITY,
        "ICE total equity": "Total Equity Including Noncontrolling Interests",
        "ICE retained earnings": "Retained Earnings",              # not Net Income ("earnings")
        "ICE interest expense": "Interest Expense",                # not Operating Expenses
        "ICE headcount": "Employees",
        "ICE goodwill impairment": "Goodwill Impairment",
        "How much did ICE spend on acquisitions?": \
            "Acquisition Spending Net of Cash Acquired",
    }
    for question, metric in expect.items():
        assert plan_all(question)[1] == metric, (question, plan_all(question))

    # Words inside a metric's own name don't pick the chart or question type
    assert plan_all("How has Share-Based Compensation changed for ICE?") == \
        ("metric_by_year", "Share-Based Compensation", None)
    assert plan_all("ICE Total Costs and Expenses 2022 to 2025 growth")[0] == "yoy_growth"
    assert plan_all("Show ICE share-based compensation as a pie")[2] == {"type": "pie"}
    # Only operating margin runs the margin template
    assert plan_all("ICE operating margin")[0] == "operating_margin"
    assert plan_all("ICE gross margin")[0] != "operating_margin"
    assert plan_all("Compare net margins for ICE and its peers")[0] != "operating_margin"
    # Text-only questions still need no SQL
    assert sql_agent.rule_plan("What reasons did ICE give for acquiring Black Knight?",
                               ALL_NAMES, SELECTED, YEARS)["needs_data"] is False
    print("real canonical names (v6 synonyms): ok")


# ---------------------------------------------------------------------------
# 3. Templates and get_data end to end
# ---------------------------------------------------------------------------
def ask(question, selected=SELECTED):
    return sql_agent.get_data(None, DB, question, selected, YEARS, planner="rules")


def test_templates():
    r = ask("ICE revenue 2022 to 2025")
    df = chat_charts.to_numbers(r["data"])
    assert r["template"] == "metric_by_year" and len(df) == 4, df
    assert df["fact_value"].tolist() == [9.6e9, 9.9e9, 11.8e9, 12.6e9]   # 9-month rows ignored

    r = ask("Which company grew revenue fastest?")
    df = chat_charts.to_numbers(r["data"])
    top_2024 = df[df["fiscal_year"].eq(2024)].iloc[0]
    assert top_2024["ticker"] == "NDAQ" and abs(top_2024["yoy_growth"] - (7.4 / 6.1 - 1)) < 1e-9

    r = ask("Compare operating margins across ICE and its peers")
    df = chat_charts.to_numbers(r["data"])
    assert len(df) == 16 and (df["operating_margin"].round(6) == 0.5).all()

    r = ask("Compare operating margins for ICE and Citigroup")   # banks: no Operating Income
    assert set(r["data"]["ticker"]) == {"ICE"}, r["data"]

    r = ask("Who had the highest revenue?")        # 2026 has no 10-K yet -> steps back
    assert r["params"]["year"] == 2025 and r["data"].iloc[0]["ticker"] == "ICE", r

    r = ask("Who had the highest revenue in 2025 among ICE and its peers and Citigroup?")
    assert r["data"].iloc[0]["ticker"] == "C", r["data"]

    r = ask("How much did CME revenue grow from 2022 to 2025?")
    df = chat_charts.to_numbers(r["data"])
    assert abs(df.iloc[0]["total_change"] - 0.3) < 1e-9, df

    r = ask("Show ICE diluted EPS")
    assert set(r["data"]["unit"]) == {"USD/shares"}, r["data"]
    spec, _ = chat_charts.prepare(r)
    assert spec["y_title"] == "Diluted EPS (USD per share)", spec

    r = ask("What reasons did ICE give for acquiring Black Knight?")
    assert r["data"] is None and r["template"] is None

    # "since" runs through the latest year with data, even past the sidebar's end year
    r = sql_agent.get_data(None, DB, "ICE revenue since 2022", SELECTED, (2020, 2023),
                           planner="rules")
    assert r["params"]["year_to"] == 2025 and "latest year" in r["how"], r
    assert chat_charts.to_numbers(r["data"])["fiscal_year"].max() == 2025

    # substituted metrics are reported
    assert ask("ICE revenue 2022 to 2025")["notes"] == []
    r = ask("Which company grew fastest?")
    assert r["params"]["metric"] == "Revenue" and "Revenue" in r["notes"][0], r["notes"]
    print("templates + get_data: ok")


def test_balance_sheet():
    r = ask("Show stockholders' equity for ICE")
    df = chat_charts.to_numbers(r["data"])
    assert df["fiscal_year"].tolist() == [2022, 2023, 2024, 2025], df
    assert df["fact_value"].tolist() == [19.2e9, 19.8e9, 23.6e9, 25.2e9], df   # not the 10-Q 1.0

    r = ask("Show FactSet stockholders equity 2023-2025")
    df = chat_charts.to_numbers(r["data"])
    assert df["fact_value"].tolist() == [4.2e9, 4.4e9, 4.6e9], df   # Aug 31, not Nov 30
    print("balance sheet (10-Q year end, August year end): ok")


def test_executive_templates():
    """v7 templates behind the Dashboard's new charts."""
    # Routing (keyword planner, real metric names)
    route = {
        "What is the gross profit margin for 2025": "gross_margin",
        "How do gross margins compare for ICE, NDAQ, CME, CBOE from 2022 to 2025?":
            "gross_margin",
        "How does free cash flow margin compare for ICE and its peers?": "fcf_margin",
        "Who has the best FCF?": "fcf_margin",
        "How much did ICE, NDAQ spend on acquisitions versus buybacks and dividends?":
            "cash_use",
        "How does ICE approach capital allocation?": "cash_use",
        "What is the net income margin in 2024": "margin_of",
        "Compare profit margins": "margin_of",
        "Compare operating margins": "operating_margin",
        "How do margins compare across ICE and its peers?": "operating_margin",
        "What is CME's EBITDA margin?": None,                       # not computable -> filings
        "What reasons did ICE give for acquiring Black Knight?": None,
        "How has ICE free cash flow changed since 2020?": "fcf_margin",
    }
    for question, template in route.items():
        assert plan_all(question)[0] == template, (question, plan_all(question))
    assert plan_all("What is the net income margin in 2024")[1] == NET_INCOME
    assert plan_all("Compare pretax margins")[1] == "Pretax Income"
    assert plan_all("ICE cost of revenue")[1] == "Cost of Revenue"
    assert plan_all("NDAQ transaction-based expenses")[1] == "Cost of Revenue"

    # gross_margin: cost of revenue first (NDAQ, CBOE), then ICE's supplement, then
    # reported gross profit (FDS); CME has none and drops out
    r = ask("How do gross margins compare for ICE, NDAQ, CME, CBOE and FactSet from 2022 to 2025?")
    df = chat_charts.to_numbers(r["data"])
    assert set(df["ticker"]) == {"ICE", "NDAQ", "CBOE", "FDS"}, df
    row = lambda t, y: df[(df["ticker"] == t) & (df["fiscal_year"] == y)].iloc[0]
    assert abs(row("NDAQ", 2024)["gross_margin"] - 0.55) < 1e-9          # 1 - 0.45, not 0.5
    assert row("NDAQ", 2024)["method"] == "Revenue - cost of revenue"
    assert abs(row("ICE", 2024)["gross_margin"] - 9.279 / 11.8) < 1e-9
    assert row("ICE", 2024)["method"] == sql_agent.SUPPLEMENT_METHOD
    assert abs(row("FDS", 2024)["gross_margin"] - 0.52) < 1e-9
    assert "Financial Statement Data Sets" in r["how"]
    spec, _ = chat_charts.prepare(r)
    assert spec["type"] == "line" and spec["y"] == "gross_margin" and spec["format"] == "percent"

    # fcf_margin = (0.4 - 0.05 - 0.03) of revenue; capex signs don't matter
    r = ask("Free cash flow for ICE and CME from 2022 to 2025")
    df = chat_charts.to_numbers(r["data"])
    assert len(df) == 8 and (df["fcf_margin"].round(9) == 0.32).all(), df
    assert chat_charts.prepare(r)[0]["y"] == "fcf_margin"

    # cash_use: totals over the years; ICE's 2023 acquisition dominates
    r = ask("Did ICE and NDAQ spend more on acquisitions or buybacks and dividends "
            "from 2022 to 2025?")
    df = chat_charts.to_numbers(r["data"]).set_index("ticker")
    assert abs(df.loc["ICE", "acquisitions"] - (9.6 + 11.8 + 12.6) * 0.01e9 - 9.9e9) < 1, df
    assert abs(df.loc["NDAQ", "shareholder_returns"] - (6.2 + 6.1 + 7.4 + 8.1) * 0.15e9) < 1
    spec, _ = chat_charts.prepare(r)
    assert (spec["type"], spec["x"], spec["y"]) == ("scatter", "acquisitions",
                                                   "shareholder_returns"), spec

    # margin_of: net income / revenue = 0.3
    r = ask("Compare net margins for ICE and CME in 2024")
    df = chat_charts.to_numbers(r["data"])
    assert (df["margin"].round(9) == 0.3).all() and set(df["ticker"]) == {"ICE", "CME"}
    spec, _ = chat_charts.prepare(r)
    assert spec["title"] == f"{NET_INCOME} as % of revenue" and spec["format"] == "percent"

    # A chart word in the question still wins over the template's default chart
    r = ask("Gross margins for ICE and NDAQ in 2024 as a bar chart")
    assert r["chart"]["type"] == "bar"
    print("executive templates (gross margin, FCF, cash use, margin of): ok")


class FakeAI:
    def __init__(self, plan):
        msg = types.SimpleNamespace(content=json.dumps(plan))
        reply = types.SimpleNamespace(choices=[types.SimpleNamespace(message=msg)])
        self.calls = []

        def create(**kwargs):
            self.calls.append(kwargs)
            return reply
        self.chat = types.SimpleNamespace(completions=types.SimpleNamespace(create=create))


def test_ai_paths():
    ai = FakeAI({"needs_data": True, "needs_filings": True,
                 "template": "change_between_years",
                 "params": {"metric": "Net Income", "tickers": ["ICE", "JPM", "ZZZZ"],
                            "year_from": 2022, "year_to": 2026}, "sql": None})
    r = sql_agent.get_data(ai, DB, "How did profit change?", SELECTED, YEARS, planner="ai")
    assert r["params"]["metric"] == NET_INCOME and r["params"]["tickers"] == ["ICE", "JPM"]
    assert r["params"]["year_to"] == 2025 and "years moved" in r["how"]
    assert r["notes"] == [], r["notes"]          # Net Income -> its full name: no note
    prompt = ai.calls[0]["messages"][0]["content"]
    assert "to date" in prompt and str(sql_agent.LATEST_YEAR) in prompt

    ai = FakeAI({"needs_data": True, "needs_filings": True, "template": "metric_by_year",
                 "params": {"metric": "EBITDA", "tickers": ["ICE"], "year_from": 2022,
                            "year_to": "latest"}, "sql": None})
    r = sql_agent.get_data(ai, DB, "ICE EBITDA to date", SELECTED, YEARS, planner="ai")
    assert r["params"]["metric"] == "Revenue" and r["params"]["year_to"] == 2025, r
    assert r["notes"] and "EBITDA" in r["notes"][0], r["notes"]

    ai = FakeAI({"needs_data": True, "needs_filings": True, "template": "metric_by_year",
                 "params": {"metric": "Operating Income", "tickers": ["ICE"]}, "sql": None,
                 "substitution": "EBITDA isn't tracked; showing Operating Income."})
    r = sql_agent.get_data(ai, DB, "ICE EBITDA", SELECTED, YEARS, planner="ai")
    assert r["notes"] == ["EBITDA isn't tracked; showing Operating Income."], r["notes"]

    # The AI planner is told the question's years, and generated SQL reports the years
    # it returned (not the sidebar's), so the filing search and sidebar can follow them.
    ai = FakeAI({"needs_data": True, "needs_filings": True, "template": None,
                 "sql": "SELECT ticker, YEAR(period_end) AS fiscal_year, fact_value "
                        "FROM fact_metric_annual WHERE canonical_name = 'Revenue' "
                        "AND form = '10-K' AND ticker = 'ICE'"})
    r = sql_agent.get_data(ai, DB, "ICE investing since 2020", SELECTED, YEARS, planner="ai")
    prompt = ai.calls[0]["messages"][0]["content"]
    assert "The question asks for 2020 through the latest year" in prompt
    assert "one column per metric" in prompt and "NOT enough" in prompt
    first = int(chat_charts.to_numbers(r["data"])["fiscal_year"].min())
    assert r["years"] == (first, 2025) and r["params"]["year_from"] == first, r["years"]

    ai = FakeAI({"needs_data": True, "needs_filings": True, "template": "metric_by_year",
                 "params": {"metric": "Revenue", "tickers": ["ICE"]}, "sql": None})
    r = sql_agent.get_data(ai, DB, "ICE revenue 2023 to 2024", SELECTED, YEARS, planner="ai")
    assert r["years"] == (2023, 2024), r["years"]    # question years fill the gaps
    prompt = ai.calls[0]["messages"][0]["content"]
    assert "fact_metric_annual" in prompt and "v_metric_resolved" in prompt
    assert "Metric dictionary" in prompt

    ai = FakeAI({"needs_data": True, "needs_filings": True, "template": None,
                 "sql": "SELECT ticker, fact_value FROM v_metric_resolved"})
    r = sql_agent.get_data(ai, DB, "Anything", SELECTED, YEARS, planner="ai")
    assert "v_metric_resolved" in r["error"], r

    ai = FakeAI({"needs_data": True, "needs_filings": True, "template": None,
                 "sql": "SELECT ticker, YEAR(period_end) AS fiscal_year, fact_value "
                        "FROM fact_metric_annual WHERE canonical_name = 'Revenue' "
                        "AND form = '10-K' AND ticker IN ('C', 'FDS')"})
    r = sql_agent.get_data(ai, DB, "Bank vs data revenue", SELECTED, YEARS, planner="ai")
    assert r["template"] == "generated" and r["params"]["tickers"] == ["C", "FDS"], r

    # Schema text hides staging tables and the slow views
    columns = pd.DataFrame(
        [("fact_metric_annual", "ticker", "varchar(32)", "MUL"),
         ("v_metric_resolved", "fact_id", "bigint", ""),
         ("stg_sec_financials", "source_key", "binary(32)", "PRI")],
        columns=["TABLE_NAME", "COLUMN_NAME", "COLUMN_TYPE", "COLUMN_KEY"])
    text = sql_agent.format_schema("sec_benchmark_test", columns, pd.DataFrame(
        columns=["TABLE_NAME", "COLUMN_NAME", "REFERENCED_TABLE_NAME", "REFERENCED_COLUMN_NAME"]))
    assert "fact_metric_annual(ticker" in text and "v_metric" not in text and "stg_" not in text

    # A ';' inside a comment or string no longer rejects the query; two statements keep
    # only the SELECT; writes are still refused.
    sql = ("WITH x AS (\n  -- capex; acquisitions; software\n  SELECT ticker FROM annual\n)"
           "\nSELECT * FROM x WHERE ticker <> 'A;B';\n")
    cleaned = sql_agent.clean_sql(sql)
    assert sql_agent.is_safe_sql(cleaned)[0] and "'A;B'" in cleaned and "--" not in cleaned
    assert sql_agent.clean_sql("SET @y = 2020; SELECT 1") == "SELECT 1"
    # only the SELECT is ever run; the write statements around it are dropped
    assert sql_agent.clean_sql("DROP TABLE x; SELECT 1; DELETE FROM y") == "SELECT 1"
    assert not sql_agent.is_safe_sql("SELECT 1; DROP TABLE x")[0]
    assert not sql_agent.is_safe_sql("UPDATE t SET a = 1")[0]
    assert sql_agent.is_safe_sql("SELECT * FROM t WHERE m = 'Set Aside Update'")[0]
    assert sql_agent.is_safe_sql("SELECT /*+ MAX_EXECUTION_TIME(1000) */ 1")[0]
    print("AI planner paths: ok")


# ---------------------------------------------------------------------------
# 4. Charts and dashboard filters
# ---------------------------------------------------------------------------
def spec_for(question, chart_type=None):
    r = ask(question)
    spec, df = chat_charts.prepare(r, chart_type)
    return r, spec, df


def test_charts():
    r, spec, df = spec_for("Show Nasdaq and Cboe revenue from 2023 to 2025")
    assert (spec["type"], spec["x"], spec["y"], spec["color"]) == \
        ("line", "fiscal_year", "fact_value", "ticker"), spec
    assert spec["title"] == "Revenue, 2023–2025" and spec["subtitle"] == "NDAQ, CBOE"
    assert spec["y_title"] == "Revenue (USD billions)" and df["_value"].max() < 10
    assert chat_charts.dashboard_filters(r, (2010, 2026)) == (["NDAQ", "CBOE"], (2023, 2025))

    r, spec, _ = spec_for("Who had the highest net income in 2024?")
    assert (spec["type"], spec["x"]) == ("bar", "ticker") and spec["title"] == f"{NET_INCOME}, 2024"

    _, spec, _ = spec_for("Which company grew revenue fastest?")
    assert spec["type"] == "grouped_bar" and spec["format"] == "percent", spec

    r, spec, df = spec_for("Show each exchange's share of revenue as a pie")
    assert spec["type"] == "pie" and set(df["fiscal_year"]) == {2025}
    _, spec, _ = spec_for("Which company grew revenue fastest?", chart_type="pie")
    assert spec["type"] == "bar" and "don't add up" in " ".join(spec["notes"]), spec

    assert chat_charts.prepare({"data": pd.DataFrame()}) == (None, None)

    try:
        import altair  # noqa: F401
    except ImportError:
        print("charts: ok (Altair not installed, chart specs skipped)")
        return
    for question in ["ICE revenue 2022 to 2025", "Which company grew revenue fastest?",
                     "Compare operating margins", "Who had the highest revenue in 2024?",
                     "How much did CME revenue grow from 2022 to 2025?", "Show ICE diluted EPS",
                     "Compare Citigroup, FactSet and ICE and its peers revenue"]:
        for kind in chat_charts.CHART_TYPES:
            chart, _ = chat_charts.build_chart(ask(question), kind)
            if chart is not None:
                chart.to_dict()
    print("charts: ok (Altair specs built for every chart type)")


# ---------------------------------------------------------------------------
# Numbers -> targeted filing searches (focus_search_v1)
# ---------------------------------------------------------------------------
def test_focus_search():
    # investing cash flow (USD millions) from the Dec 2026 demo question
    flows = {"ICE": [-10361, -786, 677, -8797, -921, -4249],
             "NDAQ": [-122, -2653, 49, -5994, -953, -1100],
             "CME": [-175.5, 58.4, -489.8, 20.9, -82.6, 1498.8],
             "CBOE": [-430.5, -352.7, -835.1, -55.1, -141.8, 450.2]}
    df = pd.DataFrame([(t, 2020 + i, v * 1e6) for t, vs in flows.items()
                       for i, v in enumerate(vs)],
                      columns=["ticker", "fiscal_year", "investing_cash_flow"])
    moves = focus_search.find_moves({"data": df, "chart": {"y": "investing_cash_flow"}})
    top = [(m["ticker"], m["year"]) for m in moves[:4]]
    assert top == [("ICE", 2020), ("ICE", 2023), ("NDAQ", 2023), ("NDAQ", 2021)], top
    assert ("ICE", 2021) not in [(m["ticker"], m["year"]) for m in moves]  # rebound year
    assert moves[0]["query"].startswith("ICE Intercontinental Exchange investing cash flow "
                                        "2020 acquisition")
    assert focus_search.find_moves({"data": df}, tickers={"CME"})[0]["ticker"] == "CME"

    # steadily growing revenue: the jump year, not the first or last year
    revenue = {"ICE": [8244, 9168, 9636, 9903, 11761, 12640]}
    df = pd.DataFrame([(t, 2020 + i, "Revenue", v * 1e6) for t, vs in revenue.items()
                       for i, v in enumerate(vs)],
                      columns=["ticker", "fiscal_year", "metric_name", "fact_value"])
    assert focus_search.find_moves({"data": df})[0]["year"] == 2024

    assert focus_search.find_moves({"data": None}) == []
    a = {"accession_number": "1", "text": "same"}
    assert focus_search.merge_hits([a], [dict(a), {"accession_number": "2", "text": "x"}]) \
        == [a, {"accession_number": "2", "text": "x"}]

    # The chart-type dropdown keeps the planner's column (it used to fall back to the
    # LAST numeric column, e.g. dividends_paid_usd instead of investing_cash_flow_usd)
    df = pd.DataFrame({"ticker": ["ICE", "ICE", "CME", "CME"], "fiscal_year": [2020, 2021] * 2,
                       "investing_cash_flow_usd": [-1e10, -7e8, -1.7e8, 5e7],
                       "dividends_paid_usd": [6e8, 7e8, 1e9, 1.1e9]})
    r = {"data": df, "template": "generated", "params": {},
         "chart": {"type": "area", "x": "fiscal_year", "y": "investing_cash_flow_usd",
                   "color": "ticker"}}
    for kind in ("area", "line", "grouped_bar"):
        spec, _ = chat_charts.prepare(r, kind)
        assert spec["y"] == "investing_cash_flow_usd", (kind, spec)
    assert not sql_agent._real_substitution("None — query uses available metrics.")
    assert not sql_agent._real_substitution("N/A")
    assert sql_agent._real_substitution("EBITDA isn't tracked; showing Operating Income.")
    print("numbers -> targeted filing searches: ok")


# ---------------------------------------------------------------------------
# Breakdown chart (what investing money went to)
# ---------------------------------------------------------------------------
def test_breakdown():
    df = pd.DataFrame(
        [("CBOE", 2020, -430.5e6, 47.4e6, None, 351.5e6, 201.2e6),
         ("CBOE", 2021, -352.7e6, 51.0e6, None, 151.5e6, 134.0e6),
         ("ICE", 2020, -10361e6, 180e6, 250e6, 9200e6, 5000e6),
         ("ICE", 2021, -786e6, 190e6, 300e6, 100e6, 50e6)],
        columns=["ticker", "fiscal_year", "investing_cash_flow_usd", "capex_ppe_usd",
                 "capex_software_usd", "acquisitions_net_usd", "goodwill_acquired_usd"])
    r = {"data": df, "template": "generated", "params": {},
         "chart": {"type": "area", "x": "fiscal_year", "y": "investing_cash_flow_usd",
                   "color": "ticker"}}
    assert chat_charts.planned_type(r) == "breakdown"
    spec, long = chat_charts.prepare(r)
    assert spec["type"] == "breakdown" and spec["facet"] == "ticker"
    assert spec["parts"] == ["Capex (PP&E)", "Capitalized software", "Acquisitions (net)"]
    assert "Goodwill acquired" in spec["notes"][1]        # not stacked (double counts)
    assert (long["_value"] > 0).all() and len(long) == 10     # CBOE has no software rows
    assert chat_charts.prepare(r, "line")[0]["type"] == "line"   # the dropdown still wins

    one = {"data": df[["ticker", "fiscal_year", "investing_cash_flow_usd", "capex_ppe_usd"]],
           "template": "generated", "params": {}, "chart": {"type": "area"}}
    assert chat_charts.planned_type(one) == "area"
    assert chat_charts.prepare(one, "breakdown")[0]["type"] == "grouped_bar"

    # revenue vs net income are not parts of spending: no automatic breakdown
    pl = pd.DataFrame({"ticker": ["ICE"] * 2, "fiscal_year": [2024, 2025],
                       "revenue_usd": [11.8e9, 12.6e9], "net_income_usd": [2.8e9, 3.1e9]})
    assert chat_charts.planned_type({"data": pl, "template": "generated",
                                     "chart": {"type": "line"}}) == "line"
    print("breakdown chart data: ok")


if __name__ == "__main__":
    test_companies_and_metrics()
    test_planner()
    test_real_metric_names()
    test_templates()
    test_executive_templates()
    test_balance_sheet()
    test_ai_paths()
    test_focus_search()
    test_breakdown()
    test_charts()
    print("All integration checks passed.")
