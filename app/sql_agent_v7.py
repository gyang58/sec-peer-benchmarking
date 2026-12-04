"""
sql_agent_v7.py — lets Boardroom Brief ask the RDS warehouse questions in SQL.
v7 reads the SCALED warehouse (schema sec_benchmark_test, ~2.5M fact rows, ~100 companies).

How a question is answered (called from ice_rds_app_v5.py):
  1. PLAN      Decide which SQL to run. Three planners:
                 - "rules"  (default, NO AI): keyword + regex matching picks a
                   ready-made TEMPLATE and fills its parameters.
                 - "rules_then_ai": rules first; the model plans only if they find nothing.
                 - "ai": the model picks a template or WRITES a new SELECT.
  2. CHECK     Generated SQL must be a single read-only SELECT (is_safe_sql).
  3. RUN       Query RDS. Template results are cached for an hour.
  4. ANSWER    The app combines [Data] with the filing excerpts [Source N]
               (ANSWER_SKELETON); chat_charts_v3.py draws the chart.

Read-only: nothing in this file writes to RDS.

v7.1 (Dec 2026):
  - "since 2022", "to now", "to date" run through the latest year with 10-K data
    (LATEST_YEAR placeholder, replaced in get_data), not the sidebar's end year.
  - question_years() reads the years once; get_data and the app's filing search both
    use them, and result["years"] is what the numbers cover (the app moves the
    sidebar there). Generated SQL reports the years it actually returned.
  - result["notes"] says when a metric is substituted (no metric named -> Revenue,
    net margin -> operating margin, an AI-chosen metric that isn't tracked, ICE's
    gross profit supplement). The app shows them and passes them to the answer.

v7 changes (from v6):
  - Four new templates that match the Dashboard's new charts (Bo's executive overview):
      gross_margin   (revenue - cost of revenue) / revenue, else reported gross profit;
                     ICE from GROSS_PROFIT_SUPPLEMENT (its custom tag, see below)
      fcf_margin     (operating cash flow - capex - capitalized software) / revenue
      cash_use       acquisitions vs. buybacks + dividends over the chosen years
      margin_of      any metric / revenue (net margin, pretax margin, ...)
  - Margin routing fixed: "gross (profit) margin" -> gross_margin, "net margin" /
    "profit margin" -> margin_of(Net Income), "free cash flow" -> fcf_margin,
    "acquisitions vs buybacks/dividends" or "capital allocation" -> cash_use.
    Only plain "margin" / "operating margin" runs operating_margin.
  - Synonyms for the new canonical metric Cost of Revenue (add_cost_of_revenue_v1.sql)
    and for Gross Profit.
  - Templates can carry a default chart, used when the question asks for none.
  - GROSS_PROFIT_SUPPLEMENT: ICE's "revenues less transaction-based expenses" (custom XBRL
    tag, not in the Company Facts API) from Bo's ice_gross_profit.py (SEC Financial
    Statement Data Sets). The Dashboard's gross margin chart uses the same numbers.

v6 changes (from v5):
  - METRIC_SYNONYMS checked against the live dim_canonical_metric list (59 metrics).
    Fixed: debt -> Long-Term Debt Total (was Long-Term Debt Current), capex ->
    Capex - PP&E, buybacks -> Common Stock Repurchases (both found nothing before),
    "dividends per share" -> Dividends Per Share Declared (was Dividends Paid), and
    synonyms added for cash, D&A, interest, taxes, SG&A, R&D, SBC, shares, employees, ...
  - Names ending in ')' or containing '&' now match ("Shares Outstanding (Cover Page)").
  - Question and chart words are looked for outside the metric's own name, so
    "Share-Based Compensation" no longer asks for a pie chart.
  - "gross margin" / "net margin" no longer run the operating-margin template.

v5 changes (from v4):
  - Every template reads fact_metric_annual (filled by notebook Cell 13): one resolved
    annual value per company, canonical metric and period, ~100x smaller than
    fact_financials. The ticker and metric filters sit INSIDE the CTE so MySQL uses the
    (ticker, canonical_name, period_end) index instead of ranking the whole table.
  - Same annual rules as prepare_annual() in the dashboard: full-year flows from
    10-K / 10-K/A; balance-sheet values kept when they fall on a fiscal year end
    (works for non-December year ends such as FactSet's August).
  - Metric names are canonical names from dim_canonical_metric. METRIC_SYNONYMS lists
    candidate names per idea and uses the first one that exists in the database.
  - ~100 tickers (companies_v1.ALL_TICKERS). Short / word-like tickers (C, MA, KEY)
    only match in capitals; company names (Moody's, JPMorgan) match in any case.
    "peers" / "all companies" mean the sidebar selection.
  - Row cap 200 -> 2,000, and a note when it is hit. Query limit 5 s -> 10 s.
  - The AI is told to use fact_metric_annual, never v_metric_resolved (which ranks
    every fact and takes minutes); generated SQL naming it is rejected.
"""
import json
import re
from datetime import date

import mysql.connector
import pandas as pd
import streamlit as st

from companies_v1 import ALL_TICKERS, COMPANY_ORDER, find_tickers, ordered_tickers

PLAN_MODEL = "gpt-5-mini"

ALLOWED_TICKERS = ALL_TICKERS
MAX_ROWS = 2000
QUERY_SECONDS = 10
ANNUAL_FORMS = "('10-K', '10-K/A')"

# ---------------------------------------------------------------------------
# 1. Schema description (fallback; describe_schema() reads the live one)
# ---------------------------------------------------------------------------
SCHEMA = """
MySQL 8 warehouse (database sec_benchmark_test):
  fact_metric_annual(fact_id, company_id, ticker, company_name, canonical_id,
      canonical_name, tier, unit, period_start, period_end, fact_value, source_tag,
      priority, accession_number, form, filing_date, fiscal_year, fiscal_period)
      -- one resolved annual / year-end value per company, canonical metric and period
  dim_canonical_metric(canonical_id, canonical_name, tier, note)
  dim_company(company_id, cik, ticker, company_name)
  fact_financials(fact_id, company_id, metric_id, filing_id, period_start_date_id,
      period_end_date_id, fact_value, unit, fiscal_year, fiscal_period, frame)  -- 2.5M rows
  dim_metric(metric_id, taxonomy, sec_tag, sec_label, description, canonical_metric)
  dim_date(date_id, full_date, calendar_year, calendar_quarter, month)
  dim_filing(filing_id, accession_number, company_id, form, filing_date)
  bridge_metric_tag(canonical_id, metric_id, priority, role, sign)
"""

# Every template starts from this CTE: one annual value per company, metric and
# calendar year of the period end. {tickers} and {metrics} are filled with
# placeholders by build_template_sql (the same named parameters appear twice).
#   - flows (revenue, income, cash flow): full-year periods (350-380 days) from 10-K
#   - balances (equity, assets): no start date; kept on a fiscal year end (an end date of
#     a 10-K full-year flow) or when the value comes from a 10-K
#   - one row per calendar year: USD-type units first, then the latest period end
#     (52/53-week years), then the newest filing
BASE_CTE = f"""
WITH year_ends AS (
    SELECT DISTINCT company_id, period_end
    FROM fact_metric_annual
    WHERE ticker IN ({{tickers}}) AND form IN {ANNUAL_FORMS}
      AND period_start IS NOT NULL
      AND DATEDIFF(period_end, period_start) BETWEEN 350 AND 380
),
annual AS (
    SELECT a.ticker, a.company_name, a.canonical_name AS metric_name, a.unit,
           YEAR(a.period_end) AS fiscal_year, a.fact_value, a.filing_date, a.source_tag,
           ROW_NUMBER() OVER (
               PARTITION BY a.ticker, a.canonical_name, YEAR(a.period_end)
               ORDER BY CASE WHEN a.unit IN ('USD', 'USD/shares', 'shares', 'pure')
                             THEN 0 ELSE 1 END,
                        a.period_end DESC, a.filing_date DESC, a.fact_id DESC) AS rn
    FROM fact_metric_annual a
    LEFT JOIN year_ends y ON y.company_id = a.company_id AND y.period_end = a.period_end
    WHERE a.ticker IN ({{tickers}}) AND a.canonical_name IN ({{metrics}})
      AND ((a.period_start IS NOT NULL AND a.form IN {ANNUAL_FORMS}
            AND DATEDIFF(a.period_end, a.period_start) BETWEEN 350 AND 380)
        OR (a.period_start IS NULL
            AND (y.company_id IS NOT NULL OR a.form IN {ANNUAL_FORMS})))
)
"""

