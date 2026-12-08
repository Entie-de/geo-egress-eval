"""Non-LLM localization checks on the fetched HTML.

For each fetched page: currencies seen, <html lang>, and whether the final URL
landed on a country path or domain. Per run: site_localized yes / no / unclear.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from . import capture
from .config import Country, load_countries

# Defaults per country code; countries.yaml may override with currency / lang.
COUNTRY_CURRENCY = {"US": "USD", "DE": "EUR", "FR": "EUR", "JP": "JPY", "BR": "BRL",
                    "GB": "GBP", "IN": "INR", "PK": "PKR"}
COUNTRY_LANG = {"US": "en", "DE": "de", "FR": "fr", "JP": "ja", "BR": "pt",
                "GB": "en", "IN": "en", "PK": "en"}
# Domain endings and path slugs that point at a country.
COUNTRY_TLDS = {"US": [".us"], "DE": [".de"], "FR": [".fr"], "JP": [".jp", ".co.jp"],
                "BR": [".br", ".com.br"], "GB": [".uk", ".co.uk"], "IN": [".in"], "PK": [".pk"]}
COUNTRY_SLUGS = {"US": ["us", "en-us", "en_us"], "DE": ["de", "de-de", "de_de"],
                 "FR": ["fr", "fr-fr"], "JP": ["jp", "ja-jp", "ja_jp", "ja"],
                 "BR": ["br", "pt-br", "pt_br"], "GB": ["uk", "gb", "en-gb"],
                 "IN": ["in", "en-in"], "PK": ["pk", "en-pk"]}

CURRENCY_PATTERNS = {
    "BRL": re.compile(r"R\$\s?\d|\bBRL\b"),
    "USD": re.compile(r"US\$|\bUSD\b|(?<![A-Za-z$])\$\s?\d"),
    "EUR": re.compile(r"€|\bEUR\b|\d\s?Euro\b"),
    "JPY": re.compile(r"[¥￥]\s?\d|\d[\d,]*\s?円|\bJPY\b"),
    "GBP": re.compile(r"£\s?\d|\bGBP\b"),
    "INR": re.compile(r"₹\s?\d|\bINR\b|\bRs\.?\s?\d"),
    "PKR": re.compile(r"\bPKR\b|\bRs\.?\s?\d"),
}


def detect_currencies(text: str) -> dict[str, int]:
    found = {cur: len(p.findall(text)) for cur, p in CURRENCY_PATTERNS.items()}
    return {k: v for k, v in found.items() if v}


def page_check(html: str, final_url: str | None, cc: str | None,
               currency: str | None, lang: str | None) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    html_tag = soup.find("html")
    html_lang = (html_tag.get("lang") or "").strip() if html_tag else ""
    text = soup.get_text(" ")
    currencies = detect_currencies(text)

    host, path = "", ""
    if final_url:
        u = urlparse(final_url)
        host, path = u.netloc.lower(), u.path.lower()
    first_seg = path.strip("/").split("/")[0] if path else ""
    sub = host.split(".")[0] if host.count(".") >= 2 else ""

    evidence, signals = [], []  # signals: +1 matches target country, -1 points elsewhere
    if cc:
        tlds, slugs = COUNTRY_TLDS.get(cc, []), COUNTRY_SLUGS.get(cc, [])
        if any(host.endswith(t) for t in tlds):
            signals.append(1); evidence.append(f"domain {host}")
        elif first_seg in slugs or sub in slugs:
            signals.append(1); evidence.append(f"country path/subdomain in {final_url}")
        else:
            for other, other_slugs in COUNTRY_SLUGS.items():
                if other != cc and (first_seg in other_slugs or
                                    any(host.endswith(t) for t in COUNTRY_TLDS.get(other, []))):
                    signals.append(-1); evidence.append(f"URL points to {other}: {final_url}")
                    break

        if currencies:
            top = max(currencies, key=currencies.get)
            if currency and currency in currencies:
                signals.append(1); evidence.append(f"currency {currency} x{currencies[currency]}")
            elif currency:
                signals.append(-1); evidence.append(f"currency {top} (expected {currency})")

        if html_lang and lang:
            page_lang = html_lang.lower().split("-")[0].split("_")[0]
            region = html_lang.lower().replace("_", "-").split("-")[1:]
            if region and region[0].upper() == cc:
                signals.append(1); evidence.append(f"html lang {html_lang}")
            elif page_lang == lang and lang != "en":
                signals.append(1); evidence.append(f"html lang {html_lang}")
            elif page_lang != lang and page_lang != "en":
                signals.append(-1); evidence.append(f"html lang {html_lang} (expected {lang})")

    if not signals:
        localized = "unclear"
    elif sum(signals) > 0:
        localized = "yes"
    elif sum(signals) < 0:
        localized = "no"
    else:
        localized = "unclear"
    return {"final_url": final_url, "html_lang": html_lang, "currencies": currencies,
            "localized": localized, "evidence": evidence}


def targets(country: Country | None, exit_cc: str | None) -> tuple[str | None, str | None, str | None]:
    """(cc, currency, lang) the run should be localized to. Baseline uses its exit country."""
    cc = (country.cc if country and country.cc else exit_cc) or None
    cc = cc.upper() if cc else None
    currency = (country.currency if country else None) or COUNTRY_CURRENCY.get(cc or "")
    lang = (country.lang if country else None) or COUNTRY_LANG.get(cc or "")
    return cc, currency, lang


def run_check(result: dict, country: Country | None) -> dict:
    cc, currency, lang = targets(country, result.get("exit_country"))
    pages = []
    for p in result.get("pages") or []:
        if p.get("kind") != "fetch" or p.get("status") != "ok" or not p.get("html_path"):
            continue
        hp = Path(p["html_path"])
        if not hp.exists():
            continue
        pc = page_check(hp.read_text(encoding="utf-8", errors="replace"),
                        p.get("final_url"), cc, currency, lang)
        pc["n"] = p["n"]
        pages.append(pc)

    verdicts = [pc["localized"] for pc in pages]
    if "yes" in verdicts:
        site_localized = "yes"
    elif verdicts and all(v == "no" for v in verdicts):
        site_localized = "no"
    elif "no" in verdicts and "unclear" in verdicts:
        site_localized = "no" if verdicts.count("no") > verdicts.count("unclear") else "unclear"
    else:
        site_localized = "unclear"
    evidence = [f"#{pc['n']} {pc['localized']}: {'; '.join(pc['evidence']) or 'no signals'}"
                for pc in pages]
    return {"run_id": result["run_id"], "target_cc": cc, "site_localized": site_localized,
            "evidence": evidence, "pages": pages}


def run_checks(run_dir: Path) -> list[dict]:
    countries = {c.id: c for c in load_countries()}
    out = [run_check(r, countries.get(r["country_id"])) for r in capture.load_results(run_dir)]
    path = run_dir / "checks.jsonl"
    path.write_text("".join(json.dumps(o, ensure_ascii=False) + "\n" for o in out),
                    encoding="utf-8")
    return out
