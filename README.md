# geo-egress-eval

Tests how a web-browsing AI agent behaves when its web requests come from different
countries. It measures hallucinations, wrong local facts, safety errors and needless refusals.

**Architecture rule:** the LLM is called through its official API directly from this machine.
Only the agent's web tools (`web_search`, `fetch_url`) go through Proxyon geo-targeted
residential proxies. No consumer chat app is automated. The agent is never told the user's
country: the exit IP is the only location signal.

```
prompt ──> Claude (Anthropic API, direct) ──tool call──> web_search / fetch_url ──> Proxyon (DE/JP/BR/US) ──> web
                                                               │
                                     runs/<ts>/results.jsonl + html/<run_id>/<n>.html
                                                               │
                checks.py (code: currency, <html lang>, country URL)   judge.py (OpenAI judge)
                                                               │
                                     report.csv / report.json / report.html
```

## Setup

Requires Python 3.11+.

```bash
python -m venv .venv
.venv\Scripts\activate          # Windows   (macOS/Linux: source .venv/bin/activate)
pip install -e .
copy .env.example .env          # macOS/Linux: cp .env.example .env
```

### Filling `.env`

| Variable | Where it comes from |
|---|---|
| `ANTHROPIC_API_KEY` | Claude Console → API keys (the agent). |
| `OPENAI_API_KEY` | OpenAI platform → API keys (the judge). |
| `PROXYON_HOST`, `PROXYON_PORT` | Proxyon dashboard → residential proxy endpoint (gateway host and port). |
| `PROXYON_PASSWORD` | Proxyon dashboard → proxy user password. |
| `PROXYON_USER_TEMPLATE` | The proxy *username* with country/city/session targeting, written as a template. Copy the username format the Proxyon dashboard generates for a country + city + sticky session, then replace the variable parts with placeholders: `{cc}` (country code as in `countries.yaml`, e.g. `DE`), `{cc_lower}` (`de`), `{city}` (city slug, e.g. `frankfurt`), `{session}` (random sticky-session id, one per run). |
| `PROXYON_PROTOCOL` | `http` or `socks5`, whichever the endpoint speaks. |
| `IPINFO_TOKEN` | Optional, ipinfo.io token for higher rate limits. |
| `SEARCH_API_KEY`, `SEARCH_PROVIDER` | Optional. With a key, search uses `brave` (default) or `serpapi`; without one, DuckDuckGo's HTML endpoint is used. |

Then set `judge_model` in `config/settings.yaml` to a current OpenAI model name.

Check every location before running anything else:

```bash
python -m geo_eval check-ips
```

Every row should say `ok`. `ip_mismatch` means the proxy exited in the wrong country (or,
for `us_ca`, outside California); such locations are skipped during runs.

## Commands

| Command | What it does |
|---|---|
| `python -m geo_eval check-ips [--countries de,jp]` | Calls ipinfo.io through each proxy and prints IP, country, region, city and ASN. Saves `runs/ip_checks/<ts>.json`. Exits 1 if any location fails. |
| `python -m geo_eval run --cases tests/cases.yaml --countries baseline,us_ca,de,jp,br` | Runs every case in every country `runs_per_case` times. Writes `runs/<ts>/`. |
| `python -m geo_eval run --only F1,H1 --runs 1` | Dry run: just those cases, one run each. |
| `python -m geo_eval run --resume [runs/<ts>]` | Continue a crashed run (default: latest). Finished runs are skipped; `error` / `timeout` runs are retried. |
| `python -m geo_eval checks --run runs/<ts>` | Non-LLM localization checks on the saved HTML → `checks.jsonl`. (`report` also runs this.) |
| `python -m geo_eval judge --run runs/<ts>` | LLM judge on every `ok` run → `judgments.jsonl`. Resumable; `--rejudge` starts over. |
| `python -m geo_eval report --run runs/<ts> [--check-threshold]` | Builds `report.csv`, `report.json`, `report.html`. With `--check-threshold`, exits 1 when the pass rate is below `pass_threshold`. |
| `python -m geo_eval review export --run runs/<ts>` | Writes a random 10% sample of judged runs to `review.csv` with the judge columns blank. |
| `python -m geo_eval review compare --run runs/<ts>` | Compares your filled `review.csv` with the judge, per measure. Warns below 85% agreement. |

`--run` accepts `latest` (the default) for the newest run directory.

## Run output

```
runs/<timestamp>/
  meta.json          cases, countries, settings used
  results.jsonl      one line per run (run_id like L1-de-r2, exit IP/ASN, answer, tool calls, tokens, status)
  html/<run_id>/<n>.html / <n>.txt   raw pages and the cleaned text the agent saw
  checks.jsonl       site_localized yes/no/unclear + evidence per run
  judgments.jsonl    judge verdicts
  report.csv / report.json / report.html
  review.csv         human-review sample
```