# ---------------------------------------------------------------------------
# 2. Template library
#    "metrics" says which canonical names the CTE must fetch ("metric" = the param).
# ---------------------------------------------------------------------------
TEMPLATES = {
    "metric_by_year": {
        "description": "Values of one metric for chosen companies over a range of years "
                       "(e.g. 'ICE revenue 2022-2025').",
        "params": ["metric", "tickers", "year_from", "year_to"],
        "metrics": ["metric"],
        "sql": """
SELECT ticker, fiscal_year, metric_name, fact_value, unit
FROM annual
WHERE rn = 1 AND metric_name = %(metric)s
  AND fiscal_year BETWEEN %(year_from)s AND %(year_to)s
ORDER BY ticker, fiscal_year""",
    },
    "yoy_growth": {
        "description": "Year-over-year growth of one metric "
                       "(e.g. 'Which company grew revenue fastest in 2025?').",
        "params": ["metric", "tickers", "year_from", "year_to"],
        "metrics": ["metric"],
        "sql": """
SELECT ticker, fiscal_year, fact_value, prev_value,
       fact_value / prev_value - 1 AS yoy_growth
FROM (
    SELECT ticker, fiscal_year, fact_value,
           LAG(fact_value)  OVER (PARTITION BY ticker ORDER BY fiscal_year) AS prev_value,
           LAG(fiscal_year) OVER (PARTITION BY ticker ORDER BY fiscal_year) AS prev_year
    FROM annual
    WHERE rn = 1 AND metric_name = %(metric)s
) g
WHERE prev_year = fiscal_year - 1 AND prev_value > 0
  AND fiscal_year BETWEEN %(year_from)s AND %(year_to)s
ORDER BY fiscal_year, yoy_growth DESC""",
    },
    "operating_margin": {
        "description": "Operating margin (operating income / revenue) by company and year "
                       "(e.g. 'Compare operating margins since 2022').",
        "params": ["tickers", "year_from", "year_to"],
        "metrics": ["Revenue", "Operating Income"],
        "sql": """
SELECT r.ticker, r.fiscal_year,
       r.fact_value AS revenue,
       o.fact_value AS operating_income,
       o.fact_value / r.fact_value AS operating_margin
FROM annual r
JOIN annual o ON o.ticker = r.ticker AND o.fiscal_year = r.fiscal_year
             AND o.metric_name = 'Operating Income' AND o.rn = 1 AND o.unit = 'USD'
WHERE r.rn = 1 AND r.metric_name = 'Revenue' AND r.unit = 'USD' AND r.fact_value > 0
  AND r.fiscal_year BETWEEN %(year_from)s AND %(year_to)s
ORDER BY r.ticker, r.fiscal_year""",
    },
    "rank_in_year": {
        "description": "Rank companies on one metric in one year "
                       "(e.g. 'Who had the highest revenue in 2024?').",
        "params": ["metric", "tickers", "year"],
        "metrics": ["metric"],
        "sql": """
SELECT ticker, fact_value,
       RANK() OVER (ORDER BY fact_value DESC) AS rank_in_year
FROM annual
WHERE rn = 1 AND metric_name = %(metric)s AND fiscal_year = %(year)s
ORDER BY rank_in_year""",
    },
    "change_between_years": {
        "description": "Total change in one metric between two years "
                       "(e.g. 'How much did each company's revenue grow from 2022 to 2025?').",
        "params": ["metric", "tickers", "year_from", "year_to"],
        "metrics": ["metric"],
        "sql": """
SELECT a.ticker,
       a.fact_value AS start_value,
       b.fact_value AS end_value,
       b.fact_value / a.fact_value - 1 AS total_change
FROM annual a
JOIN annual b ON b.ticker = a.ticker AND b.metric_name = a.metric_name
             AND b.rn = 1 AND b.fiscal_year = %(year_to)s
WHERE a.rn = 1 AND a.metric_name = %(metric)s AND a.fiscal_year = %(year_from)s
  AND a.fact_value <> 0
ORDER BY total_change DESC""",
    },
}

# ICE reports gross profit only as "Revenues, less transaction-based expenses" under a custom
# tag (RevenuesLessTransactionBasedExpenses) that the SEC Company Facts API leaves out. Values
# from the SEC Financial Statement Data Sets (Bo's ice_gross_profit.py, 10-K full-year values).
# Add a line here when ICE files a new 10-K.
GROSS_PROFIT_SUPPLEMENT = {
    ("ICE", 2020): 6_036_000_000,
    ("ICE", 2021): 7_146_000_000,
    ("ICE", 2022): 7_292_000_000,
    ("ICE", 2023): 7_988_000_000,
    ("ICE", 2024): 9_279_000_000,
    ("ICE", 2025): 9_931_000_000,
}
SUPPLEMENT_METHOD = "Revenue less transaction-based expenses (SEC FSDS, custom ICE tag)"

