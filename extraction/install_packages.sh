#!/bin/bash
# EMR bootstrap action: runs on EVERY node when the cluster starts,
# so Spark workers can import BeautifulSoup, lxml and boto3.
sudo python3 -m pip install beautifulsoup4 lxml boto3 pandas
