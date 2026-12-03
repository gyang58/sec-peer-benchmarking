-- sec_benchmark_schema_v4_scaled.sql  (SCALED-UP warehouse: ~2.5M fact rows, schema sec_benchmark_test)
-- STEP 1 of a fresh build (see README.md). Run the whole file in MySQL Workbench (MySQL 8+).
-- Full schema for a FRESH build. Also safe to re-run on a loaded database: every statement is
-- CREATE ... IF NOT EXISTS / CREATE OR REPLACE VIEW, or a guarded ALTER on a small table.
-- No DROP, TRUNCATE, DELETE, and nothing here rebuilds or re-indexes fact_financials.
-- To upgrade an older live database, run sql/maintenance/sec_benchmark_upgrade_v1_scaled.sql
-- instead (fast, additive).
-- Next: pipeline/sec_extract_load_v3_scaled.ipynb (load), then optionally
-- sql/SEC_make_facts_v3_scaled.sql (the same fact / annual loads as notebook Cells 10b and 13).
--
-- v4 changes from v3: comments only (file names match the repo). No statement changed.
-- v3 changes from v2:
--   * fact_metric_annual primary key is (fact_id, canonical_id). One SEC tag can map to two canonical
--     metrics (EarningsPerShareBasicAndDiluted -> Basic EPS and Diluted EPS), so fact_id alone
--     was not unique and the refresh failed with error 1062.
--   * adds idx_annual_company so the incremental refresh can skip companies already loaded.
--   * the one-time fact_financials index build moved out of this file (see the upgrade file).
-- Same RDS server means shared CPU/storage, despite schema separation.
CREATE DATABASE IF NOT EXISTS sec_benchmark_test CHARACTER SET utf8mb4 COLLATE utf8mb4_bin;
USE sec_benchmark_test;

CREATE TABLE IF NOT EXISTS dim_company (
 company_id INT AUTO_INCREMENT PRIMARY KEY,
 cik CHAR(10) NOT NULL UNIQUE,
 ticker VARCHAR(32), company_name VARCHAR(512) NOT NULL
) ENGINE=InnoDB;

-- One metric definition per namespace/tag, retaining original distinctions.
-- canonical_metric is a candidate grouping, NOT proof of comparability.
CREATE TABLE IF NOT EXISTS dim_metric (
 metric_id INT AUTO_INCREMENT PRIMARY KEY,
 taxonomy VARCHAR(64) NOT NULL,
 sec_tag VARCHAR(255) NOT NULL,
 sec_label TEXT, description LONGTEXT,
 canonical_metric VARCHAR(100), comparison_note TEXT,
 is_deprecated TINYINT(1) NOT NULL DEFAULT 0,
 UNIQUE KEY uq_tag (taxonomy, sec_tag)
) ENGINE=InnoDB;

-- Upgrade for databases created before v2 (CREATE TABLE IF NOT EXISTS will not add the column).
SET @has_col = (SELECT COUNT(*) FROM information_schema.COLUMNS
 WHERE TABLE_SCHEMA = 'sec_benchmark_test' AND TABLE_NAME = 'dim_metric'
 AND COLUMN_NAME = 'is_deprecated');
SET @ddl = IF(@has_col = 0,
 'ALTER TABLE dim_metric ADD COLUMN is_deprecated TINYINT(1) NOT NULL DEFAULT 0',
 'SELECT 1');
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- Canonical metrics used for peer comparison. Tier: 1 front page, 2 supporting, 3 reference.
CREATE TABLE IF NOT EXISTS dim_canonical_metric (
 canonical_id INT AUTO_INCREMENT PRIMARY KEY,
 canonical_name VARCHAR(120) NOT NULL UNIQUE,
 tier TINYINT NOT NULL,
 note TEXT NULL
) ENGINE=InnoDB;

