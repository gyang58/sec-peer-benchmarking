# ICE Peer Benchmarking: SEC data warehouse + Boardroom Brief

A decision-support app for executives at Intercontinental Exchange (ICE). It compares ICE
with ~100 financial companies (exchanges, data providers, payments, brokers, asset
managers, banks) using every financial fact the companies reported to the SEC since 2009.

- **Dashboard:** executive charts from a MySQL star schema on AWS RDS. The charts cover
  revenue growth, gross margin, free cash flow, and acquisitions vs. buybacks and dividends.
  Each one compares the chosen companies with the median of all companies. A metric
  explorer covers all 60 standardised metrics.
- **Boardroom Brief:** a chat assistant. Each answer combines numbers from the warehouse
  (`[Data]`, from a SQL query chosen from the question) with cited passages from SEC filings
  (`[Source N]`, retrieved from a Qdrant vector database).
- **Integration:** a chat answer can open its companies and years in the Dashboard, and every
  Dashboard chart can send a "why?" question to the chat.

---

## Repository layout

```
.
├── README.md                     this file
├── requirements.txt              Python packages for the app and the pipeline
├── .streamlit/
│   └── secrets.toml.example      template for keys and the database connection (copy, don't commit)
├── sql/
│   ├── sec_benchmark_schema_v4_scaled.sql   STEP 1: creates the schema (tables, views, indexes)
│   ├── SEC_make_facts_v3_scaled.sql         SQL version of the fact + annual loads, and checks
│   └── maintenance/                         only for a database built with older versions
│       ├── sec_benchmark_upgrade_v1_scaled.sql
│       └── add_cost_of_revenue_v1.sql
├── pipeline/
│   ├── sec_extract_load_v3_scaled.ipynb     STEP 2: extract from the SEC API, transform, load
│   └── ice_gross_profit.py                  where ICE's gross-profit figures come from (optional)
├── data_collection/           SEC filing downloads and manifests
├── extraction/                EMR Spark extraction and MongoDB loading
├── rag/                       chunking, embedding and Qdrant loading
└── app/
    ├── ice_rds_app_v8.py         STEP 3: the Streamlit app
    ├── sql_agent_v7.py           question -> SQL template (keyword rules, or optionally an LLM)
    ├── chat_charts_v3.py         SQL result -> Altair chart (line, bar, pie, scatter, ...)
    ├── companies_v1.py           companies, peer groups, ticker matching, colours
    ├── qdrant_search.py          filing search (embeddings + Qdrant filters)
    └── test_integration_v6.py    offline tests (no database, keys or network needed)
```

File names carry version numbers because the team kept every iteration. The versions in
this repo are the final ones.

## Architecture

```
SEC Company Facts API (XBRL JSON, ~106 companies)
        │  pipeline notebook: download → validate → hash each observation (source_key)
        ▼
MySQL 8 on AWS RDS — schema sec_benchmark_test (star schema)
   stg_sec_financials ──► fact_financials (~2.5M facts)
   dim_company · dim_metric (5,864 SEC tags) · dim_filing · dim_date
   dim_canonical_metric (60 metrics) ◄── bridge_metric_tag (75 tag→metric mappings, by priority)
        │  one resolved value per company / metric / period (lowest tag priority, newest filing)
        ▼
   fact_metric_annual (~106k annual rows: what the app reads)
        │
        ▼
Streamlit app ── Dashboard (Altair charts, peer medians)
            └── Boardroom Brief ── sql_agent (SQL templates on fact_metric_annual) ─► [Data]
                                └─ qdrant_search (SEC filing chunks, bge-small embeddings) ─► [Source N]
                                └─ OpenAI (answer written only from [Data] + [Source N])
```

Key design choices:
- **Every SEC tag is kept.** `dim_metric` has one row per original tag. Comparability comes
  from the bridge table, which maps several tags to one canonical metric with a priority
  order (for example, four revenue tags with different definitions). Alternative tags are
  never added together.
- **Restatements are handled.** The same period appears in many filings. The newest filing
  wins.
- **Annual table.** `fact_metric_annual` stores the resolved annual values once, so the app
  never ranks 2.5M rows at query time.
- **Read-only app.** The app never writes to the database. SQL written by the AI is checked
  to be a single read-only `SELECT`, gets a 10-second time limit and returns at most 2,000
  rows.

## Requirements

- Python 3.11 or newer (developed on Python 3.14)
- MySQL 8 (AWS RDS or a local MySQL 8 server) and MySQL Workbench (or any SQL client)
- Enough RAM to hold ~2.5M rows in pandas for the full 106-company load (the quick 12-company
  run needs far less)
