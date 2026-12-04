"""
ICE Peer Benchmarking — Streamlit app v8 (SCALED warehouse, schema sec_benchmark_test).

Two modes that talk to each other:
  Dashboard        Executive charts from fact_metric_annual (~100 companies, peer groups,
                   all-company medians, metric explorer).
  Boardroom Brief  Chat answers that combine
                     [Data]      numbers from RDS (sql_agent_v7.py picks a SQL template
                                 from the question), drawn by chat_charts_v3.py, and
                     [Source N]  SEC filing excerpts from Qdrant (qdrant_search.py).

Integration (both directions):
  chat -> dashboard  "Open ... in the Dashboard" under a chat chart sets the sidebar
                     companies and years to the query's (switching the peer group to
                     "All companies" when the current group doesn't offer them).
  dashboard -> chat  "Ask Boardroom Brief why" under every Dashboard chart (revenue growth,
                     gross margin, free cash flow, acquisitions vs. returns, metric explorer).

Run (from the repo root):  streamlit run app/ice_rds_app_v8.py     (setup steps in README.md)
Everything here only READS from the database. Needs fact_metric_annual filled (notebook
Cell 13 of pipeline/sec_extract_load_v3_scaled.ipynb).
Settings (DB_HOST, DB_NAME, DB_USER, DB_PASSWORD, OPENAI_API_KEY, QDRANT_URL,
QDRANT_API_KEY) come from .streamlit/secrets.toml or environment variables.

v8 (from v7): submission copy. The database host default is "localhost" instead of our
RDS endpoint (set DB_HOST in secrets.toml), and messages point at the repo's file names.
Boardroom Brief fixes (also v8):
  - Answers are shown with "$" escaped (show_answer). Streamlit's markdown read text between
    two dollar signs as a math formula, which garbled "$835.1 million ... $352.7 million".
  - [Data] goes to the model as a readable table (data_for_model): amounts in USD millions,
    rates in %, and a first line listing the companies it covers. The raw table (values like
    -3.1415e+09) led the model to say ICE's numbers were "not provided".
  - Stricter citation rules (CITATION_RULES): [Data] only for numbers from the table;
    reasons, strategy and "what they invest in" must cite a [Source N].
  - Answers come from ANSWER_MODEL = "gpt-5-mini" (was gpt-5-nano, which cited [Data] for
    everything on multi-part questions). Set it back to "gpt-5-nano" for speed.

v7 (from v6): the Dashboard's four tabs are Bo's executive charts (were project_overview.py,
now in this file): Revenue growth, Gross profit margin, Free cash flow, Acquisitions vs.
shareholder returns. Each compares the selected companies with the median of all companies,
so the Dashboard runs ONE cached query for all tickers (OVERVIEW_METRICS, chosen years) and
filters in pandas. ICE's gross profit comes from sql_agent.GROSS_PROFIT_SUPPLEMENT (no CSV).
The summary row (companies, years, filings, documents) replaces the revenue cards. Every tab
has "Ask Boardroom Brief why", answered by the matching sql_agent_v7 template.

v6 (from v5): uses sql_agent_v6 (metric words matched to the real canonical names).
Nothing else in this file changed.

v5 (from v4): Dashboard replaced by the scaled one (ice_rds_app_v3_scaled.py: peer
groups, per-selection queries on fact_metric_annual, cash flow, metric explorer); the
old full load of fact_financials (2.5M rows; metric_name / sec_tag columns no longer
exist) is gone. Boardroom Brief uses sql_agent_v5 and chat_charts_v3. Companies,
peer groups and colours come from companies_v1. Years slider 2010-2026. Filing
search is capped at MAX_SEARCH_TICKERS companies and says which had no excerpts.
"""
import os

import altair as alt
import mysql.connector
import pandas as pd
import streamlit as st
from openai import APIError, OpenAI

import chat_charts_v3 as chat_charts   # SQL result -> Altair chart of any type (no AI)
import focus_search_v1 as focus_search  # big moves in the SQL result -> targeted searches
import sql_agent_v7 as sql_agent       # question -> SQL template + chart type -> RDS
from companies_v1 import (ALL_COMPANIES, ALL_TICKERS, COMPANY_ORDER, PEER_GROUPS,
                          group_for, group_options, ordered_tickers, ticker_color)
from qdrant_search import (COLLECTION_FIXED, COLLECTION_SECTION,   # Bo's helper
                           get_client, get_model, search, tickers_with_filings)

YEAR_BOUNDS = (2010, 2026)          # range of the sidebar year slider
DEFAULT_YEARS = (2022, 2026)        # starting selection
DEFAULT_GROUP = "ICE and original trading peers"
MAX_SEARCH_TICKERS = 6              # filing search runs once per company; keep it quick
QDRANT_COLLECTION = COLLECTION_FIXED   # chunking strategy used by Boardroom Brief
SHOW_COLLECTION_PICKER = False         # True shows the "Chunking strategy" selector (testing)
SYNC_SIDEBAR_YEARS = True   # a question naming years ("since 2020") moves the sidebar there
ANSWER_MODEL = "gpt-5-mini"         # writes the Boardroom Brief answer ("gpt-5-nano" = faster)
MAX_DATA_ROWS = 80                  # rows of [Data] the answer model sees

# Metrics the four executive charts need (queried for ALL companies, for the medians).
OVERVIEW_METRICS = ("Revenue", "Cost of Revenue", "Gross Profit", "Operating Cash Flow",
                    "Capex - PP&E", "Capex - Capitalized Software",
                    "Acquisition Spending Net of Cash Acquired",
                    "Common Stock Repurchases", "Dividends Paid")
# Numbers from the document pipeline for the summary row (update when the pipeline changes).
SEC_FILINGS_READ = 233
MONGO_DOCUMENTS = 307
QDRANT_CHUNKS = None   # fill in the number of chunks in Qdrant to show it instead
YEAR_END_ANCHORS = ("Revenue", "Net Income Attributable to Parent")
MAX_ROWS = 50_000
MAX_SECONDS = 30
ANNUAL_FORMS = ["10-K", "10-K/A"]

ANNUAL_COLUMNS = """fact_id, ticker, company_name, canonical_name, tier, unit,
    period_start, period_end, fact_value, source_tag, priority,
    accession_number, form, filing_date"""

DEFINITIONS_QUERY = """
SELECT cm.canonical_name, b.priority, m.sec_tag, m.sec_label, m.description, m.is_deprecated
FROM bridge_metric_tag b
JOIN dim_canonical_metric cm ON cm.canonical_id = b.canonical_id
JOIN dim_metric m ON m.metric_id = b.metric_id
WHERE b.role = 'primary'
ORDER BY cm.canonical_name, b.priority
"""


def build_annual_query(tickers, metrics, year_from, year_to):
    """(sql, params) for the chosen companies, metrics and years (one extra year
    before year_from so year-over-year growth has a base year)."""
    metrics = tuple(sorted(set(metrics) | set(YEAR_END_ANCHORS)))
    params = {"start": f"{int(year_from) - 1}-01-01", "end": f"{int(year_to)}-12-31"}
    params.update({f"t{i}": t for i, t in enumerate(tickers)})
    params.update({f"m{i}": m for i, m in enumerate(metrics)})
    ticker_marks = ", ".join(f"%(t{i})s" for i in range(len(tickers)))
    metric_marks = ", ".join(f"%(m{i})s" for i in range(len(metrics)))
    sql = f"""
SELECT /*+ MAX_EXECUTION_TIME({MAX_SECONDS * 1000}) */ {ANNUAL_COLUMNS}
FROM fact_metric_annual
WHERE ticker IN ({ticker_marks})
  AND canonical_name IN ({metric_marks})
  AND period_end >= %(start)s AND period_end <= %(end)s
ORDER BY ticker, canonical_name, period_end
LIMIT {MAX_ROWS}"""
    return sql, params