-- Bridge: many tags -> one canonical metric, and one tag -> many metrics.
-- Points at the existing metric_id so tags are never duplicated.
-- priority 1 = preferred tag. Alternative tags are never summed.
CREATE TABLE IF NOT EXISTS bridge_metric_tag (
 canonical_id INT NOT NULL, metric_id INT NOT NULL,
 priority TINYINT NOT NULL DEFAULT 1,
 role ENUM('primary','component') NOT NULL DEFAULT 'primary',
 sign TINYINT NOT NULL DEFAULT 1,
 notes VARCHAR(500) NULL,
 PRIMARY KEY (canonical_id, metric_id),
 UNIQUE KEY uq_canonical_priority (canonical_id, role, priority),
 INDEX idx_bridge_metric (metric_id),
 FOREIGN KEY (canonical_id) REFERENCES dim_canonical_metric(canonical_id),
 FOREIGN KEY (metric_id) REFERENCES dim_metric(metric_id)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS dim_filing (
 filing_id BIGINT AUTO_INCREMENT PRIMARY KEY,
 accession_number VARCHAR(32) NOT NULL UNIQUE,
 company_id INT NOT NULL,
 form VARCHAR(16) NOT NULL, filing_date DATE NOT NULL,
 FOREIGN KEY (company_id) REFERENCES dim_company(company_id)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS dim_date (
 date_id INT PRIMARY KEY, full_date DATE NOT NULL UNIQUE,
 calendar_year INT NOT NULL, calendar_quarter INT NOT NULL,
 month INT NOT NULL
) ENGINE=InnoDB;

-- Hash identifies CIK + taxonomy + tag + unit + dates + accession.
-- Value and frame are excluded from identity; conflicts are checked in Python.
CREATE TABLE IF NOT EXISTS stg_sec_financials (
 source_key BINARY(32) PRIMARY KEY,
 company_id INT NOT NULL, metric_id INT NOT NULL,
 accession_number VARCHAR(32) NOT NULL,
 start_date DATE NULL, end_date DATE NOT NULL,
 fact_value DECIMAL(65,20) NOT NULL,
 unit VARCHAR(128) NOT NULL,
 fiscal_year INT, fiscal_period VARCHAR(16), frame VARCHAR(64),
 loaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
 INDEX idx_stg_company (company_id),
 FOREIGN KEY (company_id) REFERENCES dim_company(company_id),
 FOREIGN KEY (metric_id) REFERENCES dim_metric(metric_id)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS fact_financials (
 fact_id BIGINT AUTO_INCREMENT PRIMARY KEY,
 source_key BINARY(32) NOT NULL UNIQUE,
 company_id INT NOT NULL, metric_id INT NOT NULL,
 filing_id BIGINT NOT NULL,
 period_start_date_id INT NULL, period_end_date_id INT NOT NULL,
 fact_value DECIMAL(65,20) NOT NULL, unit VARCHAR(128) NOT NULL,
 fiscal_year INT, fiscal_period VARCHAR(16), frame VARCHAR(64),
 FOREIGN KEY (company_id) REFERENCES dim_company(company_id),
 FOREIGN KEY (metric_id) REFERENCES dim_metric(metric_id),
 FOREIGN KEY (filing_id) REFERENCES dim_filing(filing_id),
 FOREIGN KEY (period_start_date_id) REFERENCES dim_date(date_id),
 FOREIGN KEY (period_end_date_id) REFERENCES dim_date(date_id),
 INDEX idx_company_metric (company_id, metric_id),
 INDEX idx_period_end (period_end_date_id),
 INDEX idx_metric_period (metric_id, period_end_date_id)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS etl_company_status (
 cik CHAR(10) NOT NULL, scope_hash CHAR(64) NOT NULL,
 status VARCHAR(20) NOT NULL,
 retained_rows BIGINT NOT NULL DEFAULT 0,
 updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
 PRIMARY KEY (cik, scope_hash)
) ENGINE=InnoDB;

CREATE OR REPLACE VIEW v_financials AS
SELECT f.fact_id, c.cik, c.ticker, c.company_name,
 m.taxonomy, m.sec_tag, m.sec_label, m.canonical_metric,
 m.comparison_note, ds.full_date AS period_start,
 de.full_date AS period_end, f.fact_value, f.unit,
 fi.accession_number, fi.form, fi.filing_date,
 f.fiscal_year, f.fiscal_period, f.frame
FROM fact_financials f
JOIN dim_company c ON c.company_id=f.company_id
JOIN dim_metric m ON m.metric_id=f.metric_id
JOIN dim_filing fi ON fi.filing_id=f.filing_id
LEFT JOIN dim_date ds ON ds.date_id=f.period_start_date_id
JOIN dim_date de ON de.date_id=f.period_end_date_id;

-- One value per company, canonical metric, unit and period.
-- Lowest priority number wins; if a period appears in several filings, the newest filing
-- wins (restatements). source_tag shows which SEC tag supplied the number.
CREATE OR REPLACE VIEW v_metric_resolved AS
SELECT fact_id, company_id, ticker, company_name, canonical_id, canonical_name, tier, unit,
 period_start, period_end, fact_value, source_tag, priority,
 accession_number, form, filing_date, fiscal_year, fiscal_period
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
 JOIN dim_company c ON c.company_id = f.company_id
 JOIN bridge_metric_tag b ON b.metric_id = f.metric_id AND b.role = 'primary'
 JOIN dim_canonical_metric cm ON cm.canonical_id = b.canonical_id
 JOIN dim_metric m ON m.metric_id = f.metric_id
 JOIN dim_filing fi ON fi.filing_id = f.filing_id
 LEFT JOIN dim_date ds ON ds.date_id = f.period_start_date_id
 JOIN dim_date de ON de.date_id = f.period_end_date_id
) ranked
WHERE rn = 1;
-- WARNING: the view ranks every mapped fact (minutes on 2.5M rows). Do not query it directly or from
-- the app. The dashboard and checks read the stored annual table below instead.

-- Resolved ANNUAL facts, stored once so the dashboard does not rank 2M rows on every load.
-- Same rules as v_metric_resolved (lowest bridge priority, then newest filing), but the
-- annual/point-in-time filter runs BEFORE the ranking, which makes the build much cheaper.
-- Fill or refresh it with notebook Cell 13 (or Part B of SEC_make_facts_v3_scaled.sql)
-- after fact_financials or bridge_metric_tag change.
-- Key is (fact_id, canonical_id): the same fact can legitimately serve two canonical metrics.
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

-- Upgrade for tables created with the old key (fact_id only). The table is derived and small, so
-- this is quick. Skipped when the key already has two columns.
SET @pk_cols = (SELECT COUNT(*) FROM information_schema.STATISTICS
 WHERE TABLE_SCHEMA = 'sec_benchmark_test' AND TABLE_NAME = 'fact_metric_annual'
 AND INDEX_NAME = 'PRIMARY');
SET @ddl = IF(@pk_cols = 1,
 'ALTER TABLE fact_metric_annual DROP PRIMARY KEY, ADD PRIMARY KEY (fact_id, canonical_id)',
 'SELECT 1');
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

SET @has_idx = (SELECT COUNT(*) FROM information_schema.STATISTICS
 WHERE TABLE_SCHEMA = 'sec_benchmark_test' AND TABLE_NAME = 'fact_metric_annual'
 AND INDEX_NAME = 'idx_annual_company');
SET @ddl = IF(@has_idx = 0,
 'ALTER TABLE fact_metric_annual ADD INDEX idx_annual_company (company_id)',
 'SELECT 1');
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- Upgrade for tables created by schema v1 (which had two narrower indexes). Adds the two
-- composite indexes the app's per-selection queries use. The table is small, so this is quick.
-- The old idx_annual_ticker_metric and idx_annual_metric stay (harmless; drop them if you like).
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

-- Inspect these after running Python.
SELECT COUNT(*) AS stored_source_observations FROM fact_financials;
SELECT COUNT(*) AS loaded_companies FROM dim_company;
-- Unique company/tag/unit/period count, ignoring source filing versions:
-- SELECT COUNT(*) FROM (
--  SELECT DISTINCT company_id, metric_id, unit,
--   period_start_date_id, period_end_date_id FROM fact_financials
-- ) x;
-- SELECT ticker, COUNT(*) FROM v_financials GROUP BY ticker;

-- Metric dictionary and bridge checks (after the notebook loads descriptions and the bridge):
-- SELECT taxonomy, COUNT(*) AS tags, SUM(description IS NULL) AS no_description,
--  SUM(is_deprecated) AS deprecated FROM dim_metric GROUP BY taxonomy;
-- SELECT cm.canonical_name, cm.tier, COUNT(*) AS mapped_tags
--  FROM bridge_metric_tag b JOIN dim_canonical_metric cm USING (canonical_id)
--  GROUP BY cm.canonical_name, cm.tier ORDER BY cm.tier, cm.canonical_name;
-- Which tag does each company use for Revenue?
-- (reads the stored table; do not run this against v_metric_resolved, which ranks every fact)
-- SELECT r.ticker, r.source_tag, MIN(r.period_end) AS first_period,
--  MAX(r.period_end) AS last_period, COUNT(*) AS periods
--  FROM fact_metric_annual r
--  WHERE r.canonical_name = 'Revenue'
--  GROUP BY r.ticker, r.source_tag ORDER BY r.ticker, first_period;
