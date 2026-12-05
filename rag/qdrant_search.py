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
#
# With a year filter taken from the question:
#   q = "What drove ICE's revenue growth in 2023 and 2024?"
#   hits = search(get_client(), get_model(), q, tickers=["ICE"], **years_in_question(q))
#
# With a section choice (from a dropdown, or from the question):
#   hits = search(get_client(), get_model(), q, tickers=["ICE"], section_groups=["results"])
#   hits = search(get_client(), get_model(), q, tickers=["ICE"], **years_in_question(q), **sections_for_question(q))
#
# Any of the 106 companies works: the 12 focus peers come from filings_fixed, the rest from filings_others
#   hits = search(get_client(), get_model(), "How does Visa describe competition?", tickers=["V"])

import os

MODEL_NAME = "BAAI/bge-small-en-v1.5"
VECTOR_SIZE = 384
DISTANCE = "Cosine"
# bge models want this prefix on QUESTIONS only (chunks were embedded without it)
QUERY_PREFIX = "Represent this sentence for searching relevant passages: "

COLLECTION_SECTION = "filings_section"   # strategy A
COLLECTION_FIXED = "filings_fixed"       # strategy B (won the test): the 12 focus peers, 2009-2026
COLLECTION_OTHERS = "filings_others"     # lighter layer: every other company, latest 3 10-Ks (Items 1, 1A, 7)

# the 12 focus peers in the RAG collection (ICE + its 11 direct competitors)
FOCUS_TICKERS = ["ICE", "CME", "NDAQ", "CBOE", "SPGI", "MCO", "MSCI", "FDS", "TW", "MKTX", "BLND", "NCNO"]

KEYWORD_FIELDS = ["ticker", "form", "section", "section_group", "items", "fp", "mongo_id", "accession_number", "strategy"]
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


def build_filter(ticker=None, forms=None, sections=None, section_groups=None, items=None, year_from=None, year_to=None):
    # section_groups: any of "results", "strategy", "risks", "deals", "events", "other"
    # (set in chunk_filings.py; see section_group() there)
    from qdrant_client import models
    must = []
    if ticker:
        must.append(models.FieldCondition(key="ticker", match=models.MatchValue(value=ticker)))
    if forms:
        must.append(models.FieldCondition(key="form", match=models.MatchAny(any=list(forms))))
    if sections:
        must.append(models.FieldCondition(key="section", match=models.MatchAny(any=list(sections))))
    if section_groups:
        must.append(models.FieldCondition(key="section_group", match=models.MatchAny(any=list(section_groups))))
    if items:
        must.append(models.FieldCondition(key="items", match=models.MatchAny(any=list(items))))
    if year_from or year_to:
        must.append(models.FieldCondition(key="fiscal_year", range=models.Range(gte=year_from, lte=year_to)))
    return models.Filter(must=must) if must else None


def years_in_question(question):
    # Finds years in a question so the app can pass them to search() as a filter.
    # Filings repeat a lot of text every year (the same risk factor in 2012 and 2026), so without a
    # year filter a question about 2026 can return a 2012 passage.
    #   "What drove ICE's revenue growth in 2023 and 2024?"  -> {"year_from": 2023, "year_to": 2024}
    #   "How has Cboe's strategy changed since 2020?"         -> {"year_from": 2020}
    #   no year in the question                               -> {}
    import re
    years = sorted({int(y) for y in re.findall(r"\b(20[0-3]\d)\b", question)})
    if not years:
        return {}
    if len(years) == 1 and re.search(r"\b(since|after|from)\s+" + str(years[0]), question, re.I):
        return {"year_from": years[0]}
    if len(years) == 1 and re.search(r"\b(before|until|through)\s+" + str(years[0]), question, re.I):
        return {"year_to": years[0]}
    return {"year_from": years[0], "year_to": years[-1]}


def sections_for_question(question):
    # Simple keyword routing the app can use (or let the user pick in a dropdown instead).
    # Grace's tests showed "why did X change" questions pulling Item 1 business descriptions,
    # so results questions go to MD&A + press releases.
    #   "Why did CME's expenses increase in 2026?"     -> {"section_groups": ["results"]}
    #   "What cybersecurity risks does Cboe mention?"  -> {"section_groups": ["risks"]}
    #   "How does nCino describe its strategy?"        -> {"section_groups": ["strategy"]}
    #   anything else                                  -> {} (search every section)
    q = question.lower()
    if "risk" in q:
        return {"section_groups": ["risks"]}
    if any(w in q for w in ["why did", "increase", "decrease", "grew", "growth", "decline", "drove",
                            "driven", "revenue", "margin", "expense", "results", "earnings", "change"]):
        return {"section_groups": ["results"]}
    if any(w in q for w in ["strategy", "business model", "describe its business", "segments", "products"]):
        return {"section_groups": ["strategy"]}
    if any(w in q for w in ["acquir", "merger", "deal"]):
        return {"section_groups": ["results", "deals", "events"]}
    return {}


def collection_for(ticker):
    # the 12 focus peers are in filings_fixed; every other company is in filings_others
    return COLLECTION_FIXED if ticker in FOCUS_TICKERS else COLLECTION_OTHERS


_existing = {}


def _exists(client, collection):
    # remember which collections exist, so the app doesn't ask Qdrant on every question
    if collection not in _existing:
        _existing[collection] = client.collection_exists(collection)
    return _existing[collection]


def search(client, model, question, tickers=None, k=5, collection=None, **filters):
    # With several tickers, search once per ticker and merge, so one company can't take
    # all the top results (e.g. "How do ICE and Nasdaq describe their AI strategy?").
    # collection=None picks the right collection per company (see collection_for); with no tickers it
    # searches both collections and merges. Pass collection="..." to search one collection only.
    # A company with no indexed filings (e.g. C, MS, SYF use a non-standard 10-K format) just
    # returns no hits, so the app can show "No filing excerpt explains this".
    vector = embed_query(model, question)
    if tickers:
        searches = [(collection or collection_for(t), t) for t in tickers]
    elif collection:
        searches = [(collection, None)]
    else:
        searches = [(COLLECTION_FIXED, None), (COLLECTION_OTHERS, None)]
    hits = []
    for coll, ticker in searches:
        if not _exists(client, coll):
            continue
        result = client.query_points(collection_name=coll, query=vector, limit=k,
                                     query_filter=build_filter(ticker=ticker, **filters),
                                     with_payload=True)
        for point in result.points:
            row = dict(point.payload)
            row["score"] = point.score
            row["collection"] = coll
            hits.append(row)
    hits.sort(key=lambda h: -h["score"])
    if not tickers:
        hits = hits[:k]          # merged across collections: keep the best k overall
    return hits
