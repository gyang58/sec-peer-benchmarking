# Export sample documents (one per form) + a full snapshot for Bo's Qdrant/chunking work
import json
import pymongo

client = pymongo.MongoClient("mongodb://10.99.13.136:27017/")
collection = client["gp_database"]["gp_collection"]

# one readable example per form (ICE)
samples = {
    "sample_10k_item1a.json": {"ticker": "ICE", "form": "10-K", "section": "Item 1A"},
    "sample_10q_item2.json":  {"ticker": "ICE", "form": "10-Q", "section": "Item 2"},
    "sample_8k.json":         {"ticker": "ICE", "form": "8-K", "items": "1.01"},   # an 8-K with item 1.01
}
for filename, query in samples.items():
    doc = collection.find_one(query)
    with open(filename, "w") as f:
        json.dump(doc, f, indent=2, default=str)
    print("wrote", filename, "| words:", doc["word_count"] if doc else "NOT FOUND")

# full snapshot: one document per line (JSON Lines)
count = 0
with open("all_sections.jsonl", "w") as f:
    for doc in collection.find():
        f.write(json.dumps(doc, default=str) + "\n")
        count += 1
print("wrote all_sections.jsonl |", count, "documents")
client.close()