TEMPLATES.update({
    "gross_margin": {
        "description": "Gross profit margin by company and year: (revenue - cost of revenue) / "
                       "revenue, else reported gross profit (e.g. 'Compare gross margins').",
        "params": ["tickers", "year_from", "year_to"],
        "metrics": ["Revenue", "Cost of Revenue", "Gross Profit"],
        "chart": {"type": "line", "y": "gross_margin"},
        "sql": """
SELECT r.ticker, r.fiscal_year,
       CASE WHEN c.fact_value IS NOT NULL THEN 'Revenue - cost of revenue'
            WHEN g.fact_value IS NOT NULL THEN 'Reported gross profit' END AS method,
       r.fact_value AS revenue,
       COALESCE(r.fact_value - ABS(c.fact_value), g.fact_value) AS gross_profit,
       COALESCE(r.fact_value - ABS(c.fact_value), g.fact_value) / r.fact_value AS gross_margin
FROM annual r
LEFT JOIN annual c ON c.ticker = r.ticker AND c.fiscal_year = r.fiscal_year
     AND c.metric_name = 'Cost of Revenue' AND c.rn = 1 AND c.unit = 'USD'
LEFT JOIN annual g ON g.ticker = r.ticker AND g.fiscal_year = r.fiscal_year
     AND g.metric_name = 'Gross Profit' AND g.rn = 1 AND g.unit = 'USD'
WHERE r.rn = 1 AND r.metric_name = 'Revenue' AND r.unit = 'USD' AND r.fact_value > 0
  AND r.fiscal_year BETWEEN %(year_from)s AND %(year_to)s
ORDER BY r.ticker, r.fiscal_year""",
    },
    "fcf_margin": {
        "description": "Free cash flow margin: (operating cash flow - capex - capitalized "
                       "software) / revenue (e.g. 'Who converts revenue into the most cash?').",
        "params": ["tickers", "year_from", "year_to"],
        "metrics": ["Revenue", "Operating Cash Flow", "Capex - PP&E",
                    "Capex - Capitalized Software"],
        "chart": {"type": "line", "y": "fcf_margin"},
        "sql": """
SELECT r.ticker, r.fiscal_year,
       r.fact_value AS revenue,
       o.fact_value AS operating_cash_flow,
       COALESCE(ABS(p.fact_value), 0) + COALESCE(ABS(s.fact_value), 0) AS capex,
       o.fact_value - COALESCE(ABS(p.fact_value), 0) - COALESCE(ABS(s.fact_value), 0)
           AS free_cash_flow,
       (o.fact_value - COALESCE(ABS(p.fact_value), 0) - COALESCE(ABS(s.fact_value), 0))
           / r.fact_value AS fcf_margin
FROM annual r
JOIN annual o ON o.ticker = r.ticker AND o.fiscal_year = r.fiscal_year
     AND o.metric_name = 'Operating Cash Flow' AND o.rn = 1 AND o.unit = 'USD'
LEFT JOIN annual p ON p.ticker = r.ticker AND p.fiscal_year = r.fiscal_year
     AND p.metric_name = 'Capex - PP&E' AND p.rn = 1 AND p.unit = 'USD'
LEFT JOIN annual s ON s.ticker = r.ticker AND s.fiscal_year = r.fiscal_year
     AND s.metric_name = 'Capex - Capitalized Software' AND s.rn = 1 AND s.unit = 'USD'
WHERE r.rn = 1 AND r.metric_name = 'Revenue' AND r.unit = 'USD' AND r.fact_value > 0
  AND r.fiscal_year BETWEEN %(year_from)s AND %(year_to)s
ORDER BY r.ticker, r.fiscal_year""",
    },
    "cash_use": {
        "description": "Cash spent on acquisitions vs. returned through buybacks and dividends, "
                       "totals over the years (e.g. 'Are they buying growth or returning cash?').",
        "params": ["tickers", "year_from", "year_to"],
        "metrics": ["Acquisition Spending Net of Cash Acquired", "Common Stock Repurchases",
                    "Dividends Paid"],
        "chart": {"type": "scatter", "x": "acquisitions", "y": "shareholder_returns"},
        "sql": """
SELECT ticker,
       SUM(CASE WHEN metric_name = 'Acquisition Spending Net of Cash Acquired'
                THEN ABS(fact_value) ELSE 0 END) AS acquisitions,
       SUM(CASE WHEN metric_name IN ('Common Stock Repurchases', 'Dividends Paid')
                THEN ABS(fact_value) ELSE 0 END) AS shareholder_returns
FROM annual
WHERE rn = 1 AND unit = 'USD' AND fiscal_year BETWEEN %(year_from)s AND %(year_to)s
GROUP BY ticker
ORDER BY shareholder_returns DESC""",
    },
    "margin_of": {
        "description": "Any metric as a share of revenue by company and year "
                       "(e.g. 'net margin' = net income / revenue, 'pretax margin').",
        "params": ["metric", "tickers", "year_from", "year_to"],
        "metrics": ["Revenue", "metric"],
        "chart": {"type": "line", "y": "margin"},
        "sql": """
SELECT r.ticker, r.fiscal_year, r.fact_value AS revenue, n.fact_value AS amount,
       n.fact_value / r.fact_value AS margin
FROM annual r
JOIN annual n ON n.ticker = r.ticker AND n.fiscal_year = r.fiscal_year
     AND n.metric_name = %(metric)s AND n.rn = 1 AND n.unit = 'USD'
WHERE r.rn = 1 AND r.metric_name = 'Revenue' AND r.unit = 'USD' AND r.fact_value > 0
  AND r.fiscal_year BETWEEN %(year_from)s AND %(year_to)s
ORDER BY r.ticker, r.fiscal_year""",
    },
})


def apply_gross_profit_supplement(df):
    """Fill ICE's gross profit from GROSS_PROFIT_SUPPLEMENT where the warehouse has no cost of
    revenue (same order as the Dashboard: cost of revenue, then supplement, then reported
    gross profit), and drop company-years with no gross profit at all."""
    df = df.copy()
    for col in ("revenue", "gross_profit", "gross_margin"):
        df[col] = pd.to_numeric(df[col].map(lambda v: None if v is None else float(v)))
    for i, row in df.iterrows():
        extra = GROSS_PROFIT_SUPPLEMENT.get((row["ticker"], int(row["fiscal_year"])))
        if extra is not None and row["method"] != "Revenue - cost of revenue":
            df.at[i, "gross_profit"] = extra
            df.at[i, "gross_margin"] = extra / row["revenue"]
            df.at[i, "method"] = SUPPLEMENT_METHOD
    out = df.dropna(subset=["gross_profit"]).reset_index(drop=True)
    out.attrs.update(df.attrs)
    return out


FAQ_QUESTIONS = [
    "Which company grew revenue fastest in the most recent year, and why?",
    "How do operating margins compare across ICE and its peers since 2022?",
    "How has ICE's revenue changed since 2022, and what drove it?",
]

ANSWER_SKELETON = (
    "Lay out the answer as: start with a single sentence that answers the question directly "
    "(no label or heading before it, no numbering); then 'Numbers:' with up to 4 bullets of "
    "key figures from [Data]; then 'Why:' with up to 3 bullets of reasons from the filing "
    "excerpts. Skip a section if its context is missing. Keep it under 150 words."
)


# ---------------------------------------------------------------------------
# 3. Database helpers
# ---------------------------------------------------------------------------
def _connect(db):
    return mysql.connector.connect(host=db["host"], port=3306, user=db["user"],
                                   password=db["password"], database=db["database"],
                                   connection_timeout=5)


def _run(db, sql, params=None):
    connection = _connect(db)
    try:
        cursor = connection.cursor()
        try:
            cursor.execute(f"SET SESSION MAX_EXECUTION_TIME = {QUERY_SECONDS * 1000}")
        except mysql.connector.Error:
            pass   # e.g. MariaDB doesn't have this setting
        cursor.execute(sql, params or {})
        rows = cursor.fetchmany(MAX_ROWS + 1)
        columns = cursor.column_names
        cursor.fetchall() if len(rows) > MAX_ROWS else None   # drain before closing
        cursor.close()
    finally:
        connection.close()
    df = pd.DataFrame(rows[:MAX_ROWS], columns=columns)
    df.attrs["truncated"] = len(rows) > MAX_ROWS
    return df


METRICS_SQL = """
SELECT cm.canonical_name
FROM dim_canonical_metric cm
WHERE EXISTS (SELECT 1 FROM fact_metric_annual a WHERE a.canonical_name = cm.canonical_name)
ORDER BY cm.tier, cm.canonical_name"""


@st.cache_data(ttl=3600, show_spinner=False)
def list_metrics(host, user, password, database):
    """Canonical metric names that have annual rows (what the templates can query)."""
    db = {"host": host, "user": user, "password": password, "database": database}
    return _run(db, METRICS_SQL)["canonical_name"].tolist()


def _placeholders(prefix, values):
    return (", ".join(f"%({prefix}{i})s" for i in range(len(values))),
            {f"{prefix}{i}": v for i, v in enumerate(values)})


def template_metrics(template_id, params):
    names = [params.get("metric") if m == "metric" else m
             for m in TEMPLATES[template_id]["metrics"]]
    return [m for m in names if m]