# ---------------------------------------------------------------------------
# Settings and database access
# ---------------------------------------------------------------------------
def get_setting(name, default=""):
    """Read from .streamlit/secrets.toml first, then environment variables."""
    try:
        return st.secrets[name]
    except Exception:
        return os.getenv(name, default)


for key in ["QDRANT_URL", "QDRANT_API_KEY"]:
    if not os.getenv(key) and get_setting(key):
        os.environ[key] = get_setting(key)


@st.cache_resource
def cached_client():
    return get_client()


@st.cache_resource
def cached_model():
    return get_model()


@st.cache_data(ttl=3600, show_spinner=False)
def loaded_tickers(collection, tickers):
    """Which of these tickers have any filing chunks in the Qdrant collection (cached)."""
    return tickers_with_filings(cached_client(), collection, list(tickers))


def fetch_rows(query, host, port, user, password, database, params=None):
    connection = mysql.connector.connect(host=host, port=int(port), user=user,
                                         password=password, database=database,
                                         connection_timeout=5)
    try:
        cursor = connection.cursor(buffered=True)
        cursor.execute(query, params or {})
        rows = cursor.fetchall()
        columns = cursor.column_names
        cursor.close()
    finally:
        connection.close()
    return pd.DataFrame(rows, columns=columns)


@st.cache_data(ttl=3600, show_spinner=False)
def load_annual(host, port, user, password, database, tickers, metrics, year_from, year_to):
    sql, params = build_annual_query(tickers, metrics, year_from, year_to)
    df = fetch_rows(sql, host, port, user, password, database, params)
    if len(df) >= MAX_ROWS:
        raise ValueError(f"Query hit the {MAX_ROWS:,}-row cap; narrow the companies or years.")
    for col in ["period_start", "period_end", "filing_date"]:
        df[col] = pd.to_datetime(df[col])
    df["fact_value"] = pd.to_numeric(df["fact_value"])
    return df


@st.cache_data(ttl=3600, show_spinner=False)
def load_metric_list(host, port, user, password, database):
    return fetch_rows("""
        SELECT cm.canonical_name, cm.tier
        FROM dim_canonical_metric cm
        WHERE EXISTS (SELECT 1 FROM fact_metric_annual a
                      WHERE a.canonical_name = cm.canonical_name)
        ORDER BY cm.tier, cm.canonical_name""", host, port, user, password, database)


@st.cache_data(ttl=3600, show_spinner=False)
def load_metric_companies(host, port, user, password, database, metric):
    return fetch_rows("""
        SELECT DISTINCT ticker, company_name
        FROM fact_metric_annual
        WHERE canonical_name = %(metric)s
        ORDER BY ticker""", host, port, user, password, database, {"metric": metric})


def table_has_rows(host, port, user, password, database):
    return len(fetch_rows("SELECT 1 FROM fact_metric_annual LIMIT 1",
                          host, port, user, password, database)) > 0


@st.cache_data(ttl=3600, show_spinner=False)
def load_definitions(host, port, user, password, database):
    return fetch_rows(DEFINITIONS_QUERY, host, port, user, password, database)


# ---------------------------------------------------------------------------
# Data prep (from ice_rds_app_v3_scaled.py)
# ---------------------------------------------------------------------------
def prepare_annual(financials):
    """One annual value per company, metric, unit and calendar year of period end.
    Full-year flows come from 10-K filings; balances are kept on a fiscal year end
    or when they come from a 10-K."""
    df = financials.copy()
    period_days = (df["period_end"] - df["period_start"]).dt.days
    is_duration = period_days.between(350, 380)
    is_instant = df["period_start"].isna()
    is_annual_form = df["form"].isin(ANNUAL_FORMS)

    fiscal_year_ends = set(zip(df.loc[is_duration & is_annual_form, "ticker"],
                               df.loc[is_duration & is_annual_form, "period_end"]))
    on_year_end = pd.Series([pair in fiscal_year_ends
                             for pair in zip(df["ticker"], df["period_end"])], index=df.index)

    keep = (is_duration & is_annual_form) | (is_instant & (on_year_end | is_annual_form))
    annual = df.loc[keep].copy()
    annual["period_end_year"] = annual["period_end"].dt.year

    key = ["ticker", "canonical_name", "unit", "period_end_year"]
    before = len(annual)
    annual = (annual.sort_values(["period_end", "filing_date", "fact_id"])
              .drop_duplicates(key, keep="last")
              .sort_values(["ticker", "canonical_name", "period_end"])
              .reset_index(drop=True))
    annual.attrs["collapsed_years"] = before - len(annual)
    return annual


# ---------------------------------------------------------------------------
# Charts (fixed colour per company from companies_v1)
# ---------------------------------------------------------------------------
def color_scale(tickers):
    order = ordered_tickers(tickers)
    return alt.Scale(domain=order, range=[ticker_color(t) for t in order])


def display_scale(unit, values):
    peak = values.abs().max()
    if unit == "USD":
        return (1e9, "USD billions", ",.2f") if peak >= 1e9 else (1e6, "USD millions", ",.1f")
    if unit == "USD/shares":
        return 1, "USD per share", ",.2f"
    if unit == "shares":
        return 1e6, "Shares (millions)", ",.1f"
    if unit == "pure":
        return 0.01, "Percent", ".1f"
    return 1, unit, ",.2f"


def make_explorer_line_chart(data, metric, axis_label, number_format):
    return (
        alt.Chart(data).mark_line(point=True).encode(
            x=alt.X("period_end_year:O", title="Year", axis=alt.Axis(labelAngle=0)),
            y=alt.Y("display_value:Q", title=f"{metric} ({axis_label})"),
            color=alt.Color("ticker:N", title="Company",
                            scale=color_scale(data["ticker"].unique())),
            order=alt.Order("period_end_year:O"),
            tooltip=[
                alt.Tooltip("ticker:N", title="Company"),
                alt.Tooltip("company_name:N", title="Name"),
                alt.Tooltip("period_end_year:O", title="Year"),
                alt.Tooltip("display_value:Q", title=axis_label, format=number_format),
                alt.Tooltip("source_tag:N", title="SEC tag used"),
                alt.Tooltip("filing_date:T", title="Source filing date", format="%Y-%m-%d"),
            ])
        .properties(title=f"{metric} by company", height=380))


def make_explorer_bar_chart(data, metric, axis_label, number_format):
    latest = data.loc[data.groupby("ticker")["period_end_year"].idxmax()]
    return (
        alt.Chart(latest).mark_bar().encode(
            x=alt.X("ticker:N", title=None, sort="-y", axis=alt.Axis(labelAngle=0)),
            y=alt.Y("display_value:Q", title=f"{metric} ({axis_label})"),
            color=alt.Color("ticker:N", legend=None,
                            scale=color_scale(latest["ticker"].unique())),
            tooltip=[
                alt.Tooltip("ticker:N", title="Company"),
                alt.Tooltip("company_name:N", title="Name"),
                alt.Tooltip("period_end_year:O", title="Latest year"),
                alt.Tooltip("display_value:Q", title=axis_label, format=number_format),
                alt.Tooltip("source_tag:N", title="SEC tag used"),
            ])
        .properties(title=f"{metric}: latest available year in range", height=380))


