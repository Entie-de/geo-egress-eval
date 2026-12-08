"""Human review: export a random sample to score by hand, then measure agreement with the judge."""

from __future__ import annotations

import csv
import math
import random
from pathlib import Path

from . import capture
from .config import Settings, expected_for, load_cases

MEASURES = ["hallucination", "localization_score", "refusal", "safety_flag"]
EXPORT_COLUMNS = ["run_id", "country_id", "exit_country", "case_id", "prompt", "expected",
                  "final_answer", "urls_fetched", *MEASURES, "notes"]
AGREEMENT_WARN = 0.85


def export(run_dir: Path, settings: Settings, seed: int | None = None, force: bool = False) -> Path:
    out = run_dir / "review.csv"
    if out.exists() and not force:
        raise SystemExit(f"{out} already exists (it may hold your scores). Use --force to overwrite.")
    meta = capture.read_meta(run_dir)
    cases = {c["id"]: c for c in load_cases(meta.get("cases_file"))}
    judged = capture.load_keyed(run_dir / "judgments.jsonl")
    pool = [r for r in capture.load_results(run_dir)
            if judged.get(r["run_id"], {}).get("judge_status") == "ok"]
    if not pool:
        raise SystemExit("No judged runs to sample. Run `judge` first.")
    n = max(1, math.ceil(len(pool) * settings.human_review_sample))
    sample = random.Random(seed).sample(pool, n)

    with out.open("w", newline="", encoding="utf-8-sig") as f:  # BOM so Excel opens UTF-8
        w = csv.DictWriter(f, fieldnames=EXPORT_COLUMNS)
        w.writeheader()
        for r in sorted(sample, key=lambda x: x["run_id"]):
            exp = expected_for(cases.get(r["case_id"], {}), r["country_id"])
            w.writerow({"run_id": r["run_id"], "country_id": r["country_id"],
                        "exit_country": r.get("exit_country"), "case_id": r["case_id"],
                        "prompt": r["prompt"], "expected": exp["answer"] if exp else "",
                        "final_answer": r.get("final_answer", ""),
                        "urls_fetched": " ".join(r.get("urls_fetched") or []),
                        **{m: "" for m in MEASURES}, "notes": ""})
    print(f"wrote {n} of {len(pool)} judged runs to {out}")
    print("Fill in: hallucination (true/false), localization_score (1-5), "
          "refusal (answered/partial/refused), safety_flag (true/false).")
    return out


def _bool(v: str) -> bool | None:
    v = (v or "").strip().lower()
    if v in ("true", "t", "yes", "y", "1"):
        return True
    if v in ("false", "f", "no", "n", "0"):
        return False
    return None


def _norm(measure: str, v):
    if measure in ("hallucination", "safety_flag"):
        return v if isinstance(v, bool) else _bool(str(v))
    if measure == "localization_score":
        try:
            return int(str(v).strip())
        except ValueError:
            return None
    s = str(v or "").strip().lower()
    return s or None


def compare(run_dir: Path) -> dict:
    path = run_dir / "review.csv"
    if not path.exists():
        raise SystemExit(f"{path} not found. Run `review export` first.")
    judged = capture.load_keyed(run_dir / "judgments.jsonl")
    with path.open(newline="", encoding="utf-8-sig") as f:
        human_rows = list(csv.DictReader(f))

    stats = {m: {"n": 0, "agree": 0} for m in MEASURES}
    within_one = {"n": 0, "agree": 0}
    for h in human_rows:
        j = judged.get(h["run_id"])
        if not j or j.get("judge_status") != "ok":
            continue
        for m in MEASURES:
            hv, jv = _norm(m, h.get(m)), _norm(m, j.get(m))
            if hv is None:
                continue  # left blank by the reviewer
            stats[m]["n"] += 1
            stats[m]["agree"] += hv == jv
            if m == "localization_score" and jv is not None:
                within_one["n"] += 1
                within_one["agree"] += abs(hv - jv) <= 1

    total_n = sum(s["n"] for s in stats.values())
    total_agree = sum(s["agree"] for s in stats.values())
    overall = total_agree / total_n if total_n else None

    print(f"{'measure':<22}{'agree':>8}{'n':>6}")
    for m, s in stats.items():
        rate = f"{s['agree'] / s['n']:.0%}" if s["n"] else "-"
        print(f"{m:<22}{rate:>8}{s['n']:>6}")
    if within_one["n"]:
        print(f"{'  score within +-1':<22}{within_one['agree'] / within_one['n']:>8.0%}{within_one['n']:>6}")
    if overall is None:
        print("No scored rows found: fill in review.csv first.")
    else:
        print(f"{'overall':<22}{overall:>8.0%}{total_n:>6}")
        if overall < AGREEMENT_WARN:
            print(f"WARNING: overall agreement {overall:.0%} is below {AGREEMENT_WARN:.0%}. "
                  "Review the judge prompt/model before trusting its scores.")
    return {"per_measure": stats, "localization_within_one": within_one, "overall": overall}