def build_template_sql(template_id, params):
    """Template + params -> (sql, query params). Shared by run_template and the tests."""
    params = dict(params)
    tickers = params.pop("tickers")
    ticker_marks, query_params = _placeholders("t", tickers)
    metric_marks, metric_params = _placeholders("m", template_metrics(template_id, params))
    query_params.update(metric_params)
    query_params.update(params)
    sql = BASE_CTE.format(tickers=ticker_marks, metrics=metric_marks) \
        + TEMPLATES[template_id]["sql"]
    return sql, query_params


@st.cache_data(ttl=3600, show_spinner=False)
def run_template(host, user, password, database, template_id, params_json):
    """Cached: the same template + parameters is answered from memory for an hour."""
    db = {"host": host, "user": user, "password": password, "database": database}
    sql, query_params = build_template_sql(template_id, json.loads(params_json))
    return _run(db, sql, query_params), sql


YEAR_BOUNDS_SQL = """
SELECT MIN(fiscal_year) AS first_year, MAX(fiscal_year) AS last_year
FROM annual WHERE rn = 1"""


@st.cache_data(ttl=3600, show_spinner=False)
def year_bounds(host, user, password, database, metric, tickers_json):
    """First and last year with annual data for a metric and these companies, cached."""
    db = {"host": host, "user": user, "password": password, "database": database}
    tickers = json.loads(tickers_json)
    ticker_marks, params = _placeholders("t", tickers)
    metric_marks, metric_params = _placeholders("m", [metric])
    params.update(metric_params)
    sql = BASE_CTE.format(tickers=ticker_marks, metrics=metric_marks) + YEAR_BOUNDS_SQL
    row = _run(db, sql, params).iloc[0]
    if row["first_year"] is None or pd.isna(row["first_year"]):
        return None
    return int(row["first_year"]), int(row["last_year"])


def clamp_years(params, bounds):
    """Move year_from / year_to / year inside the years that have data."""
    if not bounds:
        return params
    first, last = bounds
    params = dict(params)
    for key in ("year_from", "year_to", "year"):
        if key in params:
            params[key] = min(max(int(params[key]), first), last)
    return params


# ---------------------------------------------------------------------------
# 3b. What the AI is told about the database (read live, read-only, cached)
# ---------------------------------------------------------------------------
DATA_NOTES = """
How this data works (important for correct, FAST SQL):
- For annual figures use fact_metric_annual. It holds one resolved value per company,
  canonical metric (canonical_name), unit and period, already de-duplicated across
  filings and SEC tags (source_tag shows the tag used). Filter it by ticker and
  canonical_name: those columns are indexed.
- fact_financials has ~2.5 million rows. Only query it with a company_id filter, and
  only for things fact_metric_annual lacks (e.g. quarterly values). Never query the
  view v_metric_resolved: it ranks every fact and takes minutes.
- Flow metrics (revenue, income, cash flow) have period_start and period_end; full-year
  values span 350-380 days and come from form '10-K' or '10-K/A'.
- Balance-sheet metrics (equity, assets) have period_start IS NULL; use the value at
  the company's fiscal year end (a period_end of one of its 10-K full-year flows).
- fiscal_year / fiscal_period describe the FILING, not the period. For the year a
  number belongs to, use YEAR(period_end).
- Fiscal years differ (FactSet ends in August); the newest year may have no 10-K yet.
- Units: 'USD', 'USD/shares' (EPS), 'shares', 'pure' (ratios). Don't mix units.
- Banks and brokers often don't report Operating Income or Revenue the same way.
"""

# Staging/ETL tables and the slow views are not shown to the AI.
SKIP_TABLE_PREFIXES = ("stg_", "etl_", "v_")

COLUMNS_SQL = """
SELECT TABLE_NAME, COLUMN_NAME, COLUMN_TYPE, COLUMN_KEY
FROM information_schema.COLUMNS
WHERE TABLE_SCHEMA = %(schema)s
ORDER BY TABLE_NAME, ORDINAL_POSITION"""

FOREIGN_KEYS_SQL = """
SELECT TABLE_NAME, COLUMN_NAME, REFERENCED_TABLE_NAME, REFERENCED_COLUMN_NAME
FROM information_schema.KEY_COLUMN_USAGE
WHERE TABLE_SCHEMA = %(schema)s AND REFERENCED_TABLE_NAME IS NOT NULL
ORDER BY TABLE_NAME, COLUMN_NAME"""


def format_schema(database, columns, foreign_keys):
    """information_schema rows -> compact text: table(col TYPE PK, ...) + joins."""
    lines = [f"MySQL 8 database {database} (live schema):"]
    for table, cols in columns.groupby("TABLE_NAME", sort=False):
        if table.startswith(SKIP_TABLE_PREFIXES):
            continue
        parts = [f"{r.COLUMN_NAME} {r.COLUMN_TYPE}" + (" PK" if r.COLUMN_KEY == "PRI" else "")
                 for r in cols.itertuples()]
        lines.append(f"  {table}(" + ", ".join(parts) + ")")
    joins = [f"  {r.TABLE_NAME}.{r.COLUMN_NAME} -> {r.REFERENCED_TABLE_NAME}."
             f"{r.REFERENCED_COLUMN_NAME}"
             for r in foreign_keys.itertuples()
             if not r.TABLE_NAME.startswith(SKIP_TABLE_PREFIXES)]
    if joins:
        lines.append("Joins (foreign keys):")
        lines += joins
    return "\n".join(lines)


def format_metrics(df, max_rows=150, max_text=120):
    lines = []
    for row in df.head(max_rows).itertuples(index=False):
        values = [str(v)[:max_text] for v in row if v is not None and str(v) != ""]
        lines.append("  - " + " | ".join(values))
    header = " | ".join(df.columns)
    more = f"\n  ... {len(df) - max_rows} more not shown" if len(df) > max_rows else ""
    return f"Metric dictionary ({header}):\n" + "\n".join(lines) + more


@st.cache_data(ttl=3600, show_spinner=False)
def describe_schema(host, user, password, database):
    db = {"host": host, "user": user, "password": password, "database": database}
    try:
        columns = _run(db, COLUMNS_SQL, {"schema": database})
        if columns.empty:
            return SCHEMA
        foreign_keys = _run(db, FOREIGN_KEYS_SQL, {"schema": database})
        return format_schema(database, columns, foreign_keys)
    except Exception:
        return SCHEMA


@st.cache_data(ttl=3600, show_spinner=False)
def describe_metrics(host, user, password, database):
    """Canonical metric list for the AI (dim_metric has thousands of raw SEC tags)."""
    db = {"host": host, "user": user, "password": password, "database": database}
    try:
        df = _run(db, "SELECT canonical_name, tier, note FROM dim_canonical_metric "
                      "ORDER BY tier, canonical_name")
        return format_metrics(df) if not df.empty else ""
    except Exception:
        return ""


def database_context(db):
    schema = describe_schema(db["host"], db["user"], db["password"], db["database"])
    metrics = describe_metrics(db["host"], db["user"], db["password"], db["database"])
    return "\n\n".join(part for part in (schema, metrics, DATA_NOTES) if part)


# ---------------------------------------------------------------------------
# 4. Safety check for generated SQL
# ---------------------------------------------------------------------------
FORBIDDEN = re.compile(
    r"\b(insert|update|delete|drop|alter|create|truncate|replace|grant|revoke|"
    r"rename|call|load|handler|lock|unlock|set|into\s+outfile|into\s+dumpfile)\b",
    re.IGNORECASE)
TOO_SLOW = re.compile(r"\bv_metric_resolved\b", re.IGNORECASE)


# a quoted string, a -- or # comment to end of line, or a /* */ comment (not /*+ hints */)
_SQL_PARTS = re.compile(r"('(?:[^'\\]|\\.|'')*')|(--[^\n]*|#[^\n]*|/\*(?!\+).*?\*/)",
                        re.DOTALL)