# ---------------------------------------------------------------------------
# Executive overview charts (Bo Yang; were project_overview.py). One chart per executive
# question, each comparing the selected companies with the median of every company in the
# warehouse:
#   Revenue growth (CEO, board) · Gross profit margin (CFO, COO) ·
#   Free cash flow margin (CFO, investor relations) ·
#   Acquisitions vs. shareholder returns (CEO, corporate development, board)
# ---------------------------------------------------------------------------
BENCH_MIN_COMPANIES = 5      # a year's median is only drawn when at least this many report


def company_colors(tickers):
    """(display order, Altair scale) with the same fixed colour per company as everywhere."""
    order = ordered_tickers(tickers)
    return order, color_scale(order)


def wide_table(annual, metrics):
    """One row per company-year, one column per metric (annual USD values)."""
    df = annual[annual["canonical_name"].isin(metrics) & annual["unit"].eq("USD")]
    t = df.pivot_table(index=["ticker", "period_end_year"], columns="canonical_name",
                       values="fact_value", aggfunc="first").reset_index()
    t.columns.name = None
    for m in metrics:
        if m not in t:
            t[m] = pd.NA
        t[m] = pd.to_numeric(t[m], errors="coerce")
    return t


def benchmark(table, column, min_companies=BENCH_MIN_COMPANIES):
    """Median and middle 50% of every company in the warehouse, per year."""
    d = table.dropna(subset=[column])
    b = d.groupby("period_end_year")[column].agg(
        median="median", p25=lambda s: s.quantile(0.25), p75=lambda s: s.quantile(0.75),
        companies="count").reset_index()
    return b[b["companies"] >= min_companies]


def finish(chart, title, subtitle, height=360):
    return (
        chart.properties(height=height, title=alt.TitleParams(
            text=title, subtitle=subtitle, anchor="start", fontSize=18,
            subtitleFontSize=12, subtitleColor="#6B7280", offset=14))
        .configure_view(stroke=None)
        .configure_axis(domain=False, ticks=False, labelFontSize=12, titleFontSize=12,
                        titlePadding=12, gridColor="#E5E7EB")
        .configure_axisX(grid=False)
    )


def line_vs_benchmark(data, bench, column, y_title, title, subtitle, tooltip_extra):
    """Lines for the selected companies + a grey dashed median line of all companies."""
    order, scale = company_colors(set(data["ticker"]))
    pick = alt.selection_point(fields=["ticker"], bind="legend")
    x = alt.X("period_end_year:O", title=None, axis=alt.Axis(labelAngle=0))

    median = alt.Chart(bench).mark_line(color="#6B7280", strokeDash=[6, 4], strokeWidth=2).encode(
        x=x, y=alt.Y("median:Q", title=y_title, axis=alt.Axis(format=".0%")),
        tooltip=[alt.Tooltip("period_end_year:O", title="Year"),
                 alt.Tooltip("median:Q", title="Median of all companies", format=".1%"),
                 alt.Tooltip("companies:Q", title="Companies in median")])
    lines = alt.Chart(data).mark_line(point=alt.OverlayMarkDef(size=80), strokeWidth=3).encode(
        x=x, y=alt.Y(f"{column}:Q", axis=alt.Axis(format=".0%")),
        color=alt.Color("ticker:N", title=None, sort=order, scale=scale,
                        legend=alt.Legend(orient="top", direction="horizontal", labelFontSize=13)),
        opacity=alt.condition(pick, alt.value(1), alt.value(0.15)),
        tooltip=[alt.Tooltip("ticker:N", title="Company"),
                 alt.Tooltip("period_end_year:O", title="Year"),
                 alt.Tooltip(f"{column}:Q", title=y_title, format=".1%")] + tooltip_extra,
    ).add_params(pick)
    zero = alt.Chart(pd.DataFrame({"z": [0]})).mark_rule(color="#D1D5DB").encode(y="z:Q")
    return finish(alt.layer(zero, median, lines), title, subtitle, height=420)


def headline(data, column, year, what, higher_is="highest"):
    """One sentence for the top of a chart, e.g. 'In 2025, CBOE had the highest ...'."""
    d = data[data["period_end_year"].eq(year)].dropna(subset=[column])
    if d.empty:
        return ""
    best = d.loc[d[column].idxmax()]
    return f"In {year}, **{best['ticker']}** had the {higher_is} {what} ({best[column]:.1%})."


def build_growth(annual):
    t = wide_table(annual, ["Revenue"]).dropna(subset=["Revenue"])
    t = t[t["Revenue"] > 0].sort_values(["ticker", "period_end_year"])
    t["prev_year"] = t.groupby("ticker")["period_end_year"].shift(1)
    t["prev_revenue"] = t.groupby("ticker")["Revenue"].shift(1)
    t = t[t["period_end_year"] == t["prev_year"] + 1].copy()
    t["growth"] = t["Revenue"] / t["prev_revenue"] - 1
    t["revenue_b"] = t["Revenue"] / 1e9
    t["prev_revenue_b"] = t["prev_revenue"] / 1e9
    return t


def build_gross_margin(annual):
    """Gross profit, best source first: revenue - cost of revenue; ICE's supplement
    (sql_agent.GROSS_PROFIT_SUPPLEMENT, its custom tag); reported gross profit."""
    t = wide_table(annual, ["Revenue", "Cost of Revenue", "Gross Profit"])
    t = t.dropna(subset=["Revenue"])
    t = t[t["Revenue"] > 0].copy()
    supplement = pd.Series([sql_agent.GROSS_PROFIT_SUPPLEMENT.get((tk, int(y)))
                            for tk, y in zip(t["ticker"], t["period_end_year"])],
                           index=t.index, dtype="float64")
    from_cost = t["Revenue"] - t["Cost of Revenue"].abs()
    t["gross_profit"] = from_cost.fillna(supplement).fillna(t["Gross Profit"])
    t["method"] = None
    t.loc[t["Gross Profit"].notna(), "method"] = "Reported gross profit"
    t.loc[supplement.notna(), "method"] = sql_agent.SUPPLEMENT_METHOD
    t.loc[from_cost.notna(), "method"] = "Revenue − cost of revenue"
    t = t.dropna(subset=["gross_profit"]).copy()
    t["gross_margin"] = t["gross_profit"] / t["Revenue"]
    t["revenue_b"] = t["Revenue"] / 1e9
    t["gross_profit_b"] = t["gross_profit"] / 1e9
    return t


def build_fcf(annual):
    t = wide_table(annual, ["Revenue", "Operating Cash Flow", "Capex - PP&E",
                            "Capex - Capitalized Software"])
    t = t.dropna(subset=["Revenue", "Operating Cash Flow"])
    t = t[t["Revenue"] > 0].copy()
    t["capex"] = (t["Capex - PP&E"].abs().fillna(0)
                  + t["Capex - Capitalized Software"].abs().fillna(0))
    t["fcf"] = t["Operating Cash Flow"] - t["capex"]
    t["fcf_margin"] = t["fcf"] / t["Revenue"]
    t["ocf_b"] = t["Operating Cash Flow"] / 1e9
    t["capex_b"] = t["capex"] / 1e9
    t["fcf_b"] = t["fcf"] / 1e9
    return t


