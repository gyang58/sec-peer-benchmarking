-- sec_benchmark_upgrade_v1_scaled.sql  (SCALED-UP warehouse, schema sec_benchmark_test)
-- Run this on the LIVE RDS database that already holds the ~2.5M fact rows.
-- Additive and fast: it only touches the small derived table fact_metric_annual and the
-- small dim_metric table. It never reads, rewrites or re-indexes fact_financials or the
-- staging table, and it has no DROP, TRUNCATE or DELETE. Safe to re-run.
USE sec_benchmark_test;

-- 1) dim_metric.is_deprecated (small table; skipped if present)
SET @has_col = (SELECT COUNT(*) FROM information_schema.COLUMNS
 WHERE TABLE_SCHEMA = 'sec_benchmark_test' AND TABLE_NAME = 'dim_metric'
 AND COLUMN_NAME = 'is_deprecated');
SET @ddl = IF(@has_col = 0,
 'ALTER TABLE dim_metric ADD COLUMN is_deprecated TINYINT(1) NOT NULL DEFAULT 0',
 'SELECT 1');
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- 2) fact_metric_annual: create if missing, with the (fact_id, canonical_id) key.
CREATE TABLE IF NOT EXISTS fact_metric_annual (
 fact_id BIGINT NOT NULL,
 company_id INT NOT NULL, ticker VARCHAR(32), company_name VARCHAR(512),
 canonical_id INT NOT NULL, canonical_name VARCHAR(120) NOT NULL, tier TINYINT NOT NULL,
 unit VARCHAR(128) NOT NULL,
 period_start DATE NULL, period_end DATE NOT NULL,
 fact_value DECIMAL(65,20) NOT NULL,
 source_tag VARCHAR(255) NOT NULL, priority TINYINT NOT NULL,
 accession_number VARCHAR(32), form VARCHAR(16), filing_date DATE,
 fiscal_year INT, fiscal_period VARCHAR(16),
 PRIMARY KEY (fact_id, canonical_id),
 INDEX idx_annual_company (company_id),
 INDEX idx_annual_ticker_metric_period (ticker, canonical_name, period_end),
 INDEX idx_annual_metric_ticker (canonical_name, ticker, period_end)
) ENGINE=InnoDB;

-- 3) Key fix. Error 1062 came from EarningsPerShareBasicAndDiluted, which maps to both Basic EPS
--    and Diluted EPS, so fact_id alone is not unique. Skipped if the key is already two columns.
SET @pk_cols = (SELECT COUNT(*) FROM information_schema.STATISTICS
 WHERE TABLE_SCHEMA = 'sec_benchmark_test' AND TABLE_NAME = 'fact_metric_annual'
 AND INDEX_NAME = 'PRIMARY');
SET @ddl = IF(@pk_cols = 1,
 'ALTER TABLE fact_metric_annual DROP PRIMARY KEY, ADD PRIMARY KEY (fact_id, canonical_id)',
 'SELECT 1');
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- 4) Indexes (each skipped if it exists)
SET @has_idx = (SELECT COUNT(*) FROM information_schema.STATISTICS
 WHERE TABLE_SCHEMA = 'sec_benchmark_test' AND TABLE_NAME = 'fact_metric_annual'
 AND INDEX_NAME = 'idx_annual_company');
SET @ddl = IF(@has_idx = 0,
 'ALTER TABLE fact_metric_annual ADD INDEX idx_annual_company (company_id)',
 'SELECT 1');
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

SET @has_idx = (SELECT COUNT(*) FROM information_schema.STATISTICS
 WHERE TABLE_SCHEMA = 'sec_benchmark_test' AND TABLE_NAME = 'fact_metric_annual'
 AND INDEX_NAME = 'idx_annual_ticker_metric_period');
SET @ddl = IF(@has_idx = 0,
 'ALTER TABLE fact_metric_annual ADD INDEX idx_annual_ticker_metric_period (ticker, canonical_name, period_end)',
 'SELECT 1');
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

SET @has_idx = (SELECT COUNT(*) FROM information_schema.STATISTICS
 WHERE TABLE_SCHEMA = 'sec_benchmark_test' AND TABLE_NAME = 'fact_metric_annual'
 AND INDEX_NAME = 'idx_annual_metric_ticker');
SET @ddl = IF(@has_idx = 0,
 'ALTER TABLE fact_metric_annual ADD INDEX idx_annual_metric_ticker (canonical_name, ticker, period_end)',
 'SELECT 1');
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- 5) Check (read-only). Expect PRIMARY with 2 columns: fact_id, canonical_id.
SELECT INDEX_NAME, GROUP_CONCAT(COLUMN_NAME ORDER BY SEQ_IN_INDEX) AS columns_in_index
FROM information_schema.STATISTICS
WHERE TABLE_SCHEMA = 'sec_benchmark_test' AND TABLE_NAME = 'fact_metric_annual'
GROUP BY INDEX_NAME;

-- OPTIONAL, NOT RUN: the composite index on fact_financials speeds the bridge join, but building it on
-- ~2.2M rows takes a while and locks writes to that table. Only needed if it is missing:
--   SELECT COUNT(*) FROM information_schema.STATISTICS
--   WHERE TABLE_SCHEMA = 'sec_benchmark_test' AND TABLE_NAME = 'fact_financials'
--     AND INDEX_NAME = 'idx_metric_period';        -- 0 means missing
--   ALTER TABLE fact_financials ADD INDEX idx_metric_period (metric_id, period_end_date_id);