- Optional, for Boardroom Brief only: an OpenAI API key and a Qdrant collection of SEC filing
  chunks (see [RAG pipeline](#rag-pipeline-filings--mongodb--qdrant)). The Dashboard works
  without them.

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

## Configuration

Nothing secret is stored in the code.

**App:** copy `.streamlit/secrets.toml.example` to `.streamlit/secrets.toml` and fill it in.
Do this either in this repo or in `~/.streamlit/`. `.gitignore` already excludes the real file.

**Notebook:** set environment variables before starting Jupyter. Any you leave out are asked
for interactively.

| Variable | Used by | Example |
|---|---|---|
| `DB_HOST` | notebook, app | `your-db.xxxxxxxx.us-east-1.rds.amazonaws.com` or `localhost` |
| `DB_PORT` | notebook | `3306` |
| `DB_USER` | notebook, app | `admin` |
| `DB_PASSWORD` | notebook, app | *(your password)* |
| `DB_NAME` | app | `sec_benchmark_test` |
| `SEC_USER_AGENT` | notebook | `Jane Doe jane.doe@school.edu` (the SEC requires a name and e-mail) |
| `OPENAI_API_KEY` | app (chat) | `sk-...` |
| `QDRANT_URL`, `QDRANT_API_KEY` | app (chat) | Qdrant Cloud cluster URL and key |

```bash
export DB_HOST=... DB_USER=admin DB_PASSWORD=... SEC_USER_AGENT="Jane Doe jane@school.edu"
# Windows PowerShell:  $env:DB_HOST="..."; $env:DB_PASSWORD="..."; ...
```

## Recreate the warehouse from scratch

Every step is safe to re-run. Each one only inserts rows that are not there yet. Nothing is
dropped or truncated, and every writing notebook cell first checks it is connected to
`sec_benchmark_test`.

### Quick run (recommended for grading): 12 companies

The 12 "focus peers" are the companies the Dashboard opens with. They are about 1/9 of the
data, so downloading and loading are much faster than the full run.

1. **Schema.** In MySQL Workbench, open `sql/sec_benchmark_schema_v4_scaled.sql` and run the
   whole file (Ctrl+Shift+Enter).
2. **Load.** Open `pipeline/sec_extract_load_v3_scaled.ipynb`, starting Jupyter from the
   `pipeline/` folder.
   - In **Cell 3b**, uncomment the `backfill_tickers = [...]` line with the 12 focus peers.
   - Then run every cell top to bottom (*Run All*). The notebook downloads, validates,
     loads dimensions and staging, builds the bridge, and then runs:
     - **Cell 10b**: staging → `fact_financials`
     - **Cell 13**: `fact_metric_annual`
     - **Cells 11–12**: read-only checks
3. **App.** See [Run the app](#run-the-app).

With 12 companies, the Dashboard's "median of all companies" lines are medians of those 12.

### Full run: all ~106 companies (~2.5M facts)

Same steps, with `backfill_tickers = []` in Cell 3b. Notes:

- **Cell 4** downloads ~2.57M observations from the SEC, pausing between requests to respect
  the SEC's rate limit.
- **Cell 10b** is the long step. The original single-transaction version of this load took
  about a day on our RDS instance. Cell 10b commits one company at a time and prints progress.
  If it stops (timeout, laptop sleeps), run it again: it continues where it left off.
- **Instead of Cells 10b and 13**, you can run Parts A and B of
  `sql/SEC_make_facts_v3_scaled.sql` in Workbench. They are the same statements, run as one
  large transaction each. Part C of that file has extra checks that are useful either way.

Expected results of our full build:

| What | Value |
|---|---|
| Companies | 106 |
| SEC tags in `dim_metric` | 5,864 |
| Observations extracted / in staging | ~2.57M |
| Canonical metrics / bridge rows | 60 / 75 |
| `fact_metric_annual` | ~106k rows |

Exact counts change as companies file new reports.

## Run the app

```bash
streamlit run app/ice_rds_app_v8.py
```

A browser tab opens at `http://localhost:8501`. If the database fields in the sidebar are
empty, open **Database connection** and enter them, then click **Refresh data**.

Things to try:
1. **Dashboard → Revenue growth:** the selected companies against the dashed all-company
   median.
2. **Dashboard → Gross profit margin:** ICE's value comes from its custom XBRL tag (see
   `pipeline/ice_gross_profit.py`). CME has no cost-of-revenue line, so it is listed as
   missing.
3. **Ask Boardroom Brief why** under any chart. The chat opens with a question about that
   view.
4. **Boardroom Brief:** "Compare net margins for ICE and CME since 2022". Open *Data and
   SQL* to see the exact query.
5. **Open … in the Dashboard** under a chat chart. The sidebar switches to that answer's
   companies and years.

**Numbers & chart** setting in Boardroom Brief:
- *Keywords (no AI)*: matches the question to one of 9 tested SQL templates.
- *Keywords, then AI* (default): tries the keyword rules first and uses one LLM call only when they
  find nothing.
- *AI plans / writes SQL*: the model chooses a template or writes its own read-only query.

**Qdrant collections** for Boardroom Brief:
- `filings_fixed`: the 12 focus peers, all forms, 2009–2026.
- `filings_others`: other companies' latest three 10-Ks, with payload stored on disk.

The team deleted `filings_section` after the A vs. B chunking comparison. See the [results](rag/README.md#results).
After the SQL runs, the biggest moves in the numbers (e.g. ICE's 2020 and 2023 investing
outflows) each get a targeted filing search limited to that company and fiscal year
(`focus_search_v1.py`), so the excerpts explain the figures rather than just sounding like
the question. Companies with no filings in the collection are named under the answer; their numbers still
come from the warehouse.

## Tests

```bash
cd app
python test_integration_v6.py
```

It runs in about a second and needs no database, keys or network. An in-memory SQLite copy of
`fact_metric_annual` stands in for MySQL. It checks:
- ticker and metric matching against the real list of 60 metrics
- every SQL template
- balance-sheet handling (10-Q year ends, August fiscal years)
- the gross margin, free cash flow and capital-allocation templates
- the AI-planner paths (including rejection of unsafe or slow SQL)
- chart selection

It should end with `All integration checks passed.` If Altair is installed, it also builds
every chart type.

## Updating an existing database (no reload)

These steps only add data; nothing already loaded is rebuilt.

- **Add companies:** put their tickers in Cell 3b. Then run Cells 4, 5, 6, 6b, 7, 8, 10b and
  13 (and Cell 10 if they bring new SEC tags).
- **Change a tag mapping:** edit `MAPPING` in Cell 6b and run Cell 10. Then set
  `rebuild_tickers = [...]` in Cell 13 for the affected companies.
- **Database built before Cost of Revenue was mapped:** run
  `sql/maintenance/add_cost_of_revenue_v1.sql` once.
- **Database built with schema v1/v2:** run `sql/maintenance/sec_benchmark_upgrade_v1_scaled.sql`
  once (seconds; fixes the `fact_metric_annual` key and adds indexes).

## AWS deployment

**Database: Amazon RDS for MySQL 8**
1. RDS console → *Create database* → MySQL 8.0. Choose an instance size and storage that fit
   ~2.5M fact rows plus indexes (the quick 12-company run needs far less).
2. Set the master user (`admin`) and password. These become `DB_USER` / `DB_PASSWORD`.
3. Connectivity: allow inbound TCP 3306 from your IP or VPN range in the instance's security
   group. Our instance was only reachable through the university VPN.
4. Copy the endpoint into `DB_HOST`. Then follow
   [Recreate the warehouse](#recreate-the-warehouse-from-scratch).

**Vector database:** Qdrant Cloud, hosted on AWS (us-east-1). The active collections are
`filings_fixed` and `filings_others`. Embeddings are `BAAI/bge-small-en-v1.5` (384-dimensional, cosine).

**App:** Streamlit runs on a laptop that connects to RDS and Qdrant Cloud. To host it on AWS
instead:
1. Launch an EC2 instance and install Python and `requirements.txt`.
2. Copy `secrets.toml` to the instance.
3. Run `streamlit run app/ice_rds_app_v8.py --server.port 8501` and open 8501 in the security
   group.
4. Add the EC2 instance's security group to the RDS inbound rules.

**Differences between test and production:**
- The team first built a 4-company prototype schema (`ice_project`) and then scaled up to
  `sec_benchmark_test` (106 companies, ~2.5M facts).
- At that scale, the full-table ranking view `v_metric_resolved` became too slow for
  interactive use. The stored `fact_metric_annual` table and its indexes replaced it.

## Data sources

- **SEC Company Facts API:** `https://data.sec.gov/api/xbrl/companyfacts/CIK##########.json`
  and the ticker lookup `https://www.sec.gov/files/company_tickers.json`. Public; requires a
  User-Agent with a contact e-mail.
- **SEC Financial Statement Data Sets:**
  <https://www.sec.gov/dera/data/financial-statement-data-sets>. Used only by
  `pipeline/ice_gross_profit.py` to read ICE's custom gross-profit tag, which the Company Facts
  API leaves out.
  - Its results (ICE, 2020–2025) are stored in `GROSS_PROFIT_SUPPLEMENT` in
    `app/sql_agent_v7.py`, so the app does not need the downloaded files.
  - To refresh them, download the quarterly zips into `pipeline/fsds_zips/` and run
    `python ice_gross_profit.py` from `pipeline/`.
- **SEC filings (10-K, 10-Q, 8-K text):** used for the Boardroom Brief retrieval (see below).

## RAG pipeline (filings → MongoDB → Qdrant)

1. [Data collection](data_collection/README.md) downloads SEC filings to S3 and prepares the manifests.
2. [Extraction](extraction/README.md) parses filing text with EMR Spark, loads about 5,703
   documents into MongoDB, and exports them as JSON Lines.
3. [RAG](rag/README.md) chunks and embeds the exported documents, then loads them into Qdrant.

## Known limitations

- **Accounting differences.** Companies define revenue differently (for example, exchanges
  that report revenue net of transaction-based expenses). The charts flag these definitional
  differences, but they cannot remove them.
- **Missing metrics for some companies.** Banks and brokers often report no Operating
  Income or Cost of Revenue, so they are missing from those charts.
- **The newest fiscal year may be missing.** It has no 10-K until early in the following
  year. Chat queries automatically move to the latest year that has data.
- **Short tickers in chat.** One- and two-letter tickers (C, V, MA) are only recognised when
  written in capitals, so words like "c-suite" are not mistaken for companies.
