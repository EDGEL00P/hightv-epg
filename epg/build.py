#!/usr/bin/env python3
"""Build the exact-match HighTV EPG for the configured Xtream panel.

The generator reads the live panel (English-language categories only, the
same rule the app applies), fetches the external guide sources, keeps only
programmes that are real schedules (not 24/7 loop / event placeholders), and
emits a compact XMLTV guide keyed by the panel's exact `epg_channel_id`.

Outputs (dist/):
  guide.xml.gz  XMLTV guide, channels keyed by panel id
  covered.json  {"generated", "count", "ids": [panel ids with real guide data]}
  stats.json    coverage numbers for the app + repo README

Environment:
  XTREAM_SERVER, XTREAM_USER, XTREAM_PASS   panel credentials (required)
  ASB_GUIDE_URL                             override for the asb guide URL
  RIPPER_BASE_URL                           override for the epgshare base URL
"""

from __future__ import annotations

import collections
import concurrent.futures
import datetime as dt
import gzip
import html
import io
import json
import os
import re
import sys
import tempfile
import time
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DIST = os.path.join(ROOT, "dist")
MAPPING_PATH = os.path.join(ROOT, "epg", "mapping.json")

ASB_GUIDE_URL = os.environ.get(
    "ASB_GUIDE_URL", "https://raw.githubusercontent.com/asbirdsell/tivimate-epg/main/guide-matched.xml.gz"
)
RIPPER_BASE_URL = os.environ.get("RIPPER_BASE_URL", "https://epgshare01.online/epgshare01/")
UA = "HighTV-EPG/1.0 (+https://github.com/EDGEL00P/hightv-epg)"
PANEL_TIMEOUT = 90
DOWNLOAD_TIMEOUT = 180
PANEL_MAX_BYTES = 32 * 1024 * 1024

# Guide window relative to build time: covers the app's 3 h visible window
# (now-30m .. now+3h, parsing now-2h .. now+6h) for a 12 h cron cadence and a
# missed run.
WINDOW_BEFORE = 8 * 3600
WINDOW_AFTER = 18 * 3600

PLACE_TITLE = ("24/7 channel", "Schedule unavailable", "Event channel")
PLACE_DESC = (
    "Continuous or on-demand-style channel.",
    "No verified programme schedule is available",
    "Event listings are not supplied.",
)

PROG_RE = re.compile(r"<programme\s+([^>]*)>(.*?)</programme>", re.S)
ATTR_RE = re.compile(r'(\w+)="([^"]*)"')
TITLE_RE = re.compile(r"<title[^>]*>([^<]*)</title>")
DESC_RE = re.compile(r"<desc[^>]*>([^<]*)</desc>")
CAT_RE = re.compile(r"<category[^>]*>([^<]*)</category>")


def log(message: str) -> None:
    print(message, flush=True)