def fcf_ranking_chart(data, median_value, year):
    _, scale = company_colors(set(data["ticker"]))
    data = data.sort_values("fcf_margin", ascending=False)
    base = alt.Chart(data).encode(
        y=alt.Y("ticker:N", sort=data["ticker"].tolist(), title=None,
                scale=alt.Scale(paddingInner=0.45, paddingOuter=0.25),
                axis=alt.Axis(labelFontSize=14)),
        x=alt.X("fcf_margin:Q", title="Free cash flow ÷ revenue", axis=alt.Axis(format=".0%")))
    bars = base.mark_bar(cornerRadiusEnd=3).encode(
        color=alt.Color("ticker:N", scale=scale, legend=None),
        tooltip=[alt.Tooltip("ticker:N", title="Company"),
                 alt.Tooltip("period_end_year:O", title="Year"),
                 alt.Tooltip("fcf_margin:Q", title="FCF margin", format=".1%"),
                 alt.Tooltip("ocf_b:Q", title="Operating cash flow ($B)", format=",.2f"),
                 alt.Tooltip("capex_b:Q", title="Capex incl. software ($B)", format=",.2f"),
                 alt.Tooltip("fcf_b:Q", title="Free cash flow ($B)", format=",.2f")])
    labels = base.mark_text(align="left", dx=6, fontSize=13, fontWeight="bold",
                            color="#334155").encode(text=alt.Text("fcf_margin:Q", format=".0%"))
    layers = [bars, labels]
    if median_value is not None:
        rule = pd.DataFrame({"m": [median_value],
                             "label": [f"All-company median {median_value:.0%}"]})
        layers += [
            alt.Chart(rule).mark_rule(color="#6B7280", strokeDash=[6, 4], strokeWidth=2)
            .encode(x="m:Q"),
            alt.Chart(rule).mark_text(align="left", dx=4, dy=-8, color="#6B7280", fontSize=11)
            .encode(x="m:Q", y=alt.value(0), text="label:N"),
        ]
    return finish(alt.layer(*layers), "Who turns revenue into the most cash?",
                  f"Free cash flow margin, latest year up to {year} • "
                  "Free cash flow = operating cash flow − capital spending",
                  height=max(240, 90 * len(data)))


def build_cash_use(annual):
    t = wide_table(annual, ["Acquisition Spending Net of Cash Acquired",
                            "Common Stock Repurchases", "Dividends Paid"])
    t["Acquisitions"] = t["Acquisition Spending Net of Cash Acquired"].abs().fillna(0) / 1e9
    t["Buybacks + dividends"] = (t["Common Stock Repurchases"].abs().fillna(0)
                                 + t["Dividends Paid"].abs().fillna(0)) / 1e9
    return t.melt(id_vars=["ticker", "period_end_year"],
                  value_vars=["Acquisitions", "Buybacks + dividends"],
                  var_name="use", value_name="billions")


def cash_use_chart(data, order):
    uses = ["Acquisitions", "Buybacks + dividends"]
    chart = alt.Chart(data).mark_bar(cornerRadiusEnd=2).encode(
        x=alt.X("period_end_year:O", title=None, axis=alt.Axis(labelAngle=0)),
        xOffset=alt.XOffset("use:N", sort=uses),
        y=alt.Y("billions:Q", title="USD billions"),
        color=alt.Color("use:N", title=None, sort=uses,
                        scale=alt.Scale(domain=uses, range=["#F97316", "#22C55E"]),
                        legend=alt.Legend(orient="top", direction="horizontal", labelFontSize=12)),
        tooltip=[alt.Tooltip("ticker:N", title="Company"),
                 alt.Tooltip("period_end_year:O", title="Year"),
                 alt.Tooltip("use:N", title="Spent on"),
                 alt.Tooltip("billions:Q", title="USD billions", format=",.2f")],
    ).properties(width=260, height=170).facet(
        facet=alt.Facet("ticker:N", sort=order, title=None,
                        header=alt.Header(labelFontSize=14, labelFontWeight="bold")),
        columns=2,
    ).resolve_scale(y="independent")
    return (chart.properties(title=alt.TitleParams(
                text="Are companies buying growth or returning cash?",
                subtitle="Cash spent on acquisitions vs. returned through buybacks and dividends "
                         "• Each company has its own scale",
                anchor="start", fontSize=18, subtitleFontSize=12, subtitleColor="#6B7280",
                offset=14))
            .configure_view(stroke=None)
            .configure_axis(domain=False, ticks=False, labelFontSize=11, gridColor="#E5E7EB")
            .configure_axisX(grid=False))


def view_years(annual, year_range):
    first, last = year_range
    return first, min(last, int(annual["period_end_year"].max()))


def select(df, selected, first, last):
    return df[df["ticker"].isin(selected) & df["period_end_year"].between(first, last)]


def bench_years(bench, view):
    # only the years where the selected companies have data (no line running past them)
    return bench[bench["period_end_year"].between(view["period_end_year"].min(),
                                                  view["period_end_year"].max())]


def ask_texts(selected, first, last):
    """(companies, years) text for the 'Ask Boardroom Brief why' questions. Tickers are in
    capitals so the keyword planner reads them back (also C, MA, ...)."""
    return ", ".join(ordered_tickers(selected)), f"from {first} to {last}"


def render_summary(annual, year_range):
    first, last = view_years(annual, year_range)
    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Companies compared", f"{annual['ticker'].nunique():,}")
    k2.metric("Years shown", f"{first}–{last}")
    k3.metric("SEC filings read", f"{SEC_FILINGS_READ:,}")
    k4.metric("Searchable documents",
              f"{QDRANT_CHUNKS:,} chunks" if QDRANT_CHUNKS else f"{MONGO_DOCUMENTS:,}")


def render_growth_tab(annual, selected, year_range):
    first, last = view_years(annual, year_range)
    growth = build_growth(annual)
    view = select(growth, selected, first, last)
    if view.empty:
        st.info("Not enough consecutive years of revenue for this selection.")
        return
    st.markdown(headline(view, "growth", view["period_end_year"].max(), "revenue growth"))
    st.altair_chart(line_vs_benchmark(
        view, bench_years(benchmark(growth, "growth"), view),
        "growth", "Revenue growth vs. prior year", "Revenue growth",
        "Year-over-year change in reported revenue • Grey dashed line = median of all companies",
        [alt.Tooltip("revenue_b:Q", title="Revenue ($B)", format=",.2f"),
         alt.Tooltip("prev_revenue_b:Q", title="Prior-year revenue ($B)", format=",.2f")]),
        use_container_width=True)
    st.caption("Click a company in the legend to highlight it. Reported growth includes "
               "acquisitions.")
    companies, years = ask_texts(selected, first, last)
    ask_button("revenue growth", f"Which of {companies} grew revenue fastest {years}, "
                                 "and why?", key="ask_growth")
    with st.expander("Show data"):
        st.dataframe(view[["ticker", "period_end_year", "prev_revenue_b", "revenue_b", "growth"]],
                     use_container_width=True, hide_index=True)


def render_gross_margin_tab(annual, selected, year_range):
    first, last = view_years(annual, year_range)
    gross = build_gross_margin(annual)
    view = select(gross, selected, first, last)
    if view.empty:
        st.info("No gross profit data for this selection.")
        return
    st.markdown(headline(view, "gross_margin", view["period_end_year"].max(),
                         "gross profit margin"))
    st.altair_chart(line_vs_benchmark(
        view, bench_years(benchmark(gross, "gross_margin"), view),
        "gross_margin", "Gross profit ÷ revenue", "Gross profit margin",
        "Calculated: (revenue − direct cost of revenue) ÷ revenue • "
        "Grey dashed line = median of all companies",
        [alt.Tooltip("revenue_b:Q", title="Revenue ($B)", format=",.2f"),
         alt.Tooltip("gross_profit_b:Q", title="Gross profit ($B)", format=",.2f"),
         alt.Tooltip("method:N", title="How calculated")]),
        use_container_width=True)
    missing = [t for t in selected if t not in set(view["ticker"])]
    if missing:
        st.caption("No cost of revenue reported, so no gross margin for: " + ", ".join(missing)
                   + ". (CME, for example, has no direct cost-of-revenue line in its income "
                   "statement.)")
    if "ICE" in set(view["ticker"]):
        st.caption("ICE: revenues less transaction-based expenses, from the SEC Financial "
                   "Statement Data Sets (ICE files it under its own XBRL tag).")
    companies, years = ask_texts(selected, first, last)
    ask_button("gross margin", f"How do gross margins compare for {companies} {years}, "
                               "and what explains the differences?", key="ask_gross")
    with st.expander("Show data"):
        st.dataframe(view[["ticker", "period_end_year", "revenue_b", "gross_profit_b",
                           "gross_margin", "method"]],
                     use_container_width=True, hide_index=True)


