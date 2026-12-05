# SEC filing extraction

## Purpose

Extract searchable text from SEC 10-Ks, 10-Qs, 8-Ks, and 8-K exhibits, then stage the documents in MongoDB for the Boardroom Brief retrieval pipeline.

## Pipeline

```text
S3 raw HTML -> EMR Spark extract_spark.py -> S3 JSON Lines docs/ + report/
-> load_to_mongo.py -> MongoDB gp_database.gp_collection
-> export_samples.py all_sections.jsonl -> rag/ chunking + Qdrant
```

## Files

| File | What it does | Where it runs |
|---|---|---|
| `extract_spark.py` | Reads an S3 manifest, extracts text, and writes document and report JSON Lines | EMR Spark |
| `load_to_mongo.py` | Reads downloaded Spark document partitions and upserts them into MongoDB | EC2 |
| `load_exhibits.py` | Parses 8-K exhibits and writes them to MongoDB when run with `--write` | EC2 |
| `final_extract.py` | Runs the original single-instance extraction and MongoDB load | EC2 |
| `export_samples.py` | Exports MongoDB documents to `all_sections.jsonl` | EC2 with MongoDB access |
| `debug_sections.py` | Diagnoses section matching for a ticker and form using an S3 manifest | EMR primary node or an AWS-configured laptop |
| `install_packages.sh` | Installs `beautifulsoup4`, `lxml`, `boto3`, and `pandas` | EMR bootstrap |
| `scenarios.py` | Estimates document and chunk counts for retrieval scenarios | Laptop with pandas |
| `manifest_batch1.csv`, `manifest_old_test.csv` | Input lists for the first batch and the older-filing test | Upload to S3 for Spark |
| `manifest_focus_all.csv`, `manifest_others_10k.csv`, `manifest_fix.csv` | Inputs for the focus peers, other companies' 10-Ks, and the heading-fix rerun | Upload to S3 for Spark |

Documents include `_id` (accession plus section, or `accession_EXtype` for exhibits), `ticker`, `form`, `fiscal_year`, `fp`, `section`, `section_title`, `text`, `items`, `is_exhibit`, `exhibit_url`, `source_s3_path`, `filing_date`, `accession_number`, and `cik`.

## Setup

Use EMR `emr-7.3.0` with Hadoop and Spark. The project used `m5.xlarge` instances with one primary node, two core nodes, one task node, and 25 GB of root EBS storage. Configure `install_packages.sh` as the bootstrap script. EMR uses the cluster role for S3 access. A laptop uses AWS environment variables. Keep credentials out of repository files.

## Run steps

On the EMR primary node:

```bash
B=s3://general-bucket-792026110311-us-east-1-an/ice-processed-suwi
hadoop fs -put -f extract_spark.py $B/scripts/
spark-submit $B/scripts/extract_spark.py <manifest csv on S3> $B/processed_106/<run name>
```

On EC2, set `B` to the same S3 prefix and substitute the run name:

```bash
aws s3 cp $B/processed_106/<run>/docs/ <run>_docs/ --recursive
python3 load_to_mongo.py <run>_docs
python3 export_samples.py
```

Use `report/` to review filing-level outcomes. Pass `all_sections.jsonl` to the chunking workflow in `rag/`.

## Results

| Run | Manifest | Filings | Documents or sections recovered | Match rate |
|---|---|---:|---:|---:|
| Focus peers | `manifest_focus_all.csv` | 2,614 | 3,377 | 97% |
| ICE, 2009-2013 | `manifest_ice_old.csv` | 81 | 105 | 99% |
| 8-K exhibits | `manifest_exhibits.csv` | 1,460 | 1,453 | 99.5% |
| Other companies, latest three 10-Ks | `manifest_others_10k.csv` | 279 | 751 | 90% |
| Heading-fix rerun | `manifest_fix.csv` | 23 | 17 MD&A sections recovered | — |

MongoDB contained about 5,703 documents. The first Spark batch processed 670 filings in about two minutes.

## Fixes and known gaps

- The `SEP` pattern accepts mixed punctuation such as Tradeweb's `ITEM 2. —`. The MSCI fix matches `quantitat` and falls back to Item 8 to handle the line-broken heading. Short S&P Global heading tables are kept as text, and MarketAxess headings split into `I` and `tem` are rejoined.
- The parser detects plain-text filings and strips hidden XBRL. A signed S3 client using the cluster role resolved the `botocore` conflict.
- 10-Q Item 5 is often absent, as expected. Eight individual sections are missing across the focus peers. Citigroup, Morgan Stanley, and Synchrony use nonstandard 10-K layouts outside the current coverage.
- The extractor removes tables from 10-K and 10-Q text. Exhibits retain tables as rows with cells separated by ` | `.

## Production vs. prototype

The prototype ran `final_extract.py` on one EC2 instance and produced 307 documents for four companies. The scaled workflow distributes extraction across EMR Spark, stages document and report outputs in S3, and loads the documents into `gp_database.gp_collection` before export to RAG.