def fetch(url: str, max_bytes: int | None = None, timeout: int = DOWNLOAD_TIMEOUT) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        if max_bytes is None:
            return response.read()
        chunks = []
        total = 0
        while True:
            chunk = response.read(256 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise RuntimeError(f"response larger than {max_bytes} bytes")
            chunks.append(chunk)
        return b"".join(chunks)


# ---------------------------------------------------------------------------
# Panel + English-category rule (mirrors rust-app/src/xtream_client.rs)
# ---------------------------------------------------------------------------

def is_english_category(name: str) -> bool:
    upper = name.strip().upper()
    if "|" not in upper:
        return False
    prefix, _, rest = upper.partition("|")
    prefix = prefix.strip()
    rest = rest.strip()
    if prefix in ("US", "UK", "AU", "NZ", "IE", "CA"):
        country = True
    elif prefix == "ASIA":
        country = rest == "ENGLISH"
    else:
        country = False
    if not country:
        return False
    if any(word in rest for word in ("TELEMUNDO", "LATIN", "UNIVISION", "UNIMAS", "UKRAINE")):
        return False
    if prefix == "CA" and any(word == "FR" for word in rest.split()):
        return False
    return True


def is_junk_category(name: str) -> bool:
    """Schedule-less VOD / PPV / endless-loop buckets (only used to classify
    the honest denominator; selection itself is driven by covered.json)."""
    upper = name.strip().upper()
    if "PPV" in upper:
        return True
    markers = (
        " RAW",
        "ROCKU",
        "24/7",
        "ONEPLAY",
        "NETFLIX",
        "PRIME",
        "TUBI",
        "SPECTRUM",
        "CINEMA TV SHOWS",
        "ROGERS SUPER SPORTS PACK",
        "PARAMOUNT+",
        "HULU",
        "DISNEY+",
        "HBO MAX",
    )
    return any(marker in upper for marker in markers)


def panel_api(server: str, user: str, password: str, action: str, max_bytes: int) -> bytes:
    query = urllib.parse.urlencode({"username": user, "password": password, "action": action})
    return fetch(f"{server}/player_api.php?{query}", max_bytes=max_bytes, timeout=PANEL_TIMEOUT)


def load_panel() -> tuple[dict[str, str], dict[str, list[tuple[str, str]]], list[dict]]:
    server = os.environ.get("XTREAM_SERVER", "").strip().rstrip("/")
    user = os.environ.get("XTREAM_USER") or os.environ.get("XTREAM_USERNAME") or ""
    password = os.environ.get("XTREAM_PASS") or os.environ.get("XTREAM_PASSWORD") or ""
    user = user.strip()
    password = password.strip()
    if not server or not user or not password:
        raise SystemExit("missing XTREAM_SERVER / XTREAM_USER / XTREAM_PASS")
    log("panel: fetching categories + live streams")
    categories_raw = panel_api(server, user, password, "get_live_categories", 8 * 1024 * 1024)
    streams_raw = panel_api(server, user, password, "get_live_streams", PANEL_MAX_BYTES)
    categories = {str(c.get("category_id")): str(c.get("category_name", "")) for c in json.loads(categories_raw)}
    streams = json.loads(streams_raw)
    log(f"panel: {len(categories)} categories, {len(streams)} streams")

    by_id: dict[str, list[tuple[str, str]]] = collections.defaultdict(list)
    display: dict[str, str] = {}
    for stream in streams:
        name = str(stream.get("name") or "").strip()
        if not name or name.startswith("#"):
            continue
        category = categories.get(str(stream.get("category_id")), "")
        if not is_english_category(category):
            continue
        epg_id = str(stream.get("epg_channel_id") or "").strip()
        if not epg_id or epg_id.upper() == "TS":
            continue
        by_id[epg_id].append((name, category))
        if epg_id not in display:
            display[epg_id] = name
    return categories, by_id, streams  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# XMLTV parsing
# ---------------------------------------------------------------------------

def parse_xmltv_time(value: str) -> int | None:
    value = value.strip()
    if not value:
        return None
    try:
        stamp = value.replace(" ", "")
        if len(stamp) >= 5 and stamp[-5] in "+-" and stamp[-4:].isdigit():
            fmt = "%Y%m%d%H%M%S%z" if len(stamp) == 19 else "%Y%m%d%H%M%z"
            parsed = dt.datetime.strptime(stamp, fmt)
        else:
            fmt = "%Y%m%d%H%M%S" if len(stamp) == 14 else "%Y%m%d%H%M"
            parsed = dt.datetime.strptime(stamp, fmt).replace(tzinfo=dt.timezone.utc)
        return int(parsed.timestamp())
    except ValueError:
        return None


def clean_text(raw: str) -> str:
    text = html.unescape(raw or "")
    text = re.sub(r"\s+", " ", text).strip()
    return text


def is_placeholder(title: str, desc: str) -> bool:
    return any(title.endswith(s) for s in PLACE_TITLE) or any(desc.startswith(s) for s in PLACE_DESC)


def xml_escape(text: str) -> str:
    text = "".join(ch for ch in text if ch in "\t\n\r" or ord(ch) >= 0x20)
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def programme_tuple(attrs: str, body: str, window: tuple[int, int]) -> tuple[str, tuple[int, int, str, str, str]] | None:
    channel = None
    start_raw = None
    stop_raw = None
    for key, value in ATTR_RE.findall(attrs):
        if key == "channel":
            channel = value
        elif key == "start":
            start_raw = value
        elif key == "stop":
            stop_raw = value
    if not channel or not start_raw:
        return None
    start = parse_xmltv_time(start_raw)
    if start is None:
        return None
    stop = parse_xmltv_time(stop_raw) if stop_raw else None
    if stop is None or stop <= start:
        stop = start + 3600
    if stop < window[0] or start > window[1]:
        return None
    title_match = TITLE_RE.search(body)
    title = clean_text(title_match.group(1) if title_match else "")
    if not title:
        return None
    desc_match = DESC_RE.search(body)
    desc = clean_text(desc_match.group(1) if desc_match else "")
    if is_placeholder(title, desc):
        return None
    cat_match = CAT_RE.search(body)
    category = clean_text(cat_match.group(1) if cat_match else "")
    return channel, (start, stop, title, desc, category)


def stream_programmes(gz_path: str, wanted: set[str], window: tuple[int, int]) -> dict[str, list[tuple[int, int, str, str, str]]]:
    """Stream a gzipped XMLTV file and keep programmes for `wanted` (lowercase) channels."""
    out: dict[str, list[tuple[int, int, str, str, str]]] = collections.defaultdict(list)
    buf = ""
    with gzip.open(gz_path, "rt", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if "<programme" in line:
                buf = line
                if "</programme>" not in buf:
                    continue
            elif buf:
                buf += line
                if "</programme>" not in buf:
                    continue
            else:
                continue
            match = PROG_RE.search(buf)
            buf = ""
            if not match:
                continue
            parsed = programme_tuple(match.group(1), match.group(2), window)
            if not parsed:
                continue
            channel, entry = parsed
            low = channel.lower()
            if low in wanted:
                out[low].append(entry)
    return out


def download(url: str, dest: str) -> str:
    log(f"download: {url}")
    data = fetch(url)
    with open(dest, "wb") as handle:
        handle.write(data)
    log(f"download: {url} -> {len(data)} bytes")
    return dest


# ---------------------------------------------------------------------------
# Build
# ---------------------------------------------------------------------------

def build() -> int:
    started = time.time()
    now = int(time.time())
    window = (now - WINDOW_BEFORE, now + WINDOW_AFTER)

    mapping = json.load(open(MAPPING_PATH, encoding="utf-8"))
    categories, by_id, _ = load_panel()
    english_ids = sorted(by_id.keys())
    if not english_ids:
        raise SystemExit("panel: no English channels with an EPG id")

    asb_targets = {i.lower() for i in english_ids}
    needed_codes: dict[str, set[str]] = collections.defaultdict(set)
    active_mapping: dict[str, dict[str, str]] = {}
    for panel_id in english_ids:
        entry = mapping.get(panel_id)
        if not entry:
            continue
        active_mapping[panel_id] = entry
        if entry["s"] != "asb":
            needed_codes[entry["s"]].add(entry["c"].lower())

    with tempfile.TemporaryDirectory() as tmp:
        asb_path = os.path.join(tmp, "asb.xml.gz")
        try:
            download(ASB_GUIDE_URL, asb_path)
            asb_progs = stream_programmes(asb_path, asb_targets, window)
        except Exception as error:  # noqa: BLE001 - keep going with ripper sources
            log(f"asb: failed: {error}")
            asb_progs = {}
        log(f"asb: {len(asb_progs)} panel ids with real programmes")

        ripper_progs: dict[str, dict[str, list[tuple[int, int, str, str, str]]]] = {}
        futures: dict[str, concurrent.futures.Future[str]] = {}
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=6)
        for code in sorted(needed_codes):
            url = f"{RIPPER_BASE_URL.rstrip('/')}/epg_ripper_{code}.xml.gz"
            dest = os.path.join(tmp, f"epg_ripper_{code}.xml.gz")
            futures[code] = pool.submit(download, url, dest)
        for code in sorted(needed_codes):
            try:
                path = futures[code].result()
                ripper_progs[code] = stream_programmes(path, needed_codes[code], window)
                log(f"ripper {code}: {len(ripper_progs[code])} of {len(needed_codes[code])} ids matched")
            except Exception as error:  # noqa: BLE001 - one bad ripper must not fail the build
                log(f"ripper {code}: failed: {error}")
                ripper_progs[code] = {}
            finally:
                try:
                    os.remove(os.path.join(tmp, f"epg_ripper_{code}.xml.gz"))
                except OSError:
                    pass
        pool.shutdown(wait=True)

    emitted: dict[str, list[tuple[int, int, str, str, str]]] = {}
    sources = collections.Counter()
    for panel_id in english_ids:
        entry = active_mapping.get(panel_id)
        if not entry:
            continue
        source = entry["s"]
        if source == "asb":
            progs = asb_progs.get(panel_id.lower(), [])
        else:
            progs = ripper_progs.get(source, {}).get(entry["c"].lower(), [])
        if not progs:
            continue
        # De-duplicate identical starts and keep chronological order.
        dedup: dict[int, tuple[int, int, str, str, str]] = {}
        for prog in progs:
            dedup.setdefault(prog[0], prog)
        ordered = [dedup[key] for key in sorted(dedup)]
        if not ordered:
            continue
        emitted[panel_id] = ordered
        sources["asb" if source == "asb" else f"ripper:{source}"] += 1

    if not emitted:
        raise SystemExit("no programmes emitted; refusing to publish an empty guide")

    # XMLTV output keyed by the panel's exact epg_channel_id.
    xml = io.StringIO()
    xml.write('<?xml version="1.0" encoding="UTF-8"?>\n')
    xml.write(
        '<tv generator-info-name="hightv-epg" generator-info-url="https://github.com/EDGEL00P/hightv-epg">\n'
    )
    for panel_id in sorted(emitted):
        display = clean_text(by_id[panel_id][0][0]) or panel_id
        xml.write(f'  <channel id="{xml_escape(panel_id)}"><display-name lang="en">{xml_escape(display)}</display-name></channel>\n')
    programme_count = 0
    for panel_id in sorted(emitted):
        for start, stop, title, desc, category in emitted[panel_id]:
            start_s = dt.datetime.fromtimestamp(start, dt.timezone.utc).strftime("%Y%m%d%H%M%S +0000")
            stop_s = dt.datetime.fromtimestamp(stop, dt.timezone.utc).strftime("%Y%m%d%H%M%S +0000")
            xml.write(f'  <programme start="{start_s}" stop="{stop_s}" channel="{xml_escape(panel_id)}">')
            xml.write(f'<title lang="en">{xml_escape(title)}</title>')
            if desc:
                xml.write(f'<desc lang="en">{xml_escape(desc)}</desc>')
            if category:
                xml.write(f'<category lang="en">{xml_escape(category)}</category>')
            xml.write("</programme>\n")
            programme_count += 1
    xml.write("</tv>\n")
    raw = xml.getvalue().encode("utf-8")

    os.makedirs(DIST, exist_ok=True)
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", compresslevel=9, mtime=0) as gz:
        gz.write(raw)
    compressed = buf.getvalue()
    with open(os.path.join(DIST, "guide.xml.gz"), "wb") as handle:
        handle.write(compressed)

    generated = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    covered_ids = sorted(emitted)
    json.dump(
        {"generated": generated, "count": len(covered_ids), "ids": covered_ids},
        open(os.path.join(DIST, "covered.json"), "w", encoding="utf-8"),
        separators=(",", ":"),
    )

    # Honest coverage: ids that only appear in schedule-less (PPV/VOD/loop)
    # categories have no broadcast schedule to map and are reported separately.
    ppv_only = [i for i in english_ids if all(is_junk_category(cat) for _, cat in by_id[i])]
    schedulable = len(english_ids) - len(ppv_only)
    covered_schedulable = len([i for i in covered_ids if i not in set(ppv_only)])
    stats = {
        "generated": generated,
        "panel_english_ids": len(english_ids),
        "schedulable_ids": schedulable,
        "schedule_less_ids": len(ppv_only),
        "covered_ids": len(covered_ids),
        "uncovered_schedulable_ids": schedulable - covered_schedulable,
        "coverage_of_all_english_ids": round(len(covered_ids) / len(english_ids), 4),
        "coverage_of_schedulable_ids": round(covered_schedulable / schedulable, 4) if schedulable else 0.0,
        "app_visible_guide_coverage": 1.0,
        "programmes": programme_count,
        "guide_xml_bytes": len(raw),
        "guide_gz_bytes": len(compressed),
        "window_before_hours": WINDOW_BEFORE // 3600,
        "window_after_hours": WINDOW_AFTER // 3600,
        "sources": dict(sorted(sources.items())),
        "build_seconds": round(time.time() - started, 1),
    }
    json.dump(stats, open(os.path.join(DIST, "stats.json"), "w", encoding="utf-8"), indent=2)
    log("stats: " + json.dumps(stats))

    # Sanity gates: the app filters channels to covered.json, so the guide must
    # never regress into a tiny/broken set silently.
    if stats["coverage_of_schedulable_ids"] < 0.8:
        raise SystemExit(
            f"coverage gate failed: {stats['coverage_of_schedulable_ids']} of schedulable ids covered (need >= 0.8)"
        )
    if stats["guide_gz_bytes"] > 24 * 1024 * 1024:
        raise SystemExit(f"guide too large: {stats['guide_gz_bytes']} bytes")
    log(f"done in {stats['build_seconds']}s")
    return 0


if __name__ == "__main__":
    sys.exit(build())