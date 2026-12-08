"""Egress routing: build per-country proxy URLs and verify the exit IP / ASN.

Only the agent's web tools use these proxies. LLM API calls never do.
"""

from __future__ import annotations

import secrets
from dataclasses import asdict, dataclass
from urllib.parse import quote

import httpx

from .config import Country, env

IPINFO_URL = "https://ipinfo.io/json"


class EgressConfigError(RuntimeError):
    pass


def new_session_id() -> str:
    """Random sticky-session id; one per run so each run keeps one exit IP."""
    return secrets.token_hex(6)


def build_proxy_url(country: Country, session_id: str | None = None) -> str | None:
    """Return the proxy URL for a country, or None for the no-proxy baseline.

    PROXYON_USER_TEMPLATE placeholders:
      {cc}       country code as written in countries.yaml (e.g. US)
      {cc_lower} lower-case country code (e.g. us)
      {city}     city slug (e.g. los_angeles)
      {session}  sticky-session id
    """
    if not country.use_proxy:
        return None

    host = env("PROXYON_HOST")
    port = env("PROXYON_PORT")
    password = env("PROXYON_PASSWORD")
    template = env("PROXYON_USER_TEMPLATE")
    protocol = (env("PROXYON_PROTOCOL") or "http").lower()

    missing = [n for n, v in [("PROXYON_HOST", host), ("PROXYON_PORT", port),
                              ("PROXYON_PASSWORD", password),
                              ("PROXYON_USER_TEMPLATE", template)] if not v]
    if missing:
        raise EgressConfigError(f"missing in .env: {', '.join(missing)}")
    if protocol not in ("http", "https", "socks5", "socks5h"):
        raise EgressConfigError(f"unsupported PROXYON_PROTOCOL: {protocol}")
    if not country.cc:
        raise EgressConfigError(f"country {country.id} uses a proxy but has no cc")

    try:
        username = template.format(
            cc=country.cc,
            cc_lower=country.cc.lower(),
            city=country.city or "",
            session=session_id or new_session_id(),
        )
    except KeyError as e:
        raise EgressConfigError(f"unknown placeholder {e} in PROXYON_USER_TEMPLATE") from e

    return f"{protocol}://{quote(username, safe='')}:{quote(password, safe='')}@{host}:{port}"


def redact(proxy_url: str | None) -> str:
    """Proxy URL with the password hidden, safe to print or log."""
    if not proxy_url:
        return "(direct)"
    scheme, rest = proxy_url.split("://", 1)
    creds, hostport = rest.rsplit("@", 1)
    user = creds.split(":", 1)[0]
    return f"{scheme}://{user}:***@{hostport}"


def make_client(proxy_url: str | None, timeout: float = 30, **kwargs) -> httpx.AsyncClient:
    """httpx client that routes through the run's proxy (or direct for baseline)."""
    return httpx.AsyncClient(proxy=proxy_url, timeout=timeout, follow_redirects=True, **kwargs)


@dataclass
class EgressInfo:
    country_id: str
    expected_cc: str | None
    expected_region: str | None
    session_id: str | None
    proxy: str  # redacted
    ip: str | None = None
    country: str | None = None
    region: str | None = None
    city: str | None = None
    asn: str | None = None  # ipinfo "org", e.g. "AS7922 Comcast Cable"
    status: str = "error"   # ok / ip_mismatch / error
    detail: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


async def check_egress(country: Country, session_id: str | None = None,
                       timeout: float = 30) -> tuple[EgressInfo, str | None]:
    """Call ipinfo.io through the country's proxy and compare against the target.

    Returns (info, proxy_url). The proxy URL is what the run's tools must use, so
    they keep the same sticky session (and exit IP) that was verified here.
    """
    session_id = session_id or (new_session_id() if country.use_proxy else None)
    info = EgressInfo(country_id=country.id, expected_cc=country.cc,
                      expected_region=country.region_check, session_id=session_id,
                      proxy="(direct)")
    try:
        proxy_url = build_proxy_url(country, session_id)
    except EgressConfigError as e:
        info.detail = str(e)
        return info, None
    info.proxy = redact(proxy_url)

    headers = {"Accept": "application/json"}
    token = env("IPINFO_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"

    try:
        async with make_client(proxy_url, timeout=timeout) as client:
            r = await client.get(IPINFO_URL, headers=headers)
            r.raise_for_status()
            data = r.json()
    except Exception as e:  # proxy auth failures, timeouts, rate limits...
        info.detail = f"{type(e).__name__}: {e}"
        return info, proxy_url

    info.ip = data.get("ip")
    info.country = data.get("country")
    info.region = data.get("region")
    info.city = data.get("city")
    info.asn = data.get("org")

    problems = []
    if country.cc and (info.country or "").upper() != country.cc.upper():
        problems.append(f"country {info.country} != {country.cc}")
    if country.region_check and (info.region or "").lower() != country.region_check.lower():
        problems.append(f"region {info.region} != {country.region_check}")

    if problems:
        info.status = "ip_mismatch"
        info.detail = "; ".join(problems)
    else:
        info.status = "ok"
    return info, proxy_url
