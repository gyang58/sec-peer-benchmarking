"""
chat_charts_v3.py — turns ANY Boardroom Brief SQL result into an Altair chart.

One function per chart type, each working on any columns:

    line_chart      trends over time            (x = year/date, one line per company)
    bar_chart       compare companies, one value each
    grouped_bar     compare companies across a few years (good for growth rates)
    area_chart      stacked totals over time
    pie_chart       parts of a whole: one positive value per company, one year
    scatter_chart   two measures against each other (one dot per company-year)
    breakdown_chart what a total is made of: stacked parts (capex, software,
                    acquisitions...) per year, one panel per company

v3.1 (Dec 2026): "breakdown" chart type. Generated SQL with 2+ spending columns
(capex, acquisitions, buybacks...) opens as a breakdown instead of one column; the Chart
type dropdown keeps the planner's columns when the type changes.

A "chart spec" says which function to use and which columns go where:
    {"type": "line", "x": "fiscal_year", "y": "fact_value", "color": "ticker", "title": "..."}
It comes from (first one that is set): the Chart type dropdown, the planner in
sql_agent_v5 (keywords or the AI), or auto_type(). resolve_spec() checks it against the
actual columns and switches to a chart that fits, with a note saying why.

v3 (from v2): company order and colours come from companies_v1, so a company has the
same colour here as in the Dashboard whatever else is selected (~100 companies now,
not 4). Nothing else changed. No AI is used in this file.
"""
import json
from datetime import date, datetime
from decimal import Decimal

import pandas as pd

from companies_v1 import ticker_color, ticker_key

SINGLE_COLOR = "#2563EB"
TEXT_COLOR = "#374151"

CHART_TYPES = {
    "auto": "Auto",
    "line": "Line",
    "bar": "Bar",
    "grouped_bar": "Grouped bar",
    "area": "Stacked area",
    "pie": "Pie",
    "scatter": "Scatter",
    "breakdown": "Breakdown (stacked parts)",
    "table": "Table only",
}

TIME_COLUMNS = ["fiscal_year", "year", "period_end", "period_end_date", "full_date",
                "filing_date", "quarter", "period"]
NOT_VALUES = {"fiscal_year", "year", "rank_in_year", "rn", "company_id", "metric_id",
              "fact_id", "filing_id", "date_id", "prev_year", "canonical_id", "tier",
              "priority"}
PERCENT_HINTS = ("growth", "margin", "change", "pct", "percent", "ratio", "share",
                 "rate", "yoy", "return")
MAX_PIE_SLICES = 8

# Breakdown: columns that are parts of spending, and columns never stacked (totals,
# net flows, and goodwill, which is an accounting allocation of an acquisition's price)
SPENDING_HINTS = ("capex", "capital_expend", "software", "acquisition", "purchase",
                  "buyback", "repurchase", "dividend", "investment", "spend")
NOT_PARTS = ("cash_flow", "total", "goodwill")
PART_COLORS = ["#2563EB", "#F59E0B", "#16A34A", "#9333EA", "#EF4444", "#14B8A6",
               "#EC4899", "#84CC16"]

TEMPLATE_DEFAULTS = {
    "metric_by_year": {"type": "line", "y": "fact_value"},
    "yoy_growth": {"type": "grouped_bar", "y": "yoy_growth"},
    "operating_margin": {"type": "line", "y": "operating_margin"},
    "rank_in_year": {"type": "bar", "y": "fact_value"},
    "change_between_years": {"type": "bar", "y": "total_change"},
}


# ---------------------------------------------------------------------------
# Reading the data
# ---------------------------------------------------------------------------
def to_numbers(df):
    """MySQL gives DECIMAL as Decimal and DATE as datetime.date; Altair wants
    floats and pandas datetimes."""
    df = df.copy()
    for col in df.columns:
        values = df[col].dropna()
        if values.empty:
            continue
        if values.map(lambda v: isinstance(v, Decimal)).any():
            df[col] = pd.to_numeric(df[col].map(lambda v: float(v) if v is not None else None))
        elif values.map(lambda v: isinstance(v, (date, datetime))).all():
            df[col] = pd.to_datetime(df[col])
    return df


