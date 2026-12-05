# ICE peer benchmarking project - shared Qdrant settings + search helper
# Bo Yang
#
# Used by load_qdrant.py (to upload) and by the Streamlit app (to search), so both sides
# always use the same model, query prefix and field names.
#
# Connection details come from environment variables (never put them in code):
#   export QDRANT_URL="https://xxxx.us-east-1-0.aws.cloud.qdrant.io:6333"
#   export QDRANT_API_KEY="..."
#
# In Streamlit:
#   from qdrant_search import get_client, get_model, search
#   hits = search(get_client(), get_model(), "What reasons did ICE give for acquiring MarketAxess?",
#                 tickers=["ICE"])
#   for h in hits: print(h["score"], h["ticker"], h["form"], h["filing_date"], h["text"][:200])

import os

MODEL_NAME = "BAAI/bge-small-en-v1.5"
VECTOR_SIZE = 384
DISTANCE = "Cosine"
# bge models want this prefix on QUESTIONS only (chunks were embedded without it)
QUERY_PREFIX = "Represent this sentence for searching relevant passages: "

COLLECTION_SECTION = "filings_section"   # strategy A (deleted after the full-scale A vs B test)
COLLECTION_FIXED = "filings_fixed"       # strategy B: the 12 focus peers, all forms, 2009-2026
COLLECTION_OTHERS = "filings_others"     # other companies: latest three 10-Ks (Items 1, 1A, 7)

# Routing (Dec 4): the 12 focus peers live in filings_fixed, every other company in
# filings_others. When the app asks for filings_fixed, each ticker is sent to its own
# collection, so the app code does not need to change.
FOCUS_TICKERS = {"ICE", "CME", "NDAQ", "CBOE", "SPGI", "MCO", "MSCI", "FDS", "TW", "MKTX",
                 "BLND", "NCNO"}


def collection_for(ticker, collection=COLLECTION_FIXED):
    """The collection to search for this ticker. Only the default (filings_fixed) is routed;
    any other collection name is used as given."""
    if collection == COLLECTION_FIXED and ticker and ticker not in FOCUS_TICKERS:
        return COLLECTION_OTHERS
    return collection

KEYWORD_FIELDS = ["ticker", "form", "section", "items", "fp", "mongo_id", "accession_number", "strategy"]
INTEGER_FIELDS = ["fiscal_year", "filing_date_int"]

def get_client():
    from qdrant_client import QdrantClient
    return QdrantClient(url=os.environ["QDRANT_URL"], api_key=os.environ.get("QDRANT_API_KEY"), timeout=60)


def get_model():
    from sentence_transformers import SentenceTransformer
    model = SentenceTransformer(MODEL_NAME)
    model.max_seq_length = 512
    return model


def embed_query(model, question):
    return model.encode(QUERY_PREFIX + question, normalize_embeddings=True).tolist()


def build_filter(ticker=None, forms=None, sections=None, items=None, year_from=None, year_to=None):
    from qdrant_client import models
    must = []
    if ticker:
        must.append(models.FieldCondition(key="ticker", match=models.MatchValue(value=ticker)))
    if forms:
        must.append(models.FieldCondition(key="form", match=models.MatchAny(any=list(forms))))
    if sections:
        must.append(models.FieldCondition(key="section", match=models.MatchAny(any=list(sections))))
    if items:
        must.append(models.FieldCondition(key="items", match=models.MatchAny(any=list(items))))
    if year_from or year_to:
        must.append(models.FieldCondition(key="fiscal_year", range=models.Range(gte=year_from, lte=year_to)))
    return models.Filter(must=must) if must else None


def _tickers_in(client, collection, tickers):
    """The tickers that have at least one chunk in one collection. One facet call when the
    server supports it (Qdrant 1.12+), otherwise one count per ticker."""
    try:
        result = client.facet(collection_name=collection, key="ticker", limit=10_000,
                              exact=True)
        present = {hit.value for hit in result.hits}
        return [t for t in tickers if t in present]
    except Exception:
        return [t for t in tickers
                if client.count(collection_name=collection,
                                count_filter=build_filter(ticker=t), exact=False).count]


def tickers_with_filings(client, collection, tickers):
    """The tickers that have filing chunks, each checked in its own collection
    (focus peers in filings_fixed, other companies in filings_others)."""
    groups = {}
    for t in tickers:
        groups.setdefault(collection_for(t, collection), []).append(t)
    present = set()
    for name, group in groups.items():
        try:
            present.update(_tickers_in(client, name, group))
        except Exception:
            pass                      # collection missing: those tickers have no filings
    return [t for t in tickers if t in present]


def search(client, model, question, tickers=None, k=5, collection=COLLECTION_FIXED, **filters):
    # With several tickers, search once per ticker and merge, so one company can't take
    # all the top results (e.g. "How do ICE and Nasdaq describe their AI strategy?").
    vector = embed_query(model, question)
    hits = []
    for ticker in (tickers or [None]):
        result = client.query_points(collection_name=collection_for(ticker, collection),
                                     query=vector, limit=k,
                                     query_filter=build_filter(ticker=ticker, **filters),
                                     with_payload=True)
        for point in result.points:
            row = dict(point.payload)
            row["score"] = point.score
            hits.append(row)
    hits.sort(key=lambda h: -h["score"])
    return hits