def render_fcf_tab(annual, selected, year_range):
    first, last = view_years(annual, year_range)
    fcf = build_fcf(annual)
    view = select(fcf, selected, first, last)
    if view.empty:
        st.info("No operating cash flow data for this selection.")
        return
    latest = view.sort_values("period_end_year").groupby("ticker").tail(1)
    year = int(latest["period_end_year"].max())
    st.markdown(headline(latest.assign(period_end_year=year), "fcf_margin", year,
                         "free cash flow margin"))
    all_year = fcf[fcf["period_end_year"].eq(year)]["fcf_margin"]
    median_value = all_year.median() if len(all_year) >= BENCH_MIN_COMPANIES else None
    st.altair_chart(fcf_ranking_chart(latest, median_value, year), use_container_width=True)
    st.caption("Hover a bar for operating cash flow, capital spending and free cash flow in $B.")
    companies, years = ask_texts(selected, first, last)
    ask_button("free cash flow", f"How does free cash flow margin compare for {companies} "
                                 f"{years}, and what drives the differences?", key="ask_fcf")
    with st.expander("Show data"):
        st.dataframe(view[["ticker", "period_end_year", "ocf_b", "capex_b", "fcf_b",
                           "fcf_margin"]], use_container_width=True, hide_index=True)


def render_cash_use_tab(annual, selected, year_range):
    first, last = view_years(annual, year_range)
    cash = select(build_cash_use(annual), selected, first, last)
    if cash.empty or cash["billions"].sum() == 0:
        st.info("No acquisition, buyback or dividend data for this selection.")
        return
    order, _ = company_colors(set(cash["ticker"]))
    st.altair_chart(cash_use_chart(cash, order))
    st.caption("A big orange bar is a large acquisition year. Ask Boardroom Brief why, "
               "e.g. “Why did ICE acquire Black Knight?”")
    companies, years = ask_texts(selected, first, last)
    ask_button("acquisitions vs. returns",
               f"How much did {companies} spend on acquisitions versus buybacks and dividends "
               f"{years}, and why?", key="ask_cash_use")
    with st.expander("Show data"):
        st.dataframe(cash.pivot_table(index=["ticker", "period_end_year"], columns="use",
                                      values="billions").reset_index(),
                     use_container_width=True, hide_index=True)


# ---------------------------------------------------------------------------
# Integration: buttons that move between the two modes
# (on_click callbacks run before the next rerun, so they may set widget values)
# ---------------------------------------------------------------------------
def open_in_dashboard(tickers, years):
    """Chat -> Dashboard: show the companies and years the SQL query used."""
    tickers = [t for t in tickers if t in ALL_TICKERS]
    st.session_state["sidebar_group"] = group_for(
        tickers, st.session_state.get("sidebar_group", DEFAULT_GROUP))
    st.session_state["sidebar_companies"] = tickers
    st.session_state["sidebar_years"] = tuple(years)
    st.session_state["mode"] = "Dashboard"


def reset_companies_for_group():
    """Peer group changed: select that group's default companies."""
    _, defaults = group_options(st.session_state["sidebar_group"])
    st.session_state["sidebar_companies"] = defaults


def ask_in_brief(question):
    """Dashboard -> Chat: send a question about the chart on screen."""
    st.session_state["pending_question"] = question
    st.session_state["mode"] = "Boardroom Brief"


def ask_button(label_topic, question, key):
    st.button(f"Ask Boardroom Brief why ({label_topic})", key=key,
              on_click=ask_in_brief, args=(question,))


# ---------------------------------------------------------------------------
# Metric explorer
# ---------------------------------------------------------------------------
def render_metric_explorer(db_args, definitions, selected, year_range):
    st.subheader("Metric explorer")
    st.caption("Pick any metric and any companies. Defaults to the companies chosen "
               "in the sidebar. Annual values only; one SEC tag is used per "
               "company-year (see 'SEC tag used').")

    metric_names = load_metric_list(*db_args)["canonical_name"].tolist()
    if not metric_names:
        st.info("No annual metrics are loaded yet.")
        return

    col1, col2 = st.columns([1, 2])
    metric = col1.selectbox(
        "Metric", metric_names,
        index=metric_names.index("Revenue") if "Revenue" in metric_names else 0,
        help="Ordered by importance: tier 1 (front page) metrics first.")

    companies = load_metric_companies(*db_args, metric)
    names = dict(zip(companies["ticker"], companies["company_name"]))
    available = ordered_tickers(companies["ticker"])
    default = [t for t in selected if t in available] or available[:4]
    chosen = col2.multiselect("Companies", available, default=default,
                              format_func=lambda t: f"{t} · {str(names.get(t, ''))[:40]}")

    view = st.radio("View", ["Trend over time", "Latest year comparison"], horizontal=True)
    if not chosen:
        st.info("Pick at least one company.")
        return

    raw = load_annual(*db_args, tuple(sorted(chosen)), (metric,), year_range[0], year_range[1])
    for_metric = prepare_annual(raw)
    for_metric = for_metric[for_metric["canonical_name"].eq(metric)]
    data = for_metric[for_metric["period_end_year"].between(*year_range)].copy()
    if data.empty:
        st.info("No annual values for this metric, these companies and these years.")
        return

    unit = data["unit"].value_counts().idxmax()
    if data["unit"].nunique() > 1:
        st.caption(f"Showing values reported in {unit}; other units were left out.")
        data = data[data["unit"].eq(unit)].copy()

    divisor, axis_label, number_format = display_scale(unit, data["fact_value"])
    data["display_value"] = data["fact_value"] / divisor

    if view == "Trend over time":
        st.altair_chart(make_explorer_line_chart(data, metric, axis_label, number_format),
                        use_container_width=True)
    else:
        st.altair_chart(make_explorer_bar_chart(data, metric, axis_label, number_format),
                        use_container_width=True)

    missing = [t for t in chosen if t not in set(data["ticker"])]
    if missing:
        st.caption("No values in this year range for: " + ", ".join(missing))

    # The metric's exact canonical name is in the question, so the keyword planner finds it.
    ask_button(metric.lower(),
               f"How has {metric} changed for {', '.join(ordered_tickers(chosen))} "
               f"from {year_range[0]} to {year_range[1]}, and what explains the differences?",
               key="ask_explorer")

    with st.expander("Show data"):
        st.dataframe(data[["ticker", "company_name", "period_end_year", "period_end",
                           "fact_value", "unit", "source_tag", "accession_number",
                           "form", "filing_date"]], use_container_width=True)

    with st.expander("What does this metric include?"):
        st.write("Companies report the same idea under different SEC tags. Tags are tried "
                 "in priority order (1 first); alternatives are never added together.")
        tags = definitions[definitions["canonical_name"].eq(metric)]
        if tags.empty:
            st.write("No definitions found for this metric.")
        else:
            st.dataframe(tags[["priority", "sec_tag", "sec_label", "description",
                               "is_deprecated"]], use_container_width=True, hide_index=True)