def profile(df):
    time_col = next((c for c in TIME_COLUMNS if c in df.columns), None)
    if time_col is None:
        time_col = next((c for c in df.columns
                         if pd.api.types.is_datetime64_any_dtype(df[c])), None)
    if "ticker" in df.columns:
        category = "ticker"
    else:
        category = next((c for c in df.columns
                         if c != time_col and not pd.api.types.is_numeric_dtype(df[c])
                         and not pd.api.types.is_datetime64_any_dtype(df[c])), None)
    values = [c for c in df.columns
              if pd.api.types.is_numeric_dtype(df[c]) and c not in NOT_VALUES
              and c != time_col]
    return {"category": category, "time": time_col, "values": values}


def value_format(df, col):
    peak = pd.to_numeric(df[col], errors="coerce").abs().max()
    if pd.isna(peak):
        return "number"
    if any(h in col.lower() for h in PERCENT_HINTS) and peak <= 10:
        return "percent"
    if peak >= 1e5:
        return "money"
    return "number"


def _pretty(col):
    return col.replace("_", " ").strip().capitalize()


_ticker_key = ticker_key


def _year_text(df, time_col, params):
    if time_col and time_col in df and df[time_col].notna().any():
        lo, hi = df[time_col].min(), df[time_col].max()
        if hasattr(lo, "year") and not isinstance(lo, int):
            lo, hi = lo.year, hi.year
        return str(lo) if lo == hi else f"{lo}–{hi}"
    if params.get("year"):
        return str(params["year"])
    return ""


# ---------------------------------------------------------------------------
# Choosing the chart
# ---------------------------------------------------------------------------
def auto_type(df, prof, y, template):
    if template in TEMPLATE_DEFAULTS:
        return TEMPLATE_DEFAULTS[template]["type"]
    times = df[prof["time"]].nunique() if prof["time"] else 0
    if times > 1:
        if value_format(df, y) == "percent" and times <= 3 and prof["category"]:
            return "grouped_bar"
        return "line"
    if prof["category"]:
        return "bar"
    if len(prof["values"]) >= 2:
        return "scatter"
    return "table"