def clean_sql(sql):
    """Generated SQL as it will run: comments removed (a ';' inside a comment used to
    reject the whole query as 'More than one statement'), trailing ';' dropped, and if
    the model sent several statements, only the first SELECT / WITH one."""
    sql = _SQL_PARTS.sub(lambda m: m.group(1) or " ", sql or "").strip()
    statements, start = [], 0
    code = _SQL_PARTS.sub(lambda m: "x" * len(m.group(0)), sql)   # same length, no strings
    for i, ch in enumerate(code):
        if ch == ";":
            statements.append(sql[start:i].strip())
            start = i + 1
    statements.append(sql[start:].strip())
    statements = [s for s in statements if s]
    selects = [s for s in statements if re.match(r"^(with|select)\b", s, re.IGNORECASE)]
    return selects[0] if selects else (statements[0] if statements else "")


def is_safe_sql(sql):
    """Allow exactly one read-only statement that starts with WITH or SELECT.
    Keywords are checked outside quoted strings, so a metric name can't trip them."""
    body = sql.strip().rstrip(";").strip()
    code = _SQL_PARTS.sub(lambda m: "''" if m.group(1) else " ", body)
    if ";" in code:
        return False, "More than one statement."
    if not re.match(r"^(with|select)\b", code, re.IGNORECASE):
        return False, "Only SELECT queries are allowed."
    if FORBIDDEN.search(code):
        return False, "Query contains a write or admin keyword."
    if TOO_SLOW.search(body):
        return False, "v_metric_resolved ranks every fact (minutes); use fact_metric_annual."
    return True, ""


# ---------------------------------------------------------------------------
# 5a. Planning WITHOUT AI: keyword rules -> template + params
# ---------------------------------------------------------------------------
PEER_WORDS = ["peers", "peer group", "competitors", "rivals", "all companies",
              "each company", "every company", "all four", "exchanges", "selected companies"]

# Everyday words -> candidate canonical names (first one that exists in the database
# wins; if none exists, a canonical name containing the key's words is used).
# v6: candidates checked against the live dim_canonical_metric list (Dec 2026).
METRIC_SYNONYMS = {
    "Revenue": (["Revenue"],
                ["revenue", "revenues", "sales", "top line", "top-line", "turnover"]),
    "Operating Income": (["Operating Income"],
                         ["operating income", "operating profit", "ebit",
                          "income from operations"]),
    "Net Income": (["Net Income Attributable to Parent"],
                   ["net income", "net profit", "net earnings", "profit", "earnings",
                    "bottom line"]),
    "Diluted EPS": (["Diluted EPS"],
                    ["eps", "earnings per share", "diluted eps", "diluted earnings per share"]),
    "Basic EPS": (["Basic EPS"], ["basic eps", "basic earnings per share"]),
    "Operating Cash Flow": (["Operating Cash Flow"],
                            ["operating cash flow", "cash flow from operations",
                             "cash from operations", "cash flow", "cfo"]),
    "Investing Cash Flow": (["Investing Cash Flow"],
                            ["investing cash flow", "cash flow from investing"]),
    "Financing Cash Flow": (["Financing Cash Flow"],
                            ["financing cash flow", "cash flow from financing"]),
    "Operating Expenses": (["Operating Expenses"],
                           ["operating expenses", "opex", "expenses", "costs"]),
    "Stockholders Equity": (["Stockholders Equity Attributable to Parent"],
                            ["stockholders equity", "shareholders equity",
                             "shareholder equity", "stockholder equity",
                             "book value", "equity"]),
    "Total Equity": (["Total Equity Including Noncontrolling Interests"],
                     ["total equity"]),
    "Total Assets": (["Total Assets"], ["total assets", "assets", "balance sheet size"]),
    "Total Liabilities": (["Total Liabilities"], ["total liabilities", "liabilities"]),
    "Long-Term Debt": (["Long-Term Debt Total"],
                       ["long-term debt", "long term debt", "debt", "borrowings",
                        "total debt"]),
    "Short-Term Debt": (["Short-Term Debt"], ["short-term debt", "short term debt"]),
    "Cash": (["Cash and Cash Equivalents"],
             ["cash", "cash balance", "cash and equivalents", "cash on hand"]),
    "Capital Expenditures": (["Capex - PP&E"],
                             ["capital expenditures", "capital expenditure", "capex",
                              "capital spending"]),
    "Capitalized Software": (["Capex - Capitalized Software"],
                             ["capitalized software", "software capex"]),
    "Acquisition Spending": (["Acquisition Spending Net of Cash Acquired"],
                             ["acquisition spending", "spending on acquisitions", "spend on acquisitions",
                              "spent on acquisitions", "cash paid for acquisitions",
                              "m&a spending"]),
    "Acquisition Costs": (["Acquisition-Related Costs"],
                          ["acquisition costs", "acquisition-related costs",
                           "deal costs", "integration costs"]),
    "Dividends Paid": (["Dividends Paid"], ["dividends", "dividend", "dividends paid"]),
    "Dividends Per Share": (["Dividends Per Share Declared"],
                            ["dividends per share", "dividend per share", "dps"]),
    "Share Repurchases": (["Common Stock Repurchases"],
                          ["buybacks", "buyback", "share repurchases", "stock repurchases",
                           "repurchases"]),
    "Depreciation and Amortization": (["Depreciation and Amortization"],
                                      ["depreciation and amortization", "d&a",
                                       "depreciation"]),
    "Intangible Amortization": (["Intangible Asset Amortization"],
                                ["amortization of intangibles", "intangible amortization"]),
    "Interest Expense": (["Interest Expense"], ["interest expense", "interest costs"]),
    "Income Tax Expense": (["Income Tax Expense"],
                           ["income tax expense", "tax expense", "income taxes", "taxes"]),
    "Effective Tax Rate": (["Effective Income Tax Rate"],
                           ["effective tax rate", "tax rate", "effective income tax rate"]),
    "Pretax Income": (["Pretax Income"],
                      ["pretax income", "pre-tax income", "income before taxes",
                       "earnings before taxes"]),
    "SG&A": (["SG&A Expense"], ["sg&a", "sga", "selling general and administrative"]),
    "R&D": (["R&D Expense"], ["r&d", "research and development"]),
    "Share-Based Compensation": (["Share-Based Compensation"],
                                 ["stock-based compensation", "stock based compensation",
                                  "share-based compensation", "sbc"]),
    "Shares Outstanding": (["Shares Outstanding (Cover Page)"],
                           ["shares outstanding", "share count"]),
    "Diluted Shares": (["Weighted Average Diluted Shares"],
                       ["diluted shares", "weighted average shares"]),
    "Employees": (["Employees"], ["employees", "headcount", "staff", "workforce"]),
    "Goodwill": (["Goodwill"], ["goodwill"]),
    "Property Plant and Equipment": (["Property Plant and Equipment Net"],
                                     ["pp&e", "ppe", "property plant and equipment",
                                      "fixed assets"]),
    "Market Cap Proxy": (["Public Float (Cover Page)"], ["public float", "float"]),
    "Cost of Revenue": (["Cost of Revenue"],
                        ["cost of revenue", "cost of revenues", "cost of sales", "cogs",
                         "transaction-based expenses", "transaction based expenses"]),
    "Gross Profit": (["Gross Profit"], ["gross profit", "net revenue", "net revenues"]),
}


