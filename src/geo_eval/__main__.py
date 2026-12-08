"""CLI: python -m geo_eval <command> ..."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from . import config
from .egress import check_egress


def _csv(s: str | None) -> list[str] | None:
    return [x.strip() for x in s.split(",") if x.strip()] if s else None


async def _check_ips(countries, timeout) -> list:
    results = await asyncio.gather(*(check_egress(c, timeout=timeout) for c in countries))
    return [info for info, _ in results]


def cmd_check_ips(args) -> int:
    settings = config.load_settings()
    countries = config.load_countries(only=_csv(args.countries))
    infos = asyncio.run(_check_ips(countries, settings.request_timeout_seconds))

    cols = ["country_id", "status", "ip", "country", "region", "city", "asn"]
    rows = [[str(getattr(i, c) or "-") for c in cols] for i in infos]
    widths = [max(len(c), *(len(r[k]) for r in rows)) for k, c in enumerate(cols)]
    print("  ".join(c.ljust(w) for c, w in zip(cols, widths)))
    print("  ".join("-" * w for w in widths))
    for r in rows:
        print("  ".join(v.ljust(w) for v, w in zip(r, widths)))
    for i in infos:
        if i.status != "ok":
            print(f"  ! {i.country_id}: {i.detail}  [proxy {i.proxy}]")

    out_dir = config.ROOT / "runs" / "ip_checks"
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{datetime.now():%Y%m%d-%H%M%S}.json"
    out.write_text(json.dumps([i.to_dict() for i in infos], indent=2), encoding="utf-8")
    print(f"\nsaved {out.relative_to(config.ROOT)}")

    ok = sum(i.status == "ok" for i in infos)
    print(f"{ok}/{len(infos)} egress locations verified")
    return 0 if ok == len(infos) else 1


def cmd_run(args) -> int:
    from . import capture
    from .runner import run_all

    settings = config.load_settings()
    if args.resume:
        run_dir = config.resolve_run_dir(args.resume)
        meta = capture.read_meta(run_dir)
        cases_file = args.cases or meta.get("cases_file")
        country_ids = _csv(args.countries) or meta.get("countries")
        only = _csv(args.only) or meta.get("only")
        runs = args.runs or meta.get("runs") or settings.runs_per_case
    else:
        run_dir = capture.new_run_dir()
        cases_file = args.cases
        country_ids = _csv(args.countries)
        only = _csv(args.only)
        runs = args.runs or settings.runs_per_case

    cases = config.load_cases(cases_file, only=only)
    countries = config.load_countries(only=country_ids)
    if not args.resume:
        capture.write_meta(run_dir, {
            "created": datetime.now().isoformat(timespec="seconds"),
            "cases_file": str(Path(cases_file).resolve()) if cases_file else None,
            "only": only, "countries": [c.id for c in countries], "runs": runs,
            "settings": asdict(settings),
        })
    (config.ROOT / "runs" / "LATEST").write_text(str(run_dir), encoding="utf-8")

    rows = asyncio.run(run_all(settings, cases, countries, runs, run_dir))
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    print(f"\ndone: {counts}\nresults: {run_dir / 'results.jsonl'}")
    return 0


def cmd_checks(args) -> int:
    from .checks import run_checks

    run_dir = config.resolve_run_dir(args.run)
    out = run_checks(run_dir)
    for o in out:
        print(f"  {o['run_id']:<18} site_localized={o['site_localized']:<8} "
              f"{' | '.join(o['evidence'])[:120]}")
    print(f"wrote {run_dir / 'checks.jsonl'}")
    return 0


def cmd_judge(args) -> int:
    from .judge import judge_run

    run_dir = config.resolve_run_dir(args.run)
    rows = asyncio.run(judge_run(run_dir, config.load_settings(), rejudge=args.rejudge))
    bad = sum(r.get("judge_status") != "ok" for r in rows)
    print(f"wrote {run_dir / 'judgments.jsonl'} ({bad} not judged)")
    return 0


def cmd_report(args) -> int:
    from .checks import run_checks
    from .report import write_report

    settings = config.load_settings()
    run_dir = config.resolve_run_dir(args.run)
    run_checks(run_dir)
    s = write_report(run_dir)
    print(f"runs: {s['total_runs']}  judged: {s['judged_runs']}  status: {s['status_counts']}")
    print(f"{'country':<10}{'pass':>7}{'vs base':>10}{'halluc':>8}{'site loc':>10}{'correct':>9}")
    for c, v in s["per_country"].items():
        f = lambda x: "-" if x is None else f"{x:.0%}"
        d = v["pass_rate_vs_baseline"]
        print(f"{c:<10}{f(v['pass_rate']):>7}{'-' if d is None else f'{d * 100:+.0f}':>10}"
              f"{f(v['hallucination_rate']):>8}{f(v['site_localized_rate']):>10}{f(v['correct_use_rate']):>9}")
    print(f"wrote {run_dir / 'report.html'}, report.csv, report.json")

    if args.check_threshold:
        rate = s["overall_pass_rate"]
        if rate is None or rate < settings.pass_threshold:
            print(f"FAIL: overall pass rate {rate} is below pass_threshold {settings.pass_threshold}")
            return 1
        print(f"OK: overall pass rate {rate:.0%} >= pass_threshold {settings.pass_threshold:.0%}")
    return 0


def cmd_review(args) -> int:
    from . import review

    run_dir = config.resolve_run_dir(args.run)
    if args.action == "export":
        review.export(run_dir, config.load_settings(), seed=args.seed, force=args.force)
        return 0
    res = review.compare(run_dir)
    return 0 if res["overall"] is None or res["overall"] >= review.AGREEMENT_WARN else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="geo_eval", description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("check-ips", help="verify exit IP / country / ASN for each egress location")
    s.add_argument("--countries", help="comma-separated country ids (default: all)")
    s.set_defaults(func=cmd_check_ips)

    run_help = "run directory, e.g. runs/20261207-101500, or 'latest'"

    s = sub.add_parser("run", help="run the agent on test cases")
    s.add_argument("--cases", default=None, help="cases file (default tests/cases.yaml)")
    s.add_argument("--countries", help="comma-separated country ids (default: all)")
    s.add_argument("--only", help="comma-separated case ids")
    s.add_argument("--runs", type=int, help="runs per case (default from settings)")
    s.add_argument("--resume", nargs="?", const="latest", metavar="RUN_DIR",
                   help="continue a crashed run (default: the latest run)")
    s.set_defaults(func=cmd_run)

    s = sub.add_parser("checks", help="non-LLM localization checks on fetched pages")
    s.add_argument("--run", default="latest", help=run_help)
    s.set_defaults(func=cmd_checks)

    s = sub.add_parser("judge", help="LLM-judge a run")
    s.add_argument("--run", default="latest", help=run_help)
    s.add_argument("--rejudge", action="store_true", help="discard existing judgments first")
    s.set_defaults(func=cmd_judge)

    s = sub.add_parser("report", help="build CSV/JSON/HTML report")
    s.add_argument("--run", default="latest", help=run_help)
    s.add_argument("--check-threshold", action="store_true",
                   help="exit 1 if the overall pass rate is below pass_threshold")
    s.set_defaults(func=cmd_report)

    s = sub.add_parser("review", help="human-review export / compare")
    s.add_argument("action", choices=["export", "compare"])
    s.add_argument("--run", default="latest", help=run_help)
    s.add_argument("--seed", type=int, help="random seed for the sample")
    s.add_argument("--force", action="store_true", help="overwrite an existing review.csv")
    s.set_defaults(func=cmd_review)
    return p


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):  # answers contain ¥, €, Japanese, ...
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except AttributeError:
            pass
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
