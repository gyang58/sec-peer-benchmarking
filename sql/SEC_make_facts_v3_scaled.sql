# SEC_make_facts_v3_scaled.sql  (SCALED-UP warehouse, ~2.5M fact rows, schema sec_benchmark_test)
# Staging -> fact load, then the annual refresh and checks, as plain SQL for MySQL Workbench.
# Run order: 1) sql/sec_benchmark_schema_v4_scaled.sql (fresh DB) or
#               sql/maintenance/sec_benchmark_upgrade_v1_scaled.sql (older live DB)
#            2) pipeline/sec_extract_load_v3_scaled.ipynb through Cell 10 (staging, descriptions, bridge)
#            3) this file  -- OR notebook Cells 10b and 13, which run the same statements one
#               company per transaction (resumable; recommended for the full 2.5M-row build).
#               Use one or the other; running both is harmless (nothing is inserted twice).
# Parts:  A) staging -> fact_financials. Only needed when staging has new rows (fresh build or a backfill).
#            It is the long step on a fresh build (one big transaction; notebook Cell 10b splits it).
#         B) incremental refresh of fact_metric_annual. Only companies with no annual rows yet are processed.
#         C) read-only checks.
# Re-runnable: only rows missing from dim_date / fact_financials / fact_metric_annual are inserted.
# This file never deletes fact rows. The only DELETE is a commented per-company rebuild in Part B.
# Workbench "safe updates" mode blocks UPDATEs that do not filter on a key column,
# so the UPDATE below filters on metric_id.
# v3 changes from v2 (SEC_load_data_v2_scaled.sql / SEC_make_facts_v2_scaled.sql): header comments
# only (repo file names, notebook Cell 10b). No statement changed.
USE sec_benchmark_test;

# Prerequisite: the bridge must be loaded (notebook cells 9-10), otherwise the
# canonical-metric checks at the end return nothing.
SELECT
    (SELECT COUNT(*) FROM dim_canonical_metric) AS canonical_metrics,
    (SELECT COUNT(*) FROM bridge_metric_tag)    AS bridge_rows,
    (SELECT COUNT(*) FROM dim_metric WHERE description IS NOT NULL) AS tags_with_description;

# ---- Part A: staging -> fact_financials ----

# Add any missing observation dates

INSERT INTO dim_date (
    date_id,
    full_date,
    calendar_year,
    calendar_quarter,
    month
)
SELECT
    YEAR(d.full_date) * 10000
        + MONTH(d.full_date) * 100
        + DAY(d.full_date),
    d.full_date,
    YEAR(d.full_date),
    QUARTER(d.full_date),
    MONTH(d.full_date)
FROM (
    SELECT start_date AS full_date
    FROM stg_sec_financials
    WHERE start_date IS NOT NULL

    UNION

    SELECT end_date AS full_date
    FROM stg_sec_financials
    WHERE end_date IS NOT NULL
) AS d
LEFT JOIN dim_date existing
    ON existing.full_date = d.full_date
WHERE existing.date_id IS NULL;

# Check that every staging observation has a matching filing
SELECT COUNT(*) AS observations_missing_filing
FROM stg_sec_financials s
LEFT JOIN dim_filing f
    ON f.accession_number = s.accession_number
   AND f.company_id = s.company_id
WHERE f.filing_id IS NULL;


# insert into fact table

INSERT INTO fact_financials (
    source_key,
    company_id,
    metric_id,
    filing_id,
    period_start_date_id,
    period_end_date_id,
    fact_value,
    unit,
    fiscal_year,
    fiscal_period,
    frame
)
SELECT
    s.source_key,
    s.company_id,
    s.metric_id,
    f.filing_id,
    ds.date_id,
    de.date_id,
    s.fact_value,
    s.unit,
    s.fiscal_year,
    s.fiscal_period,
    s.frame
FROM stg_sec_financials s
JOIN dim_filing f
    ON f.accession_number = s.accession_number
   AND f.company_id = s.company_id
LEFT JOIN dim_date ds
    ON ds.full_date = s.start_date
JOIN dim_date de
    ON de.full_date = s.end_date
LEFT JOIN fact_financials existing
    ON existing.source_key = s.source_key
WHERE existing.fact_id IS NULL
  AND (s.start_date IS NULL OR ds.date_id IS NOT NULL);



# Verify
SELECT
    COUNT(*) AS fact_observations,
    COUNT(DISTINCT company_id) AS companies_loaded
FROM fact_financials;

SELECT COUNT(*) AS staging_observations_not_in_fact
FROM stg_sec_financials s
LEFT JOIN fact_financials f
    ON f.source_key = s.source_key
WHERE f.fact_id IS NULL;


# ---- Part B: refresh fact_metric_annual (the dashboard reads this table) ----
# Run after fact_financials is loaded AND bridge_metric_tag is loaded (notebook cells 9-10).
# INCREMENTAL: only companies that have no rows in fact_metric_annual yet are ranked, so a backfill of a
# few new companies is quick and an already-filled table is left alone. On an empty table the same
# statement loads every company (one large transaction; if Workbench times out, raise
# Edit > Preferences > SQL Editor > "DBMS connection read timeout", or use notebook Cell 13, which
# commits one company at a time and can be stopped and resumed).
# READ COMMITTED stops the INSERT ... SELECT from locking every source row it reads. If your server
# logs in STATEMENT format and this errors (1665), delete the next line and run again.
SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED;

