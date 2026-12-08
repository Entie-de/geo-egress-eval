"""Run output: runs/<timestamp>/results.jsonl and runs/<timestamp>/html/<run_id>/<n>.html."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import ROOT

# Statuses that count as finished: --resume skips these. error/timeout are retried.
FINAL_STATUSES = {"ok", "ip_mismatch", "blocked"}

RESULT_FIELDS = [
    "run_id", "case_id", "category", "country_id", "run", "prompt",
    "exit_ip", "exit_country", "exit_region", "exit_city", "asn", "session_id",
    "urls_fetched", "html_paths", "pages", "final_answer", "tool_calls",
    "input_tokens", "output_tokens", "model", "stop_reason", "fallback_used",
    "status", "error", "started_at", "duration_s",
]


def new_run_dir() -> Path:
    d = ROOT / "runs" / datetime.now().strftime("%Y%m%d-%H%M%S")
    (d / "html").mkdir(parents=True, exist_ok=True)
    return d


def html_dir(run_dir: Path, run_id: str) -> Path:
    return run_dir / "html" / run_id


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                pass  # half-written last line after a crash
    return rows


def load_results(run_dir: Path) -> list[dict[str, Any]]:
    """Results with one row per run_id (the last write wins, e.g. after --resume)."""
    by_id: dict[str, dict] = {}
    for r in read_jsonl(run_dir / "results.jsonl"):
        by_id[r["run_id"]] = r
    return list(by_id.values())


def load_keyed(path: Path, key: str = "run_id") -> dict[str, dict]:
    return {r[key]: r for r in read_jsonl(path)}


class JsonlWriter:
    """Append-only JSONL writer, safe for concurrent asyncio tasks."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = asyncio.Lock()

    async def write(self, row: dict[str, Any]) -> None:
        line = json.dumps(row, ensure_ascii=False, default=str)
        async with self._lock:
            with self.path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")


def write_meta(run_dir: Path, meta: dict[str, Any]) -> None:
    (run_dir / "meta.json").write_text(json.dumps(meta, indent=2, default=str), encoding="utf-8")


def read_meta(run_dir: Path) -> dict[str, Any]:
    p = run_dir / "meta.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