def resolve_spec(df, requested=None, template=None, params=None):
    """Turn a requested spec (maybe partial or wrong) into one that fits the data.
    Returns (spec, df) — df may be filtered (a pie keeps only the latest year)."""
    params = params or {}
    requested = dict(requested or {})
    prof = profile(df)
    notes = []
    if not prof["values"]:
        return {"type": "table", "notes": ["No numeric column to chart."]}, df

    default_y = TEMPLATE_DEFAULTS.get(template, {}).get("y")
    y = requested.get("y")
    if y not in prof["values"]:
        y = default_y if default_y in prof["values"] else prof["values"][-1]
    color = requested.get("color") if requested.get("color") in df.columns else prof["category"]
    kind = requested.get("type") or "auto"
    if kind not in CHART_TYPES:
        kind = "auto"
    if kind == "auto":
        kind = auto_type(df, prof, y, template)
    fmt = value_format(df, y)
    times = df[prof["time"]].nunique() if prof["time"] else 0
    x = requested.get("x") if requested.get("x") in df.columns else None

    if kind in ("line", "area", "grouped_bar") and times < 2:
        if kind != "grouped_bar" or not prof["time"]:
            notes.append(f"Only one period in the result, so a bar chart is shown "
                         f"instead of a {CHART_TYPES[kind].lower()} chart.")
            kind = "bar"
    if kind == "area" and (fmt == "percent" or (df[y] < 0).any()):
        notes.append("Stacked areas need positive amounts, so lines are shown.")
        kind = "line"
    if kind == "bar" and times > 1 and color:
        kind = "grouped_bar"
    if kind == "pie":
        if not color:
            notes.append("A pie needs one slice per company, so a bar chart is shown.")
            kind = "bar"
        elif fmt == "percent":
            notes.append("Rates and margins don't add up to a whole, so a bar chart "
                         "is shown instead of a pie.")
            kind = "bar"
        else:
            if times > 1:
                latest = df[prof["time"]].max()
                df = df[df[prof["time"]].eq(latest)]
                label = latest.year if hasattr(latest, "year") and not isinstance(latest, int) \
                    else latest
                notes.append(f"Pie shows the latest year only ({label}).")
            if (df[y] <= 0).any():
                notes.append("Some values are zero or negative, so a bar chart is shown "
                             "instead of a pie.")
                kind = "bar"
            elif df[color].nunique() > MAX_PIE_SLICES or df[color].nunique() < 2:
                notes.append("A pie works for 2-8 slices, so a bar chart is shown.")
                kind = "bar"
    if kind == "scatter":
        others = [c for c in prof["values"] if c != y]
        if not others:
            notes.append("A scatter needs two measures, so a bar chart is shown.")
            kind = "bar" if times < 2 else "line"
        else:
            x = x if x in others else others[0]

    if kind in ("line", "area", "grouped_bar"):
        x = prof["time"]
    elif kind in ("bar", "pie"):
        x = color or x
        if kind == "bar" and x is None:
            x = prof["time"]
    if kind == "bar" and x is None:
        kind = "table"

    metric = params.get("metric") or _pretty(y)
    years = _year_text(df, prof["time"], params)
    default_title = {
        "pie": f"Share of {metric.lower()}",
        "scatter": f"{_pretty(y)} vs {_pretty(x or '')}".strip(),
    }.get(kind, metric if template != "operating_margin" else "Operating margin")
    title = requested.get("title") or (f"{default_title}, {years}" if years else default_title)
    companies = ", ".join(sorted(df[color].astype(str).unique(), key=_ticker_key)) \
        if color else ""
    if len(companies) > 90:                              # many companies: shorten
        companies = f"{df[color].nunique()} companies"
    return {"type": kind, "x": x, "y": y, "color": color, "format": fmt,
            "title": title, "subtitle": companies, "notes": notes}, df


def _value_name(col, params):
    if col == "fact_value":
        return (params or {}).get("metric", "Value")
    return _pretty(col)


def breakdown_columns(df, total=None):
    """Amount columns that can be stacked as parts (not the total, net flows or goodwill)."""
    return [c for c in profile(df)["values"]
            if c != total and value_format(df, c) == "money" and df[c].notna().any()
            and not any(word in c.lower() for word in NOT_PARTS)]


def planned_type(result):
    """The chart type to open with: the planner's, except that generated SQL with two or
    more spending columns opens as a breakdown (one column can't say what money went to)."""
    chart = result.get("chart") or {}
    kind = chart.get("type") or "auto"
    df = result.get("data")
    if kind not in ("auto", "area", "line") or result.get("template") != "generated" \
            or df is None or not len(df):
        return kind
    parts = breakdown_columns(to_numbers(df), chart.get("y"))
    spending = [c for c in parts if any(h in c.lower() for h in SPENDING_HINTS)]
    return "breakdown" if len(spending) >= 2 else kind


def _part_name(col):
    name = col[:-4] if col.lower().endswith("_usd") else col
    return (_pretty(name).replace("Capex ppe", "Capex (PP&E)")
            .replace("Capex software", "Capitalized software").replace(" net", " (net)"))


