-- add_cost_of_revenue_v1.sql   (schema sec_benchmark_test)
-- Adds ONE new canonical metric (Cost of Revenue) to fact_metric_annual for EVERY company,
-- without rebuilding anything else.
--
-- Why a separate file: notebook Cell 13 and Part B of SEC_load_data_v2_scaled.sql only process
-- companies that have NO annual rows yet. Every company already has rows, so after adding a new
-- metric to the bridge they would skip it. This file inserts just the new metric's rows instead.
--
-- Run order:
--   1. Notebook Cell 6b: add Bo's three rows to MAPPING (tuple = sec_tag, canonical, priority, tier):
--        ("CostOfRevenue",              "Cost of Revenue", 1, 1),
--        ("CostOfGoodsAndServicesSold", "Cost of Revenue", 2, 1),
--        ("CostOfServices",             "Cost of Revenue", 3, 1),
--   2. Notebook Cell 10 (loads dim_canonical_metric + bridge_metric_tag; re-runnable).
--   3. This file, top to bottom (Ctrl+Shift+Enter in Workbench). Takes seconds to a minute:
--      it starts from the 3 bridge rows and reads only those tags' facts (idx_metric_period).
--   4. In the app: Refresh data.
-- Re-runnable: step 3b inserts nothing if Cost of Revenue rows already exist.
-- No variables (@...) are used, so a Workbench reconnect between statements can't break it.
USE sec_benchmark_test;

-- 3a. Check the bridge (expect up to 3 rows; tags no company reported are skipped by Cell 10)
SELECT cm.canonical_id, cm.canonical_name, cm.tier, b.priority, m.sec_tag
FROM dim_canonical_metric cm
JOIN bridge_metric_tag b ON b.canonical_id = cm.canonical_id AND b.role = 'primary'
JOIN dim_metric m        ON m.metric_id = b.metric_id
WHERE cm.canonical_name = 'Cost of Revenue'
ORDER BY b.priority;

-- 3b. Insert the annual / year-end Cost of Revenue facts. Same rules as Part B: lowest bridge
--     priority, then newest filing, one row per company, unit and period.
SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED;   -- delete this line if it errors (1665)

INSERT INTO fact_metric_annual (fact_id, company_id, ticker, company_name, canonical_id,
    canonical_name, tier, unit, period_start, period_end, fact_value, source_tag, priority,
    accession_number, form, filing_date, fiscal_year, fiscal_period)
SELECT fact_id, company_id, ticker, company_name, canonical_id, canonical_name, tier, unit,
       period_start, period_end, fact_value, source_tag, priority, accession_number, form,
       filing_date, fiscal_year, fiscal_period
FROM (
    SELECT STRAIGHT_JOIN
           f.fact_id, f.company_id, c.ticker, c.company_name,
           cm.canonical_id, cm.canonical_name, cm.tier, f.unit,
           ds.full_date AS period_start, de.full_date AS period_end,
           f.fact_value, m.sec_tag AS source_tag, b.priority,
           fi.accession_number, fi.form, fi.filing_date, f.fiscal_year, f.fiscal_period,
           ROW_NUMBER() OVER (
               PARTITION BY f.company_id, b.canonical_id, f.unit,
                            f.period_start_date_id, f.period_end_date_id
               ORDER BY b.priority, fi.filing_date DESC, f.fact_id DESC
           ) AS rn
    FROM dim_canonical_metric cm
    JOIN bridge_metric_tag b ON b.canonical_id = cm.canonical_id AND b.role = 'primary'
    JOIN fact_financials f   ON f.metric_id = b.metric_id
    JOIN dim_company c       ON c.company_id = f.company_id
    JOIN dim_metric m        ON m.metric_id = f.metric_id
    JOIN dim_filing fi       ON fi.filing_id = f.filing_id
    LEFT JOIN dim_date ds    ON ds.date_id = f.period_start_date_id
    JOIN dim_date de         ON de.date_id = f.period_end_date_id
    WHERE cm.canonical_name = 'Cost of Revenue'
      AND (ds.full_date IS NULL OR DATEDIFF(de.full_date, ds.full_date) BETWEEN 350 AND 380)
) ranked
WHERE rn = 1
  AND NOT EXISTS (SELECT 1 FROM (SELECT canonical_id FROM fact_metric_annual
                                 WHERE canonical_name = 'Cost of Revenue' LIMIT 1) loaded);

-- 3c. Checks: how many companies now have Cost of Revenue, and the exchanges' values
SELECT COUNT(*) AS annual_rows, COUNT(DISTINCT ticker) AS companies
FROM fact_metric_annual WHERE canonical_name = 'Cost of Revenue';

SELECT ticker, YEAR(period_end) AS yr, source_tag, fact_value / 1e9 AS cost_of_revenue_b
FROM fact_metric_annual
WHERE canonical_name = 'Cost of Revenue' AND ticker IN ('ICE', 'NDAQ', 'CME', 'CBOE')
  AND form IN ('10-K', '10-K/A') AND period_end >= '2020-01-01'
ORDER BY ticker, period_end;

-- Cross-check for companies that ALSO report Gross Profit (NDAQ, CBOE): revenue - cost of
-- revenue should be close to reported gross profit. Big gaps mean the tag means something else
-- for that company. Expect differences near 0.
SELECT r.ticker, YEAR(r.period_end) AS yr,
       (r.fact_value - ABS(c.fact_value)) / 1e9 AS revenue_minus_cost_b,
       g.fact_value / 1e9 AS reported_gross_profit_b
FROM fact_metric_annual r
JOIN fact_metric_annual c ON c.company_id = r.company_id AND c.period_end = r.period_end
     AND c.period_start = r.period_start AND c.canonical_name = 'Cost of Revenue'
JOIN fact_metric_annual g ON g.company_id = r.company_id AND g.period_end = r.period_end
     AND g.period_start = r.period_start AND g.canonical_name = 'Gross Profit'
WHERE r.canonical_name = 'Revenue' AND r.form IN ('10-K', '10-K/A')
  AND r.ticker IN ('NDAQ', 'CBOE') AND r.period_end >= '2020-01-01'
ORDER BY r.ticker, r.period_end;

-- To redo after changing the mapping (Workbench safe-update mode needs the key filter):
-- DELETE FROM fact_metric_annual WHERE canonical_name = 'Cost of Revenue' AND fact_id > 0;
