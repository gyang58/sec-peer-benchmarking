# ICE peer benchmarking project - check the test questions against the filing text
# Bo Yang
#
# Before running eval_chunking.py, make sure every answer phrase in eval_questions.json really
# appears in that company's filings (within the question's year range, if it has one).
# A question whose phrase is never found can't be scored, so fix or drop it first.
#
# Run:  python check_questions.py batch1_sections.jsonl

import json
import sys
from collections import defaultdict

from eval_chunking import normalize, parts

sections_file = sys.argv[1]
with open("eval_questions.json") as f:
    questions = json.load(f)

# ticker -> list of (fiscal_year, normalized text)
docs = defaultdict(list)
with open(sections_file) as f:
    for line in f:
        d = json.loads(line)
        docs[d["ticker"]].append((d.get("fiscal_year"), normalize(d.get("text", ""))))
print("sections per company:", {t: len(v) for t, v in sorted(docs.items())})
print()

problems = 0
for q in questions:
    lo, hi = q.get("year_from"), q.get("year_to")
    for ticker, phrases in parts(q):
        years = sorted({y for y, text in docs.get(ticker, [])
                        if (lo is None or (y and y >= lo)) and (hi is None or (y and y <= hi))
                        and any(normalize(p) in text for p in phrases)})
        ok = "ok     " if years else "MISSING"
        problems += not years
        span = "" if lo is None and hi is None else f" (years {lo}-{hi})"
        print(f"{ok} {q['id']:<8} {ticker:<5} {phrases[0][:30]:<32} found in years: {years}{span}")
print()
print("all answer phrases found" if problems == 0 else f"{problems} missing - fix or remove those questions")
