To view results: open `backend/out/viewer.html` (or `backend/submission/smoke-100/viewer.html`).

# SignalPost backend

Run commands from `backend/`. The minimal keyless command is:

```bash
uv run python scripts/run/run_competition_batch.py --organisations <organisations.jsonl>
```

The runner emits the primary hybrid envelope at `out/envelopes.jsonl`, profiles
at `out/profiles.jsonl`, a run report at `out/run-report.json`, and the
standalone viewer at `out/viewer.html`. Use `--envelope-shape starter` (or
`SIGNALPOST_ENVELOPE_SHAPE=starter`) for the original starter file plus its
rich `.full.jsonl` sidecar. The viewer is deterministic, works from `file://`,
and contains no server, CDN, model call, proxy, or API key.

Useful flags and environment overrides:

| Flag | Environment | Purpose |
| --- | --- | --- |
| `--organisations PATH` | `SIGNALPOST_ORGANISATIONS` | JSON, JSONL, CSV, or one-org-per-line input |
| `--bulk PATH` | `SIGNALPOST_REGISTRY_SNAPSHOT` | Brreg snapshot; absent snapshots use the bounded live fallback |
| `--output PATH` | `SIGNALPOST_OUTPUT` | Primary envelope JSONL |
| `--viewer-output PATH` | `SIGNALPOST_VIEWER_OUTPUT` | Self-contained HTML viewer |
| `--profiles-output PATH` | — | Profile checkpoint JSONL |
| `--report PATH` | — | Run report JSON |
| `--modules LIST` | — | Comma-separated module list |
| `--discovery {off,g3,g4}` | — | Website discovery gate |
| `--envelope-shape {starter,full,hybrid}` | `SIGNALPOST_ENVELOPE_SHAPE` | Primary envelope shape; hybrid is the default, starter is the rollback |
| `--resume` | — | Reuse complete profile rows |
| `--checkpoint-every N` | — | Checkpoint interval |
| `--previous-profiles PATH` | — | Material-change comparison source |
| `--changes-output PATH` | — | Material-change JSONL |
| `--cache PATH` | — | Local declared-universe cache |
| `--company-timeout SECONDS` | — | Per-company deadline |
| `--run-budget-seconds SECONDS` | `SIGNALPOST_RUN_BUDGET_SECONDS` | Global run budget; zero disables it |
| `--workers N` | `SIGNALPOST_WORKERS` | Network worker count |
| `--discovery-processes N` | `SIGNALPOST_DISCOVERY_PROCESSES` | Discovery process count |
| `--search-fill` / `--no-search-fill` | `SIGNALPOST_SEARCH_FILL` | Candidate-only optional search; no key is a no-op |
| `--search-budget N` | `SIGNALPOST_SEARCH_MAX_QUERIES` | Optional search query cap |
| `--nav-index PATH` | — | Complete, fresh NAV index |
| `--no-g4-name-postcode` | `SIGNALPOST_G4_NAME_POSTCODE=0` | Disable the audited G4 rule |
| `--no-g4-registry-floor` | `SIGNALPOST_G4_REGISTRY_FLOOR=0` | Disable the registry URL floor |
| `--g4-name-variants` | `SIGNALPOST_G4_NAME_VARIANTS=1` | Opt into bounded name variants |
| `--candidate-fagfolkguiden` | — | Opt into the candidate-only source |
| — | `SIGNALPOST_REGISTRY_LIVE_FALLBACK=0` | Disable live Brreg fallback |
| — | `SIGNALPOST_THIRD_PARTY_NEWS=1` | Enable approved third-party dated news (default on; `0` is the outer kill switch) |
| — | `SIGNALPOST_NEWS_FEED_BYTES=1` | Enable Google RSS feed-byte nominations/evidence (default on; `0` disables this path) |
| — | `SIGNALPOST_BING_NEWS=1` | Enable Bing RSS feed-byte nominations/evidence (default on; `0` disables Bing; subordinate to the outer news switch) |
| — | `SIGNALPOST_PRIMARY_FAMILIES=0` | Disable additive primary social/news/hiring blocks |
| — | `SIGNALPOST_CAREERS_URL=0` | Disable bounded careers-page URL probes |
| — | `SIGNALPOST_SOCIAL_V2=0` | Restore legacy social-link normalization and provenance |
| — | `SIGNALPOST_NEWS_V2=0` | Restore legacy sitemap activity nomination |
| — | `SIGNALPOST_REACHABILITY_PROBE=0` | Disable the warn-only fixed-host reachability probe |
| — | `SIGNALPOST_NAME_CANDIDATES=0` | Disable bounded name-derived candidate refinements |
| — | `SIGNALPOST_WIKIDATA_CACHE=0` | Disable the declared Wikidata candidate cache |
| — | `SIGNALPOST_CANDIDATE_SEEDS=PATH` / `0` | Enable the declared fill-only website seed nominations / disable them; default is on, `0` or empty is the kill switch |
| — | `SIGNALPOST_OVERTURE_SEEDS=0` | Disable the optional Overture place/name+postcode seed nominations; default is on and the all-seed switch above still wins |
| — | `SIGNALPOST_PRECISION_GUARDS=0` | Emergency rollback for S50 foreign/group and corroboration vetoes; default is on |
| — | `SIGNALPOST_RETRY_TRANSIENT=0` | Disable S50's one bounded post-pass retry for eligible transient registry/seed/Wikidata-cache failures |
| — | `SIGNALPOST_CAREERS_ONE_HOP=0` | Disable S50's one same-host homepage careers-link fetch; default is on |
| — | `SIGNALPOST_FINAL_PUBLISH_GATE=0` | Emergency rollback for S51's final foreign/group/corroboration website veto; default is on |
| — | `SIGNALPOST_HTTPS_PREFERENCE=0` | Restore legacy HTTP-first ordering for explicit HTTP candidates; default is HTTPS-first |
| — | `SIGNALPOST_EVIDENCE_ARCHIVE=0` | Disable local evidence-body archiving |
| — | `SIGNALPOST_EVIDENCE_DIR=PATH` | Select the evidence archive directory |