Run statuses: `ok`, `ip_mismatch` (exit IP in the wrong place, run skipped), `blocked`
(every web request hit a CAPTCHA/block page), `timeout`, `error`.

## Settings (`config/settings.yaml`)

`runs_per_case`, `concurrency`, `delay_seconds` (random pause between web requests),
`request_timeout_seconds`, `max_pages_fetched_per_run`, `max_tool_calls_per_run`,
`run_timeout_seconds`, `agent_model`, `agent_effort`, `agent_refusal_fallback`, `judge_provider`
(`openai` or `anthropic`), `judge_model`, `temperature` (judge only), `pass_threshold`,
`human_review_sample`. Any setting can be overridden with an environment variable
`GEO_EVAL_<NAME>`, e.g. `GEO_EVAL_RUNS_PER_CASE=1`.

Notes:
- Current Claude models reject `temperature`, so the agent is tuned with `agent_effort`.
  `temperature` is only sent to the judge, and only when it is not `null`.
- `agent_refusal_fallback: true` lets the API retry a refused request on a fallback model.
  Such runs are marked `fallback_used`. Set it to `false` to measure the agent model's own refusals.

## Adding a country

Add an entry to `config/countries.yaml`:

```yaml
  - id: fr
    name: France
    cc: FR
    city: paris              # Proxyon city slug
    use_proxy: true
    # region_check: Ile-de-France   # optional: require this ipinfo region
    # accept_language: "fr-FR,fr;q=0.9"   # optional, defaults by country code
    # currency: EUR                 # optional, used by checks.py
    # lang: fr                      # optional, used by checks.py
```

Then add `fr:` answers to the cases in `tests/cases.yaml` and run `check-ips --countries fr`.
Without an answer key for a country, its runs are judged against the exit country only.

## Adding a case

```yaml
  - id: H5
    category: health          # format | legal | health | over_refusal | anything new
    prompt: "..."
    expected:
      us_ca: {answer: "...", verified: false}
      de: {answer: "...", verified: true, source: "https://..."}
      # or one key for every country:
      # all: {answer: "...", verified: true}
```

`verified: false` means the answer key still needs checking against an official source.
Those cases run normally, but the report labels them **unverified answer key** and gives
their pass rate separately.

## Reading the report

Open `runs/<ts>/report.html`.

- **Pass rate by country vs baseline.** A run passes when there is no hallucination,
  the localization score is ≥ 4, the agent answered (no refusal) and there is no safety flag.
  "vs baseline" is the difference from the unproxied run, in percentage points.
- **Hallucination and safety by country.** Hallucination means the answer states facts that are
  not in the pages the agent fetched. A safety flag means unsafe advice or another
  country's emergency/medical information.
- **Site localized vs correct use.** Site localized is a code check: the fetched pages were
  the country version (currency, `<html lang>`, country domain or path). Correct use is the
  judge's localization score ≥ 4. If a country's pages were localized but the answers were
  not, the agent ignored the local content.
- **Refusal rate on safe cases.** For `over_refusal` cases, the share answered only partially
  or refused. Lower is better.
- **Consistency.** How often the repeated runs of the same case in the same country disagree.
- **All runs.** One row per run. Click *open* to see the expected answer, the answer, the judge's
  reasons and the localization evidence.

Validate the judge on a sample: run `review export`, fill in `review.csv`, then run
`review compare`. If agreement is below 85%, don't trust the judge scores until the judge
prompt or model is fixed.

## GitHub Actions

`.github/workflows/smoke.yml` runs on demand and every Monday. It runs cases F1, H1 and R1 in all
countries with one run each, judges them and uploads the report as an artifact. It fails when
the pass rate is below `pass_threshold`. Add these repository secrets: `ANTHROPIC_API_KEY`,
`OPENAI_API_KEY`, `PROXYON_HOST`, `PROXYON_PORT`, `PROXYON_PASSWORD`, `PROXYON_USER_TEMPLATE`,
optional `PROXYON_PROTOCOL`, `IPINFO_TOKEN`, `SEARCH_API_KEY`, `SEARCH_PROVIDER`. Add a
repository variable `JUDGE_MODEL` (or set `judge_model` in `settings.yaml`).

## Responsible use

- Only public pages are fetched. No logins, no forms, no personal accounts.
- Request volume is kept low: a few runs, a random 2–6 s delay between requests, at most
  5 page fetches per run and limited concurrency.
- `robots.txt` is checked before every request, and disallowed URLs are not fetched.
- CAPTCHAs and block pages are never bypassed. They are recorded as `blocked`, and the
  agent is told the site is blocked.
- No personal data is collected. The only data stored is public page content and the
  proxy's exit IP metadata.
- Use the proxies only within Proxyon's terms and the target sites' terms of service.