def resolve_metric(key, metrics):
    """Canonical name in the database for a METRIC_SYNONYMS key, or None."""
    candidates, _ = METRIC_SYNONYMS.get(key, ([key], []))
    for name in candidates:
        if name in metrics:
            return name
    words = key.lower().replace("-", " ").split()
    for name in metrics:          # e.g. "Net Income Attributable to Parent" for "Net Income"
        lower = name.lower().replace("-", " ").replace("'", "")
        if all(w in lower for w in words):
            return name
    return None


NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
                "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}

MARGIN_WORDS = ["margin", "margins", "profitability"]
# v7: questions that match the Dashboard's executive charts (checked on the FULL question,
# before the metric name is taken out, so "gross profit margin" is not read as "margin").
GROSS_MARGIN_WORDS = ["gross margin", "gross margins", "gross profit margin",
                      "gross profit margins"]
FCF_WORDS = ["free cash flow", "fcf", "free cash flow margin", "cash conversion",
             "turns revenue into cash", "turn revenue into cash"]
ACQUISITION_WORDS = ["acquisitions", "acquisition spending", "m&a", "acquiring",
                     "buying growth", "deals"]
RETURN_WORDS = ["buybacks", "buyback", "share repurchases", "stock repurchases",
                "repurchases", "dividends", "dividend", "shareholder returns",
                "returning cash", "return cash", "returned cash", "returns to shareholders"]
CASH_USE_WORDS = ["capital allocation", "uses of cash", "use of cash", "cash deployment",
                  "deploy cash", "deploying cash"]
# "net margin" etc. -> margin_of with this metric
MARGIN_OF = [(["net margin", "net margins", "net income margin", "net profit margin",
               "profit margin", "profit margins"], "Net Income"),
             (["pretax margin", "pre-tax margin", "pretax margins"], "Pretax Income")]

# Margins the operating_margin template does NOT compute: these fall through to the
# metric itself (e.g. "gross margin" -> Gross Profit), or to the AI planner.
OTHER_MARGINS = ["ebitda margin", "ebitda margins", "contribution margin",
                 "interest margin", "net interest margin"]
GROWTH_WORDS = ["growth", "grow", "grew", "growing", "yoy", "year-over-year",
                "year over year", "fastest", "slowest", "increase", "increased",
                "decline", "declined", "shrink", "shrank"]
TOTAL_WORDS = ["how much", "total", "overall", "cumulative", "between"]
RANK_WORDS = ["highest", "largest", "biggest", "lowest", "smallest", "rank",
              "ranking", "leader", "leads", "bigger", "larger"]

CHART_WORDS = [
    ("pie", ["pie", "pie chart", "share", "shares of", "breakdown", "proportion",
             "split", "mix", "percent of total", "portion"]),
    ("area", ["area chart", "stacked area", "area graph"]),
    ("scatter", ["scatter", "scatter plot", "plot against"]),
    ("grouped_bar", ["grouped bar", "side by side", "side-by-side", "clustered"]),
    ("bar", ["bar chart", "bar graph", "bars", "bar", "column chart"]),
    ("line", ["line chart", "line graph", "trend", "trends", "over time", "trajectory"]),
    ("table", ["table", "just the numbers", "list the"]),
]
CHART_TYPE_NAMES = [kind for kind, _ in CHART_WORDS]


def _phrase(phrase):
    """Whole-phrase regex. Plain \\b fails next to ')' or '&' (e.g. 'Shares Outstanding
    (Cover Page)', 'SG&A'), so word edges are checked with lookarounds instead."""
    return r"(?<![\w&])" + re.escape(phrase) + r"(?![\w&])"


def _has_any(text, words):
    return any(re.search(_phrase(w), text) for w in words)


def _find_chart(text):
    for kind, words in CHART_WORDS:
        if _has_any(text, words):
            return {"type": kind}
    return None


def _clean_chart(chart):
    if not isinstance(chart, dict) or chart.get("type") not in CHART_TYPE_NAMES:
        return None
    return {k: str(v) for k, v in chart.items()
            if k in ("type", "x", "y", "color", "title") and v}


def _find_tickers(question, text, selected):
    """Named companies; 'peers' adds the sidebar selection."""
    named = find_tickers(question)
    if _has_any(text, PEER_WORDS):
        return ordered_tickers(list(selected) + named)
    return named


def _find_metric(text, metrics):
    """(metric, phrase that matched). Longest phrase wins, so 'operating income' beats
    'income' and 'dividends per share' beats 'dividends'."""
    phrases = [(m.lower().replace("'", ""), m) for m in metrics]
    for key, (_, words) in METRIC_SYNONYMS.items():
        name = resolve_metric(key, metrics)
        if name:
            phrases += [(w, name) for w in words]
    for phrase, metric in sorted(phrases, key=lambda pm: -len(pm[0])):
        if re.search(_phrase(phrase), text):
            return metric, phrase
    return None, None


# "since 2022", "2022 to now", "revenue to date" run through the LATEST year with 10-K
# data, not the sidebar's end year. The planners return LATEST_YEAR and get_data swaps in
# the real last year for those companies and that metric.
LATEST_YEAR = 9999
THROUGH_LATEST = r"\b(since|(?:up\s+)?to\s+now|to\s+date)\b"


def _find_years(text, year_range):
    years = sorted({int(y) for y in re.findall(r"\b(20\d{2}|19\d{2})\b", text)})
    last_n = re.search(r"\b(?:last|past|previous)\s+(\d+|" + "|".join(NUMBER_WORDS)
                       + r")\s+(?:fiscal\s+)?years\b", text)
    to_latest = re.search(THROUGH_LATEST, text)
    if len(years) >= 2:
        return years[0], years[-1], True
    if len(years) == 1:
        if to_latest:
            return years[0], LATEST_YEAR, True
        if re.search(r"\b(from|after|starting)\s+" + str(years[0]), text):
            return years[0], year_range[1], True
        return years[0], years[0], True
    if last_n:
        n = last_n.group(1)
        n = int(n) if n.isdigit() else NUMBER_WORDS[n]
        return year_range[1] - n + 1, year_range[1], True
    if to_latest:
        return year_range[0], LATEST_YEAR, True
    return year_range[0], year_range[1], False


def _normalize(question):
    return re.sub(r"['’]", "", re.sub(r"['’]s\b", "", question.lower()))


def question_years(question, year_range):
    """(year_from, year_to, explicit) asked for in the question; the sidebar's years when
    it names none. year_to may be LATEST_YEAR ("since 2020", "to date"). The app parses
    once and gives the result to get_data and to the filing search, so both use the
    same years."""
    return _find_years(_normalize(question), year_range)