def prepare_breakdown(result, df):
    """Long table for breakdown_chart: one row per company, year and part. Amounts are
    shown as money spent (absolute values)."""
    prof = profile(df)
    total = (result.get("chart") or {}).get("y")
    parts = breakdown_columns(df, total)
    if len(parts) < 2:
        return None, df
    time, company = prof["time"], prof["category"]
    ids = [c for c in (company, time) if c]
    long = df.melt(id_vars=ids, value_vars=parts, var_name="_column", value_name="_raw")
    long = long.dropna(subset=["_raw"])
    long["_raw"] = pd.to_numeric(long["_raw"], errors="coerce").abs()
    long = long[long["_raw"] > 0]
    if long.empty:
        return None, df
    long["_part"] = long["_column"].map(_part_name)
    peak = long.groupby(ids)["_raw"].sum().max() if ids else long["_raw"].sum()
    divisor, label = (1e9, "USD billions") if peak >= 1e9 else (1e6, "USD millions")
    long["_value"] = long["_raw"] / divisor

    left_out = [c for c in prof["values"] if c not in parts]
    notes = ["Amounts are shown as money spent (absolute values)."]
    if left_out:
        notes.append("Not stacked (totals or not a part of spending): "
                     + ", ".join(_part_name(c) for c in left_out) + ".")
    facet = company if time and company else None
    if facet and long[facet].nunique() > 1:
        notes.append("Each company has its own scale, so small companies stay readable.")
    years = _year_text(long, time, result.get("params") or {})
    title = "What the spending went to" + (f", {years}" if years else "")
    companies = ", ".join(sorted(long[company].astype(str).unique(), key=_ticker_key)) \
        if company else ""
    if len(companies) > 90:
        companies = f"{long[company].nunique()} companies"
    order = list(dict.fromkeys(_part_name(c) for c in parts))
    return {"type": "breakdown", "x": time or company, "facet": facet, "y": "_raw",
            "color": "_part", "parts": order, "format": "money", "title": title,
            "subtitle": companies, "y_title": label, "number_format": ",.2f",
            "notes": notes}, long


def prepare(result, chart_type=None):
    """(spec, data) for a get_data() result, or (None, None) if there is no data."""
    df = result.get("data")
    if df is None or len(df) == 0:
        return None, None
    df = to_numbers(df)
    kind = chart_type if chart_type and chart_type != "auto" else planned_type(result)
    if kind == "breakdown":
        spec, long = prepare_breakdown(result, df)
        if spec is not None:
            return spec, long
        chart_type = "grouped_bar"           # fewer than two parts: compare one amount
    requested = dict(result.get("chart") or {})
    if chart_type and chart_type != "auto" and chart_type != requested.get("type"):
        # a different type from the dropdown: keep the planner's columns, drop its title
        requested = {k: v for k, v in requested.items() if k in ("y", "color")}
        requested["type"] = chart_type
    elif chart_type and chart_type != "auto":
        requested["type"] = chart_type
    spec, df = resolve_spec(df, requested, result.get("template"), result.get("params"))
    if kind == "breakdown":
        spec["notes"].insert(0, "A breakdown needs two or more amount columns, so one "
                                "amount is compared instead.")
    if spec["type"] == "table":
        return spec, df

    unit = ""
    if "unit" in df.columns and df["unit"].nunique() == 1:
        unit = str(df["unit"].iloc[0])
    if spec["format"] == "money" and unit not in ("shares",):
        peak = df[spec["y"]].abs().max()
        divisor, label = (1e9, "billions") if peak >= 1e9 else (1e6, "millions")
        label = f"USD {label}" if unit in ("", "USD") else f"{unit} {label}"
        df = df.assign(_value=df[spec["y"]] / divisor)
        spec["y_title"] = f"{_value_name(spec['y'], result.get('params'))} ({label})"
        spec["number_format"] = ",.2f"
    elif spec["format"] == "money":                      # share counts
        df = df.assign(_value=df[spec["y"]] / 1e6)
        spec["y_title"] = f"{_value_name(spec['y'], result.get('params'))} (millions of shares)"
        spec["number_format"] = ",.1f"
    else:
        df = df.assign(_value=df[spec["y"]])
        name = _value_name(spec["y"], result.get("params"))
        spec["y_title"] = f"{name} (USD per share)" if unit == "USD/shares" else name
        spec["number_format"] = ".1%" if spec["format"] == "percent" else ",.2f"
    if spec["type"] == "scatter" and value_format(df, spec["x"]) == "money":
        peak = df[spec["x"]].abs().max()
        divisor, label = (1e9, "USD billions") if peak >= 1e9 else (1e6, "USD millions")
        df = df.assign(_x=df[spec["x"]] / divisor)
        spec["x_title"] = f"{_pretty(spec['x'])} ({label})"
    elif spec["type"] == "scatter":
        df = df.assign(_x=df[spec["x"]])
        spec["x_title"] = _pretty(spec["x"])
    return spec, df


