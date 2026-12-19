# SignalPost

**An evidence-first research agent for Norwegian companies.** Give it an organisation number and it returns a profile where every fact carries its source and retrieval time, and where anything it cannot verify is reported as *not available* instead of guessed.

|  |  |
| --- | --- |
| **Live demo** | https://signalpost-eight.vercel.app |
| **API + docs** | https://signalpost-api.onrender.com/docs |

> The API runs on a free tier and sleeps when idle, so the first request after a pause can take up to a minute. The page tells you when it is waking the API.

## What it does

For each company the agent builds one JSON envelope:

- **Registry facts** from Brønnøysund open data: legal form, industry, annual accounts, roles, group links, registered workplaces.
- **Four web signals**, each only published when it passes identity checks: the **official website**, **social profiles**, **hiring signals** (company career pages plus the NAV public job feed) and **dated news**.
- **A short sourced summary** in plain English, built deterministically from the verified claims. No LLM is involved anywhere.
- **Evidence for every claim**: source URL, source class, retrieval time and a content hash.

It was built for the Signalpost company-research challenge, where precision matters as much as recall. The design consequence is that the agent prefers to say "not found" over publishing a wrong match.

## The demo

The live page runs against a Postgres-backed API holding 1,101 pre-researched companies.

- **Look up** a company by organisation number, or pick one of the demo companies.
- **Browse and filter** the index: search, coverage, has website / social / news / hiring.
- **Ask** a question about a company (financials, leadership, location, hiring, activity, what is unknown). Answers come from the stored claims and cite their sources.
- **Replay the run.** Selecting a company streams, over server-sent events, the steps the agent took: each line is a real source it fetched, with the original timing compressed. It is a replay of a recorded run, not a live crawl, and the page says so.

The public demo does not crawl on demand. A single run takes roughly a minute and about 600 MB of memory, so live runs are done locally (below).

## Architecture

```
Brønnøysund · NAV feed · company sites · news RSS
                    │
          agent  (backend/src, scripts/run)        batch CLI, checkpoint/resume
                    │  JSONL envelopes
                    ▼
        Postgres (Neon)  ◄── import_artifact
                    │
        FastAPI  (backend/api_server)              Render
                    │  REST + SSE
                    ▼
        static frontend  (frontend/index.html)     Vercel
```

| Part | Where | Notes |
| --- | --- | --- |
| Agent | `backend/src/norway_company_agent`, `backend/scripts` | Python 3.12, `uv`. Discovery, identity gates, extraction, envelopes. |
| API | `backend/api_server` | FastAPI, psycopg pool, read-only public routes; refresh is token-gated. |
| Frontend | `frontend/index.html` | One file, no build step, vanilla JS. |
| Tests | `backend/tests` | pytest, around 970 tests. |

## How it avoids wrong answers

- **The organisation number is the identity anchor.** A website is published only if the page proves it belongs to *that* organisation (own number, registered address or name and postcode rules), not just a similar name.
- **Directory, franchise, group and related-company pages are evidence but never an exact-company claim.**
- **News must match the company, not its namesake.** Matches are checked against the registered legal form, place, region and other companies that share the name. In a hand audit of 100 published news items from a 999-company run, none was attached to the wrong company.
- **Every outbound request is guarded:** public HTTP(S) targets only, redirects checked for SSRF, robots.txt honoured, one request per second per host, `Retry-After` respected.
- **Absence is never proof.** A missing website is reported as not found, not as "this company has no website".

## API

Base URL: `https://signalpost-api.onrender.com`. Interactive docs at `/docs`.

```bash
# headline counts
curl https://signalpost-api.onrender.com/api/v1/stats

# search and filter (q, coverage, sort, has_website, has_social, has_news, has_hiring)
curl 'https://signalpost-api.onrender.com/api/v1/companies?has_hiring=true&limit=5'

# full profile with claims, evidence and the sourced summary
curl https://signalpost-api.onrender.com/api/v1/companies/923609016

# ask a question; the answer cites its sources
curl -X POST https://signalpost-api.onrender.com/api/v1/companies/923609016/answers \
  -H 'content-type: application/json' -d '{"question":"Who leads the company?"}'

# replay the recorded run as server-sent events
curl -N https://signalpost-api.onrender.com/api/v1/companies/923609016/trace
```

`POST /api/v1/companies/{org}/refresh` re-runs the agent for one company and needs an `X-Admin-Token`. It is not usable on the public deployment, which does not have the registry file a run needs.

## Run it yourself

Requires Python 3.12 and [`uv`](https://docs.astral.sh/uv/).

```bash
cd backend
uv sync

# research companies from a list of organisation numbers (one JSON object per line)
uv run python scripts/run/run_competition_batch.py --organisations organisations.jsonl
```

The first run downloads the Brønnøysund bulk file (about 150 MB). Outputs go to `backend/out/`, including a self-contained `viewer.html`. All flags and the output contract are documented in [`backend/RUNNING.md`](backend/RUNNING.md) and [`backend/OUTPUT_CONTRACT.md`](backend/OUTPUT_CONTRACT.md).

**Run the API locally**

```bash
cd backend
cp .env.example .env            # set DATABASE_URL to any Postgres
uv run python -m api_server.import_artifact submission/smoke-100/envelopes.jsonl
uv run uvicorn api_server.main:app --port 8000
```

Open `frontend/index.html` with `?api=http://localhost:8000` (served from any static server) to point the page at it.

**Tests**

```bash
cd backend && uv run --with pytest pytest -q
```

`backend/submission/smoke-100/` holds a committed 100-company result, with a standalone offline viewer in `viewer.html`.

## Data and licences

- Company registry, accounts, roles and workplaces: Brønnøysund Register Centre open data, used under NLOD.
- Job ads: NAV's public feed, under NAV's feed terms.
- Company websites are fetched under their robots.txt policy. Published facts link back to the page they came from.
- Bundled name lists and seed data carry their own licences: see `backend/data/*.LICENSE.md` (Statistics Norway given names under CC BY 4.0).
- The demo shows registry data about companies, including the names of people holding public roles in them (board members, managing directors), exactly as published by Brønnøysund.

## Known limits

- Coverage is deliberately conservative. In the 100-company sample 11 companies have a verified website, and none has a verified hiring signal. Across the 1,101-company demo set, 152 have a website and 21 have a hiring signal.
- Hiring only covers employers listed in the NAV feed or with a verifiable careers page on their own site.
- The demo is a snapshot from 13 November 2026 (plus one run from 19 December). It does not refresh itself.