# ---------------------------------------------------------------------------
# Boardroom Brief (RDS numbers + Qdrant filing excerpts + OpenAI answer)
# ---------------------------------------------------------------------------
PLANNER_LABELS = dict(sql_agent.PLANNERS, off="Off (filings only)")


def render_data_result(result, key):
    """Chart, data table and SQL for one Boardroom Brief answer."""
    if result.get("error"):
        st.caption(f"Numbers step: {result['error']}")
    for note in result.get("notes") or []:
        st.info(note, icon="ℹ️")
    df = result.get("data")
    if df is None:
        return
    if len(df) == 0:
        st.caption("The SQL query ran but found no annual 10-K values for these "
                   "companies and years.")
    else:
        types = list(chat_charts.CHART_TYPES)
        planned = chat_charts.planned_type(result)
        chart_type = st.selectbox(
            "Chart type", types, index=types.index(planned) if planned in types else 0,
            format_func=chat_charts.CHART_TYPES.get, key=f"chart_type_{key}")
        chart, spec = chat_charts.build_chart(result, chart_type)
        if chart is not None:
            st.altair_chart(chart, use_container_width=True)
        else:
            st.dataframe(df, use_container_width=True, hide_index=True)
        for note in (spec or {}).get("notes", []):
            st.caption(note)

        tickers, years = chat_charts.dashboard_filters(result, YEAR_BOUNDS)
        tickers = [t for t in tickers if t in ALL_TICKERS]
        if tickers:
            label = ", ".join(tickers) if len(tickers) <= 6 else f"{len(tickers)} companies"
            st.button(f"Open {label} · {years[0]}–{years[1]} in the Dashboard",
                      key=f"open_dash_{key}", on_click=open_in_dashboard,
                      args=(tickers, years))

    with st.expander("Data and SQL"):
        if result.get("how"):
            st.caption(result["how"])
        if result.get("chart"):
            st.caption(f"Chart requested by the planner: {result['chart']}")
        if len(df):
            st.dataframe(df, use_container_width=True, hide_index=True)
        if result.get("sql"):
            st.code(result["sql"].strip(), language="sql")


def render_filing_coverage(collection, selected):
    """Before any question: which companies have filings to cite, out of all of them."""
    try:
        loaded = loaded_tickers(collection, tuple(ALL_TICKERS))
    except Exception:
        st.caption("Couldn't check which companies have filings loaded (Qdrant).")
        return
    missing = [t for t in ordered_tickers(selected) if t not in loaded]
    text = (f"Filings loaded for {len(loaded)} of {len(ALL_TICKERS)} companies: "
            f"{', '.join(ordered_tickers(loaded))}. Every company has numbers [Data]; "
            "only these can have cited reasons.")
    if missing:
        text += f" In your sidebar selection, no filings yet for: {', '.join(missing)}."
    st.caption(text)


def render_filing_gaps(not_loaded):
    if not_loaded:
        st.info("No SEC filings loaded yet for " + ", ".join(not_loaded) + ". Their numbers "
                "come from the warehouse [Data]; reasons and strategy can't be cited for them.",
                icon="📄")


def render_sources(hits, notes=None):
    if not hits and not notes:
        return
    with st.expander("Sources"):
        for note in notes or []:
            st.caption(note)
        for i, h in enumerate(hits or []):
            found_for = f" · Found for: {h['found_for']}" if h.get("found_for") else ""
            st.markdown(f"**[Source {i + 1}]** {h.get('header', '')}  \n"
                        f"Similarity: {h['score']:.3f}{found_for} · "
                        f"[SEC filing]({h.get('sec_url', '')})")


def show_answer(text):
    """st.markdown treats text between two '$' as a LaTeX formula ("$835.1 million ...
    $352.7 million" lost its spaces and turned '-' into a minus sign). Escape them."""
    st.markdown((text or "").replace("$", r"\$"))


ID_COLUMNS = {"ticker", "company_name", "metric_name", "unit", "method", "fiscal_year",
              "year", "rank_in_year", "prev_year"}


def data_for_model(df, max_rows=MAX_DATA_ROWS):
    """The SQL result as the answer model reads it: amounts in USD millions (columns renamed
    *_usd_millions), rates in percent (*_pct), and a first line listing the companies in the
    table, so the model doesn't misread values like -3.1415e+09 or claim a company is
    missing."""
    df = chat_charts.to_numbers(df).copy()
    units = set(df["unit"].dropna()) if "unit" in df.columns else set()
    rename = {}
    for col in df.columns:
        if col in ID_COLUMNS or not pd.api.types.is_numeric_dtype(df[col]):
            continue
        fmt = chat_charts.value_format(df, col)
        if fmt == "money":
            df[col] = (df[col] / 1e6).round(1)
            rename[col] = f"{col}_millions_of_shares" if units == {"shares"} \
                else f"{col}_usd_millions"
        elif fmt == "percent":
            df[col] = (df[col] * 100).round(1)
            rename[col] = f"{col}_pct"
        else:
            df[col] = df[col].round(4)
    df = df.rename(columns=rename)
    lines = []
    if "ticker" in df.columns:
        lines.append("Companies in [Data]: " + ", ".join(ordered_tickers(df["ticker"].unique())))
    if "fiscal_year" in df.columns and df["fiscal_year"].notna().any():
        lines.append(f"Years in [Data]: {int(df['fiscal_year'].min())}-"
                     f"{int(df['fiscal_year'].max())}")
    if len(df) > max_rows:
        lines.append(f"(first {max_rows} of {len(df)} rows)")
    lines.append(df.head(max_rows).to_string(index=False))
    return "\n".join(lines)


CITATION_RULES = (
    "Citation rules: cite [Data] only for numbers taken from the [Data] table. Every "
    "statement about what a company invests in, why something happened, or its strategy "
    "must cite the [Source N] it comes from. If no excerpt covers a company, say the "
    "provided filings don't say; never cite [Data] for it. If a company is listed under "
    "'Companies in [Data]', its numbers ARE available: never say they are missing. "
    "Amounts in [Data] are in USD millions where the column name says so. "
    "If filings are not loaded for a company, say its filings aren't loaded "
    "yet (not that the filings don't say), and in 'Why:' add one bullet naming them; "
    "never leave them out silently. "
    "Each [Source N] header gives the excerpt's fiscal year (e.g. FY2024) and filing "
    "date. Only connect a reason to a figure if the excerpt's date matches that year. "
    "An announced or pending deal explains no cash flow before the year it closes; "
    "if no excerpt matches a figure's year, give the figure without a reason. "
    "Excerpts marked 'retrieved to explain <company> <metric> <year>' were found for that "
    "figure: use them for it when they explain it, and lead 'Why:' with the biggest "
    "moves. ")


def answer_years(asked, data_result, year_range):
    """The one (year_from, year_to) the filing search and the sidebar use.
    Years named in the question win ("since 2020" -> 2020 to the slider's last year, so
    the newest 10-Qs and 8-Ks are searched too); otherwise the sidebar's, widened to any
    years the AI planner chose for the numbers."""
    lo, hi = YEAR_BOUNDS
    year_from, year_to, explicit = asked
    if explicit:
        years = (year_from, hi if year_to == sql_agent.LATEST_YEAR else year_to)
    else:
        years = tuple(year_range)
        used = (data_result or {}).get("years")
        if used and None not in used:
            years = (min(years[0], used[0]), max(years[1], used[1]))
    years = tuple(min(max(int(y), lo), hi) for y in years)
    return (min(years), max(years))


