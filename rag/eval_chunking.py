# ICE peer benchmarking project - which chunking strategy retrieves better?
# Bo Yang
#
# Runs every question in eval_questions.json against both Qdrant collections:
#   filings_section  (strategy A: structure-aware chunks)
#   filings_fixed    (strategy B: fixed 400-token windows)
# A result counts as correct if it is from the right company AND its text contains one of that
# company's answer phrases. For each question we record the rank of the first correct result.
#
# Comparison questions ("tickers": [...]) need a correct result for EVERY company named:
#   ticker filter  one search per company (as the Streamlit app does), ranked within each
#   no filter      one search returning 5 results per company, ranked within that list
#   hit@N          every company's answer within the top N (N = 1, 3, 5, 10)
#   reciprocal rank = the average of 1/rank over the companies (0 for a company not found)
#
# Metrics (higher is better):
#   hit@1  share of questions where the #1 result is correct
#   hit@3, hit@5, hit@10  share of questions with a correct result in the top 3 / 5 / 10
#   MRR    mean of 1/rank of the first correct result (0 if none in the top 10)
#
# A question can have "year_from" / "year_to"; it is then searched with that year filter.
#
# Run:  python eval_chunking.py            (needs QDRANT_URL and QDRANT_API_KEY set)
#       python eval_chunking.py --only B   (only the fixed-size collection, e.g. if A isn't loaded)
# Output: summary tables here, and every question's ranks in eval_results.csv

import argparse
import csv
import json
import re

from qdrant_search import COLLECTION_FIXED, COLLECTION_SECTION, build_filter, embed_query, get_client, get_model

K = 10
HITS = [1, 3, 5, 10]     # report hit@N for each of these
STRATEGIES = [("A: section", COLLECTION_SECTION), ("B: fixed", COLLECTION_FIXED)]
MODES = [("no filter", False), ("ticker filter", True)]


def normalize(text):
    text = text.replace("’", "'").replace("“", '"').replace("”", '"')
    return " ".join(text.split()).lower()


def parts(question):
    # [(ticker, answer phrases)] - one part for a normal question, one per company for a comparison
    if "tickers" in question:
        return [(t, question["answer_phrases"][t]) for t in question["tickers"]]
    return [(question["ticker"], question["answer_phrases"])]


def matches(payload, ticker, phrases):
    if payload.get("ticker") != ticker:
        return False
    text = normalize(payload.get("text", ""))
    return any(re.search(r"(?<!\w)" + re.escape(normalize(p)) + r"(?!\w)", text) for p in phrases)


def is_correct(payload, question):
    # True if this result answers the question for any of its companies
    return any(matches(payload, t, p) for t, p in parts(question))


def first_rank(points, ticker, phrases, within_company=False):
    # rank of the first correct result: its position in the list, or (for a comparison searched
    # without a filter) its position among that company's results only
    company_rank = 0
    for position, point in enumerate(points, start=1):
        if point.payload.get("ticker") == ticker:
            company_rank += 1
        if matches(point.payload, ticker, phrases):
            rank = company_rank if within_company else position
            return rank if rank <= K else None
    return None


def score(ranks):
    # hit@N: every company in the question has a correct result within the top N
    hits = {n: all(r is not None and r <= n for r in ranks) for n in HITS}
    rr = sum(1.0 / r for r in ranks if r is not None) / len(ranks)
    return hits, rr


def year_filter(question):
    return {k: question[k] for k in ("year_from", "year_to") if k in question}


