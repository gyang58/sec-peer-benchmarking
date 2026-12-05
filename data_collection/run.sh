#!/bin/bash
# ICE peer benchmarking project - EMR step: download all filings since 2009 into S3
# Bo Yang
# Started by the EMR "Custom JAR" step with script-runner.jar.
set -e
cd /home/hadoop

echo "=== 1. getting the download script from S3"
aws s3 cp s3://ice-peer-filings-emory-byang74/scripts/edgar_fetcher_emr.py .

echo "=== 2. installing Python packages"
python3 -m pip install --user --quiet requests boto3

echo "=== 3. downloading all filings from SEC EDGAR (several hours)"
python3 -u edgar_fetcher_emr.py