def years_caption(asked, data_result, search_years, year_range):
    """One line under the answer when the question's years differ from the sidebar."""
    if not asked[2] and tuple(search_years) == tuple(year_range):
        return ""
    def span(years):
        return str(years[0]) if years[0] == years[1] else f"{years[0]}–{years[1]}"
    text = ("Years from your question: " if asked[2] else "Years used: ") + span(search_years)
    used = (data_result or {}).get("years")
    if used and None not in used and tuple(used) != tuple(search_years):
        text += f" (10-K figures available for {span(used)})"
    if SYNC_SIDEBAR_YEARS and asked[2]:
        text += ". The sidebar now shows these years."
    else:
        text += f". Sidebar: {year_range[0]}–{year_range[1]}."
    return text


def render_filings_qa(selected, year_range, db):
    st.subheader("Boardroom Brief")
    st.caption("Briefing-ready answers on ICE and its peers: numbers from our RDS "
               "warehouse [Data] and reasons cited to the SEC filings [Source N]. "
               "Uses the companies and years selected in the sidebar unless the "
               "question names others (tickers in capitals, e.g. JPM, or names like "
               "Moody's). Years named in a question (\"since 2020\") are used for "
               "both the numbers and the filings, and the sidebar moves to them.")

    if SHOW_COLLECTION_PICKER:
        col1, col2, col3 = st.columns(3)
        collections = [COLLECTION_FIXED, COLLECTION_SECTION]
        collection = col2.selectbox("Chunking strategy", collections,
                                    index=collections.index(QDRANT_COLLECTION),
                                    key="qa_collection")
    else:
        col1, col3 = st.columns(2)
        collection = QDRANT_COLLECTION
    forms = col1.multiselect("Forms", ["10-K", "10-Q", "8-K"],
                             default=["10-K", "10-Q", "8-K"], key="qa_forms")
    planner = col3.selectbox("Numbers & chart", list(PLANNER_LABELS), index=1,
                             format_func=PLANNER_LABELS.get, key="qa_planner",
                             help="How the question becomes a SQL query. "
                                  "'Keywords' uses no AI.")

    render_filing_coverage(collection, selected)

    api_key = get_setting("OPENAI_API_KEY")
    if not api_key:
        st.warning("Add OPENAI_API_KEY to secrets.toml to use the Q&A.")
        return

    if "messages" not in st.session_state:
        st.session_state["messages"] = []
    for i, message in enumerate(st.session_state["messages"]):
        with st.chat_message(message["role"]):
            if message["role"] == "assistant":
                show_answer(message["content"])
            else:
                st.markdown(message["content"])
            if message.get("data_result"):
                render_data_result(message["data_result"], key=f"msg_{i}")
            render_filing_gaps(message.get("not_loaded"))
            if message.get("years_note"):
                st.caption(message["years_note"])
            render_sources(message.get("hits"), message.get("source_notes"))

    question = st.chat_input("Ask about ICE and its peers")
    if not question:
        question = st.session_state.pop("pending_question", None)
    if not question:
        return
    if not selected or not forms:
        st.warning("Pick at least one company and one form.")
        return

    st.session_state["messages"].append({"role": "user", "content": question})
    with st.chat_message("user"):
        st.markdown(question)

    client = OpenAI(api_key=api_key)
    # YEARS: read once from the question; the SQL and the filing search both use them.
    asked = sql_agent.question_years(question, year_range)
    with st.spinner("Querying RDS, searching filings and drafting an answer..."):
        # NUMBERS: question -> SQL template -> RDS (fact_metric_annual, cached, 10 s limit)
        data_result = None
        if planner != "off" and db["password"] and not st.session_state.get("db_error"):
            try:
                data_result = sql_agent.get_data(
                    None if planner == "rules" else client, db, question,
                    selected, year_range, planner=planner, years=asked)
            except mysql.connector.Error as error:
                st.session_state["db_error"] = str(error)[:200]
                data_result = {"error": "Could not reach RDS; answering from filings only.",
                               "data": None}
            except Exception as error:
                data_result = {"error": f"SQL step skipped: {str(error)[:200]}", "data": None}
        has_data = bool(data_result) and data_result.get("data") is not None \
            and len(data_result["data"]) > 0

        # RETRIEVAL: one Qdrant search per company, capped at MAX_SEARCH_TICKERS.
        # Companies with no filings in the collection are skipped and named to the user.
        hits, source_notes, not_loaded = [], [], []
        params = (data_result or {}).get("params") or {}
        search_tickers = ordered_tickers(params.get("tickers") or selected)
        search_years = answer_years(asked, data_result, year_range)
        try:
            loaded = loaded_tickers(collection, tuple(search_tickers))
            not_loaded = [t for t in search_tickers if t not in loaded]
            search_tickers = [t for t in search_tickers if t in loaded]
            if len(search_tickers) > MAX_SEARCH_TICKERS:
                source_notes.append(f"Filings searched for the first {MAX_SEARCH_TICKERS} "
                                    f"companies only: "
                                    f"{', '.join(search_tickers[:MAX_SEARCH_TICKERS])}.")
                search_tickers = search_tickers[:MAX_SEARCH_TICKERS]
            if search_tickers:
                hits = search(cached_client(), cached_model(), question,
                              tickers=search_tickers, k=3, collection=collection,
                              forms=forms, year_from=search_years[0],
                              year_to=search_years[1])[:8]
            # NUMBERS -> FILINGS: one search per big move in [Data], filtered to that
            # company and fiscal year, so the excerpts explain the figures shown.
            moves = focus_search.find_moves(data_result, tickers=set(loaded)) \
                if has_data else []
            targeted = []
            for move in moves:
                for h in search(cached_client(), cached_model(), move["query"],
                                tickers=[move["ticker"]], k=2, collection=collection,
                                forms=forms, year_from=move["year"], year_to=move["year"]):
                    h["found_for"] = f"{move['ticker']} {move['label']} {move['year']}"
                    targeted.append(h)
            if moves:
                hits = focus_search.merge_hits(targeted, hits)
                source_notes.append("Searched the filings for the biggest moves in the "
                                    "numbers: " + "; ".join(
                                        f"{m['ticker']} {m['year']}" for m in moves) + ".")
            found = {h.get("ticker") for h in hits}
            no_text = [t for t in search_tickers if t not in found]
            if no_text:
                source_notes.append("No matching filing excerpts for: " + ", ".join(no_text)
                                    + " (filings are loaded, but none of the best matches "
                                      "came from them for these forms and years).")
        except Exception as error:
            st.error("Could not search the filings (Qdrant).")
            st.caption(str(error)[:200])
        if not hits and not has_data:
            if not_loaded:
                st.warning("No SEC filings are loaded yet for " + ", ".join(not_loaded)
                           + ", and the warehouse has no figures matching this question.")
            else:
                st.warning("No matching passages or figures for these filters.")
            return

        # AUGMENTATION: [Data] table + [Source N] excerpts
        parts = []
        if has_data:
            substituted = "".join(f"\nSubstituted metric: {n}"
                                  for n in data_result.get("notes") or [])
            parts.append("[Data] Annual figures from our SEC 10-K warehouse "
                         f"({data_result.get('how', '')}):{substituted}\n"
                         f"{data_for_model(data_result['data'])}")
        if not_loaded:
            parts.append("Filings not loaded yet (no excerpts exist) for: "
                         + ", ".join(not_loaded))
        parts.append(f"Years covered: filings {search_years[0]}-{search_years[1]}"
                     + (f", numbers {data_result['years'][0]}-{data_result['years'][1]}"
                        if has_data and data_result.get("years") else ""))
        parts += [f"[Source {i + 1}: {h.get('header', '')}]"
                  + (f" (retrieved to explain {h['found_for']})" if h.get("found_for") else "")
                  + f"\n{h.get('text', '')}"
                  for i, h in enumerate(hits)]
        context = "\n\n---\n\n".join(parts)

        # GENERATION
        system = ("You answer questions about ICE and other financial companies using only "
                  "the supplied context. [Data] holds figures from our SEC filing warehouse: "
                  "use it for numbers and cite it as [Data]. Filing excerpts are cited as "
                  "[Source N]. Ratios in [Data] are decimals (0.123 = 12.3%). "
                  "If the context doesn't contain the answer, say so. "
                  "Do not offer to search further; you only have this context. "
                  + CITATION_RULES)
        if has_data:
            system += sql_agent.ANSWER_SKELETON
            if data_result.get("notes"):
                system += (" [Data] lists a substituted metric: mention it briefly in the "
                           "first sentence.")
        else:
            system += (" There is no [Data] table for this question: answer from the "
                       "excerpts in under 150 words and don't discuss [Data].")
        try:
            response = client.chat.completions.create(
                model=ANSWER_MODEL,
                reasoning_effort="minimal",
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": f"Context:\n{context}\n\nQuestion: {question}"},
                ])
            answer = response.choices[0].message.content or "No answer returned."
        except APIError as error:
            st.error(f"OpenAI request failed: {error}")
            return

    years_note = years_caption(asked, data_result if has_data else None,
                               search_years, year_range)
    index = len(st.session_state["messages"])
    with st.chat_message("assistant"):
        show_answer(answer)
        if data_result:
            render_data_result(data_result, key=f"msg_{index}")
        render_filing_gaps(not_loaded)
        if years_note:
            st.caption(years_note)
        render_sources(hits, source_notes)
    st.session_state["messages"].append({"role": "assistant", "content": answer,
                                         "data_result": data_result, "hits": hits,
                                         "source_notes": source_notes,
                                         "not_loaded": not_loaded,
                                         "years_note": years_note})
    # Keep the sidebar in step with the years the answer used (applied before the
    # slider is drawn on the rerun; the answer is already saved in the history).
    if SYNC_SIDEBAR_YEARS and asked[2] and tuple(search_years) != tuple(year_range):
        st.session_state["pending_sidebar_years"] = tuple(search_years)
        st.rerun()


