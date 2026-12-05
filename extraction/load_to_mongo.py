"""
load_to_mongo.py — load the Spark output (JSON Lines) into MongoDB, in batches.

Run on your EC2 after downloading the Spark output:
    aws s3 cp s3://YOUR-BUCKET/processed_106/batch1/docs/ batch1_docs/ --recursive
    python3 load_to_mongo.py batch1_docs

Upserts by _id (same as replace_one(..., upsert=True) in final_extract.py), so
rerunning it never creates duplicates. Writes 1,000 documents per round trip.
"""
import glob
import json
import sys

import pymongo
from pymongo import ReplaceOne

MONGO_HOST = '10.99.13.136'   ## using EC2 Private IPv4 addresses for AWS@Emory
MONGO_PORT = 27017
MONGO_DB_NAME = "gp_database"
MONGO_COLLECTION_NAME = "gp_collection"
BATCH = 1000

folder = sys.argv[1] if len(sys.argv) > 1 else "batch1_docs"
client = pymongo.MongoClient(f"mongodb://{MONGO_HOST}:{MONGO_PORT}/")
collection = client[MONGO_DB_NAME][MONGO_COLLECTION_NAME]
print("Documents before:", collection.count_documents({}))

ops, total = [], 0
for path in sorted(glob.glob(f"{folder}/part-*")):
    with open(path, encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            doc = json.loads(line)
            ops.append(ReplaceOne({"_id": doc["_id"]}, doc, upsert=True))
            if len(ops) == BATCH:
                collection.bulk_write(ops, ordered=False)
                total += len(ops)
                print(f"  {total:,} documents written")
                ops = []
if ops:
    collection.bulk_write(ops, ordered=False)
    total += len(ops)

print("Documents written this run:", total)
print("Documents after:", collection.count_documents({}))
client.close()