INSERT INTO fact_metric_annual (fact_id, company_id, ticker, company_name, canonical_id, canonical_name, tier, unit, period_start, period_end, fact_value, source_tag, priority, accession_number, form, filing_date, fiscal_year, fiscal_period)
SELECT fact_id, company_id, ticker, company_name, canonical_id, canonical_name, tier, unit, period_start, period_end, fact_value, source_tag, priority, accession_number, form, filing_date, fiscal_year, fiscal_period
FROM (
    SELECT f.fact_id, f.company_id, c.ticker, c.company_name,
           cm.canonical_id, cm.canonical_name, cm.tier, f.unit,
           ds.full_date AS period_start, de.full_date AS period_end,
           f.fact_value, m.sec_tag AS source_tag, b.priority,
           fi.accession_number, fi.form, fi.filing_date, f.fiscal_year, f.fiscal_period,
           ROW_NUMBER() OVER (
               PARTITION BY f.company_id, b.canonical_id, f.unit,
                            f.period_start_date_id, f.period_end_date_id
               ORDER BY b.priority, fi.filing_date DESC, f.fact_id DESC
           ) AS rn
    FROM fact_financials f
    JOIN bridge_metric_tag b     ON b.metric_id = f.metric_id AND b.role = 'primary'
    JOIN dim_company c           ON c.company_id = f.company_id
    JOIN dim_canonical_metric cm ON cm.canonical_id = b.canonical_id
    JOIN dim_metric m            ON m.metric_id = f.metric_id
    JOIN dim_filing fi           ON fi.filing_id = f.filing_id
    LEFT JOIN dim_date ds        ON ds.date_id = f.period_start_date_id
    JOIN dim_date de             ON de.date_id = f.period_end_date_id
    WHERE f.company_id NOT IN (SELECT DISTINCT company_id FROM fact_metric_annual)
      AND (ds.full_date IS NULL
           OR DATEDIFF(de.full_date, ds.full_date) BETWEEN 350 AND 380)
) ranked
WHERE rn = 1;

# To REBUILD one company after a mapping change (for example a new tag priority), delete just that
# company's annual rows and run the INSERT above again. Replace the ticker, then uncomment:
# DELETE FROM fact_metric_annual WHERE company_id = (SELECT company_id FROM dim_company WHERE ticker = 'CME') AND fact_id > 0;

SELECT COUNT(*) AS annual_rows, COUNT(DISTINCT ticker) AS companies
FROM fact_metric_annual;

# ---- Part C: canonical metric checks (read-only apart from the deprecated-tag flag) ----

# Flag retired SEC tags (the label carries "(Deprecated YYYY-MM-DD)"). Safe to repeat.
UPDATE dim_metric
SET is_deprecated = 1
WHERE metric_id > 0
  AND sec_label LIKE '%(Deprecated %';

# Share of loaded observations that belong to a canonical metric
SELECT
    COUNT(*) AS fact_observations,
    SUM(b.metric_id IS NOT NULL) AS mapped_observations,
    ROUND(100 * SUM(b.metric_id IS NOT NULL) / COUNT(*), 2) AS pct_mapped
FROM fact_financials f
LEFT JOIN (SELECT DISTINCT metric_id FROM bridge_metric_tag) b
    ON b.metric_id = f.metric_id;

# Mapped tags that no company actually reported (candidates to drop or fix)
SELECT cm.canonical_name, m.sec_tag, b.priority
FROM bridge_metric_tag b
JOIN dim_canonical_metric cm ON cm.canonical_id = b.canonical_id
JOIN dim_metric m ON m.metric_id = b.metric_id
LEFT JOIN fact_financials f ON f.metric_id = b.metric_id
WHERE f.fact_id IS NULL
GROUP BY cm.canonical_name, m.sec_tag, b.priority
ORDER BY cm.canonical_name, b.priority;

# The resolver must return one row per company, metric, unit and period (expect 0 rows)
SELECT company_id, canonical_id, unit, period_start, period_end, COUNT(*) AS copies
FROM fact_metric_annual
GROUP BY company_id, canonical_id, unit, period_start, period_end
HAVING COUNT(*) > 1
LIMIT 20;

# Which tag supplies Revenue for each company? (annual periods only)
SELECT c.ticker, r.source_tag,
       MIN(r.period_end) AS first_period,
       MAX(r.period_end) AS last_period,
       COUNT(*) AS periods
FROM fact_metric_annual r
JOIN dim_company c ON c.company_id = r.company_id
WHERE r.canonical_name = 'Revenue'
  AND DATEDIFF(r.period_end, r.period_start) BETWEEN 350 AND 380
GROUP BY c.ticker, r.source_tag
ORDER BY c.ticker, first_period;

# Companies with at least 5 annual periods for each tier-1 metric
SELECT cm.canonical_name,
       COUNT(DISTINCT CASE WHEN n.periods >= 5 THEN n.company_id END)
           AS companies_with_5plus_years
FROM dim_canonical_metric cm
LEFT JOIN (
    SELECT company_id, canonical_id, COUNT(*) AS periods
    FROM fact_metric_annual
    WHERE period_start IS NULL
       OR DATEDIFF(period_end, period_start) BETWEEN 350 AND 380
    GROUP BY company_id, canonical_id
) n ON n.canonical_id = cm.canonical_id
WHERE cm.tier = 1
GROUP BY cm.canonical_name
ORDER BY companies_with_5plus_years;
