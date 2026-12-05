# ICE Peer Benchmarking - "Executive overview" tab
# Bo Yang
#
# Four charts, each for a different executive. All of them follow the companies and
# years chosen in the sidebar, and compare against the median of every company in
# the warehouse.
#   1. Revenue growth                          (CEO, board)
#   2. Gross profit margin, calculated by us   (CFO, COO)
#   3. Free cash flow margin                   (CFO, investor relations)
#   4. Acquisitions vs. shareholder returns    (CEO, corporate development, board)
#
# Inputs:
#   annual    - the table from prepare_annual() in the app (one value per company/metric/year)
#   selected  - tickers chosen in the sidebar
#   year_range- (first, last) from the sidebar slider
# Optional files next to the app:
#   manifest.csv                  - the SEC filings in S3 (for the numbers at the top)
#   gross_profit_supplement.csv   - ICE's gross profit (from ice_gross_profit.py)

import os

import altair as alt
import pandas as pd
import streamlit as st

# same colours as the other tabs
COMPANY_ORDER = ["ICE", "NDAQ", "CME", "CBOE"]
COMPANY_COLORS = ["#2563EB", "#F59E0B", "#16A34A", "#9333EA"]
EXTRA_COLORS = ["#0EA5E9", "#EF4444", "#14B8A6", "#EC4899", "#84CC16", "#F97316",
                "#6366F1", "#78716C", "#A855F7", "#22C55E", "#E11D48", "#0891B2"]
BENCH = "#9CA3AF"

# metrics this tab needs from fact_metric_annual (the app queries these for all companies)
OVERVIEW_METRICS = ("Revenue", "Cost of Revenue", "Gross Profit", "Operating Cash Flow",
                    "Capex - PP&E", "Capex - Capitalized Software",
                    "Acquisition Spending Net of Cash Acquired",
                    "Common Stock Repurchases", "Dividends Paid")

# numbers from the document pipeline (update when the pipeline changes)
MONGO_DOCUMENTS = 307
QDRANT_CHUNKS = None   # fill in the number of chunks in Qdrant


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def company_colors(tickers):
    order = [t for t in COMPANY_ORDER if t in tickers] + sorted(t for t in tickers
                                                                if t not in COMPANY_ORDER)
    fixed = dict(zip(COMPANY_ORDER, COMPANY_COLORS))
    extra = iter(EXTRA_COLORS * 10)
    return order, alt.Scale(domain=order, range=[fixed.get(t) or next(extra) for t in order])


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


def benchmark(table, column, min_companies=5):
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


# ---------------------------------------------------------------------------
# 1. Revenue growth
# ---------------------------------------------------------------------------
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


# ---------------------------------------------------------------------------
# 2. Gross profit margin (calculated)
# ---------------------------------------------------------------------------
def build_gross_margin(annual, supplement_path):
    t = wide_table(annual, ["Revenue", "Cost of Revenue", "Gross Profit"])
    t = t.dropna(subset=["Revenue"])
    t = t[t["Revenue"] > 0].copy()

    # extra gross profit figures that are not in the warehouse (ICE's custom tag)
    if os.path.exists(supplement_path):
        sup = pd.read_csv(supplement_path)[["ticker", "period_end_year", "gross_profit"]]
        t = t.merge(sup.rename(columns={"gross_profit": "supplement"}),
                    on=["ticker", "period_end_year"], how="left")
    else:
        t["supplement"] = pd.NA

    # gross profit, best source first
    gp, method = [], []
    for _, r in t.iterrows():
        if pd.notna(r["Cost of Revenue"]):
            gp.append(r["Revenue"] - abs(r["Cost of Revenue"]))
            method.append("Revenue − cost of revenue")
        elif pd.notna(r["supplement"]):
            gp.append(r["supplement"])
            method.append("Revenue less transaction-based expenses")
        elif pd.notna(r["Gross Profit"]):
            gp.append(r["Gross Profit"])
            method.append("Reported gross profit")
        else:
            gp.append(None)
            method.append(None)
    t["gross_profit"] = gp
    t["method"] = method
    t = t.dropna(subset=["gross_profit"]).copy()
    t["gross_margin"] = t["gross_profit"] / t["Revenue"]
    t["revenue_b"] = t["Revenue"] / 1e9
    t["gross_profit_b"] = t["gross_profit"] / 1e9
    return t


