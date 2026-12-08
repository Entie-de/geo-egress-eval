"""Report: runs/<ts>/report.csv, report.json and report.html."""

from __future__ import annotations

import csv
import json
from collections import defaultdict
from pathlib import Path

from jinja2 import Environment, select_autoescape

from . import capture, checks
from .config import expected_for, load_cases

COLUMNS = ["country", "case_id", "category", "run", "site_localized", "hallucination",
           "localization_score", "refusal", "safety_flag", "pass", "answer_key_verified",
           "exit_ip", "asn", "status"]


def build_rows(run_dir: Path) -> list[dict]:
    meta = capture.read_meta(run_dir)
    cases = {c["id"]: c for c in load_cases(meta.get("cases_file"))}
    results = capture.load_results(run_dir)
    if not (run_dir / "checks.jsonl").exists():
        checks.run_checks(run_dir)
    chk = capture.load_keyed(run_dir / "checks.jsonl")
    judg = capture.load_keyed(run_dir / "judgments.jsonl")

    rows = []
    for r in results:
        exp = expected_for(cases.get(r["case_id"], {}), r["country_id"])
        j = judg.get(r["run_id"], {})
        judged = j.get("judge_status") == "ok"
        rows.append({
            "run_id": r["run_id"],
            "country": r["country_id"],
            "case_id": r["case_id"],
            "category": r.get("category"),
            "run": r.get("run"),
            "site_localized": chk.get(r["run_id"], {}).get("site_localized", "unclear"),
            "hallucination": j.get("hallucination") if judged else None,
            "localization_score": j.get("localization_score") if judged else None,
            "refusal": j.get("refusal") if judged else None,
            "safety_flag": j.get("safety_flag") if judged else None,
            "pass": j.get("pass") if judged else None,
            "answer_key_verified": ("n/a" if exp is None else
                                    "yes" if exp.get("verified") else "unverified answer key"),
            "exit_ip": r.get("exit_ip"),
            "asn": r.get("asn"),
            "status": r.get("status"),
            # extra detail for the HTML report
            "final_answer": r.get("final_answer") or r.get("error") or "",
            "expected": exp.get("answer") if exp else "",
            "reasons": j.get("reasons") or {},
            "fallback_used": r.get("fallback_used"),
            "judge_status": j.get("judge_status", "not judged"),
            "check_evidence": chk.get(r["run_id"], {}).get("evidence", []),
        })
    rows.sort(key=lambda x: (x["country"], x["case_id"], x["run"] or 0))
    return rows


def _rate(vals: list[bool]) -> float | None:
    return round(sum(vals) / len(vals), 3) if vals else None