## Sources and declared caches

| Source | Runtime role | Status and licence |
| --- | --- | --- |
| Brønnøysundregistrene / NAV | Registry identity, registered sites, subunits and verified jobs | Official or declared local snapshots; see the run report for hashes and freshness |
| Wikidata P2333/P856 cache | Exact organisation-number candidate nomination | Optional declared CC0 cache; live identity proof is still required |
| `data/website-candidate-seeds.json.gz` | Kilde-derived website candidate nomination only | Default-on S50/S51 fill-only artifact; strong `crawl_orgnr`/`commoncrawl` seeds may fetch up to 3 identity pages, weak seeds remain homepage-only; the S51 final publish gate still applies; derived database under ODbL with upstream/source terms in [`data/website-candidate-seeds.LICENSE.md`](data/website-candidate-seeds.LICENSE.md) |
| `data/overture-website-seeds.json.gz` | Overture place website nomination matched to one Brreg name+postcode | Default-on fill-only candidate artifact from release `2026-10-21.0`; CDLA-Permissive-2.0, with input/output hashes and the licence recorded in [`data/overture-website-seeds.meta.json`](data/overture-website-seeds.meta.json) |
| `data/norwegian-news-places.json.gz` | Deterministic Brreg municipality and postal-town vocabulary for third-party-news precision gates | Committed, streamed from `data/brreg-enheter.csv`; input/output hashes and field counts are recorded in [`data/norwegian-news-places.meta.json`](data/norwegian-news-places.meta.json) |
| Company-controlled live pages | Published website, social, hiring and own-site activity evidence | Re-fetched under SSRF/robots/identity/domain-uniqueness gates with dated URL, hash and quote |

The S47/S49 seed artifacts are not evidence and do not bypass any gate. Seeds
are consulted only to fill a gap after every other website candidate fails to
publish; a seed sharing a name-derived domain is a separate second look and
cannot replace the original candidate. Rebuild the Kilde artifact with
`scripts/build/convert_kilde_seeds.py`; rebuild the Overture artifact with
`uv run --with pyarrow python scripts/build/convert_overture_seeds.py`.
The Overture build streams `data/brreg-enheter.csv` and never makes pyarrow a
runtime dependency. Do not commit `data/seeds-src/` or the staged Overture
Parquet input.

The default command is keyless and costs `$0`. Every published fact carries a
source URL, retrieval time, content hash, and a checkable verbatim quote when
the full contract has enough evidence to verify it; the fetched body is archived
locally for inspection. Missing evidence remains explicit and empty.

To rebuild a viewer from a full envelope JSONL:

```bash
uv run python scripts/demo/build_report.py \
  --envelopes submission/smoke-100/envelopes.jsonl \
  --output submission/smoke-100/viewer.html
```
