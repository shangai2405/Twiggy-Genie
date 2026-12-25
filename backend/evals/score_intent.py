"""How well does the intent parser read limits out of real phrasing?

    python -m evals.score_intent              # table per kind, over every labelled request
    python -m evals.score_intent --set heldout2 --errors

data/utterances.jsonl holds labelled requests in ten sets:
  dev       written first; the parser was built against these
  heldout   written before the parser existed, scored once before any fix
  stress    adversarial phrasings, added to break it after that first score
  heldout2  written after those fixes, again scored once before any further fix
  heldout3  the same again
  heldout4  and again
  qa        150 written for the test of the whole app on 24 Dec, scored before any fix
  heldout5  written before those fixes, scored once right after them
  heldout6  written after that, scored once before the last fixes
  tamil     Tamil mixed with English, written before the parser knew any Tamil
Scores on all ten are now after-the-fact. ARCHITECTURE.md has the first-run numbers, which are the honest ones.
"""
import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app.services import intent  # noqa: E402

CORPUS = Path(__file__).resolve().parent / "data" / "utterances.jsonl"


def load(which: str | None = None) -> list[dict]:
    rows = [json.loads(line) for line in CORPUS.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [r for r in rows if which in (None, r["set"])]


def expected(row: dict) -> set[tuple]:
    e = row["expect"]
    out = {(k, e[k]) for k in ("max_total", "max_item_price", "max_eta", "diet") if k in e}
    out |= {("avoid_allergen", a) for a in e.get("avoid", [])}
    return out | {("avoid_name", a) for a in e.get("avoid_name", [])}


def found(text: str) -> set[tuple]:
    return {(c.kind, c.value) for c in intent.parse(text).constraints if c.strength == "hard"}


def score(rows: list[dict]) -> tuple[dict, list[str]]:
    counts: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])  # kind -> right, wrong, missed
    errors = []
    for r in rows:
        want, got = expected(r), found(r["text"])
        for i, s in enumerate((got & want, got - want, want - got)):
            for kind, _ in s:
                counts[kind][i] += 1
        if got != want:
            errors.append(f"{r['text']!r}: wrong {sorted(got - want)}, missed {sorted(want - got)}")
    return dict(counts), errors


def rates(right: int, wrong: int, missed: int) -> tuple[float, float]:
    return right / (right + wrong) if right + wrong else 1.0, right / (right + missed) if right + missed else 1.0


def table(counts: dict) -> str:
    lines = ["| Limit | Right | Wrong | Missed | Precision | Recall |", "|---|---|---|---|---|---|"]
    total = [sum(c[i] for c in counts.values()) for i in range(3)]
    for kind, c in [*sorted(counts.items()), ("**all**", total)]:
        p, r = rates(*c)
        lines.append(f"| {kind} | {c[0]} | {c[1]} | {c[2]} | {p:.1%} | {r:.1%} |")
    return "\n".join(lines)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--set", choices=["dev", "heldout", "stress", "heldout2", "heldout3", "heldout4", "qa", "heldout5", "heldout6", "tamil"])
    ap.add_argument("--errors", action="store_true")
    a = ap.parse_args()
    data = load(a.set)
    c, errs = score(data)
    print(f"{len(data)} requests\n\n{table(c)}")
    if a.errors:
        print("\n" + "\n".join(errs or ["no errors"]))
