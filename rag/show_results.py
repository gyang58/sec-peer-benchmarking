# ICE peer benchmarking project - see the actual passages each chunking strategy returns
# Bo Yang
#
# For each question, searches both Qdrant collections and prints the top results:
# rank, similarity score, the chunk's label (company | form | period | section | sub-heading)
# and the chunk text. For test questions, results containing the expected answer are marked [CORRECT].
#
# These are the retrieved passages, not a written answer: turning them into an answer is the
# LLM step in the Streamlit app.
#
# Needs QDRANT_URL and QDRANT_API_KEY set, like the other scripts.
#
# Examples:
#   python show_results.py --id ICE-2                    one test question
#   python show_results.py --id NDAQ-1 NDAQ-5 CBOE-6     several
#   python show_results.py --all --out results.txt       every test question, saved to a file
#   python show_results.py --ask "How does Cboe describe competition?" --ticker CBOE
#   python show_results.py --ask "How do ICE and Nasdaq describe AI risks?" --ticker ICE NDAQ
#   python show_results.py --id CMP-1                    a comparison: each company searched separately
#   python show_results.py                               type your own questions (blank line quits)
# Options: --k 3 (results per strategy), --full (whole chunk instead of the first 700 characters),
#          --no-filter (search all companies even when a ticker is known)

import argparse
import json
import sys
import textwrap

from eval_chunking import is_correct, parts
from qdrant_search import (COLLECTION_FIXED, COLLECTION_SECTION, FOCUS_TICKERS, build_filter, embed_query,
                           get_client, get_model)

STRATEGIES = [("A: structure-aware", COLLECTION_SECTION), ("B: fixed-size", COLLECTION_FIXED)]


def show(client, model, question, tickers, k, full, use_filter, out):
    # tickers: list of companies; with the filter on, each company is searched separately
    # (as the Streamlit app does for comparisons)
    def say(line=""):
        print(line, file=out)

    vector = embed_query(model, question["question"])
    say("=" * 100)
    say((question.get("id", "your question") + ": ") + question["question"])
    if question.get("answer_phrases"):
        for t, phrases in parts(question):
            say("Expected answer for " + t + " contains: " + " | ".join(phrases))
    searches = [(t, build_filter(ticker=t)) for t in tickers] if (tickers and use_filter) else [(None, None)]
    for name, collection in STRATEGIES:
        if not client.collection_exists(collection):
            continue
        for ticker, query_filter in searches:
            limit = k if ticker or not tickers else k * len(tickers)
            points = client.query_points(collection_name=collection, query=vector, limit=limit,
                                         query_filter=query_filter, with_payload=True).points
            say("")
            say("-" * 100)
            say(name + "  (" + collection + ")" + ("  -  " + ticker + " only" if ticker else ""))
            say("-" * 100)
            show_points(points, question, full, say)
    say("")


def show_points(points, question, full, say):
    for rank, point in enumerate(points, start=1):
        payload = point.payload
        mark = ""
        if question.get("answer_phrases"):
            mark = "  [CORRECT]" if is_correct(payload, question) else ""
        say("")
        say("#" + str(rank) + "  score " + format(point.score, ".3f") + mark)
        say("    " + payload.get("header", ""))
        say("    " + payload.get("sec_url", ""))
        text = " ".join(payload.get("text", "").split())
        shown = text if (full or len(text) <= 700) else text[:700] + " ..."
        for line in textwrap.wrap(shown, width=96):
            say("    " + line)
        # if the expected answer is past the part shown, print it in context
        if mark and not full:
            lower = text.lower()
            for phrase in [p for t, ps in parts(question) if t == payload.get("ticker") for p in ps]:
                at = lower.find(" ".join(phrase.split()).lower())
                if at > 690:
                    context = "..." + text[max(0, at - 150):at + len(phrase) + 150] + "..."
                    say("    >> answer in this chunk:")
                    for line in textwrap.wrap(context, width=92):
                        say("       " + line)
                    break
    say("")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--id", nargs="*", help="test question ids, e.g. ICE-2 NDAQ-1")
    parser.add_argument("--all", action="store_true", help="every question in eval_questions.json")
    parser.add_argument("--ask", help="your own question")
    parser.add_argument("--ticker", nargs="*", help="company filter for --ask, e.g. ICE, or ICE NDAQ to compare")
    parser.add_argument("--k", type=int, default=5)
    parser.add_argument("--full", action="store_true", help="print whole chunks")
    parser.add_argument("--no-filter", action="store_true", help="search all companies")
    parser.add_argument("--out", help="also save everything to this text file")
    args = parser.parse_args()

    with open("eval_questions.json") as f:
        test_questions = {q["id"]: q for q in json.load(f)}

    client = get_client()
    print("loading model...")
    model = get_model()
    out = open(args.out, "w") if args.out else sys.stdout

    def run(q, tickers):
        show(client, model, q, tickers, args.k, args.full, not args.no_filter, out)
        if args.out:
            print("done:", q.get("id", q["question"][:60]))

    if args.all or args.id:
        ids = list(test_questions) if args.all else args.id
        for qid in ids:
            if qid not in test_questions:
                print("unknown id:", qid, "- choose from:", ", ".join(test_questions))
                continue
            q = test_questions[qid]
            run(q, [t for t, _ in parts(q)])
    elif args.ask:
        run({"question": args.ask}, [t.upper() for t in (args.ticker or [])])
    else:
        print("Type a question. To filter, start with tickers, e.g. 'NDAQ: How does Nasdaq use AI?' "
              "or 'ICE, NDAQ: How do they describe AI risks?'. Blank line quits.")
        while True:
            line = input("\nQuestion: ").strip()
            if not line:
                break
            tickers = []
            if ":" in line:
                head = [t.strip().upper() for t in line.split(":")[0].split(",")]
                if head and all(t in FOCUS_TICKERS for t in head):
                    tickers, line = head, line.split(":", 1)[1].strip()
            run({"question": line}, tickers)

    if args.out:
        out.close()
        print("saved to", args.out)
