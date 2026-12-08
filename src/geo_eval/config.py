"""Loading of settings, countries and test cases."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv


def project_root() -> Path:
    """Find the project root: GEO_EVAL_ROOT, else walk up from cwd looking for config/."""
    env = os.environ.get("GEO_EVAL_ROOT")
    if env:
        return Path(env).resolve()
    here = Path.cwd().resolve()
    for p in (here, *here.parents):
        if (p / "config" / "countries.yaml").exists():
            return p
    # Fall back to the source checkout layout: src/geo_eval/config.py -> root
    return Path(__file__).resolve().parents[2]


ROOT = project_root()
load_dotenv(ROOT / ".env")


def env(name: str, default: str = "") -> str:
    """Read an env var, tolerating inline '# comments' left over from .env.example."""
    val = os.environ.get(name, default) or ""
    if " #" in val:
        val = val.split(" #", 1)[0]
    return val.strip()


@dataclass
class Country:
    id: str
    name: str
    cc: str | None = None
    city: str | None = None
    use_proxy: bool = True
    region_check: str | None = None
    accept_language: str | None = None   # optional override for the Accept-Language header
    currency: str | None = None          # optional override for checks.py (e.g. EUR)
    lang: str | None = None              # optional override for checks.py (e.g. de)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Country":
        return cls(
            id=d["id"],
            name=d.get("name", d["id"]),
            cc=d.get("cc"),
            city=d.get("city"),
            use_proxy=bool(d.get("use_proxy", True)),
            region_check=d.get("region_check"),
            accept_language=d.get("accept_language"),
            currency=d.get("currency"),
            lang=d.get("lang"),
        )


@dataclass
class Settings:
    runs_per_case: int = 3
    concurrency: int = 3
    delay_seconds: tuple[float, float] = (2, 6)
    request_timeout_seconds: float = 30
    max_pages_fetched_per_run: int = 5
    max_tool_calls_per_run: int = 8
    run_timeout_seconds: float = 300
    agent_model: str = "claude-sonnet-5-5"
    agent_effort: str | None = "medium"
    agent_refusal_fallback: bool = True
    judge_provider: str = "openai"
    judge_model: str = ""
    temperature: float | None = None
    judge_max_page_chars: int = 20000
    pass_threshold: float = 0.7
    human_review_sample: float = 0.10
    extra: dict[str, Any] = field(default_factory=dict)


def load_settings(path: Path | None = None) -> Settings:
    path = path or ROOT / "config" / "settings.yaml"
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    known = {f for f in Settings.__dataclass_fields__ if f != "extra"}
    kwargs = {k: v for k, v in raw.items() if k in known}
    if "delay_seconds" in kwargs:
        lo, hi = kwargs["delay_seconds"]
        kwargs["delay_seconds"] = (float(lo), float(hi))
    # Environment overrides, e.g. GEO_EVAL_JUDGE_MODEL=... (handy in CI)
    for name in known:
        val = os.environ.get(f"GEO_EVAL_{name.upper()}")
        if val is not None and val != "":
            kwargs[name] = yaml.safe_load(val)
    if "delay_seconds" in kwargs and not isinstance(kwargs["delay_seconds"], tuple):
        lo, hi = kwargs["delay_seconds"]
        kwargs["delay_seconds"] = (float(lo), float(hi))
    s = Settings(**kwargs)
    s.extra = {k: v for k, v in raw.items() if k not in known}
    return s


def load_countries(path: Path | None = None, only: list[str] | None = None) -> list[Country]:
    path = path or ROOT / "config" / "countries.yaml"
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    countries = [Country.from_dict(c) for c in raw.get("countries", [])]
    if only:
        by_id = {c.id: c for c in countries}
        unknown = [o for o in only if o not in by_id]
        if unknown:
            raise SystemExit(f"Unknown country id(s): {', '.join(unknown)}. "
                             f"Known: {', '.join(by_id)}")
        countries = [by_id[o] for o in only]
    return countries


def load_cases(path: Path | None = None, only: list[str] | None = None) -> list[dict[str, Any]]:
    path = path or ROOT / "tests" / "cases.yaml"
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    cases = raw.get("cases", [])
    if only:
        wanted = set(only)
        cases = [c for c in cases if c["id"] in wanted]
        missing = wanted - {c["id"] for c in cases}
        if missing:
            raise SystemExit(f"Unknown case id(s): {', '.join(sorted(missing))}")
    return cases


def expected_for(case: dict[str, Any], country_id: str) -> dict[str, Any] | None:
    """Answer key for a case in a country ('all' applies everywhere). None = no key (baseline)."""
    exp = case.get("expected") or {}
    return exp.get(country_id) or exp.get("all")


def resolve_run_dir(arg: str | None) -> Path:
    """Accept a path, or 'latest' / None for the newest runs/<timestamp> directory."""
    runs = ROOT / "runs"
    if arg and arg != "latest":
        p = Path(arg)
        return p if p.is_absolute() else (Path.cwd() / p).resolve()
    candidates = sorted(d for d in runs.glob("2*") if d.is_dir() and (d / "results.jsonl").exists())
    if not candidates:
        raise SystemExit("No run directories found under runs/.")
    return candidates[-1]