def rank_text(question, ranks):
    if "tickers" not in question:
        return str(ranks[0]) if ranks[0] else "-"
    return " ".join(t + ":" + (str(r) if r else "-") for (t, _), r in zip(parts(question), ranks))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", choices=["A", "B"], help="evaluate one strategy only")
    args = parser.parse_args()
    if args.only:
        STRATEGIES = [s for s in STRATEGIES if s[0].startswith(args.only)]

    with open("eval_questions.json") as f:
        questions = json.load(f)
    client = get_client()
    missing = [s for s in STRATEGIES if not client.collection_exists(s[1])]
    for name, coll in missing:
        print("skipping", name, "- collection", coll, "not found")
    STRATEGIES = [s for s in STRATEGIES if s not in missing]
    print("loading model...")
    model = get_model()
    vectors = {q["id"]: embed_query(model, q["question"]) for q in questions}

    rows = []                     # one row per question x strategy x mode
    for strategy, collection in STRATEGIES:
        for mode, use_filter in MODES:
            for q in questions:
                ranks = []
                if use_filter:
                    for ticker, phrases in parts(q):
                        points = client.query_points(collection_name=collection, query=vectors[q["id"]], limit=K,
                                                     query_filter=build_filter(ticker=ticker, **year_filter(q)),
                                                     with_payload=True).points
                        ranks.append(first_rank(points, ticker, phrases))
                else:
                    points = client.query_points(collection_name=collection, query=vectors[q["id"]],
                                                 limit=K * len(parts(q)), query_filter=build_filter(**year_filter(q)),
                                                 with_payload=True).points
                    ranks = [first_rank(points, t, p, within_company="tickers" in q) for t, p in parts(q)]
                hits, rr = score(ranks)
                row = {"id": q["id"], "type": q["type"], "question": q["question"],
                       "strategy": strategy, "mode": mode, "rank": rank_text(q, ranks)}
                row.update({"hit" + str(n): int(hits[n]) for n in HITS})
                row["rr"] = round(rr, 3)
                rows.append(row)

    def table(title, subset_ids):
        print("\n" + title + " (" + str(len(subset_ids)) + " questions, top " + str(K) + ")")
        print(f"{'strategy':<12}{'mode':<15}" + "".join(f"{'hit@' + str(n):>8}" for n in HITS) + f"{'MRR':>8}")
        for strategy, _ in STRATEGIES:
            for mode, _ in MODES:
                sel = [r for r in rows if r["strategy"] == strategy and r["mode"] == mode and r["id"] in subset_ids]
                n = len(sel)
                print(f"{strategy:<12}{mode:<15}" + "".join(f"{sum(r['hit' + str(h)] for r in sel) / n:>8.2f}" for h in HITS)
                      + f"{sum(r['rr'] for r in sel) / n:>8.2f}")

    all_ids = {q["id"] for q in questions}
    single_ids = {q["id"] for q in questions if "tickers" not in q}
    compare_ids = all_ids - single_ids
    table("ALL QUESTIONS", all_ids)
    if compare_ids:
        table("SINGLE-COMPANY QUESTIONS", single_ids)
        table("COMPARISON QUESTIONS", compare_ids)

    # ---- by question type (ticker filter) ----
    print("\nMRR by question type (ticker filter):")
    types = sorted(set(q["type"] for q in questions))
    print(f"{'type':<14}{'n':>3}" + "".join(f"{s:>13}" for s, _ in STRATEGIES))
    for t in types:
        line = f"{t:<14}{sum(1 for q in questions if q['type'] == t):>3}"
        for strategy, _ in STRATEGIES:
            sel = [r for r in rows if r["strategy"] == strategy and r["mode"] == "ticker filter" and r["type"] == t]
            line += f"{sum(r['rr'] for r in sel) / len(sel):>13.2f}"
        print(line)

    # ---- question by question (ticker filter) ----
    print("\nRank of first correct result (ticker filter; '-' = not in top " + str(K) + "):")
    print(f"{'id':<8}" + "".join(f"{s:>22}" for s, _ in STRATEGIES) + "  question")
    for q in questions:
        line = f"{q['id']:<8}"
        for strategy, _ in STRATEGIES:
            r = next(r for r in rows if r["id"] == q["id"] and r["strategy"] == strategy
                     and r["mode"] == "ticker filter")["rank"]
            line += f"{r:>22}"
        print(line + "  " + q["question"][:60])

    with open("eval_results.csv", "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)
    print("\nAll ranks saved to eval_results.csv")