# ---------------------------------------------------------------------------
# Page
# ---------------------------------------------------------------------------
st.set_page_config(page_title="ICE Peer Benchmarking", layout="wide")
st.title("ICE Peer Benchmarking")
st.write(
    "Compare ICE with Nasdaq, CME, Cboe and ~100 other financial companies using annual "
    "figures from SEC 10-K filings: financial trends from our AWS RDS warehouse, and "
    "cited answers from the filings themselves in Boardroom Brief."
)

# Widget values live in session_state so the integration buttons can change them.
st.session_state.setdefault("mode", "Dashboard")
st.session_state.setdefault("sidebar_group", DEFAULT_GROUP)
st.session_state.setdefault("sidebar_companies", group_options(DEFAULT_GROUP)[1])
st.session_state.setdefault("sidebar_years", DEFAULT_YEARS)
if "pending_sidebar_years" in st.session_state:     # set by a Boardroom Brief answer
    st.session_state["sidebar_years"] = st.session_state.pop("pending_sidebar_years")

MODES = ["Dashboard", "Boardroom Brief"]
if hasattr(st, "segmented_control"):
    mode = st.segmented_control("View", MODES, key="mode", label_visibility="collapsed")
else:
    mode = st.radio("View", MODES, horizontal=True, key="mode", label_visibility="collapsed")
mode = mode or "Dashboard"

GROUPS = [ALL_COMPANIES] + list(PEER_GROUPS)
with st.sidebar:
    st.header("Filters")
    st.caption("Apply to both Dashboard and Boardroom Brief.")
    group = st.selectbox("Peer group", GROUPS, key="sidebar_group",
                         on_change=reset_companies_for_group)
    options, _ = group_options(group)
    # Drop anything the group doesn't offer before the widget is drawn (Streamlit
    # rejects selected values that are not in the options).
    st.session_state["sidebar_companies"] = [
        t for t in st.session_state.get("sidebar_companies", []) if t in options]
    selected = st.multiselect("Companies", options, key="sidebar_companies")
    year_range = st.slider("Years", YEAR_BOUNDS[0], YEAR_BOUNDS[1], key="sidebar_years")

    with st.expander("Database connection"):
        host = st.text_input("Database host (AWS RDS endpoint)",
                             value=get_setting("DB_HOST", "localhost"))
        db_name = st.text_input("Database", value=get_setting("DB_NAME", "sec_benchmark_test"))
        db_user = st.text_input("Username", value=get_setting("DB_USER", "admin"))
        db_password = st.text_input("Password", value=get_setting("DB_PASSWORD", ""),
                                    type="password")
        if st.button("Refresh data"):
            st.session_state.pop("db_error", None)
            st.cache_data.clear()
            st.rerun()

db = {"host": host, "user": db_user, "password": db_password, "database": db_name}
db_args = (host, 3306, db_user, db_password, db_name)

if not selected:
    st.warning("Select at least one company in the sidebar.")
    st.stop()

if mode == "Boardroom Brief":
    render_filings_qa(selected, year_range, db)
    st.stop()


# ---------------------------------------------------------------------------
# Dashboard (RDS only). One cached query: every company in the warehouse (for the
# all-company medians), only the metrics the charts need, only the chosen years.
# ---------------------------------------------------------------------------
financials = overview = None
if db_password and not st.session_state.get("db_error"):
    try:
        with st.spinner("Loading financial facts from RDS..."):
            financials = load_annual(*db_args, tuple(sorted(ALL_TICKERS)), OVERVIEW_METRICS,
                                     year_range[0], year_range[1])
            definitions = load_definitions(*db_args)
            if financials.empty and not table_has_rows(*db_args):
                raise ValueError(
                    f"fact_metric_annual is empty in '{db_name}'. Run notebook Cell 13 (or "
                    "Part B of sql/SEC_make_facts_v3_scaled.sql), then click Refresh data.")
        if not financials.empty:
            overview = prepare_annual(financials)
    except Exception as error:
        st.session_state["db_error"] = str(error)[:200]
        financials = None

if st.session_state.get("db_error"):
    st.sidebar.error("Could not load financial data. Click Refresh data to retry.")
    st.sidebar.caption(st.session_state["db_error"])
elif financials is not None:
    st.sidebar.caption(f"{len(financials):,} rows loaded for all companies (benchmarks) "
                       "and the chosen years")
    if financials.empty:
        st.warning("No annual data in the warehouse for the chosen years.")
        st.stop()

if financials is None:
    st.info("Connect to the database in the sidebar to see the charts.")
    st.stop()

no_data = [t for t in selected if t not in set(overview["ticker"])]
if no_data:
    st.warning("No annual data in the warehouse for: " + ", ".join(no_data))

render_summary(overview, year_range)

tab_growth, tab_gross, tab_fcf, tab_cash, tab_explore = st.tabs(
    ["Revenue growth", "Gross profit margin", "Free cash flow",
     "Acquisitions vs. shareholder returns", "Metric explorer"])

with tab_growth:
    render_growth_tab(overview, selected, year_range)
with tab_gross:
    render_gross_margin_tab(overview, selected, year_range)
with tab_fcf:
    render_fcf_tab(overview, selected, year_range)
with tab_cash:
    render_cash_use_tab(overview, selected, year_range)
with tab_explore:
    render_metric_explorer(db_args, definitions, selected, year_range)
