# hightv-epg

Exact-match XMLTV EPG for the HighTV launcher's Xtream panel.

- **Generator** (`epg/build.py`) runs twice daily in GitHub Actions
  (`.github/workflows/epg.yml`): it reads the live panel, keeps only the
  English-language channels with an `epg_channel_id`, maps each id to real
  schedule data (asb `guide-matched.xml.gz` + epgshare01 rippers via
  `epg/mapping.json`), drops 24/7-loop/event placeholder programmes, and emits
  an XMLTV guide **keyed by the panel's exact channel ids**.
- **Published assets** on the rolling GitHub release [`epg-latest`](../../releases/tag/epg-latest):

  | Asset | URL |
  | --- | --- |
  | `guide.xml.gz` | `https://github.com/EDGEL00P/hightv-epg/releases/download/epg-latest/guide.xml.gz` |
  | `covered.json` | `https://github.com/EDGEL00P/hightv-epg/releases/download/epg-latest/covered.json` |
  | `stats.json` | `https://github.com/EDGEL00P/hightv-epg/releases/download/epg-latest/stats.json` |

  `covered.json` lists every panel id that has real guide data. The app selects
  channels only from that list, so **100% of the channels the app shows have
  exact guide data**; `stats.json` reports coverage of all panel English ids
  and of the schedulable ones (schedule-less PPV / VOD / loop buckets excluded
  from that denominator).
- **Cloudflare Worker** (`worker/src/index.js`) is a thin edge cache in front of
  the release assets: `/guide.xml.gz`, `/covered.json`, `/stats.json`, `/health`.

## Setup (one-time)

1. Repository secrets (Settings → Secrets and variables → Actions):

   | Secret | Value |
   | --- | --- |
   | `XTREAM_SERVER` | panel root, e.g. `https://panel.example` |
   | `XTREAM_USER` | panel username |
   | `XTREAM_PASS` | panel password |

2. Actions → **EPG** → *Run workflow* (or push to `main`). The run publishes
   `guide.xml.gz`, `covered.json`, `stats.json` to release `epg-latest`.

## Cloudflare (Workers Builds, no API token)

1. Open the Cloudflare dashboard → **Workers & Pages** → **Create** →
   **Workers** → **Connect to Git** (Workers Builds).
2. Authorise GitHub and pick this repository (`EDGEL00P/hightv-epg`).
3. Project name: **`hightv-epg`** (matches `name` in `wrangler.toml`; the build
   runs `npx wrangler deploy` with the root `wrangler.toml`).
4. Deploy. Cloudflare connects the repo and redeploys on every push and on its
   git-integration schedule.
5. The Worker URL is `https://hightv-epg.<your-subdomain>.workers.dev`:
   - `…/guide.xml.gz`
   - `…/covered.json`
   - `…/health`

   The Worker reads the release assets from GitHub, so it needs no secrets.
   Give that `guide.xml.gz` URL to HighTV (or set
   `https://hightv-epg.<subdomain>.workers.dev/guide.xml.gz` as the default
   guide URL in the app; `--es epg-url <url>` / `HIGH_TV_EPG_URL` overrides at
   runtime and `--es guide-url <url>` still pins any guide unchanged).

## Local run

```bash
XTREAM_SERVER=https://panel.example XTREAM_USER=user XTREAM_PASS=pass python3 epg/build.py
```

Writes `dist/guide.xml.gz`, `dist/covered.json`, `dist/stats.json`. Requires
Python 3.10+ and only the standard library.

## Mapping (`epg/mapping.json`)

`panel epg id -> { s: source, c: source channel id }` where `s` is `asb` (same
id in the asb guide) or an epgshare01 ripper code (`UK1`, `US2`, `NZ1`, …).
Ids not present in the mapping (schedule-less PPV/VOD/loop buckets and channels
with no same-region guide source) are simply absent from the guide and from
`covered.json`.