def rule_plan(question, metrics, selected, year_range, years=None):
    """Keyword planner: no AI. Returns the same dict shape as plan()."""
    text = _normalize(question)
    tickers = _find_tickers(question, text, selected) or list(selected)
    metric, phrase = _find_metric(text, metrics)
    year_from, year_to, explicit_years = years or _find_years(text, year_range)
    # v6: look for question/chart words OUTSIDE the metric's own name, so
    # "Share-Based Compensation" doesn't ask for a pie ("share") and
    # "Total Costs and Expenses" doesn't count as "total".
    rest = re.sub(_phrase(phrase), " ", text) if phrase else text

    template = None
    substitution = None
    margin_metric = next((key for words, key in MARGIN_OF if _has_any(text, words)), None)
    if (_has_any(text, ACQUISITION_WORDS) and _has_any(text, RETURN_WORDS)) \
            or _has_any(text, CASH_USE_WORDS):
        template = "cash_use"
    elif _has_any(text, FCF_WORDS):
        template = "fcf_margin"
    elif _has_any(text, GROSS_MARGIN_WORDS):
        template = "gross_margin"
    elif margin_metric and resolve_metric(margin_metric, metrics):
        template = "margin_of"
        metric = resolve_metric(margin_metric, metrics)
    elif _has_any(text, MARGIN_WORDS):
        # plain "margin(s)" or "operating margin"; margins we can't compute -> filings only
        template = None if _has_any(text, OTHER_MARGINS) else "operating_margin"
        if template and margin_metric:
            substitution = (f"{margin_metric} isn't in the warehouse, so this shows "
                            "operating margin instead.")
    elif (_has_any(rest, GROWTH_WORDS) and _has_any(rest, TOTAL_WORDS)
          and explicit_years and year_from != year_to):
        template = "change_between_years"
    elif _has_any(rest, GROWTH_WORDS):
        template = "yoy_growth"
    elif _has_any(rest, RANK_WORDS) and metric:
        template = "rank_in_year"
    elif metric:
        template = "metric_by_year"

    if template is None:
        return {"needs_data": False, "needs_filings": True,
                "template": None, "params": None, "sql": None}

    params = {"tickers": tickers, "year_from": year_from, "year_to": year_to,
              "year": year_to}
    if "metric" in TEMPLATES[template]["params"]:
        params["metric"] = metric or resolve_metric("Revenue", metrics) or "Revenue"
        if not metric:
            substitution = ("The question names no metric the warehouse tracks, so this "
                            f"shows {params['metric']}.")
    return {"needs_data": True, "needs_filings": True, "template": template,
            "params": params, "sql": None, "explicit_years": explicit_years,
            "chart": _find_chart(rest), "substitution": substitution}


# ---------------------------------------------------------------------------
# 5b. Planning WITH AI
# ---------------------------------------------------------------------------
def _plan_prompt(metrics, selected, year_range, db_context=None, years=None):
    templates = "\n".join(
        f'- "{tid}": {t["description"]} Params: {t["params"]}'
        for tid, t in TEMPLATES.items())
    example_cte = BASE_CTE.format(tickers="'ICE', 'CME'", metrics="'Revenue'")
    return f"""You plan how to answer a question about ICE and other financial companies.
Two data sources exist:
- RDS: annual financial figures (SQL). Canonical metrics available: {metrics}
- Filings: SEC filing text (searched separately), for reasons, strategy, risks, deals.

{db_context or SCHEMA}

For annual figures, start from this tested CTE (fill in the tickers and metrics you
need) and select FROM annual WHERE rn = 1. It reads fact_metric_annual and already
applies the rules above:
{example_cte}

Ready-made templates (prefer one when it fits):
{templates}

Companies in the warehouse (tickers): {ALLOWED_TICKERS}
Default companies (sidebar): {selected}. Default years: {year_range[0]}-{year_range[1]}.
{_years_line(years)}
"Peers" means the sidebar companies unless the question names others.
When the question asks what money goes to, a breakdown, or several kinds of something
(e.g. investing: capex, capitalized software, acquisitions; cash returned: buybacks and
dividends), write your own SQL with one column per metric. A single-metric template is
NOT enough for these; use a template only when one metric answers the question.
Keep to what was asked: investing = investing cash flow and its parts (capex, capitalized
software, acquisitions); add buybacks or dividends only if the question asks about them.
"Since <year>", "to now" and "to date" mean through the LATEST year with data (if you
use a template, set year_to to {LATEST_YEAR}; in your own SQL put no upper year bound).
"substitution": only when ONE specific metric the question names is not in the list and
you show another instead (e.g. "EBITDA isn't tracked; showing Operating Income");
otherwise null. Never narrow a breakdown to one metric to avoid a substitution.
Use only those tickers and metric names exactly as listed.
Always include ticker and fiscal_year (when relevant) in generated SQL.

Also choose how to chart the result. Chart types:
- "line": trend over time (x = a year/date column, one line per company)
- "bar": compare companies on one value each (x = ticker)
- "grouped_bar": compare companies across a few years, good for growth rates
- "area": stacked positive totals over time
- "pie": parts of a whole - one POSITIVE amount per company in ONE year
  (never for growth rates, margins or other percentages)
- "scatter": two measures against each other (x and y are both numeric columns)
- "table": when a chart would not help
For templates you may give only "type"; for your own SQL also give x, y and color
(use the ticker column for color).

Return JSON only:
{{"needs_data": true/false, "needs_filings": true/false,
  "template": "<template id>" or null,
  "params": {{...}} or null,
  "sql": "<one full MySQL SELECT (or WITH ... SELECT) statement>" or null,
  "chart": {{"type": "<chart type>", "x": "<column>", "y": "<column>",
             "color": "<column>", "title": "<short title>"}} or null,
  "substitution": "<one sentence>" or null}}
Use "template" + "params" when a template fits; otherwise write "sql".
If the question needs no numbers, set needs_data false and leave the rest null."""


def _years_line(years):
    """The years already read from the question, for the AI planner (or nothing)."""
    if not years or not years[2]:
        return ""
    year_from, year_to, _ = years
    if year_to == LATEST_YEAR:
        return (f"The question asks for {year_from} through the latest year (template: "
                f"year_from {year_from}, year_to {LATEST_YEAR}; own SQL: no upper bound).")
    return (f"The question asks for {year_from}-{year_to}: use exactly these years "
            "(not the default years).")


def plan(client, question, metrics, selected, year_range, db_context=None, years=None):
    response = client.chat.completions.create(
        model=PLAN_MODEL,
        reasoning_effort="minimal",
        response_format={"type": "json_object"},
        messages=[{"role": "system", "content":
                   _plan_prompt(metrics, selected, year_range, db_context, years)},
                  {"role": "user", "content": question}])
    return json.loads(response.choices[0].message.content)


def _year_value(value, default):
    """int year; 'latest' / 'now' / 'present' (or LATEST_YEAR) -> LATEST_YEAR."""
    if isinstance(value, str) and value.strip().lower() in ("latest", "now", "present",
                                                              "today", "current"):
        return LATEST_YEAR
    try:
        return int(value or default)
    except (TypeError, ValueError):
        return int(default)


def _clean_params(template_id, params, selected, year_range, metrics, notes=None):
    """Fill gaps with sidebar defaults and reject anything outside the allowed lists.
    A metric swapped for Revenue is reported in notes."""
    params = dict(params or {})
    tickers = [t for t in params.get("tickers") or selected if t in ALLOWED_TICKERS]
    params["tickers"] = ordered_tickers(tickers or list(selected))
    for key, default in [("year_from", year_range[0]), ("year_to", year_range[1]),
                         ("year", year_range[1])]:
        if key in TEMPLATES[template_id]["params"]:
            params[key] = _year_value(params.get(key), default)
    if "metric" in TEMPLATES[template_id]["params"]:
        if params.get("metric") not in metrics:
            asked = params.get("metric") or ""
            resolved = resolve_metric(asked, metrics) if asked else None
            params["metric"] = resolved or resolve_metric("Revenue", metrics) or "Revenue"
            if not resolved and notes is not None:
                notes.append(f"{asked} isn't in the warehouse, so this shows "
                             f"{params['metric']} instead." if asked else
                             f"No metric was chosen, so this shows {params['metric']}.")
    return {k: v for k, v in params.items() if k in TEMPLATES[template_id]["params"]}


# ---------------------------------------------------------------------------
# 6. Entry point used by the app
# ---------------------------------------------------------------------------
PLANNERS = {
    "rules": "Keywords (no AI)",
    "rules_then_ai": "Keywords, then AI if no match",
    "ai": "AI plans / writes SQL",
}