def dashboard_filters(result, slider_bounds):
    """Companies and years from the query, for the 'Open in Dashboard' button."""
    params = result.get("params") or {}
    df = result.get("data")
    tickers = list(params.get("tickers") or [])
    if df is not None and "ticker" in getattr(df, "columns", []) and len(df):
        tickers = [t for t in tickers if t in set(df["ticker"])] or list(df["ticker"].unique())
    tickers = sorted(set(tickers), key=_ticker_key)

    y1 = params.get("year_from", params.get("year"))
    y2 = params.get("year_to", params.get("year"))
    if y1 is None and df is not None and "fiscal_year" in getattr(df, "columns", []):
        y1, y2 = int(df["fiscal_year"].min()), int(df["fiscal_year"].max())
    lo, hi = slider_bounds
    y1 = min(max(int(y1 if y1 is not None else lo), lo), hi)
    y2 = min(max(int(y2 if y2 is not None else hi), lo), hi)
    if y1 == y2:
        y1 = max(lo, y1 - 1)
    return tickers, (min(y1, y2), max(y1, y2))


# ---------------------------------------------------------------------------
# Chart functions (Altair)
# ---------------------------------------------------------------------------
def _color(alt, df, col, legend=True):
    """Fixed colour per company (companies_v1.ticker_color)."""
    if not col:
        return alt.value(SINGLE_COLOR)
    order = sorted(df[col].astype(str).unique(), key=_ticker_key)
    scale = alt.Scale(domain=order, range=[ticker_color(t) for t in order])
    return alt.Color(f"{col}:N", title=None, sort=order, scale=scale,
                     legend=alt.Legend(orient="top", direction="horizontal")
                     if legend else None)


def _x_type(df, col):
    if pd.api.types.is_datetime64_any_dtype(df[col]):
        return "T"
    if col in ("fiscal_year", "year") or pd.api.types.is_integer_dtype(df[col]):
        return "O"
    return "N"


def _y_axis(alt, spec):
    fmt = ".0%" if spec["format"] == "percent" else None
    return alt.Y("_value:Q", title=spec["y_title"],
                 axis=alt.Axis(format=fmt) if fmt else alt.Axis(),
                 scale=alt.Scale(zero=True))


def _tooltip(alt, df, spec):
    tips = []
    if spec.get("color"):
        tips.append(alt.Tooltip(f"{spec['color']}:N", title="Company"
                                if spec["color"] == "ticker" else _pretty(spec["color"])))
    if "company_name" in df.columns:
        tips.append(alt.Tooltip("company_name:N", title="Name"))
    if spec.get("x") and spec["x"] != spec.get("color") and spec["type"] != "scatter":
        tips.append(alt.Tooltip(f"{spec['x']}:{_x_type(df, spec['x'])}",
                                title=_pretty(spec["x"])))
    tips.append(alt.Tooltip("_value:Q", title=spec["y_title"], format=spec["number_format"]))
    return tips


def _finish(alt, chart, spec, height=340):
    return (chart.properties(
                height=height,
                title=alt.TitleParams(text=spec["title"], subtitle=spec.get("subtitle", ""),
                                      anchor="start", fontSize=16, subtitleFontSize=12,
                                      subtitleColor="#6B7280", offset=12))
            .configure_view(stroke=None)
            .configure_axis(domain=False, ticks=False, labelFontSize=12,
                            titleFontSize=12, gridColor="#E5E7EB", labelColor=TEXT_COLOR,
                            titleColor=TEXT_COLOR)
            .configure_axisX(grid=False)
            .configure_legend(labelColor=TEXT_COLOR))


