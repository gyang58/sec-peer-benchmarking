# ICE peer benchmarking project - embed chunks and upload them to Qdrant
# Bo Yang
#
# Reads a chunk file from chunk_filings.py, embeds each chunk's embed_text with
# BAAI/bge-small-en-v1.5 and upserts it into a Qdrant collection.
# Point ids are fixed (UUID from chunk_id), so running it again overwrites instead of duplicating.
#
# Setup (once):  pip install sentence-transformers qdrant-client
# Connection:    export QDRANT_URL="..."   export QDRANT_API_KEY="..."
#
# Examples:
#   ICE-only test collection:
#     python load_qdrant.py chunks_section.jsonl --collection filings_section_test --tickers ICE
#   Everything, both strategies:
#     python load_qdrant.py chunks_section.jsonl --collection filings_section
#     python load_qdrant.py chunks_fixed.jsonl   --collection filings_fixed
#   Full scale with the chunk text kept on disk (saves memory; vectors and indexes stay in memory):
#     python load_qdrant.py focus_section.jsonl --collection filings_section --recreate --on-disk-payload
#   Quick check after loading:
#     python load_qdrant.py --collection filings_section_test --test "Why is ICE acquiring MarketAxess?"

import argparse
import json
import time

from qdrant_search import (DISTANCE, INTEGER_FIELDS, KEYWORD_FIELDS, VECTOR_SIZE,
                           get_client, get_model, search)


def ensure_collection(client, name, recreate=False, on_disk_payload=False):
    from qdrant_client import models
    if recreate and client.collection_exists(name):
        client.delete_collection(name)
    if not client.collection_exists(name):
        client.create_collection(collection_name=name,
                                 vectors_config=models.VectorParams(size=VECTOR_SIZE,
                                                                    distance=models.Distance(DISTANCE)),
                                 on_disk_payload=on_disk_payload)
        print("created collection", name, "(payload on disk)" if on_disk_payload else "")
    # indexes make filtering by these fields fast
    for field in KEYWORD_FIELDS:
        client.create_payload_index(name, field_name=field, field_schema=models.PayloadSchemaType.KEYWORD)
    for field in INTEGER_FIELDS:
        client.create_payload_index(name, field_name=field, field_schema=models.PayloadSchemaType.INTEGER)


def upload(client, name, records, encode, batch_size=64):
    from qdrant_client import models
    start = time.time()
    for i in range(0, len(records), batch_size):
        batch = records[i:i + batch_size]
        vectors = encode([r["embed_text"] for r in batch])
        points = [models.PointStruct(id=r["point_id"], vector=list(map(float, v)), payload=r["payload"])
                  for r, v in zip(batch, vectors)]
        client.upsert(collection_name=name, points=points, wait=True)
        done = min(i + batch_size, len(records))
        if done % 640 == 0 or done == len(records):
            print("  " + str(done) + "/" + str(len(records)) + " uploaded (" + str(int(time.time() - start)) + "s)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("chunks", nargs="?", help="chunks_section.jsonl or chunks_fixed.jsonl")
    parser.add_argument("--collection", required=True)
    parser.add_argument("--tickers", nargs="*", help="only these tickers, e.g. --tickers ICE")
    parser.add_argument("--recreate", action="store_true", help="delete and rebuild the collection")
    parser.add_argument("--on-disk-payload", action="store_true",
                        help="keep chunk text on disk instead of in memory (only applies when the collection is created)")
    parser.add_argument("--test", help="run one search after loading and print the top 5")
    args = parser.parse_args()

    client = get_client()
    print("loading model (first time downloads ~130 MB)...")
    model = get_model()

    if args.chunks:
        with open(args.chunks) as f:
            records = [json.loads(line) for line in f if line.strip()]
        if args.tickers:
            records = [r for r in records if r["payload"]["ticker"] in args.tickers]
        print(len(records), "chunks from", args.chunks)
        ensure_collection(client, args.collection, recreate=args.recreate, on_disk_payload=args.on_disk_payload)

        def encode(texts):
            return model.encode(texts, normalize_embeddings=True, batch_size=32)
        upload(client, args.collection, records, encode)
        print("collection", args.collection, "now has", client.count(args.collection).count, "points")

    if args.test:
        print("\nTest search:", args.test)
        for h in search(client, model, args.test, k=5, collection=args.collection):
            print(round(h["score"], 3), "|", h["header"])
            print("     ", h["text"][:160].replace("\n", " "), "...")