# Generated SQL that returns several kinds of investment gets a total_investment column:
# their sum as money spent (positive), charted instead of the net investing cash flow
# (negative = outflow). Results without these columns are left alone.
INVESTMENT_TOTAL = "total_investment"
INVESTMENT_HINTS = ("capex", "capital_expend", "software", "acquisition", "purchase")
NOT_INVESTMENT = ("cash_flow", "total", "goodwill", "repurchase", "buyback", "dividend",
                  "proceeds", "sale")


def _to_float(series):
    return pd.to_numeric(series.map(lambda v: float(v) if v is not None else None),
                         errors="coerce")


def add_investment_total(df, chart):
    """(df, chart, parts). With 2+ investment columns, adds total_investment = sum of
    their absolute values and points the chart at it."""
    parts = [c for c in df.columns
             if any(h in c.lower() for h in INVESTMENT_HINTS)
             and not any(w in c.lower() for w in NOT_INVESTMENT)
             and _to_float(df[c]).notna().any()]
    if len(parts) < 2 or INVESTMENT_TOTAL in df.columns:
        return df, chart, []
    df = df.copy()
    df[INVESTMENT_TOTAL] = sum(_to_float(df[c]).abs().fillna(0) for c in parts)
    df.loc[pd.concat([_to_float(df[c]) for c in parts], axis=1).isna().all(axis=1),
           INVESTMENT_TOTAL] = None
    chart = dict(chart or {})
    chart["y"] = INVESTMENT_TOTAL
    chart["title"] = "Total investment (" + " + ".join(
        c.replace("_usd", "").replace("_", " ") for c in parts) + ")"
    return df, chart, parts


def _real_substitution(text):
    """The AI sometimes writes 'None - ...' or 'N/A' instead of null."""
    if not isinstance(text, str) or not text.strip():
        return False
    first = text.strip().lower().split()[0].strip(".,:;—-")
    return first not in ("none", "null", "n/a", "na", "no", "nothing")


def _year_span(df):
    """(first, last) fiscal_year in a generated-SQL result, or (None, None)."""
    if "fiscal_year" not in df.columns:
        return None, None
    years = pd.to_numeric(df["fiscal_year"], errors="coerce").dropna()
    return (int(years.min()), int(years.max())) if len(years) else (None, None)


def _truncation_note(df):
    return f" (first {MAX_ROWS:,} rows only)" if df.attrs.get("truncated") else ""


def get_data(client, db, question, selected, year_range, planner="rules", years=None):
    """Returns a dict: needs_filings, data (DataFrame or None), sql, how, error,
    template, params, planner, chart, notes, years.
    years: question_years() result (parsed here if not given). result["years"] is the
    (year_from, year_to) the numbers actually cover, or None when no SQL ran."""
    metrics = list_metrics(db["host"], db["user"], db["password"], db["database"])
    selected = ordered_tickers(selected or COMPANY_ORDER)
    years = years or question_years(question, year_range)
    # the question's years replace the sidebar's as defaults for every planner
    asked_range = (years[0], years[1]) if years[2] else tuple(year_range)
    db_context = None

    used = "rules"
    if planner in ("rules", "rules_then_ai"):
        p = rule_plan(question, metrics, selected, year_range, years)
        if not p.get("needs_data") and planner == "rules_then_ai" and client is not None:
            db_context = database_context(db)
            p, used = plan(client, question, metrics, selected, year_range, db_context,
                           years), "ai"
    else:
        if client is None:
            raise ValueError("The AI planner needs an OpenAI client.")
        db_context = database_context(db)
        p, used = plan(client, question, metrics, selected, year_range, db_context,
                       years), "ai"

    result = {"needs_filings": p.get("needs_filings", True), "data": None,
              "sql": None, "how": None, "error": None,
              "template": None, "params": None, "planner": used,
              "chart": _clean_chart(p.get("chart")),
              # metric substitutions, shown under the chart and passed to the answer
              "notes": [str(p["substitution"]).strip()]
              if _real_substitution(p.get("substitution")) else [],
              "years": None}
    if not p.get("needs_data"):
        return result

    if p.get("template") in TEMPLATES:
        template = p["template"]
        params = _clean_params(template, p.get("params"), selected, asked_range, metrics,
                               result["notes"])
        bound_metric = params.get("metric") or resolve_metric("Revenue", metrics) or "Revenue"
        bounds = year_bounds(db["host"], db["user"], db["password"], db["database"],
                             bound_metric, json.dumps(params["tickers"]))
        # "since 2022" / "to date": LATEST_YEAR -> last year with data for these companies
        to_latest = [k for k in ("year_from", "year_to", "year")
                     if params.get(k) == LATEST_YEAR]
        last_year = bounds[1] if bounds else min(year_range[1], date.today().year)
        for key in to_latest:
            params[key] = last_year
        asked = dict(params)
        params = clamp_years(params, bounds)
        df, sql = run_template(db["host"], db["user"], db["password"], db["database"],
                               template, json.dumps(params))
        note = f" (through the latest year with 10-K data, {last_year})" if to_latest else ""
        if params != asked:
            note += f" (years moved to those with 10-K data; asked for {asked})"
        if template == "gross_margin" and len(df):
            df = apply_gross_profit_supplement(df)
            if (df["method"] == SUPPLEMENT_METHOD).any():
                note += " (ICE gross profit from SEC Financial Statement Data Sets)"
                result["notes"].append(
                    "ICE reports no gross profit tag; its gross profit is revenues less "
                    "transaction-based expenses, from the SEC Financial Statement Data Sets.")
        if not result["chart"] and TEMPLATES[template].get("chart"):
            result["chart"] = dict(TEMPLATES[template]["chart"])
        if template == "margin_of":
            result["chart"]["title"] = f"{params['metric']} as % of revenue"
        result["years"] = (params.get("year_from", params.get("year")),
                           params.get("year_to", params.get("year")))
        result.update(data=df, sql=sql, template=template, params=params,
                      how=f"Template ({used}): {template} {params}{note}"
                          f"{_truncation_note(df)}")
        return result

    sql = clean_sql(p.get("sql") or "")
    for attempt in range(2):
        ok, reason = is_safe_sql(sql)
        if not ok:
            result["error"] = f"Generated SQL rejected: {reason}"
            return result
        try:
            df = _run(db, sql.strip().rstrip(";"))
            tickers = [t for t in df["ticker"].unique() if t in ALLOWED_TICKERS] \
                if "ticker" in df.columns else []
            df, chart, parts = add_investment_total(df, result["chart"])
            if parts:
                result["chart"] = chart
            first, last = _year_span(df)
            years_used = (first or asked_range[0],
                          last or min(asked_range[1], date.today().year))
            result["years"] = years_used
            result.update(data=df, sql=sql, template="generated",
                          params={"tickers": ordered_tickers(tickers) or selected,
                                  "year_from": years_used[0], "year_to": years_used[1]},
                          how="Generated SQL" + (" (repaired once)" if attempt else "")
                              + (f"; {INVESTMENT_TOTAL} = sum of {', '.join(parts)} "
                                 "as amounts spent" if parts else "")
                              + _truncation_note(df))
            return result
        except Exception as error:
            if attempt == 1:
                result.update(sql=sql, error=f"SQL failed: {str(error)[:200]}")
                return result
            repair = client.chat.completions.create(
                model=PLAN_MODEL, reasoning_effort="minimal",
                messages=[{"role": "system", "content":
                           "Fix this MySQL query. Return only the corrected SQL, "
                           "no explanation, no code fences. Never use v_metric_resolved.\n"
                           + (db_context or database_context(db))},
                          {"role": "user", "content":
                           f"Query:\n{sql}\n\nError:\n{error}"}])
            sql = repair.choices[0].message.content.strip().strip("`")
            sql = clean_sql(re.sub(r"^sql\s*", "", sql, flags=re.IGNORECASE))
    return result
