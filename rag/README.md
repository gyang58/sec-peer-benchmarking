# ICE Peer Benchmarking — Data Collection, S3 and RAG Retrieval

Owner: Bo Yang (byang74). This README covers the SEC data pulls, the filing downloads to S3, the four
executive charts in the Streamlit app, and the chunking / embedding / Qdrant retrieval layer of the RAG
assistant. Spark extraction on EMR (Suwilanji), the MySQL warehouse (Alvia, Grace) and the Streamlit app
(Grace, Suwilanji) have their own instructions.

**No credentials are stored in any file.** AWS, Qdrant and database credentials are read from environment
variables (see Setup).

---

## 1. What this part produces

| Output | Where | Size |
|---|---|---|
| Raw 10-K / 10-Q / 8-K filings, 106 companies, 2009–2026 | `s3://ice-peer-filings-emory-byang74/raw_106/{ticker}/{form}/{filing_date}.html` | 29,277 filings |
| Filing manifest (one row per filing, with period of report) | `s3://ice-peer-filings-emory-byang74/manifest_all.csv` | 29,277 rows |
| ICE 2009–2013 filings under ICE's old CIK (1174746) | listed in `manifest_ice_old.csv` (files in `raw_106/ICE/`) | 81 filings |
| 8-K exhibits (EX-99.x press releases, EX-2.1 deal agreements), 12 focus peers | `s3://ice-peer-filings-emory-byang74/exhibits_12/{ticker}/...` + `manifest_exhibits.csv` | 1,460 exhibits from 1,977 8-Ks |
| Financial Statement Data Sets extract (ICE, CME, NDAQ, CBOE) | `financials_long.csv`, `financials_wide.csv` | 392 facts |
| ICE gross-profit supplement (custom XBRL tag) | `gross_profit_supplement.csv` | 2020–2025 |
| Qdrant collection `filings_fixed`, strategy B (the app's search index) | Qdrant Cloud, AWS us-east-1 | 49,171 chunks |
| Qdrant collection `filings_others`: the other 90 companies, latest three 10-Ks (Items 1, 1A, 7), strategy B, chunk text on disk | Qdrant Cloud, AWS us-east-1 | 48,145 chunks from 751 sections |

The 12 focus peers (RAG scope) are ICE plus its 11 direct competitors that file with the SEC:
ICE, CME, NDAQ, CBOE (exchanges); SPGI, MCO, MSCI, FDS, TW, MKTX (fixed income and data);
BLND, NCNO (mortgage technology). These are covered in depth (10-K, 10-Q, 8-K and exhibits, 2009–2026)
in `filings_fixed`. The other companies get a lighter layer in `filings_others`: their latest three 10-Ks
(Items 1, 1A and 7). C, MS and SYF use a non-standard 10-K layout, so no sections were extracted and a
search for them returns no excerpts; FLY is excluded (see Known issues). All 106 companies are used in the
financial dashboard.

---

## 2. Setup

```bash
# data collection scripts (folder: WelcomeScreen)
pip install requests pandas boto3

# RAG scripts (folder: ice_rag) - uses uv and pyproject.toml
uv sync        # or: pip install qdrant-client sentence-transformers transformers pandas
```

Credentials, set in the terminal only (never in code, notebooks or the team doc):

```bash
# AWS (Emory account temporary credentials, copied from the AWS access portal)
export AWS_ACCESS_KEY_ID=...
export AWS_SECRET_ACCESS_KEY=...
export AWS_SESSION_TOKEN=...

# Qdrant Cloud
export QDRANT_URL="https://<cluster-id>.us-east-1-1.aws.cloud.qdrant.io:6333"
export QDRANT_API_KEY=...
```

The SEC requires a User-Agent with a name and email on every request; the scripts send one and stay
under the SEC's limit of 10 requests per second (0.15 s pause, retries with back-off).

---

## 3. Data collection (folder `WelcomeScreen`)

Run in this order. Every download script is resumable: files already on disk are skipped, and the
manifest is saved as it goes, so a dropped connection only means running the script again.

| # | Script | What it does | Run |
|---|---|---|---|
| 1 | `edgar_fetcher_all.py` | Downloads every 10-K, 10-Q and 8-K since 2009-01-01 for the 106 companies from SEC EDGAR into `raw/`, reading the SEC's older filing pages for large filers. Also downloads filings under old CIKs for companies that re-registered (BLK, APO). Writes `manifest_all.csv`. | `python edgar_fetcher_all.py` then `aws s3 sync raw s3://ice-peer-filings-emory-byang74/raw_106/` |
| 2 | `add_report_date.py` | Adds `report_date` (the SEC "period of report") to every manifest row, so Spark sets fiscal_year correctly for non-December fiscal years (e.g. FactSet, nCino). | `python add_report_date.py` |
| 3 | `add_ice_old_cik.py` | Adds ICE's 2009–2013 filings from its pre-NYSE-merger CIK (1174746) to `raw/ICE/` and `manifest_all.csv`; writes `manifest_ice_old.csv` with only the new rows. | `python add_ice_old_cik.py` |
| 4 | `fetch_exhibits.py` | For every 8-K of the 12 focus peers, reads the EDGAR index page and downloads EX-99.x and EX-2.1 exhibits (skips PDFs and images). Writes `manifest_exhibits.csv`. | `python fetch_exhibits.py` |
| 5 | `fix_exhibit_manifest.py` | Puts `manifest_exhibits.csv` in the original column format (adds 8-K item codes, renames `exhibit_url` to `source_url`). | `python fix_exhibit_manifest.py` |
| 6 | Upload | | see below |

```bash
aws s3 sync raw s3://ice-peer-filings-emory-byang74/raw_106/
aws s3 sync exhibits s3://ice-peer-filings-emory-byang74/exhibits_12/
aws s3 cp manifest_all.csv      s3://ice-peer-filings-emory-byang74/manifest_all.csv
aws s3 cp manifest_ice_old.csv  s3://ice-peer-filings-emory-byang74/manifest_ice_old.csv
aws s3 cp manifest_exhibits.csv s3://ice-peer-filings-emory-byang74/manifest_exhibits.csv
```

Earlier and supporting scripts:

- `edgar_fetcher.py`: first version (ICE, CME, NDAQ, CBOE since 2023, 233 filings); `SAVE_TO_S3 = True` writes straight to S3.
- `edgar_fetcher_emr.py`, `run.sh`: EMR version of step 1 (custom JAR step via `script-runner.jar`). The Emory account terminated the cluster automatically, so the full download was run locally and synced to S3; the scripts are kept for reference.
- `fetch_8k_exhibits.py`: first exhibit downloader (4 companies), which defined the manifest format.
- `fsds_peer_financials.py`: reads the SEC Financial Statement Data Sets (quarterly `sub.txt` + `num.txt`) and extracts 8 metrics for ICE, CME, NDAQ and CBOE into `financials_long.csv` / `financials_wide.csv`. Set `DOWNLOAD = True` to download the quarterly zips first.
- `find_tags.py`: finds which XBRL tag a company uses for a metric (e.g. Cboe reports revenue as `RevenueFromContractWithCustomerIncludingAssessedTax`).
- `ice_gross_profit.py`: extracts ICE's custom tag `RevenuesLessTransactionBasedExpenses` (not in the Company Facts API) into `gross_profit_supplement.csv`, used for ICE's gross margin.

**S3 access.** The bucket keeps Block Public Access on. Teammates in other AWS accounts get read-only
access through a bucket policy that names their account (cross-account grants are not affected by
Block Public Access).

---

## 4. Executive charts (Streamlit)

`project_overview.py` holds the four overview tabs imported by `ice_rds_app_v3_scaled.py`:

| Tab | Chart |
|---|---|
| Revenue growth | ICE's year-over-year revenue growth vs. the peer median |
| Gross profit margin | Calculated as (Revenue − Cost of Revenue) / Revenue, falling back to the ICE supplement or the reported Gross Profit tag; companies that don't report cost of revenue (e.g. CME) are shown as not reported |
| Free cash flow | Free cash flow margin ranking across peers |
| Acquisitions vs. shareholder returns | Cash spent on acquisitions vs. buybacks and dividends |

The data comes from the MySQL warehouse (`fact_metric_annual`, `v_metric_resolved`) through
`load_annual()`. Cost of revenue needs these tag mappings: `CostOfRevenue`, `CostOfGoodsAndServicesSold`,
`CostOfServices` → "Cost of Revenue".

---

## 5. RAG retrieval layer (folder `ice_rag`)

Input: the section documents Spark extracts on EMR (one JSON document per line, the same documents
that are loaded into MongoDB). Output: the Qdrant collection the Streamlit chatbot searches.

| Script | What it does |
|---|---|
| `chunk_filings.py` | Cleans section text and splits it two ways: **A** structure-aware (stays inside a section, breaks at sub-headings, ~380 tokens) and **B** fixed-size (400-token windows, 60-token overlap). Prepends a context header (company, form, period, section) to each chunk before embedding, and tags every chunk with a `section_group` (results / strategy / risks / deals / events / other). |
| `load_qdrant.py` | Embeds chunks with `BAAI/bge-small-en-v1.5` (384 dimensions, cosine, normalized) and upserts them into a Qdrant collection, with payload indexes on ticker, form, section, section_group, year and filing date. Re-running overwrites instead of duplicating. `--on-disk-payload` keeps chunk text on disk (vectors and indexes stay in memory). |
| `qdrant_search.py` | Shared settings and the `search()` function the app imports. Routes each company to the right collection (the 12 focus peers to `filings_fixed`, everyone else to `filings_others`; with no company selected it searches both and keeps the best k), and searches each selected company separately and merges, so one company can't take every result. Helpers: `years_in_question()` (year filter from the question) and `sections_for_question()` (section routing). |
| `eval_chunking.py` | Scores retrieval on `eval_questions.json`: hit@1, hit@3, hit@5, hit@10 and MRR, with and without a company filter. `--only B` scores the fixed-size collection only. Writes `eval_results.csv`. |
| `eval_questions.json` | 43 test questions: 24 single-company and 6 comparisons on the first 4 companies, 1 per newer peer (8), and 5 from 2009–2015 with year ranges. |
| `check_questions.py` | Confirms every answer phrase actually appears in that company's filings before scoring. |
| `make_company_names.py` | Writes `company_names.csv` (ticker, name) from the SEC's company list, so chunk headers use real company names for companies outside the 12. |
| `show_results.py` | Prints the passages returned for a test question or your own question (`--ask "..." --ticker ICE`). |

Run (full load of the 12 focus peers, in priority order so the app works after the first batch):

```bash
aws s3 cp s3://general-bucket-792026110311-us-east-1-an/ice-processed-suwi/processed_106/all_sections.jsonl focus_sections.jsonl
uv run python check_questions.py focus_sections.jsonl
uv run python chunk_filings.py focus_sections.jsonl --out-prefix focus

# split: 1 = 10-K/10-Q, 2 = 8-K exhibits, 3 = 8-K text
python3 -c "
import json
out = {1: open('focus_p1.jsonl', 'w'), 2: open('focus_p2.jsonl', 'w'), 3: open('focus_p3.jsonl', 'w')}
for line in open('focus_fixed.jsonl'):
    p = json.loads(line)['payload']
    k = 1 if p['form'] in ('10-K', '10-Q') else (2 if str(p['section']).upper().startswith('EX-') else 3)
    out[k].write(line)
"
uv run python load_qdrant.py focus_p1.jsonl --collection filings_fixed --recreate
uv run python load_qdrant.py focus_p2.jsonl --collection filings_fixed
uv run python load_qdrant.py focus_p3.jsonl --collection filings_fixed

# strategy A at full scale, for the comparison (chunk text kept on disk to save memory);
# deleted after the comparison to make room for filings_others
uv run python load_qdrant.py focus_section.jsonl --collection filings_section --recreate --on-disk-payload

uv run python eval_chunking.py          # both strategies; --only B for the fixed-size one only
```

The other companies (latest three 10-Ks each), in their own collection:

```bash
aws s3 sync s3://general-bucket-792026110311-us-east-1-an/ice-processed-suwi/processed_106/others_10k/docs/ others_docs/
cat others_docs/part-* > others_sections.jsonl
python make_company_names.py others_sections.jsonl        # company_names.csv from the SEC company list
uv run python chunk_filings.py others_sections.jsonl --out-prefix others
uv run python load_qdrant.py others_fixed.jsonl --collection filings_others --recreate --on-disk-payload
```

Adding more documents later (new exhibits, ICE 2009–2013, patched sections): chunk the new file and
load it **without** `--recreate`, so existing chunks stay.

```bash
uv run python chunk_filings.py new_sections.jsonl --out-prefix extra
uv run python load_qdrant.py extra_fixed.jsonl --collection filings_fixed
```

Using it from the app:

```python
from qdrant_search import get_client, get_model, search, years_in_question, sections_for_question

q = "Why did CME's technology expenses increase in 2026?"
hits = search(get_client(), get_model(), q, tickers=["CME"], k=5,
              **years_in_question(q), **sections_for_question(q))
for h in hits:
    print(h["score"], h["ticker"], h["form"], h["filing_date"], h["sec_url"], h["text"][:200])
```

### Results

Correct passage within the top N results (company filter on). A = structure-aware, B = fixed-size.

| Test | Data | Strategy | hit@1 | hit@3 | hit@5 | hit@10 | MRR |
|---|---|---|---|---|---|---|---|
| Sample, 30 questions | 4 companies, 2023–2026 | A (7,262 chunks) | 30% | 47% | | | |
| | | B (6,123 chunks) | 33% | 60% | | | |
| Full scale, 43 questions | 12 companies, 2009–2026 | A (59,099 chunks) | 51% | 56% | 58% | 63% | 0.55 |
| | | B (49,171 chunks) | 47% | 60% | 70% | 74% | 0.58 |
| Full scale, 37 single-company questions | | A | 54% | 59% | 62% | 68% | 0.58 |
| | | B | 54% | 68% | 76% | 81% | 0.63 |

- Strategy A's collection was deleted after this comparison; its ranks are saved in `eval_results_AvsB_fullscale.csv`.
- B finds the right passage more often at every cutoff from top 3 up, and the app returns 5 results, where B leads 70% to 58%. B (`filings_fixed`) stays the app default. A puts the answer first slightly more often (51% vs. 47%), mainly on short, specific questions about acquisitions.
- All 5 historical questions with a year filter ranked first with both strategies. On the original 30 questions (no year filter), B's hit@3 fell from 60% to 50% at 8× the data, because filings repeat similar text every year. Passing year and section filters from the app addresses this.
- k = 5: for B, going from 5 to 10 results adds only 4 points.
- Comparisons across companies are the weakest case (33% at top 5 for both).

### Memory and scaling

With `filings_fixed` (49,171 chunks, payload in memory) plus a second ~50,000-chunk collection with its
payload on disk, the free cluster used about 0.4 GiB of its 1 GiB of RAM (about 0.5 GiB at peak while
loading). Qdrant recommends staying under 80% of RAM, so there is room for roughly the same again at most.
Full depth for all 106 companies (about 39,000 sections, several hundred thousand chunks) would not fit:
it would need the embedding step run as a Spark job on EMR and a larger Qdrant cluster, or vectors on
disk with scalar quantization.

---

## 6. Known issues

- `FLY` in the 106-company list resolves to Firefly Aerospace (CIK 1860160), not Flywire (`FLYW`). Its filings are excluded from processing.
- Spark extraction matched ~97% of sections; MSCI's 10-K MD&A (10 years) and some Tradeweb MD&A are missing and will be added as extra documents.
- 10-K/10-Q tables are replaced by placeholders during extraction, so segment figures are searchable only through press-release exhibits.