def line_chart(alt, df, spec):
    x = spec["x"]
    base = alt.Chart(df).encode(
        x=alt.X(f"{x}:{_x_type(df, x)}", title=None, axis=alt.Axis(labelAngle=0)),
        y=_y_axis(alt, spec),
        color=_color(alt, df, spec["color"]))
    lines = base.mark_line(strokeWidth=2, point=alt.OverlayMarkDef(size=64, filled=True),
                           ).encode(tooltip=_tooltip(alt, df, spec))
    layers = [lines]
    if spec["color"] and df[spec["color"]].nunique() <= 4:
        last = df.sort_values(x).groupby(spec["color"]).tail(1)
        layers.append(alt.Chart(last).mark_text(align="left", dx=8, fontSize=11,
                                                color=TEXT_COLOR).encode(
            x=alt.X(f"{x}:{_x_type(df, x)}"), y="_value:Q", text=f"{spec['color']}:N"))
    return alt.layer(*layers)


def area_chart(alt, df, spec):
    x = spec["x"]
    return alt.Chart(df).mark_area(opacity=0.85, line={"strokeWidth": 1}).encode(
        x=alt.X(f"{x}:{_x_type(df, x)}", title=None, axis=alt.Axis(labelAngle=0)),
        y=alt.Y("_value:Q", title=spec["y_title"], stack="zero"),
        color=_color(alt, df, spec["color"]),
        order=alt.Order(f"{spec['color']}:N") if spec["color"] else alt.Undefined,
        tooltip=_tooltip(alt, df, spec))


def bar_chart(alt, df, spec):
    x = spec["x"]
    many = df[x].nunique() > 10
    base = alt.Chart(df).encode(
        x=alt.X(f"{x}:{_x_type(df, x)}", title=None, sort="-y",
                axis=alt.Axis(labelAngle=-45 if many else 0)),
        y=_y_axis(alt, spec),
        color=_color(alt, df, spec["color"], legend=False),
        tooltip=_tooltip(alt, df, spec))
    bars = base.mark_bar(size=44 if not many else 14,
                         cornerRadiusTopLeft=4, cornerRadiusTopRight=4)
    if many:
        return bars
    labels = base.mark_text(dy=-8, fontSize=12).encode(
        text=alt.Text("_value:Q", format=spec["number_format"]),
        color=alt.value(TEXT_COLOR))
    return alt.layer(bars, labels)


def grouped_bar(alt, df, spec):
    x, color = spec["x"], spec["color"]
    order = sorted(df[color].astype(str).unique(), key=_ticker_key) if color else None
    base = alt.Chart(df).encode(
        x=alt.X(f"{x}:{_x_type(df, x)}", title=None, axis=alt.Axis(labelAngle=0),
                scale=alt.Scale(paddingInner=0.3)),
        y=_y_axis(alt, spec),
        color=_color(alt, df, color),
        tooltip=_tooltip(alt, df, spec))
    if color:
        base = base.encode(xOffset=alt.XOffset(f"{color}:N", sort=order))
    bars = base.mark_bar(cornerRadiusTopLeft=4, cornerRadiusTopRight=4)
    if len(df) > 16:
        return bars
    labels = base.mark_text(dy=-8, fontSize=10).encode(
        text=alt.Text("_value:Q", format=spec["number_format"]),
        color=alt.value(TEXT_COLOR))
    return alt.layer(bars, labels)


def pie_chart(alt, df, spec):
    color = spec["color"]
    df = df.assign(_share=df["_value"] / df["_value"].sum())
    base = alt.Chart(df).encode(
        theta=alt.Theta("_value:Q", stack=True),
        color=_color(alt, df, color),
        order=alt.Order("_value:Q", sort="descending"),
        tooltip=_tooltip(alt, df, spec) + [alt.Tooltip("_share:Q", title="Share",
                                                       format=".1%")])
    slices = base.mark_arc(outerRadius=120, stroke="white", strokeWidth=2)
    labels = base.mark_text(radius=145, fontSize=12).encode(
        text=alt.Text("_label:N"), color=alt.value(TEXT_COLOR)).transform_calculate(
        _label=f"datum['{color}'] + ' ' + format(datum._share, '.0%')")
    return alt.layer(slices, labels)


