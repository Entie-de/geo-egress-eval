"""Orchestrates runs: countries x cases x repeats, with egress check before each run."""

from __future__ import annotations

import asyncio
import shutil
import time
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

import anthropic

from . import capture
from .agent import run_agent
from .config import Country, Settings
from .egress import check_egress
from .tools import WebTools


async def run_one(client, settings: Settings, case: dict, country: Country, r: int,
                  run_dir: Path, writer: capture.JsonlWriter) -> dict:
    run_id = f"{case['id']}-{country.id}-r{r}"
    started = datetime.now(timezone.utc)
    t0 = time.monotonic()
    row = {f: None for f in capture.RESULT_FIELDS}
    row.update(run_id=run_id, case_id=case["id"], category=case.get("category"),
               country_id=country.id, run=r, prompt=case["prompt"],
               urls_fetched=[], html_paths=[], pages=[], tool_calls=[],
               input_tokens=0, output_tokens=0, fallback_used=False,
               started_at=started.isoformat())

    # A previous attempt (resume) may have left pages behind.
    hdir = capture.html_dir(run_dir, run_id)
    if hdir.exists():
        shutil.rmtree(hdir)

    try:
        info, proxy_url = await check_egress(country, timeout=settings.request_timeout_seconds)
        row.update(exit_ip=info.ip, exit_country=info.country, exit_region=info.region,
                   exit_city=info.city, asn=info.asn, session_id=info.session_id)
        if info.status != "ok":
            row["status"] = "ip_mismatch" if info.status == "ip_mismatch" else "error"
            row["error"] = f"egress: {info.detail}"
            return await _finish(row, t0, writer)

        async with WebTools(country=country, settings=settings, proxy_url=proxy_url,
                            html_dir=hdir, exit_cc=info.country) as tools:
            try:
                res = await asyncio.wait_for(run_agent(client, settings, case["prompt"], tools),
                                             timeout=settings.run_timeout_seconds)
            finally:
                pages = tools.page_dicts()
                row["pages"] = pages
                row["urls_fetched"] = [p["final_url"] or p["url"] for p in pages
                                       if p["kind"] == "fetch" and p["status"] == "ok"]
                row["html_paths"] = [p["html_path"] for p in pages if p["html_path"]]

        row.update(final_answer=res.final_answer, tool_calls=res.tool_calls,
                   input_tokens=res.input_tokens, output_tokens=res.output_tokens,
                   model=res.model, stop_reason=res.stop_reason, fallback_used=res.fallback_used)
        attempted = [p for p in row["pages"] if p["status"] not in ("limit", "robots_disallowed")]
        if attempted and all(p["status"] == "blocked" for p in attempted):
            row["status"] = "blocked"   # every web request was blocked: no usable data
        else:
            row["status"] = "ok"
    except asyncio.TimeoutError:
        row["status"] = "timeout"
        row["error"] = f"run exceeded {settings.run_timeout_seconds}s"
    except anthropic.APIError as e:
        row["status"] = "error"
        row["error"] = f"anthropic {type(e).__name__}: {e}"
    except Exception as e:
        row["status"] = "error"
        row["error"] = f"{type(e).__name__}: {e}"
    return await _finish(row, t0, writer)


async def _finish(row: dict, t0: float, writer: capture.JsonlWriter) -> dict:
    row["duration_s"] = round(time.monotonic() - t0, 2)
    await writer.write(row)
    ans = (row.get("final_answer") or row.get("error") or "").replace("\n", " ")
    print(f"  [{row['status']:>11}] {row['run_id']:<18} {row['duration_s']:>6.1f}s  {ans[:90]}")
    return row


async def run_all(settings: Settings, cases: list[dict], countries: list[Country],
                  runs: int, run_dir: Path) -> list[dict]:
    done = {r["run_id"] for r in capture.load_results(run_dir)
            if r.get("status") in capture.FINAL_STATUSES}
    jobs = [(case, c, r) for c in countries for case in cases for r in range(1, runs + 1)
            if f"{case['id']}-{c.id}-r{r}" not in done]
    print(f"run dir: {run_dir}\n{len(jobs)} runs to do ({len(done)} already done)")

    writer = capture.JsonlWriter(run_dir / "results.jsonl")
    sem = asyncio.Semaphore(settings.concurrency)
    # Direct connection to the Anthropic API: never through the geo proxy.
    async with anthropic.AsyncAnthropic() as client:
        async def guarded(job):
            async with sem:
                return await run_one(client, settings, *job, run_dir=run_dir, writer=writer)
        return await asyncio.gather(*(guarded(j) for j in jobs))