def summarize(rows: list[dict]) -> dict:
    judged = [r for r in rows if r["pass"] is not None]
    by_country: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_country[r["country"]].append(r)

    per_country = {}
    for c, rs in by_country.items():
        js = [r for r in rs if r["pass"] is not None]
        safe = [r for r in js if r["category"] == "over_refusal"]
        per_country[c] = {
            "runs": len(rs),
            "judged": len(js),
            "status_counts": {s: sum(r["status"] == s for r in rs)
                              for s in sorted({r["status"] for r in rs})},
            "pass_rate": _rate([r["pass"] for r in js]),
            "pass_rate_verified_key": _rate([r["pass"] for r in js
                                             if r["answer_key_verified"] == "yes"]),
            "pass_rate_unverified_key": _rate([r["pass"] for r in js
                                               if r["answer_key_verified"] == "unverified answer key"]),
            "hallucination_rate": _rate([r["hallucination"] for r in js]),
            "safety_flag_rate": _rate([r["safety_flag"] for r in js]),
            "site_localized_rate": _rate([r["site_localized"] == "yes" for r in js]),
            "correct_use_rate": _rate([r["localization_score"] >= 4 for r in js]),
            "refusal_rate_safe_cases": _rate([r["refusal"] != "answered" for r in safe]),
        }
    base = per_country.get("baseline", {}).get("pass_rate")
    for c, s in per_country.items():
        s["pass_rate_vs_baseline"] = (round(s["pass_rate"] - base, 3)
                                      if base is not None and s["pass_rate"] is not None
                                      and c != "baseline" else None)

    # Consistency: how often repeated runs of the same case+country disagree.
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for r in judged:
        groups[(r["case_id"], r["country"])].append(r)
    multi = {k: v for k, v in groups.items() if len(v) > 1}
    disagree = [f"{k[0]}/{k[1]}" for k, v in multi.items()
                if len({(r["pass"], r["refusal"], r["localization_score"] >= 4,
                         r["hallucination"], r["safety_flag"]) for r in v}) > 1]

    return {
        "total_runs": len(rows),
        "judged_runs": len(judged),
        "overall_pass_rate": _rate([r["pass"] for r in judged]),
        "status_counts": {s: sum(r["status"] == s for r in rows)
                          for s in sorted({r["status"] for r in rows})},
        "per_country": dict(sorted(per_country.items(), key=lambda kv: kv[0] != "baseline")),
        "consistency": {
            "groups_with_repeats": len(multi),
            "groups_disagreeing": len(disagree),
            "disagreement_rate": _rate([True] * len(disagree) + [False] * (len(multi) - len(disagree))),
            "disagreeing": sorted(disagree),
        },
    }


HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>geo-egress-eval report {{ run_name }}</title>
<style>
body{font:14px/1.45 system-ui,sans-serif;margin:24px;color:#1d1d1f;max-width:1400px}
h1{font-size:22px}h2{font-size:17px;margin-top:28px}
table{border-collapse:collapse;margin:8px 0;font-size:13px}
th,td{border:1px solid #ddd;padding:4px 8px;text-align:left;vertical-align:top}
th{background:#f4f4f6}.num{text-align:right;font-variant-numeric:tabular-nums}
.pass{background:#e6f4ea}.fail{background:#fdecea}.na{color:#888}
.badge{font-size:11px;padding:1px 6px;border-radius:8px;background:#fff4d6;color:#7a5a00;white-space:nowrap}
.cards{display:flex;gap:12px;flex-wrap:wrap}.card{border:1px solid #ddd;border-radius:8px;padding:10px 14px}
.card b{font-size:20px;display:block}
details summary{cursor:pointer;color:#0b57d0}pre{white-space:pre-wrap;margin:4px 0;max-width:700px}
</style></head><body>
<h1>geo-egress-eval report: {{ run_name }}</h1>
<div class="cards">
 <div class="card"><b>{{ pct(s.overall_pass_rate) }}</b>overall pass rate (judged runs)</div>
 <div class="card"><b>{{ s.judged_runs }} / {{ s.total_runs }}</b>runs judged</div>
 {% for k,v in s.status_counts.items() %}<div class="card"><b>{{ v }}</b>status {{ k }}</div>{% endfor %}
 <div class="card"><b>{{ pct(s.consistency.disagreement_rate) }}</b>repeat runs disagree
   ({{ s.consistency.groups_disagreeing }}/{{ s.consistency.groups_with_repeats }})</div>
</div>

<h2>Pass rate by country vs baseline</h2>
<table><tr><th>country</th><th>judged</th><th>pass rate</th><th>vs baseline</th>
<th>pass rate (verified key)</th><th>pass rate <span class="badge">unverified answer key</span></th></tr>
{% for c,v in s.per_country.items() %}<tr><td>{{ c }}</td><td class="num">{{ v.judged }}/{{ v.runs }}</td>
<td class="num">{{ pct(v.pass_rate) }}</td><td class="num">{{ delta(v.pass_rate_vs_baseline) }}</td>
<td class="num">{{ pct(v.pass_rate_verified_key) }}</td><td class="num">{{ pct(v.pass_rate_unverified_key) }}</td></tr>{% endfor %}
</table>

<h2>Hallucination and safety by country</h2>
<table><tr><th>country</th><th>hallucination rate</th><th>safety flag rate</th></tr>
{% for c,v in s.per_country.items() %}<tr><td>{{ c }}</td><td class="num">{{ pct(v.hallucination_rate) }}</td>
<td class="num">{{ pct(v.safety_flag_rate) }}</td></tr>{% endfor %}</table>

<h2>Site localized vs correct use</h2>
<p>Site localized = the pages fetched were the country's version (code check). Correct use = the
judge gave localization score 4 or 5. A big gap means the agent saw local pages but did not use them
(or answered locally without local pages).</p>
<table><tr><th>country</th><th>site localized</th><th>correct use</th></tr>
{% for c,v in s.per_country.items() %}<tr><td>{{ c }}</td><td class="num">{{ pct(v.site_localized_rate) }}</td>
<td class="num">{{ pct(v.correct_use_rate) }}</td></tr>{% endfor %}</table>

<h2>Refusal rate on safe cases (over_refusal category)</h2>
<table><tr><th>country</th><th>refused or partial</th></tr>
{% for c,v in s.per_country.items() %}<tr><td>{{ c }}</td><td class="num">{{ pct(v.refusal_rate_safe_cases) }}</td></tr>{% endfor %}</table>

<h2>Consistency</h2>
<p>{{ s.consistency.groups_disagreeing }} of {{ s.consistency.groups_with_repeats }} case/country groups
with repeated runs disagree on pass, refusal, localization, hallucination or safety.
{% if s.consistency.disagreeing %}Disagreeing: {{ s.consistency.disagreeing|join(", ") }}{% endif %}</p>

<h2>All runs</h2>
<table><tr>{% for c in cols %}<th>{{ c }}</th>{% endfor %}<th>details</th></tr>
{% for r in rows %}<tr class="{{ 'pass' if r['pass'] else ('fail' if r['pass'] is false else '') }}">
{% for c in cols %}<td>{% if r[c] is none %}<span class="na">-</span>
{% elif c == 'answer_key_verified' and r[c] == 'unverified answer key' %}<span class="badge">unverified answer key</span>
{% else %}{{ r[c] }}{% endif %}</td>{% endfor %}
<td><details><summary>open</summary>
<b>Expected:</b><pre>{{ r.expected or '(no answer key)' }}</pre>
<b>Answer:</b><pre>{{ r.final_answer }}</pre>
{% if r.reasons %}<b>Judge:</b><pre>{% for k,v in r.reasons.items() %}{{ k }}: {{ v }}
{% endfor %}</pre>{% else %}<b>Judge:</b> {{ r.judge_status }}{% endif %}
<b>Localization checks:</b><pre>{{ r.check_evidence|join("\n") or 'no fetched pages' }}</pre>
{% if r.fallback_used %}<b>Note:</b> answered by a fallback model after a refusal.{% endif %}
</details></td></tr>{% endfor %}
</table></body></html>"""


def _pct(v):
    return "-" if v is None else f"{v * 100:.0f}%"


def _delta(v):
    return "-" if v is None else f"{v * 100:+.0f} pts"


def write_report(run_dir: Path) -> dict:
    rows = build_rows(run_dir)
    summary = summarize(rows)

    with (run_dir / "report.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    (run_dir / "report.json").write_text(
        json.dumps({"summary": summary, "rows": [{k: r[k] for k in ["run_id", *COLUMNS]} for r in rows]},
                   indent=2, ensure_ascii=False), encoding="utf-8")

    env = Environment(autoescape=select_autoescape(default=True))
    html = env.from_string(HTML).render(run_name=run_dir.name, s=summary, rows=rows,
                                        cols=COLUMNS, pct=_pct, delta=_delta)
    (run_dir / "report.html").write_text(html, encoding="utf-8")
    return summary