# ---------------------------------------------------------------------------
# 3. Free cash flow margin
# ---------------------------------------------------------------------------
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
    order, scale = company_colors(set(data["ticker"]))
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
        rule = pd.DataFrame({"m": [median_value], "label": [f"All-company median {median_value:.0%}"]})
        layers += [
            alt.Chart(rule).mark_rule(color="#6B7280", strokeDash=[6, 4], strokeWidth=2).encode(x="m:Q"),
            alt.Chart(rule).mark_text(align="left", dx=4, dy=-8, color="#6B7280", fontSize=11).encode(
                x="m:Q", y=alt.value(0), text="label:N"),
        ]
    return finish(alt.layer(*layers), "Who turns revenue into the most cash?",
                  f"Free cash flow margin, latest year up to {year} • "
                  "Free cash flow = operating cash flow − capital spending",
                  height=max(240, 90 * len(data)))


# ---------------------------------------------------------------------------
# 4. Acquisitions vs. shareholder returns
# ---------------------------------------------------------------------------
def build_cash_use(annual):
    t = wide_table(annual, ["Acquisition Spending Net of Cash Acquired",
                            "Common Stock Repurchases", "Dividends Paid"])
    t["Acquisitions"] = t["Acquisition Spending Net of Cash Acquired"].abs().fillna(0) / 1e9
    t["Buybacks + dividends"] = (t["Common Stock Repurchases"].abs().fillna(0)
                                 + t["Dividends Paid"].abs().fillna(0)) / 1e9
    long = t.melt(id_vars=["ticker", "period_end_year"],
                  value_vars=["Acquisitions", "Buybacks + dividends"],
                  var_name="use", value_name="billions")
    return long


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


# ---------------------------------------------------------------------------
# Streamlit: a row of numbers above the tabs, then one function per tab
# ---------------------------------------------------------------------------
def view_years(annual, year_range):
    first, last = year_range
    return first, min(last, int(annual["period_end_year"].max()))


def select(df, selected, first, last):
    return df[df["ticker"].isin(selected) & df["period_end_year"].between(first, last)]


def bench_years(bench, view):
    # only the years where the selected companies have data (no line running past them)
    return bench[bench["period_end_year"].between(view["period_end_year"].min(),
                                                  view["period_end_year"].max())]


def render_summary(annual, year_range, manifest_path="manifest.csv"):
    first, last = view_years(annual, year_range)
    manifest = pd.read_csv(manifest_path) if os.path.exists(manifest_path) else None
    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Companies compared", f"{annual['ticker'].nunique():,}")
    k2.metric("Years shown", f"{first}–{last}")
    k3.metric("SEC filings read", f"{len(manifest):,}" if manifest is not None else "233")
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
    st.caption("Click a company in the legend to highlight it. Reported growth includes acquisitions.")


def render_gross_margin_tab(annual, selected, year_range,
                            supplement_path="gross_profit_supplement.csv"):
    first, last = view_years(annual, year_range)
    gross = build_gross_margin(annual, supplement_path)
    view = select(gross, selected, first, last)
    if view.empty:
        st.info("No gross profit data for this selection.")
        return
    st.markdown(headline(view, "gross_margin", view["period_end_year"].max(), "gross profit margin"))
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
    median_value = all_year.median() if len(all_year) >= 5 else None
    st.altair_chart(fcf_ranking_chart(latest, median_value, year), use_container_width=True)
    st.caption("Hover a bar for operating cash flow, capital spending and free cash flow in $B.")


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