def scatter_chart(alt, df, spec):
    color = spec["color"]
    base = alt.Chart(df).encode(
        x=alt.X("_x:Q", title=spec["x_title"], scale=alt.Scale(zero=False)),
        y=alt.Y("_value:Q", title=spec["y_title"], scale=alt.Scale(zero=False),
                axis=alt.Axis(format=".0%") if spec["format"] == "percent" else alt.Axis()),
        color=_color(alt, df, color),
        tooltip=_tooltip(alt, df, spec) + [alt.Tooltip("_x:Q", title=spec["x_title"],
                                                       format=",.2f")])
    return base.mark_circle(size=90, opacity=0.9, stroke="white", strokeWidth=2)


def breakdown_chart(alt, df, spec):
    """Stacked bars of the parts; one small panel per company when there are years."""
    x, facet, parts = spec["x"], spec.get("facet"), spec["parts"]
    colors = (PART_COLORS * 2)[:len(parts)]
    tips = [alt.Tooltip("_part:N", title="Part"),
            alt.Tooltip("_value:Q", title=spec["y_title"], format=spec["number_format"])]
    if facet:
        tips.insert(0, alt.Tooltip(f"{facet}:N", title="Company"))
    if x and x != facet:
        tips.insert(1, alt.Tooltip(f"{x}:{_x_type(df, x)}", title=_pretty(x)))
    bars = alt.Chart(df).mark_bar().encode(
        x=alt.X(f"{x}:{_x_type(df, x)}", title=None, axis=alt.Axis(labelAngle=0)),
        y=alt.Y("sum(_value):Q", title=spec["y_title"], stack="zero"),
        color=alt.Color("_part:N", title=None, sort=parts,
                        scale=alt.Scale(domain=parts, range=colors),
                        legend=alt.Legend(orient="top", direction="horizontal")),
        order=alt.Order("_order:Q"),
        tooltip=tips).transform_calculate(
        _order=f"indexof({json.dumps(parts)}, datum._part)")
    if not facet:
        return bars.properties(height=340)
    companies = sorted(df[facet].astype(str).unique(), key=_ticker_key)
    return (bars.properties(width=170, height=200)
            .facet(facet=alt.Facet(f"{facet}:N", title=None, sort=companies,
                                   header=alt.Header(labelFontSize=13, labelFontWeight="bold",
                                                     labelColor=TEXT_COLOR)),
                   columns=4)
            .resolve_scale(y="independent"))


def _finish_breakdown(alt, chart, spec):
    """Like _finish, but a faceted chart takes its size from the panels."""
    return (chart.properties(
                title=alt.TitleParams(text=spec["title"], subtitle=spec.get("subtitle", ""),
                                      anchor="start", fontSize=16, subtitleFontSize=12,
                                      subtitleColor="#6B7280", offset=12))
            .configure_view(stroke=None)
            .configure_axis(domain=False, ticks=False, labelFontSize=12,
                            titleFontSize=12, gridColor="#E5E7EB", labelColor=TEXT_COLOR,
                            titleColor=TEXT_COLOR)
            .configure_axisX(grid=False)
            .configure_legend(labelColor=TEXT_COLOR))


CHART_FUNCTIONS = {"line": line_chart, "area": area_chart, "bar": bar_chart,
                   "grouped_bar": grouped_bar, "pie": pie_chart, "scatter": scatter_chart}


def build_chart(result, chart_type=None):
    """(Altair chart or None, spec). None means show the table instead."""
    spec, df = prepare(result, chart_type)
    if spec is None or spec["type"] == "table":
        return None, spec
    import altair as alt
    if spec["type"] == "breakdown":
        return _finish_breakdown(alt, breakdown_chart(alt, df, spec), spec), spec
    chart = CHART_FUNCTIONS[spec["type"]](alt, df, spec)
    return _finish(alt, chart, spec, height=320 if spec["type"] == "pie" else 340), spec
