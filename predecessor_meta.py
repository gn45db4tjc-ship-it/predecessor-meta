# -*- coding: utf-8 -*-
"""
Predecessor Meta Tool
=====================
Fetches live Predecessor data from statz.gg and omeda.city, computes pairing
synergies, matchups and comp coverage, writes a data bundle (JSON) to disk, and
renders a self-contained HTML page ("Predecessor Meta.html") from that bundle.

Windows + Python 3.10 or newer. Standard library only - nothing to pip install.

Normal use is via "Predecessor Meta Tool.bat". Command line options:
  python predecessor_meta.py                 local app; show dated cache and refresh in the background
  python predecessor_meta.py --refresh       explicit refresh (every normal opening already refreshes)
  python predecessor_meta.py --once          fetch, write JSON and standalone HTML, then exit
  python predecessor_meta.py --render-only   rebuild the HTML from the latest bundle without fetching
  python predecessor_meta.py --bracket platinum   use another rank bracket (bronze..paragon) this run
  python predecessor_meta.py --no-open       start without opening a browser tab
  python predecessor_meta.py --no-fetch --data-dir DIR   isolated developer cache/UI verification

File layout (all next to this script):
  ui.html / ui.js          interface template and behavior, inlined at render time
  engine.js               independent recommendation engine, inlined at render time
  visor_look.js           Visor colours for the local app only (section 12b), inlined into its own pages
  reviewed_guidance.json   dated advice and reviewed official field corrections
  settings.json           bracket and request settings (legacy fields preserved)
  data/bundle_*.json      one bundle per patch + bracket (the cache)
  data/latest_bundle.json the bundle that was rendered most recently
  snapshots/tierlist_*.json  small tier-list snapshots, one per live run (patch-over-patch view)
  Predecessor Meta.html   the rendered page

Sections in this file:
  1. CONFIG
  2. HTTP (polite fetching)
  3. STATZ INGESTION   <-- every bit of statz.gg parsing lives here. If statz changes, fix it here.
  4. OMEDA INGESTION   <-- every bit of omeda.city parsing lives here.
  5. NORMALIZE + JOIN
  6. KIT TAGGING (derived from omeda ability text)
  7. SYNERGY + MATCHUP COMPUTATION
  8. SNAPSHOTS + PATCH-OVER-PATCH
  9. BUNDLE + CACHE
 10. RENDER
 11. OFFICIAL PATCH REVIEW, VALIDATION, COLLECTOR, LOCAL SERVER + MAIN
"""

import argparse
import copy
import errno
import hashlib
import secrets
import socket
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import concurrent.futures
import datetime as dt
import html as htmllib
import json
import math
import os
import re
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

# ============================================================================
# 1. CONFIG
# ============================================================================

VERSION = "2.59.0"
TOOL_DIR = Path(__file__).resolve().parent
DATA_DIR = TOOL_DIR / "data"
SNAP_DIR = TOOL_DIR / "snapshots"
UI_TEMPLATE = TOOL_DIR / "ui.html"
OUT_HTML = TOOL_DIR / "Predecessor Meta.html"
OUT_HTML_OFFLINE = TOOL_DIR / "Predecessor Meta (offline).html"
SETTINGS_FILE = TOOL_DIR / "settings.json"
# Test staging may pair a dated historical fixture with its own dated review packet (tests/stage_preview.py).
# Production never sets this; the packet is always TOOL_DIR/reviewed_guidance.json.
GUIDANCE_PACKET_OVERRIDE = None


def guidance_packet_path():
    return Path(GUIDANCE_PACKET_OVERRIDE) if GUIDANCE_PACKET_OVERRIDE else TOOL_DIR / 'reviewed_guidance.json'


def guidance_fingerprint():
    """Names the reviewed packet and its same-patch supplement a bundle was enriched with (2.44.0), and since 18 Dec 2026
    the official additions (a new hero and items). Publication re-applies the review when it differs, so a merged
    review reaches the site at the next publication."""
    digest = hashlib.sha256()
    for path in (guidance_packet_path(), patch_support.PATH, patch_support.ADDITIONS_PATH):
        try:
            digest.update(Path(path).read_bytes())
        except OSError:
            digest.update(b'missing:' + str(path).encode('utf8'))
    return digest.hexdigest()[:16]
LATEST_BUNDLE = DATA_DIR / "latest_bundle.json"
OFFLINE_BUNDLE = DATA_DIR / "offline_bundle.json"

DEFAULT_SETTINGS = {"bracket": "gold", "max_age_hours": 24, "concurrency": 5, "open_browser": True}

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) PredecessorMetaTool/%s "
              "(personal planning tool; Python urllib)" % VERSION)
STATZ_BASE = "https://statz.gg"
OMEDA_BASE = "https://omeda.city"
# 2.43.0: the public website, read for its app version so the Windows app can say when it is behind (a notice only).
PUBLIC_SITE = "https://gn45db4tjc-ship-it.github.io/predecessor-meta/"
WEBSITE_CHECK_SECONDS = 6 * 3600
BRACKETS = ["bronze", "silver", "gold", "platinum", "diamond", "master", "paragon"]
STATZ_DISCONTINUED_AFTER = {"paragon": "1.18"}


def statz_discontinued_after(bracket):
    return STATZ_DISCONTINUED_AFTER.get(str(bracket or "").strip().lower())

# Internal role vocabulary. Jungle first because that is the user's main role.
ROLES = ["jungle", "offlane", "midlane", "carry", "support"]
ROLE_LABEL = {"jungle": "Jungle", "offlane": "Offlane", "midlane": "Midlane", "carry": "Carry", "support": "Support"}
TIER_ORDER = {"S+": 0, "S": 1, "A": 2, "B": 3, "C": 4, "D": 5}

REQUEST_STAGGER = 0.2      # seconds between submitting requests to statz (politeness)
REQUEST_TIMEOUT = 25       # seconds per statz request
OMEDA_TIMEOUT = 25         # omeda.city can be slow (heroes.json took 18 s once)
MIN_PAIR_GAMES = 100        # pairs with fewer games are hidden from ranking
THIN_PAIR_GAMES = 100      # pairs with fewer games are shown but marked "thin"
FAILED_PAGE_ERROR_SHARE = 0.10   # more than this share of hero pages failing is a red-banner error, not a warning

T_START = time.time()
SETTINGS_PROBLEMS = []     # human-readable problems with settings.json; shown in the page's warning box


def log(msg):
    print("[%6.1fs] %s" % (time.time() - T_START, msg), flush=True)


def now_utc():
    return dt.datetime.now(dt.timezone.utc)


def iso(t):
    return t.astimezone().isoformat(timespec="seconds")


def load_settings():
    s = dict(DEFAULT_SETTINGS)
    if not SETTINGS_FILE.exists():
        return s
    try:
        user = json.loads(SETTINGS_FILE.read_text(encoding="utf-8-sig"))
        if not isinstance(user, dict):
            raise ValueError("top level is not an object")
    except Exception as e:
        SETTINGS_PROBLEMS.append("settings.json could not be read (%s); all defaults used" % e)
        log("WARNING: " + SETTINGS_PROBLEMS[-1])
        return s

    def num(key, lo, hi, cast):
        v = user.get(key)
        if v is None:
            return
        try:
            x = cast(v)
            if not (lo <= x <= hi):
                raise ValueError("outside %s..%s" % (lo, hi))
            s[key] = x
        except Exception as e:
            SETTINGS_PROBLEMS.append("settings.json %r = %r ignored (%s); default %r used" % (key, v, e, DEFAULT_SETTINGS[key]))

    num("max_age_hours", 0, 24 * 365, float)
    num("concurrency", 1, 5, int)
    if user.get("bracket") is not None:
        b = str(user["bracket"]).strip().lower()
        if b in BRACKETS:
            s["bracket"] = b
        else:
            SETTINGS_PROBLEMS.append("settings.json 'bracket' = %r is not one of %s; default 'gold' used" % (user["bracket"], ", ".join(BRACKETS)))
    if user.get("open_browser") is not None:
        s["open_browser"] = str(user["open_browser"]).strip().lower() in ("true", "1", "yes", "on")
    for p in SETTINGS_PROBLEMS:
        log("WARNING: " + p)
    return s


# ============================================================================
# 2. HTTP (polite fetching)
# ============================================================================

class FetchError(Exception):
    pass


class SourceBlocked(FetchError):
    """Raised on HTTP 429/403: the site is rate-limiting or blocking us. We stop, we do not hammer."""


# What a same-day Pred.gg retry must never follow (an access answer, a pause or a stop) and what another collection can
# fix (a dropped or timed-out connection, or a server error). static_publish.pred_retryable reads published error details
# with PRED_STOP and PRED_TRANSIENT. pred_page_failure reads an HTTP status only from a number (pred_page_status), and
# applies PRED_STOP_WORDS and PRED_NETWORK to trusted local exception text to choose a fixed category: a bare number in
# that text is a transport detail such as IncompleteRead's byte counts, never a status (2.53.3; PR #261).
PRED_STOP_WORDS = re.compile(r'blocked|rate.limit|paused|stopped|access', re.I)
PRED_STOP = re.compile(r'\b(?:401|403|429)\b|' + PRED_STOP_WORDS.pattern, re.I)
PRED_NETWORK = re.compile(r'URLError|SSL|EOF|timed out|[Tt]imeout|Connection\w*Error|RemoteDisconnected|IncompleteRead|temporar', re.I)
PRED_TRANSIENT = re.compile(r'HTTP 5\d\d\b|' + PRED_NETWORK.pattern, re.I)
# Windows socket errors for a timed-out request: 121 (the semaphore timeout period has expired) and 10060 (WSAETIMEDOUT).
TIMEOUT_WINERRORS = (121, 10060)


# http.client raises OSError('Tunnel connection failed: <code> <reason>') when a proxy refuses CONNECT, and urllib wraps it
# in URLError. Only that standard-library prefix at the very start of the OSError's own message counts, so a proxy's
# 401/403/429 is an access answer (VERIFY-5, PR #261) while a byte count or page text naming a number never is.
TUNNEL_FAILURE = re.compile(r'Tunnel connection failed: ([1-5]\d\d)(?:\s|$)')


def tunnel_status(error):
    """The status a proxy answered CONNECT with, or None. Follows a URLError's reason; reads no other text."""
    seen = set()
    while isinstance(error, BaseException) and id(error) not in seen:
        seen.add(id(error))
        if 'URLError' in {c.__name__ for c in type(error).__mro__}:
            error = getattr(error, 'reason', None); continue
        if isinstance(error, OSError) and error.args and isinstance(error.args[0], str):
            m = TUNNEL_FAILURE.match(error.args[0])
            return int(m.group(1)) if m else None
        return None
    return None


def fetch_failure_category(error):
    """'timeout', 'connection' or None for an exception http_get caught, from its class and error numbers only (no
    message text), so a localized or unusual message still reads as what it is."""
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        names = {c.__name__ for c in type(error).__mro__}
        number = getattr(error, 'winerror', None) if isinstance(getattr(error, 'winerror', None), int) else None
        if names & {'TimeoutError', 'timeout'} or number in TIMEOUT_WINERRORS or getattr(error, 'errno', None) == getattr(errno, 'ETIMEDOUT', -1):
            return 'timeout'
        if names & {'ConnectionError', 'RemoteDisconnected', 'IncompleteRead', 'SSLError', 'EOFError'}:
            return 'connection'
        # urllib wraps a socket failure in URLError; its reason is the underlying exception.
        if 'URLError' in names:
            reason = getattr(error, 'reason', None)
            if isinstance(reason, BaseException): error = reason; continue
            return 'connection'
        break
    return None


ABORT = threading.Event()   # set when statz.gg blocks a request; only statz requests honour it


def http_get(url, timeout=REQUEST_TIMEOUT, retries=0):
    """GET once by default; opt-in bounded retries only on 5xx/network errors, never 4xx."""
    last = None
    for attempt in range(retries + 1):
        if ABORT.is_set() and url.startswith(STATZ_BASE):
            raise FetchError("aborted: an earlier request to statz.gg was blocked")
        t0 = time.time()
        try:
            headers = {
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            }
            if url.startswith("https://www.predecessorgame.com/"):
                # The official site repeatedly reset the mixed browser/API header
                # profile. A plainly identified document request works with urllib;
                # no alternate transport, browser impersonation or extra retry.
                headers = {"User-Agent": "PredecessorMetaTool/%s (personal planning tool; Windows verification)" % VERSION,
                           "Accept": "*/*"}
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                charset = resp.headers.get_content_charset() or "utf-8"
                return raw.decode(charset, "replace"), resp.status, round(time.time() - t0, 2)
        except urllib.error.HTTPError as e:
            if e.code in (429, 403):
                if url.startswith(STATZ_BASE):
                    ABORT.set()
                raise SourceBlocked("HTTP %d from %s - the site is rate-limiting or blocking requests; stopping." % (e.code, url))
            last = FetchError("HTTP %d for %s" % (e.code, url))
            if e.code < 500:
                raise last
        except Exception as e:
            last = FetchError("%s: %s (for %s)" % (type(e).__name__, e, url))
            last.category = fetch_failure_category(e)
            last.proxy_status = tunnel_status(e)
        if attempt < retries:
            time.sleep(1.5)
    raise last


# ============================================================================
# 3. STATZ INGESTION  (all statz.gg parsing lives here)
# ============================================================================
#
# Facts verified 2026-09-07 against statz.gg (Patch 1.16):
#   * Tier list: https://statz.gg/predecessor/hero-tier-list/{bracket}
#       - server-rendered <tr class="stats-table-row"> rows; attributes are UNQUOTED
#         (href=/predecessor/heroes/grux/build/jungle, src=/images/predecessor/hero-image-data/Grux.webp)
#       - the ?role= query string does nothing server-side
#       - active bracket label sits in <div id="rankDropdownToggle"><span>Gold+</span>
#   * Hero page: https://statz.gg/predecessor/heroes/{slug}/build/{role}/{bracket}
#       - embeds  var laneStats = {...};  var abilities = {...};  var items = {...};  var perks = {...};  var heroes = [...];
#       - a hero/role with no data (or a nonexistent hero) returns HTTP 200 with  var laneStats = null;
#         so the parser validates CONTENT, never trusts the status code
#       - heroLanes.teamMatesStats lists ONLY teammates the hero wins with (every entry >= ~51% in the
#         2026-09-07 sample, sorted by win rate). It is a censored "best teammates" list, not a full sample.
#       - lane_counters / strong_against are capped at 8 entries each per build variant.
#   * Bracket is a URL path segment (bronze/silver/gold/platinum/diamond/master/paragon in the app), meaning "that rank and above".
#     No segment == gold. laneStats.ranked reports the bracket ("Gold").
#   * Verified 2026-11-13 (Patch 1.18, after Master tier was added between Diamond I and Paragon):
#     statz.gg #rankDropdownOptions offers bronze/silver/gold/platinum/diamond/master and no longer lists paragon;
#     /predecessor/hero-tier-list/paragon returns HTTP 200 with #rankDropdownToggle "Paragon+" and an empty <tbody>.
#     Unlisted brackets must fail loudly and are never mapped to a neighbouring bracket.
#   * Verified 2026-12-16 (Patch 1.19 week): the Gold+ option links to /predecessor/hero-tier-list with no segment
#     (the other options keep theirs). An option link without a segment is the default bracket, gold.
#   * Image names: hero portraits are harvested from the tier list; perk and item icons follow
#     display_name.replace(' ', '-') + '.webp' (verified on every harvested example).

class StatzParseError(Exception):
    pass


STATZ_MAX_HTML_CHARS = 8 * 1024 * 1024
STATZ_MAX_STRICT_DEPTH = 256
STATZ_MAX_DROPDOWN_OPTIONS = 64
STATZ_DEFAULT_BRACKET = "gold"
PATCH_RX = re.compile(r"Patch\s+(\d+\.\d+(?:\.\d+)?)")
STATZ_WS_RX = re.compile(r"\s+")
EXPECTED_TIERLIST_HEADERS = ["rank", "role", "hero", "tier", "win rate", "pick rate", "matches"]
STATZ_VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})
STATZ_DROPDOWN_DISALLOWED_TAGS = frozenset({
    "article", "aside", "body", "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6",
    "head", "header", "html", "main", "nav", "p", "script", "section", "style",
    "table", "tbody", "td", "tfoot", "th", "thead", "title", "tr",
})
STATZ_TABLE_TAGS = frozenset({"table", "thead", "tbody", "tfoot", "tr", "th", "td"})
STATZ_RAW_TABLE_TAG_RX = re.compile(r"<(?:\s*/)?\s*(?:table|thead|tbody|tfoot|tr|td|th)\b", re.I)
STATZ_QUOTED_ATTR_RX = re.compile(r"'[^']*'|\"[^\"]*\"")
# 16 Dec 2026: statz.gg now writes `var heroes = [...] || [];` (an empty fallback for pages that set no list). The value
# before the fallback is the data; only an empty literal fallback is accepted, so no other expression passes as data.
STATZ_SCRIPT_VAR_TERM_RX = re.compile(r"\s*(?:\|\|\s*(?:\[\s*\]|\{\s*\})\s*)?;[ \t\f\v]*(?:\r?\n|</script>|$)", re.I)
STATZ_SCRIPT_SEMI_RX = re.compile(r";[ \t\f\v]*(?:\r?\n|</script>|$)", re.I)
STATZ_TIERLIST_OPT_HREF_RX = re.compile(
    r"^(?:https?://statz\.gg)?/predecessor/hero-tier-list(?:/([a-z0-9-]+))?/?$",
    re.I,
)
STATZ_HERO_OPT_HREF_RX = re.compile(
    r"^(?:https?://statz\.gg)?/predecessor/heroes/[a-z0-9-]+/build/[a-z]+(?:/([a-z0-9-]+))?/?$",
    re.I,
)
STATZ_BUILD_HREF_RX = re.compile(
    r"^(?:https?://statz\.gg)?(/predecessor/heroes/([a-z0-9-]+)/build/([a-z]+))(?:/([a-z0-9-]+))?/?$",
    re.I,
)
STATZ_HERO_IMG_RX = re.compile(r"(?:^|/)hero-image-data/([^\s/?#\"'>]+)$")
STATZ_TIER_CLASS_RX = re.compile(r"^tier-[a-z0-9+-]+$", re.I)
STATZ_IMAGE_HARVEST_RXS = (
    ("heroes", re.compile(r"/images/predecessor/hero-image-data/([^\s\"'>$/?#]{1,200}\.webp)")),
    ("items", re.compile(r"/images/predecessor/item-images/([^\s\"'>$/?#]{1,200}\.webp)")),
    ("perks", re.compile(r"/images/predecessor/perk-images/([^\s\"'>$/?#]{1,200}\.webp)")),
)


def statz_tierlist_url(bracket):
    return "%s/predecessor/hero-tier-list/%s" % (STATZ_BASE, bracket)


def statz_hero_url(slug, role, bracket):
    return "%s/predecessor/heroes/%s/build/%s/%s" % (STATZ_BASE, slug, role, bracket)


def statz_script_var(html, name):
    """Return (found, value) for a `var NAME = <json>;` block embedded in a statz page."""
    decl_rx = re.compile(r"\bvar\s+%s\s*=\s*" % re.escape(name))
    decoder = json.JSONDecoder()
    scan_budget = max(len(html) * 4, 262_144)
    scanned = 0
    term_m = None
    term_is_script_close = False
    chunk_start = 0
    chunk_end = 0
    chunk = ""
    for m in decl_rx.finditer(html):
        pos = m.end()
        if html.startswith("null", pos):
            end = pos + 4
            if STATZ_SCRIPT_VAR_TERM_RX.match(html, end):
                return True, None
            continue
        if pos >= len(html) or html[pos] not in "{[":
            continue
        if term_m is None or pos > term_m.start():
            term_m = STATZ_SCRIPT_SEMI_RX.search(html, pos)
            if term_m is None:
                return False, None
            term_is_script_close = (
                term_m.end() - term_m.start() >= 9
                and html[term_m.end() - 9 : term_m.end()].lower() == "</script>"
            )
            chunk_start = pos
            chunk_end = min(term_m.start(), chunk_start + 8_192)
            chunk = html[chunk_start:chunk_end]
        elif pos - chunk_start >= 4_096 or pos >= chunk_end:
            chunk_start = pos
            chunk_end = min(term_m.start(), chunk_start + 8_192)
            chunk = html[chunk_start:chunk_end]
        region_start = chunk_start
        region_limit = chunk_end
        region = chunk
        local_pos = pos - region_start
        try:
            while True:
                try:
                    val, local_end = decoder.raw_decode(region, local_pos)
                    end = region_start + local_end
                    scanned += max(1, local_end - local_pos)
                    break
                except json.JSONDecodeError as exc:
                    if region_limit < term_m.start() and (
                        exc.pos >= len(region) - 16 or exc.msg.startswith("Unterminated string")
                    ):
                        scanned += max(1, len(region) - local_pos)
                        if scanned > scan_budget:
                            raise StatzParseError("script variable %r exceeded JSON scan budget" % name) from exc
                        next_span = max(65_536, (region_limit - pos) * 8)
                        region_start = pos
                        local_pos = 0
                        region_limit = min(term_m.start(), pos + next_span)
                        region = html[region_start:region_limit]
                        continue
                    raise
        except json.JSONDecodeError as exc:
            scanned += max(1, exc.pos - local_pos)
            while term_is_script_close and exc.msg.startswith("Unterminated string"):
                next_term = STATZ_SCRIPT_SEMI_RX.search(html, term_m.end())
                if next_term is None:
                    break
                term_m = next_term
                region_start = pos
                region_limit = term_m.start()
                region = html[region_start:region_limit]
                term_is_script_close = (
                    term_m.end() - term_m.start() >= 9
                    and html[term_m.end() - 9 : term_m.end()].lower() == "</script>"
                )
                chunk_start = pos
                chunk_end = min(term_m.start(), chunk_start + 8_192)
                chunk = html[chunk_start:chunk_end]
                scanned += max(1, len(region))
                if scanned > scan_budget:
                    raise StatzParseError("script variable %r exceeded JSON scan budget" % name) from exc
                retry_pos = 0
                try:
                    val, local_end = decoder.raw_decode(region, retry_pos)
                    end = region_start + local_end
                    if STATZ_SCRIPT_VAR_TERM_RX.match(html, end):
                        return True, val
                    break
                except json.JSONDecodeError as exc2:
                    exc = exc2
                    scanned += max(1, exc.pos - retry_pos)
                    if scanned > scan_budget:
                        raise StatzParseError("script variable %r exceeded JSON scan budget" % name) from exc
                except RecursionError as exc2:
                    raise StatzParseError("script variable %r exceeded JSON nesting limit" % name) from exc2
                except ValueError as exc2:
                    raise StatzParseError("script variable %r contains invalid numeric literal: %s" % (name, exc2)) from exc2
            if scanned > scan_budget:
                raise StatzParseError("script variable %r exceeded JSON scan budget" % name) from exc
            continue
        except RecursionError as exc:
            raise StatzParseError("script variable %r exceeded JSON nesting limit" % name) from exc
        except ValueError as exc:
            raise StatzParseError("script variable %r contains invalid numeric literal: %s" % (name, exc)) from exc
        if scanned > scan_budget:
            raise StatzParseError("script variable %r exceeded JSON scan budget" % name)
        if STATZ_SCRIPT_VAR_TERM_RX.match(html, end):
            return True, val
    return False, None


def statz_role_normalize(lane):
    """statz uses 'Support', 'Midlane' ...; internal vocabulary is lowercase."""
    r = str(lane or "").strip().lower()
    if r not in ROLES:
        raise StatzParseError("unknown statz role/lane value: %r" % lane)
    return r


def statz_image_name(display_name):
    """statz's own JS rule for portrait/perk/item icons: display name with spaces -> hyphens."""
    return str(display_name).replace(" ", "-") + ".webp"


def _pct(s):
    txt = str(s).strip()
    if not txt.endswith("%"):
        raise ValueError("expected percentage ending in '%%', got %r" % (s,))
    return float(txt[:-1].strip())


def _int(s):
    return int(str(s).strip().replace(",", ""))


class _StatzDropdownParser(HTMLParser):
    """Linear-time HTMLParser extracting and validating only the #rankDropdown* container."""

    def __init__(self, context, option_href_rx):
        super().__init__(convert_charrefs=True)
        self.context = context
        self.option_href_rx = option_href_rx
        self.stack = []
        self.wrap_seen = 0
        self.toggle_seen = 0
        self.toggle_span_seen = 0
        self.menu_seen = 0
        self.options_seen = 0
        self.in_wrap = 0
        self.in_toggle = 0
        self.in_toggle_span = 0
        self.in_menu = 0
        self.in_options = 0
        self.in_option_a = False
        self._toggle_parts = []
        self._opt_seg = None
        self._opt_parts = []
        self.bracket_label = None
        self.options = []
        self._seen_option_segs = set()

    def reset(self):
        self._raw_pos = 0
        super().reset()

    def goahead(self, end):
        self._raw_pos = 0
        return super().goahead(end)

    def updatepos(self, i, j):
        self._raw_pos = j
        return super().updatepos(i, j)

    def _check_raw_starttag(self):
        start_text = self.get_starttag_text() or ""
        if start_text.find("<", 1) != -1:
            unquoted = STATZ_QUOTED_ATTR_RX.sub("", start_text[1:])
            if "<" in unquoted:
                return unquoted
        return None

    def _in_strict_container(self):
        return bool(self.in_wrap or self.in_toggle or self.in_menu or self.in_options)

    def _push(self, tag, marker=None):
        if tag in STATZ_VOID_TAGS:
            return
        eff = marker if marker is not None else ("strict_inner" if self._in_strict_container() else None)
        if eff is None:
            return
        if len(self.stack) >= STATZ_MAX_STRICT_DEPTH:
            raise StatzParseError("%s: HTML nesting inside container exceeds maximum depth (%d)"
                                  % (self.context, STATZ_MAX_STRICT_DEPTH))
        self.stack.append((tag, eff))

    @staticmethod
    def _attr_map(attrs):
        d = {}
        for k, v in attrs:
            k_low = k.lower()
            if k_low not in d:
                d[k_low] = v
        el_id_low = (d.get("id") or "").strip().lower()
        classes = {c.lower() for c in (d.get("class") or "").split()}
        return d, el_id_low, classes

    def _on_pop_marker(self, tag, marker):
        if marker == "rank_dropdown_wrap":
            self.in_wrap -= 1
        elif marker == "toggle":
            self.in_toggle -= 1
            if self.toggle_span_seen:
                self.bracket_label = STATZ_WS_RX.sub(" ", "".join(self._toggle_parts)).strip()
        elif marker == "toggle_span":
            self.in_toggle_span -= 1
        elif marker == "menu":
            self.in_menu -= 1
        elif marker == "options":
            self.in_options -= 1
        elif marker == "option_a":
            self.in_option_a = False
            lbl = STATZ_WS_RX.sub(" ", "".join(self._opt_parts)).strip()
            if not lbl:
                raise StatzParseError("%s: empty option label inside rankDropdownOptions" % self.context)
            if self._opt_seg in self._seen_option_segs:
                raise StatzParseError("%s: duplicate bracket option %r inside rankDropdownOptions"
                                      % (self.context, self._opt_seg))
            if len(self.options) >= STATZ_MAX_DROPDOWN_OPTIONS:
                raise StatzParseError("%s: rankDropdownOptions exceeds maximum option count (%d)"
                                      % (self.context, STATZ_MAX_DROPDOWN_OPTIONS))
            self._seen_option_segs.add(self._opt_seg)
            self.options.append((self._opt_seg, lbl))
            self._opt_seg = None
            self._opt_parts = []

    def _handle_dropdown_starttag(self, tag, unquoted, d, el_id_low, classes):
        if self._in_strict_container() and tag in STATZ_DROPDOWN_DISALLOWED_TAGS:
            raise StatzParseError("%s: unexpected <%s> inside rank dropdown container" % (self.context, tag))
        marker = None
        if "rank-dropdown" in classes and not self._in_strict_container():
            self.wrap_seen += 1
            if self.wrap_seen > 1:
                raise StatzParseError("%s: multiple rank-dropdown containers on page" % self.context)
            self.in_wrap += 1
            marker = "rank_dropdown_wrap"
        elif el_id_low == "rankdropdowntoggle":
            if tag in STATZ_VOID_TAGS or self.in_toggle or self.in_menu or self.in_options:
                raise StatzParseError("%s: invalid rankDropdownToggle placement" % self.context)
            self.toggle_seen += 1
            if self.toggle_seen > 1:
                raise StatzParseError("%s: multiple rankDropdownToggle elements on page" % self.context)
            self.in_toggle += 1
            marker = "toggle"
        elif el_id_low == "rankdropdownmenu":
            if tag in STATZ_VOID_TAGS or self.in_toggle or self.in_menu or self.in_options:
                raise StatzParseError("%s: invalid rankDropdownMenu placement" % self.context)
            self.menu_seen += 1
            if self.menu_seen > 1:
                raise StatzParseError("%s: multiple rankDropdownMenu elements on page" % self.context)
            self.in_menu += 1
            marker = "menu"
        elif el_id_low == "rankdropdownoptions":
            if tag in STATZ_VOID_TAGS or self.in_toggle or self.in_options:
                raise StatzParseError("%s: invalid rankDropdownOptions placement" % self.context)
            if self.menu_seen and not self.in_menu:
                raise StatzParseError("%s: rankDropdownOptions outside rankDropdownMenu" % self.context)
            self.options_seen += 1
            if self.options_seen > 1:
                raise StatzParseError("%s: multiple rankDropdownOptions elements on page" % self.context)
            self.in_options += 1
            marker = "options"
        elif self.in_toggle:
            if tag == "span" and not self.in_toggle_span:
                self.toggle_span_seen += 1
                if self.toggle_span_seen > 1:
                    raise StatzParseError("%s: multiple <span> labels inside rankDropdownToggle" % self.context)
                self.in_toggle_span += 1
                marker = "toggle_span"
            elif tag not in STATZ_VOID_TAGS:
                raise StatzParseError("%s: unexpected <%s> inside rankDropdownToggle" % (self.context, tag))
        elif self.in_options:
            if tag == "a":
                if self.in_option_a:
                    raise StatzParseError("%s: nested <a> inside rankDropdownOptions" % self.context)
                href = (d.get("href") or "").strip()
                m = self.option_href_rx.fullmatch(href)
                if not m:
                    raise StatzParseError("%s: unexpected option link %r inside rankDropdownOptions"
                                          % (self.context, href))
                self.in_option_a = True
                # No segment is statz.gg's default bracket (Gold+); since Dec 2026 its Gold+ option links there.
                self._opt_seg = (m.group(1) or STATZ_DEFAULT_BRACKET).lower()
                self._opt_parts = []
                marker = "option_a"
            elif tag not in ("div", "span", "ul", "li", "img"):
                raise StatzParseError("%s: unexpected <%s> inside rankDropdownOptions" % (self.context, tag))
        elif self.in_menu:
            raise StatzParseError("%s: unexpected <%s> inside rankDropdownMenu outside rankDropdownOptions"
                                  % (self.context, tag))
        if unquoted is not None and (self._in_strict_container() or marker is not None):
            raise StatzParseError("%s: malformed HTML tag inside rank dropdown container" % self.context)
        self._push(tag, marker)

    def handle_starttag(self, tag, attrs):
        tag_low = tag.lower()
        unquoted = self._check_raw_starttag()
        d, el_id_low, classes = self._attr_map(attrs)
        self._handle_dropdown_starttag(tag_low, unquoted, d, el_id_low, classes)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in STATZ_VOID_TAGS:
            return
        if self.stack:
            open_tag, marker = self.stack[-1]
            if open_tag != tag:
                raise StatzParseError("%s: unexpected </%s> while <%s> (%s) is still open"
                                      % (self.context, tag, open_tag, marker))
            self.stack.pop()
            self._on_pop_marker(open_tag, marker)
            return
        if self._in_strict_container():
            raise StatzParseError("%s: unmatched </%s> inside container" % (self.context, tag))

    def handle_data(self, data):
        if self.in_toggle_span:
            self._toggle_parts.append(data)
        elif self.in_toggle and data.strip():
            raise StatzParseError("%s: unconsumed text inside rankDropdownToggle" % self.context)
        elif self.in_option_a:
            self._opt_parts.append(data)
        elif self.in_options and data.strip():
            raise StatzParseError("%s: unconsumed text inside rankDropdownOptions" % self.context)
        elif self.in_menu and data.strip():
            raise StatzParseError("%s: unconsumed text inside rankDropdownMenu" % self.context)

    def parse(self, html):
        if len(html) > STATZ_MAX_HTML_CHARS:
            raise StatzParseError("%s: HTML exceeds maximum supported size (%d chars)"
                                  % (self.context, STATZ_MAX_HTML_CHARS))
        self.feed(html)
        if self.rawdata:
            if self.stack or (not self.cdata_elem and self.rawdata.lstrip().startswith("<")):
                raise StatzParseError("%s: unterminated HTML tag at end of document" % self.context)
        self.close()
        if self.stack:
            open_tag, marker = self.stack[-1]
            raise StatzParseError("%s: unterminated <%s> (%s)" % (self.context, open_tag, marker))
        return self


class _StatzTierlistParser(_StatzDropdownParser):
    """Linear-time HTMLParser for statz.gg tier-list pages (#rankDropdown* and #heroTable)."""

    def __init__(self):
        super().__init__("tier list", STATZ_TIERLIST_OPT_HREF_RX)
        self.in_title = 0
        self._title_parts = []
        self.table_seen = 0
        self.in_table = False
        self.thead_count = 0
        self.in_thead = False
        self.thead_tr_count = 0
        self.in_thead_tr = False
        self.in_th = False
        self._th_parts = []
        self.headers = []
        self.tbody_count = 0
        self.in_tbody = False
        self._cur_tbody_rows = 0
        self.tbody_row_counts = []
        self.in_tbody_tr = False
        self.in_td = False
        self.in_cell_a = False
        self._cur_row = None
        self._cur_cell = None
        self.table_rows = []

    def _in_strict_container(self):
        return super()._in_strict_container() or self.in_table

    def _on_pop_marker(self, tag, marker):
        if marker == "title":
            self.in_title -= 1
        elif marker == "table":
            self.in_table = False
        elif marker == "thead":
            if self.thead_tr_count != 1:
                raise StatzParseError("tier list: <thead> must contain exactly 1 header row")
            self.in_thead = False
        elif marker == "thead_tr":
            self.in_thead_tr = False
        elif marker == "th":
            self.in_th = False
            self.headers.append(STATZ_WS_RX.sub(" ", "".join(self._th_parts)).strip().lower())
            self._th_parts = []
        elif marker == "tbody":
            self.in_tbody = False
            self.tbody_row_counts.append(self._cur_tbody_rows)
        elif marker == "tbody_tr":
            self.in_tbody_tr = False
            self._cur_tbody_rows += 1
            self.table_rows.append(self._cur_row)
            self._cur_row = None
        elif marker == "td":
            self.in_td = False
            self._cur_row.append(self._cur_cell)
            self._cur_cell = None
        elif marker == "cell_a":
            self.in_cell_a = False
        else:
            super()._on_pop_marker(tag, marker)

    def handle_starttag(self, tag, attrs):
        tag_low = tag.lower()
        unquoted = self._check_raw_starttag()
        if unquoted is not None and (
            self.in_table or tag_low in STATZ_TABLE_TAGS or STATZ_RAW_TABLE_TAG_RX.search(unquoted)
        ):
            raise StatzParseError("tier list: malformed table tag in HTML")
        d, el_id_low, classes = self._attr_map(attrs)
        if not self.in_table and not super()._in_strict_container():
            if tag_low == "title":
                self.in_title += 1
                self._push(tag_low, "title")
                return
            if tag_low == "table" and el_id_low == "herotable":
                if self.table_seen >= 1:
                    raise StatzParseError("tier list: multiple #heroTable tables on page")
                self.table_seen += 1
                self.in_table = True
                self._push(tag_low, "table")
                return
            if tag_low in STATZ_TABLE_TAGS:
                raise StatzParseError("tier list: unexpected <%s> outside #heroTable" % tag_low)
            self._handle_dropdown_starttag(tag_low, unquoted, d, el_id_low, classes)
            return
        if super()._in_strict_container():
            self._handle_dropdown_starttag(tag_low, unquoted, d, el_id_low, classes)
            return
        if not self.in_thead and not self.in_tbody:
            if tag_low == "thead":
                if self.thead_count >= 1 or self.tbody_count >= 1:
                    raise StatzParseError("tier list: unexpected <thead> in #heroTable")
                self.thead_count += 1
                self.in_thead = True
                self._push(tag_low, "thead")
            elif tag_low == "tbody":
                if self.thead_count != 1:
                    raise StatzParseError("tier list: #heroTable is missing a complete <thead> before <tbody>")
                self.tbody_count += 1
                self._cur_tbody_rows = 0
                self.in_tbody = True
                self._push(tag_low, "tbody")
            else:
                raise StatzParseError("tier list: unexpected <%s> inside #heroTable" % tag_low)
        elif self.in_thead:
            if not self.in_thead_tr:
                if tag_low != "tr":
                    raise StatzParseError("tier list: unexpected <%s> inside <thead>" % tag_low)
                if self.thead_tr_count >= 1:
                    raise StatzParseError("tier list: multiple header rows inside <thead>")
                self.thead_tr_count += 1
                self.in_thead_tr = True
                self._push(tag_low, "thead_tr")
            elif not self.in_th:
                if tag_low != "th":
                    raise StatzParseError("tier list: unexpected <%s> inside <thead> header row" % tag_low)
                self.in_th = True
                self._th_parts = []
                self._push(tag_low, "th")
            else:
                if tag_low in STATZ_TABLE_TAGS:
                    raise StatzParseError("tier list: unterminated <th> before <%s> in <thead>" % tag_low)
                self._push(tag_low, "strict_inner")
        else:
            if not self.in_tbody_tr:
                if tag_low != "tr":
                    raise StatzParseError("tier list: unexpected <%s> inside <tbody>" % tag_low)
                if "stats-table-row" not in classes:
                    raise StatzParseError("tier list row did not match the expected layout: <tr> missing stats-table-row class")
                self.in_tbody_tr = True
                self._cur_row = []
                self._push(tag_low, "tbody_tr")
            elif not self.in_td:
                if tag_low != "td":
                    raise StatzParseError("tier list: unexpected <%s> inside <tr>" % tag_low)
                self.in_td = True
                self._cur_cell = {
                    "classes": set(classes),
                    "links": [],
                    "imgs": [],
                    "other_tags": [],
                    "text_parts": [],
                    "outside_link_text_parts": [],
                }
                self._push(tag_low, "td")
            else:
                if tag_low in STATZ_TABLE_TAGS:
                    raise StatzParseError("tier list: unterminated <td> before <%s> in row" % tag_low)
                self._cur_cell["classes"].update(classes)
                if tag_low == "a":
                    if self.in_cell_a:
                        raise StatzParseError("tier list: nested <a> inside cell")
                    self.in_cell_a = True
                    self._cur_cell["links"].append({"href": (d.get("href") or "").strip(), "text_parts": []})
                    self._push(tag_low, "cell_a")
                elif tag_low == "img":
                    self._cur_cell["imgs"].append({"src": (d.get("src") or "").strip(), "alt": d.get("alt")})
                else:
                    self._cur_cell["other_tags"].append(tag_low)
                    self._push(tag_low, "strict_inner")

    def handle_endtag(self, tag):
        tag_low = tag.lower()
        if not self.in_table and not super()._in_strict_container() and tag_low in STATZ_TABLE_TAGS:
            raise StatzParseError("tier list: unexpected </%s> outside #heroTable" % tag_low)
        super().handle_endtag(tag)

    def handle_comment(self, data):
        if (
            not self.cdata_elem
            and not self.rawdata.startswith("<!--", self._raw_pos)
            and STATZ_RAW_TABLE_TAG_RX.match(self.rawdata, self._raw_pos)
        ):
            raise StatzParseError("tier list: malformed table tag in HTML")

    def handle_data(self, data):
        if (
            not self.cdata_elem
            and self.rawdata.startswith("<", self._raw_pos)
            and STATZ_RAW_TABLE_TAG_RX.match(self.rawdata, self._raw_pos)
        ):
            raise StatzParseError("tier list: malformed table tag in HTML")
        if self.in_title:
            self._title_parts.append(data)
        if self.in_table:
            if self.in_th:
                self._th_parts.append(data)
            elif self.in_td:
                self._cur_cell["text_parts"].append(data)
                if self.in_cell_a:
                    self._cur_cell["links"][-1]["text_parts"].append(data)
                else:
                    self._cur_cell["outside_link_text_parts"].append(data)
            elif data.strip():
                raise StatzParseError("tier list: unconsumed text %r inside #heroTable" % data.strip()[:80])
        else:
            super().handle_data(data)


def _statz_check_bracket_options(context, dp, bracket=None, require_label_for_bracket=False, require_dropdown=True):
    bracket_label = dp.bracket_label
    options = dp.options
    if (dp.options_seen or dp.menu_seen or dp.wrap_seen) and not options:
        raise StatzParseError("%s: rankDropdownOptions found on page, but 0 bracket options parsed" % context)
    offered = [seg.lower() for seg, _ in options]
    offered_set = set(offered)
    req_seg = str(bracket).strip().lower() if bracket is not None else None
    page_seg = bracket_label.lower().rstrip("+").strip() if bracket_label else None
    if offered:
        if req_seg is not None and req_seg not in offered_set:
            raise StatzParseError("%s: bracket %r no longer exists on statz.gg (offered: %s)"
                                  % (context, req_seg, ", ".join(offered[:64])))
        if req_seg is None and page_seg and page_seg not in offered_set:
            raise StatzParseError("%s: bracket %r (%s) no longer exists on statz.gg (offered: %s)"
                                  % (context, page_seg, bracket_label, ", ".join(offered[:64])))
    if (offered or dp.toggle_seen) and not page_seg:
        raise StatzParseError("%s: missing rank bracket label on page" % context)
    if req_seg is not None and (require_label_for_bracket or page_seg) and page_seg != req_seg:
        raise StatzParseError("%s: rank bracket %r did not match requested %r" % (context, bracket_label, req_seg))
    if require_dropdown and (not dp.options_seen or not options or not page_seg):
        raise StatzParseError("%s: missing rankDropdownOptions container on page" % context)


def _statz_cell_text(cell):
    return STATZ_WS_RX.sub(" ", "".join(cell["text_parts"])).strip()


def statz_parse_tierlist(html, bracket=None):
    parser = _StatzTierlistParser().parse(html)
    title_text = "".join(parser._title_parts)
    pm = PATCH_RX.search(title_text) or PATCH_RX.search(html)
    if not pm:
        raise StatzParseError("tier list: no 'Patch X.Y' label found on the page")
    patch = pm.group(1)
    bracket_label = parser.bracket_label
    options = parser.options
    _statz_check_bracket_options(
        "tier list", parser, bracket=bracket, require_label_for_bracket=True, require_dropdown=True
    )
    if parser.table_seen != 1:
        raise StatzParseError("tier list: missing #heroTable table (page layout may have changed)")
    if parser.thead_count != 1:
        raise StatzParseError("tier list: #heroTable is missing <thead> (page layout may have changed)")
    if parser.headers != EXPECTED_TIERLIST_HEADERS:
        raise StatzParseError("tier list table headers did not match expected layout: %r" % (parser.headers[:16],))
    if parser.tbody_count < 1:
        raise StatzParseError("tier list: #heroTable found without <tbody> (page layout may have changed)")
    if len(parser.tbody_row_counts) > 1 and any(c == 0 for c in parser.tbody_row_counts):
        raise StatzParseError("tier list: empty <tbody> section in multi-body #heroTable")
    empty_verified_table = (
        parser.tbody_count == 1
        and parser.tbody_row_counts == [0]
        and bool(options and bracket_label)
    )
    rows = []
    for cells in parser.table_rows:
        if len(cells) != 7:
            raise StatzParseError("tier list row did not match the expected layout: expected 7 cells, got %d"
                                  % len(cells))
        if (
            any(cells[i]["links"] or cells[i]["imgs"] or cells[i]["other_tags"] for i in (0, 3, 4, 5, 6))
            or cells[1]["links"]
            or cells[1]["other_tags"]
            or len(cells[1]["imgs"]) > 1
            or len(cells[2]["links"]) != 1
            or len(cells[2]["imgs"]) > 1
            or cells[2]["other_tags"]
            or "".join(cells[2]["outside_link_text_parts"]).strip()
        ):
            raise StatzParseError("tier list row did not match the expected layout: unexpected or unconsumed cell content")
        link_info = cells[2]["links"][0]
        link = STATZ_BUILD_HREF_RX.fullmatch(link_info["href"])
        has_tier_class = any(STATZ_TIER_CLASS_RX.fullmatch(c) for c in cells[3]["classes"])
        if not (link and has_tier_class):
            raise StatzParseError("tier list row did not match the expected layout: invalid build link or tier cell")
        role = statz_role_normalize(link.group(3))
        role_cell_text = _statz_cell_text(cells[1])
        if role_cell_text and statz_role_normalize(role_cell_text) != role:
            raise StatzParseError("tier list row role text %r disagrees with build link role %r" % (role_cell_text, role))
        if cells[1]["imgs"]:
            role_alt = (cells[1]["imgs"][0].get("alt") or "").strip()
            if role_alt and statz_role_normalize(role_alt) != role:
                raise StatzParseError("tier list row role icon %r disagrees with build link role %r" % (role_alt, role))
        image = None
        if cells[2]["imgs"]:
            img_src = cells[2]["imgs"][0]["src"]
            img_m = STATZ_HERO_IMG_RX.search(img_src)
            if not img_m:
                raise StatzParseError("tier list row hero image %r did not match expected layout" % img_src)
            image = img_m.group(1)
        tier_label = _statz_cell_text(cells[3])
        if tier_label not in TIER_ORDER:
            raise StatzParseError("tier list row has unexpected tier label %r" % tier_label)
        link_name = STATZ_WS_RX.sub(" ", "".join(link_info["text_parts"])).strip()
        display_name = link_name or link.group(2)
        try:
            rank_num = _int(_statz_cell_text(cells[0]))
            win_rate = _pct(_statz_cell_text(cells[4]))
            pick_rate = _pct(_statz_cell_text(cells[5]))
            matches = _int(_statz_cell_text(cells[6]))
        except ValueError as exc:
            raise StatzParseError("tier list row numeric cell did not match expected layout: %s" % exc) from exc
        if rank_num <= 0:
            raise StatzParseError("tier list row has invalid rank %r" % rank_num)
        rows.append({
            "slug": link.group(2).lower(),
            "role": role,
            "build_path": link.group(1),
            "display_name": display_name,
            "image": image,
            "rank": rank_num,
            "tier": tier_label,
            "winRate": win_rate,
            "pickRate": pick_rate,
            "matches": matches,
        })
    if not rows and not empty_verified_table:
        raise StatzParseError("tier list: 0 rows parsed (page layout may have changed)")
    for row in rows:
        for key in ("winRate", "pickRate"):
            try:
                checked_number(row[key], key, 0, 100)
            except ValueError as exc:
                raise StatzParseError("tier list row %s" % exc) from exc
        if row["matches"] <= 0:
            raise StatzParseError("tier row has zero or invalid matches")
    if len({(r["slug"], r["role"]) for r in rows}) != len(rows):
        raise StatzParseError("duplicate hero/role rows")
    return {"patch": patch, "bracket_label": bracket_label, "bracket_options": options, "rows": rows}


def statz_parse_hero_page(html, slug, role, bracket=None):
    context = "%s/%s" % (slug, role)
    dp = _StatzDropdownParser(context, STATZ_HERO_OPT_HREF_RX).parse(html)
    bracket_label = dp.bracket_label
    hero_options = dp.options
    _statz_check_bracket_options(
        context, dp, bracket=bracket, require_label_for_bracket=False, require_dropdown=False
    )
    found, ls = statz_script_var(html, "laneStats")
    if not found or ls is None:
        raise StatzParseError("%s: %s" % (context, "laneStats is null: no data" if found else "var laneStats was not found"))
    if not dp.options_seen or not hero_options or not bracket_label:
        raise StatzParseError("%s: missing rankDropdownOptions container on page" % context)
    if not isinstance(ls, dict) or ls.get("hero") != slug or statz_role_normalize(ls.get("lane")) != role:
        raise StatzParseError("%s/%s: hero or role identity mismatch" % (slug, role))
    if not isinstance(ls.get("heroLanes"), dict) or not isinstance(ls.get("builds_by_perk"), list) or not ls["builds_by_perk"]:
        raise StatzParseError("%s/%s: missing hero-wide data or build variants" % (slug, role))
    actual_bracket = str(ls.get("ranked") or "").lower()
    if actual_bracket not in BRACKETS or (bracket and actual_bracket != bracket):
        raise StatzParseError("%s/%s: requested %s, page reports bracket %r" % (slug, role, bracket, ls.get("ranked")))
    if bracket_label and bracket_label.lower().rstrip("+").strip() != actual_bracket:
        raise StatzParseError("%s/%s: dropdown label %r disagrees with laneStats bracket %r" % (slug, role, bracket_label, ls.get("ranked")))
    if str(ls["heroLanes"].get("ranked") or "").lower() != actual_bracket:
        raise StatzParseError("hero-wide and role data disagree on rank bracket")
    pm = PATCH_RX.search(html)
    if not pm:
        raise StatzParseError("%s/%s: no patch label; cohort cannot be verified" % (slug, role))
    validate_metrics(ls, "%s/%s" % (slug, role))
    for metrics, context in ((ls, 'role'), (ls['heroLanes'], 'hero-wide')):
        for field in ('winRate', 'pickRate', 'banRate'):
            checked_number(metrics.get(field), context + '.' + field, 0, 100)
    if _games(ls.get("playedGames")) == 0:
        raise StatzParseError("hero/role has zero games")
    for key in ("teamMatesStats", "generalCountersStats", "generalStrongAgainstStats"):
        if not isinstance(ls["heroLanes"].get(key), list):
            raise StatzParseError("heroLanes.%s is missing or not a list" % key)
    for i, b in enumerate(ls["builds_by_perk"]):
        if not isinstance(b, dict):
            raise StatzParseError("invalid build variant")
        for key in ("perk", "eternal", "common_perks_1", "common_perks_2", "core_items", "items4", "items5", "items6", "best_base_crests", "popular_skill_order", "skillUpgradePriority", "lane_counters", "strong_against"):
            if key not in b or b[key] is None:
                raise StatzParseError("build %d is missing %s" % (i + 1, key))
    d = {"laneStats": ls, "patch": pm.group(1), "image_names": statz_harvest_image_names(html)}
    for name in ("abilities", "items", "perks", "heroes"):
        exists, value = statz_script_var(html, name)
        if not exists or not isinstance(value, list if name == "heroes" else dict) or not value:
            raise StatzParseError("%s/%s: missing or empty %s descriptions/roster" % (slug, role, name))
        if name in ('abilities', 'perks'):
            for key, definition in value.items():
                if not isinstance(definition,dict) or not definition.get('display_name'):
                    raise StatzParseError(name + '.' + str(key) + ': missing named definition')
                description=definition.get('description') if name=='perks' else definition.get('menu_description') or definition.get('game_description')
                if not isinstance(description,str) or not description.strip():
                    raise StatzParseError(name + '.' + str(key) + ': missing description')
        d[name] = value
    d["bracket_label"] = bracket_label
    return d


def statz_harvest_image_names(html):
    out = {"heroes": set(), "items": set(), "perks": set()}
    for kind, rx in STATZ_IMAGE_HARVEST_RXS:
        for fn in set(rx.findall(html)):
            out[kind].add(htmllib.unescape(fn))
    return out


STATZ_ITEMS_URL = STATZ_BASE + "/predecessor/items"
STATZ_ITEM_ACTIVE_COLOUR = "223, 129, 28"   # the card's colour for an active effect's name; passive names use 251, 232, 167


def join_split_condition(effect):
    """Some item cards end the condition early: "On" is marked up as the condition and "Immobilizing Heroes:" opens the
    text. Hero pages give the whole phrase, "On Immobilizing Heroes:". Move that opening line back, and only when the
    condition has no colon and the text opens with a line that does (29 Dec 2026)."""
    condition, text = effect.get("condition"), effect.get("text")
    if not isinstance(condition, str) or not isinstance(text, str) or not condition or ":" in condition:
        return False
    head, newline, rest = text.partition("\n")
    head = head.strip()
    if not newline or not head.endswith(":") or head.startswith("•") or not rest.startswith("•"):
        return False
    effect["condition"], effect["text"] = condition + " " + head, rest
    return True


def add_text_repairs(bundle, changes):
    """Record source text that was read again, each exact change once. The record says what happened; it never decides
    whether a repair is kept (review_saved_sources compares the bundle itself)."""
    log = bundle.get("text_normalization_repairs")
    log = log if isinstance(log, list) else []
    # The same change under another reason is one record; a record that gives no reason does not replace a full one.
    what = lambda entry: [entry.get(k) for k in ("path", "before", "after")] if isinstance(entry, dict) and entry.get("reason") else None
    seen, new = [what(entry) for entry in log], []
    for change in changes:
        if what(change) not in seen:
            seen.append(what(change))
            new.append(change)
    if new:
        bundle["text_normalization_repairs"] = log + new


def statz_item_effects(bundle):
    """Every effect read from the Statz items page, with its path in the source record. An item Pred.gg overlaid keeps
    the Statz one as `previous_source`; both use the path the effect has once the overlay is taken off."""
    items = bundle.get("items")
    for key, item in (items.items() if isinstance(items, dict) else ()):
        while isinstance(item, dict):
            if item.get("source") == "statz.gg items page" and isinstance(item.get("effects"), list):
                for i, effect in enumerate(item["effects"]):
                    if isinstance(effect, dict):
                        yield ["items", key, "effects", i], effect
            item = item.get("previous_source")


def repair_statz_item_conditions(bundle):
    """Join split conditions in saved items that came from the items page, so a bundle collected before the reader
    joined them matches the hero-page text too. No other item is touched. A reviewed effect is joined only when its
    recorded source text was split as well: a heading that a review wrote is the review's, not a split of the card."""
    changes, source = [], {}
    for kind in ("corrections", "mechanics_resolutions"):
        for rule in bundle[kind] if isinstance(bundle.get(kind), list) else []:
            rule = rule.get("prior_source_check", rule) if isinstance(rule, dict) else None
            if isinstance(rule, dict) and "original" in rule and isinstance(rule.get("path"), list) and rule["path"]:
                source.setdefault(json.dumps(rule["path"][:-1]), {})[str(rule["path"][-1])] = rule["original"]
    for path, effect in statz_item_effects(bundle):
        before = {"condition": effect.get("condition"), "text": effect.get("text")}
        recorded = source.get(json.dumps(path), {})
        if recorded and not join_split_condition({**before, **{k: v for k, v in recorded.items() if k in before}}):
            continue
        if join_split_condition(effect):
            changes.append({"path": path, "before": before,
                            "after": {"condition": effect["condition"], "text": effect["text"]},
                            "reason": "The items page split one condition between its condition and text fields."})
    add_text_repairs(bundle, changes)
    return changes


def sound_condition_repairs(bundle):
    """The recorded condition repairs that are complete and true: a real effect path, both fields before and after, and
    joining `before` gives exactly `after`. Nothing else in the log may change text or follow an item."""
    log, sound = bundle.get("text_normalization_repairs"), []
    for entry in log if isinstance(log, list) else []:
        entry_path, before = (entry.get("path"), entry.get("before")) if isinstance(entry, dict) else (None, None)
        if not isinstance(entry_path, list) or len(entry_path) != 4 or type(entry_path[3]) is not int or not isinstance(before, dict):
            continue
        after = dict(before)
        if set(before) == {"condition", "text"} and join_split_condition(after) and entry.get("after") == after:
            sound.append(entry)
    return sound


def rejoin_restored_conditions(bundle, repairs, restored):
    """Recorded source values are put back one field at a time, so one half of a repaired condition can stand next to
    the other half from before the repair. Only where both fields are exactly the two halves of one sound repair do
    they become its joined pair, with its record; any other text stays exactly as it was restored. `restored` holds the
    effects a value was put back in."""
    for path, effect in statz_item_effects(bundle):
        if (path[1], path[3]) not in restored:
            continue
        now = {"condition": effect.get("condition"), "text": effect.get("text")}
        fits = [repair for repair in repairs if repair["path"] == path and now not in (repair["before"], repair["after"])
                and all(now[field] in (repair["before"][field], repair["after"][field]) for field in now)]
        if fits and all(repair["after"] == fits[0]["after"] for repair in fits):   # repairs that disagree settle nothing
            effect.update(fits[0]["after"])
            add_text_repairs(bundle, [copy.deepcopy(fits[0])])


def carry_text_repairs(bundle, old, kind, key):
    """An item kept from an earlier collection keeps the record of its repair. Only a sound repair whose result is the
    kept text comes along; the earlier collection's other history is not this one's."""
    if kind != "items":
        return
    kept = [[path, {"condition": effect.get("condition"), "text": effect.get("text")}]
            for path, effect in statz_item_effects({"items": {key: bundle["items"][key]}})]
    add_text_repairs(bundle, [copy.deepcopy(repair) for repair in sound_condition_repairs(old) if [repair["path"], repair["after"]] in kept])


def statz_parse_items(html, minimum=100):
    """Statz's public item collection (18 Dec 2026): one card per item with its slot type, rarity, price, stats and
    effects. It lists every shop item, including ones no hero page shows (Stigmata, Infused Bracers). A name listed
    twice with different contents is ambiguous and left out; an identical repeat is one item. Crests and trinkets
    show no price."""
    cards = re.split(r'<div class="item-collection-card"', html)[1:]
    if not cards:
        raise StatzParseError("items page: no item cards")
    out, ambiguous = {}, set()
    for card in cards:
        head = re.match(r'\s*slot-type=["\']?([A-Za-z]+)["\']?\s+rarity=["\']([^"\']+)["\']', card)
        name = re.search(r'item-collection-card--name">([^<]+)</h3>', card)
        price = re.search(r'item-collection-card--price">[\s\S]*?<span>\s*(\d+)\s*</span>', card)
        if not head or not name:
            raise StatzParseError("items page: a card lacks its slot type, rarity or name")
        display = htmllib.unescape(name.group(1)).strip()
        image = re.search(r'item-collection-card--img"\s+src=["\']?/images/predecessor/item-images/([^"\'\s>]+)', card)
        stats = {}
        block = re.search(r'item-collection-card--stats">([\s\S]*?)</div>', card)
        for value, label in re.findall(r'<p>\s*<span[^>]*>\s*\+?([-\d.]+%?)\s*</span>\s*<span>([^<]+)</span>\s*</p>', block.group(1) if block else ''):
            stats[htmllib.unescape(label).strip()] = value
        effects = []
        for fx in card.split('<div class="item-collection-card--effect">')[1:]:
            title = re.search(r'<span style="color: rgb\(([\d, ]+)\);[^"]*font-weight: 700;">([^<]*)</span>', fx)
            condition = re.search(r'<Condition>([\s\S]*?)</Condition>', fx)
            body = fx.split('</Condition>', 1)[-1] if condition else (fx.split('</span>', 1)[-1] if title else fx)
            text = clean_text(re.sub(r'\s*•\s*', '\n• ', body)).strip()
            if not text:
                continue
            effects.append({"name": htmllib.unescape(title.group(2)).strip() if title else "",
                            "active": bool(title and title.group(1).replace(" ", "") == STATZ_ITEM_ACTIVE_COLOUR.replace(" ", "")),
                            "cooldown": None, "condition": clean_text(condition.group(1)) if condition else "", "text": text})
            join_split_condition(effects[-1])
        entry = {"name": display, "slot_type": head.group(1), "rarity": head.group(2), "total_price": int(price.group(1)) if price else None,
                 "stats": stats, "effects": effects, "image": htmllib.unescape(image.group(1)) if image else None}
        key = norm_key(display)
        if key in out and out[key] != entry:
            ambiguous.add(key)
        out.setdefault(key, entry)
    for key in ambiguous:
        out.pop(key, None)
    if len(out) < minimum:
        raise StatzParseError("items page: only %d usable item cards" % len(out))
    return out, sorted(ambiguous)


_STATZ_ITEMS_CACHE = {}


def statz_fetch_items():
    """The Statz item collection, read once per run (one page for every rank; the catalogue does not vary by rank)."""
    cached = _STATZ_ITEMS_CACHE.get("items")
    if cached and time.time() - cached[0] < 1800:
        return copy.deepcopy(cached[1])
    html, _, secs = http_get(STATZ_ITEMS_URL)
    items, ambiguous = statz_parse_items(html)
    result = {"items": items, "ambiguous": ambiguous, "fetched_at": iso(now_utc()), "secs": secs}
    _STATZ_ITEMS_CACHE["items"] = (time.time(), result)
    return copy.deepcopy(result)


def attach_statz_items(bundle, result=None, error=None):
    """Join the Statz item collection to the bundle (18 Dec 2026). Each item a hero page already supplied gains the
    card's slot type and rarity (`statz_meta`), which omeda.city's frozen catalogue lacks for items added since 1.17;
    an item no hero page used is added from its card. Hero-page item text is never replaced."""
    source = {"url": STATZ_ITEMS_URL}
    if error or not result:
        bundle["sources"]["statz_items"] = dict(source, status="failed", fetched_at=iso(now_utc()), error=str(error or "unavailable"))
        bundle.setdefault("errors", []).append({"source": "statz.gg items page", "severity": "warning",
            "detail": "The Statz item collection was unavailable (%s). Items keep their hero-page and omeda.city details." % (error or "unavailable")})
        return
    present = {norm_key(v.get("name") or k): k for k, v in bundle.get("items", {}).items()}
    added = []
    for key, card in result["items"].items():
        meta = {"slot_type": card["slot_type"], "rarity": card["rarity"], "total_price": card["total_price"]}
        if key in present:
            bundle["items"][present[key]]["statz_meta"] = meta
            continue
        slug = re.sub(r"[^a-z0-9]+", "-", card["name"].lower().replace("'", "")).strip("-")
        if not slug or slug in bundle["items"]:
            continue
        bundle["items"][slug] = {"name": card["name"], "total_price": card["total_price"], "stats": dict(card["stats"]),
                                 "effects": copy.deepcopy(card["effects"]), "image": card["image"], "statz_meta": meta,
                                 "source": "statz.gg items page"}
        if card["image"]:
            bundle.setdefault("image_index", {}).setdefault("items", {}).setdefault(key, card["image"])
        added.append(card["name"])
    bundle["sources"]["statz_items"] = dict(source, status="ok", fetched_at=result["fetched_at"], secs=result["secs"],
                                            count=len(result["items"]), added=sorted(added), ambiguous=result["ambiguous"])


def statz_pull_hero_pages(targets, bracket, concurrency, offline_dir=None):
    """Bounded, spaced requests using tier-list links. Never fetch the same URL twice in a run."""
    results = {}
    def work(target):
        slug, role, build_path = target
        key = slug + "|" + role
        url = STATZ_BASE + build_path.rstrip("/") + "/" + bracket
        if ABORT.is_set():
            return key, {"ok": False, "error": "skipped after statz blocked this run", "url": url}
        try:
            if offline_dir:
                html = (Path(offline_dir) / (slug + "__" + role + ".html")).read_text(encoding="utf-8")
                seconds = None
            else:
                html, _, seconds = http_get(url)
            parsed = statz_parse_hero_page(html, slug, role, bracket)
            return key, {"ok": True, "data": parsed, "secs": seconds, "url": url, "fetched_at": None if offline_dir else iso(now_utc())}
        except Exception as e:
            return key, {"ok": False, "error": str(e), "blocked": isinstance(e, SourceBlocked), "url": url}
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(5, concurrency)) as ex:
        pending = set()
        todo = iter(dict.fromkeys(tuple(t) for t in targets))
        exhausted = False
        last_launch = 0.0
        while pending or not exhausted:
            while not exhausted and len(pending) < min(5, concurrency):
                try:
                    target = next(todo)
                except StopIteration:
                    exhausted = True
                    break
                if not offline_dir:
                    time.sleep(max(0, REQUEST_STAGGER - (time.monotonic() - last_launch)))
                pending.add(ex.submit(work, target))
                last_launch = time.monotonic()
            done, pending = concurrent.futures.wait(pending, return_when=concurrent.futures.FIRST_COMPLETED)
            for f in done:
                key, result = f.result()
                results[key] = result
                log("Hero pages %d/%d" % (len(results), len(targets)))
    return results


# ============================================================================
# 4. OMEDA INGESTION  (all omeda.city parsing lives here)
# ============================================================================
#
# Verified 2026-09-07: /heroes.json and /items.json return 200 with no API key.
# heroes.json: 54 heroes with id, name (internal codename, NOT the display name), display_name,
# slug (matches statz slugs for all 54), roles[], classes[], abilities[] (game_description carries
# machine-readable tags such as <CC_Text>Roots</CC_Text>), image (relative to omeda.city).
# /dashboard/hero_statistics.json returns 503; /eternals.json, /blessings.json, /augments.json,
# /crests.json return 403 - those come from statz instead.

def strict_json(raw):
    """Parsed JSON that can also be saved and published again, else ValueError. json.loads alone accepts three things
    the publication cannot carry: NaN and Infinity (a browser cannot parse the manifest or bundle they end up in), half
    of a surrogate pair (it cannot be written as UTF-8), and nesting so deep that it raises RecursionError. Every reader
    of a source answer or of a saved publication file uses this, so such a file is one malformed input."""
    try:
        value=json.loads(raw)
        json.dumps(value,ensure_ascii=False,allow_nan=False).encode('utf8')
    except RecursionError:
        raise ValueError('JSON is nested too deeply') from None
    except UnicodeEncodeError:
        raise ValueError('JSON text holds half of a character pair') from None
    return value


class OmedaParseError(Exception):
    pass


def omeda_fetch_heroes():
    text, status, secs = http_get(OMEDA_BASE + "/heroes.json", timeout=OMEDA_TIMEOUT, retries=0)
    data = strict_json(text)
    if not isinstance(data, list) or not data:
        raise OmedaParseError("heroes.json: expected a non-empty list")
    for h in data:
        for k in ("id", "slug", "display_name", "roles", "abilities", "classes"):
            if k not in h:
                raise OmedaParseError("heroes.json: hero entry missing '%s'" % k)
    return data, secs


def omeda_item_id_ok(value):
    return (isinstance(value, int) and not isinstance(value, bool)) or (isinstance(value, str) and bool(value.strip()))


def omeda_fetch_items():
    text, status, secs = http_get(OMEDA_BASE + "/items.json", timeout=OMEDA_TIMEOUT, retries=0)
    data = strict_json(text)
    if not isinstance(data, list) or not data:
        raise OmedaParseError("items.json: expected a non-empty list")
    # Only rows the bundle can use count (audit #239 F10): an HTTP 200 of [{}] used to be stamped a fresh "ok" with
    # nothing in it. Unusable rows are dropped; none usable is a failure, so the source reads failed, never fresh.
    # The id must work as the item index's key (Codex verify of PR #241: a list or object id passed here and was then
    # dropped from the index, leaving a fresh "ok" with no items): a whole number or non-empty text, never a boolean.
    usable = [it for it in data if isinstance(it, dict) and omeda_item_id_ok(it.get("id"))
              and all(isinstance(it.get(k), str) and it[k].strip() for k in ("slug", "display_name"))]
    if not usable:
        raise OmedaParseError("items.json: no usable item (each needs id, slug and display_name)")
    return usable, secs


def omeda_role_normalize(r):
    r = str(r or "").strip().lower()
    return r if r in ROLES else None


# ============================================================================
# 5. NORMALIZE + JOIN
# ============================================================================

TAG_RX = re.compile(r"<[^>]+>")


def clean_text(s):
    """Readable semantic text; image scaling attributes are information, not decoration."""
    s = htmllib.unescape(s or "")
    attrs = {"ADIconOrange": "physical power", "APIconBlue": "magical power", "HealthIconGreen": "health",
             "PhysPen": "physical penetration", "ArmorIcon": "physical armor", "ArmorOrange": "physical armor", "MRIcon": "magical armor",
             "ASIcon": "attack speed", "ManaIcon": "mana", "ManaBlue": "mana", "MagicPen": "magical penetration"}
    def icon(m):
        raw = m.group(0)
        for key, label in attrs.items():
            if key.lower() in raw.lower():
                return " " + label
        ident = re.search(r'(?:icon-id|id)=["\']([^"\']+)', raw)
        return (" [" + ident.group(1) + "]") if ident else ""
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"<img[^>]*>", icon, s, flags=re.I)
    s = TAG_RX.sub("", s)
    s = re.sub(r"\{([^}]*)\}", lambda m: "[" + m.group(1) + "]", s)
    return re.sub(r"[ \t]+", " ", re.sub(r"\n\s*\n+", "\n", s)).strip()


def norm_key(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


# ============================================================================
# 6. KIT TAGGING (derived from omeda ability text; every tag carries evidence)
# ============================================================================
#
# These tags are COMPUTED BY THIS TOOL, not measured. They exist to explain why a measured pair
# works and to cover pairs with too little data. The UI must always label them as derived.
# The goal is honest explanation, not completeness: a tag must point at the sentence that earned it.

CC_RX = re.compile(r"<CC_Text>([^<]*)</CC_Text>")
# (stem regex, kind). Matched at the start of a normalised <CC_Text> token, and searched in
# sentence text when an ability carries no usable tokens.
CC_STEMS = [
    (r"stun", "stun"), (r"root", "root"), (r"suspend", "suspend"), (r"sup+ress", "suppress"),
    (r"mesmeri[sz]", "mesmerize"), (r"grab", "grab"), (r"pull|drag", "pull"),
    (r"knock\w*[ -]*(?:\w+ )?(?:up|airborne)|launch(?:es|ed|ing)?\b(?=[^.]{0,40}\b(?:up|enemies|heroes|targets|them)\b)", "knock-up"),
    (r"knock\w*[ -]*(?:\w+ )?back|push|forc\w* (?:\w+ )?away", "knockback"),
    (r"fear", "fear"), (r"silence", "silence"), (r"tether", "tether"), (r"restrain", "restrain"),
    (r"interrupt", "interrupt"), (r"taunt", "taunt"), (r"polymorph", "polymorph"), (r"charm", "charm"),
    (r"blind(?!ing speed)", "blind"), (r"ground(?:ed|s)\b", "ground"),
    (r"slow(?:s|ed|ing)?\b(?!ly)", "slow"), (r"cripple", "slow"),
]
CC_STEM_RX = [(re.compile(r"(?:%s)" % stem, re.I), kind) for stem, kind in CC_STEMS]
CC_SEARCH_RX = [(re.compile(r"\b(?:%s)" % stem, re.I), kind) for stem, kind in CC_STEMS]
# Only these kinds actually hold an enemy in place for a follow-up.
HOLD_KINDS = {"stun", "root", "knock-up", "pull", "grab", "suppress", "fear", "mesmerize", "taunt", "polymorph", "charm", "tether", "restrain", "suspend"}
CC_NEGATION_RX = re.compile(r"\b(immun\w*|cannot be|can't be|unstoppable|whilst cooking|while cooking|if (?:\w+ )?(?:is |are )?(?:stunned|rooted|killed|silenced|slowed))\b", re.I)
CC_SELF_RX = re.compile(r"\b(?:him|her|it)self\b|\byou are\b|\bself[- ]?slow", re.I)

ALLY_RX = re.compile(r"\b(all(y|ies)|allied|teammates?)\b", re.I)
ENEMY_RX = re.compile(r"\b(enem(y|ies)|targets?|opponents?)\b", re.I)
PROTECT_RX = re.compile(r"\b(heal(s|ed|ing)?|restor(e|es|ing)|shield(s|ed|ing)?|spell ?shield|barrier|damage mitigation|damage reduction|mitigat\w+|tenacity|cleanse[sd]?|immun\w+|invulnerab\w+|protect\w*|untargetable|reviv\w*|resurrect\w*)\b", re.I)
AMPLIFY_RX = re.compile(r"\b(attack speed|physical power|magical power|ability haste|lifesteal|omnivamp|bonus damage|more damage|increased damage|damage amp\w*|crit\w*|penetration|true damage)\b", re.I)
GRANT_RX = re.compile(r"\b(grant\w*|gain\w*|receive\w*|deal\w*|increas\w*|empower\w*)\b", re.I)
SHRED_RX = re.compile(r"\b(reduc\w+|shred\w*|lose|loses|lower\w*|strip\w*)\b[^.]*\b(armor|resist\w*)\b|\b(armor|resist\w*)\b[^.]*\b(reduc\w+|shred\w*|lower\w*|strip\w*)\b", re.I)
MOBILITY_RX = re.compile(r"\b(dash\w*|leap\w*|blink\w*|lunge\w*|teleport\w*|vault\w*|pounce\w*|charge\w* (?:forward|toward|towards|at|into|through)|jump\w* (?:to|forward|toward|towards|at|over)|fl(?:y|ies) (?:to|toward|towards|forward)|hook\w*|grapple\w*|sprint\w*)\b", re.I)
MOBILITY_SKIP_RX = re.compile(r"\b(teleport|pull|drag|fly|flies)\w*\s+(?:an?\s+|the\s+)?(?:enemy|hero|target|ally|allied|linked)\b(?!\s+to\b)|\b(hair|clone|wolf|wolves|orb|drone|projectile|missile|spear|blade)\s+(?:leaps?|dash\w*|flies)\b|\bblink cooldown\b|replaces blink\b|phase blink\b", re.I)
ZONE_NOUN = r"((?:area|zone|field|circle|ring|radius|wall|barrier|pool|pillar|totem|turret|trap|fence|patch|portal|thornbush|coliseum|dome|storm|singularity|mine|standard|beam|drone|gate|gas|cloud|crystal)s?)"
ZONE_RX = re.compile(ZONE_NOUN + r"\b[^.]{0,60}?\b(?:for|lasts?|persists?|remains?)\b[^.]{0,25}?(?:\d|X)|\b(?:lasts?|persists?|remains?)\b[^.]{0,50}?\b" + ZONE_NOUN + r"|" + ZONE_NOUN + r"\b[^.]{0,40}?\b(?:lasts?|persists?|remains?)\b", re.I)
NOT_ZONE_RX = re.compile(r"\b(slow\w*|stun\w*|root\w*|shield|damage reduction|ablaze|attack speed|movement speed|hover\w*|mesmeri\w*|knock\w*|blocks?)\b[^.]{0,30}\bfor\b", re.I)
GLOBAL_RX = re.compile(r"\b(anywhere|global\w*|across the map|entire map|any location|map-wide|from anywhere|unlimited range|infinite range|(?:all|every) heroes? in the world)\b", re.I)
SELF_SUSTAIN_RX = re.compile(r"\b(heal(s|ed|ing)?|lifesteal|omnivamp|regenerat(e|es|ing|ion)|health regen\w*|restor\w+ (?:\S+ )?health)\b", re.I)
ATTACK_SPEED_RX = re.compile(r"\battack speed\b", re.I)
SUMMON_RX = re.compile(r"\b(turret|clone|wolves|wolf|drone|minion|pet)s?\b", re.I)
BASIC_ATTACK_RX = re.compile(r"\bbasic attack", re.I)
DAMAGE_DEAL_RX = re.compile(r"\bdeal\w*\b[^.]*\bdamage\b", re.I)
PLACEHOLDER_RX = re.compile(r"\[[^\]]*\]")


def sentences(text):
    return [x.strip() for x in re.split(r"[\n•]|(?<=[.!?])\s+", text) if x.strip()]


def derive_tags(hero):
    abilities = hero.get("abilities") or []
    classes = set(hero.get("classes") or [])
    hero_name = hero.get("display_name") or ""
    ev = {}
    shred_types = set()

    def add(tag, ability_label, sentence):
        ev.setdefault(tag, [])
        s = "%s: %s" % (ability_label, sentence.strip())
        if s not in ev[tag] and len(ev[tag]) < 4:
            ev[tag].append(s)

    def cc_sentence_ok(m):
        """A CC mention only counts when it is applied to enemies: not immunity, not ally-targeted, not self."""
        if CC_NEGATION_RX.search(m) or CC_SELF_RX.search(m):
            return False
        if ALLY_RX.search(m) and not ENEMY_RX.search(m):
            return False
        return True

    hard_kinds = set()
    hard_in_ult = False
    protect_in_ult = mobility_in_ult = zone_in_ult = damage_in_ult = False
    ult_name = None
    ad = ap = 0
    self_attack_speed = False
    basic_attack_mentions = 0
    any_cc_tags = False
    self_subject_rx = re.compile(r"^\s*(?:%s|he|she|you)\b[^.]{0,30}\bgains?\b" % re.escape(hero_name or "\x00"), re.I)

    for a in abilities:
        key = a.get("key") or ""
        name = a.get("display_name") or key
        label = "%s (%s)" % (name, key)
        gd = a.get("game_description") or ""
        md = a.get("menu_description") or ""
        is_ult = key == "R"
        if is_ult:
            ult_name = name
        ad += len(re.findall(r"<AttackDamageText>", gd + md))
        ap += len(re.findall(r"<AbilityPowerText>", gd + md))
        text = clean_text(gd) + "\n" + clean_text(md)
        sents = sentences(text)
        masked = [PLACEHOLDER_RX.sub("X", s) for s in sents]

        # ---- crowd control: from <CC_Text> tokens first, plain-word scan when tokens gave nothing ----
        raw_cc = CC_RX.findall(gd) + CC_RX.findall(md)
        if raw_cc:
            any_cc_tags = True
        token_kinds = set()
        for tok in raw_cc:
            if "{" in tok:
                continue
            t = re.sub(r"[\s\-]+", " ", tok.strip().lower())
            for rx, kind in CC_STEM_RX:
                if rx.match(t):
                    token_kinds.add(kind)
                    break
        cc_kinds_here = set()
        for kind in (token_kinds if token_kinds else [k for _, k in CC_SEARCH_RX]):
            rx = next(r for r, k in CC_SEARCH_RX if k == kind)
            for s, m in zip(sents, masked):
                if rx.search(m) and cc_sentence_ok(m):
                    cc_kinds_here.add(kind)
                    add("hard_cc" if kind != "slow" else "soft_cc", label, s)
                    break
        for kind in cc_kinds_here:
            if kind != "slow":
                hard_kinds.add(kind)
                if is_ult and kind in HOLD_KINDS:
                    hard_in_ult = True
        if "pull" in cc_kinds_here or "grab" in cc_kinds_here:
            for s, m in zip(sents, masked):
                if re.search(r"\b(pull|grab|drag)", m, re.I) and cc_sentence_ok(m):
                    add("engage", label, s)
                    break

        # ---- everything else, sentence by sentence (bullets inherit the ally/enemy subject of their header) ----
        header_ally = None
        for s, m in zip(sents, masked):
            is_header = m.rstrip().endswith(":")
            ally_here = bool(ALLY_RX.search(m))
            enemy_here = bool(ENEMY_RX.search(m))
            if is_header:
                header_ally = ally_here and not enemy_here
                has_ally = ally_here
            else:
                has_ally = ally_here or (bool(header_ally) and not enemy_here)
            has_enemy = enemy_here and not has_ally
            if has_ally and PROTECT_RX.search(m):
                add("ally_protect", label, s)
                if is_ult:
                    protect_in_ult = True
            if has_ally and AMPLIFY_RX.search(m) and GRANT_RX.search(m) and not self_subject_rx.match(m):
                add("amplify", label, s)
            if not has_ally and SHRED_RX.search(m):
                add("shred", label, s)
                low = m.lower()
                if "magical armor" in low or "magic armor" in low or "magical resist" in low:
                    shred_types.add("magical")
                if "physical armor" in low or re.search(r"\b(?<!magical )(?<!magic )armor\b", low) or "physical resist" in low:
                    shred_types.add("physical")
            if MOBILITY_RX.search(m) and not MOBILITY_SKIP_RX.search(m):
                add("mobility", label, s)
                if is_ult:
                    mobility_in_ult = True
                if not has_ally and (has_enemy or (cc_kinds_here & HOLD_KINDS)):
                    add("engage", label, s)
            if ZONE_RX.search(m) and not NOT_ZONE_RX.search(m):
                add("zone", label, s)
                if is_ult:
                    zone_in_ult = True
            if GLOBAL_RX.search(m):
                add("global", label, s)
            if not has_ally and SELF_SUSTAIN_RX.search(m):
                add("self_sustain", label, s)
            if not has_ally and ATTACK_SPEED_RX.search(m) and not SUMMON_RX.search(m) and not re.search(r"\breduc", m, re.I):
                self_attack_speed = True
            if is_ult and DAMAGE_DEAL_RX.search(m):
                damage_in_ult = True
        basic_attack_mentions += len(BASIC_ATTACK_RX.findall(text))

    frontline = bool(classes & {"Tank", "Warden", "Fighter"})
    sustained_dps = bool(classes & {"Sharpshooter", "Executioner"}) or ("Fighter" in classes and (self_attack_speed or basic_attack_mentions >= 3))
    burst = bool(classes & {"Assassin", "Executioner", "Mage"})
    ally_protect = "ally_protect" in ev
    time_buyer = ally_protect or bool(classes & {"Enchanter", "Support", "Warden", "Catcher", "Tank"})
    amplify_direct = "amplify" in ev
    shred = "shred" in ev
    if ad == 0 and ap == 0:
        damage_type = "magical" if "Mage" in classes else "unknown"
    elif ad >= 2 * ap:
        damage_type = "physical"
    elif ap >= 2 * ad:
        damage_type = "magical"
    else:
        damage_type = "mixed"
    if protect_in_ult and (classes & {"Enchanter", "Support"} or not hard_in_ult):
        ult_type = "protective"
    elif hard_in_ult:
        ult_type = "setup"
    elif zone_in_ult:
        ult_type = "area"
    elif mobility_in_ult:
        ult_type = "dive"
    elif damage_in_ult:
        ult_type = "damage"
    else:
        ult_type = "other"
    tags = {
        "hard_cc": bool(hard_kinds), "hard_cc_kinds": sorted(hard_kinds), "hold_cc": bool(hard_kinds & HOLD_KINDS),
        "soft_cc": "soft_cc" in ev, "engage": "engage" in ev, "mobility": "mobility" in ev, "ally_protect": ally_protect,
        "amplifier": amplify_direct or shred, "amplify_direct": amplify_direct, "shred": shred, "shred_types": sorted(shred_types),
        "zone": "zone" in ev, "global": "global" in ev, "self_sustain": "self_sustain" in ev, "frontline": frontline,
        "sustained_dps": sustained_dps, "burst": burst, "time_buyer": time_buyer, "damage_type": damage_type,
        "ult_type": ult_type, "ult_name": ult_name, "classes": sorted(classes), "ad_refs": ad, "ap_refs": ap,
        "cc_tags_found": any_cc_tags,
    }
    return tags, ev


# ============================================================================
# 7. SYNERGY + MATCHUP COMPUTATION
# ============================================================================

def sample_label(n):
    if n >= 300:
        return "solid"
    if n >= THIN_PAIR_GAMES:
        return "ok"
    if n >= MIN_PAIR_GAMES:
        return "thin"
    return "hidden"


def _games(x):
    if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x) or int(x) != x or x < 0:
        raise ValueError("missing or invalid sample count: %r" % x)
    return int(x)


def compute_pairs(heroes):
    """Keep each direction, choose one observation, never add overlapping pair samples."""
    observations, unresolved = {}, []
    for slug, h in heroes.items():
        for t in h.get("_teammates_raw") or []:
            other = t.get("name")
            if other not in heroes or other == slug:
                unresolved.append("%s -> %s" % (slug, other)); continue
            try:
                validate_observation(t, "%s + %s" % (slug, other))
                for member in (slug, other):
                    checked_number((heroes[member].get("hero_wide") or {}).get("winRate"), "hero-wide baseline", 0, 100)
            except (ValueError, StatzParseError):
                unresolved.append("%s -> %s (missing or invalid observation/baseline)" % (slug, other)); continue
            if not t["playedGames"]:
                continue
            observations.setdefault("|".join(sorted((slug, other))), []).append({
                "from": slug, "wr": t["winRate"], "played": t["playedGames"], "won": t["wonGames"],
                "source": (h.get("hero_wide") or {}).get("source"), "url": h.get("hero_wide_url"),
                "fetched_at": h.get("hero_wide_fetched_at")})
    pairs = {}
    for key, obs in observations.items():
        # Largest sample, then stable source order. The selected direction is disclosed.
        obs.sort(key=lambda x: (-x["played"], x["from"]))
        o = obs[0]; a, b = key.split("|")
        ba, bb = heroes[a]["hero_wide"]["winRate"], heroes[b]["hero_wide"]["winRate"]
        mean = (ba + bb) / 2
        pairs[key] = {"a": a, "b": b, "wr": o["wr"], "played": o["played"], "won": o["won"],
                      "base_a": ba, "base_b": bb, "baseline_mean": round(mean, 3),
                      "lift": round(o["wr"] - max(ba, bb), 3), "lift_mean": round(o["wr"] - mean, 3),
                      "lift_a": round(o["wr"] - ba, 3), "lift_b": round(o["wr"] - bb, 3),
                      "beats_both": o["wr"] > max(ba, bb), "interval95": wilson(o["won"], o["played"]),
                      "sample": sample_label(o["played"]), "observations": obs,
                      "disagreement": len({(x["played"], x["won"]) for x in obs}) > 1,
                      "source": o["source"], "url": o["url"], "fetched_at": o["fetched_at"]}
    return pairs, unresolved


def aggregate_matchups(ls):
    """Preserve disjoint variant rows and label their selected-list pool as calculated."""
    agg = {}
    for i, b in enumerate(ls.get("builds_by_perk") or []):
        seen = set()
        for e in (b.get("lane_counters") or []) + (b.get("strong_against") or []):
            validate_observation(e, "variant matchup")
            slug = e.get("name")
            if not slug or slug in seen:
                continue
            seen.add(slug)
            a = agg.setdefault(slug, {"slug": slug, "display_name": e.get("display_name") or slug, "observations": []})
            a["observations"].append({"variant": i, "augment": b.get("perk"), "eternal": b.get("eternal"),
                                       "wr": e["winRate"], "played": e["playedGames"], "won": e["wonGames"]})
    for a in agg.values():
        a["played"] = sum(x["played"] for x in a["observations"])
        a["won"] = sum(x["won"] for x in a["observations"])
        a["wr"] = round(100 * a["won"] / a["played"], 2) if a["played"] else None
        a["variants"] = len(a["observations"])
        a["of_variants"] = len(ls["builds_by_perk"])
        a["calculated"] = True
    return sorted(agg.values(), key=lambda x: -x["played"])


def trim_build(b):
    keep = ("perk", "eternal", "winRate", "pickRate", "wonGames", "playedGames", "score", "common_perks_1", "common_perks_2",
            "core_items", "items4", "items5", "items6", "best_base_crests", "popular_skill_order", "skillUpgradePriority",
            "lane_counters", "strong_against")
    return {k: b.get(k) for k in keep}


# ============================================================================
# 8. SNAPSHOTS + PATCH-OVER-PATCH
# ============================================================================

def write_snapshot(tier, bracket, fetched_at):
    SNAP_DIR.mkdir(parents=True, exist_ok=True)
    snap = {
        "patch": tier["patch"], "bracket": bracket, "fetched_at": iso(fetched_at),
        "rows": [{"slug": r["slug"], "role": r["role"], "tier": r["tier"], "winRate": r["winRate"],
                  "pickRate": r["pickRate"], "matches": r["matches"]} for r in tier["rows"]],
    }
    fn = SNAP_DIR / ("tierlist_%s_patch%s_%s.json" % (fetched_at.astimezone().strftime("%Y-%m-%d_%H%M%S_%f"), tier["patch"], bracket))
    atomic_write(fn, json.dumps(snap, indent=0))
    return fn, snap


def load_snapshots(bracket):
    snaps = []
    if not SNAP_DIR.exists():
        return snaps
    for p in sorted(SNAP_DIR.glob("tierlist_*.json")):
        try:
            s = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(s,dict):raise ValueError('Snapshot must be an object')
            if s.get("bracket") == bracket and s.get("rows") and not s.get("offline"):
                history_time(s.get("fetched_at"))
                s["_file"] = p.name
                snaps.append(s)
        except (ValueError, TypeError, OSError) as exc:
            print(f"Snapshot unavailable ({p.name}): {exc}")
            continue
    snaps.sort(key=lambda s: history_time(s["fetched_at"]))
    return snaps


def diff_snapshots(old, new):
    o = {(r["slug"], r["role"]): r for r in old["rows"]}
    n = {(r["slug"], r["role"]): r for r in new["rows"]}
    changes, added, gone = [], [], []
    for k, r in n.items():
        if k in o:
            p = o[k]
            changes.append({
                "slug": r["slug"], "role": r["role"], "tier_from": p["tier"], "tier_to": r["tier"],
                "wr_from": p["winRate"], "wr_to": r["winRate"], "wr_delta": round(r["winRate"] - p["winRate"], 2),
                "pr_from": p["pickRate"], "pr_to": r["pickRate"], "pr_delta": round(r["pickRate"] - p["pickRate"], 2),
                "matches_from": p["matches"], "matches_to": r["matches"],
                "tier_move": TIER_ORDER.get(p["tier"], 9) - TIER_ORDER.get(r["tier"], 9),
            })
        else:
            added.append({"slug": r["slug"], "role": r["role"], "tier": r["tier"], "winRate": r["winRate"], "matches": r["matches"]})
    for k, r in o.items():
        if k not in n:
            gone.append({"slug": r["slug"], "role": r["role"], "tier": r["tier"], "winRate": r["winRate"], "matches": r["matches"]})
    changes.sort(key=lambda c: -abs(c["wr_delta"]))
    return {"from": {"patch": old["patch"], "fetched_at": old["fetched_at"], "file": old.get("_file")},
            "to": {"patch": new["patch"], "fetched_at": new["fetched_at"]},
            "changes": changes, "new": added, "gone": gone}


def compute_changes(current, bracket):
    current_time = history_time(current.get("fetched_at"))
    snaps = [s for s in load_snapshots(bracket) if history_time(s["fetched_at"]) < current_time]
    prev_run = snaps[-1] if snaps else None
    prev_patch = None
    for s in reversed(snaps):
        if s["patch"] != current["patch"]:
            prev_patch = s
            break
    return {
        "snapshots_on_disk": len(snaps) + 1,
        "vs_previous_run": diff_snapshots(prev_run, current) if prev_run else None,
        "vs_previous_patch": diff_snapshots(prev_patch, current) if prev_patch else None,
    }


# Pred.gg history is independently validated and never reads Statz snapshots.
def history_time(value):
    if not isinstance(value,str): raise ValueError('History source timestamp missing')
    parsed=dt.datetime.fromisoformat(value.replace('Z','+00:00'))
    if parsed.tzinfo is None: raise ValueError('History source timestamp lacks timezone')
    return parsed.astimezone(dt.timezone.utc)


def history_cohort(value):
    if value.get('source')!='Pred.gg': raise ValueError('History source must be Pred.gg')
    if not re.fullmatch(r'\d+\.\d+(?:\.\d+)?',str(value.get('patch',''))): raise ValueError('History patch missing')
    if value.get('bracket') not in BRACKETS or value.get('bracket_label')!=value['bracket'].title()+'+': raise ValueError('History bracket missing/mismatched')
    if not isinstance(value.get('rating'),str) or not value['rating'].strip(): raise ValueError('History rating system missing')
    result={k:value[k] for k in ('source','patch','bracket','bracket_label','rating')}
    for k in ('versions','ranks','gameModes'):
        a=value.get(k)
        if not isinstance(a,list) or not a or any(not isinstance(x,str) or not x for x in a) or len(set(a))!=len(a): raise ValueError('History invalid '+k)
        if k!='gameModes' and any(not x.isdigit() for x in a): raise ValueError('History invalid '+k+' IDs')
        result[k]=sorted(a,key=int) if k!='gameModes' else sorted(a)
    # One patch line: the patch and, when present, its officially verified hotfixes (1.17 + 1.17.1 = versions 167, 168).
    if result['gameModes']!=['RANKED']: raise ValueError('History needs one patch and ranked mode')
    return result


def history_row(row,role=None):
    slug=row.get('slug');r=row.get('role')
    if not isinstance(slug,str) or not re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*',slug) or r not in ROLES or role and r!=role: raise ValueError('History hero/role identity missing')
    n=row.get('matches');w=row.get('wonGames');wr=row.get('winRate');b=row.get('banGames')
    if type(n) is not int or n<0 or type(w) is not int or not 0<=w<=n: raise ValueError('History wins/games invalid: '+slug)
    if (n==0 and wr is not None) or (n>0 and (type(wr) not in (int,float) or not math.isfinite(wr) or abs(wr-100*w/n)>1e-7)): raise ValueError('History rate does not reconcile: '+slug)
    if b is not None and (type(b) is not int or b<0): raise ValueError('History ban count invalid')
    hero_id=row.get('source_hero_id')
    if not isinstance(hero_id,str) or not hero_id.isdigit(): raise ValueError('History source hero ID missing')
    return {k:row[k] for k in ('slug','role','source_hero_id','winRate','matches','wonGames')}|{'banGames':b}


def scoped_snapshot(bundle,origin='live collection'):
    """Keep real source dates. A cached import is historical, never a new observation."""
    p=bundle.get('scoped_statistics') or {};official=bundle.get('official') or {}
    if bundle.get('offline') or p.get('status')!='ok' or p.get('errors'): raise ValueError('Pred.gg cohort is missing, partial or offline')
    cohort=history_cohort(p)
    if official.get('status')!='verified' or official.get('live',{}).get('version')!=cohort['patch']: raise ValueError('History patch was not officially verified')
    roster=set(p.get('hero_wide') or {})
    if not roster or set(p.get('roles') or {})!=set(ROLES): raise ValueError('History role/roster coverage incomplete')
    records={};source_rows={}
    for role in ROLES:
        block=p['roles'][role]
        if block.get('status')!='ok': raise ValueError('History role failed: '+role)
        url=block.get('url');when=block.get('fetched_at');history_time(when)
        if url!=pred_stats_url(cohort,role): raise ValueError('History source URL does not match cohort')
        records[role]={'url':url,'fetched_at':when}
        seen=set()
        for row in block.get('rows',[]):
            clean=history_row(row,role);key=(clean['slug'],role)
            if clean['slug'] in seen: raise ValueError('History duplicate source row')
            seen.add(clean['slug']);source_rows[key]=clean
            expected={k:cohort[k] for k in ('versions','gameModes','ranks')}|{'roles':[role.upper()]}
            if row.get('source')!='Pred.gg' or row.get('url')!=url or row.get('fetched_at')!=when or any(sorted(row.get('filter',{}).get(k,[]))!=sorted(v) for k,v in expected.items()): raise ValueError('History row cohort differs from its source')
        if seen!=roster: raise ValueError('History role roster is incomplete: '+role)
    rows=[];seen=set()
    for row in p.get('rows',[]):
        clean=history_row(row);key=(clean['slug'],clean['role'])
        if key in seen or clean!=source_rows.get(key): raise ValueError('History supported row is duplicated or differs from source')
        seen.add(key);rows.append(clean)
    if not rows: raise ValueError('History has zero supported rows')
    snap={'schema':1,'cohort':cohort,'fetched_at':max((r['fetched_at'] for r in records.values()),key=history_time),
          'records':records,'rows':sorted(rows,key=lambda r:(r['role'],r['slug']))}
    snap['id']=hashlib.sha256(json.dumps(snap,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    snap['origin']={'kind':origin,'bundle_generated_at':bundle.get('generated_at'),'bundle_version':bundle.get('tool_version')}
    return snap


def validate_scoped_snapshot(s):
    if s.get('schema')!=1: raise ValueError('Unsupported history schema')
    cohort=history_cohort(s.get('cohort') or {});records=s.get('records') or {}
    if cohort!=s['cohort']: raise ValueError('History cohort is not canonical')
    if set(records)!=set(ROLES): raise ValueError('History source records incomplete')
    for role,record in records.items():
        history_time(record.get('fetched_at'))
        if record.get('url')!=pred_stats_url(cohort,role): raise ValueError('History source URL differs from cohort')
    if history_time(s.get('fetched_at'))!=max(history_time(r['fetched_at']) for r in records.values()): raise ValueError('History date differs from source dates')
    rows=s.get('rows');seen=set()
    if not isinstance(rows,list) or not rows: raise ValueError('History has no rows')
    for row in rows:
        clean=history_row(row);key=(clean['slug'],clean['role'])
        if key in seen or clean!=row: raise ValueError('History duplicate or unexpected row fields')
        seen.add(key)
    digest=hashlib.sha256(json.dumps({k:s[k] for k in ('schema','cohort','fetched_at','records','rows')},sort_keys=True,separators=(',',':')).encode()).hexdigest()
    if s.get('id')!=digest: raise ValueError('History snapshot integrity mismatch')
    return s


def scoped_history_compatible(old,new,same_patch=False):
    a,b=old['cohort'],new['cohort']
    keys=('source','bracket','bracket_label','rating','ranks','gameModes')+ (('patch','versions') if same_patch else ())
    return all(a[k]==b[k] for k in keys)


def diff_scoped_snapshots(old,new):
    validate_scoped_snapshot(old);validate_scoped_snapshot(new)
    if not scoped_history_compatible(old,new) or history_time(old['fetched_at'])>=history_time(new['fetched_at']): raise ValueError('History cohorts/dates cannot be compared')
    if old['cohort']['patch']==new['cohort']['patch'] and old['cohort']['versions']!=new['cohort']['versions']: raise ValueError('History patch identity changed')
    before={(r['slug'],r['role']):r for r in old['rows']};after={(r['slug'],r['role']):r for r in new['rows']}
    changes=[];added=[];gone=[]
    for key in sorted(set(before)|set(after)):
        a=before.get(key);b=after.get(key)
        # Zero games means no rate, not 0%. Overlapping cohorts are never subtracted into incremental match rates.
        if a and b and a['matches'] and b['matches']:
            if a['source_hero_id']!=b['source_hero_id']: raise ValueError('History hero ID changed for '+key[0])
            changes.append({'slug':key[0],'role':key[1],'before':a,'after':b,'wr_delta':b['winRate']-a['winRate'],
                            'minimum_sample':min(a['matches'],b['matches']), 'sample_decreased':b['matches']<a['matches']})
        elif b and b['matches']:added.append(b)
        elif a and a['matches']:gone.append(a)
    return {'from':{k:old[k] for k in ('cohort','fetched_at','records','origin')},'to':{k:new[k] for k in ('cohort','fetched_at','records','origin')},
            'changes':changes,'new':added,'gone':gone,
            'note':'Rate movements compare overlapping or changing source populations. They are not independent samples, causal patch effects, incremental-match win rates, or confidence intervals for a change. Newly available/unavailable rows can reflect eligibility or sample coverage.'}


def scoped_movement(scoped):
    """The largest Pred.gg win-rate moves per role since the previous pull (2.53.0), small enough for the phone's first
    screen. Same rows and rule as the Changes table: both pulls carry 100+ games. A zero change is not a move."""
    d=scoped.get('vs_previous_run') if isinstance(scoped,dict) else None
    if not isinstance(d,dict) or not isinstance(d.get('changes'),list):return None
    side=lambda w:{'patch':w['cohort']['patch'],'fetched_at':w['fetched_at']}
    roles={}
    for role in ROLES:
        rows=[c for c in d['changes'] if c.get('role')==role and (c.get('minimum_sample') or 0)>=100 and isinstance(c.get('wr_delta'),(int,float))]
        moved=[c for c in rows if abs(c['wr_delta'])>=0.01]
        pick=lambda c:{'slug':c['slug'],'wr_delta':round(c['wr_delta'],4),'matches_from':c['before']['matches'],'matches_to':c['after']['matches']}
        roles[role]={'compared':len(rows),
                     'rises':[pick(c) for c in sorted((c for c in moved if c['wr_delta']>0),key=lambda c:(-c['wr_delta'],c['slug']))[:2]],
                     'falls':[pick(c) for c in sorted((c for c in moved if c['wr_delta']<0),key=lambda c:(c['wr_delta'],c['slug']))[:2]]}
    return {'window':'vs_previous_run','from':side(d['from']),'to':side(d['to']),'bracket_label':d['to']['cohort'].get('bracket_label'),
            'minimum_games':100,'roles':roles}


TREND_DAYS = 7


def scoped_trend(snapshots,current):
    """Each hero and role's Pred.gg win rate and games, one pull a day over the last TREND_DAYS days of the current cohort
    (same patch, versions, rank and rating), for the hero page (2.54.0). Going back from the newest pull, each point is the
    latest pull at least 24 hours before the one after it, so no two points share a calendar date in any time zone. Each
    point counts the whole patch line so far, so points overlap and are not separate samples. None until two points."""
    end=history_time(current['fetched_at']);points=[]
    for s in sorted(snapshots,key=lambda s:history_time(s['fetched_at']),reverse=True):
        at=history_time(s['fetched_at'])
        if not (dt.timedelta(0)<=end-at<dt.timedelta(days=TREND_DAYS) and scoped_history_compatible(s,current,True)):continue
        if not points or at<=history_time(points[-1]['fetched_at'])-dt.timedelta(days=1):points.append(s)
    points.reverse()
    if len(points)<2:return None
    series={}
    for row in current['rows']:
        if not row['matches']:continue
        values=[]
        for s in points:
            r=next((x for x in s['rows'] if x['slug']==row['slug'] and x['role']==row['role']),None)
            same=r and r['matches'] and r.get('source_hero_id')==row.get('source_hero_id')   # as diff_scoped_snapshots: a changed id is not the same hero
            values.append([round(r['winRate'],2),r['matches']] if same else None)
        series.setdefault(row['role'],{})[row['slug']]=values
    return {'window_days':TREND_DAYS,'basis':'patch_to_date','patch':current['cohort']['patch'],'bracket_label':current['cohort']['bracket_label'],
            'points':[s['fetched_at'] for s in points],'series':series,
            'note':'Win rate and games at one Pred.gg pull a day, each at least 24 hours after the one before. Each pull counts the whole patch so far, so the points overlap; a change is not a separate sample or a measured patch effect.'}


def with_scoped_movement(bundle):
    """A bundle collected before 2.53.0 gets the same movement digest at publication. Observations are unchanged."""
    sc=bundle.get('scoped_changes')
    if not isinstance(sc,dict) or 'movement' in sc:return bundle
    try:movement=scoped_movement(sc)
    except (KeyError,TypeError,ValueError):return bundle
    return bundle if movement is None else {**bundle,'scoped_changes':{**sc,'movement':movement}}


def attach_scoped_history(bundle,import_saved=True):
    out={'source':'Pred.gg','status':'unavailable','errors':[],'vs_previous_run':None,'vs_previous_patch':None,'snapshots_on_disk':0,'imported':0}
    bundle['scoped_changes']=out
    try:current=scoped_snapshot(bundle)
    except (ValueError,TypeError,KeyError) as e:out['reason']=str(e);return out
    directory=SNAP_DIR/'pred';seen={}
    try:directory.mkdir(parents=True,exist_ok=True)
    except OSError as e:
        out['reason']='Could not create history directory: '+str(e)
        bundle.setdefault('errors',[]).append({'source':'Pred.gg local history','severity':'warning','detail':out['reason']})
        return out
    def report(name,error):out['errors'].append({'file':name,'detail':str(error)})
    def store(s):
        if s['id'] in seen:return False
        path=directory/('pred_'+s['id']+'.json')
        if path.exists():validate_scoped_snapshot(load_bundle(path))
        else:atomic_write(path,json.dumps(s,ensure_ascii=False,separators=(',',':')))
        seen[s['id']]=s;return True
    for path in sorted(directory.glob('pred_*.json')):
        try:s=validate_scoped_snapshot(load_bundle(path));seen[s['id']]=s
        except (OSError,ValueError,TypeError,KeyError) as e:report(path.name,e)
    # Existing public source records can seed history without refetching or changing their dates.
    if import_saved:
        paths=set(DATA_DIR.glob('bundle_patch*.json'))|set(DATA_DIR.glob('last_successful_*.json'))|{LATEST_BUNDLE}
        for path in sorted(paths):
            if not path.exists():continue
            try:
                old=load_bundle(path)
                if not old.get('scoped_statistics'):continue  # Legacy Statz-only bundles are a different source.
                s=scoped_snapshot(old,'retained source bundle')
                if s['id']!=current['id'] and store(s):out['imported']+=1
            except (OSError,ValueError,TypeError,KeyError) as e:report(path.name,e)
    try:store(current)
    except (OSError,ValueError,TypeError,KeyError) as e:report('current snapshot',e)
    older=[s for s in seen.values() if history_time(s['fetched_at'])<history_time(current['fetched_at']) and scoped_history_compatible(s,current)]
    older.sort(key=lambda s:history_time(s['fetched_at']))
    same=[s for s in older if scoped_history_compatible(s,current,True)]
    version=lambda patch:tuple(map(int,patch.split('.')))+(0,)*(3-len(patch.split('.')))
    patches=[s for s in older if version(s['cohort']['patch'])<version(current['cohort']['patch'])]
    for key,choices in [('vs_previous_run',same),('vs_previous_patch',patches)]:
        if choices:
            try:out[key]=diff_scoped_snapshots(choices[-1],current)
            except (ValueError,TypeError,KeyError) as e:report(key,e)
    out.update({'status':'partial' if out['errors'] else 'ok','current':{k:current[k] for k in ('cohort','fetched_at','records','origin')},
                'snapshots_on_disk':len(seen),'compatible_prior_collections':len(older)})
    try:out['movement']=scoped_movement(out)
    except (KeyError,TypeError,ValueError) as e:report('movement',e)
    try:out['trend']=scoped_trend(list(seen.values()),current)
    except (KeyError,TypeError,ValueError) as e:report('trend',e)
    if out['errors']:bundle.setdefault('errors',[]).append({'source':'Pred.gg local history','severity':'warning','detail':'Some history records could not be used: '+'; '.join(x['file']+': '+x['detail'] for x in out['errors'])})
    return out


# ============================================================================
# 9. BUNDLE + CACHE
# ============================================================================

def bundle_path(patch, bracket):
    return DATA_DIR / ("bundle_patch%s_%s.json" % (patch, bracket))


def save_bundle(bundle, path, also_latest=True):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    text = json.dumps(bundle, ensure_ascii=False, separators=(",", ":"))
    atomic_write(path, text)
    if also_latest:
        atomic_write(LATEST_BUNDLE, text)


def load_bundle(path):
    return json.loads(path.read_text(encoding="utf-8"))


def bundle_statz_discontinued(b):
    if not isinstance(b, dict):
        return False
    bracket = (b.get("bracket") or {}).get("segment")
    after = statz_discontinued_after(bracket)
    if not after:
        return False
    sources = b.get("sources") or {}
    tier = sources.get("statz_tierlist") or {}
    pages = sources.get("statz_hero_pages") or {}
    if not (
        tier.get("status") == "discontinued"
        and pages.get("status") == "discontinued"
        and tier.get("discontinued_after_patch") == after
        and pages.get("discontinued_after_patch") == after
    ):
        return False
    for src in (tier, pages):
        if src.get("fetched_at") is not None and timestamp_age(src.get("fetched_at")) is None:
            return False
    if b.get("tier_list") and any(timestamp_age(src.get("fetched_at")) is None for src in (tier, pages)):
        return False
    return True


def bundle_is_complete(b):
    """A cached bundle may be reused only if nothing in it is missing, blocked, offline or conflicting."""
    try:
        if b.get("schema") != 3:
            return False, "bundle schema needs an upgrade"
        if b.get("offline"):
            return False, "bundle was collected offline"
        if not bundle_statz_discontinued(b):
            if b["sources"].get("statz_tierlist",{}).get("status")!="ok":
                return False, "Statz tier list was not refreshed"
            src = b["sources"]["statz_hero_pages"]
            if src.get("status") != "ok" or src.get("offline"):
                return False, "hero pages were %s" % (src.get("status") or "incomplete")
        if b["sources"]["omeda_heroes"].get("status") != "ok":
            return False, "omeda.city kit data was missing"
        # Muse review of PR #241 (audit F10): a failed items.json used to leave a complete bundle with an empty item
        # index and a fresh date. Items kept from an earlier collection are not this collection's either.
        if (b["sources"].get("omeda_items") or {}).get("status") != "ok":
            return False, "omeda.city item data was missing"
        if b.get("failed_pages") or b.get("patch_conflicts"):
            return False, "%d hero page(s) were missing or conflicting" % (len(b.get("failed_pages") or []) + len(b.get("patch_conflicts") or []))
        if any(e.get("severity") == "error" for e in b.get("errors", [])):
            return False, "it recorded a source error"
        return True, "complete"
    except Exception as e:
        return False, "unreadable (%s)" % e


def build_bundle(tier, tier_fetch, page_results, omeda_heroes, omeda_items, omeda_meta, settings, bracket, pull_timing):
    errors = []
    warnings = []
    offline = bool(pull_timing.get("offline"))

    # ---- canonical statz hero list (all 54, incl. heroes with no tier-list data) ----
    statz_hero_list = []
    for r in page_results.values():
        if r.get("ok") and r["data"].get("heroes"):
            statz_hero_list = r["data"]["heroes"]
            break
    if not statz_hero_list:
        warnings.append({"source": "statz.gg hero pages", "detail": "no page carried the 'var heroes' list; hero roster limited to the tier list"})

    heroes = {}
    for h in statz_hero_list:
        try:
            heroes[h["name"]] = {
                "slug": h["name"], "display_name": h["display_name"],
                "image": statz_image_name(h["display_name"]),
                "statz_roles": [statz_role_normalize(r) for r in (h.get("roles") or [])],
                "tier_roles": [], "roles": {},
            }
        except Exception as e:
            warnings.append({"source": "statz.gg var heroes", "detail": "skipped entry %r: %s" % (h, e)})
    for r in tier["rows"]:
        h = heroes.setdefault(r["slug"], {"slug": r["slug"], "display_name": r["display_name"], "image": None,
                                          "statz_roles": [], "tier_roles": [], "roles": {}})
        if r["image"]:
            h["image"] = r["image"]          # harvested, handles 'Iggy-&-Scorch.webp', 'GRIM.exe.webp', 'Lt.-Belica.webp'
        if r["role"] not in h["tier_roles"]:
            h["tier_roles"].append(r["role"])
        if r["role"] not in h["statz_roles"]:
            h["statz_roles"].append(r["role"])

    # ---- omeda join (by slug; report every mismatch) ----
    om_by_slug = {h["slug"]: h for h in (omeda_heroes or [])}
    if omeda_heroes:
        missing_in_omeda = sorted(s for s in heroes if s not in om_by_slug)
        missing_in_statz = sorted(s for s in om_by_slug if s not in heroes)
        if missing_in_omeda:
            warnings.append({"source": "join statz<->omeda", "detail": "statz heroes with no omeda match (no kit data): %s" % ", ".join(missing_in_omeda)})
        if missing_in_statz:
            warnings.append({"source": "join statz<->omeda", "detail": "omeda heroes with no statz match: %s" % ", ".join(missing_in_statz)})
    for slug, h in heroes.items():
        o = om_by_slug.get(slug)
        if not o:
            h["omeda"] = None
            continue
        h["omeda"] = {"id": o["id"], "name": o.get("name"), "image": o.get("image"),
                      "roles": [x for x in (omeda_role_normalize(r) for r in o.get("roles") or []) if x],
                      "classes": o.get("classes") or []}
        h["classes"] = o.get("classes") or []
        h["abilities"] = [{
            "key": a.get("key"), "display_name": a.get("display_name"), "image": a.get("image"),
            "cooldown": a.get("cooldown"), "cost": a.get("cost"),
            "game_description": a.get("game_description"), "menu_description": a.get("menu_description"),
        } for a in (o.get("abilities") or []) if isinstance(a, dict)]

    # ---- per hero/role data from statz pages ----
    perks, items = {}, {}
    image_index = {"heroes": {}, "items": {}, "perks": {}}
    patch_conflicts = []
    bracket_labels = set()
    ranked_fields = set()
    failed_pages = []
    blocked = False
    for key, r in sorted(page_results.items()):
        slug, role = key.split("|")
        h = heroes.setdefault(slug, {"slug": slug, "display_name": slug, "image": None, "statz_roles": [role], "tier_roles": [], "roles": {}})
        if not r.get("ok"):
            h["roles"][role] = {"status": "failed", "error": r.get("error")}
            failed_pages.append({"slug": slug, "role": role, "error": r.get("error"), "url": statz_hero_url(slug, role, bracket)})
            blocked = blocked or bool(r.get("blocked")) or "blocked" in str(r.get("error") or "")
            continue
        d = r["data"]
        if d.get("patch") and d["patch"] != tier["patch"]:
            # Surface, never blend: a page from another patch is excluded like a failed page.
            patch_conflicts.append({"slug": slug, "role": role, "page_patch": d["patch"], "tier_list_patch": tier["patch"]})
            h["roles"][role] = {"status": "patch_conflict", "error": "page reports Patch %s but the tier list says Patch %s - excluded; run Refresh Data.bat later" % (d["patch"], tier["patch"])}
            continue
        try:
            ls = d["laneStats"]
            if d.get("bracket_label"):
                bracket_labels.add(d["bracket_label"])
            if ls.get("ranked"):
                ranked_fields.add(str(ls["ranked"]))
            hl = ls.get("heroLanes") or {}
            if "hero_wide" not in h:
                h["hero_wide_url"] = r.get("url") or statz_hero_url(slug, role, bracket)
                h["hero_wide_fetched_at"] = r.get("fetched_at") or pull_timing.get("fetched_at")
                h["hero_wide"] = {
                    "tier": hl.get("tier"), "winRate": hl.get("winRate"), "pickRate": hl.get("pickRate"),
                    "banRate": hl.get("banRate", ls.get("banRate")), "wonGames": _games(hl.get("wonGames")),
                    "playedGames": _games(hl.get("playedGames")), "banGames": hl.get("banGames", ls.get("banGames")),
                    "defaultLane": (str(hl.get("defaultLane") or "")).lower() or None,
                    "possibleLanes": [x for x in (omeda_role_normalize(l) for l in hl.get("possibleLanes") or []) if x],
                    "source": "statz.gg heroLanes on the %s/%s page" % (slug, role),
                }
                h["_teammates_raw"] = [t for t in (hl.get("teamMatesStats") or []) if isinstance(t, dict) and t.get("name")]
                h["general_strong_against"] = [{"slug": e["name"], "display_name": e.get("display_name"), "played": _games(e.get("playedGames")),
                                                "won": _games(e.get("wonGames")), "wr": e.get("winRate")}
                                               for e in (hl.get("generalStrongAgainstStats") or []) if isinstance(e, dict) and e.get("name")]
                h["general_counters"] = [{"slug": e["name"], "display_name": e.get("display_name"), "played": _games(e.get("playedGames")),
                                          "won": _games(e.get("wonGames")), "wr": e.get("winRate")}
                                         for e in (hl.get("generalCountersStats") or []) if isinstance(e, dict) and e.get("name")]
                h["lane_previews"] = hl.get("lane_previews") or []
            if d.get("abilities"):
                h["statz_abilities"] = {k: {"display_name": v.get("display_name"), "key": v.get("key"),
                                            "menu_description": v.get("menu_description"), "cooldown": v.get("cooldown"), "cost": v.get("cost")}
                                        for k, v in d["abilities"].items() if isinstance(v, dict)}
            h["roles"][role] = {
                "status": "ok", "tier": ls.get("tier"), "rank": ls.get("rank"), "winRate": ls.get("winRate"),
                "pickRate": ls.get("pickRate"), "banRate": ls.get("banRate"), "wonGames": _games(ls.get("wonGames")),
                "playedGames": _games(ls.get("playedGames")), "banGames": ls.get("banGames"), "ranked": ls.get("ranked"),
                "builds": [trim_build(b) for b in ls.get("builds_by_perk") or [] if isinstance(b, dict)],
                "matchups": aggregate_matchups(ls),
                "fetch_secs": r.get("secs"), "fetched_at": r.get("fetched_at") or pull_timing.get("fetched_at"), "patch": d["patch"], "url": r.get("url") or statz_hero_url(slug, role, bracket),
            }
            for k, v in (d.get("perks") or {}).items():
                if k not in perks and isinstance(v, dict):
                    perks[k] = {"display_name": v.get("display_name"), "slot": v.get("slot"), "hero": v.get("hero"),
                                "description": clean_text(v.get("description")), "image": statz_image_name(v.get("display_name") or k)}
            for k, v in (d.get("items") or {}).items():
                if k not in items and isinstance(v, dict):
                    items[k] = {"name": v.get("name"), "total_price": v.get("total_price"), "stats": v.get("stats") or {},
                                "effects": [{"name": e.get("name"), "active": e.get("active"), "cooldown": e.get("cooldown"),
                                             "condition": clean_text(e.get("condition")), "text": clean_text(e.get("menu_description"))}
                                            for e in (v.get("effects") or []) if isinstance(e, dict)],
                                "image": statz_image_name(v.get("name") or k)}
            for kind, names in (d.get("image_names") or {}).items():
                for fn in names:
                    image_index[kind][norm_key(fn[:-5])] = fn
        except Exception as e:
            # A shape change inside one page must mark that hero, never kill the run.
            msg = "page parsed but its data had an unexpected shape: %s: %s" % (type(e).__name__, e)
            h["roles"][role] = {"status": "failed", "error": msg}
            failed_pages.append({"slug": slug, "role": role, "error": msg, "url": statz_hero_url(slug, role, bracket)})

    for slug, h in heroes.items():
        if not h.get("image"):
            h["image"] = statz_image_name(h["display_name"])

    # ---- derived kit tags (omeda first; statz ability text as fallback) ----
    for slug, h in heroes.items():
        src = "omeda.city heroes.json"
        if not h.get("abilities") and h.get("statz_abilities"):
            src = "statz.gg ability text (omeda match missing)"
            h["abilities"] = [{"key": v.get("key"), "display_name": v.get("display_name"), "image": None, "cooldown": v.get("cooldown"),
                               "cost": v.get("cost"), "game_description": "", "menu_description": v.get("menu_description")}
                              for v in h["statz_abilities"].values()]
        if h.get("abilities"):
            try:
                tags, ev = derive_tags(h)
                h["tags"], h["tag_evidence"], h["tags_source"] = tags, ev, src
            except Exception as e:
                h["tags"], h["tag_evidence"], h["tags_source"] = None, {}, None
                warnings.append({"source": "kit tagging", "detail": "%s: tagging failed (%s); derived synergy unavailable for this hero" % (slug, e)})
        else:
            h["tags"], h["tag_evidence"], h["tags_source"] = None, {}, None
            warnings.append({"source": "kit tagging", "detail": "%s: no ability text from omeda or statz; derived synergy unavailable" % slug})
        for a in h.get("abilities") or []:
            a["text"] = clean_text(a.get("menu_description") or a.get("game_description"))
            a["game_text"] = clean_text(a.get("game_description"))
            # Raw semantic descriptions are retained for kit evidence and verified corrections.
        possible = set(h["statz_roles"]) | set((h.get("omeda") or {}).get("roles") or [])
        h["roles_order"] = [r for r in ROLES if r in possible]
        h["role_evidence"] = {r: ("statz.gg role sample" if r in h["tier_roles"] else "omeda.city suggested role; no statz role sample") for r in h["roles_order"]}
        for r in h["roles_order"]:
            h["roles"].setdefault(r, {"status": "unavailable", "error": "No statz hero/role page in this bracket's tier list."})

    # ---- measured pairs + the censoring statz applies to its teammate lists ----
    pairs, unresolved = compute_pairs(heroes)
    all_raw = [t for h in heroes.values() for t in (h.get("_teammates_raw") or [])]
    listed_wrs = [float(t["winRate"]) for t in all_raw if isinstance(t.get("winRate"), (int, float))]
    pairs_meta = {
        "entries": len(all_raw),
        "min_listed_wr": round(min(listed_wrs), 1) if listed_wrs else None,
        "max_list_len": max((len(h.get("_teammates_raw") or []) for h in heroes.values()), default=0),
        "one_sided": bool(listed_wrs) and min(listed_wrs) >= 50.0,
        "note": "Statz publishes selective teammate lists. An absent pair is unknown, not evidence of a bad pairing. Pair samples are hero-wide; their role and queue composition are not provided.",
    }
    for h in heroes.values():
        h["partners_listed"] = len(h.get("_teammates_raw") or [])
        # Keep raw observations to allow independent recalculation and audit.
    if unresolved:
        missing = sorted({u.split(" -> ")[1].split(" (")[0] for u in unresolved})
        warnings.append({"source": "synergy", "detail": "%d teammate entries involve heroes that have no statz hero page in this bracket (%s), so no baseline exists and those pairs are not ranked." % (len(unresolved), ", ".join(heroes[m]["display_name"] if m in heroes else m for m in missing))})

    # ---- how big is the hero-wide pool compared with the tier list? (statz does not say why they differ) ----
    tier_games = sum(_games(r.get("matches")) for r in tier["rows"])
    hw_games = sum((h.get("hero_wide") or {}).get("playedGames") or 0 for h in heroes.values())
    pool_ratio = round(hw_games / tier_games, 2) if tier_games else None
    pool_note = None
    if pool_ratio and pool_ratio > 1.1:
        pool_note = ("hero-wide figures (hero-wide win rate, pairs, hero-wide matchups, ban rate) come from a pool about %.1fx the "
                     "games on the %s tier list; statz does not state what the extra games are." % (pool_ratio, tier.get("bracket_label") or bracket))
        warnings.append({"source": "statz.gg hero pages", "detail": pool_note})

    # ---- errors and warnings ----
    # Collected pages are those that produced a role record: a page that downloaded but failed parsing is failed,
    # and a page from another patch is conflicting, so ok + failed + conflicting always equals requested.
    ok_pages = len(page_results) - len(failed_pages) - len(patch_conflicts)
    if ok_pages == 0:
        errors.append({"source": "statz.gg hero pages", "severity": "error", "detail": "0 of %d hero/role pages parsed. Statz build variants, pair observations and matchups are unavailable; independent Pred.gg panels have their own status." % len(page_results)})
    if blocked:
        errors.append({"source": "statz.gg hero pages", "severity": "error",
                       "detail": "statz.gg rate-limited or blocked the run; %d of %d hero/role pages are missing. Wait an hour, then double-click Refresh Data.bat." % (len(failed_pages), len(page_results))})
    elif failed_pages and len(failed_pages) > FAILED_PAGE_ERROR_SHARE * max(1, len(page_results)):
        errors.append({"source": "statz.gg hero pages", "severity": "error",
                       "detail": "%d of %d hero/role pages failed to load or parse (listed below and on the Data tab). Double-click Refresh Data.bat to try again." % (len(failed_pages), len(page_results))})
    for fp in failed_pages:
        errors.append({"source": "statz.gg hero page %s/%s" % (fp["slug"], fp["role"]), "severity": "warning", "detail": fp["error"]})
    if patch_conflicts:
        errors.append({"source": "statz.gg", "severity": "error", "detail": "%d hero page(s) report a different patch than the tier list (%s). Those pages were EXCLUDED, not blended; see the Data tab and run Refresh Data.bat later." % (len(patch_conflicts), tier["patch"])})
    if not omeda_heroes:
        errors.append({"source": "omeda.city heroes.json", "severity": "error", "detail": omeda_meta.get("heroes_error") or "unavailable"})
    elif omeda_meta.get("heroes_retained"):
        errors.append({"source": "omeda.city heroes.json", "severity": "error", "detail": (omeda_meta.get("heroes_error") or "unavailable") +
                       ". Hero kits are kept from the collection fetched " + omeda_meta["heroes_retained"]["fetched_at"] + "; Pred.gg kits replace them where collected."})
    # A failed items.json is a required-source error, kept items or not (bundle_is_complete refuses the collection), so
    # the publisher retries it and never reads the attempt as optional-Pred.gg-only (Codex review of #241 at 7c5dc11).
    if omeda_meta.get("items_retained"):
        errors.append({"source": "omeda.city items.json", "severity": "error", "detail": (omeda_meta.get("items_error") or "unavailable") +
                       ". Item definitions are kept from the collection fetched " + omeda_meta["items_retained"]["fetched_at"] + "; Pred.gg items replace them where collected."})
    elif not omeda_items and omeda_meta.get("items_error"):
        errors.append({"source": "omeda.city items.json", "severity": "error", "detail": omeda_meta["items_error"]})
    for p in SETTINGS_PROBLEMS:
        warnings.append({"source": "settings.json", "detail": p})
    for w in warnings:
        errors.append({"source": w["source"], "severity": "warning", "detail": w["detail"]})

    omeda_items_index = {}
    for it in omeda_items or []:
        try:
            omeda_items_index[it["id"]] = {"display_name": it.get("display_name"), "slug": it.get("slug"), "image": it.get("image"),
                                           "slot_type": it.get("slot_type"), "total_price": it.get("total_price"), "rarity":it.get("rarity"), "build_paths":it.get("build_paths"), "requirements":it.get("requirements"), "stats":it.get("stats",{})}
        except Exception:
            continue

    hero_pages_status = "ok" if ok_pages and ok_pages == len(page_results) and not patch_conflicts else ("partial (%d missing)" % (len(failed_pages) + len(patch_conflicts)) if ok_pages else "failed")
    bundle = {
        "schema": 3, "tool_version": VERSION, "generated_at": iso(now_utc()), "offline": offline,
        "patch": tier["patch"], "patch_conflicts": patch_conflicts,
        "bracket": {"segment": bracket, "label": tier.get("bracket_label") or (sorted(bracket_labels)[0] if bracket_labels else None),
                    "statz_ranked_field": sorted(ranked_fields), "options": tier.get("bracket_options") or [],
                    "note": "statz.gg labels this bracket '%s'. The tool shows exactly what statz reports for that selection; whether it is ranked-queue-only is not stated by statz and is not claimed here." % (tier.get("bracket_label") or bracket)},
        "sources": {
            "statz_tierlist": {"url": statz_tierlist_url(bracket), "fetched_at": tier_fetch["fetched_at"], "secs": tier_fetch["secs"], "rows": len(tier["rows"]),
                               "status": "offline (read from disk)" if tier_fetch.get("offline") else "ok"},
            "statz_hero_pages": {"url_pattern": statz_hero_url("{hero}", "{role}", bracket), "fetched_at": None if offline else pull_timing["fetched_at"],
                                 "status": "offline (read from disk)" if offline else hero_pages_status,
                                 "total_secs": None if offline else pull_timing["secs"], "concurrency": settings["concurrency"], "stagger_secs": REQUEST_STAGGER,
                                 "ok": ok_pages, "failed": len(failed_pages), "conflicting": len(patch_conflicts), "requested": len(page_results),
                                 "coverage": hero_page_coverage(len(page_results), ok_pages, len(failed_pages), len(patch_conflicts)),
                                 "mean_secs": None if offline else round(sum((r.get("secs") or 0) for r in page_results.values() if r.get("ok")) / max(1, ok_pages), 2),
                                 "offline": offline, "blocked": blocked},
            "omeda_heroes": {"url": OMEDA_BASE + "/heroes.json", "fetched_at": omeda_meta.get("fetched_at"), "secs": omeda_meta.get("heroes_secs"),
                             "count": len(omeda_heroes or []), "status": ("offline (read from disk)" if omeda_meta.get("offline") else "ok") if omeda_heroes else "failed", "error": omeda_meta.get("heroes_error")}
                            if not omeda_meta.get("heroes_retained") else
                            {"url": OMEDA_BASE + "/heroes.json", "fetched_at": omeda_meta["heroes_retained"]["fetched_at"], "secs": None,
                             "count": len(omeda_heroes or []), "status": "retained", "error": omeda_meta.get("heroes_error"),
                             "attempted_at": omeda_meta.get("fetched_at"),
                             "note": "This collection could not read omeda.city heroes.json; the kits of the previous collection are kept with their original fetch date. Pred.gg kits replace them where collected."},
            # A failed items.json is never dated as fetched now (Muse review of PR #241, audit F10); items kept from
            # an earlier collection keep that collection's date, like retained kits.
            "omeda_items": ({"url": OMEDA_BASE + "/items.json", "fetched_at": omeda_meta.get("fetched_at"), "secs": omeda_meta.get("items_secs"),
                             "count": len(omeda_items or []), "status": "offline (read from disk)" if omeda_meta.get("offline") else "ok", "error": None}
                            if omeda_items and not omeda_meta.get("items_retained") else
                            {"url": OMEDA_BASE + "/items.json", "fetched_at": omeda_meta["items_retained"]["fetched_at"], "secs": None,
                             "count": len(omeda_items or []), "status": "retained", "error": omeda_meta.get("items_error"),
                             "attempted_at": omeda_meta.get("fetched_at"),
                             "note": "This collection could not read omeda.city items.json; the item definitions of the previous collection are kept with their original fetch date. Pred.gg items replace them where collected."}
                            if omeda_meta.get("items_retained") else
                            {"url": OMEDA_BASE + "/items.json", "fetched_at": None, "secs": omeda_meta.get("items_secs"),
                             "count": 0, "status": "failed", "error": omeda_meta.get("items_error") or "unavailable",
                             "attempted_at": omeda_meta.get("fetched_at")}),
        },
        "errors": errors,
        "roles_order": ROLES, "role_label": ROLE_LABEL, "tier_order": TIER_ORDER,
        "thresholds": {"min_pair_games": MIN_PAIR_GAMES, "thin_pair_games": THIN_PAIR_GAMES},
        "heroes": heroes, "tier_list": tier["rows"], "pairs": pairs, "pairs_meta": pairs_meta,
        "pool_ratio": pool_ratio, "pool_note": pool_note,
        "matchup_note": "statz lists at most 8 counters and 8 favourable opponents per build variant, chosen by win rate, so opponents near 50% are absent and 'Games' is only the games in those lists",
        "perks": perks, "items": items, "omeda_items": omeda_items_index, "image_index": image_index,
        "failed_pages": failed_pages, "settings": settings,
        "cache": {"used": False},
    }
    return bundle


# ============================================================================
# 10. RENDER
# ============================================================================

def render(bundle, out_path=None):
    out_path = out_path or OUT_HTML
    if not UI_TEMPLATE.exists():
        raise RuntimeError("ui.html is missing next to predecessor_meta.py - cannot render")
    tpl = UI_TEMPLATE.read_text(encoding="utf-8")
    if "__BUNDLE_JSON__" not in tpl:
        raise RuntimeError("ui.html has no __BUNDLE_JSON__ placeholder - cannot render")
    payload = json.dumps(bundle, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    out_path.write_text(tpl.replace("__BUNDLE_JSON__", payload, 1), encoding="utf-8")
    return out_path


def render_error_page(title, lines):
    body = "".join("<li>%s</li>" % htmllib.escape(str(l)) for l in lines)
    OUT_HTML.write_text(
        "<!doctype html><html><head><meta charset='utf-8'><title>Predecessor Meta - error</title>"
        "<style>body{background:#0f131e;color:#d2d3d5;font-family:Segoe UI,system-ui,sans-serif;padding:40px;max-width:900px}"
        "h1{color:#ff364f}li{margin:8px 0}code{background:#2f3c5f;padding:2px 6px;border-radius:4px}</style></head><body>"
        "<h1>%s</h1><ul>%s</ul><p>Nothing was rendered from stale or partial data. Fix the problem and run again "
        "(double-click <code>Predecessor Meta Tool.bat</code>).</p></body></html>" % (htmllib.escape(title), body),
        encoding="utf-8")
    return OUT_HTML


def open_in_browser(path):
    try:
        os.startfile(str(path))  # Windows
    except Exception as e:
        log("Could not open the browser automatically (%s). Open this file yourself: %s" % (e, path))



# ============================================================================
# 11. VALIDATION + OFFICIAL PATCH EVIDENCE
# ============================================================================

def checked_number(value, field, low=None, high=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError('%s: missing or invalid number (%r)' % (field, value))
    if (low is not None and value < low) or (high is not None and value > high):
        raise ValueError('%s: out of range (%r)' % (field, value))
    return value


def validate_observation(obj, field):
    if not isinstance(obj, dict):
        raise ValueError(field + ': expected an observation object')
    n, w = _games(obj.get('playedGames')), _games(obj.get('wonGames'))
    wr = checked_number(obj.get('winRate'), field + '.winRate', 0, 100)
    if not n or w > n:
        raise ValueError(field + ': invalid wins/sample')
    if abs(w * 100 / n - wr) > 0.11:
        raise ValueError(field + ': source win rate disagrees with wins/sample')
    return n, w, wr


def _format_metric_path(root, path):
    if not path:
        return root
    return root + "".join(("." + str(k)) if is_dict else ("[%d]" % k) for is_dict, k in path)


def validate_metrics(obj, field):
    path = []

    def check_dict(d):
        if "playedGames" in d or "wonGames" in d or "winRate" in d:
            try:
                validate_observation(d, "")
            except ValueError:
                validate_observation(d, _format_metric_path(field, path))
        for key in ("pickRate", "banRate"):
            if key in d:
                try:
                    checked_number(d[key], "", 0, 100)
                except ValueError:
                    checked_number(d[key], _format_metric_path(field, path) + "." + key, 0, 100)

    if isinstance(obj, dict):
        check_dict(obj)
        iters = [(True, iter(obj.items()))]
    elif isinstance(obj, list):
        iters = [(False, enumerate(obj))]
    else:
        return

    while iters:
        is_dict, it = iters[-1]
        try:
            key, value = next(it)
        except StopIteration:
            iters.pop()
            if path:
                path.pop()
            continue
        if is_dict and key == "banGames":
            _games(value)
        if isinstance(value, dict):
            path.append((is_dict, key))
            check_dict(value)
            iters.append((True, iter(value.items())))
        elif isinstance(value, list):
            path.append((is_dict, key))
            iters.append((False, enumerate(value)))


def wilson(wins, games):
    n, w = _games(games), _games(wins)
    if n == 0 or w > n: raise ValueError('Wilson requires a valid observed sample')
    z, p = 1.959963984540054, w / n
    den = 1 + z * z / n
    center = (p + z * z / (2 * n)) / den
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return [round(max(0, center - half) * 100, 2), round(min(1, center + half) * 100, 2)]


def atomic_write(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.' + secrets.token_hex(5) + '.tmp')
    try:
        with tmp.open('w', encoding='utf-8', newline='\n') as f:
            f.write(text); f.flush(); os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists(): tmp.unlink()


OFFICIAL_INDEX = 'https://www.predecessorgame.com/en-US/news/patch-notes'
OFFICIAL_ORIGIN = 'https://www.predecessorgame.com'


class OfficialReader(HTMLParser):
    """Official news HTML only. Statz ingestion remains in section 3."""
    def __init__(self):
        super().__init__(); self.skip = 0; self.active = None; self.parts = []; self.blocks = []; self.links = []; self.anchor = ''
    def handle_starttag(self, tag, attrs):
        d = dict(attrs)
        if tag in ('script', 'style'): self.skip += 1
        if self.skip: return
        if tag == 'a' and d.get('href'): self.links.append(d['href']); self.anchor = d['href']
        if tag == 'img': self.blocks.append(('image', d.get('src', '')))
        if tag in ('h1', 'h2', 'h3', 'h4', 'p', 'blockquote'):
            if tag.startswith('h') and tag != 'h1' and '/news/patch-notes/' in self.anchor: return
            self.active = tag; self.parts = []
        if tag == 'br' and self.active: self.parts.append('\n')
    def handle_endtag(self, tag):
        if tag == 'a': self.anchor = ''
        if tag in ('script', 'style'): self.skip = max(0, self.skip - 1)
        if tag == self.active:
            self.blocks.append((tag, re.sub(r'[ \t]+', ' ', ''.join(self.parts)).strip()))
            self.active = None; self.parts = []
    def handle_data(self, data):
        if self.active and not self.skip: self.parts.append(data)


def version_tuple(value):
    parts = str(value).split('.')
    if not 1 <= len(parts) <= 4 or not all(p.isdigit() for p in parts):
        raise ValueError('Invalid app version ' + repr(value))
    return tuple(int(p) for p in parts)


def website_release(fetch=None, current=None, now=None):
    """The website's app version, compared with this app (2.43.0). Installs are manual and an older collector rejects
    a newer guidance packet, so the app says when it is behind. A notice only: nothing is downloaded or installed."""
    current = current or VERSION
    stamp = iso(now or now_utc())
    try:
        raw, _, _ = (fetch or http_get)(PUBLIC_SITE + 'manifest.json', timeout=15, retries=0)
        version = json.loads(raw)['app']['version']
        newer = version_tuple(version) > version_tuple(current)
        return {'version': version, 'current': current, 'newer': newer, 'checked_at': stamp, 'url': PUBLIC_SITE}
    except Exception as exc:
        return {'version': None, 'current': current, 'newer': False, 'checked_at': stamp, 'url': PUBLIC_SITE,
                'error': (type(exc).__name__ + ': ' + str(exc))[:200]}


def patch_tuple(s):
    return tuple(int(n) for n in s.split('.'))


def official_article_fingerprint(blocks):
    canonical=[(t,v) for t,v in blocks if t!='image' and not re.search(r'\d+ (days?|hours?|minutes?) ago|©\s*Copyright',v,re.I)]
    return hashlib.sha256(json.dumps(canonical,ensure_ascii=False).encode()).hexdigest()


def verified_history_article(article,source):
    return bool(article.get('url')==source['url'] and article.get('version')==source['version'] and
                article.get('fetched_at') and article.get('fingerprint')==source['fingerprint'] and
                official_article_fingerprint(article['blocks'])==source['fingerprint'])


def release_year(day, month, year, anchor, weekday=None):
    """An official release date as ISO text, or None when it cannot be dated safely. A written year is used as
    written. Without one, the date is the day and month in the year (anchor's, the one before or the one after)
    that lands nearest the anchor, the article's own publication date when it has one. A written weekday must
    match that year. When no year lands within half a year of the anchor, or two years land within 60 days of
    the same distance, the year is ambiguous and the date is withheld, so the article reads "release date
    unverified" rather than a guessed year."""
    try:
        if year:
            # Muse review of PR #241: a written year skipped the weekday check. A written weekday that does not fall
            # on that date means the text is wrong somewhere, so the date is withheld rather than trusted.
            date = dt.datetime.strptime('%s %s %s' % (day, month, year), '%d %B %Y').date()
            if weekday and date.strftime('%a').lower() != weekday[:3].lower(): return None
            return date.isoformat()
        options = []
        for y in (anchor.year - 1, anchor.year, anchor.year + 1):
            try: options.append(dt.datetime.strptime('%s %s %s' % (day, month, y), '%d %B %Y').date())
            except ValueError: pass
    except ValueError:
        return None
    if weekday: options = [d for d in options if d.strftime('%a').lower() == weekday[:3].lower()]
    options = sorted(options, key=lambda d: abs((d - anchor).days))
    if not options or abs((options[0] - anchor).days) > 183: return None
    if len(options) > 1 and abs((options[1] - anchor).days) - abs((options[0] - anchor).days) < 60: return None
    return options[0].isoformat()


def official_parse(html, url):
    p = OfficialReader(); p.feed(html)
    title = next((v for t, v in p.blocks if t == 'h1'), '')
    version = re.search(r'\bv?(\d+\.\d+(?:\.\d+)?)\b', title, re.I)
    if not version: raise ValueError('Official patch article has no version heading: ' + url)
    text = '\n'.join(v for t, v in p.blocks if t != 'image')
    # Prefer explicit release wording; publication date is not a release date.
    # The article's own date (its "Nov 3, 2026" label) only anchors a day and month written without a year
    # (release_year): reading the year off the clock made the 1.18 article "upcoming" again on 1 Jan 2027.
    publication = re.search(r'>\s*(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\s+(\d{1,2}),\s*(20\d\d)\s*<',html,re.I)
    published = None
    if publication:
        try: published = dt.datetime.strptime('%s %s %s' % (publication.group(1)[:3], publication.group(2), publication.group(3)), '%b %d %Y').date()
        except ValueError: published = None
    anchor = published or now_utc().date()
    released = None
    weekday = r'(?:(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),?\s+(?:the\s+)?)?'
    def written_weekday(match, day):
        # Codex verify of PR #241 (VERIFY-4 a): "Friday the 3rd November 2026" let the lazy gap swallow the weekday,
        # so it was never checked. Any weekday written between the trigger word and the date is the date's weekday.
        names = re.findall(r'\b(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\b', text[match.start():match.start(day)], re.I)
        # A short form ("Mon 3 November", "Tues. 4 November") counts only right before the date: "Sun" and "Sat" are words.
        short = re.search(r'\b(Mon|Tues?|Wed|Thu(?:rs?)?|Fri|Sat|Sun)\b\.?,?\s+(?:the\s+)?$', text[match.start():min(match.start(2), match.start(3))], re.I)
        return short.group(1) if short else names[-1] if names else None
    # A year may follow a comma ("3rd November, 2027"); it was dropped, and the article's year taken instead.
    # "the 3rd of December" is the same date (VERIFY-7 a: it was read as no date at all).
    match = re.search(r'(?:launch(?:es|ing)?|releases?|available|live)[^\n]{0,70}?' + weekday + r'\b(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?(January|February|March|April|May|June|July|August|September|October|November|December)(?:,?\s+(20\d\d))?', text, re.I)
    if match:
        released = release_year(match.group(2), match.group(3), match.group(4), anchor, written_weekday(match, 2))
    if not released:
        # The day ends at a word boundary: "November 2026" is a month and year, never 20 November (Muse review of PR #241).
        match = re.search(r'(?:launch(?:es|ing)?|releases?|available|live)[^\n]{0,70}?' + weekday + r'\b(January|February|March|April|May|June|July|August|September|October|November|December)\s+(\d{1,2})(?:st|nd|rd|th)?\b(?:,?\s+(20\d\d))?', text, re.I)
        if match:
            released = release_year(match.group(3), match.group(2), match.group(4), anchor, written_weekday(match, 2))
    today = now_utc().date().isoformat()
    status = 'announced' if released and released > today else ('live' if released else 'release date unverified')
    # Actual hotfix labels are dated paragraphs, not the related-news card headings.
    hotfixes = []
    def hotfix_date(day,month,year):
        return release_year(day,month,year,anchor)
    hotfix_status=lambda date:'announced' if date and date>today else 'live' if date else 'release date unverified'
    for i,(tag,value) in enumerate(p.blocks):
        h = re.fullmatch(r'\s*(?:hotfix\s*)?v?(\d+\.\d+\.\d+)\s*[-–:]\s*(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?([A-Za-z]+)(?:,?\s+(20\d\d))?\s*',value,re.I)
        if h:
            date=hotfix_date(h.group(2),h.group(3),h.group(4))
            hotfixes.append({'heading':value,'version':h.group(1),'release_date':date,'status':hotfix_status(date)})
            continue
        # 1.17.1 layout: a "Hotfix v1.17.1" heading, then a paragraph holding only its date ("24th September 2026").
        h = re.fullmatch(r'\s*hotfix\s+v?(\d+\.\d+\.\d+)\s*',value,re.I) if tag.startswith('h') else None
        if h:
            following=next((v for t,v in p.blocks[i+1:] if t!='image'),'')
            d=re.fullmatch(r'\s*(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?([A-Za-z]+)(?:,?\s+(20\d\d))?\s*',following)
            date=hotfix_date(*d.groups()) if d else None
            hotfixes.append({'heading':value,'version':h.group(1),'release_date':date,'status':hotfix_status(date)})
        elif tag.startswith('h') and re.search(r'hotfix\s+v?\d+\.\d+\.\d+',value,re.I):
            hotfixes.append({'heading':value,'status':'release date unverified'})
    # Fingerprint actual article blocks; excludes nav, relative publication times and scripts.
    return {'version': version.group(1), 'release_date': released, 'status': status, 'title': title, 'url': url,
            'fetched_at': iso(now_utc()), 'fingerprint': official_article_fingerprint(p.blocks),
            'hotfixes': hotfixes, 'blocks': p.blocks}


STEAM_NEWS_URL = 'https://api.steampowered.com/ISteamNews/GetNewsForApp/v2/?appid=961200&count=40&maxlength=0&feeds=steam_community_announcements&format=json'


def official_patch_link(link):
    """Only harvested links on the official origin can become article requests."""
    url=urllib.parse.urljoin(OFFICIAL_ORIGIN,'/en-US'+link if link.startswith('/news/') else link)
    p=urllib.parse.urlsplit(url)
    if p.scheme!='https' or p.netloc!='www.predecessorgame.com' or not p.path.startswith('/en-US/news/patch-notes/') or p.query or p.fragment:
        return None
    m=re.search(r'(?:^|[_/-])v?(\d+)[._-](\d+)(?:[._-](\d+))?(?!\d)',p.path.rsplit('/',1)[-1],re.I)
    if not m:return None
    return '.'.join(v for v in m.groups() if v is not None),url


def parse_publisher_news(data,when):
    news=data.get('appnews',{})
    rows=news.get('newsitems')
    if type(news.get('appid'))is not int or news['appid']!=961200 or not isinstance(rows,list) or not 1<=len(rows)<=40:
        raise ValueError('Steam publisher feed: missing or mismatched game/news list')
    entries=[];seen=set()
    for row in rows:
        if row.get('appid')!=961200 or row.get('feedname')!='steam_community_announcements':
            raise ValueError('Steam publisher feed: wrong app or non-publisher feed')
        if not isinstance(row.get('title'),str) or not row['title'].strip() or not isinstance(row.get('contents'),str) or not row['contents'].strip():
            raise ValueError('Steam publisher feed: title or full contents missing')
        if type(row.get('date'))is not int or row['date']<0 or not str(row.get('gid','')).isdigit():
            raise ValueError('Steam publisher feed: invalid date or announcement id')
        if row['gid'] in seen:raise ValueError('Steam publisher feed: duplicate announcement id')
        seen.add(row['gid'])
        source=urllib.parse.urlsplit(row.get('url',''))
        if source.scheme!='https' or source.netloc not in ('steamcommunity.com','store.steampowered.com','steamstore-a.akamaihd.net') or source.username:
            raise ValueError('Steam publisher feed: unsupported announcement URL')
        title=row['title'];match=re.search(r'\b(?:hotfix|patch|update)(?:\s+notes)?\s*:?\s*v?(\d+\.\d+(?:\.\d+)?)\b',title,re.I)
        if not match:continue
        version=match.group(1);links=[]
        for raw in re.findall(r'\[url=([^\]]+)\]',row['contents'],re.I):
            found=official_patch_link(htmllib.unescape(raw.strip().strip('"\'')))
            if found:
                if found[0]!=version:raise ValueError('Steam publisher title and linked patch disagree: '+title)
                if found[1] not in links:links.append(found[1])
        text=htmllib.unescape(re.sub(r'\[(?:/?(?:p|h[1-6]|quote|list|\*))[^\]]*\]','\n',row['contents'],flags=re.I))
        text=re.sub(r'\[[^\]]*\]','',text);text=re.sub(r'\n{3,}','\n\n',text).strip()
        published=dt.datetime.fromtimestamp(row['date'],dt.timezone.utc)
        # 29 Oct 2026: "Update 1.18 Frostbite - First Look Dev Stream" was read as a released 1.18 and stopped every
        # collection. A stream, first look, trailer or roadmap names an update without releasing it.
        announced=published>now_utc() or bool(re.search(r'\b(preview|upcoming|tomorrow|next week|coming soon|first look|sneak peek|teaser|trailer|reveal(?:ed)?|roadmap|(?:dev|live) ?stream|showcase)\b',title,re.I))
        entries.append({'id':row['gid'],'title':title,'version':version,'url':row['url'],
            'published_at':published.isoformat(),'status':'announced' if announced else 'published',
            'text':text,'official_links':links,'source_contents':row['contents'],
            'fingerprint':hashlib.sha256((title+'\n'+row['contents']).encode()).hexdigest()})
    if not entries:raise ValueError('Steam publisher feed: no versioned update announcements found')
    entries.sort(key=lambda r:r['published_at'],reverse=True)
    return {'status':'ok','source':'Predecessor publisher announcements on Steam','url':STEAM_NEWS_URL,
        'fetched_at':when,'feed':'steam_community_announcements','appid':961200,'entries':entries,
        'note':'Publisher announcements supply harvested official links and a hotfix cross-check. Publication alone does not prove that a patch is live. Full official articles still establish the release date and mechanics.'}


def fetch_publisher_news():
    try:
        raw,_,seconds=http_get(STEAM_NEWS_URL)
        feed=parse_publisher_news(strict_json(raw),iso(now_utc()));feed['seconds']=seconds
        return feed
    except Exception as e:
        return {'status':'failed','source':'Steam publisher announcements','url':STEAM_NEWS_URL,
                'fetched_at':iso(now_utc()),'error':str(e),'entries':[]}


def previously_verified_patch():
    """A stale index must not silently move a known live game backwards."""
    versions=[]
    for path in [DATA_DIR/'latest_bundle.json',*DATA_DIR.glob('last_successful_*.json')]:
        try:
            o=load_bundle(path).get('official',{});live=o.get('live',{})
            if o.get('status')=='verified' and live.get('status')=='live' and re.fullmatch(r'\d+\.\d+(?:\.\d+)?',live.get('version','')) and official_article_fingerprint(live['blocks'])==live['fingerprint']:
                versions.append(live['version'])
        except (OSError,ValueError,KeyError,TypeError):pass
    return max(versions,key=patch_tuple) if versions else None


def previous_official_article(url,version):
    """The last verified copy of an older official article, kept with its original fetch date (2.54.1). Only the
    article being compared with the current patch may be kept: the current patch itself is always fetched live."""
    found=[]
    paths=[DATA_DIR/'latest_bundle.json',*(p for name in ('last_successful_','last_primary_','last_available_') for p in DATA_DIR.glob(name+'*.json'))]
    for path in paths:
        try:
            for a in load_bundle(path).get('official',{}).get('articles',[]):
                if (a.get('url')==url and a.get('version')==version and a.get('status')=='live' and a.get('fetched_at')
                        and official_article_fingerprint(a['blocks'])==a.get('fingerprint')):
                    found.append(a)
        except (OSError,ValueError,KeyError,TypeError,AttributeError):pass
    if not found:return None
    return copy.deepcopy(max(found,key=lambda a:a['fetched_at']))


def fetch_official(force_history=False):
    publisher=fetch_publisher_news();index_record={'url':OFFICIAL_INDEX,'fetched_at':iso(now_utc())}
    candidates={}
    try:
        index,_,seconds=http_get(OFFICIAL_INDEX)
        p=OfficialReader();p.feed(index)
        for link in p.links:
            found=official_patch_link(link)
            if found:candidates[found[0]]=found[1]
        if not candidates:raise ValueError('Official patch index: no patch links parsed')
        index_record.update(status='ok',seconds=seconds)
    except SourceBlocked:
        # No further request to an official site that explicitly blocks/rate-limits us.
        raise
    except Exception as e:index_record.update(status='failed',error=str(e))
    index_versions=set(candidates)
    index_record['versions']=sorted(index_versions,key=patch_tuple,reverse=True)
    for entry in publisher['entries']:
        for url in entry['official_links']:candidates[entry['version']]=url
    if not candidates:
        raise ValueError('Official patch discovery failed: '+index_record.get('error','no index links')+'; Steam: '+publisher.get('error','no linked official articles'))
    articles = []
    # Keep announcements separate while checking the current and preceding article.
    kept=[];missing_comparison=None
    for v in sorted(candidates, key=patch_tuple, reverse=True)[:4]:
        time.sleep(1)
        current=next((a for a in articles if a['status']=='live'),None)
        try:
            raw, _, _ = http_get(candidates[v], retries=1)
            a=official_parse(raw,candidates[v])
        except SourceBlocked:raise
        except Exception as e:
            # 12 Oct 2026: one HTTP 404 on the older 1.16.4 article failed the whole check after 1.17 was confirmed
            # live. An older article is only the comparison, so its last verified copy is kept, dated as fetched.
            older=bool(current and patch_tuple(v)<patch_tuple(current['version']))
            a=previous_official_article(candidates[v],v) if older else None
            if a is None:
                if not older:raise
                # Current release evidence is independent. Do not substitute a still
                # older article, invent history, or relax the current-article checks.
                missing_comparison={'status':'unavailable','version':v,'url':candidates[v],
                    'reason':'Older article could not be read and no verified saved copy is available.'}
                break
            a['kept_from_previous']=True;a['retrieval_error']=str(e)[:300]
            kept.append({'version':v,'url':candidates[v],'fetched_at':a['fetched_at'],'error':a['retrieval_error']})
        if a['version']!=v:raise ValueError('Official article version disagrees with its harvested link: '+candidates[v])
        a['discovered_from']='Website index' if v in index_versions else 'Steam publisher announcement'
        articles.append(a)
        current=next((a for a in articles if a['status']=='live'),None)
        if current and any(patch_tuple(a['version'])<patch_tuple(current['version']) and a['status']!='announced' for a in articles):break
    live = next((a for a in articles if a['status'] == 'live'), None)
    if live is None: raise ValueError('Official patches found, but no released patch could be confirmed; inspect release wording')
    previous=previously_verified_patch()
    if previous and patch_tuple(live['version'])<patch_tuple(previous):
        # 16 Dec 2026 09:03 UTC: the official index failed in the cloud and Steam links only reach 1.18, so this read as a
        # regression with no hint why. Name an index failure when there was one; the refusal itself is unchanged.
        why=(' The official patch index could not be read ('+str(index_record.get('error'))[:200]+'), so only Steam-linked articles were checked.'
             if index_record.get('status')!='ok' else '')
        raise ValueError('Official discovery regressed from previously verified '+previous+' to '+live['version']+'. A stale index or unverified rollback must be resolved before claiming a current patch.'+why)
    announced={a['version'] for a in articles if a['status']=='announced'}
    # A hotfix published inside the live official article, on the same patch line and with a release date that has
    # passed, is the official full notes for the publisher's announcement of that hotfix (1.17.1 in the 1.17 article).
    embedded={h['version'] for h in live.get('hotfixes',[]) if h.get('status')=='live' and str(h.get('version','')).startswith(live['version']+'.')}
    unresolved=[r for r in publisher['entries'] if patch_tuple(r['version'])>patch_tuple(live['version']) and r['status']!='announced' and r['version'] not in announced and r['version'] not in embedded]
    if unresolved:raise ValueError('Publisher reports a newer update whose live release/full notes are not verified: '+', '.join(r['title'] for r in unresolved))
    # Reviewed definitions depend on older launch/rework notes too. Keep these checks
    # separate from the current patch status; a failed dependency cannot become a current definition.
    packet_path=guidance_packet_path()
    packet=json.loads(packet_path.read_text(encoding='utf8')) if packet_path.exists() else {}
    if packet: validate_guidance_packet(packet,None)
    history={'articles':[],'errors':[],'cached_articles':0,
             'note':'Historical review sources keep their original verification dates. Opening checks the current patch and hotfix article live; Refresh Data also rechecks these older sources.'}
    already={a['url']:a for a in articles}
    for source in packet.get('definition_history_sources', []):
        url=source['url']
        if not url.startswith(OFFICIAL_ORIGIN+'/en-US/news/patch-notes/'): raise ValueError('Definition history requires official patch links')
        try:
            cache_path=DATA_DIR/'official_history'/(source['fingerprint']+'.json')
            saved=None
            if not force_history:
                try:
                    candidate=strict_json(cache_path.read_text(encoding='utf8'))
                    if verified_history_article(candidate,source):saved=candidate
                except (OSError,ValueError,KeyError,TypeError):pass
            if url in already: a=already[url]
            elif saved:
                a=saved;a['cache_hit']=True;history['cached_articles']+=1
            else:
                time.sleep(1);raw,_,_=http_get(url,retries=1);a=official_parse(raw,url);already[url]=a
                if verified_history_article(a,source):atomic_write(cache_path,json.dumps(a,ensure_ascii=False))
            history['articles'].append(a)
        except Exception as e:
            history['errors'].append({'source':'Official definition history: '+source['version'],'severity':'error','detail':str(e),'url':url})
            if isinstance(e,SourceBlocked): break
    history['status']='failed' if history['errors'] else 'verified'
    preceding=next((a for a in articles if a['status']=='live' and patch_tuple(a['version'])<patch_tuple(live['version'])),None)
    comparison=missing_comparison or ({'status':'available','version':preceding['version'],'url':preceding['url'],
                                      'fetched_at':preceding['fetched_at']} if preceding else {'status':'not-requested'})
    return {'status': 'verified', 'live': live, 'articles': articles, 'comparison':comparison, 'index_url': OFFICIAL_INDEX,
            'index_check':index_record,'publisher_news':publisher,
            'verification_path':'Steam publisher links and full official articles' if any(a['discovered_from']=='Steam publisher announcement' for a in articles) else 'Official index and full articles',
            'checked_at': iso(now_utc()), 'definition_history':history,'kept_articles':kept,
            'fingerprint': hashlib.sha256(''.join(a['fingerprint'] for a in articles).encode()).hexdigest()}


def attach_official_changes(bundle, official):
    """Extract factual change bullets, retain unknown mappings visibly; never infer new game values."""
    known = {}
    for slug, h in bundle.get('heroes', {}).items(): known[norm_key(h['display_name'])] = ('hero', slug, h['display_name'])
    for k, item in bundle.get('items', {}).items(): known[norm_key(item.get('name') or k)] = ('item', k, item.get('name') or k)
    for k, perk in bundle.get('perks', {}).items(): known[norm_key(perk.get('display_name') or k)] = ('perk', k, perk.get('display_name') or k)
    changes = []
    for article in official.get('articles', []):
        if article.get('status') != 'live': continue
        section, entity, field, sub = '', None, '', ''
        for tag, text in article.get('blocks', []):
            if tag == 'h2': section, entity, field, sub = text, None, '', ''
            if tag == 'h3':
                # Leaving an eternal subsection: its last entry must not carry into the next h3 ("Towers:", for example).
                if 'eternal' in sub.lower() and 'eternal' not in text.lower(): entity = None
                sub = text
            # 4 Nov 2026: 1.18 nests "Eternals:" as an h3 under "Gameplay Balance"; its h4 entries name eternals and blessings.
            eternal = 'eternal' in section.lower() or 'eternal' in sub.lower()
            if tag == 'image':
                fn = text.split('/')[-1].lower()
                if 'web_banner_' in fn:
                    token = norm_key(re.sub(r'_[a-f0-9]{8,}.*', '', fn).replace('web_banner_', '').replace('items_', ''))
                    aliases = {'grim':'grim-exe', 'neon':'n3on'}
                    entity = known.get(token)
                    if not entity:
                        matches = [(k,v) for k,v in known.items() if token.startswith(k) or (aliases.get(token) == v[1])]
                        entity = max(matches, key=lambda kv:len(kv[0]))[1] if matches else None
                    field = ''
            if tag in ('h3','h4'):
                field = text.rstrip(':')
                if eternal: entity = known.get(norm_key(field))
                elif '[Augment]' in field: entity_field = known.get(norm_key(field.split('[')[0])); field = text.rstrip(':')
            if tag == 'p' and field == 'Major Blessing' and eternal:
                # Explicit article naming, not image-based inference. Unknown future names stay unmapped.
                for eternal in ('Weald', 'Knell', 'Satariel'):
                    if re.search(re.escape(eternal) + r'[’\']s (?:Major|ability)', text):
                        entity = known.get(norm_key(eternal))
            if tag not in ('p', 'blockquote') or '-' not in text: continue
            # Game balance bullets use a leading hyphen; prose is retained only in the source article.
            pieces = re.split(r'(?:^|(?<=[.!?:\n]))\s*-\s+|\n\s*-\s*', text)
            for change in pieces[1:]:
                change = change.strip()
                if not change: continue
                if not any(w in section.lower() for w in ('balance','system','hotfix')): continue
                dest = entity
                if '[Augment]' in field: dest = known.get(norm_key(field.split('[')[0])) or entity
                if eternal and not dest:
                    dest = known.get(norm_key(field))
                changes.append({'patch': article['version'], 'kind': dest[0] if dest else 'unmapped', 'key': dest[1] if dest else None,
                                'name': dest[2] if dest else field or section, 'field': field, 'change': change,
                                'source': article['url'], 'fetched_at': article['fetched_at']})
    bundle['official_changes'] = changes
    bundle['official_hotfix_changes'] = []
    for article in official.get('articles', []):
        versions={h.get('version'):h for h in article.get('hotfixes', []) if h.get('status')=='live'}
        active=None; parent=None; field=''
        for tag,text in article.get('blocks', []):
            match=re.match(r'^v?(\d+\.\d+\.\d+)\s*[-–:]',text,re.I) or (re.fullmatch(r'\s*hotfix\s+v?(\d+\.\d+\.\d+)\s*',text,re.I) if tag.startswith('h') else None)
            if match: active=match.group(1) if match.group(1) in versions else None;parent=None;field='';continue
            if tag=='h2' and text.strip().lower()!='hotfixes': active=None
            if not active: continue
            if tag=='h4': parent=known.get(norm_key(text.rstrip(':')));field=''
            if tag!='blockquote': continue
            for line in text.splitlines():
                line=line.strip()
                if not line: continue
                if not line.startswith('-'):
                    field=line.rstrip(':');continue
                dest=known.get(norm_key(field.split('[')[0])) if '[Augment]' in field else parent
                bundle['official_hotfix_changes'].append({'patch':active,'kind':dest[0] if dest else 'unmapped','key':dest[1] if dest else None,
                    'name':dest[2] if dest else 'Hotfix '+active,'field':field,'change':line[1:].strip(),'source':article['url'],
                    'fetched_at':article['fetched_at'],'historical':True,'note':'Earlier hotfix; a later balance patch can supersede this change.'})
    return changes


def correction_scope_error(rule):
    """Presentation-only patch evidence cannot authorize a gameplay-field edit.

    This catches a known review failure, not every possible semantic mismatch.
    Mixed gameplay/presentation notes still require a field-by-field review.
    """
    changes=rule.get('changes',[])
    if rule.get('before')!=rule.get('after') and changes and all(
            isinstance(c,str) and re.search(r'\b(?:VFX|SFX)\b',c) for c in changes):
        return 'conflict: presentation-only evidence cannot change a gameplay field'
    return None


def apply_correction(root, rule):
    """Exact field preconditions. Original value retained, including on conflict."""
    obj = root
    result = {k: rule[k] for k in ('id','patch','source','path','before','after')}
    result['changes'] = rule.get('changes', [])
    result['supporting_sources'] = copy.deepcopy(rule.get('supporting_sources', []))
    try:
        for key in rule['path'][:-1]: obj = obj[key]
        key = rule['path'][-1]; current = obj[key]
        result['original'] = copy.deepcopy(current)
        scope_error=correction_scope_error(rule)
        if scope_error: result['status']=scope_error
        elif current == rule['after']: result['status'] = 'source already updated'
        elif current == rule['before']:
            obj[key] = copy.deepcopy(rule['after']); result['status'] = 'official correction applied'
        else: result['status'] = 'conflict: unexpected source value'
    except (KeyError, IndexError, TypeError): result['status'] = 'conflict: field unavailable'
    return result


ITEM_STAT_KEYS = {'physical_power':'Physical power','magical_power':'Magical power','physical_armor':'Physical armor',
    'magical_armor':'Magical armor','attack_speed':'Attack speed','critical_chance':'Critical chance','ability_haste':'Ability haste',
    'max_health':'Health','max_mana':'Mana','heal_shield_power':'Heal and shield power','heal_and_shield_power':'Heal and shield power',
    'tenacity':'Tenacity','physical_penetration':'Physical penetration','magical_penetration':'Magical penetration'}

def normalize_item_catalog(bundle):
    """Keep raw values, normalize keys before official corrections, retain upgrade metadata."""
    catalog={norm_key(v.get('display_name','')):v for v in bundle.get('omeda_items',{}).values()}
    for key,it in bundle.get('items',{}).items():
        raw=it.setdefault('source_stats',copy.deepcopy(it.get('stats',{})))
        stats=it.setdefault('stats',{})
        for snake,title in ITEM_STAT_KEYS.items():
            if title not in stats and snake in stats:
                value=stats[snake]
                if type(value) in (int,float):stats[title]=str(float(value))
                elif isinstance(value,str):stats[title]=value
            if title in stats:stats.pop(snake,None)
        meta=catalog.get(norm_key(it.get('name') or key),{})
        # 18 Dec 2026: an item omeda.city's frozen catalogue lacks (added since 1.17) takes its slot type and rarity from
        # the Statz item collection; omeda.city still supplies build paths where it has the item.
        statz=it.get('statz_meta') if not meta else None
        it['item_meta']={k:(meta or statz or {}).get(k) for k in ('slot_type','rarity','build_paths','requirements')}
        it['completed_item']=bool((meta or statz or {}).get('slot_type')=='Passive' and (meta or statz or {}).get('rarity')=='Epic')
        it['metadata_source']='https://omeda.city/items.json' if meta else (STATZ_ITEMS_URL if statz else None)
        if 'Tenacity' in stats and not it.get('verified_stat_units',{}).get('Tenacity'):
            it['stat_notes']={'Tenacity': 'Unverified feed value/unit. Official 1.14 changed Tenacity to a rating; these feeds still disagree with that presentation. Kept as raw source data and excluded from automatic item selection.'}
            it['stat_note_source']='https://www.predecessorgame.com/en-US/news/patch-notes/Patch_notes_1.14'

def parse_community_builds(rows,bundle,patch,url,fetched_at):
    if not isinstance(rows,list) or not rows:raise ValueError('Community builds: zero rows or invalid JSON')
    heroes={h.get('omeda',{}).get('id'):slug for slug,h in bundle.get('heroes',{}).items() if h.get('omeda')}
    items={str(k):v for k,v in bundle.get('omeda_items',{}).items()}
    builds=[];issues=[]
    # 2.42.0: Omeda labels builds with the hotfix version (v1.17.1). A hotfix the verified official article dates as live
    # belongs to the live patch line; announced or other versions still do not count.
    current={patch,*live_hotfix_versions(bundle.get('official'))}
    for row in rows:
        try:
            if not isinstance(row,dict):raise ValueError('Invalid build record')
            version=str(row.get('game_version',{}).get('name','')).lstrip('vV')
            if version not in current:continue
            slug=heroes.get(row.get('hero_id'));role=omeda_role_normalize(row.get('role'))
            if not slug or not role:raise ValueError('Skipped community build '+str(row.get('id'))+': its hero or role is not on the joined hero list yet')
            names=[]
            for pos in range(1,7):
                item=items.get(str(row.get('item%d_id'%pos)))
                if not item or not item.get('display_name'):raise ValueError('Unjoined item in build '+str(row.get('id')))
                names.append(item['display_name'])
            link=re.search(r'https://pred\.gg/guides/[A-Za-z0-9_-]+',row.get('description',''))
            builds.append({'id':row['id'],'slug':slug,'role':role,'title':str(row.get('title','Untitled')),'author':str(row.get('author','Unknown')),
                'patch':version,'updated_at':row.get('updated_at'),'fetched_at':fetched_at,'items':names,
                'crest':items.get(str(row.get('crest_id')),{}).get('display_name'),
                'url':link.group(0) if link else 'https://omeda.city/builds/'+str(row['id']),
                'source_url':url,'note':'Community-authored alternative; its patch label and popularity are not proof of optimality. No match win rate is supplied.'})
        except (ValueError,KeyError,TypeError) as exc:issues.append(str(exc))
    return builds,issues

def previous_community_builds(bundle,previous):
    """The previous collection's community guides that still fit this one (2.53.3): same verified live patch line, a
    hero and role still on the roster, each with its original fetch date. None when there is nothing to keep."""
    try:
        source=(previous or {}).get('sources',{}).get('community_builds') or {}
        if source.get('status') not in ('ok','partial','retained') or not source.get('fetched_at'):return None
        if (previous.get('official') or {}).get('live',{}).get('version')!=bundle['official']['live']['version']:return None
        current={bundle['official']['live']['version'],*live_hotfix_versions(bundle.get('official'))}
        rows=[copy.deepcopy(b) for b in previous.get('community_builds') or []
              if b.get('patch') in current and b.get('fetched_at') and b.get('role') in ((bundle['heroes'].get(b.get('slug')) or {}).get('roles_order') or [])]
        return (rows,source) if rows else None
    except (AttributeError,KeyError,TypeError):
        return None


def attach_community_builds(bundle,previous=None):
    url=OMEDA_BASE+'/builds.json?filter%5Bcurrent_version%5D=1&filter%5Border%5D=popular'
    stamp=iso(now_utc());patch=bundle.get('official',{}).get('live',{}).get('version')
    bundle['community_builds']=[]
    try:
        if bundle.get('official',{}).get('status')!='verified':raise ValueError('Current game patch unverified; community patch matching withheld')
        # 2.53.3: one HTTP 500 from omeda.city on 11 Oct 2026 emptied this section in every rank; retry 5xx and network errors.
        raw,_,secs=http_get(url,timeout=OMEDA_TIMEOUT,retries=2)
        builds,issues=parse_community_builds(strict_json(raw),bundle,patch,url,stamp)
        bundle['community_builds']=builds
        bundle['sources']['community_builds']={'url':url,'fetched_at':stamp,'secs':secs,'status':'partial' if issues else 'ok','count':len(builds),'scope':'First popular page of Pred.gg community guides, as relayed by omeda.city (Pred.gg\'s former site, not a separate source); current official patch labels, no statistical samples or exhaustive coverage.'}
        for issue in issues:bundle['errors'].append({'source':'Community guides (Pred.gg, via omeda.city)','severity':'warning','detail':issue})
        if not builds:bundle['errors'].append({'source':'Community guides (Pred.gg, via omeda.city)','severity':'warning','detail':'No usable builds labelled for the verified current patch; community alternatives are unavailable.'})
    except Exception as exc:
        bundle['sources']['community_builds']={'url':url,'fetched_at':stamp,'status':'failed','error':str(exc)}
        detail=str(exc)
        kept=previous_community_builds(bundle,previous) if bundle.get('official',{}).get('status')=='verified' else None
        if kept:
            # Kept guides carry their original fetch date and are never called fresh.
            rows,source=kept
            bundle['community_builds']=[dict(b,kept_from_previous=True) for b in rows]
            bundle['sources']['community_builds']=dict({k:v for k,v in source.items() if k not in ('secs','error')},
                status='retained',attempted_at=stamp,count=len(rows),error=str(exc))
            detail+='. The previous collection\'s '+str(len(rows))+' current-patch guides are kept with their original fetch date ('+str(source['fetched_at'])+').'
        bundle['errors'].append({'source':'Community guides (Pred.gg, via omeda.city)','severity':'warning','detail':detail})


import patch_support


def refresh_correction_notice(bundle, packet_ids):
    """One current "Official correction review" notice naming the packet corrections still in conflict, or none.
    Supplement receipts (patch-1.17.json) are reported by patch_support's own reconciliation notice (3 Oct 2026)."""
    bundle['errors'] = [e for e in bundle.get('errors', []) if e.get('source') != 'Official correction review']
    conflicts = [c for c in bundle.get('corrections', []) if c.get('id') in packet_ids and str(c.get('status', '')).startswith('conflict')]
    if conflicts:
        affected = sorted(set(str(c['path'][1]).replace('-', ' ').title() for c in conflicts))
        bundle['errors'].append({'source':'Official correction review','severity':'warning',
            'detail':'Correction could not be verified for '+', '.join(affected)+'. The source field is missing or differs from the reviewed precondition. See Sources & accuracy for the original value and official change; no replacement was guessed.'})


def enrich_bundle(bundle, official=None):
    bundle['official'] = official or {'status': 'unverified', 'error': 'Official patch has not been checked this session.'}
    patch_support.prepare(bundle)
    packet_path = guidance_packet_path()
    packet = json.loads(packet_path.read_text(encoding='utf-8')) if packet_path.exists() else {}
    if packet: validate_guidance_packet(packet,bundle)
    bundle['guidance'] = copy.deepcopy(packet.get('guidance', {}))
    live = bundle['official'].get('live', {})
    reviewed = packet.get('patch')
    exact_articles = packet.get('article_fingerprints', {})
    checked_articles={a['version']:a['fingerprint'] for a in bundle['official'].get('articles',[]) if a.get('status')!='announced'}
    article_changed = checked_articles != exact_articles
    current = bool(reviewed and live.get('version') == reviewed and bundle['official'].get('status') == 'verified' and not article_changed)
    bundle['guidance'].update({'patch': reviewed, 'reviewed_at': packet.get('reviewed_at'), 'status': 'reviewed for current patch' if current else 'needs review',
                                'note': 'Written guidance is editorial judgment, not a statistical ranking. A data refresh does not author new strategic advice.'})
    discovery=bundle['official'].get('index_check',{});publisher=bundle['official'].get('publisher_news',{})
    if discovery.get('status')=='failed':
        bundle.setdefault('errors',[]).append({'source':'Official patch discovery','severity':'warning',
            'detail':'The website index was unavailable ('+discovery.get('error','unknown error')+'). Publisher links from Steam located the full official articles, which were checked independently. No saved article was substituted for the current live checks.'})
    # Rebuilt on every enrichment, so a replay at publication does not repeat it.
    bundle['errors']=[e for e in bundle.get('errors',[]) if e.get('source')!='Official patch notes (older article)']
    for kept in bundle['official'].get('kept_articles') or []:
        bundle['errors'].append({'source':'Official patch notes (older article)','severity':'warning','url':kept['url'],
            'detail':'The older v'+kept['version']+' article could not be loaded ('+kept['error']+'). Its last verified copy, fetched '+kept['fetched_at']+', is kept for comparison. The current patch article was checked live.'})
    bundle['errors']=[e for e in bundle.get('errors',[]) if e.get('source')!='Official patch comparison']
    comparison=bundle['official'].get('comparison') or {}
    if comparison.get('status')=='unavailable':
        bundle['errors'].append({'source':'Official patch comparison','severity':'warning','url':comparison['url'],
            'detail':'The current patch article was checked live. The older v'+comparison['version']+
                     ' comparison is unavailable; its changes and dependent review claims are withheld.'})
    if publisher.get('status')=='failed':
        bundle.setdefault('errors',[]).append({'source':'Steam publisher announcements','severity':'warning',
            'detail':'The additional publisher hotfix check is unavailable: '+publisher.get('error','unknown error')+'. The official website remains the patch source.'})
    if publisher:
        bundle.setdefault('sources',{})['steam_publisher_announcements']={k:publisher.get(k) for k in ('status','url','fetched_at','error')}|{'secs':publisher.get('seconds')}
    attach_official_changes(bundle, bundle['official'])
    bundle['corrections'] = []
    bundle['unverified_changes'] = packet.get('unverified_changes', []) if live.get('version') == reviewed else bundle.get('official_changes', [])
    normalize_item_catalog(bundle)
    if current:
        for rule in packet.get('corrections', []): bundle['corrections'].append(apply_correction(bundle, rule))
    refresh_correction_notice(bundle, {r['id'] for r in packet.get('corrections', [])})
    apply_mechanics_resolutions(bundle,packet,current)
    bundle['mechanics_boundaries']=copy.deepcopy(packet.get('mechanics_boundaries',[])) if current else []
    bundle['loadout_catalog']=copy.deepcopy(packet.get('loadout_catalog',{})) if current else {}
    if current:
        for entry in packet.get('reviewed_catalog',[]):
            key=re.sub(r'[^a-z0-9]+','-',entry['name'].lower()).strip('-')
            if not any(norm_key(v.get('display_name') or v.get('name') or k)==norm_key(entry['name']) for k,v in bundle.get('perks',{}).items()):
                bundle['perks'][key]={'name':entry['name'],'display_name':entry['name'],'slot':entry['slot'],
                    'description':clean_text(entry['description']),'source':entry['source'],'reviewed_patch':entry['patch'],'hero':entry['hero']}
    bundle['description_reviews'] = []
    if current:
        for review in packet.get('description_reviews', []):
            try:
                value = bundle
                for key in review['path']: value = value[key]
                if all(part in str(value) for part in review.get('contains', [])):
                    bundle['description_reviews'].append(copy.deepcopy(review))
            except (KeyError, IndexError, TypeError): pass
    attach_reviewed_definitions(bundle,packet,current)
    audit_definitions(bundle)
    add_planning_roles(bundle, packet, reviewed, 'current' if current else 'needs review')
    for slug, h in bundle.get('heroes', {}).items():
        for ability in h.get('abilities', []):
            ability['text'] = clean_text(ability.get('menu_description') or ability.get('text') or ability.get('game_description'))
            ability['game_text'] = clean_text(ability.get('game_description') or ability.get('game_text'))
        h['capabilities'], h['capability_evidence'] = derive_capabilities(h)
        if h.get('omeda', {}).get('image') if h.get('omeda') else False:
            h['image_url'] = urllib.parse.urljoin(OMEDA_BASE, h['omeda']['image'])
        elif h.get('image'):
            h['image_url'] = STATZ_BASE + '/images/predecessor/hero-image-data/' + urllib.parse.quote(h['image'])
    normalize_item_catalog(bundle)
    # Resolve actual harvested URLs. Unresolved art falls back to text; never guessed filenames.
    omeda_icons = {norm_key(v.get('display_name','')):urllib.parse.urljoin(OMEDA_BASE, v['image']) for v in bundle.get('omeda_items', {}).values() if v.get('image')}
    for kind, directory in [('items','item-images'), ('perks','perk-images')]:
        for key, value in bundle.get(kind, {}).items():
            name = value.get('display_name') or value.get('name') or key
            fn = bundle.get('image_index', {}).get(kind, {}).get(norm_key(name))
            value['image_url'] = (STATZ_BASE + '/images/predecessor/' + directory + '/' + urllib.parse.quote(fn)) if fn else (omeda_icons.get(norm_key(name)) if kind=='items' else None)
    patch_support.apply(bundle, packet, validate_guidance_packet, clean_text, derive_capabilities)
    bundle['guidance_fingerprint']=guidance_fingerprint()
    return bundle


def add_planning_roles(bundle, packet, version, state):
    """Make every reviewed plan's role selectable. A role the source does not offer is labelled as a planning role
    with no statistical sample; offered roles, their samples and their order are left untouched."""
    builds = packet.get('guidance', {}).get('builds', [])
    for slug, h in bundle.get('heroes', {}).items():
        reviewed_roles = packet.get('planning_roles', {}).get(slug, []) + [plan['role'] for plan in builds if plan['slug'] == slug]
        for r in reviewed_roles:
            if r in ROLES and r not in h.get('roles_order', []):
                plan = next((p for p in builds if p['slug']==slug and p['role']==r), {})
                h.setdefault('roles_order', []).append(r)
                label = 'Experimental editorial planning role' if plan.get('experimental_role') else 'Reviewed planning role'
                h.setdefault('role_evidence', {})[r] = '%s (%s); %s' % (label, version, state)
                h.setdefault('roles', {}).setdefault(r, {'status':'unavailable','error':label+'; no Statz role sample in this bracket.'})


def attach_reviewed_definitions(bundle,packet,current):
    """Official editorial descriptions supplement the source catalog; never alter it or its statistics."""
    history=bundle['official'].get('definition_history',{})
    known={a['url']:a for a in history.get('articles',[])+bundle['official'].get('articles',[])}
    referenced_versions={source['patch'] for rule in packet.get('reviewed_definitions',[]) for source in rule['sources']}
    dependencies=[s for s in packet.get('definition_history_sources',[]) if s['version'] in referenced_versions]
    expected={s['version']:s['fingerprint'] for s in dependencies}|packet.get('article_fingerprints',{})
    referenced=[source for rule in packet.get('reviewed_definitions',[]) for source in rule['sources']]
    history_valid=all(known.get(s['url'],{}).get('fingerprint')==s['fingerprint'] for s in dependencies) and all(
        known.get(s['url'],{}).get('version')==s['patch'] and known.get(s['url'],{}).get('fingerprint')==expected.get(s['patch']) for s in referenced)
    active=bool(current and history_valid and not history.get('errors'))
    bundle['reviewed_definitions']={}
    catalog={norm_key(v.get('display_name') or v.get('name') or k):v for k,v in bundle.get('perks',{}).items()}
    for rule in packet.get('reviewed_definitions',[]):
        entry=copy.deepcopy(rule);source=catalog.get(norm_key(rule['name']));pre=rule['source_precondition']
        entry['source_value']=copy.deepcopy(source)
        if not active:entry['status']='needs review: patch or supporting sources are unverified'
        elif pre['state']=='missing' and source is None:entry['status']='official reviewed definition'
        elif source and any(source.get('slot')==variant['slot'] and source.get('description')==variant['description']
                            for variant in ([pre] if pre['state']=='exact' else [])+rule.get('source_alternatives',[])):
            entry['status']='official reviewed definition'
        elif source and source.get('slot')==rule['slot'] and clean_text(source.get('description'))==rule['description']:
            entry['status']='source already matches reviewed definition'
        else:entry['status']='conflict: source definition changed since review'
        entry['active']=entry['status'] in ('official reviewed definition','source already matches reviewed definition')
        entry['quality']='partial' if entry.get('uncertainties') else 'reviewed'
        bundle['reviewed_definitions'][rule['key']]=entry
    conflicts=[e for e in bundle['reviewed_definitions'].values() if e['status'].startswith('conflict')]
    partial=[e for e in bundle['reviewed_definitions'].values() if e['active'] and e['quality']=='partial']
    bundle['definition_review']={'status':'reviewed for current patch' if active else 'needs review',
        'patch':packet.get('patch'),'reviewed_at':packet.get('reviewed_at'),'scope':packet.get('definition_review_scope'),
        'active_count':sum(e['active'] for e in bundle['reviewed_definitions'].values()),'conflicts':len(conflicts),
        'partial_count':len(partial),'unresolved_fields':sum(len(e['uncertainties']) for e in partial)}
    bundle.setdefault('errors',[]).extend(copy.deepcopy(history.get('errors',[])))
    if current and dependencies and not history_valid and not history.get('errors'):
        bundle['errors'].append({'source':'Official definition review','severity':'warning','detail':'Supporting historical patch text is missing or changed. Supplementary definitions need review; no replacement is presented as current.'})
    if conflicts:bundle['errors'].append({'source':'Official definition review','severity':'warning','detail':'Source definitions changed for '+', '.join(e['name'] for e in conflicts)+'. Inspect both versions before treating them as reconciled.'})
    if partial:bundle['errors'].append({'source':'Official definition review','severity':'warning','detail':'Partly verified descriptions: '+', '.join(e['name'] for e in partial)+'. Conflicting fields remain explicitly unverified; inspect the blessing details.'})


def audit_definitions(bundle):
    """Referenced build definitions must exist and use the expected source slot."""
    catalog = {norm_key(v.get('display_name') or k):(k,v) for k,v in bundle.get('perks', {}).items()}
    issues = {}
    def check(name, slot, slug, role, url):
        if not name: return
        found = catalog.get(norm_key(name))
        problem = 'missing definition' if not found else ('incompatible slot' if found[1].get('slot') != slot else None)
        if not problem: return
        identity = (name,slot,problem)
        issue = issues.setdefault(identity, {'kind':'perk','key':found[0] if found else None,'name':name,'status':problem,
            'expected_slot':slot,'source_slot':found[1].get('slot') if found else None,'references':[]})
        ref={'hero':slug,'role':role,'source':url}
        if ref not in issue['references']: issue['references'].append(ref)
    for slug,h in bundle.get('heroes', {}).items():
        for role,stats in h.get('roles', {}).items():
            for build in stats.get('builds', []):
                check(build.get('perk'),'HERO_SPECIFIC_1',slug,role,stats.get('url'))
                check(build.get('eternal'),'ETERNAL_1',slug,role,stats.get('url'))
                for field,slot in [('common_perks_1','BLESSING_MINOR_1'),('common_perks_2','BLESSING_MINOR_2')]:
                    for perk in build.get(field, []): check(perk.get('name'),slot,slug,role,stats.get('url'))
    reviewed={norm_key(e['name']):e for e in bundle.get('reviewed_definitions',{}).values()}
    for issue in issues.values():
        entry=reviewed.get(norm_key(issue['name']),{})
        issue['reviewed_available']=bool(entry.get('active') and entry.get('slot')==issue['expected_slot'])
        issue['reviewed_complete']=bool(issue['reviewed_available'] and entry.get('quality')!='partial')
    bundle['definition_issues'] = list(issues.values())
    if issues:
        names = sorted(set(i['name'] for i in issues.values()))
        covered=sum(i['reviewed_available'] for i in issues.values())
        complete=sum(i['reviewed_complete'] for i in issues.values())
        bundle.setdefault('errors', []).append({'source':'Statz build definitions','severity':'info' if complete==len(issues) else 'warning',
            'detail':'Missing or incompatible Statz descriptions: '+', '.join(names)+'. '+str(complete)+' reviewed descriptions, '+str(covered-complete)+' partly verified descriptions, and '+str(len(issues)-covered)+' unavailable. Build samples remain unchanged. Inspect Sources & accuracy or the perk details.'})


def enemy_control_clauses(raw):
    """Keep effect clauses, excluding immunity, self effects, and ally-only repositioning."""
    result=[]
    for clause in sentences(clean_text(raw)):
        # Immunity or a self-slow can coexist with an enemy effect in the same
        # sentence. Remove only that local phrase, not the real enemy effect.
        clause=re.sub(r"\b(?:cannot|can't)\s+be\s+\w+",'',clause,flags=re.I)
        clause=re.sub(r'\bimmun\w*\s+to\s+[^,.;]+','',clause,flags=re.I)
        clause=re.sub(r'\bslow\w*\s+(?:him|her|it|your)self(?:\s+by\s+[\d./% ]+)?','',clause,flags=re.I)
        clause=re.sub(r'\b(?:pull\w*|push\w*|knock\w*)\s+(?:him|her|it|your)self[^,;\n]*','',clause,flags=re.I)
        if re.search(r'\b(?:nether|separate)\s+realm\b',clause,re.I):continue
        if ALLY_RX.search(clause) and not re.search(r'\b(enem\w*|opponent\w*)\b',clause,re.I): continue
        result.append(clause.lower())
    return '\n'.join(result)


def movement_evidence(raw):
    """Identify movement performed by the hero, not a cooldown reference or moving summon."""
    clauses=sentences(clean_text(raw))
    movement=[]
    for i,clause in enumerate(clauses):
        if re.search(r'\b(?:nether|separate)\s+realm\b',clause,re.I):continue
        if not re.search(r'\b(?:dash\w*|leap\w*|blink\w*|teleport\w*|lung\w*|rush\w* forwards?|charg\w* forwards?|pull\w* (?:him|her|it|your)self)\b',clause,re.I):continue
        if re.search(r'blink[- ]prox|blink cooldown|cooldown.{0,40}blink|dash range|cannot.{0,20}(?:dash|leap|blink)',clause,re.I):continue
        if re.search(r'\b(?:hair|clone|replica|missile|projectile|orb)\b.{0,25}\b(?:leap\w*|dash\w*|teleport\w*)\b',clause,re.I):continue
        following=clauses[i+1] if i+1<len(clauses) else ''
        if re.match(r'(?:she|he|you|enemies hit|each hit|if the target)\b',following,re.I):clause+=' '+following
        movement.append(clause)
    return movement


def allied_effect_clauses(raw):
    """A self buff elsewhere in an ability must not become an allied buff."""
    return [c for c in sentences(clean_text(raw)) if ALLY_RX.search(c)]


def restoration_evidence(raw):
    """Read restoration actions and recipients. Health/damage scaling is not healing.

    Ability compatibility with purchased lifesteal does not grant lifesteal.
    Eternal-category branches remain conditional when the loadout is unknown.
    """
    clauses=sentences(clean_text(raw));out={'healing':[],'ally_healing':[],
        'conditional_healing':[],'conditional_ally_healing':[],'lifesteal_compatible':[]}
    category=None
    for index,clause in enumerate(clauses):
        text=clause.lower()
        match=re.match(r'(harbingers|primarchs|dreadnoughts|sovereigns|divines|anomalies):',text)
        if match:category=match.group(1)
        compatible=bool(re.search(r'\b(?:benefit\w* from|appl\w*|can trigger)\s+(?:\w+\s+){0,2}lifesteal\b',text))
        if compatible:out['lifesteal_compatible'].append(clause)
        direct=bool(re.search(r'\bheal(?:s|ed)?\b|\bhealing\s+(?:for|himself|herself|itself|yourself)\b|\bhealing\s+(?!(?:is|received|done|power)\b)(?:\w+\s+){1,3}for\b|\brestor(?:e[sd]?|ing)\b.{0,160}\bhealth\b|\bregenerat(?:e[sd]?|ing)\b.{0,100}\bhealth\b',text))
        regen=bool(re.search(r'\b(?:gain\w*|grant\w*|provid\w*)\b.{0,200}\b(?:health regeneration|omnivamp|lifesteal)\b|\+\s*\d[^.\n]{0,40}\b(?:omnivamp|lifesteal)\b',text))
        shared=bool(re.search(r'\breceiv(?:e|es|ing)\b.{0,35}\b(?:same |this )?healing\b',text))
        modifier=bool(re.search(r'\bhealing(?: and shielding)? received\b|\breceiv\w*\b.{0,35}\b(?:more|increased) healing\b',text))
        if modifier and not regen and not re.search(r'\b(?:heal(?:s|ed)?|restor(?:e[sd]?|ing))\b',text):
            direct=False;shared=False
        # Anti-heal, received-healing modifiers and stat thresholds are not restoration.
        if re.search(r'\b(?:anti[- ]?heal|cannot heal|unable to heal|heal is increased|heal is reduced)\b',text) and not (regen or re.search(r'\b(?:heals|healed|restores|restoring)\b',text)):direct=False
        if not (direct or regen or shared):continue
        if compatible and not re.search(r'\b(?:heals|healed|restores|restoring|gains|grants)\b',text):continue
        allied=bool(ALLY_RX.search(clause))
        # Named aura modes inherit the recipients from their immediately preceding introduction.
        if re.match(r'healing(?: aura)?:',text):
            allied=allied or any(ALLY_RX.search(c) and not ENEMY_RX.search(c) for c in clauses[max(0,index-2):index])
        prefix='conditional_' if category else ''
        out[prefix+'healing'].append(clause)
        if allied:out[prefix+'ally_healing'].append(clause)
    return out


def derive_capabilities(hero):
    """Transparent semantic rules, not a trained model. Evidence always names the supporting ability."""
    evidence = {}
    def add(tag, a, why):
        evidence.setdefault(tag, []).append({'ability': a.get('display_name') or a.get('key'), 'key': a.get('key'), 'reason': why})
    classes_lower = [str(c).lower() for c in hero.get('classes', [])]
    for a in hero.get('abilities', []):
        raw = a.get('menu_description') or a.get('text') or a.get('game_description') or a.get('game_text') or ''
        plain = clean_text(raw).lower()
        tagged = raw+' '+(a.get('game_description') or '')
        cc = ' '.join(re.findall(r'<(?:CC_Text|StatusEffectText)[^>]*>(.*?)</(?:CC_Text|StatusEffectText)>', tagged, re.I|re.S)).lower()
        enemy_effects = enemy_control_clauses(raw)
        # Tagged controls are primary; verb phrases cover descriptions whose inline tag wraps the numeric value only.
        knock = r'knock(?:s|ed|ing)?\b(?:\s+\w+){0,4}\s+(?:up|back|into the air)'
        hard = r'\b(?:stun\w*|root\w*|'+knock+r'|pull\w*|push\w*|displac\w*|suppress\w*|restrain\w*|fear\w*|taunt\w*|mesmeri[sz]\w*|charm\w*|polymorph\w*|suspend\w*)\b'
        immobilize = bool(re.search(hard, enemy_effects) and (re.search(hard,cc) or re.search(r'(?:enem|target|opponent)',enemy_effects)))
        displacement = bool(re.search(r'\b(?:'+knock+r'|pull\w*|push\w*|displac\w*|drag\w*)\b', enemy_effects) and (re.search(r'knock|pull|push|displac|drag',cc) or re.search(r'enem|target',enemy_effects)))
        if immobilize: add('hard_cc', a, 'Can interrupt or immobilize an enemy.')
        if re.search(r'\b(?:slow\w*|silenc\w*|blind\w*|ground\w*)\b', enemy_effects) and (re.search(r'slow|silenc|blind|ground',cc) or re.search(r'enem|target',enemy_effects)): add('soft_cc', a, 'Restricts enemy movement, attacks, or ability use.')
        if displacement:
            add('displacement', a, 'Moves a target; positioning can separate a diver from a carry.')
            add('peel', a, 'Displacement can protect space for an ally when aimed away from them.')
            if re.search(r'knock\w*.{0,35}\bback|push\w*.{0,45}(?:away|back)|displac\w*.{0,45}away',enemy_effects):add('push_away',a,'Can move enemies away from the planned damage area.')
        if immobilize: add('peel', a, 'Holding a diver can buy an ally time to move or attack.')
        if re.search(r'\b(?:pull\w*|reposition\w*)\b.{0,50}\b(?:ally|allies|allied)\b',plain):
            add('ally_reposition',a,'Can move an ally to safety; target restrictions and range still apply.')
            add('peel',a,'Moving an ally can separate them from a threat.')
        motions=movement_evidence(raw)
        mobility = bool(motions)
        if mobility: add('mobility', a, 'Has a movement ability; use and direction determine engage or escape.')
        if any((re.search(r'enem|target',c,re.I) or re.search(r'on contact|on impact',c,re.I)) and re.search(r'deal\w*|damage|grab\w*|'+hard,c,re.I) for c in motions):add('initiation', a, 'Hero movement delivers a threat; damage alone does not hold the target.')
        if re.search(r'\b(?:cage|arena|coliseum|impassable|trap|vortex|pull\w*|tether\w*)\b|prevent\w*.{0,35}pass|chain\w*.{0,35}center|drag\w*.{0,40}center', enemy_effects) and re.search(r'enem|hero|target',enemy_effects):
            add('containment', a, 'Can constrain enemy positioning; inspect the ability’s boundary or pull conditions.')
        allied=allied_effect_clauses(raw)
        restoration=restoration_evidence(raw)
        for tag,clauses in restoration.items():
            if clauses:
                add(tag,a,('Conditional Eternal-category effect; inspect the chosen loadout. ' if tag.startswith('conditional_') else 'Requires a source of lifesteal; the ability does not grant it. ' if tag=='lifesteal_compatible' else 'Restoration action and recipient in the ability: ')+clauses[0])
        shield_action=r'\b(?:grant\w*|appl\w*|gain\w*|receiv\w*|provid\w*)\b.{0,150}\bshield\b|\bshield(?:s|ing)?\s+(?:an? |the |yourself|himself|herself)'
        ally_shield=any(re.search(shield_action,c,re.I) for c in allied)
        if ally_shield:add('ally_shield',a,'Can apply an actual shield to an ally; a shielding-received modifier alone is not a shield.')
        if any(not ALLY_RX.search(c) and re.search(shield_action,c,re.I) for c in sentences(clean_text(raw))):add('self_shield',a,'Can apply a shield to self; this does not establish an allied shield.')
        if restoration['ally_healing'] or ally_shield or any(re.search(r'\bprotect\w*|damage reduction',c,re.I) for c in allied):
            add('protection', a, 'Provides allied shielding, healing or damage protection.'); add('peel', a, 'Defensive effect supports an ally under pressure.')
        if any(re.search(r'attack speed|basic attack.{0,45}(?:bonus|additional)|bonus.{0,30}(?:power|damage)|increased (?:physical|magical) power',c,re.I) for c in allied):add('amplifier', a, 'An allied effect can increase damage output; buff range and conditions still apply.')
        if re.search(r'global|anywhere|any distance|any range|across the map|(?:infinite|unlimited) range', plain):add('global', a, 'Can connect with a distant fight; check range and target conditions.')
        if re.search(r'(?:target|opponent).{0,100}(?:realm|isolat)|realm.{0,80}(?:target|opponent)',plain):
            add('isolation',a,'Separates a target from the shared fight; allies may be unable to follow up while it lasts.')
        area = bool(re.search(r'nearby (?:enem|target)|all enem|radius|area|zone|vortex|cone|enemies (?:within|around)|enemies caught in the center|fanned arrows|salvos.{0,30}missiles', plain))
        damage = bool(re.search(r'\b(?:deal\w*|inflict\w*|take|receive)\b.{0,200}(?:physical|magical|magic|true) damage', plain))
        if area: add('zone', a, 'Affects space that multiple opponents may occupy.')
        if area and damage and str(a.get('key')).upper() == 'R':
            add('area_followup', a, 'Multi-target ultimate can follow a catch; its targeting shape and conditions still apply.')
            # Describe the delivery, not just the presence of area damage. An ally-targeted
            # rescue and a sniper line are not persistent zones to hold enemies inside.
            if re.search(r'target an? allied hero|soar to their location',plain): style='allied_arrival'
            elif re.search(r'sniper shot|(?:all enemies|enemies) in (?:its|the) path',plain): style='line'
            elif re.search(r'fanned arrows|salvos|cone',plain) and re.search(r'over \d|every \d|for \d',plain): style='aimed_barrage'
            elif re.search(r'over \d|every \d|for \d',plain) and re.search(r'caught within|towards its center|thornbush|singularity',plain): style='persistent_area'
            else: style='impact'
            evidence['area_followup'][-1]['followup_style']=style
        if (set(classes_lower) & {'ranger','executioner','sharpshooter','fighter','assassin'}) and str(a.get('key')).upper() != 'LMB' and re.search(r'attack speed|every (?:third|fourth)|on.hit|basic attacks? (?:gain|apply|trigger)', plain): add('sustained', a, 'Repeated attacks or hits provide continuing damage.')
        if str(a.get('key')).upper() != 'LMB' and damage and not re.search(r'per second|every \d|each second', plain): add('burst', a, 'A discrete damaging ability can follow a catch.')
        # Damage dealt is independent of power scaling: inspect the literal damage phrase, never icon counts.
        for pattern, tag in [(r'physical damage','physical'),(r'(?:magical|magic) damage','magical'),(r'true damage','true_damage')]:
            dealt=re.search(r'(?:deal\w*|inflict\w*|dealing).*?' + pattern, plain)
            received_by_enemy=re.search(r'\benem(?:y|ies)\b[^.!?\n]{0,120}\btake\s+\d[^.!?\n]{0,180}' + pattern,plain)
            if dealt or received_by_enemy and not re.search(r'\b(?:less|more|reduced|increased)\b',received_by_enemy.group()): add(tag, a, 'Description explicitly states ' + tag.replace('_',' ') + ' damage to a target.')
        if re.search(r'(?:gain|grants|increases|reduce incoming).{0,70}(?:armor|damage reduction|maximum health)|damage reduction|increased size', plain) and str(a.get('key')).upper() != 'LMB': add('durability', a, 'Has a durability mechanic; actual frontline strength depends on build and execution.')
    classes = classes_lower
    if 'tank' in classes or 'warden' in classes and 'durability' in evidence:
        label='Tank' if 'tank' in classes else 'Warden'
        evidence.setdefault('frontline', []).append({'ability':('Pred.gg' if hero.get('pred_source') else 'Omeda')+' class: '+label,'key':None,'reason':label+' class and available durability support a frontline option; build remains relevant.'})
    elif 'fighter' in classes and 'durability' in evidence:
        evidence['frontline'] = evidence['durability'][:1]
    return list(evidence), evidence

# ============================================================================
# 11b. PRED.GG PUBLIC PAGE INGESTION (explicit cohorts; no anonymous API calls)
# ============================================================================

PRED_BASE = 'https://pred.gg'


def pred_payloads(html):
    """Decode only the structured responses embedded for the public page's own UI."""
    result=[]
    for attrs,raw in re.findall(r'<script([^>]*)>(.*?)</script>',html,re.S):
        if 'data-sveltekit-fetched' not in attrs: continue
        if not re.search(r'type=["\']application/json["\']',attrs): continue
        outer=strict_json(raw)
        if not isinstance(outer,dict): raise ValueError('Pred.gg embedded response is not an object')
        # Both errors reach the public bundle, so neither repeats the server's text: only a numeric status, and the fixed
        # wording for a query error (Codex verify of PR #241, VERIFY-7 e).
        status=outer.get('status')
        if status!=200: raise ValueError('Pred.gg embedded response returned '+(str(status) if type(status) is int else 'no usable status'))
        if not isinstance(outer.get('body'),str): raise ValueError('Pred.gg embedded response has no body text')
        data=strict_json(outer['body'])
        if not isinstance(data,dict): raise ValueError('Pred.gg embedded response body is not an object')
        if data.get('errors'): raise ValueError('Pred.gg embedded query reported an error')
        if isinstance(data.get('data'),dict): result.append(data['data'])
    if not result: raise ValueError('Pred.gg: no structured page responses found')
    return result


def pred_catalog(payloads):
    return next((d for d in payloads if 'NewestVersion' in d and 'versions' in d),None)


def live_hotfix_versions(official):
    """Hotfixes the verified official live article dates as live, on its own patch line (1.17.1 in the 1.17 article)."""
    live=(official or {}).get('live') or {}
    if (official or {}).get('status')!='verified' or not live.get('version'):return []
    return sorted({h['version'] for h in live.get('hotfixes',[]) if h.get('status')=='live' and str(h.get('version','')).startswith(live['version']+'.')},key=patch_tuple)


def pred_cohort(catalog, official_version, bracket, hotfixes=()):
    """The exact official live patch, plus Pred.gg versions for its officially verified hotfixes (Will, 24 Sep 2026:
    count the whole 1.17 line, before and after Hotfix 1.17.1). Observations use every included version; definitions
    and kits use the newest. Any other newest version withholds the current-patch label."""
    if not catalog: raise ValueError('Pred.gg: version/rank catalog missing')
    named=lambda name:[v for v in catalog['versions'] if isinstance(v.get('name'),str) and v['name'].lstrip('v')==name]
    versions=named(official_version)
    if len(versions)!=1: raise ValueError('Pred.gg: exact official live patch is not available; no neighbouring patches substituted')
    version=versions[0];line=[version]
    for hotfix in hotfixes:
        if not str(hotfix).startswith(official_version+'.'): raise ValueError('Pred.gg: hotfix '+str(hotfix)+' is outside the verified live patch line')
        found=named(hotfix)
        if len(found)>1: raise ValueError('Pred.gg: hotfix version '+str(hotfix)+' is ambiguous')
        line+=found
    newest=next((v for v in line if str(v['id'])==str(catalog.get('NewestVersion',{}).get('id'))),None)
    if newest is None:
        raise ValueError('Pred.gg newest version differs from the verified official live patch and its verified hotfixes; current-patch label withheld')
    included=[v for v in line if patch_tuple(v['name'].lstrip('v'))<=patch_tuple(newest['name'].lstrip('v'))]
    # Rank IDs belong to the active rating system, not guessed enum positions.
    current=[r for r in catalog.get('ratings',[]) if r.get('endTime') is None and r.get('ranks')]
    rating=max(current,key=lambda x:x.get('startTime','')) if current else None
    if not rating: raise ValueError('Pred.gg: active rank system unavailable')
    tiers=list(BRACKETS)
    if bracket not in tiers: raise ValueError('Pred.gg: unsupported rank bracket')
    if not any(str(r.get('tierName','')).lower()==bracket for r in rating['ranks']):
        raise ValueError('Pred.gg: selected rank IDs unavailable')
    ranks=sorted({r['id'] for r in rating['ranks'] if str(r.get('tierName','')).lower() in tiers[tiers.index(bracket):]},key=int)
    if not ranks: raise ValueError('Pred.gg: selected rank IDs unavailable')
    ids=sorted({str(v['id']) for v in included},key=int);fixes=[v['name'].lstrip('v') for v in included if v is not version]
    return {'versions':ids,'definition_version':str(newest['id']),'hotfixes':fixes,'gameModes':['RANKED'],'ranks':ranks,'patch':official_version,
            'label':'Pred.gg '+official_version+(' + Hotfix '+', '.join(fixes) if fixes else '')+' (version'+('s ' if len(ids)>1 else ' ')+', '.join(ids)+')',
            'release_date':version['releaseDate'],'rating':rating['name'],'bracket':bracket,'bracket_label':bracket.title()+'+'}


def pred_definition_version(cohort):
    """Item, Eternal and kit definitions come from the newest included Pred.gg version."""
    return str(cohort.get('definition_version') or cohort['versions'][-1])


def pred_stats_url(cohort,role=None):
    params={'versions':','.join(cohort['versions']),'gameMode':'RANKED','ranks':','.join(cohort['ranks'])}
    if role: params['role']=role.upper()
    return PRED_BASE+'/heroes?'+urllib.parse.urlencode(params)


def pred_new_hero(slug, name, unknown):
    """A hero Pred.gg lists that this rank's roster (Statz, Omeda) does not have yet, such as a hero new this patch.
    Recorded in `unknown` (slug -> name) and left out, so one new hero does not fail every other hero's rows. Only a
    well-formed slug and name count; anything else still fails the join."""
    if not isinstance(slug, str) or not re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*', slug) or not isinstance(name, str) or not name.strip():
        return False
    unknown[slug] = name.strip()
    return True


def pred_new_heroes_warning(unknown, source):
    """One warning naming the Pred.gg heroes left out because the rank's roster does not list them yet."""
    names = ', '.join(sorted(set(unknown.values())))
    return {'source': source, 'severity': 'warning',
            'detail': 'Pred.gg lists ' + names + ', not yet on this rank\'s hero list (Statz and Omeda do not list them yet). '
                      'Their Pred.gg rows are left out until a roster source lists them; every other hero is read as usual.'}


def pred_missing_heroes(seen, heroes):
    """Roster heroes a Pred.gg list left out (18 Dec 2026). A hero the rank knows only from the official notes (official
    additions, such as Faith in 1.19) is not required: Pred.gg may list a new hero days after the patch."""
    return sorted(s for s, h in heroes.items() if s not in seen and not (h.get('official_kit') and not h.get('statz_roles') and not h.get('omeda')))


def pred_parse_stats(payloads,cohort,role,heroes,url,when,unknown=None):
    data=next((d['heroes'] for d in payloads if isinstance(d.get('heroes'),list) and any('currentBalanceStatistic' in h for h in d['heroes'])),None)
    if not data: raise ValueError('Pred.gg: zero hero statistic rows')
    # Pred.gg and the older Omeda endpoint use different integer IDs. Join their
    # harvested canonical slugs, then independently check the display name.
    by_slug={norm_key(s):s for s in heroes}
    seen=set();rows=[]
    for h in data:
        slug=by_slug.get(norm_key(h.get('slug')))
        if not slug and unknown is not None and pred_new_hero(h.get('slug'),h.get('data',{}).get('displayName'),unknown): continue
        if not slug or norm_key(h.get('data',{}).get('displayName'))!=norm_key(heroes[slug].get('display_name')): raise ValueError('Pred.gg hero join failed: '+str(h.get('slug')))
        if slug in seen: raise ValueError('Pred.gg duplicate hero '+slug)
        seen.add(slug)
        stat=h.get('currentBalanceStatistic')
        if not isinstance(stat,dict): raise ValueError('Pred.gg missing statistic for '+slug)
        actual=stat.get('filter') or {}
        expected={k:cohort[k] for k in ('versions','gameModes','ranks')};expected['roles']=[role.upper()] if role else []
        if any(sorted(actual.get(k) or [])!=sorted(v) for k,v in expected.items()):
            raise ValueError('Pred.gg echoed a different patch/mode/rank/role cohort for '+slug)
        v=stat.get('result') or {};n=v.get('matchesPlayed');w=v.get('matchesWon');banned=v.get('matchesBanned')
        if type(n) is not int or type(w) is not int or n<0 or not 0<=w<=n: raise ValueError('Pred.gg invalid wins/games for '+slug)
        if banned is not None and (type(banned) is not int or banned<0): raise ValueError('Pred.gg invalid ban count')
        rows.append({'slug':slug,'role':role,'winRate':100*w/n if n else None,'matches':n,'wonGames':w,'banGames':banned,
                     'interval95':wilson(w,n) if n else None,'tier':None,'pickRate':None,'banRate':None,
                     'source':'Pred.gg','source_hero_id':h.get('id'),'url':url,'fetched_at':when,'filter':actual,
                     'rate_method':'100 × source wins / source games; no inferred match counts'})
    missing=pred_missing_heroes(seen,heroes)
    if missing: raise ValueError('Pred.gg roster coverage mismatch: '+', '.join(missing))
    return rows


# ----------------------------------------------------------------------------
# 11c. PRED.GG PAGE TABLES (16 Dec 2026, owner's choice: "Build a reader with unchecked rank")
# ----------------------------------------------------------------------------
# From about 27 Nov 2026 Pred.gg's pages stopped embedding their data responses (no data-sveltekit-fetched scripts;
# the hydrate call carries data: [null, ...]), so pred_payloads finds nothing. The /heroes page still renders its
# statistics table server-side, and its filter controls state the applied filter in hidden inputs: the version id
# (beside "Current Version (x)"), the game mode, the rank IDs and the role. Their visible rank label always reads
# "All Ranks", and the page no longer carries the catalog that maps rank IDs to rank names, so the IDs below are the
# last ones Pred.gg's own catalog confirmed. The rank is therefore labelled unconfirmed: scoped_statistics.status is
# 'unconfirmed', never 'ok', so reviewed grades, history, trends, item pools and primary-freshness checks (which all
# require 'ok') stay off, and the page shows these rows with that label. Kits, items and builds are not read here.
PRED_PAGE_RANKS = {
    # Rating "Season 1 - Split 6": rank IDs per bracket from Pred.gg's catalog in the 11 Nov 2026 collections
    # (paragon 16 Nov). Master+ had no rank of its own in that rating, so it has no Pred.gg page sample.
    'rating': 'Season 1 - Split 6', 'confirmed_at': '2026-11-11',
    'brackets': {'bronze': ['37', '38', '39', '40', '41', '42', '43', '44', '45', '46', '47', '48', '49', '50', '51', '53'],
                 'silver': ['40', '41', '42', '43', '44', '45', '46', '47', '48', '49', '50', '51', '53'],
                 'gold': ['43', '44', '45', '46', '47', '48', '49', '50', '51', '53'],
                 'platinum': ['46', '47', '48', '49', '50', '51', '53'],
                 'diamond': ['49', '50', '51', '53'],
                 'paragon': ['53']}}
PRED_PAGE_HEADERS = ['Hero', 'Winrate', 'Banrate', 'Pickrate', 'First tower', 'Gold @ 15 Min', 'Matches']
PRED_PAGE_MAX_ROWS = 400
PRED_PAGE_PCT = re.compile(r'(\d{1,3}(?:\.\d{1,2})?)%')


class _PredPageParser(HTMLParser):
    """Strict reader of the /heroes statistics table and the hidden inputs of its filter controls."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.inputs = []; self.spans = []; self.tables = 0; self.depth = 0
        self.in_head = self.in_body = False; self.headers = []; self.rows = []
        self.cell = None; self.row = None; self.link = None; self.span_text = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == 'input' and (a.get('type') or '').lower() == 'hidden' and not self.tables:
            self.inputs.append((a.get('name') or '', a.get('value') or ''))
        elif tag == 'span' and not self.tables and self.span_text is None:
            self.span_text = []
        elif tag == 'table':
            self.tables += 1
            if self.tables > 1: raise PredPageError('Pred.gg page: more than one statistics table')
        elif self.tables == 1:
            if tag == 'thead': self.in_head = True
            elif tag == 'tbody': self.in_body = True
            elif tag == 'tr' and self.in_body:
                if self.row is not None: raise PredPageError('Pred.gg page: nested table row')
                self.row = {'cells': [], 'href': None, 'label': None}
            elif tag in ('td', 'th'):
                if self.cell is not None: raise PredPageError('Pred.gg page: nested table cell')
                self.cell = []
            elif tag == 'a' and self.row is not None and self.cell is not None and not self.row['cells']:
                if self.row['href'] is not None: raise PredPageError('Pred.gg page: two hero links in one row')
                self.row['href'] = a.get('href'); self.row['label'] = a.get('aria-label')

    def handle_endtag(self, tag):
        if tag == 'span' and self.span_text is not None and not self.tables:
            text = ' '.join(''.join(self.span_text).split())
            if text: self.spans.append(text)
            self.span_text = None
        elif self.tables == 1:
            if tag in ('td', 'th') and self.cell is not None:
                text = ' '.join(''.join(self.cell).split()); self.cell = None
                if self.in_head and self.row is None: self.headers.append(text)
                elif self.row is not None: self.row['cells'].append(text)
            elif tag == 'tr' and self.row is not None:
                self.rows.append(self.row); self.row = None
                if len(self.rows) > PRED_PAGE_MAX_ROWS: raise PredPageError('Pred.gg page: too many table rows')
            elif tag == 'thead': self.in_head = False
            elif tag == 'tbody': self.in_body = False

    def handle_data(self, data):
        if self.cell is not None: self.cell.append(data)
        elif self.span_text is not None: self.span_text.append(data)


class PredPageError(ValueError):
    """A page-table check failed. Its message is a fixed reason plus only values the reader validated (a hero slug, a
    version number, a rank name), never page text, so it may be published in the bundle's errors."""


# What a page-table failure publishes after its type and status, by fixed category (PR #261). Each wording carries the
# word static_publish.pred_retryable reads for that category, and no other: the transient ones match PRED_TRANSIENT,
# the stopping ones match PRED_STOP, and the rest match neither.
PRED_FAILURE_REASONS = {
    'blocked': 'Pred.gg refused or limited access; no further requests were sent',
    'refused': 'the request reported that access was refused',
    'paused': 'Pred.gg collection paused; no request was sent',
    'stopped': 'Pred.gg collection paused after an earlier blocked request; no request was sent',
    'timeout': 'the request timed out',
    'connection': 'the connection failed (a temporary network error)',
    'fetch': 'the page could not be fetched',
    'read': 'the page could not be read',
}


def pred_page_status(error):
    """An HTTP status from a number only: the exception's own numeric code, or the status http_get puts at the very start
    of its message ("HTTP 503 for <url>", "HTTP 429 from <url>"), or a proxy's answer to CONNECT (tunnel_status). Text
    elsewhere in a message, such as a page or server body that mentions a status, never counts."""
    status = error.code if isinstance(error, urllib.error.HTTPError) else None   # only urllib's own HTTP status
    if isinstance(status, int) and 100 <= status <= 599: return status   # True and False fall outside the range
    proxy = getattr(error, 'proxy_status', None) if isinstance(error, FetchError) else tunnel_status(error)
    if proxy: return proxy   # a proxy's answer to CONNECT, recorded from the exception itself (tunnel_status)
    m = re.match(r'HTTP ([1-5]\d\d) (?:for|from) https?://', str(error)) if isinstance(error, FetchError) else None
    return int(m.group(1)) if m else None


def pred_page_category(error, status=None):
    """The fixed category of a page-table failure, from trusted local information only: the exception's class, its
    numeric status, the category http_get recorded from the exception it caught, and the text of a local exception
    (http_get's "<Type>: <message> (for <url>)" without the URL, or an OSError raised on this machine). The text of any
    other exception, which may quote the page, is never read. A real HTTP status comes only from pred_page_status, so a
    number in local text ("IncompleteRead(403 bytes read, 5 more expected)") is never read as 401/403/429; an access
    answer in words still wins over a network signal, as it does in pred_retryable (VERIFY-3 of PR #261)."""
    if isinstance(error, SourceBlocked): return 'blocked'
    fetch = isinstance(error, FetchError)
    failed = 'fetch' if fetch else 'read'
    text = str(error)
    if fetch and text.startswith('Pred.gg collection paused'):
        # The refresh schedulers wait longer after an error detail with one of these words, so a pause that a recorded
        # access stop caused must still say so (Muse, PR #261).
        return 'stopped' if re.search(r'403|429|blocked|rate.limit', text, re.I) else 'paused'
    if status: return 'refused' if status in (401, 403, 429) else failed
    if not (fetch or isinstance(error, OSError)): return fetch_failure_category(error) or 'read'   # class only, never its text
    local = re.sub(r' \(for https?://\S*\)$', '', text)
    if PRED_STOP_WORDS.search(local): return 'refused'
    category = getattr(error, 'category', None) if fetch else fetch_failure_category(error)
    if category in ('timeout', 'connection'): return category
    if re.search(r'timed out|timeout', local, re.I): return 'timeout'
    if PRED_NETWORK.search(local): return 'connection'
    return failed


def pred_page_failure(error):
    """What the bundle publishes for a page-table failure: the reader's own fixed reason, or for any other exception
    its type, a status and a fixed category reason. Page and server text stay in the local log only (Muse, PR #241
    round 12, on the reader of PR #259). The category keeps what static_publish.pred_retryable reads: a 5xx, a dropped
    or timed-out connection is retried the same day, an access answer, a stop or a pause never is (PR #261)."""
    if isinstance(error, PredPageError): return str(error)
    status = pred_page_status(error)
    kind = re.match(r'([A-Za-z_][A-Za-z0-9_]{0,60}): ', str(error)) if isinstance(error, FetchError) and not status else None
    kind = ' (' + kind.group(1) + ')' if kind else ''
    return (type(error).__name__ + kind + (': HTTP %d' % status if status else '') + ': '
            + PRED_FAILURE_REASONS[pred_page_category(error, status)] + ' (details in the collection log)')


def pred_page_table(html):
    """The /heroes table and the filter its controls state: {'version_id', 'version', 'modes', 'ranks', 'role', 'rows'}.
    Each row: {'slug', 'name', 'winRate', 'banRate', 'pickRate', 'matches'}. Anything unexpected raises ValueError."""
    if not isinstance(html, str) or len(html) > 8 * 1024 * 1024: raise PredPageError('Pred.gg page: missing or oversized page')
    p = _PredPageParser(); p.feed(html); p.close()
    if p.tables != 1: raise PredPageError('Pred.gg page: no statistics table found')
    if p.headers != PRED_PAGE_HEADERS: log('Pred.gg page: table headers changed: ' + repr(p.headers[:10])); raise PredPageError('Pred.gg page: table headers changed')
    versions = [s for s in p.spans if s.startswith('Current Version')]
    if len(versions) != 1: raise PredPageError('Pred.gg page: current version label missing or repeated')
    m = re.fullmatch(r'Current Version \((\d+\.\d+(?:\.\d+)?)\)', versions[0])
    if not m: log('Pred.gg page: unreadable version label ' + repr(versions[0])); raise PredPageError('Pred.gg page: unreadable version label')
    # Unnamed hidden inputs, in page order: version id, game mode(s), rank IDs (empty when no rank filter applies) and
    # the minimum-matches filter, which must be empty ("No minimum matches") so no hero is left out of the table.
    unnamed = [v for n, v in p.inputs if not n]
    roles = [v for n, v in p.inputs if n == 'role']
    if len(unnamed) != 4 or len(roles) != 1: raise PredPageError('Pred.gg page: filter controls changed')
    version_id, mode_value, rank_value, minimum = unnamed
    if minimum: raise PredPageError('Pred.gg page: a minimum-matches filter is applied')
    if not re.fullmatch(r'\d+', version_id) or not re.fullmatch(r'[A-Z_]+(?:,[A-Z_]+)*', mode_value) or not re.fullmatch(r'(?:\d+(?:,\d+)*)?', rank_value):
        raise PredPageError('Pred.gg page: unreadable filter controls')
    rows = []; seen = set()
    for r in p.rows:
        c = r['cells']
        if len(c) != len(PRED_PAGE_HEADERS): raise PredPageError('Pred.gg page: row has %d cells' % len(c))
        hm = re.fullmatch(r'/heroes/([a-z0-9]+(?:-[a-z0-9]+)*)', r['href'] or '')
        if not hm or not r['label'] or c[0] != r['label']: raise PredPageError('Pred.gg page: hero link or name changed')
        if hm.group(1) in seen: raise PredPageError('Pred.gg page: duplicate hero ' + hm.group(1))
        seen.add(hm.group(1))
        # A hero with no games in the filter is listed with "NaN%" as its win rate.
        if not re.fullmatch(r'\d{1,9}', c[6]): raise PredPageError('Pred.gg page: unreadable games for ' + hm.group(1))
        no_games = c[6] == '0' and c[1] == 'NaN%'
        rates = [PRED_PAGE_PCT.fullmatch(x) for x in c[2 if no_games else 1:4]]
        if not all(rates): raise PredPageError('Pred.gg page: unreadable rates for ' + hm.group(1))
        values = [float(x.group(1)) for x in rates]
        if not all(0 <= v <= 100 for v in values): raise PredPageError('Pred.gg page: rate out of range for ' + hm.group(1))
        wr, ban, pick = ([None] + values) if no_games else values
        rows.append({'slug': hm.group(1), 'name': r['label'], 'winRate': wr, 'banRate': ban, 'pickRate': pick, 'matches': int(c[6])})
    return {'version_id': version_id, 'version': m.group(1), 'modes': mode_value.split(','),
            'ranks': rank_value.split(',') if rank_value else [], 'role': roles[0] or None, 'rows': rows}


def pred_page_url(bracket, role=None):
    params = {'gameMode': 'RANKED', 'ranks': ','.join(PRED_PAGE_RANKS['brackets'][bracket])}
    if role: params['role'] = role.upper()
    return PRED_BASE + '/heroes?' + urllib.parse.urlencode(params)


def pred_page_needed(bundle):
    """The page reader runs only when the embedded-data reader found no data at all on Pred.gg's pages."""
    scoped = bundle.get('scoped_statistics') or {}
    return scoped.get('status') == 'failed' and any('no structured page responses' in str(e.get('detail')) for e in scoped.get('errors') or [])


def pred_page_rows(table, role, heroes, url, when, unknown=None):
    """Join a page table to the roster, as pred_parse_stats does, and derive wins from the shown two-decimal rate."""
    by_slug = {norm_key(s): s for s in heroes}; rows = []; seen = set()
    for t in table['rows']:
        slug = by_slug.get(norm_key(t['slug']))
        if not slug and unknown is not None and pred_new_hero(t['slug'], t['name'], unknown): continue
        if not slug or norm_key(t['name']) != norm_key(heroes[slug].get('display_name')): raise PredPageError('Pred.gg hero join failed: ' + t['slug'])
        seen.add(slug); n = t['matches']
        if n == 0: continue
        w = round(t['winRate'] * n / 100)
        if abs(100 * w / n - t['winRate']) > 0.005 + 1e-9: raise PredPageError('Pred.gg page: win rate does not fit the games for ' + slug)
        rows.append({'slug': slug, 'role': role, 'winRate': 100 * w / n, 'shownWinRate': t['winRate'], 'matches': n, 'wonGames': w,
                     'banGames': None, 'interval95': wilson(w, n), 'tier': None, 'pickRate': t['pickRate'], 'banRate': t['banRate'],
                     'source': 'Pred.gg', 'source_hero_id': None, 'url': url, 'fetched_at': when, 'filter': None, 'rank_confirmed': False,
                     'rate_method': 'Pred.gg page table: win rate shown to two decimals; wins = rate × games, rounded (exact for these game counts).'})
    missing = pred_missing_heroes(seen, heroes)
    if missing: raise PredPageError('Pred.gg roster coverage mismatch: ' + ', '.join(missing))
    return rows


def attach_pred_page_statistics(bundle, progress=lambda s: None, pages=None):
    """Owner's choice, 16 Dec 2026: read Pred.gg's statistics tables when its pages no longer embed data. Labelled
    'unconfirmed' (see section 11c); never written as 'ok', never pooled with Statz, never fills a failed role."""
    if not pred_page_needed(bundle): return None
    scoped = bundle['scoped_statistics']; bracket = (bundle.get('bracket') or {}).get('segment')
    t = time.perf_counter(); records = []; errors = []; new_heroes = {}
    out = {'source': 'Pred.gg', 'method': 'page_table', 'status': 'failed', 'cohort_confirmed': False, 'roles': {}, 'hero_wide': {}, 'rows': [],
           'errors': errors, 'gameModes': ['RANKED'], 'rating': PRED_PAGE_RANKS['rating'], 'bracket': bracket,
           'bracket_label': (bracket or '').title() + '+', 'hotfixes': [],
           'scope_note': ('Read from Pred.gg\'s statistics tables, because its pages no longer embed their data. The page states its version, '
                          'ranked mode, rank IDs and role in its filter controls; the rank IDs are the ones Pred.gg\'s catalog gave for this '
                          'rank on ' + PRED_PAGE_RANKS['confirmed_at'] + ', which the page cannot confirm by name, so the rank is unconfirmed. '
                          'Reviewed grades are withheld. Kits, items and builds are not read from these pages.')}
    def fail(label, e):
        log('Pred.gg page table ' + label + ': ' + type(e).__name__ + ': ' + str(e))   # the full text stays in the local log
        errors.append({'source': 'Pred.gg page table ' + label, 'severity': 'error', 'detail': pred_page_failure(e)})
    try:
        official = bundle.get('official') or {}
        if official.get('status') != 'verified': raise PredPageError('Official live patch is unverified; current-patch statistics withheld')
        if bracket not in PRED_PAGE_RANKS['brackets']: raise PredPageError('No Pred.gg rank IDs are known for ' + str(bracket) + '+; no other rank is substituted')
        live = official['live']['version']; hotfixes = live_hotfix_versions(official)
        expected_ranks = PRED_PAGE_RANKS['brackets'][bracket]
        for role in [None] + list(ROLES):
            label = role or 'all roles'; url = pred_page_url(bracket, role)
            progress('Reading Pred.gg statistics table: ' + label + '…')
            try:
                rec = pages.get(url, ttl=0, kind='table'); table = rec['table']; when = rec['fetched_at']
                if table['version'] != live and table['version'] not in hotfixes:
                    raise PredPageError('Pred.gg shows version ' + table['version'] + ', not the verified live patch ' + live + '; no older or neighbouring patch is relabelled')
                if table['modes'] != ['RANKED'] or sorted(table['ranks'], key=int) != sorted(expected_ranks, key=int) or table['role'] != (role.upper() if role else None):
                    raise PredPageError('Pred.gg page states a different mode, rank or role filter than requested')
                if not table['rows']: raise PredPageError('Pred.gg page table is empty for this rank filter; its rank IDs may be out of date')
                rows = pred_page_rows(table, role, bundle['heroes'], url, when, unknown=new_heroes)
                if out.get('version_id') not in (None, table['version_id']) or out.get('shown_version') not in (None, table['version']):
                    raise PredPageError('Pred.gg pages state different versions within one collection')
                out['version_id'] = table['version_id']; out['shown_version'] = table['version']
                records.append({'url': url, 'fetched_at': when, 'secs': rec.get('seconds'), 'status': 'ok', 'role': role})
                if role:
                    out['roles'][role] = {'status': 'ok', 'url': url, 'fetched_at': when, 'rows': rows}
                    out['rows'].extend(r for r in rows if role in bundle['heroes'][r['slug']].get('roles_order', []))
                else: out['hero_wide'] = {r['slug']: r for r in rows}
            except SourceBlocked as e:
                fail(label, e); break
            except Exception as e:
                if role: out['roles'][role] = {'status': 'failed', 'url': url, 'error': pred_page_failure(e)}
                fail(label, e)
        if out['rows']:
            v = out['shown_version']
            out.update(status='unconfirmed', patch=live, hotfixes=[v] if v != live else [], versions=[out['version_id']], ranks=list(expected_ranks),
                       label='Pred.gg ' + v + ' (version ' + out['version_id'] + ') · ' + out['bracket_label'] + ' requested, rank unconfirmed')
            if v != live: out['scope_note'] += ' Pred.gg\'s current version is Hotfix ' + v + ' alone, not the whole ' + live + ' line.'
    except Exception as e: fail('collection', e)
    if new_heroes:
        out['not_on_roster'] = dict(sorted(new_heroes.items())); errors.append(pred_new_heroes_warning(new_heroes, 'Pred.gg page table'))
    out['records'] = records; out['seconds'] = round(time.perf_counter() - t, 2)
    # The embedded-data errors are replaced by this reader's own outcome; earlier sources keep theirs.
    replaced = {id(e) for e in scoped.get('errors') or []}
    bundle['errors'] = [e for e in bundle.get('errors', []) if id(e) not in replaced]
    if out['status'] == 'unconfirmed':
        bundle['errors'].append({'source': 'Pred.gg current-patch statistics', 'severity': 'warning',
            'detail': 'Pred.gg no longer embeds its data in its pages. Win rates and games were read from its statistics tables; the rank filter is unconfirmed, so reviewed grades are withheld.'})
    else:
        bundle['errors'].extend(scoped.get('errors') or [])
    bundle['errors'].extend(errors)
    if out['status'] == 'unconfirmed' or not scoped.get('records'):
        bundle['scoped_statistics'] = out
        bundle.setdefault('sources', {})['pred_scoped'] = {'url': PRED_BASE + '/heroes', 'status': out['status'], 'method': 'page_table',
            'fetched_at': max((r['fetched_at'] for r in records), default=None), 'secs': out['seconds']}
    return out

def attach_scoped_statistics(bundle,progress=lambda s:None,fetch=None,pages=None):
    """Fetch each public URL once, sequentially with spacing; any block stops this source."""
    t=time.perf_counter();records=[];cache={};blocked=False;new_heroes={}
    def get(url):
        nonlocal blocked
        if blocked: raise FetchError('Pred.gg collection stopped after source block')
        if url not in cache:
            if cache and fetch is None: time.sleep(.65)
            try:
                if pages:
                    record=pages.get(url,ttl=0);cache[url]=(record["payloads"],record["fetched_at"],record["seconds"])
                else:
                    raw,_,secs=(fetch or http_get)(url)
                    cache[url]=(pred_payloads(raw),iso(now_utc()),secs)
            except SourceBlocked: blocked=True;raise
        return cache[url]
    scoped={'source':'Pred.gg','status':'failed','roles':{},'hero_wide':{},'rows':[],'errors':[],
            'scope_note':'Source-declared patch, ranked mode, ranks and role are checked from each embedded response. This identifies the selected cohort, not completeness of all game-server matches. No statistical samples from other sites are pooled.'}
    bundle['scoped_statistics']=scoped
    try:
        if bundle.get('official',{}).get('status')!='verified': raise ValueError('Official live patch is unverified; current-patch statistics withheld')
        payloads,when,secs=get(PRED_BASE+'/heroes')
        catalog=pred_catalog(payloads);cohort=pred_cohort(catalog,bundle['official']['live']['version'],bundle['bracket']['segment'],live_hotfix_versions(bundle['official']))
        scoped.update(cohort);records.append({'url':PRED_BASE+'/heroes','fetched_at':when,'secs':secs,'status':'ok'})
        for role in [None]+list(ROLES):
            label=role or 'all roles';progress('Checking exact-patch ranked statistics: '+label+'…')
            url=pred_stats_url(cohort,role)
            try:
                ps,when,secs=get(url);rows=pred_parse_stats(ps,cohort,role,bundle['heroes'],url,when,unknown=new_heroes)
                records.append({'url':url,'fetched_at':when,'secs':secs,'status':'ok','role':role})
                if role:
                    scoped['roles'][role]={'status':'ok','url':url,'fetched_at':when,'rows':rows}
                    scoped['rows'].extend(r for r in rows if role in bundle['heroes'][r['slug']].get('roles_order',[]))
                else:scoped['hero_wide']={r['slug']:r for r in rows}
            except Exception as e:
                scoped['roles'][role or 'all']={'status':'failed','url':url,'error':str(e)}
                scoped['errors'].append({'source':'Pred.gg '+label,'severity':'error','detail':str(e)})
                if blocked:break
        scoped['status']='partial' if scoped['errors'] else 'ok'
        if not scoped['rows']:scoped['status']='failed'
    except Exception as e:scoped['errors'].append({'source':'Pred.gg current-patch statistics','severity':'error','detail':str(e)})
    if new_heroes:scoped['not_on_roster']=dict(sorted(new_heroes.items()));bundle.setdefault('errors',[]).append(pred_new_heroes_warning(new_heroes,'Pred.gg current-patch statistics'))
    scoped['records']=records;scoped['seconds']=round(time.perf_counter()-t,2)
    bundle.setdefault('errors',[]).extend(scoped['errors'])
    if pages is not None:note_pred_api_health(bundle,getattr(pages,'fetch',None))
    bundle.setdefault('sources',{})['pred_scoped']={'url':PRED_BASE+'/heroes','status':scoped['status'],'fetched_at':records[-1]['fetched_at'] if records else None,'secs':scoped['seconds']}
    # The original Statz data are intact. Its selective, wider sample never inherits this cohort.
    bundle['sampling_policy']={'default_performance_source':'Pred.gg','pair_source':'Statz','pair_patch':bundle.get('patch'),
        'pair_scope':'Wider dataset; match window and mode not established. Exploratory pair comparisons only.',
        'default_recommendation_order':'kit','blend_sources':False}
    return scoped


def guard_pred_damage_description(ability):
    """Quarantine suspicious cooldown-as-damage text; never guess replacement damage."""
    raw=ability.get('menu_description') or '';text=clean_text(raw);cooldown=ability.get('cooldown') or []
    if len(cooldown)<2 or not all(type(x) in (int,float) for x in cooldown) or not any(a>b for a,b in zip(cooldown,cooldown[1:])):return None
    for match in re.finditer(r'\b(?:deals?|dealing)\s+((?:\d+(?:\.\d+)?/){1,}\d+(?:\.\d+)?)\b',text,re.I):
        if [float(x) for x in match.group(1).split('/')]==cooldown:
            ability['menu_description']=raw.replace(match.group(1),'[base damage unavailable: source repeats cooldown]')
            issue='The source damage progression duplicates this ability’s decreasing cooldown values. The damage value is unavailable pending a field review; original text is retained.'
            ability['description_issue']=issue
            return issue
    return None


def apply_mechanics_resolutions(bundle,packet,current):
    """Reviewed values with exact preconditions and retained evidence; no statistical writes."""
    bundle['mechanics_resolutions']=[]
    if not current:return
    history=bundle.get('official',{}).get('definition_history',{})
    checked={a['url']:a.get('fingerprint') for a in history.get('articles',[])+bundle['official'].get('articles',[])}
    for rule in packet.get('mechanics_resolutions',[]):
        out=copy.deepcopy(rule);obj=bundle
        try:
            for key in rule['path'][:-1]:obj=obj[key]
            key=rule['path'][-1];original=copy.deepcopy(obj[key]);out['original']=original
            if any(checked.get(s['url'])!=s['fingerprint'] for s in rule['official_dependencies']):out['status']='needs review: supporting official article changed'
            elif original==rule['after']:out['status']='source already matches reviewed value'
            elif original in rule['accepted_before']:
                obj[key]=copy.deepcopy(rule['after']);out['status']='reviewed source reconciliation applied'
            else:out['status']='conflict: unexpected source value'
            if out['status'] in ('reviewed source reconciliation applied','source already matches reviewed value'):
                if rule.get('unit')=='rating':
                    obj[key]=str(rule['after']);item=bundle['items'][rule['path'][1]]
                    item.setdefault('verified_stat_units',{})['Tenacity']={'unit':'rating','source':rule['sources'][0]['url'],'patch':packet['patch']}
                    item.get('stat_notes',{}).pop('Tenacity',None)
        except (KeyError,IndexError,TypeError):out['status']='conflict: field unavailable'
        bundle['mechanics_resolutions'].append(out)
        if out['status'].startswith(('conflict','needs review')):
            bundle.setdefault('errors',[]).append({'source':'Mechanics reconciliation','severity':'warning','detail':rule['label']+': '+out['status']})



# ============================================================================
# 11B. PRED.GG GAME DATA (public embedded JSON; isolated from rendering)
# ============================================================================

def pred_api_configured(environ=None):
    """An application token (PRED_API_TOKEN) or application credentials (PRED_API_CLIENT_ID and PRED_API_CLIENT_SECRET)."""
    env=environ if environ is not None else os.environ;value=lambda k:env.get(k,'').strip()
    return bool(value('PRED_API_TOKEN')) or bool(value('PRED_API_CLIENT_ID') and value('PRED_API_CLIENT_SECRET'))


def pred_api_approved():
    """Pred.gg's approval of the API application, its quotas and publishing its statistics, recorded as
    pred_api_approved in free_hosting.json by a reviewed commit. Credentials alone never enable the API: as of 2 Oct 2026
    the OAuth grant, quotas and permission to publish are unconfirmed, and anonymous statistics are refused."""
    try:return json.loads((TOOL_DIR/'free_hosting.json').read_text(encoding='utf8')).get('pred_api_approved') is True
    except (OSError,ValueError,AttributeError):return False


def pred_api_fingerprint(environ):
    """A short hash naming which credentials a denial applies to; the credentials themselves are never stored. It covers
    the client secret as well as the client ID (audit #239 F8), so rotating the secret under the same ID is a new
    credential generation and is tried again, not held back by the old denial."""
    value=lambda k:environ.get(k,'').strip()
    named=value('PRED_API_TOKEN') or (value('PRED_API_CLIENT_ID')+'\n'+value('PRED_API_CLIENT_SECRET'))
    return hashlib.sha256(('pred-api:'+named).encode('utf8')).hexdigest()[:16]


def pred_api_denied(path):
    """The refused credential sets saved in pred-api-denied.json, oldest first; a file from before 'denied' holds one."""
    try:saved=strict_json(path.read_text(encoding='utf8'))
    except (OSError,ValueError):return []
    if not isinstance(saved,dict):return []
    rows=saved['denied'] if isinstance(saved.get('denied'),list) else [saved]
    return [{k:r.get(k) for k in ('at','fingerprint','reason')} for r in rows if isinstance(r,dict) and isinstance(r.get('fingerprint'),str)]


def pred_source_fetch(environ=None):
    """Pred.gg's authorized API when the application is configured (pred_api_configured), else None: the public pages.

    pred_api answers the same URLs in the same page form, so PredPages and every parser check run unchanged. One access
    token serves the run (given, or exchanged from the credentials on first use). Any API failure (refused credentials
    or token, API error, HTTP error or an unreachable API) moves the rest of the run to the public pages; it never
    reaches PredPages as an access denial, so the page reader is not paused by an API problem. Credentials and tokens
    are sent only to Pred.gg and never logged."""
    env=environ if environ is not None else os.environ
    if not pred_api_configured(env) or not pred_api_approved():return None
    # A refusal is remembered for these credentials, so later runs do not ask again until the credentials change.
    # Every refused set is kept (the newest 20), so refusing a second set never forgets the first (VERIFY-7 e).
    fingerprint=pred_api_fingerprint(env);stop=DATA_DIR/'pred-api-denied.json';denied=pred_api_denied(stop)
    failed=[];details=[];token=[]
    def public(url):
        # The API is not answering this run: the public pages, unless their own access stop holds (audit #239 F9).
        blocked=getattr(fetch,'public_blocked',None)
        reason=blocked() if blocked else None
        if reason:raise FetchError('Pred.gg collection paused: '+reason+' The authorized API failed this run ('+failed[0]+'); no public request was sent.')
        return http_get(url)
    def fetch(url):
        if not failed:
            try:
                if not token:token.append(pred_api.token_for_run(env))
                return pred_api.page_fetch(url,token=token[0])
            except pred_api.PredApiUnauthorized as e:
                failed.append(type(e).__name__);details.append(api_failure_detail(e))
                record={'at':iso(now_utc()),'fingerprint':fingerprint,'reason':api_failure_detail(e)}
                kept=[r for r in pred_api_denied(stop) if r['fingerprint']!=fingerprint]
                try:atomic_write(stop,json.dumps(dict(record,denied=(kept+[record])[-20:])))
                except OSError:pass
            # AttributeError, TypeError and LookupError: an answer of an unexpected shape is an API failure too.
            except (pred_api.PredApiError,urllib.error.URLError,OSError,ValueError,AttributeError,TypeError,LookupError) as e:
                failed.append(type(e).__name__);details.append(api_failure_detail(e))
        return public(url)
    fetch.api_failed=failed
    # The failure's type and HTTP status only (api_failure_detail) for the bundle's diagnostics.
    fetch.api_details=details
    if any(r['fingerprint']==fingerprint for r in denied):failed.append('denied earlier for these credentials')
    try:import pred_api
    except ImportError:return None
    return fetch


def api_failure_detail(error):
    """The exception's type and the HTTP status it carries (its `code`), never its text. Pred.gg's own error messages
    are server-controlled and could echo a credential, and this text reaches the public bundle's errors (Codex
    security review of PR #241). The status is never read from the text either: a body saying "HTTP 503" under an
    HTTP 401 was reported as 503 (Codex verify of PR #241, VERIFY-4 e)."""
    status=getattr(error,'code',None)
    if isinstance(status,bool):status=None
    return type(error).__name__+(': HTTP %d'%status if isinstance(status,int) and 100<=status<=599 else '')


def pred_api_health(fetch):
    """A redacted note on the authorized API for the bundle's errors, or None (audit #239 F8): a healthy public fallback
    used to hide a refused or failing API. Only the failure's type is recorded, never a credential or token."""
    failed=getattr(fetch,'api_failed',None)
    if not isinstance(failed,list) or not failed:return None
    details=getattr(fetch,'api_details',None)
    named=str((details if isinstance(details,list) and details else failed)[0])
    return {'source':'Pred.gg API','severity':'warning',
            'detail':'The authorized Pred.gg API was not used ('+named+'); Pred.gg data came from the public pages where they answered.'}


def note_pred_api_health(bundle,fetch):
    """Add the API's health note to the bundle's errors once, as soon as the Pred.gg collection that met it ends."""
    note=pred_api_health(fetch)
    if note and note not in bundle.setdefault('errors',[]):bundle['errors'].append(note)


# 2.53.3: a dropped Pred.gg request is tried again after these waits (seconds). On 11 Oct 2026 one SSL EOF on the first
# request (https://pred.gg/heroes) cost every rank its Pred.gg collection until the next day. Only network errors and
# HTTP 5xx are retried, never an access answer (401, 403, 429) or another 4xx. After PRED_RETRY_STOP pages in a row
# fail even with retries, the rest of the run tries each page once, so an outage does not slow every page.
PRED_RETRY_WAITS = (5, 15)
PRED_RETRY_STOP = 3


class PredPages:
    """Optional public pages, or Pred.gg's authorized API in the same form (pred_source_fetch); no access-control retries."""
    def __init__(self, force=False, cache_dir=None, fetch=None, paused_reason=None, sleep=None):
        self.force=force; self.root=Path(cache_dir or DATA_DIR/'pred_pages'); self.fetch=fetch or http_get
        self.paused_reason=paused_reason; self.sleep=sleep or time.sleep; self.failed_in_a_row=0
        self.lock=threading.Lock(); self.blocked=threading.Event(); self.memory={}; self.records=[]; self.next_start=0
        self.access_file=self.root/'public-access.json'; self.public_stop=None
        if self.access_file.exists():
            try:
                access=strict_json(self.access_file.read_text(encoding='utf-8'))
                # stop_access is the only writer and the file is removed to lift the stop, so a file that says anything
                # but "blocked" is damaged, and a damaged stop still stops ({} or a null status used to lift it).
                if access['status']!='blocked':raise ValueError('unknown access status')
                self.public_stop='Public access stopped at '+access['checked_at']+': '+access['reason']
            except (OSError,ValueError,KeyError,TypeError,AttributeError,RecursionError):
                self.public_stop='Public access state is invalid; review it before requesting this source again.'
        # A public-page stop belongs to the public pages (audit #239 F9): an approved API client (pred_source_fetch) is
        # still asked, and its fallback to the pages honours the stop. Without the API the stop pauses every request.
        self.api=isinstance(getattr(self.fetch,'api_failed',None),list)
        if self.api:
            self.fetch.public_blocked=lambda:self.public_stop or ('Pred.gg stopped after source block' if self.blocked.is_set() else None)
        elif self.public_stop and not self.paused_reason:
            self.paused_reason=self.public_stop
    def fetch_retrying(self,url):
        """self.fetch, tried again after PRED_RETRY_WAITS on a network error or HTTP 5xx (2.53.3). A source block, an
        access answer or any other 4xx is raised at once, and nothing is retried once access has stopped."""
        waits=PRED_RETRY_WAITS if self.failed_in_a_row<PRED_RETRY_STOP else ()
        for wait in (*waits,None):
            try:result=self.fetch(url)
            except FetchError as e:
                # A proxy that answered CONNECT (tunnel_status) is judged by its status alone, never by its reason
                # text: a 4xx is an answer, a 5xx is retried like any server error.
                proxy=getattr(e,'proxy_status',None)
                if isinstance(e,SourceBlocked) or (proxy<500 if isinstance(proxy,int) else re.search(r'HTTP [1-4]\d\d\b',str(e))):raise
                if wait is None or self.blocked.is_set():
                    with self.lock:self.failed_in_a_row+=1
                    raise
                self.sleep(wait)
                # Another page may have hit 403/429 while this one waited: the access stop holds for every request.
                if self.blocked.is_set():raise SourceBlocked('Pred.gg stopped after source block; the retry was not sent')
                continue
            with self.lock:self.failed_in_a_row=0
            return result
    def stop_access(self,reason):
        self.blocked.set()
        atomic_write(self.access_file,json.dumps({'schema':1,'status':'blocked',
            'checked_at':iso(now_utc()),'reason':str(reason)},ensure_ascii=False))
    def get(self,url,ttl=1800,kind='payloads'):
        """kind 'table' reads the page's statistics table instead of embedded data (section 11c), cached separately."""
        if kind not in ('payloads','table'):raise ValueError('Unknown Pred.gg page reading')
        parsed=urllib.parse.urlparse(url)
        if (parsed.scheme!='https' or parsed.netloc!='pred.gg' or parsed.fragment
                or not re.fullmatch(r'/(?:items|eternals|heroes(?:/[a-z0-9-]+(?:/(?:hero|items|counters))?)?)',parsed.path)
                or set(urllib.parse.parse_qs(parsed.query,keep_blank_values=True))-{'version','versions','gameMode','ranks','role'}):
            raise ValueError('Pred.gg accepts public game pages only; API and authentication routes are disabled')
        if self.paused_reason:
            raise FetchError('Pred.gg collection paused: '+self.paused_reason+' No request was sent.')
        if self.api and self.public_stop and self.fetch.api_failed:
            raise FetchError('Pred.gg collection paused: '+self.public_stop+' The authorized API failed this run; no request was sent.')
        # Locks reserve a unique URL and start time. Futures prevent duplicate concurrent fetches.
        with self.lock:
            key=url if kind=='payloads' else (url,kind);future=self.memory.get(key)
            if future is None: future=concurrent.futures.Future();self.memory[key]=future;owner=True
            else:owner=False
        if not owner:return future.result()
        try:
            if self.blocked.is_set():raise SourceBlocked('Pred.gg stopped after HTTP 403/429; no further requests')
            path=self.root/(hashlib.sha256((url if kind=='payloads' else url+'#'+kind).encode()).hexdigest()+'.json');record=None
            if not self.force and path.exists():
                try:
                    saved=strict_json(path.read_text(encoding='utf-8'))
                    age=(now_utc()-dt.datetime.fromisoformat(saved['fetched_at'].replace('Z','+00:00'))).total_seconds()
                    if saved.get('schema')==1 and saved.get('url')==url and saved.get('kind','payloads')==kind and 0<=age<ttl:record=dict(saved,cache_hit=True)
                except (ValueError,KeyError,TypeError):pass
            if record is None:
                with self.lock:
                    delay=max(0,self.next_start-time.monotonic());self.next_start=time.monotonic()+delay+.55
                if delay:time.sleep(delay)
                if self.blocked.is_set():raise SourceBlocked('Pred.gg collection stopped after source block')
                try:raw,_,secs=self.fetch_retrying(url)
                except SourceBlocked as e:self.stop_access(e);raise
                except FetchError as e:
                    # Pred.gg's own 401 stops access; a proxy's answer (proxy_status) is this machine's network path.
                    proxy=getattr(e,'proxy_status',None)
                    if proxy is None and re.search(r'HTTP 401\b',str(e)):self.stop_access(e)
                    if isinstance(proxy,int) and kind=='payloads':
                        # Embedded readers use str(error) for same-day retries. The URLError wrapper and
                        # proxy reason can contradict the status. Table failures keep the original for logging.
                        answer=FetchError('Proxy CONNECT: HTTP %d' % proxy)
                        answer.proxy_status=proxy
                        raise answer from e
                    raise
                if kind=='table':
                    record={'schema':1,'kind':'table','url':url,'fetched_at':iso(now_utc()),'seconds':secs,'table':pred_page_table(raw),'cache_hit':False}
                    atomic_write(path,json.dumps(record,ensure_ascii=False,separators=(',',':')))
                    with self.lock:self.records.append({k:v for k,v in record.items() if k!='table'})
                    future.set_result(record);return record
                try:ps=pred_payloads(raw)
                except ValueError as e:
                    if re.search(r'response returned (401|403|429)',str(e)):
                        self.stop_access(e);raise SourceBlocked(str(e)) from e
                    raise
                # Omit auth payloads and site-wide repeated catalogs, retaining game data.
                if parsed.path=='/heroes':payloads=[p for p in ps if 'NewestVersion' in p or any('currentBalanceStatistic'in h for h in p.get('heroes',[]))]
                elif parsed.path in ('/items','/eternals'):
                    field='items' if parsed.path=='/items' else 'eternalCategories'
                    payloads=[p for p in ps if field in p and 'NewestVersion' not in p]
                else:payloads=[p for p in ps if 'hero' in p]
                links=sorted({urllib.parse.urljoin(PRED_BASE,htmllib.unescape(v)) for v in re.findall(r'href=["\']([^"\']+)',raw) if v.startswith(('/heroes','/items','/eternals'))})
                assets=sorted(set(re.findall(r'https://pred\.gg/assets/[a-zA-Z0-9_./-]+\.(?:webp|png)',raw)))
                record={'schema':1,'url':url,'fetched_at':iso(now_utc()),'seconds':secs,'payloads':payloads,'links':links,'assets':assets,'cache_hit':False}
                atomic_write(path,json.dumps(record,ensure_ascii=False,separators=(',',':')))
            with self.lock:self.records.append({k:v for k,v in record.items() if k not in ('payloads','assets','links','table')})
            future.set_result(record);return record
        except Exception as exc:future.set_exception(exc);raise


def pred_filter(actual,cohort,role):
    expected={k:cohort[k] for k in ('versions','gameModes','ranks')};expected['roles']=[role.upper()]
    if not isinstance(actual,dict) or any(sorted(actual.get(k) or [])!=sorted(v) for k,v in expected.items()):
        raise ValueError('Pred.gg echoed a different patch/mode/rank/role cohort')


def pred_identity(record,expected):
    h=next((p['hero'] for p in reversed(record['payloads']) if 'hero'in p),None)
    if not isinstance(h,dict) or str(h.get('id'))!=str(expected['id']):raise ValueError('Pred.gg wrong or absent hero identity')
    if norm_key((h.get('data') or {}).get('displayName'))!=norm_key(expected['data']['displayName']):raise ValueError('Pred.gg hero display-name mismatch')
    return h


def pred_markup(raw, *, legacy_damage_labels=False):
    """Normalize shorthand tags while preserving damage type independently of scaling icons."""
    def damage(m):
        text=m.group(2)
        if re.search(r'\bdamage\b',text,re.I) and not re.search(r'physical|magical|magic',text,re.I) and (legacy_damage_labels or not re.search(r'\bability\s+damage\b',text,re.I)):
            text=re.sub(r'\bdamage\b',('physical' if m.group(1).lower()=='attackdamagetext' else 'magical')+' damage',text,flags=re.I)
        return '<'+m.group(1)+'>'+text+'</'+m.group(1)+'>'
    raw=re.sub(r'<(AttackDamageText|AbilityPowerText)>([^<]*)</(?:AttackDamageText|AbilityPowerText)?>',damage,raw or '',flags=re.I)
    raw=re.sub(r'<(CC_Text|StatusEffectText)>([^<]*)</>',r'<\1>\2</\1>',raw,flags=re.I)
    return raw


def repair_pred_text_labels(bundle):
    """Repair only an exact old parser output, never a separately corrected field."""
    changes=[]
    def repair(parent,key,raw,path):
        if not isinstance(raw,str):return
        old=clean_text(pred_markup(raw,legacy_damage_labels=True))
        new=clean_text(pred_markup(raw))
        if old!=new and parent.get(key)==old:
            parent[key]=new
            changes.append({'path':path,'before':old,'after':new,'reason':'Ability Damage is a trigger category, not a magical damage type.'})
    def rows(value,kind):return value if isinstance(value,kind) else kind()   # a damaged part is left alone
    for key,p in rows(bundle.get('perks'),dict).items():
        p=rows(p,dict)
        repair(p,'description',rows(p.get('pred_raw'),dict).get('description'),['perks',key,'description'])
    for key,item in rows(bundle.get('items'),dict).items():
        item=rows(item,dict)
        raw_effects=[r for r in rows(rows(item.get('pred_raw'),dict).get('effects'),list) if isinstance(r,dict)]
        for i,effect in enumerate(rows(item.get('effects'),list)):
            if not isinstance(effect,dict):continue
            matches=[r for r in raw_effects if r.get('name')==effect.get('name')]
            if len(matches)!=1:continue
            for field in ('text','condition'):
                repair(effect,field,matches[0].get(field),['items',key,'effects',i,field])
    add_text_repairs(bundle,changes)
    return changes


def pred_meta(record,cohort,role=None):
    return {'source':'Pred.gg','url':record['url'],'fetched_at':record['fetched_at'],'cache_hit':record['cache_hit'],
            'patch':cohort['patch'],'version_id':','.join(cohort['versions']) if role else pred_definition_version(cohort),
            'hotfixes':list(cohort.get('hotfixes',[])),'bracket':cohort['bracket_label'] if role else None,
            'role':role,'mode':'RANKED' if role else None}


def pred_count(row,core=False,rate_required=True):
    suffix='BuildOrder' if core else '';n=row.get('matchesPlayed'+suffix);w=row.get('matchesWon'+suffix)
    if type(n)is not int or n<0 or (rate_required and type(w)is not int) or (w is not None and (type(w)is not int or not 0<=w<=n)):
        raise ValueError('Pred.gg invalid or missing wins/games')
    return {'played':n,'won':w,'wr':100*w/n if n and w is not None else None}


def pred_ref(obj):
    if not isinstance(obj,dict) or not isinstance(obj.get('data'),dict) or not obj['data'].get('displayName'):
        raise ValueError('Pred.gg missing item/perk definition in observation')
    return {'name':obj['data']['displayName'],'source_id':obj.get('id'),'slug':obj.get('slug') or obj['data'].get('item',{}).get('slug')}


def pred_observations(rows,core=False):
    if not isinstance(rows,list):raise ValueError('Pred.gg observation table missing')
    result=[]
    for r in rows:
        if not isinstance(r,dict):raise ValueError('Pred.gg malformed observation')
        ref=pred_ref(r.get('item') or r.get('perk')) if 'level' not in r else {'level':r['level']}
        if 'level'in r and (type(r['level'])is not int or not 1<=r['level']<=18):raise ValueError('Pred.gg invalid skill level')
        result.append(dict(ref,**pred_count(r,core,rate_required=not(core and 'level'in r))))
    return result


def pred_role_data(record,hero,cohort,role,kind,heroes):
    h=pred_identity(record,hero);out={'status':'ok',**pred_meta(record,cohort,role)}
    if kind=='overview':
        obj=h.get('coreBuild');pred_filter((obj or {}).get('filter'),cohort,role)
        if not isinstance(obj.get('results'),list):raise ValueError('Pred.gg core-build results absent')
        out['cores']=[]
        for r in obj['results']:
            core={'items':[pred_ref(r.get('core'+str(i)+'Item')) for i in (1,2,3)],**pred_count(r,True),'choices':{}}
            for k in ('startItem1','startItem2','fourthItems','fifthItems','sixthItems','crests','heroPerks','commonPerks1','commonPerks2','eternals','minorBlessing1','minorBlessing2','primaryAbilities','secondaryAbilities','ultimateAbilities','alternateAbilities'):
                core['choices'][k]=pred_observations(r.get(k),True)
            out['cores'].append(core)
        out['note']='Observed three-item order. Each additional choice has its own conditional sample; these are not measured six-item or full-loadout win rates.'
    elif kind=='items':
        obj=h.get('simpleBuild');pred_filter((obj or {}).get('filter'),cohort,role);out['tables']={}
        out['cohort_filter']=copy.deepcopy(obj['filter'])
        for k in ('heroAugment','common1Augment','common2Augment','eternals','minorBlessing1','minorBlessing2','crest','firstTier3','secondTier3','thirdTier3','fourthTier3','fifthTier3','sixthTier3','abilityBasic','abilitySecondary','abilityPrimary','abilityUltimate','abilityAlternate'):
            out['tables'][k]=pred_observations(obj.get(k))
        out['note']='Position and loadout observations overlap. No samples are summed. Later purchases are conditional on a match lasting long enough; their win rates do not measure item strength.'
    elif kind=='counters':
        pred_filter((h.get('counters') or {}).get('filter'),cohort,role);out['tables']={}
        join={norm_key(s):s for s in heroes}
        for k in ('counters','antiCounters','laneCounters'):
            table=h.get(k)
            if not isinstance(table,dict) or not isinstance(table.get('results'),list):raise ValueError('Pred.gg matchup table absent')
            # Only this table echoes the cohort. Other tables stay inspectable, unscoped.
            scoped=isinstance(table.get('filter'),dict)
            if scoped:pred_filter(table['filter'],cohort,role)
            rows=[]
            for r in table['results']:
                opponent=r.get('matchupHero') or {};slug=join.get(norm_key(opponent.get('slug')));n=r.get('matchesPlayed');wr=r.get('winrate');lr=r.get('loserate')
                # An opponent not yet on the roster (a new hero) is left out of the table, not a failed page.
                if not slug and pred_new_hero(opponent.get('slug'),(opponent.get('data') or {}).get('displayName'),{}):continue
                if not slug or norm_key((opponent.get('data') or {}).get('displayName'))!=norm_key(heroes[slug]['display_name']):raise ValueError('Pred.gg opponent join failed')
                if type(n)is not int or n<0 or type(wr)not in (int,float) or not math.isfinite(wr) or not 0<=wr<=1 or type(lr)not in(int,float) or abs(wr+lr-1)>1e-5:raise ValueError('Pred.gg invalid matchup rate/sample')
                rows.append({'slug':slug,'played':n,'wr':wr*100 if n else None,'enemy_role':None})
            out['tables'][k]={'rows':rows,'cohort_verified':scoped,'opponent_role_verified':False}
        out['note']='The primary table echoes allied role, patch and rank filters. Opponent roles are not reported. Alternate tables have no filter echo and are inspection-only. Duplicate samples are never added.'
    return out


def attach_pred_game_data(bundle,progress=lambda s:None,pages=None,force=False,previous=None):
    """Complete game catalog + each planning role; definitions patch-cached, observations 30 minutes."""
    pages=pages or PredPages(force=force);t=time.perf_counter()
    out={'source':'Pred.gg','status':'failed','heroes':{},'items':{},'perks':{},'role_data':{},'errors':[],'records':[],
         'cache_policy':'Definitions: selected patch, rechecked after 24 hours. Role observations: 30 minutes. Refresh Data bypasses both. Original fetch times are retained.'}
    bundle['pred_game_data']=out
    def error(label,e):out['errors'].append({'source':'Pred.gg '+label,'severity':'error','detail':str(e)})
    new_heroes={}
    try:
        if bundle.get('official',{}).get('status')!='verified':raise ValueError('Official live patch unverified; Pred.gg game-data update withheld')
        boot=pages.get(PRED_BASE+'/heroes',ttl=0);cat=pred_catalog(boot['payloads']);cohort=pred_cohort(cat,bundle['official']['live']['version'],bundle['bracket']['segment'],live_hotfix_versions(bundle['official']));out['cohort']=cohort
        roster={};by_slug={norm_key(s):s for s in bundle['heroes']}
        for h in cat['heroes']:
            s=by_slug.get(norm_key(h.get('slug')))
            if not s and pred_new_hero(h.get('slug'),(h.get('data') or {}).get('displayName'),new_heroes):continue
            if not s or norm_key(h['data']['displayName'])!=norm_key(bundle['heroes'][s]['display_name']):raise ValueError('Pred.gg catalog hero join failed')
            roster[s]=h
        if pred_missing_heroes(roster,bundle['heroes']):raise ValueError('Pred.gg roster coverage mismatch')
        if new_heroes:out['not_on_roster']=dict(sorted(new_heroes.items()))
        # Every route starts from a link harvested from a public page, never a display-name slug.
        roots={urllib.parse.urlparse(u).path:u for u in boot['links']}
        query=urllib.parse.urlencode({'versions':','.join(cohort['versions']),'gameMode':'RANKED','ranks':','.join(cohort['ranks'])})
        assets=set(boot['assets']);overview_pages={}
        def batch(jobs,label,process):
            with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
                futures={ex.submit(pages.get,url,ttl):(ident,url) for ident,url,ttl in jobs}
                for i,f in enumerate(concurrent.futures.as_completed(futures),1):
                    ident,url=futures[f]
                    try:rec=f.result();assets.update(rec['assets']);process(ident,rec)
                    except Exception as e:error(label+' '+str(ident),e)
                    if i%5==0 or i==len(jobs):progress('Pred.gg '+label+': '+str(i)+' / '+str(len(jobs)))
        jobs=[]
        for s,h in roster.items():
            path='/heroes/'+h['slug']
            if path not in roots:raise ValueError('Pred.gg hero route missing from source links: '+path)
            # First overview also gives the actual per-hero navigation routes.
            role=bundle['heroes'][s]['roles_order'][0];jobs.append(((s,role),PRED_BASE+path+'?'+query+'&role='+role.upper(),1800))
        def overview(ident,rec):
            s,role=ident;overview_pages[s]=rec
            out['role_data'].setdefault(s,{})[role]={'overview':pred_role_data(rec,roster[s],cohort,role,'overview',bundle['heroes'])}
        batch(jobs,'hero overview',overview)
        jobs=[]
        for path,kind in [('/items','items'),('/eternals','eternals')]:
            jobs.append(((kind,None,None),PRED_BASE+path+'?version='+pred_definition_version(cohort),86400))
        for s,rec in overview_pages.items():
            h=roster[s];paths={urllib.parse.urlparse(u).path for u in rec['links']};base='/heroes/'+h['slug']
            for suffix,kind in [('/hero','hero'),('','overview'),('/counters','counters'),('/items','items')]:
                path=base+suffix
                if path not in paths:error(s+' '+kind,ValueError('Source navigation route missing'));continue
                roles=[None] if kind=='hero' else bundle['heroes'][s]['roles_order']
                for role in roles:
                    if kind=='overview' and role in out['role_data'].get(s,{}):continue
                    jobs.append(((kind,s,role),PRED_BASE+path+'?'+query+('&role='+role.upper() if role else ''),86400 if kind=='hero' else 1800))
        def detail(ident,rec):
            kind,s,role=ident
            if s is None:
                field='items' if kind=='items' else 'eternalCategories';rows=next((p[field] for p in reversed(rec['payloads']) if field in p),None)
                if not isinstance(rows,list) or not rows:raise ValueError('Empty Pred.gg '+field+' catalog')
                out[kind+'_catalog']={'rows':rows,**pred_meta(rec,cohort)}
            elif kind=='hero':
                h=pred_identity(rec,roster[s]);d=h['data'];abilities=d.get('abilities');perks=d.get('perks')
                if not isinstance(abilities,list) or not abilities or not isinstance(perks,list) or not perks:raise ValueError('Pred.gg kit or augment definitions absent')
                keys=set()
                for a in abilities:
                    if not a.get('key') or a['key'] in keys or not isinstance(a.get('menuDescription'),str) or not a['menuDescription'].strip():raise ValueError('Pred.gg ability identity/description invalid')
                    keys.add(a['key'])
                    for field in ('cost','cooldown'):
                        if not isinstance(a.get(field),list) or any(type(v)not in(int,float) or not math.isfinite(v) or v<0 for v in a[field]):raise ValueError('Pred.gg ability '+field+' invalid')
                out['heroes'][s]={'data':d,'roster_data':roster[s]['data'],**pred_meta(rec,cohort),'patch_binding':'Public hero page selected with versions='+','.join(cohort['versions'])+'; kit has no independent version echo.'}
            else:out['role_data'].setdefault(s,{}).setdefault(role,{})[kind]=pred_role_data(rec,roster[s],cohort,role,kind,bundle['heroes'])
        batch(jobs,'kits, builds and matchups',detail)
        out['assets']=sorted(assets)
        # 2.52.1: a failed kit or catalogue page keeps the previous Pred.gg definition (same patch and hotfix, original date).
        if out['errors']:out['status']='partial';keep_previous_pred_definitions(bundle,out,previous)
        # Apply validated mechanics transactionally: an unexpected schema cannot leave half an overlay.
        staged=copy.deepcopy(bundle)
        apply_pred_game_data(staged)
        bundle.clear();bundle.update(staged);out=bundle['pred_game_data']
        out['status']='partial' if out['errors'] else 'ok'
        reword_omeda_join(bundle,set(out['heroes']))
    except Exception as e:error('game data',e)
    out['records']=copy.deepcopy(pages.records);out['seconds']=round(time.perf_counter()-t,2)
    out['coverage']={'hero_kits':len(out['heroes']),'expected_heroes':len(bundle['heroes']),'item_definitions':len(out['items']),'perks':len(out['perks']),
        'expected_roles':sum(len(h.get('roles_order',[])) for h in bundle['heroes'].values()),
        **{k:sum(k in r for roles in out['role_data'].values() for r in roles.values()) for k in ('overview','items','counters')}}
    # Distinguish catalog size from observed role-item table coverage.
    out['coverage']['catalog_items']=len(out['items'])
    out['coverage']['kept_from_previous']=sorted(k for k,v in [*out['heroes'].items(),*((f,out.get(f) or {}) for f in ('items_catalog','eternals_catalog'))] if isinstance(v,dict) and v.get('kept_from_previous'))
    bundle.setdefault('errors',[]).extend(out['errors'])
    if new_heroes:bundle['errors'].append(pred_new_heroes_warning(new_heroes,'Pred.gg game data'))
    bundle.setdefault('sources',{})['pred_game_data']={'status':out['status'],'url':PRED_BASE,'secs':out['seconds'],'fetched_at':max((r['fetched_at'] for r in out['records']),default=None)}
    return out


OMEDA_GAP = re.compile(r'statz heroes with no omeda match \(no kit data\): (.+)')


def reword_omeda_join(bundle,pred_kits):
    """The Statz/Omeda join runs before Pred.gg; a hero Omeda lacks but Pred.gg kitted is not 'no kit data'."""
    for e in bundle.get('errors',[]):
        m=OMEDA_GAP.fullmatch(str(e.get('detail',''))) if e.get('source')=='join statz<->omeda' else None
        if not m:continue
        names=m.group(1).split(', ');covered=[n for n in names if n in pred_kits];left=[n for n in names if n not in pred_kits]
        if not covered:continue
        e['detail']='; '.join(filter(None,['statz heroes with no omeda match (no kit data): '+', '.join(left) if left else '',
            'not on Omeda yet; kit from Pred.gg: '+', '.join(covered)]))


def apply_pred_game_data(bundle):
    """Update effective mechanics; protected reviewed fields win, and original values remain inspectable."""
    out=bundle['pred_game_data'];cohort=out['cohort'];version=pred_definition_version(cohort);audits=[]
    protected={}
    for r in bundle.get('corrections',[])+bundle.get('mechanics_resolutions',[]):
        if r.get('status') in ('official correction applied','source already current','source already matches reviewed value','reviewed source reconciliation applied','source already updated'):
            protected[tuple(r['path'])]=r
    # Any reviewed correction that was already current still protects its exact resulting value.
    for r in bundle.get('corrections',[]):
        if not str(r.get('status','')).startswith(('conflict','needs review')):protected[tuple(r['path'])]=r
    assets=out.get('assets',[])
    def image_for(d):return next((u for k in ('icon','smallIcon') for u in assets if d.get(k) and '/'+d[k]+'_' in u),None)
    def preserve(path,old,new):
        rule=protected.get(tuple(path))
        if rule and old!=new:
            audits.append({'path':path,'pred_value':new,'effective_value':old,'reason':'Verified official/reviewed field retained','source':rule.get('source') or (rule.get('sources') or [{}])[0].get('url')});return old
        return new
    itemcat=out.get('items_catalog',{})
    existing={norm_key(v.get('display_name') or v.get('name') or k):k for k,v in bundle['items'].items()}
    inactive=[]
    for row in itemcat.get('rows',[]):
        d=row.get('data')
        if d is None:
            inactive.append(row.get('slug'));continue
        if d.get('version',{}).get('id')!=version:raise ValueError('Pred.gg item definition version mismatch')
        if not d.get('displayName') or not isinstance(d.get('stats'),list) or not isinstance(d.get('effects'),list) or type(d.get('totalPrice'))not in(int,float) or d['totalPrice']<0:raise ValueError('Pred.gg malformed item definition')
        name=d['displayName'];key=existing.get(norm_key(name)) or row.get('slug')
        if not key:raise ValueError('Pred.gg item without source slug')
        old=copy.deepcopy(bundle['items'].get(key,{}));new=copy.deepcopy(old)
        stats={}
        for stat in d['stats']:
            val=stat.get('value')
            if type(val)not in(int,float) or not math.isfinite(val):raise ValueError('Pred.gg invalid item statistic')
            label=stat['stat'].replace('_',' ').capitalize();value=str(float(val))+('%' if stat.get('showPercent') else '')
            stats[label]=preserve(['items',key,'stats',label],old.get('stats',{}).get(label),value)
        effects=[];oldfx={norm_key(e.get('name')):i for i,e in enumerate(old.get('effects',[])) if e.get('name')}
        for e in d['effects']:
            if not e.get('name') and re.search(r'\{[^}]+\}',e.get('text') or ''):continue
            fx={'name':e.get('name') or '', 'active':e.get('active'),'cooldown':e.get('cooldown'),'condition':clean_text(pred_markup(e.get('condition'))),'text':clean_text(pred_markup(e.get('text')))}
            oi=oldfx.get(norm_key(fx['name']))
            if oi is not None:
                for field in fx:fx[field]=preserve(['items',key,'effects',oi,field],old['effects'][oi].get(field),fx[field])
            effects.append(fx)
        new.update({'name':name,'stats':stats,'effects':effects,'total_price':preserve(['items',key,'total_price'],old.get('total_price'),d['totalPrice']),
          'source':'Pred.gg · official fields take priority','pred_source':{k:v for k,v in itemcat.items() if k!='rows'},'pred_raw':d,'previous_source':old,
          'image_url':image_for(d) or old.get('image_url'),'available_current_patch':True})
        if not old:new['completed_item']=False # Catalog rarity alone does not establish standard-mode purchase eligibility.
        bundle['items'][key]=new;out['items'][key]={'name':name,'rarity':d.get('rarity'),'class':d.get('class'),'price':d['totalPrice']}
    out['inactive_item_slugs']=inactive
    for k,v in bundle['items'].items():
        if k in inactive:v['available_current_patch']=False;v['completed_item']=False
    def perk(d,meta,hero=None,eternal=None):
        if not d.get('displayName') or not isinstance(d.get('description'),str) or not d['description'].strip() or not d.get('slot'):raise ValueError('Pred.gg perk definition missing')
        name=d['displayName'];key=next((k for k,v in bundle['perks'].items() if norm_key(v.get('display_name') or v.get('name') or k)==norm_key(name)),None) or re.sub('[^a-z0-9]+','-',name.lower()).strip('-')
        old=copy.deepcopy(bundle['perks'].get(key,{}));description=preserve(['perks',key,'description'],old.get('description'),clean_text(pred_markup(d['description'])))
        # Active official supplemental definitions are authoritative, including partial-field boundaries.
        review=next((r for r in bundle.get('reviewed_definitions',{}).values() if r.get('active') and norm_key(r['name'])==norm_key(name)),None)
        if review:description=review['description']
        new={**old,'name':name,'display_name':name,'description':description,'slot':d['slot'],'source':'Pred.gg · official review takes priority',
             'pred_source':meta,'pred_raw':d,'previous_source':old,'image_url':image_for(d) or old.get('image_url'),'hero':hero,'eternal':eternal}
        bundle['perks'][key]=new;out['perks'][key]={'name':name,'slot':d['slot'],'hero':hero,'eternal':eternal}
    eternalcat=out.get('eternals_catalog',{});tree={}
    for c in eternalcat.get('rows',[]):
        d=c.get('data')
        if not isinstance(d,dict) or d.get('version',{}).get('id')!=version:raise ValueError('Pred.gg Eternal category version missing/mismatched')
        for e in d.get('perks',[]):
            meta={k:v for k,v in eternalcat.items() if k!='rows'};perk(e,meta,eternal=e['displayName']);slots={}
            for blessing in e.get('minorBlessings',[]):
                perk(blessing,meta,eternal=e['displayName']);slots.setdefault(blessing['slot'],[]).append(blessing['displayName'])
            tree[e['displayName']]=slots
    if tree:bundle['loadout_catalog']={'patch':cohort['patch'],'source':eternalcat['url'],'reviewed_at':eternalcat['fetched_at'],'eternals':tree}
    keys={'BASIC':'LMB','ALTERNATE':'RMB','PRIMARY':'Q','SECONDARY':'E','ULTIMATE':'R','PASSIVE':'P'}
    for s,entry in out['heroes'].items():
        h=bundle['heroes'][s];d=entry['data'];h['previous_abilities']=copy.deepcopy(h.get('abilities',[]));h['pred_source']={k:v for k,v in entry.items() if k!='data'}
        # Match by key, retain order: official audit paths refer to original ability indexes.
        bykey={keys.get(a['key'],a['key']):a for a in d['abilities']};abilities=[]
        for i,old in enumerate(h.get('abilities',[])):
            a=bykey.pop('P' if old['key'].lower()=='passive' else old['key'],None)
            if a is None:raise ValueError('Pred.gg ability-key join failed: '+s+' '+old['key'])
            new=copy.deepcopy(old)
            for field,value in [('display_name',a['displayName']),('menu_description',pred_markup(a['menuDescription'])),('cooldown',a['cooldown']),('cost',a['cost'])]:
                new[field]=preserve(['heroes',s,'abilities',i,field],old.get(field),value)
            issue=guard_pred_damage_description(new)
            if issue:bundle.setdefault('errors',[]).append({'source':'Pred.gg kit validation','severity':'warning','detail':s+' '+a['displayName']+': '+issue,'url':h['pred_source'].get('url')})
            new.update({'text':clean_text(new['menu_description']),'pred_raw':a,'pred_source':h['pred_source'],'image_url':image_for(a),
                        'game_description':new['menu_description'],'game_text':clean_text(new['menu_description'])})
            abilities.append(new)
        if bykey:raise ValueError('Pred.gg new ability keys require mapping: '+s)
        h['previous_classes']=h.get('classes',[]);h['classes']=entry.get('roster_data',{}).get('classes') or h.get('classes',[])
        h['pred_image_url']=image_for(entry.get('roster_data',{}))
        h['abilities']=abilities;h['pred_attributes']=d.get('attributes',[]);h['pred_main_attributes']=d.get('mainAttributes')
        for p in d['perks']:perk(p,h['pred_source'],hero=s)
        h['capabilities'],h['capability_evidence']=derive_capabilities(h)
    apply_pred_source_corrections(bundle)
    out['field_protections']=audits
    out['counts_note']='Catalog definitions and observations are separate. Current patch selection does not make every source mechanic officially verified.'


# ============================================================================
# 12. COLLECTION (independent of rendering and HTTP interface)
# ============================================================================

def apply_pred_source_corrections(bundle):
    """Resolve unavailable earlier fields against explicitly reviewed Pred.gg encodings."""
    if bundle.get('official',{}).get('status')!='verified' or bundle.get('guidance',{}).get('status')!='reviewed for current patch':return
    packet=json.loads(guidance_packet_path().read_text(encoding='utf8'))
    rules={r['id']:r for r in packet['corrections']+packet['mechanics_resolutions']}
    alternatives={r['id']:r for r in packet.get('pred_source_preconditions',[])}
    history=bundle['official'].get('definition_history',{})
    checked={a['url']:a.get('fingerprint') for a in history.get('articles',[])+bundle['official'].get('articles',[])}
    for audit in bundle['corrections']+bundle['mechanics_resolutions']:
        if not audit['status'].startswith('conflict'):continue
        # Receipts from the patch-1.17.json supplement are reconciled by patch_support, not by packet rules.
        rule=rules.get(audit['id'])
        if rule is None:continue
        path=copy.deepcopy(rule['path'])
        if correction_scope_error(rule):continue
        if any(checked.get(a['url'])!=a['fingerprint'] for a in rule.get('official_dependencies',[])):continue
        if path[0] not in ('items','perks'):continue
        matches=[k for k in bundle[path[0]] if norm_key(k)==norm_key(path[1])]
        if len(matches)!=1:continue
        path[1]=matches[0];entry=bundle[path[0]][path[1]];source=entry.get('pred_source',{})
        if not source:continue
        try:
            parent=bundle
            for key in path[:-1]:parent=parent[key]
            value=parent[path[-1]]
        except (KeyError,IndexError,TypeError):continue
        accepted=rule.get('accepted_before',[rule.get('before')])
        alternative=alternatives.get(rule['id'])
        if alternative and alternative['patch']==packet['patch'] and alternative['source']==source.get('url'):
            accepted=accepted+[alternative['before']]
        if value!=rule['after'] and value not in accepted:continue
        prior=copy.deepcopy(audit)
        parent[path[-1]]=copy.deepcopy(rule['after'])
        audit.update(path=path,original=copy.deepcopy(value),prior_source_check=prior,
            status='source already updated' if value==rule['after'] else 'official correction applied' if 'source' in rule else 'reviewed source reconciliation applied',
            pred_source_check={'url':source['url'],'fetched_at':source['fetched_at'],
                'note':'Earlier source field was unavailable or conflicting; this exact Pred.gg value matches the reviewed field precondition.'})
        if rule.get('unit')=='rating':
            entry.setdefault('verified_stat_units',{})['Tenacity']={'unit':'rating','source':rule['sources'][0]['url'],'patch':packet['patch']}
            entry.get('stat_notes',{}).pop('Tenacity',None)
    # 3 Oct 2026: the correction notice is rebuilt from the packet's own receipts, so a verified correction leaves it
    # and a supplement conflict (reported by patch_support) no longer keeps it.
    refresh_correction_notice(bundle,{r['id'] for r in packet['corrections']})
    if not any(c['status'].startswith('conflict') for c in bundle['mechanics_resolutions']):
        bundle['errors']=[e for e in bundle['errors'] if e['source']!='Mechanics reconciliation']


def source_records_before_review(bundle):
    """Unwind an audited bundle to its source fields; never change observed numbers/dates."""
    b=copy.deepcopy(bundle)
    for h in b.get('heroes',{}).values():
        if 'previous_abilities' in h:h['abilities']=copy.deepcopy(h['previous_abilities'])
        if 'previous_classes' in h:h['classes']=copy.deepcopy(h['previous_classes'])
    for kind in ('items','perks'):
        for key,value in list(b.get(kind,{}).items()):
            if 'previous_source' in value:
                # A name Pred.gg lists twice was overlaid twice; the source record is under every layer.
                while isinstance(value,dict) and 'previous_source' in value:value=value['previous_source']
                if value:b[kind][key]=copy.deepcopy(value)
                else:del b[kind][key]
    repairs,restored=copy.deepcopy(sound_condition_repairs(b)),set()
    for rule in bundle.get('corrections',[])+bundle.get('mechanics_resolutions',[]):
        rule=rule.get('prior_source_check',rule)
        if 'original' not in rule:continue  # An unavailable field has nothing to restore.
        parent=b
        try:
            for key in rule['path'][:-1]:parent=parent[key]
            parent[rule['path'][-1]]=copy.deepcopy(rule['original'])
            if len(rule['path'])==5 and rule['path'][0]=='items':restored.add((rule['path'][1],rule['path'][3]))
        except (KeyError,IndexError,TypeError):
            # 2.44.0: the record was added by the review itself (an official fallback perk such as Peal, removed above
            # because it has no source record), so there is no source field to restore; enrichment re-adds and re-checks it.
            continue
    rejoin_restored_conditions(b,repairs,restored)
    repair_statz_item_conditions(b)   # an earlier source text comes back split, as it was read
    return b


def retained_statz_bundle(bracket, include_discontinued=False):
    """Only a successful, same-bracket Statz collection can supply retained observations."""
    candidates=[]
    paths=(DATA_DIR/('last_successful_'+bracket+'.json'), DATA_DIR/('last_available_'+bracket+'.json'), LATEST_BUNDLE) if include_discontinued else (DATA_DIR/('last_successful_'+bracket+'.json'), LATEST_BUNDLE)
    allowed_statuses=('ok','retained','discontinued') if include_discontinued else ('ok',)
    for path in paths:
        try:
            b=load_bundle(path)
            if not isinstance(b,dict):continue
            sources=b.get('sources') or {}
            if b.get('schema')!=3 or (b.get('bracket') or {}).get('segment')!=bracket or not b.get('patch'):continue
            if not b.get('tier_list') or b.get('failed_pages') or b.get('patch_conflicts'):continue
            if not bundle_rows_valid(b):continue
            if any(sources.get(k,{}).get('status') not in allowed_statuses or not sources[k].get('fetched_at') for k in ('statz_tierlist','statz_hero_pages')):continue
            age=timestamp_age(sources['statz_tierlist']['fetched_at'])
            if age is not None:candidates.append((age,b))
        except Exception:continue   # a damaged saved file is skipped
    for _,candidate in sorted(candidates,key=lambda x:x[0]):
        try:return source_records_before_review(candidate)
        except (KeyError,IndexError,TypeError,ValueError,AttributeError) as e:log('Retained Statz audit unavailable: '+str(e))
    return None


def attach_discontinued_statz(bundle, old, discontinued_after, attempt_at):
    """Mark Statz as discontinued after a given patch, preserving any prior historical Statz observations with their original dates."""
    bracket = (bundle.get('bracket') or {}).get('segment') or 'paragon'
    label = bracket.capitalize() + '+'
    bundle['errors'] = [e for e in bundle['errors'] if not str(e.get('source', '')).startswith('statz.gg')]
    offline = bool(bundle.get('offline'))
    for kind in ('statz_tierlist', 'statz_hero_pages'):
        source = copy.deepcopy(old['sources'][kind]) if old else bundle['sources'][kind]
        if not old:
            source['fetched_at'] = None
        source.update(
            status='discontinued',
            discontinued_after_patch=discontinued_after,
            error=None,
            offline=offline,
            attempted_at=attempt_at,
            note=(
                'statz.gg stopped publishing %s after Patch %s; Statz figures from %s are preserved for historical reference and are not current.'
                % (label, discontinued_after, old['sources'][kind]['fetched_at'])
                if old else
                'statz.gg stopped publishing %s after Patch %s; no Statz observations are collected for %s.'
                % (label, discontinued_after, label)
            ),
        )
        bundle['sources'][kind] = source
    bundle['errors'].append({
        'source': 'statz.gg tier list',
        'severity': 'warning',
        'detail': (
            'statz.gg stopped publishing %s after Patch %s; Statz collection for %s was skipped as discontinued.'
            % (label, discontinued_after, bracket)
            + (' Showing historical Statz observations from %s (not current).' % old['sources']['statz_tierlist']['fetched_at']
               if old else ' No historical Statz observations are stored for this bracket.')
        ),
    })
    if not old:
        bundle['bracket']['label'] = label
        bundle['bracket']['note'] = (
            'statz.gg stopped publishing %s after Patch %s; no Statz figures are published for %s after Patch %s.'
            % (label, discontinued_after, label, discontinued_after)
        )
        return
    for field in ('patch', 'bracket', 'tier_list', 'pairs', 'pairs_meta', 'pool_ratio', 'pool_note', 'matchup_note', 'image_index'):
        if field in old:
            bundle[field] = copy.deepcopy(old[field])
    bundle['bracket']['label'] = bundle['bracket'].get('label') or label
    bundle['bracket']['note'] = (
        'statz.gg stopped publishing %s after Patch %s; Statz figures here are from %s and are not current.'
        % (label, discontinued_after, old['sources']['statz_tierlist']['fetched_at'])
    )
    fields = ('statz_roles', 'tier_roles', 'roles', 'hero_wide', 'hero_wide_url', 'hero_wide_fetched_at',
              '_teammates_raw', 'general_strong_against', 'general_counters', 'lane_previews', 'statz_abilities', 'partners_listed', 'image')
    for slug, h in old['heroes'].items():
        target = bundle['heroes'].setdefault(slug, {'slug': slug, 'display_name': h['display_name'], 'roles': {}, 'roles_order': []})
        for key in fields:
            if key in h:
                target[key] = copy.deepcopy(h[key])
        target['roles_order'] = [r for r in ROLES if r in set(target.get('roles_order', [])) | set(h.get('statz_roles', []))]
    for kind in ('items', 'perks'):
        for key, value in old[kind].items():
            if not value.get('source') or 'statz' in str(value.get('source')).lower():
                bundle[kind][key] = copy.deepcopy(value)
                carry_text_repairs(bundle, old, kind, key)
    prior_statz = ((old.get('retained_sources') or {}).get('statz') or {}).get('collector')
    bundle.setdefault('retained_sources', {})['statz'] = {
        'collector': prior_statz or (old.get('collector') or {}).get('host') or 'unrecorded',
        'patch': old['patch'],
        'bracket': old['bracket']['segment'],
        'tier_fetched_at': old['sources']['statz_tierlist']['fetched_at'],
        'hero_pages_fetched_at': old['sources']['statz_hero_pages']['fetched_at'],
        'attempted_at': attempt_at,
        'discontinued_after_patch': discontinued_after,
    }


def attach_retained_statz(bundle,old,error,attempt_at):
    """Copy only Statz's partition, with its baselines and original fetch times intact."""
    bundle['errors']=[e for e in bundle['errors'] if not e['source'].startswith('statz.gg')]
    state='retained' if old else 'failed'
    for kind in ('statz_tierlist','statz_hero_pages'):
        source=copy.deepcopy(old['sources'][kind]) if old else bundle['sources'][kind]
        if not old:source['fetched_at']=None
        source.update(status=state,error=error,attempted_at=attempt_at,
            note='Previous successful Statz collection; original observations and fetch times retained.' if old else 'No successful Statz collection available. No Statz observations were inferred.')
        bundle['sources'][kind]=source
    bundle['errors'].append({'source':'statz.gg tier list','severity':'error','detail':error+('. Showing dated Statz observations from '+old['sources']['statz_tierlist']['fetched_at']+'.' if old else '. Statz observations unavailable.')+' Official and Pred.gg checks continue independently.'})
    if not old:return
    for field in ('patch','bracket','tier_list','pairs','pairs_meta','pool_ratio','pool_note','matchup_note','image_index'):
        bundle[field]=copy.deepcopy(old[field])
    fields=('statz_roles','tier_roles','roles','hero_wide','hero_wide_url','hero_wide_fetched_at',
        '_teammates_raw','general_strong_against','general_counters','lane_previews','statz_abilities','partners_listed','image')
    for slug,h in old['heroes'].items():
        target=bundle['heroes'].setdefault(slug,{'slug':slug,'display_name':h['display_name'],'roles':{},'roles_order':[]})
        for key in fields:
            if key in h:target[key]=copy.deepcopy(h[key])
        target['roles_order']=[r for r in ROLES if r in set(target.get('roles_order',[]))|set(h.get('statz_roles',[]))]
    # Retain only Statz description records. Fresh Omeda identity, kit and item metadata
    # keep their own values. Official corrections are reapplied against raw fields.
    for kind in ('items','perks'):
        for key,value in old[kind].items():
            if not value.get('source') or 'statz' in str(value.get('source')).lower():
                bundle[kind][key]=copy.deepcopy(value)
                carry_text_repairs(bundle,old,kind,key)
    bundle['retained_sources']={'statz':{'collector':((old.get('collector') or {}).get('host') or 'unrecorded'),'patch':old['patch'],'bracket':old['bracket']['segment'],
        'tier_fetched_at':old['sources']['statz_tierlist']['fetched_at'],
        'hero_pages_fetched_at':old['sources']['statz_hero_pages']['fetched_at'],'attempted_at':attempt_at}}


def bundle_has_current_primary(b):
    """Useful primary updates are persisted separately; this does not certify completeness."""
    official=b.get('official',{});scoped=b.get('scoped_statistics',{});game=b.get('pred_game_data',{})
    return bool(b.get('schema')==3 and official.get('status')=='verified' and
        scoped.get('status')=='ok' and game.get('status')=='ok' and
        scoped.get('patch')==official.get('live',{}).get('version')==game.get('cohort',{}).get('patch') and
        scoped.get('bracket')==b.get('bracket',{}).get('segment') and
        b.get('sources',{}).get('omeda_heroes',{}).get('status') in ('ok','retained'))


def hero_page_coverage(requested, ok, failed=0, conflicting=0):
    """How much of the requested Statz hero-page roster was collected, and whether a collection
    with gaps is still usable. One definition serves the collector, the publisher and the apps.

    A few failed pages (at most FAILED_PAGE_ERROR_SHARE of the roster) leave the collected roles
    usable; each failed role stays explicitly failed and is never filled in. A page from another
    patch is never tolerated, so patches cannot blend. Counts must reconcile exactly."""
    counts = [requested, ok, failed or 0, conflicting or 0]
    sound = all(type(n) is int and n >= 0 for n in counts) and counts[0] >= 1 and counts[1] + counts[2] + counts[3] == counts[0]
    usable = bool(sound and counts[1] >= 1 and counts[3] == 0 and counts[2] <= FAILED_PAGE_ERROR_SHARE * counts[0])
    return {'requested': requested, 'ok': ok, 'failed': failed or 0, 'conflicting': conflicting or 0,
            'max_failed_share': FAILED_PAGE_ERROR_SHARE, 'usable': usable}


def validate_bundle_rows(b):
    """Structural and numeric checks shared by every publication path: collector output, import,
    cache restore and publication. Raises ValueError naming the first problem; returns True.

    Statuses alone do not make a bundle publishable. Every tier row must be unique, belong to a known
    role, point at a collected hero role, and carry a positive integer sample with finite rates in
    0-100. Where wins are supplied they must agree with the sample and the win rate. A source marked
    ok must carry a usable fetch date. Nothing is repaired or inferred here."""
    if (b.get('bracket') or {}).get('segment') not in BRACKETS:
        raise ValueError('unknown rank bracket')
    for key in ('statz_tierlist', 'statz_hero_pages', 'omeda_heroes'):
        source = (b.get('sources') or {}).get(key) or {}
        if source.get('status') == 'ok' and timestamp_age(source.get('fetched_at')) is None:
            raise ValueError('source %s is marked ok without a usable fetch date' % key)
    rows, heroes = b.get('tier_list'), b.get('heroes')
    if not isinstance(heroes, dict) or not heroes:
        raise ValueError('hero roster is empty')
    if not isinstance(rows, list):
        raise ValueError('tier list is empty')
    if not rows:
        if bundle_statz_discontinued(b):
            return True
        raise ValueError('tier list is empty')
    seen = set()
    # A failed hero page is tolerated only when the collection declares it; its role stays failed.
    declared = {(p.get('slug'), p.get('role')) for p in (b.get('failed_pages') or []) if isinstance(p, dict)}
    for slug, role_name in declared:
        if (((heroes.get(slug) or {}).get('roles') or {}).get(role_name) or {}).get('status') != 'failed':
            raise ValueError('failed page %s/%s is not recorded as a failed role' % (slug, role_name))
    if len(declared) > FAILED_PAGE_ERROR_SHARE * len(rows):
        raise ValueError('%d of %d hero pages failed, more than the publishable share' % (len(declared), len(rows)))
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get('slug'), str) or row.get('role') not in ROLES:
            raise ValueError('tier row has an unknown hero or role: %r' % (row if not isinstance(row, dict) else (row.get('slug'), row.get('role')),))
        key = (row['slug'], row['role'])
        if key in seen:
            raise ValueError('duplicate tier row %s/%s' % key)
        seen.add(key)
        role = ((heroes.get(row['slug']) or {}).get('roles') or {}).get(row['role'])
        if not isinstance(role, dict):
            raise ValueError('tier row %s/%s has no hero role record' % key)
        failed = role.get('status') == 'failed' and key in declared
        if role.get('status') != 'ok' and not failed:
            raise ValueError('tier row %s/%s points at a role whose status is %r' % (key + (role.get('status'),)))
        if failed and any(field in role for field in ('winRate', 'pickRate', 'playedGames', 'wonGames')):
            raise ValueError('failed hero role %s/%s carries numbers it cannot have observed' % key)
        for record, count, label in ((row, 'matches', 'tier row'),) + (() if failed else ((role, 'playedGames', 'hero role'),)):
            if type(record.get(count)) is not int or record[count] <= 0:
                raise ValueError('%s %s/%s has no positive integer sample' % ((label,) + key))
            for field in ('winRate', 'pickRate'):
                value = record.get(field)
                if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 100:
                    raise ValueError('%s %s/%s has an invalid %s: %r' % ((label,) + key + (field, value)))
        won = None if failed else role.get('wonGames')
        if won is not None:
            if type(won) is not int or not 0 <= won <= role['playedGames']:
                raise ValueError('hero role %s/%s has wins outside its sample' % key)
            if abs(role['winRate'] - 100.0 * won / role['playedGames']) > 0.06:
                raise ValueError('hero role %s/%s wins and sample disagree with its win rate' % key)
    return True


def collection_verdict(b):
    """(complete, reason) for saving a collection as a success: clean statuses AND valid rows.

    Statuses alone never make a success. A collection whose rows fail validation is kept as an attempt."""
    complete, reason = bundle_is_complete(b)
    if not complete:
        return complete, reason
    try:
        validate_bundle_rows(b)
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        return False, 'its rows failed validation (%s)' % error
    return True, reason


def bundle_rows_valid(b):
    try:
        return validate_bundle_rows(b)
    except (KeyError, TypeError, ValueError, AttributeError):
        return False


def bundle_has_fresh_statz(b):
    """Validate a useful independent update, without certifying the other sources."""
    try:
        if b.get('schema') != 3 or b.get('offline') or not b.get('patch'):
            return False
        if b.get('bracket', {}).get('segment') not in BRACKETS:
            return False
        if b.get('official', {}).get('status') != 'verified':
            return False
        if b.get('patch_conflicts'):
            return False   # a page from another patch is never published, however small the share
        pages = b['sources']['statz_hero_pages']
        coverage = hero_page_coverage(pages.get('requested'), pages.get('ok'), pages.get('failed'), pages.get('conflicting'))
        if not coverage['usable'] or len(b.get('failed_pages') or []) != coverage['failed']:
            return False
        expected = {'statz_hero_pages': 'ok' if not coverage['failed'] else 'partial (%d missing)' % coverage['failed']}
        for key in ('statz_tierlist', 'statz_hero_pages', 'omeda_heroes', 'omeda_items'):
            source = b['sources'][key]
            age = timestamp_age(source.get('fetched_at'))
            if key in ('omeda_heroes', 'omeda_items') and source.get('status') == 'retained' and not source.get('offline') and age is not None:
                continue   # kits and items kept from the previous collection keep their own date; they are not called fresh (2.53.2)
            if source.get('status') != expected.get(key, 'ok') or source.get('offline') or age is None:
                return False
            # Fresh means fetched in this collection, not recently repackaged.
            generated = dt.datetime.fromisoformat(b['generated_at'])
            fetched = dt.datetime.fromisoformat(source['fetched_at'])
            if generated.tzinfo is None or fetched.tzinfo is None or not 0 <= (generated-fetched).total_seconds() <= 3600:
                return False
        validate_bundle_rows(b)
        return True
    except (KeyError, TypeError, ValueError, AttributeError):
        return False


def primary_rows_problem(b):
    """The first reason primary_rows_valid(b) fails, or None."""
    if primary_rows_valid(b):
        return None
    try:
        heroes = b.get('heroes') or {}
        observed = [r for r in b.get('tier_list') or [] if (((heroes.get(r.get('slug')) or {}).get('roles') or {}).get(r.get('role')) or {}).get('status') not in ('failed', 'patch_conflict')]
        validate_bundle_rows(dict(b, tier_list=observed))
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        return 'its rows failed validation (%s)' % error
    return 'a tier row of a failed page, a source date or the bracket failed validation'


def primary_rows_valid(b):
    """Row checks for an update that is publishable because its Pred.gg partition is current.

    Statz may have failed in such a collection. A tier row whose hero role was not collected (failed page or
    patch conflict) keeps only its own tier-list checks (unique, known role, positive sample, rates 0-100), and
    its missing role record must carry no numbers. Every other tier row gets the same checks as any publication.
    With no Statz rows at all there is nothing to check beyond the bracket and the source dates."""
    try:
        if (b.get('bracket') or {}).get('segment') not in BRACKETS:
            return False
        for key in ('statz_tierlist', 'statz_hero_pages', 'omeda_heroes'):
            source = (b.get('sources') or {}).get(key) or {}
            if source.get('status') == 'ok' and timestamp_age(source.get('fetched_at')) is None:
                return False
        heroes, observed, seen = b.get('heroes') or {}, [], set()
        for row in b.get('tier_list') or []:
            if not isinstance(row, dict) or not isinstance(row.get('slug'), str) or row.get('role') not in ROLES or (row['slug'], row['role']) in seen:
                return False
            seen.add((row['slug'], row['role']))
            role = ((heroes.get(row.get('slug')) or {}).get('roles') or {}).get(row.get('role'))
            if isinstance(role, dict) and role.get('status') in ('failed', 'patch_conflict'):
                # The hero page was not collected, but the tier-list row itself was, and it is shown as collected.
                if any(field in role for field in ('winRate', 'pickRate', 'playedGames', 'wonGames')):
                    return False
                if type(row.get('matches')) is not int or row['matches'] <= 0:
                    return False
                if any(type(row.get(f)) not in (int, float) or not math.isfinite(row[f]) or not 0 <= row[f] <= 100 for f in ('winRate', 'pickRate')):
                    return False
                continue
            observed.append(row)
        # The rows left out are the failed and conflicting pages, so their declarations go with them: the
        # fresh-Statz share limit does not apply to an update published for its current Pred.gg partition.
        return not observed or validate_bundle_rows(dict(b, tier_list=observed, failed_pages=[], patch_conflicts=[]))
    except (KeyError, TypeError, ValueError, AttributeError):
        return False


def bundle_has_discontinued_statz_update(b):
    """Validate an independent update for a bracket whose Statz feed was discontinued (Paragon+ after 1.18)."""
    try:
        if b.get('schema') != 3 or b.get('offline') or not bundle_statz_discontinued(b):
            return False
        if b.get('bracket', {}).get('segment') not in BRACKETS:
            return False
        if b.get('official', {}).get('status') != 'verified':
            return False
        if b.get('patch_conflicts') or b.get('failed_pages'):
            return False
        for key in ('omeda_heroes', 'omeda_items'):
            source = b['sources'][key]
            age = timestamp_age(source.get('fetched_at'))
            if key in ('omeda_heroes', 'omeda_items') and source.get('status') == 'retained' and not source.get('offline') and age is not None:
                continue
            if source.get('status') != 'ok' or source.get('offline') or age is None:
                return False
            generated = dt.datetime.fromisoformat(b['generated_at'])
            fetched = dt.datetime.fromisoformat(source['fetched_at'])
            if generated.tzinfo is None or fetched.tzinfo is None or not 0 <= (generated - fetched).total_seconds() <= 3600:
                return False
        validate_bundle_rows(b)
        return True
    except (KeyError, TypeError, ValueError, AttributeError):
        return False


def bundle_is_publishable(b):
    """Partial publications remain labelled and separate from the last full success.

    Every branch validates rows: a complete collection, a Pred.gg-primary update, a fresh Statz update, or a discontinued-Statz update."""
    return (
        (bundle_is_complete(b)[0] and bundle_rows_valid(b))
        or (bundle_has_current_primary(b) and primary_rows_valid(b))
        or bundle_has_fresh_statz(b)
        or bundle_has_discontinued_statz_update(b)
    )


def previous_pred_definitions(bundle, previous):
    """The previous collection's Pred.gg game data when it may stand in for this one, else None.

    Same verified live version and official fingerprint (so no hotfix in between), same bracket and patch, a dated
    source, and a complete hero roster. A 'partial' collection qualifies once its hero kits are complete (the roster
    check): its remaining errors are rank-only pages (overview, items, counters) or a catalogue, which stays as it was (2.52.1). omeda.city, Pred.gg's former site, stopped
    updating its heroes.json and items.json before patch 1.17, so the last Pred.gg definitions beat that fallback.
    """
    current, prior = bundle['official'], previous['official']
    if current.get('status') != 'verified' or prior.get('status') != 'verified':
        return None
    live, old_live = current['live'], prior['live']
    if not live.get('fingerprint') or any(live.get(k) != old_live.get(k) for k in ('version', 'fingerprint')):
        return None
    game = previous.get('pred_game_data') or {}
    if previous['bracket']['segment'] != bundle['bracket']['segment'] or game.get('cohort', {}).get('patch') != live['version']:
        return None
    if game.get('status') not in ('ok', 'retained', 'partial') or set(game.get('heroes', {})) != set(bundle['heroes']):
        return None
    source = (previous.get('sources') or {}).get('pred_game_data') or {}
    if source.get('status') not in ('ok', 'retained', 'partial') or timestamp_age(source.get('fetched_at')) is None:
        return None
    return game


def retain_pred_partition(bundle, previous):
    """Reuse dated Pred records only for the identical verified patch and bracket.

    The operation is transactional. Fresh Statz/Omeda records are not replaced;
    previously collected Pred mechanics pass the existing official-field guards.
    Since 2.52.1 failed Pred.gg game data (kits, items, Eternals) is kept on its own when this collection's Pred.gg
    statistics are fresh or cannot be kept; statistics are retained only alongside it, never instead of fresh ones.
    """
    stats_failed = bundle.get('scoped_statistics', {}).get('status') == 'failed'
    if not previous or bundle.get('pred_game_data', {}).get('status') != 'failed':
        return False
    try:
        game = previous_pred_definitions(bundle, previous)
        if game is None:
            return False
        live, bracket = bundle['official']['live'], bundle['bracket']['segment']
        scoped = previous.get('scoped_statistics') or {}
        scoped_source = (previous.get('sources') or {}).get('pred_scoped') or {}
        # 2.53.3: a 'partial' previous cohort counts too. On 11 Oct 2026 Gold+ lost every Pred.gg row because its last
        # good collection (10 Oct) was partial (one cohort page failed, all five roles ok), while the other ranks kept theirs.
        # Its failed roles stay failed: their status travels with the retained cohort, and nothing fills them in.
        keep_stats = (stats_failed and scoped.get('bracket') == bracket and scoped.get('patch') == live['version']
                      and scoped.get('status') in ('ok', 'retained', 'partial') and bool(scoped.get('rows'))
                      and scoped_source.get('status') in ('ok', 'retained', 'partial') and timestamp_age(scoped_source.get('fetched_at')) is not None)
        staged = copy.deepcopy(bundle)
        attempted = iso(now_utc())
        for field, key in (('scoped_statistics', 'pred_scoped'), ('pred_game_data', 'pred_game_data')):
            if field == 'scoped_statistics' and not keep_stats:
                continue
            staged[field] = copy.deepcopy(previous[field])
            staged[field]['status'] = 'retained'
            staged[field]['attempted_at'] = attempted
            source = copy.deepcopy(previous['sources'][key])
            source.update(status='retained', attempted_at=attempted,
                note='Latest collection failed. Original source dates and observations retained; not a fresh sample.')
            staged['sources'][key] = source
        apply_pred_game_data(staged)
        prior_pred = (previous.get('retained_sources') or {}).get('pred') or {}
        pred_origin = prior_pred.get('collector') if previous['sources']['pred_game_data'].get('status') == 'retained' else (previous.get('collector') or {}).get('host')
        record = {'collector': pred_origin or 'unrecorded', 'patch': live['version'], 'bracket': bracket, 'attempted_at': attempted,
                  'mechanics_fetched_at': previous['sources']['pred_game_data']['fetched_at']}
        if keep_stats:
            record['statistics_fetched_at'] = previous['sources']['pred_scoped']['fetched_at']
        staged.setdefault('retained_sources', {})['pred'] = record
        if keep_stats:
            detail = ('Pred.gg could not be refreshed. Its original dated samples and mechanics are retained. '
                      'Other sources were collected independently; assembly time is not their shared fetch time.')
            if scoped.get('status') == 'partial':
                gaps = sorted(r for r, v in (scoped.get('roles') or {}).items() if (v or {}).get('status') == 'failed')
                detail += (' The retained collection was itself partial' + (' (' + ', '.join(gaps) + ' failed)' if gaps else '')
                           + '; what it lacked stays unavailable.')
        else:
            detail = ('Pred.gg kit, item and Eternal definitions could not be refreshed. The last Pred.gg definitions (fetched '
                      + str(record['mechanics_fetched_at']) + ') are retained with their original dates, not omeda.city\'s older text. '
                      + ('This collection\'s Pred.gg statistics are fresh.' if not stats_failed else 'Pred.gg statistics are unavailable in this collection.'))
        staged['errors'].append({'source': 'Pred.gg retained data', 'severity': 'error', 'detail': detail})
        bundle.clear(); bundle.update(staged)
        return True
    except (KeyError, IndexError, TypeError, ValueError) as error:
        bundle.setdefault('errors', []).append({'source': 'Pred.gg retention validation', 'severity': 'error', 'detail': str(error)})
        return False


def keep_previous_pred_definitions(bundle, out, previous):
    """In a partial Pred.gg collection, keep the previous Pred.gg kit of each hero whose kit page failed, and a missing
    item or Eternal catalogue, instead of omeda.city's older text (2.52.1). Fresh entries are never replaced; kept ones
    keep their original fetch date and are marked kept_from_previous. Returns what was kept."""
    if not previous or out.get('status') != 'partial':
        return []
    try:
        game = previous_pred_definitions(bundle, previous)
        if game is None or pred_definition_version(game.get('cohort') or {}) != pred_definition_version(out.get('cohort') or {}):
            return []
        kept = []
        for slug in sorted(set(bundle['heroes']) - set(out.get('heroes') or {})):
            entry = (game.get('heroes') or {}).get(slug)
            if entry and entry.get('data') and entry.get('fetched_at'):
                out.setdefault('heroes', {})[slug] = dict(copy.deepcopy(entry), kept_from_previous=True); kept.append(slug)
        for field in ('items_catalog', 'eternals_catalog'):
            if not (out.get(field) or {}).get('rows') and (game.get(field) or {}).get('rows'):
                out[field] = dict(copy.deepcopy(game[field]), kept_from_previous=True); kept.append(field)
        if kept:
            out.setdefault('errors', []).append({'source': 'Pred.gg kept definitions', 'severity': 'warning',
                'detail': 'Pages failed for ' + ', '.join(kept) + '. The previous Pred.gg definitions for them are kept with their '
                          'original fetch dates (same patch and hotfix), not omeda.city\'s older text.'})
        return kept
    except (KeyError, IndexError, TypeError, ValueError):
        return []


PRED_ROLE_KEEP_SECONDS = 30 * 3600   # the website's window for retained exact-patch Pred.gg observations


def keep_previous_pred_roles(bundle, previous, at=None):
    """In a partial Pred.gg collection, keep each failed role's rows from the previous collection of the identical cohort
    (patch, hotfix versions, rank, rating, ranked mode), at most 30 hours old, with their original dates (2.53.1). On 10
    Oct 2026 three role pages returned HTTP 500 and those roles' Meta tables were empty until the next good collection.
    Fresh roles are never replaced, a wholly failed collection is retain_pred_partition's, and sources are never pooled:
    a role with nothing to keep stays unavailable. The collection stays 'partial'. Returns the roles kept."""
    scoped = bundle.get('scoped_statistics') or {}
    if not previous or scoped.get('status') != 'partial':
        return []
    try:
        old = previous.get('scoped_statistics') or {}
        if history_cohort(old) != history_cohort(scoped):
            return []
        kept, dates = [], []
        for role in ROLES:
            mine, theirs = (scoped.get('roles') or {}).get(role) or {}, (old.get('roles') or {}).get(role) or {}
            if mine.get('status') != 'failed' or theirs.get('status') not in ('ok', 'retained') or not theirs.get('rows'):
                continue
            age = timestamp_age(theirs.get('fetched_at'), at)
            if age is None or age > PRED_ROLE_KEEP_SECONDS:
                continue
            block = copy.deepcopy(theirs)
            block.update(status='retained', kept_from_previous=True, error=mine.get('error'))
            scoped['roles'][role] = block
            scoped['rows'].extend(r for r in copy.deepcopy(theirs['rows'])
                                  if role in ((bundle['heroes'].get(r.get('slug')) or {}).get('roles_order') or []))
            kept.append(role); dates.append(theirs['fetched_at'])
        if kept:
            bundle.setdefault('errors', []).append({'source': 'Pred.gg kept role statistics', 'severity': 'warning',
                'detail': 'Pred.gg could not be read for ' + ', '.join(kept) + ' in this collection. Their rows from the previous '
                          'collection of the same patch and rank (fetched ' + ', '.join(sorted(set(dates))) + ') are kept with their '
                          'original dates; they are not a fresh sample.'})
        return kept
    except (AttributeError, KeyError, TypeError, ValueError):
        return []


def previous_pred_bundle(bracket):
    """The newest saved bundle for this bracket, preferring one that holds Pred.gg definitions (2.52.1), so a failed
    collection saved since does not hide the last good Pred.gg kits."""
    has_pred = lambda b: (b.get('pred_game_data') or {}).get('status') in ('ok', 'retained', 'partial') and (b.get('pred_game_data') or {}).get('heroes')
    return saved_bundle_preferring(bracket, has_pred)


def previous_guides_bundle(bracket):
    """The newest saved bundle for this bracket that holds community guides (2.54.0), chosen separately from the Pred.gg
    definitions so a collection whose Pred.gg pass failed still passes on its fresh guides."""
    return saved_bundle_preferring(bracket, lambda b: ((b.get('sources') or {}).get('community_builds') or {}).get('status')
                                   in ('ok', 'partial', 'retained') and b.get('community_builds'))


def saved_bundle_preferring(bracket, wanted):
    candidates = []
    for name in ('last_available_', 'last_successful_', 'last_primary_'):
        try:
            value = load_bundle(DATA_DIR / (name + bracket + '.json'))
            if isinstance(value, dict) and value.get('schema') == 3 and (value.get('bracket') or {}).get('segment') == bracket:
                age = timestamp_age(value.get('generated_at'))
                if age is not None: candidates.append((age, value))
        except Exception:   # a damaged saved file is skipped, never a reason every refresh fails
            pass
    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0])
    return next((value for _, value in candidates if wanted(value)), candidates[0][1])


KIT_FIELDS = ('key', 'display_name', 'image', 'cooldown', 'cost', 'game_description', 'menu_description')


def previous_kit_records(bracket):
    """The source kits (before review and Pred.gg) of the newest saved collection of this bracket, or None.

    {'heroes': {slug: [abilities]}, 'heroes_fetched_at': {slug: date}, 'omeda': [heroes.json entries] or [],
    'omeda_fetched_at': that collection's omeda.city date, 'omeda_collector': who fetched it}. A kit or source that
    collection itself kept keeps its original date and collector, so a repeated failure never makes old kits look newer. omeda.city stopped updating heroes.json before 1.17 (2.52.1),
    so its kits are the same text a day later; Statz-only kits (a hero not on omeda.city) come from that hero's page."""
    candidates = []
    for name in ('last_available_', 'last_successful_', 'last_primary_'):
        try:
            value = load_bundle(DATA_DIR / (name + bracket + '.json'))
            if isinstance(value, dict) and value.get('schema') == 3 and (value.get('bracket') or {}).get('segment') == bracket:
                age = timestamp_age(value.get('generated_at'))
                if age is not None: candidates.append((age, value))
        except Exception:   # a damaged saved file is skipped
            pass
    for _, value in sorted(candidates, key=lambda pair: pair[0]):
        try:
            records = source_records_before_review(value)
        except (KeyError, IndexError, TypeError, ValueError, AttributeError):
            continue
        heroes = {slug: [{k: a.get(k) for k in KIT_FIELDS} for a in h.get('abilities') or [] if isinstance(a, dict)]
                  for slug, h in (records.get('heroes') or {}).items() if isinstance(h, dict) and h.get('abilities')}
        if not heroes:
            continue
        source = (value.get('sources') or {}).get('omeda_heroes') or {}
        omeda = []
        if source.get('status') in ('ok', 'retained') and timestamp_age(source.get('fetched_at')) is not None:
            for slug, h in records['heroes'].items():
                o = h.get('omeda') if isinstance(h, dict) else None
                if isinstance(o, dict) and o.get('id') is not None and heroes.get(slug):
                    omeda.append({'id': o['id'], 'slug': slug, 'name': o.get('name'), 'display_name': h.get('display_name'),
                                  'roles': o.get('roles') or [], 'classes': o.get('classes') or h.get('classes') or [],
                                  'image': o.get('image'), 'abilities': copy.deepcopy(heroes[slug])})
        kept_omeda = ((value.get('retained_sources') or {}).get('omeda') or {}).get('collector') if source.get('status') == 'retained' else None
        return {'heroes': heroes, 'omeda': omeda,
                'heroes_fetched_at': {slug: records['heroes'][slug].get('kit_kept_from_previous') or value['generated_at'] for slug in heroes},
                'omeda_fetched_at': source.get('fetched_at') if omeda else None,
                'omeda_collector': (kept_omeda or (value.get('collector') or {}).get('host') or 'unrecorded') if omeda else None}
    return None


def previous_omeda_items(bracket):
    """The omeda.city item list of the newest saved collection of this bracket that read or kept it, or None.

    {'items': [items.json rows], 'fetched_at': that list's own date, 'collector': who fetched it}. Rebuilt from the
    saved item index (omeda_items) and, for effects, the saved items that came from items.json. A list that collection
    itself kept keeps its original date and collector, so a repeated failure never makes old items look newer
    (Muse review of PR #241, audit F10)."""
    candidates = []
    for name in ('last_available_', 'last_successful_', 'last_primary_'):
        try:
            value = load_bundle(DATA_DIR / (name + bracket + '.json'))
            if isinstance(value, dict) and value.get('schema') == 3 and (value.get('bracket') or {}).get('segment') == bracket:
                age = timestamp_age(value.get('generated_at'))
                if age is not None: candidates.append((age, value))
        except Exception:   # a damaged saved file is skipped
            pass
    for _, value in sorted(candidates, key=lambda pair: pair[0]):
        # A saved file whose records are not objects is damaged and skipped, like one that is not JSON.
        kept = value.get('retained_sources') or {}
        if not all(isinstance(v, dict) for v in (value.get('sources') or {}, kept, value.get('collector') or {})) \
                or not all(isinstance(v, dict) for v in ((value.get('sources') or {}).get('omeda_items') or {}, kept.get('omeda_items') or {})):
            continue
        source = (value.get('sources') or {}).get('omeda_items') or {}
        index = value.get('omeda_items')
        if source.get('status') not in ('ok', 'retained') or source.get('offline') or timestamp_age(source.get('fetched_at')) is None or not isinstance(index, dict):
            continue
        saved = value.get('items') if isinstance(value.get('items'), dict) else {}
        rows, ids = [], set()
        for key, entry in index.items():
            if not isinstance(entry, dict):
                continue
            # Saved JSON turned each whole-number id into its digits. Only those digits become a number again: "01"
            # and "²" passed str.isdigit(), so "01" collided with "1" and int("²") stopped the retention (Codex
            # verify of PR #241, VERIFY-4 f). Any other text stays the text id it was, and a repeated id keeps
            # its first row.
            item_id = int(key) if isinstance(key, str) and re.fullmatch(r'0|[1-9][0-9]*', key) else key
            if item_id in ids:
                continue
            row = {'id': item_id, **{k: entry.get(k) for k in ('display_name', 'slug', 'image', 'slot_type', 'total_price', 'rarity', 'build_paths', 'requirements', 'stats')}}
            kept = saved.get(entry.get('slug')) if isinstance(entry.get('slug'), str) else None
            if isinstance(kept, dict) and kept.get('source') == 'omeda.city/items.json':
                row['effects'] = [{'name': e.get('name'), 'active': e.get('active'), 'cooldown': e.get('cooldown'), 'condition': e.get('condition'),
                                   'menu_description': e.get('text')} for e in (kept['effects'] if isinstance(kept.get('effects'), list) else []) if isinstance(e, dict)]
            if omeda_item_id_ok(row['id']) and isinstance(row['slug'], str) and row['slug'] and isinstance(row['display_name'], str) and row['display_name']:
                rows.append(row); ids.add(item_id)
        if not rows:
            continue
        kept_by = ((value.get('retained_sources') or {}).get('omeda_items') or {}).get('collector') if source.get('status') == 'retained' else None
        return {'items': rows, 'fetched_at': source['fetched_at'],
                'collector': kept_by or (value.get('collector') or {}).get('host') or 'unrecorded'}
    return None


def keep_previous_kits(bundle, bracket):
    """A hero with no kit in this collection (no omeda.city entry and its Statz page failed) keeps its kit from the
    previous collection, marked kit_kept_from_previous with that collection's date, instead of failing the rank.
    Returns the slugs kept (2.53.2)."""
    missing = [slug for slug, h in bundle.get('heroes', {}).items() if not h.get('abilities')]
    previous = previous_kit_records(bracket) if missing else None
    kept = []
    for slug in missing:
        abilities = (previous or {}).get('heroes', {}).get(slug)
        if not abilities:
            continue
        h = bundle['heroes'][slug]
        h['abilities'] = copy.deepcopy(abilities)
        h['kit_kept_from_previous'] = previous['heroes_fetched_at'][slug]
        for a in h['abilities']:
            a['text'] = clean_text(a.get('menu_description') or a.get('game_description'))
            a['game_text'] = clean_text(a.get('game_description'))
        try:
            h['tags'], h['tag_evidence'] = derive_tags(h); h['tags_source'] = 'kit kept from the previous collection'
        except Exception:
            pass
        kept.append(slug)
    if kept:
        bundle.setdefault('errors', []).append({'source': 'Hero kits', 'severity': 'warning',
            'detail': 'No kit was collected this time for ' + ', '.join((bundle['heroes'][s].get('display_name') or s) + ' (kit from ' + bundle['heroes'][s]['kit_kept_from_previous'] + ')' for s in kept) +
                      '; those kits are kept from an earlier collection with their original date. Pred.gg kits replace them where collected.'})
    return kept


def collect_bundle(settings, progress=lambda s: None, fixture_dir=None):
    started = time.perf_counter(); bracket = settings['bracket']; ABORT.clear()
    tier_error=None; retained=None; tier_attempt=iso(now_utc())
    discontinued_after = statz_discontinued_after(bracket)
    if discontinued_after:
        disc_msg = 'statz.gg discontinued %s+ after Patch %s; skipping Statz collection for %s.' % (bracket.capitalize(), discontinued_after, bracket)
        log(disc_msg); progress(disc_msg)
    else:
        progress('Loading Statz tier list and Omeda kits; official verification follows…')
    def get_tier():
        if fixture_dir:
            raw = (Path(fixture_dir) / 'tierlist.html').read_text(encoding='utf-8'); sec = 0
        else: raw, _, sec = http_get(statz_tierlist_url(bracket))
        parsed = statz_parse_tierlist(raw, bracket)
        if parsed.get('bracket_label', '').lower().rstrip('+') != bracket:
            raise ValueError('Statz tier list: rank bracket did not match requested ' + bracket)
        if not parsed['rows']:
            raise StatzParseError('Statz tier list for %s has 0 rows (low sample size on statz.gg)' % bracket)
        return parsed, {'fetched_at':iso(now_utc()), 'secs':sec, 'offline':bool(fixture_dir)}
    omeda_meta = {'fetched_at':iso(now_utc())}
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        ft = ex.submit(get_tier) if not discontinued_after else None
        fh = ex.submit(omeda_fetch_heroes) if not fixture_dir else None
        fi = ex.submit(omeda_fetch_items) if not fixture_dir else None
        fs = ex.submit(statz_fetch_items) if not fixture_dir and not discontinued_after else None
        if discontinued_after:
            retained = retained_statz_bundle(bracket, include_discontinued=True)
            tier = {'rows': [],
                    'patch': retained['patch'] if retained else None,
                    'bracket_label': retained['bracket']['label'] if retained else bracket.capitalize() + '+'}
            tier_meta = {'fetched_at': None, 'secs': None, 'offline': bool(fixture_dir)}
            targets = []
        else:
            # Tier rows determine the only allowed hero-page URLs.
            try: tier, tier_meta = ft.result()
            except Exception as e:
                tier_error=type(e).__name__+': '+str(e)
                retained=retained_statz_bundle(bracket) if not fixture_dir else None
                tier={'rows':copy.deepcopy(retained['tier_list']) if retained else [],
                    'patch':retained['patch'] if retained else None,
                    'bracket_label':retained['bracket']['label'] if retained else bracket.capitalize() + '+'}
                tier_meta={'fetched_at':None,'secs':None}
                progress('Statz tier list unavailable; continuing official, Omeda and Pred.gg checks…')
            targets = [(r['slug'],r['role'],r['build_path']) for r in tier['rows']] if not tier_error else []
            progress('Loading %d Statz hero/role pages; other panels stay usable…' % len(targets))
        pullstart = time.perf_counter()
        pages = statz_pull_hero_pages(targets, bracket, settings['concurrency'], Path(fixture_dir) if fixture_dir else None) if targets else {}
        pull = {'fetched_at': None if discontinued_after else iso(now_utc()), 'secs':round(time.perf_counter()-pullstart,2), 'offline':bool(fixture_dir)}
        if fixture_dir:
            kits=json.loads((Path(fixture_dir)/'omeda_heroes.json').read_text(encoding='utf-8'))
            omitems=json.loads((Path(fixture_dir)/'omeda_items.json').read_text(encoding='utf-8'))
            official={'status':'unverified','error':'Fixture validation; no live patch check.'}; omeda_meta['offline']=True
        else:
            try: kits, omeda_meta['heroes_secs'] = fh.result()
            except Exception as e:
                kits=[]; omeda_meta['heroes_error']=str(e)
                previous_kits=previous_kit_records(bracket)
                if previous_kits and previous_kits['omeda']:
                    kits=previous_kits['omeda']; omeda_meta['heroes_retained']={'fetched_at':previous_kits['omeda_fetched_at'],'collector':previous_kits['omeda_collector']}
            try: omitems, omeda_meta['items_secs'] = fi.result()
            except Exception as e:
                omitems=None; omeda_meta['items_error']=str(e)
                previous_items=previous_omeda_items(bracket)
                if previous_items:
                    omitems=previous_items['items']; omeda_meta['items_retained']={'fetched_at':previous_items['fetched_at'],'collector':previous_items['collector']}
            progress('Verifying official patch notes and supporting history…')
            try: official=fetch_official(force_history=settings.get('force_history_refresh',False))
            except Exception as e: official={'status':'failed','error':str(e),'checked_at':iso(now_utc()),'index_url':OFFICIAL_INDEX}
    progress('Validating samples, applying reviewed official corrections and generating bundle…')
    bundle=build_bundle(tier,tier_meta,pages,kits,omitems,omeda_meta,settings,bracket,pull)
    if fs is not None:
        try: attach_statz_items(bundle,fs.result())
        except Exception as e: attach_statz_items(bundle,error=type(e).__name__+': '+str(e))
    present={norm_key(v.get('name') or k) for k,v in bundle['items'].items()}
    for item in omitems or []:
        slug=item.get('slug')
        if slug and slug not in bundle['items'] and norm_key(item.get('display_name')) not in present:
            bundle['items'][slug]={'name':item.get('display_name'), 'total_price':item.get('total_price'),
                'stats':item.get('stats') or {}, 'effects':[{'name':e.get('name'),'active':e.get('active'),
                'cooldown':e.get('cooldown'),**{to:clean_text(e[k] if isinstance(e.get(k),str) else '') for to,k in (('condition','condition'),('text','menu_description'))}}
                for e in (item['effects'] if isinstance(item.get('effects'),list) else []) if isinstance(e,dict)],
                'source':'omeda.city/items.json', 'image_url':urllib.parse.urljoin(OMEDA_BASE,item['image']) if item.get('image') and isinstance(item['image'],str) else None}
    # Keep the complete Omeda roster even if all Statz detail pages fail.
    for o in kits:
        if o['slug'] not in bundle['heroes']:
            roles=[r for r in (omeda_role_normalize(x) for x in o.get('roles',[])) if r]
            bundle['heroes'][o['slug']]={'slug':o['slug'],'display_name':o['display_name'],'omeda':{'id':o['id'],'image':o.get('image'),'roles':roles},
                'roles_order':roles,'roles':{r:{'status':'unavailable','error':'No Statz sample in this bracket.'} for r in roles},
                'abilities':copy.deepcopy(o.get('abilities',[])),'classes':o.get('classes',[]),'statz_roles':[], 'tier_roles':[]}
    if discontinued_after:attach_discontinued_statz(bundle,retained,discontinued_after,tier_attempt)
    elif tier_error:attach_retained_statz(bundle,retained,tier_error,tier_attempt)
    if omeda_meta.get('heroes_retained'):
        # Like the Statz and Pred.gg partitions, retained omeda.city kits name who fetched them (2.53.2).
        bundle.setdefault('retained_sources',{})['omeda']={'collector':omeda_meta['heroes_retained']['collector'],
            'fetched_at':omeda_meta['heroes_retained']['fetched_at'],'attempted_at':omeda_meta['fetched_at']}
    if omeda_meta.get('items_retained'):
        bundle.setdefault('retained_sources',{})['omeda_items']={'collector':omeda_meta['items_retained']['collector'],
            'fetched_at':omeda_meta['items_retained']['fetched_at'],'attempted_at':omeda_meta['fetched_at']}
    if not fixture_dir:keep_previous_kits(bundle,bracket)
    enrich_bundle(bundle,official)
    if not fixture_dir:
        previous_pred=previous_pred_bundle(bracket)
        progress('Checking current-patch Pred.gg community guides…')
        attach_community_builds(bundle,previous_guides_bundle(bracket))
        api_fetch=pred_source_fetch()
        pred_pages=PredPages(force=settings.get("force_history_refresh",False),fetch=api_fetch,
                             paused_reason=settings.get('pred_collection_paused_reason'))
        attach_scoped_statistics(bundle,progress,pages=pred_pages)
        attach_pred_page_statistics(bundle,progress,pages=pred_pages)
        keep_previous_pred_roles(bundle,previous_pred)
        attach_pred_game_data(bundle,progress,pages=pred_pages,previous=previous_pred)
        note_pred_api_health(bundle,api_fetch)
        retain_pred_partition(bundle, previous_pred)
        patch_support.apply(bundle, json.loads(guidance_packet_path().read_text(encoding='utf8')), validate_guidance_packet, clean_text, derive_capabilities)
    if official.get('status')!='verified': bundle['errors'].append({'source':'Official Predecessor patch notes','severity':'error','detail':official.get('error','Unverified')})
    bundle['timings']={'cold_refresh_secs':round(time.perf_counter()-started,2),'hero_pages_secs':pull['secs']}
    if not fixture_dir:
        if discontinued_after:
            bundle['changes']={'status':'unavailable','reason':'statz.gg stopped publishing %s+ after Patch %s; no new Statz snapshot was written.'%(bracket.capitalize(),discontinued_after)}
        elif not tier_error:
            _, snap=write_snapshot(tier,bracket,now_utc()); bundle['changes']=compute_changes(snap,bracket)
        else:bundle['changes']={'status':'unavailable','reason':'No new Statz tier collection; no Statz snapshot was written.'}
        attach_scoped_history(bundle)
        bundle['timings']['cold_refresh_secs']=round(time.perf_counter()-started,2)
    else: bundle['changes']={}; bundle['offline']=True
    bundle['generated_at']=iso(now_utc())
    return bundle


def json_script(value):
    return json.dumps(value, ensure_ascii=False, separators=(',',':')).replace('<','\\u003c').replace('\u2028','\\u2028').replace('\u2029','\\u2029')


def render_html(bundle, config=None):
    app_config=config or {'mode':'export','tool_version':VERSION}
    pwa_head=('''<link rel="manifest" href="app.webmanifest">\n<link rel="icon" type="image/png" sizes="192x192" href="assets/app-icon-192.png">\n<link rel="apple-touch-icon" href="assets/app-icon-192.png">\n<link rel="preload" href="assets/fonts/barlow-400.woff2" as="font" type="font/woff2" crossorigin>\n<link rel="preload" href="assets/fonts/barlow-700.woff2" as="font" type="font/woff2" crossorigin>\n<link rel="preload" href="assets/fonts/saira-condensed-800.woff2" as="font" type="font/woff2" crossorigin>'''
              if app_config.get('mode')=='static' else '')
    # Visor colours read a local file, so only the loopback app's own pages carry them; every other mode gets nothing.
    # Replaced last: the look's values then cannot collide with a later placeholder, and the template's own
    # __LOCAL_HEAD__ in <head> precedes any bundle text.
    local_head=visor_look_head() if app_config.get('mode')=='local' else ''
    return (UI_TEMPLATE.read_text(encoding='utf-8').replace('__TOOL_VERSION__',VERSION,1).replace('__PWA_HEAD__',pwa_head,1)
            .replace('__BUNDLE_JSON__',json_script(bundle),1)
            .replace('__APP_CONFIG__',json_script(app_config),1)
            .replace('__UI_JS__',(TOOL_DIR/'ui.js').read_text(encoding='utf-8').replace('// START CLIENT','\n'.join((TOOL_DIR/name).read_text(encoding='utf-8') for name in ('mobile.js','companion_state.js','recommendation_view.js','skill_guide.js','companion_simple.js'))+'\n// START CLIENT',1),1)
            .replace('__MOBILE_CSS__',(TOOL_DIR/'mobile.css').read_text(encoding='utf-8')+'\n'+(TOOL_DIR/'companion_simple.css').read_text(encoding='utf-8'),1)
            .replace('__BROADCAST_CSS__',(TOOL_DIR/'broadcast.css').read_text(encoding='utf-8'),1)   # the look (2.49.0), last so it wins
            .replace('__ENGINE_JS__',(TOOL_DIR/'engine.js').read_text(encoding='utf-8'),1)
            .replace('__LOCAL_HEAD__',local_head,1))


def render(bundle, out_path=None):
    path=out_path or OUT_HTML; atomic_write(path,render_html(bundle)); return path


def review_saved_sources(bundle):
    """Apply this release's review to retained source records, without a fresh-data claim.

    No files are written, observations are untouched and all fetch dates survive.
    Complete or validated independent-source bundles with a raw-source audit
    trail support replay. Retained source partitions keep their status and dates.
    """
    saved=copy.deepcopy(bundle)
    repair_pred_text_labels(saved)
    repaired=copy.deepcopy(saved)
    repair_statz_item_conditions(repaired)
    # The content decides, not the record: a repair that an earlier review already recorded must still be kept.
    reviewed=replay_saved_review(bundle if repaired==bundle else repaired,saved)
    if reviewed is not bundle:repair_statz_item_conditions(reviewed)   # the last writer cannot leave a split behind
    return reviewed


def replay_saved_review(bundle, saved):
    """The review step of review_saved_sources, on a bundle whose saved source text is already repaired. A full
    replay unwinds `saved`, the text as it was read, so that each recorded source value meets its own other half."""
    packet_path=guidance_packet_path()
    packet=json.loads(packet_path.read_text(encoding='utf8')) if packet_path.exists() else {}
    build_pass=packet.get('guidance',{}).get('build_patch_review')
    # 2.44.0: a changed reviewed packet is re-applied in full (grades, builds, notes) at publication, so a merged
    # review is visible at the next publication instead of the next collection. Source dates are unchanged.
    pred = bundle.get('pred_game_data')
    full_possible = isinstance(pred,dict) and bool(pred.get('heroes')) and bundle_is_publishable(bundle)
    if full_possible and (bundle.get('tool_version')!=VERSION or bundle.get('guidance_fingerprint')!=guidance_fingerprint()):
        try:
            return full_review_replay(saved)
        except (ValueError,KeyError,TypeError,AttributeError) as error:
            # A replay that cannot validate never blocks publication; the bundle keeps the review it was collected with.
            log('Review replay skipped for '+str((bundle.get('bracket') or {}).get('segment'))+': '+str(error)[:200])
    if build_pass and bundle.get('official',{}).get('live',{}).get('version')==build_pass['patch'] and bundle_is_publishable(bundle) and (bundle.get('guidance',{}).get('build_patch_review')!=build_pass or bundle.get('guidance',{}).get('builds')!=packet['guidance']['builds']):
        # Editorial-only replay also works when optional Pred.gg is absent. No raw
        # source reconstruction, fresh-fetch claim or observation update is needed.
        b=copy.deepcopy(bundle)
        patch_support.prepare(b)
        try:
            validate_guidance_packet(packet,b)
        except (ValueError,KeyError,TypeError,AttributeError) as error:
            # As with the full replay above, a bundle the packet cannot validate against keeps the review it has (21 Dec 2026).
            log('Build review replay skipped for '+str((bundle.get('bracket') or {}).get('segment'))+': '+str(error)[:200])
            return bundle
        b.setdefault('guidance',{})['builds']=copy.deepcopy(packet['guidance']['builds'])
        b['guidance']['build_patch_review']=copy.deepcopy(build_pass)
        # A replayed plan's role is selectable, as after a fresh collection; no sample is created.
        add_planning_roles(b, packet, 'build review ' + build_pass['patch'], 'saved sources')
        b['tool_version']=VERSION
        patch_support.apply(b, packet, validate_guidance_packet, clean_text, derive_capabilities)
        b['saved_build_review']={'reviewed_at':build_pass['reviewed_at'],'patch':build_pass['patch'],
            'applied_at':iso(now_utc()),'note':'Build-only editorial update. Statistical dates, patch labels and all other strategy review dates are unchanged.'}
        return b
    return bundle


# Notices that enrich_bundle itself creates; a replay drops the previous ones so they are re-created, never duplicated (2.44.0).
ENRICHMENT_NOTICE_SOURCES={'Official correction review','Official definition review','Statz build definitions'}


def full_review_replay(bundle):
    b=source_records_before_review(bundle)
    b['errors']=[e for e in b.get('errors',[]) if e.get('source') not in ENRICHMENT_NOTICE_SOURCES]
    enrich_bundle(b,b['official'])
    apply_pred_game_data(b)
    # As in a fresh collection, the same-patch supplement runs again after the Pred.gg pass, so its corrections see the
    # loadout rows only Pred.gg supplies (3 Oct 2026: Peal and Hellfire Strikes read "source field missing" otherwise).
    patch_support.apply(b, json.loads(guidance_packet_path().read_text(encoding='utf8')), validate_guidance_packet, clean_text, derive_capabilities)
    b['tool_version']=VERSION
    b['guidance_fingerprint']=guidance_fingerprint()
    b['saved_source_review']={'from_version':bundle.get('tool_version'),'review_version':VERSION,
        'applied_at':iso(now_utc()),'data_generated_at':bundle['generated_at'],
        'note':'Current local review applied to retained source records. No source was fetched or reverified by this step.'}
    return b


def cached_rows_usable(path,b):
    """A saved success or latest bundle is restored only if its rows validate. Pre-schema-3 caches keep
    their existing legacy handling (they are shown as legacy data, never as current)."""
    if not isinstance(b,dict):return False
    if b.get('schema')!=3:return True
    if path.name.startswith('last_successful_'):return collection_verdict(b)[0]
    if path.name.startswith('last_primary_'):return bundle_has_current_primary(b) and primary_rows_valid(b)
    if path==LATEST_BUNDLE:return collection_verdict(b)[0] or bundle_is_publishable(b)
    return True


def read_cached(bracket=None):
    choices=[DATA_DIR/(name+bracket+'.json') for name in ('last_successful_', 'last_primary_', 'last_available_')] if bracket else []
    choices.append(LATEST_BUNDLE)
    # Newest useful collection wins. Full success and partial primary remain separate files.
    def collection_age(path):
        try:
            b=load_bundle(path)
            if path.name.startswith('last_primary_') and not bundle_has_current_primary(b):return float('inf')
            if path.name.startswith('last_available_') and not bundle_is_publishable(b):return float('inf')
            if not cached_rows_usable(path,b):return float('inf')
            age=timestamp_age(b.get('generated_at'))
            return age if age is not None else float('inf')
        except Exception:return float('inf')   # a damaged saved file is skipped, never a reason the app cannot start
    for path in sorted(choices,key=collection_age):
        if path.exists():
            try:
                raw=load_bundle(path)
                if path.name.startswith('last_primary_') and not bundle_has_current_primary(raw):continue
                if path.name.startswith('last_available_') and not bundle_is_publishable(raw):continue
                if not cached_rows_usable(path,raw):
                    log('Saved data in '+path.name+' failed validation and was not used.');continue
                b=review_saved_sources(raw)
                if not bracket or b.get('bracket',{}).get('segment')==bracket:
                    b['session_notice']='Saved data from '+b.get('generated_at','an unknown time')+'. A live refresh is required for this opening.'
                    b['cache']={'used':True,'file':path.name}
                    if str(b.get('guidance',{}).get('status','')).startswith('reviewed'):
                        b['guidance']['status']='reviewed for saved patch; live check pending'
                    if b.get('schema')!=3:
                        b['legacy']=True; b['pairs']=[]
                        for h in b.get('heroes',{}).values():
                            h['capabilities'],h['capability_evidence']=derive_capabilities(h)
                    return b
            except Exception as e: log('Cache unavailable: '+str(e))
    return None


# ============================================================================
# 12b. VISOR COLOURS (local Windows app only; hosted pages never read files)
# ============================================================================
# The Visor desktop HUD writes %LOCALAPPDATA%\VisorHost\look.json whenever its
# theme changes (schema 1: style, palette, glass, calm and five #RRGGBB colours).
# The loopback app validates that file strictly and derives only the dark
# theme's brand and surface tokens from its accent and tint. Surfaces take the
# tint's hue but keep the app's own luminance ladder, so every text, evidence,
# status, gold and tier colour keeps at least the contrast it was reviewed at.
# Brand colours are lifted in lightness until they pass WCAG AA on every derived
# surface. A missing, stale or malformed file means the normal look, silently.
# render_html inlines visor_look.js for mode 'local' only: the static site,
# exports and the shared server never include it or read the file.

VISOR_LOOK_ENV = 'PREDECESSOR_META_VISOR_LOOK_FILE'   # test-only: read this file instead of the Visor's own
VISOR_LOOK_MAX_BYTES = 16384
VISOR_LOOK_FUTURE_SECONDS = 600   # an 'updated' time further ahead than this cannot be trusted
VISOR_STYLES = ('orbit', 'nebula', 'cockpit')
VISOR_GLASS = ('ghost', 'clear', 'light', 'medium', 'solid')
VISOR_COLOURS = ('accent', 'text', 'muted', 'warn', 'tint')
VISOR_HEX = re.compile(r'#[0-9A-Fa-f]{6}')
VISOR_PALETTE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,39}')
VISOR_UPDATED = re.compile(r'([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})(?:\.[0-9]{1,9})?(?:Z|\+00:00)')
# The dark :root values in ui.html that a look may replace; tests/test_static_visor_look.py keeps them in step.
VISOR_DARK_DEFAULTS = {
    '--bg': '#07080d', '--rail': '#0b0d14', '--surface': '#11141e', '--surface-2': '#171b28', '--surface-3': '#202637',
    '--inset': '#0c0f17', '--line': '#282f42', '--line-strong': '#3d4660', '--control-line': '#6b7896',
    '--control-hover': '#8591ad', '--brand': '#35d6ff', '--brand-hover': '#86e8ff', '--brand-ink': '#00161f',
    '--brand-text': '#62e0ff', '--brand-tint': '#0b2733', '--brand-line': '#1fa9d1',
    '--hero-wash': 'linear-gradient(120deg,#0f2a3d 0%,#0e1422 55%,#11141e 100%)'}
VISOR_BACKGROUNDS = ('--bg', '--rail', '--surface', '--surface-2', '--surface-3', '--inset')
VISOR_LINES = ('--line', '--line-strong', '--control-line', '--control-hover')
VISOR_BRAND = ('--brand', '--brand-hover', '--brand-ink', '--brand-text', '--brand-tint', '--brand-line', '--hero-wash')
VISOR_TOKENS = VISOR_BACKGROUNDS + VISOR_LINES + VISOR_BRAND
VISOR_WASH = re.compile(r'linear-gradient\(120deg,(#[0-9a-f]{6}) 0%,(#[0-9a-f]{6}) 55%,(#[0-9a-f]{6}) 100%\)')
VISOR_TEXT_AA, VISOR_GRAPHIC_AA = 4.5, 3.0
_visor_cache = {}   # file path -> ((path, mtime_ns, size), (look, updated time, tokens) or None when invalid)


def _srgb_to_linear(channel):
    c = channel / 255.0
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def _linear_to_srgb(v):
    v = min(1.0, max(0.0, v))
    return 12.92 * v if v <= 0.0031308 else 1.055 * v ** (1 / 2.4) - 0.055


def _linear_rgb(value):
    return [_srgb_to_linear(int(value[i:i + 2], 16)) for i in (1, 3, 5)]


def relative_luminance(value):
    """WCAG 2 relative luminance of a #rrggbb colour."""
    r, g, b = _linear_rgb(value)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast_ratio(a, b):
    """WCAG 2 contrast ratio of two #rrggbb colours, from 1 to 21."""
    high, low = sorted((relative_luminance(a), relative_luminance(b)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def oklch(value):
    """OKLCH lightness (0-1), chroma and hue in degrees of a #rrggbb colour."""
    r, g, b = _linear_rgb(value)
    l = (0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b) ** (1 / 3)
    m = (0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b) ** (1 / 3)
    s = (0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b) ** (1 / 3)
    lightness = 0.2104542553 * l + 0.7936177850 * m - 0.0040720468 * s
    a_axis = 1.9779984951 * l - 2.4285922050 * m + 0.4505937099 * s
    b_axis = 0.0259040371 * l + 0.7827717662 * m - 0.8086757660 * s
    return lightness, math.hypot(a_axis, b_axis), math.degrees(math.atan2(b_axis, a_axis)) % 360


def _oklch_to_linear(lightness, chroma, hue):
    a_axis, b_axis = chroma * math.cos(math.radians(hue)), chroma * math.sin(math.radians(hue))
    l = (lightness + 0.3963377774 * a_axis + 0.2158037573 * b_axis) ** 3
    m = (lightness - 0.1055613458 * a_axis - 0.0638541728 * b_axis) ** 3
    s = (lightness - 0.0894841775 * a_axis - 1.2914855480 * b_axis) ** 3
    return (4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s,
            -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s,
            -0.0041960863 * l - 0.7034186147 * m + 1.7076147010 * s)


def oklch_hex(lightness, chroma, hue):
    """#rrggbb of an OKLCH colour; chroma outside sRGB is reduced at the same lightness and hue."""
    lightness = min(1.0, max(0.0, lightness))
    inside = lambda rgb: all(-1e-7 <= v <= 1 + 1e-7 for v in rgb)
    rgb = _oklch_to_linear(lightness, chroma, hue)
    if not inside(rgb):
        low, high, rgb = 0.0, chroma, _oklch_to_linear(lightness, 0.0, hue)
        for _ in range(30):
            middle = (low + high) / 2
            candidate = _oklch_to_linear(lightness, middle, hue)
            if inside(candidate): low, rgb = middle, candidate
            else: high = middle
    return '#' + ''.join('%02x' % round(_linear_to_srgb(v) * 255) for v in rgb)


def _visor_at_luminance(target, chroma, hue, below):
    """The colour of this hue (chroma up to the given one) whose luminance is closest to target without going
    above it (below=True, surfaces) or under it (lines). WCAG contrast depends only on luminance, so a surface
    that keeps its luminance keeps every pairing's contrast."""
    low, high = 0.0, 1.0
    for _ in range(32):
        middle = (low + high) / 2
        if relative_luminance(oklch_hex(middle, chroma, hue)) <= target: low = middle
        else: high = middle
    return oklch_hex(low if below else high, chroma, hue)


def derive_visor_tokens(look):
    """The dark theme's brand and surface tokens for a validated look. Nothing else is ever derived."""
    _, tint_chroma, tint_hue = oklch(look['tint'])
    # The tint gives surfaces their hue; they are never much more colourful than the app's own navy.
    colourfulness = min(1.25, tint_chroma / oklch(VISOR_DARK_DEFAULTS['--bg'])[1])
    tokens = {}
    for name in VISOR_BACKGROUNDS + VISOR_LINES:
        default = VISOR_DARK_DEFAULTS[name]
        tokens[name] = _visor_at_luminance(relative_luminance(default), oklch(default)[1] * colourfulness, tint_hue,
                                           below=name in VISOR_BACKGROUNDS)
    accent_lightness, accent_chroma, accent_hue = oklch(look['accent'])

    def brand_ground(default):   # brand-tinted background or ink: the accent's hue at the default's luminance or darker
        return _visor_at_luminance(relative_luminance(default), min(oklch(default)[1], accent_chroma), accent_hue, below=True)

    tokens['--brand-tint'] = brand_ground(VISOR_DARK_DEFAULTS['--brand-tint'])
    wash = [brand_ground(stop) for stop in VISOR_WASH.fullmatch(VISOR_DARK_DEFAULTS['--hero-wash']).groups()[:2]]
    tokens['--hero-wash'] = 'linear-gradient(120deg,%s 0%%,%s 55%%,%s 100%%)' % (wash[0], wash[1], tokens['--surface'])
    tokens['--brand-ink'] = ink = brand_ground(VISOR_DARK_DEFAULTS['--brand-ink'])
    grounds = [tokens[name] for name in VISOR_BACKGROUNDS] + [tokens['--brand-tint']] + wash

    def lifted(start, passes):   # the least lightness at or above start that passes; lighter only helps on dark grounds
        lightness = start
        while lightness < 1.0:
            value = oklch_hex(lightness, accent_chroma, accent_hue)
            if passes(value): return value
            lightness += 0.005
        return '#ffffff'

    on_grounds = lambda value, ratio: all(contrast_ratio(value, ground) >= ratio for ground in grounds)
    fill = lambda value: on_grounds(value, VISOR_GRAPHIC_AA) and contrast_ratio(value, ink) >= VISOR_TEXT_AA
    tokens['--brand'] = brand = lifted(accent_lightness, fill)
    brand_lightness = oklch(brand)[0]
    hover = oklch_hex(brand_lightness + 0.06, accent_chroma, accent_hue)
    if brand_lightness + 0.06 > 0.97 or hover == brand:   # already near white: hover darkens instead, still passing
        hover = lifted(max(0.0, brand_lightness - 0.06), fill)
    tokens['--brand-hover'] = hover
    tokens['--brand-text'] = lifted(accent_lightness, lambda value: on_grounds(value, VISOR_TEXT_AA))
    tokens['--brand-line'] = lifted(max(0.0, brand_lightness - 0.12), lambda value: on_grounds(value, VISOR_GRAPHIC_AA))
    return {name: tokens[name] for name in VISOR_TOKENS}


def validate_visor_look(raw):
    """(look, updated time) for a schema-1 look, or ValueError. Only known fields with checked values come out:
    enums from fixed lists, colours as lower-case #rrggbb, a bounded palette id. Unknown fields are dropped."""
    if not isinstance(raw, dict): raise ValueError('The look must be a JSON object')
    if type(raw.get('schema')) is not int or raw['schema'] != 1: raise ValueError('Unsupported look schema')
    updated = raw.get('updated')
    match = VISOR_UPDATED.fullmatch(updated) if isinstance(updated, str) else None
    if not match: raise ValueError('updated must be an ISO-8601 UTC time')
    stamp = dt.datetime.strptime(match.group(1), '%Y-%m-%dT%H:%M:%S').replace(tzinfo=dt.timezone.utc)
    if raw.get('style') not in VISOR_STYLES: raise ValueError('Unknown style')
    if raw.get('glass') not in VISOR_GLASS: raise ValueError('Unknown glass')
    if type(raw.get('calm')) is not bool: raise ValueError('calm must be true or false')
    if not isinstance(raw.get('palette'), str) or not VISOR_PALETTE.fullmatch(raw['palette']): raise ValueError('Invalid palette id')
    for field in VISOR_COLOURS:
        if not isinstance(raw.get(field), str) or not VISOR_HEX.fullmatch(raw[field]): raise ValueError(field + ' must be #RRGGBB')
    look = {'schema': 1, 'updated': updated, 'style': raw['style'], 'palette': raw['palette'], 'glass': raw['glass'], 'calm': raw['calm']}
    look.update((field, raw[field].lower()) for field in VISOR_COLOURS)
    return look, stamp


def _visor_open_shared(path):
    """The look file opened for reading. On Windows the handle also shares delete access, so a ReplaceFile writer
    (.NET File.Replace) is never refused while the app reads; a plain open would refuse it. A MoveFileEx rename
    over the file fails while any handle is open, so such a writer retries; this read lasts microseconds."""
    if os.name != 'nt': return path.open('rb')
    import ctypes, msvcrt
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    # GENERIC_READ; share read, write and delete; OPEN_EXISTING; FILE_ATTRIBUTE_NORMAL
    raw = kernel32.CreateFileW(str(path), 0x80000000, 0x7, None, 3, 0x80, None)
    if raw is None or raw == wintypes.HANDLE(-1).value: raise ctypes.WinError(ctypes.get_last_error())
    try: return os.fdopen(msvcrt.open_osfhandle(raw, os.O_RDONLY), 'rb')
    except BaseException:
        kernel32.CloseHandle(raw); raise


def _visor_read_bytes(path, limit):
    with _visor_open_shared(path) as handle: return handle.read(limit)


def visor_look_path():
    override = os.environ.get(VISOR_LOOK_ENV)
    if override: return Path(override)
    base = os.environ.get('LOCALAPPDATA')
    return Path(base) / 'VisorHost' / 'look.json' if base else None


def read_visor_look(path=None, now=None):
    """What /api/look serves: {'available': True, 'look': {...}, 'tokens': {...}} or {'available': False, 'reason':
    'missing' | 'unreadable' | 'invalid' | 'stale'}. Never raises: the local page and endpoint depend on it, and
    every failure simply means the app's normal look."""
    try: return _read_visor_look(path, now)
    except Exception: return {'available': False, 'reason': 'unreadable'}


def _read_visor_look(path, now):
    path = Path(path) if path is not None else visor_look_path()
    if path is None: return {'available': False, 'reason': 'missing'}
    key = str(path)
    try:
        info = path.stat()
        stamp = (key, info.st_mtime_ns, info.st_size)
        cached = _visor_cache.get(key)
        if cached and cached[0] == stamp: result = cached[1]
        else:
            result = None
            try:
                if info.st_size > VISOR_LOOK_MAX_BYTES: raise ValueError('The look file is too large')
                data = _visor_read_bytes(path, VISOR_LOOK_MAX_BYTES + 1)
                if len(data) > VISOR_LOOK_MAX_BYTES: raise ValueError('The look file is too large')
                look, updated = validate_visor_look(json.loads(data.decode('utf-8-sig')))
                result = (look, updated, derive_visor_tokens(look))
            except (ValueError, TypeError, RecursionError):
                pass
            _visor_cache[key] = (stamp, result)
    except (FileNotFoundError, NotADirectoryError):
        _visor_cache.pop(key, None)
        return {'available': False, 'reason': 'missing'}
    except OSError:
        # An atomic replacement can briefly deny access: keep the last good look of this file rather than flicker.
        cached = _visor_cache.get(key)
        result = cached[1] if cached else None
        if result is None: return {'available': False, 'reason': 'unreadable'}
    if result is None: return {'available': False, 'reason': 'invalid'}
    look, updated, tokens = result
    if (updated - (now or now_utc())).total_seconds() > VISOR_LOOK_FUTURE_SECONDS:
        return {'available': False, 'reason': 'stale'}
    return {'available': True, 'look': {name: look[name] for name in ('style', 'palette', 'glass', 'calm', 'updated')},
            'tokens': dict(tokens)}


def visor_look_head():
    """The local app's inline Visor script with the current look, so the first paint already uses it."""
    try: script = (TOOL_DIR / 'visor_look.js').read_text(encoding='utf-8')
    except OSError: return ''   # without the script the app simply keeps its normal look
    return '<script>' + script + '\nVisorLook.start(' + json_script(read_visor_look()) + ');</script>\n'


# ============================================================================
# 13. LOOPBACK APPLICATION (no arbitrary files, commands or URLs exposed)
# ============================================================================

AUTO_REFRESH_SECONDS = 3600
AUTO_RETRY_SECONDS = 900
AUTO_BLOCK_RETRY_SECONDS = 3600


def timestamp_age(value, at=None):
    """Unknown or implausibly future dates never qualify as fresh."""
    try:
        parsed=dt.datetime.fromisoformat(value.replace('Z','+00:00'))
        if parsed.tzinfo is None:return None
        seconds=((at or now_utc())-parsed).total_seconds()
        return max(0,seconds) if seconds>=-300 else None
    except (AttributeError,TypeError,ValueError):return None


def freshness_state(bundle,last_attempt=None,busy=False,no_fetch=False,at=None,retry_blocked=False):
    at=at or now_utc();b=bundle or {};scoped=b.get('scoped_statistics') or {};official=b.get('official') or {}
    observations=[r.get('fetched_at') for r in scoped.get('records',[]) if r.get('status')=='ok']
    dates=[b.get('generated_at'),official.get('checked_at')]+observations
    ages=[timestamp_age(v,at) for v in dates]
    oldest=max((a for a in ages if a is not None),default=None)
    unknown=not bundle or any(a is None for a in ages) or not observations
    patch_matches=bool(official.get('status')=='verified' and scoped.get('status')=='ok' and scoped.get('patch')==official.get('live',{}).get('version'))
    source_failed=any(e.get('severity')=='error' for e in b.get('errors',[]))
    stale=unknown or not patch_matches or source_failed or bool(b.get('cache',{}).get('used')) or oldest>=AUTO_REFRESH_SECONDS
    blocked=retry_blocked or any(re.search(r'403|429|blocked|rate.limit',str(e.get('detail','')),re.I) for e in b.get('errors',[]) if e.get('severity')=='error')
    retry_seconds=AUTO_BLOCK_RETRY_SECONDS if blocked else AUTO_RETRY_SECONDS
    elapsed=timestamp_age(last_attempt,at);retry_wait=bool(stale and elapsed is not None and elapsed<retry_seconds)
    return {'state':'disabled' if no_fetch else 'refreshing' if busy else 'retry_wait' if retry_wait else 'due' if stale else 'fresh',
        'due':bool(stale and not retry_wait and not busy and not no_fetch),'oldest_primary_age_seconds':oldest,'patch_matches':patch_matches,
        'auto_interval_seconds':AUTO_REFRESH_SECONDS,'retry_seconds_remaining':max(0,retry_seconds-elapsed) if retry_wait else 0,
        'note':'Refresh on open (duplicate opens within one minute reuse the completed live pull); while visible, recheck primary data at least hourly. After a failed or interrupted attempt, automatic retries wait 15 minutes (one hour after a source block), including after restarting the app. Individual detail caches keep their own fetch dates.'}


def read_refresh_checkpoint():
    """Small local recovery record, separate from every source bundle and snapshot."""
    path=DATA_DIR/'refresh_state.json'
    try:
        if path.stat().st_size>128000:raise ValueError('Recovery record exceeds its size limit')
        record=load_bundle(path)
    except FileNotFoundError:return None
    if not isinstance(record,dict) or set(record)!={'schema','bracket','started_at','finished_at','outcome','errors'}:
        raise ValueError('Recovery record has an invalid shape')
    if type(record['schema']) is not int or record['schema']!=1 or record['bracket'] not in BRACKETS or record['outcome'] not in ('running','complete','partial','failed'):
        raise ValueError('Recovery record has an unsupported identity or outcome')
    if timestamp_age(record['started_at']) is None:raise ValueError('Recovery start time is unavailable or invalid')
    finished=record['finished_at']
    if record['outcome']=='running':
        if finished is not None:raise ValueError('An unfinished refresh cannot have a completion time')
    elif timestamp_age(finished) is None or dt.datetime.fromisoformat(finished.replace('Z','+00:00'))<dt.datetime.fromisoformat(record['started_at'].replace('Z','+00:00')):
        raise ValueError('Recovery completion time is invalid')
    errors=record['errors']
    if not isinstance(errors,list) or len(errors)>50 or any(not isinstance(e,dict) or set(e)!={'source','severity','detail'} or e['severity'] not in ('warning','error') or any(not isinstance(e[k],str) or not e[k] for k in ('source','detail')) for e in errors):
        raise ValueError('Recovery errors have an invalid shape')
    return record


def write_refresh_checkpoint(bracket,started,outcome,errors=()):
    records=[{'source':str(e.get('source') or 'Refresh'),'severity':e['severity'],'detail':str(e.get('detail') or 'Source result unavailable')} for e in errors if e.get('severity')=='error'][:50]
    record={'schema':1,'bracket':bracket,'started_at':started,'finished_at':None if outcome=='running' else iso(now_utc()),'outcome':outcome,'errors':records}
    atomic_write(DATA_DIR/'refresh_state.json',json.dumps(record,ensure_ascii=False,indent=2))
    return record


class AppState:
    def __init__(self,settings,no_fetch=False):
        self.settings=settings; self.bundle=read_cached(settings['bracket']); self.lock=threading.Lock(); self.refresh_lock=threading.Lock()
        self.token=secrets.token_urlsafe(32); self.instance_id=secrets.token_hex(12); self.last_attempt_at=None; self.last_completed_at=None; self.revision=0; self.last_ping=time.monotonic(); self.no_fetch=no_fetch; self.retry_blocked=False
        self.status={'busy':False,'message':'Opening saved data. Live verification pending.','errors':[],'revision':0,'bracket':settings['bracket']}
        self.saved={}
        try: self.saved=load_bundle(DATA_DIR/'planner_state.json')
        except (OSError,ValueError): pass
        self.restore_refresh_checkpoint()
    def restore_refresh_checkpoint(self):
        try:
            record=read_refresh_checkpoint()
            if not record or record['outcome']=='complete':return
            self.last_attempt_at=record['finished_at'] or record['started_at']
            errors=copy.deepcopy(record['errors'])
            detail=('The previous refresh was interrupted' if record['outcome']=='running' else 'The previous refresh did not fully succeed')+' ('+self.last_attempt_at+', '+record['bracket']+'). Saved source dates are unchanged.'
            errors.insert(0,{'source':'Refresh recovery','severity':'error','detail':detail})
        except (OSError,ValueError,TypeError) as exc:
            self.last_attempt_at=iso(now_utc())
            errors=[{'source':'Refresh recovery','severity':'error','detail':'Could not read data/refresh_state.json: '+str(exc)+'. Automatic collection is paused for 15 minutes; Refresh Data is an explicit retry.'}]
        self.retry_blocked=any(re.search(r'403|429|blocked|rate.limit',e['detail'],re.I) for e in errors)
        self.status.update({'errors':errors,'message':errors[0]['detail']})
        if self.bundle:
            self.bundle=copy.deepcopy(self.bundle)
            self.bundle.setdefault('errors',[]).extend(errors)
            self.bundle['cache']={'used':True,'reason':'Previous refresh did not finish successfully'}
            if str(self.bundle.get('guidance',{}).get('status','')).startswith('reviewed'):
                self.bundle['guidance']['status']='reviewed for saved patch; live verification failed'
    def website_release_state(self):
        """Cached website version (2.43.0); refreshed in the background at most every six hours, so a status poll never
        waits on the network. --no-fetch never contacts the website."""
        if self.no_fetch:
            return None
        with self.lock:
            state = getattr(self, 'website', None)
            due = state is None or time.time() - getattr(self, 'website_at', 0) >= WEBSITE_CHECK_SECONDS
            if due and not getattr(self, 'website_running', False):
                self.website_running = True
                threading.Thread(target=self.check_website, daemon=True).start()
            return copy.deepcopy(state)
    def check_website(self):
        result = website_release()
        with self.lock:
            self.website, self.website_at, self.website_running = result, time.time(), False
    def status_snapshot(self):
        website=self.website_release_state()
        with self.lock:
            return dict(self.status,website_release=website,tool_version=VERSION,instance_id=self.instance_id,freshness=freshness_state(self.bundle,self.last_attempt_at,self.status['busy'],self.no_fetch,retry_blocked=self.retry_blocked))
    def save_planner(self,value):
        # Multiple app windows may submit changes. Keep the disk replacement and
        # in-memory snapshot in one critical section; failure preserves both.
        with self.lock:
            atomic_write(DATA_DIR/'planner_state.json',json.dumps(value))
            self.saved=copy.deepcopy(value)
    def ensure_fresh(self):
        state=self.status_snapshot()['freshness']
        if not state['due']:return {'started':False,'freshness':state}
        started=self.refresh()
        return {'started':started,'freshness':self.status_snapshot()['freshness']}
    def wake(self):
        # Browser reloads and duplicate launches share one recent successful pull.
        # Ordinary opens also honor source-failure backoff; explicit Refresh stays separate.
        with self.lock:
            state=freshness_state(self.bundle,self.last_attempt_at,self.status['busy'],self.no_fetch,retry_blocked=self.retry_blocked)
            completed_age=timestamp_age(self.last_completed_at)
        if state['state'] in ('disabled','refreshing','retry_wait'):
            return {'started':False,'freshness':state,'reason':'Reused running instance; automatic refresh policy applies'}
        if state['state']=='fresh' and completed_age is not None and completed_age<60:
            return {'started':False,'freshness':state,'reason':'Reused live collection completed within the last minute'}
        started=self.refresh()
        return {'started':started,'freshness':self.status_snapshot()['freshness']}
    def update(self,message):
        with self.lock: self.status['message']=message
        log(message)
    def refresh_failed(self,exc,started,bracket):
        # Even a full disk must leave visible diagnostics and release the worker.
        errors=[{'source':'Refresh','severity':'error','detail':str(exc)}]
        try:write_refresh_checkpoint(bracket,started,'failed',errors)
        except (OSError,ValueError) as disk:
            errors.append({'source':'Refresh recovery','severity':'error','detail':'Could not save retry state: '+str(disk)})
        try:atomic_write(DATA_DIR/'last_failed_attempt.json',json.dumps({'at':iso(now_utc()),'bracket':bracket,'error':str(exc)},indent=2))
        except (OSError,ValueError) as disk:
            errors.append({'source':'Refresh diagnostics','severity':'error','detail':'Could not save failure details: '+str(disk)})
        with self.lock:
            self.last_attempt_at=iso(now_utc())
            self.retry_blocked=any(re.search(r'403|429|blocked|rate.limit',e['detail'],re.I) for e in errors)
            if self.bundle:
                self.bundle=copy.deepcopy(self.bundle)
                self.bundle['cache']={'used':True,'reason':'Latest live refresh failed'}
                self.bundle['errors']=[e for e in self.bundle.get('errors',[]) if e.get('source') not in ('Refresh','Refresh recovery','Refresh diagnostics')]+errors
                if str(self.bundle.get('guidance',{}).get('status','')).startswith('reviewed'):
                    self.bundle['guidance']['status']='reviewed for saved patch; live verification failed'
            self.revision+=1
            self.status.update({'busy':False,'revision':self.revision,'errors':errors,'message':'Refresh failed: '+str(exc)+'. Showing dated data; live verification did not finish.'})
        log('REFRESH FAILED: '+str(exc))
    def refresh(self,bracket=None,force_history=False):
        if not self.refresh_lock.acquire(blocking=False): return False
        started=iso(now_utc());next_settings=dict(self.settings)
        if bracket:next_settings['bracket']=bracket
        try:
            if next_settings['bracket'] not in BRACKETS:raise ValueError('Unsupported bracket')
            write_refresh_checkpoint(next_settings['bracket'],started,'running')
            if bracket and bracket!=self.settings['bracket']:
                atomic_write(SETTINGS_FILE,json.dumps(next_settings,indent=2))
            with self.lock:
                self.settings=next_settings;self.last_attempt_at=started;self.retry_blocked=False
                self.status.update({'busy':True,'message':'Starting live refresh…','errors':[],'bracket':self.settings['bracket']})
        except Exception as exc:
            self.refresh_failed(exc,started,next_settings['bracket']);self.refresh_lock.release();return False
        def work():
            try:
                b=collect_bundle(dict(self.settings,force_history_refresh=force_history),self.update)
                # Partial results are visible as a separate attempt; never overwrite last success.
                complete, reason=collection_verdict(b)
                b['refresh_result']='complete' if complete else 'partial: '+reason
                b['cache']={'used':False}
                rows_failed=False
                if complete:
                    save_bundle(b,bundle_path(b.get('patch') or ((b.get('official') or {}).get('live') or {}).get('version') or 'unknown',b['bracket']['segment']))
                    save_bundle(b,DATA_DIR/('last_successful_'+b['bracket']['segment']+'.json'),False)
                else:
                    rows_failed=bundle_is_complete(b)[0] or not primary_rows_valid(b)
                    if rows_failed:b.setdefault('errors',[]).append({'source':'Collection validation','severity':'error','detail':reason if bundle_is_complete(b)[0] else primary_rows_problem(b)})
                    save_bundle(b,DATA_DIR/('last_attempt_'+b['bracket']['segment']+'.json'),False)
                    if bundle_has_current_primary(b) and primary_rows_valid(b):save_bundle(b,DATA_DIR/('last_primary_'+b['bracket']['segment']+'.json'))
                    if bundle_is_publishable(b):save_bundle(b,DATA_DIR/('last_available_'+b['bracket']['segment']+'.json'),False)
                display=b
                # Preserve the last complete, explicitly dated review when the
                # official source disconnects. The failed attempt stays separate.
                if not complete and b.get('official',{}).get('status')!='verified':
                    previous=read_cached(self.settings['bracket'])
                    if previous and previous.get('tool_version')==VERSION and (bundle_is_complete(previous)[0] or bundle_has_current_primary(previous)):
                        display=previous
                        display['cache']={'used':True,'reason':'Official verification failed; showing the last successful bundle.'}
                        display['session_notice']='Official verification failed. Showing saved data from '+display.get('generated_at','an unknown time')+'. See the failed source below.'
                        if str(display.get('guidance',{}).get('status','')).startswith('reviewed'):
                            display['guidance']['status']='reviewed for saved patch; live verification failed'
                        display.setdefault('errors',[]).extend(copy.deepcopy(b.get('errors',[])))
                        display['latest_attempt']={'generated_at':b['generated_at'],'result':b['refresh_result']}
                elif not complete and rows_failed:
                    # Statuses were clean but rows failed validation: keep the last validated data on screen.
                    previous=read_cached(self.settings['bracket'])
                    if previous and previous.get('tool_version')==VERSION:
                        display=previous
                        display['cache']={'used':True,'reason':'The new collection failed validation; showing the last validated bundle.'}
                        display['session_notice']='The new collection failed validation ('+reason+'). Showing saved data from '+display.get('generated_at','an unknown time')+'.'
                        display.setdefault('errors',[]).extend(copy.deepcopy(b.get('errors',[])))
                        display['latest_attempt']={'generated_at':b['generated_at'],'result':b['refresh_result']}
                render(display)
                checkpoint=write_refresh_checkpoint(b['bracket']['segment'],started,'complete' if complete else 'partial',b.get('errors',[]))
                with self.lock:
                    self.bundle=display; self.revision+=1
                    if complete:self.last_completed_at=iso(now_utc())
                    self.last_attempt_at=checkpoint['finished_at']
                    self.retry_blocked=any(re.search(r'403|429|blocked|rate.limit',e['detail'],re.I) for e in checkpoint['errors'])
                    self.status.update({'revision':self.revision,'errors':b.get('errors',[]), 'last_refresh':b['generated_at'],
                        'message':('Live refresh complete' if complete else 'New collection failed validation — showing the last validated data' if display is not b and rows_failed else 'Official verification failed — showing dated saved data' if display is not b else 'Refresh has missing or unverified data — see source alerts')+' · %.1fs'%b['timings']['cold_refresh_secs']})
            except Exception as e:
                self.refresh_failed(e,started,self.settings['bracket'])
            finally:
                with self.lock: self.status['busy']=False
                self.refresh_lock.release()
        try:threading.Thread(target=work,daemon=True).start()
        except Exception as exc:
            self.refresh_failed(exc,started,self.settings['bracket']);self.refresh_lock.release();return False
        return True


APP_ID='predecessor-meta-2'
# Self-hosted interface fonts (2.49.0, OFL): the page asks for assets/fonts/<name>. Only these files are served,
# from the program folder; the static site publishes the same files (static_publish.py) and sw.js keeps them offline.
UI_FONTS=('barlow-400.woff2','barlow-600.woff2','barlow-700.woff2','saira-condensed-700.woff2','saira-condensed-800.woff2')


def ui_font(path):
    """The bytes of an allowlisted interface font for a /assets/fonts/<name> request path, or None."""
    prefix='/assets/fonts/'
    if not path.startswith(prefix) or path[len(prefix):] not in UI_FONTS: return None
    try: return (TOOL_DIR/'assets'/'fonts'/path[len(prefix):]).read_bytes()
    except OSError: return None


def make_handler(app):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,fmt,*args): pass
        def valid_host(self): return self.headers.get('Host') == '127.0.0.1:%d'%self.server.server_port
        def send(self,code,value,kind='application/json; charset=utf-8',extra=None):
            body=value if isinstance(value,bytes) else (json.dumps(value,ensure_ascii=False) if kind.startswith('application/json') else value).encode('utf-8')
            self.send_response(code); self.send_header('Content-Type',kind); self.send_header('Content-Length',str(len(body)))
            self.send_header('Cache-Control','no-store'); self.send_header('X-Content-Type-Options','nosniff')
            self.send_header('Referrer-Policy','no-referrer')
            self.send_header('Content-Security-Policy',"default-src 'none'; script-src 'unsafe-inline'; worker-src blob:; style-src 'unsafe-inline'; img-src https: data:; font-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
            for key,val in (extra or {}).items(): self.send_header(key,val)
            self.end_headers()
            try: self.wfile.write(body)
            except (BrokenPipeError,ConnectionResetError): pass
        def do_GET(self):
            if not self.valid_host(): return self.send(403,{'error':'Invalid local host'})
            path=urllib.parse.urlsplit(self.path).path
            if path=='/':
                app.last_ping=time.monotonic()
                return self.send(200,render_html(app.bundle,{'mode':'local','token':app.token,'revision':app.revision,'saved':app.saved,'tool_version':VERSION,'instance_id':app.instance_id}),'text/html; charset=utf-8')
            if path=='/api/identity': return self.send(200,{'app':APP_ID,'root':hashlib.sha256(str(TOOL_DIR).encode()).hexdigest()})
            if path=='/api/status':
                app.last_ping=time.monotonic()
                return self.send(200,app.status_snapshot())
            if path=='/api/look': return self.send(200,read_visor_look())   # validated Visor tokens; never the raw file
            if path=='/api/bundle': return self.send(200,app.bundle)
            if path=='/api/comparison':
                requested=urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get('bracket',[''])[0]
                if requested not in BRACKETS: return self.send(400,{'error':'Choose a supported bracket'})
                candidate=read_cached(requested)
                return self.send(200,{'bracket':requested,'bundle':{'generated_at':candidate['generated_at'],'patch':candidate['patch'],'tier_list':candidate['tier_list']} if candidate else None})
            if path=='/export':
                if not app.bundle: return self.send(409,{'error':'No bundle yet'})
                return self.send(200,render_html(app.bundle),'text/html; charset=utf-8',{'Content-Disposition':'attachment; filename="Predecessor Meta.html"'})
            font=ui_font(path)
            if font is not None: return self.send(200,font,'font/woff2')
            return self.send(404,{'error':'Not found'})
        def do_POST(self):
            origin='http://127.0.0.1:%d'%self.server.server_port
            if not self.valid_host() or self.headers.get('Origin')!=origin or not secrets.compare_digest(self.headers.get('X-Session-Token',''),app.token):
                return self.send(403,{'error':'Same-origin session authorization required'})
            if self.headers.get('Content-Type','').split(';')[0]!='application/json': return self.send(415,{'error':'JSON required'})
            try:
                length=int(self.headers.get('Content-Length','0'))
                if length<0 or length>1500000: raise ValueError('Request too large')
                value=json.loads(self.rfile.read(length).decode('utf-8'))
                if not isinstance(value,dict): raise ValueError('JSON object required')
                path=urllib.parse.urlsplit(self.path).path
                if path=='/api/ensure-fresh':
                    result=app.ensure_fresh();return self.send(202 if result['started'] else 200,result)
                if path=='/api/wake':
                    if value.get('bracket',app.settings['bracket'])!=app.settings['bracket']:raise ValueError('Use the rank-bracket setting to change cohorts')
                    result=app.wake();return self.send(202 if result['started'] else 200,result)
                if path in ('/api/refresh','/api/settings'):
                    bracket=value.get('bracket',app.settings['bracket'])
                    if bracket not in BRACKETS: raise ValueError('Unsupported bracket')
                    started=app.refresh(bracket,force_history=path=='/api/refresh')
                    status=app.status_snapshot()
                    return self.send(202 if started else 409 if status['busy'] else 503,{'message':'Refresh requested' if started else 'Refresh already running'} if started or status['busy'] else {'error':status['message']})
                if path=='/api/state':
                    # Opaque UI state, never executed or treated as trusted data.
                    if len(json.dumps(value))>50000: raise ValueError('Planner state too large')
                    try:app.save_planner(value)
                    except OSError as exc:return self.send(500,{'error':'Planner could not be saved to disk: '+str(exc)})
                    return self.send(200,{'saved':True})
                if path=='/api/import-guidance':
                    validate_guidance_packet(value,app.bundle)
                    if app.status['busy']: return self.send(409,{'error':'Wait for the current refresh before importing a reviewed update'})
                    atomic_write(TOOL_DIR/'reviewed_guidance.json',json.dumps(value,ensure_ascii=False,indent=2))
                    app.refresh(); return self.send(202,{'message':'Reviewed update imported; refreshing sources'})
                if path=='/api/quit':
                    self.send(200,{'message':'App stopped. This tab can be closed.'})
                    threading.Thread(target=self.server.shutdown,daemon=True).start(); return
                self.send(404,{'error':'Not found'})
            except (ValueError,KeyError,TypeError) as e: self.send(400,{'error':str(e)})
    return Handler


def _zoned_iso(value):
    """A timestamp the packet cites must be a zoned ISO date-time (Codex VERIFY-7 on PR 281)."""
    if not isinstance(value,str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})',value):return False
    try:return dt.datetime.fromisoformat(value.replace('Z','+00:00')).tzinfo is not None
    except ValueError:return False


def validate_guidance_packet(packet,bundle):
    """Raise ValueError for any packet the app must not use. Malformed input is a rejection, never a crash (Codex VERIFY-7)."""
    try:return _validate_guidance_packet(packet,bundle)
    except (TypeError,AttributeError,KeyError,IndexError) as error:raise ValueError('Malformed reviewed guidance or bundle: %s: %s'%(type(error).__name__,str(error)[:160])) from error


def _validate_guidance_packet(packet,bundle):
    if not isinstance(packet,dict): raise ValueError('Reviewed guidance must be an object')
    if not isinstance(packet.get('guidance'),dict) or not re.fullmatch(r'\d+\.\d+(?:\.\d+)?',str(packet.get('patch',''))): raise ValueError('Invalid reviewed guidance packet')
    if not _zoned_iso(packet.get('reviewed_at')) or not isinstance(packet.get('article_fingerprints'),dict): raise ValueError('Review date and official article fingerprints are required')
    if isinstance(bundle,dict):
        # A hero known from official-additions.json is a valid packet subject on every rank, also where the bundle lacks her
        # (official check failed, live patch older than the entry, or a roster without her), as the supplement's Valmont is.
        # The merge is local to validation and only answers which heroes and ability keys exist (Codex VERIFY-6 on PR 281);
        # the bundle's own heroes win.
        additions=patch_support.load_additions()
        entries=additions.get('additions') if isinstance(additions,dict) and isinstance(additions.get('additions'),list) else []
        known={s:h for e in entries if isinstance(e,dict) and isinstance(e.get('heroes'),dict) for s,h in e['heroes'].items() if isinstance(h,dict)}
        if not isinstance(bundle.get('heroes',{}),dict):raise ValueError('Bundle heroes must be an object')
        if known:bundle=dict(bundle,heroes={**known,**(bundle.get('heroes') or {})})
    build_pass=packet['guidance'].get('build_patch_review')
    if build_pass is not None:
        if not isinstance(build_pass,dict) or not re.fullmatch(r'\d+\.\d+(?:\.\d+)?',str(build_pass.get('patch',''))):raise ValueError('Build patch review requires a patch')
        history_time(build_pass.get('reviewed_at'))
        if not build_pass.get('scope') or not build_pass.get('limitations'):raise ValueError('Build patch review requires scope and limitations')
        fingerprints=build_pass.get('article_fingerprints',{})
        if not isinstance(fingerprints,dict) or build_pass['patch'] not in fingerprints or any(not re.fullmatch(r'[a-f0-9]{64}',str(v)) for v in fingerprints.values()):raise ValueError('Build patch review requires exact official fingerprints')
        reconciliation=build_pass.get('source_reconciliation')
        if reconciliation is not None:
            if not isinstance(reconciliation,dict) or reconciliation.get('patch')!=build_pass['patch'] or reconciliation.get('article_fingerprints')!=fingerprints:raise ValueError('Source reconciliation must match the reviewed patch and articles')
            reviewed=history_time(reconciliation.get('reviewed_at'))
            if not reconciliation.get('scope') or not re.fullmatch(r'[a-f0-9]{64}',str(reconciliation.get('source_bundle_sha256',''))):raise ValueError('Source reconciliation requires scope and a source bundle checksum')
            if not isinstance(reconciliation.get('entries'),list):raise ValueError('Source reconciliation entries must be a list')
            seen=set()
            for entry in reconciliation['entries']:
                if not isinstance(entry,dict):raise ValueError('Invalid source reconciliation entry')
                kind=entry.get('kind');key=entry.get('key');identity=(kind,entry.get('subject'),key)
                allowed={'items':{'stats','effects','completed_item','total_price'},'abilities':{'LMB','RMB','Q','E','R','Passive','P'},'perks':{'description'}}
                if kind not in allowed or key not in allowed[kind] or not isinstance(entry.get('subject'),str) or not entry['subject'] or identity in seen:raise ValueError('Invalid or duplicate reconciled field')
                seen.add(identity)
                if 'expected' not in entry or 'accepted' not in entry or entry['expected'] is None or entry['accepted'] is None or not entry.get('reason'):raise ValueError('Reconciliation requires exact old/new values and reasoning')
                if not isinstance(entry['expected'],type(entry['accepted'])):raise ValueError('Reconciled values must have the same type')
                if not re.match(r'^https://pred\.gg/',str(entry.get('source',''))) or history_time(entry.get('source_fetched_at'))>reviewed:raise ValueError('Reconciled source requires a dated public evidence record')
        adaptation=build_pass.get('adaptation_review')
        if adaptation is not None:
            # Authorizes match adaptation of active reviewed builds only while the data reproduce these exact classifications.
            if not isinstance(adaptation,dict) or adaptation.get('patch')!=build_pass['patch'] or any(not isinstance(adaptation.get(k),str) or not adaptation[k].strip() for k in ('method','limitations')):raise ValueError('Adaptation review requires its patch, method and limitations')
            history_time(adaptation.get('reviewed_at'))
            c=adaptation.get('classifications')
            if not isinstance(c,dict) or set(c)!={'items','heroes'} or not isinstance(c['items'],dict) or not c['items'] or not isinstance(c['heroes'],dict) or not c['heroes'] or any(not isinstance(v,list) or any(not isinstance(n,str) or not n for n in v) for v in c['items'].values()) or any(v is not None and (not isinstance(v,list) or any(not isinstance(t,str) for t in v)) for v in c['heroes'].values()):raise ValueError('Adaptation review requires exact item and kit classifications')
        if build_pass.get('loadout_catalog',{}).get('eternals')!=packet.get('loadout_catalog',{}).get('eternals'):raise ValueError('Build patch review must preserve evidenced Eternal membership')
        definitions=build_pass.get('loadout_definitions',{})
        if not isinstance(definitions,dict) or not definitions:raise ValueError('Build review needs evidenced loadout definitions')
        for name,definition in definitions.items():
            if not isinstance(name,str) or not name or not isinstance(definition,dict) or not definition.get('description') or not definition.get('slot'):raise ValueError('Invalid build loadout definition')
            refs=definition.get('sources',[])
            if not refs:raise ValueError('Build loadout definition needs dated source records')
            for ref in refs:
                history_time(ref.get('fetched_at'))
                digest=ref.get('sha256','')
                if ref.get('official_patch'):
                    if ref.get('official_patch') not in fingerprints or ref.get('fingerprint')!=fingerprints[ref['official_patch']] or ref.get('url')!=OFFICIAL_ORIGIN+'/en-US/news/patch-notes/Patch_Notes_'+ref['official_patch']:raise ValueError('Official build definition requires the reviewed article fingerprint')
                elif ref.get('bracket') not in BRACKETS or not re.fullmatch(r'[a-f0-9]{64}',digest) or not ref.get('url','').endswith('/bundles/'+ref['bracket']+'-'+digest+'.json') or ref.get('upstream')!='https://statz.gg/predecessor':raise ValueError('Build definition requires an exact checksum-addressed source bundle')
        summary={'changed':0,'checked and retained':0,'unresolved':0}
        for plan in packet['guidance'].get('builds',[]):
            review=plan.get('patch_review')
            if review is None:continue
            if not plan.get('source_preconditions'):raise ValueError('Build patch review requires exact mechanics preconditions')
            for name,text in plan['source_preconditions'].get('perks',{}).items():
                if name not in definitions:raise ValueError('Build loadout precondition needs a source definition')
            if plan.get('patch')!=build_pass['patch'] or review.get('result') not in summary:raise ValueError('Invalid build patch verdict')
            history_time(review.get('reviewed_at'))
            if review['reviewed_at']!=plan.get('reviewed_at'):raise ValueError('Build and verdict dates differ')
            if any(not isinstance(review.get(k),str) or not review[k].strip() for k in ('reason','alternative','limitation')):raise ValueError('Build patch verdict needs reasoning, an alternative and limitations')
            refs=review.get('sources',[])
            if not refs or not any(ref.get('url','').startswith(OFFICIAL_ORIGIN+'/en-US/news/patch-notes/') for ref in refs):raise ValueError('Build patch verdict requires official evidence')
            for ref in refs:
                history_time(ref.get('fetched_at'))
                if not str(ref.get('url','')).startswith('https://'):raise ValueError('Build patch evidence requires a source URL')
            summary[review['result']]+=1
        if summary!=build_pass.get('summary'):raise ValueError('Build patch review totals do not match verdicts')
    maintenance=packet['guidance'].get('maintenance_review')
    wording=packet['guidance'].get('perk_wording_reviews',[])
    if not isinstance(wording,list):raise ValueError('Perk wording reviews must be a list')
    for row in wording:
        if not isinstance(row,dict) or row.get('patch')!=packet['patch'] or not row.get('name') or not row.get('reason'):raise ValueError('Perk wording review needs a named patch and reason')
        history_time(row.get('reviewed_at'))
        texts=row.get('descriptions',[])
        if not isinstance(texts,list) or len(texts)<2 or any(not isinstance(t,str) or not t for t in texts) or len(texts)!=len(set(texts)):raise ValueError('Equivalent perk wording requires distinct exact texts')
        refs=row.get('sources',[])
        if not isinstance(refs,list) or len(refs)!=len(texts):raise ValueError('Each equivalent wording needs its actual dated source')
        for ref in refs:
            history_time(ref.get('fetched_at'))
            if not str(ref.get('url','')).startswith('https://pred.gg/'):raise ValueError('Equivalent perk wording needs its observed source')
    # 2.47.0 (freshness Phase 4): the scheduled reviewer logs each recheck pass. A weekly pass names its ISO week;
    # the queue's weekly backstop (review_queue.cjs) clears only when one is logged. The ledger holds the reasons.
    log=packet['guidance'].get('recheck_log',[])
    if not isinstance(log,list):raise ValueError('The recheck log must be a list')
    for row in log:
        if not isinstance(row,dict) or set(row)-{'kind','week','reviewed_at','items','scope','ledger','result','held'}:raise ValueError('Unknown recheck log fields')
        if row.get('kind') not in ('weekly','triggered'):raise ValueError('A recheck pass is weekly or triggered')
        history_time(row.get('reviewed_at'))
        if row['kind']=='weekly' and not re.fullmatch(r'\d{4}-W\d{2}',str(row.get('week',''))):raise ValueError('A weekly recheck pass names its ISO week')
        if not isinstance(row.get('items'),list) or not row['items'] or any(not isinstance(i,str) or not i for i in row['items']):raise ValueError('A recheck pass lists the queue items it handled')
        if not isinstance(row.get('scope'),str) or not row['scope'].strip():raise ValueError('A recheck pass states its scope')
        if not re.fullmatch(r'docs/rechecks/[0-9A-Za-z._-]+\.json',str(row.get('ledger',''))):raise ValueError('A recheck pass cites its ledger under docs/rechecks/')
        # Recheck hold (3 Oct 2026): a pass may hold official mechanics notices it left unresolved; the queue skips them until their evidence changes.
        held=row.get('held',[])
        if not isinstance(held,list) or any(not isinstance(h,dict) or set(h)!={'id','evidence'} or not str(h['id']).startswith('mechanics-conflict:') or h['id'] not in row['items'] or not re.fullmatch(r'[0-9a-f]{14}',str(h['evidence'])) for h in held):raise ValueError('A held notice names a mechanics-conflict item of this pass and its queue evidence')
    if maintenance is not None:
        history_time(maintenance.get('reviewed_at'))
        # A one-time review may leave the next review unscheduled; a stated date must still be valid.
        if maintenance.get('next_weekly_review') is not None: history_time(maintenance['next_weekly_review'])
        results={'changed':0,'checked and retained':0,'unresolved':0}
        for plan in packet['guidance'].get('builds',[]):
            review=plan.get('maintenance_review',{})
            if review.get('result') not in results or not review.get('reason') or not review.get('scope'):raise ValueError('Every maintenance plan needs a result, scope and reason')
            history_time(review.get('reviewed_at'))
            if review['result']=='unresolved' and not review.get('limitation'):raise ValueError('Unresolved plan needs an explicit limitation')
            results[review['result']]+=1
            rows=review.get('rank_samples',[])
            brackets_seen={r.get('bracket') for r in rows}
            if len(rows)!=len(brackets_seen) or brackets_seen not in (set(BRACKETS), set(BRACKETS)-{'master'}):raise ValueError('Review references must keep all six brackets separate')
            for row in rows:
                if row.get('status')=='unavailable':continue
                n=_games(row.get('matches'));w=_games(row.get('wonGames'));rate=row.get('winRate')
                if n<=0 or w>n or type(rate) not in (int,float) or not math.isfinite(rate) or abs(rate-100*w/n)>0.05:raise ValueError('Invalid review reference observation')
                history_time(row.get('fetched_at'))
                if not str(row.get('url','')).startswith('https://pred.gg/'):raise ValueError('Review reference needs its actual source')
        if maintenance.get('summary')!=results:raise ValueError('Maintenance totals do not match plan results')
    strategy=packet['guidance'].get('strategic_review')
    if strategy is not None:
        if not isinstance(strategy,dict) or set(strategy)!={'patch','reviewed_at','method','heroes','counter_picks','build_adaptations'} or strategy['patch']!=packet['patch'] or not _zoned_iso(strategy['reviewed_at']) or any(not isinstance(strategy[k],str) or not strategy[k].strip() for k in ('reviewed_at','method')):raise ValueError('Invalid strategic review')
        plans={(r['slug'],r['role']):r for r in packet['guidance'].get('builds',[])}
        # A hero known only from the official notes (official-additions.json, Faith in 1.19) has no Pred.gg page, so her
        # counterplay may cite the official kit source that the roster recorded for her (21 Dec 2026). Once Statz lists her
        # the roster no longer records that kit (a source supplied her), so the additions file's own entry still names
        # the official source (24 Dec 2026, after Statz added Faith on 23 Dec).
        def official_kit_source(slug,source):
            # Either kit, the roster's or the additions file's, holds only on this packet's or build pass's patch and only while
            # its fingerprint is the one official-additions.json recorded when the kit was copied from that patch's article
            # (24 Dec 2026, Muse and Codex reviews of PR 281). The record is in the repository, not the bundle, so a failed or
            # changed official check never invalidates the packet; whether the article is current is the engine's
            # reviewReady/buildPatchReady question, not the validator's.
            patches={packet['patch'],(packet['guidance'].get('build_patch_review') or {}).get('patch')}-{None}
            additions=patch_support.load_additions()
            entries=[e for e in (additions.get('additions') if isinstance(additions,dict) and isinstance(additions.get('additions'),list) else []) if isinstance(e,dict) and isinstance(e.get('heroes'),dict)]
            # The record is the fingerprint and the exact article URL the kit was copied from (Codex VERIFY-7: a recorded
            # fingerprint with another patch-notes URL passed the prefix check).
            recorded={(s,e.get('patch')):(e.get('fingerprint'),e.get('source')) for e in entries for s in e['heroes']}
            def verified(kit,patch):
                return (isinstance(kit,dict) and isinstance(patch,str) and patch in patches and isinstance(kit.get('source'),str) and isinstance(kit.get('fingerprint'),str)
                        and bool(kit['fingerprint']) and recorded.get((slug,patch))==(kit['fingerprint'],kit['source']))
            hero=(bundle.get('heroes') or {}).get(slug) if bundle else None
            kit=hero.get('official_kit') if isinstance(hero,dict) and 'official_kit' in hero else None
            if kit is not None:
                # Any roster kit takes the roster check; one that is not a verified object is never replaced by the additions file.
                if not verified(kit,kit.get('patch') if isinstance(kit,dict) else None):return False
            else:
                # The additions file's kit is used as written: its own patch and fingerprint must be the entry's.
                kit=next((k for e in entries for s,h in e['heroes'].items() if s==slug and isinstance(h,dict)
                          for k in [h.get('official_kit')] if isinstance(k,dict) and k.get('patch')==e.get('patch') and k.get('fingerprint')==e.get('fingerprint') and verified(k,e.get('patch'))),None)
                if kit is None:return False
            return isinstance(source,str) and source==kit['source'] and source.startswith(OFFICIAL_ORIGIN+'/en-US/news/patch-notes/')
        def ability_texts(slug,texts):
            return isinstance(texts,dict) and bool(texts) and all(k in ('LMB','RMB','Q','E','R','Passive') and isinstance(t,str) and t.strip() for k,t in texts.items()) and (not bundle or slug in bundle.get('heroes',{}))
        if not isinstance(strategy['heroes'],dict) or set(strategy['heroes'])!={s for s,r in plans}:raise ValueError('Strategic review must cover every planned hero')
        for slug,r in strategy['heroes'].items():
            if not isinstance(r,dict) or not _zoned_iso(r.get('source_fetched_at')) or set(r)!={'pick_when','counterplay','source_abilities','source','source_fetched_at'} or not ability_texts(slug,r['source_abilities']) or any(not isinstance(r[k],str) or not r[k].strip() for k in ('pick_when','counterplay','source','source_fetched_at')) or not (r['source'].startswith('https://pred.gg/heroes/'+slug+'/hero') or official_kit_source(slug,r['source'])):raise ValueError('Counterplay needs exact named ability evidence and dates')
        seen=set()
        if not isinstance(strategy['counter_picks'],list):raise ValueError('Counter picks must be a list')
        for r in strategy['counter_picks']:
            if not isinstance(r,dict) or set(r)!={'target','slug','role','reason','limit','source_abilities'}:raise ValueError('Counter picks allow qualitative judgments only')
            identity=(r['target'],r['slug'],r['role'])
            if identity in seen or r['target']==r['slug'] or r['target'] not in strategy['heroes'] or (r['slug'],r['role']) not in plans or any(not isinstance(r[k],str) or not r[k].strip() for k in ('reason','limit')) or not isinstance(r['source_abilities'],dict) or set(r['source_abilities'])!={r['slug'],r['target']} or any(not ability_texts(s,ts) for s,ts in r['source_abilities'].items()):raise ValueError('Counter pick requires two real heroes, a valid role and supporting texts')
            seen.add(identity)
        if not isinstance(strategy['build_adaptations'],list):raise ValueError('Build adaptations must be a list')
        for r in strategy['build_adaptations']:
            if not isinstance(r,dict) or set(r)!={'slug','role','when','replace','item','reason','item_key','item_effects'} or any(not isinstance(r[k],str) or not r[k].strip() for k in ('slug','role','when','replace','item','reason','item_key')):raise ValueError('Build adaptation needs a stated tradeoff')
            plan=plans.get((r['slug'],r['role']))
            if not plan or r['replace'] not in plan['core']+plan['finish'] or r['replace']==r['item'] or not isinstance(r['item_effects'],list) or not r['item_effects']:raise ValueError('Build adaptation must replace a planned purchase with an evidenced item')
            # Missing metadata is a source-availability issue, not an invalid authored packet.
            # The renderer withholds the adaptation until the real item and exact effects return.
            if bundle and bundle.get('items',{}).get(r['item_key'],{}).get('completed_item') is False:raise ValueError('Build adaptation must use a completed item')
        for c in packet['guidance'].get('compositions',[]):
            picks=c.get('picks',[])
            if len(picks) not in (2,3,5) or len({r['slug'] for r in picks})!=len(picks) or len({r['role'] for r in picks})!=len(picks) or any((r['slug'],r['role']) not in plans for r in picks) or any(not isinstance(c.get(k),str) or not c[k].strip() for k in ('name','plan','weakness')):raise ValueError('Reviewed compositions require unique eligible heroes and roles plus a plan and weakness')
    sequence=packet['guidance'].get('sequence_review')
    if sequence is not None:
        if not isinstance(sequence,dict) or set(sequence)!={'patch','reviewed_at','abilities','method'} or sequence['patch']!=packet['patch'] or not isinstance(sequence['abilities'],list) or not sequence['abilities'] or not sequence['reviewed_at'] or not sequence['method']:raise ValueError('Invalid sequence review')
        seen=set()
        for r in sequence['abilities']:
            if not isinstance(r,dict) or set(r)!={'slug','key','setup','readiness','control_window','followup','note','ability_text','source','source_fetched_at'}:raise ValueError('Sequence reviews allow named ability conditions only')
            if any(not isinstance(r[k],str) or not r[k] for k in r):raise ValueError('Sequence reviews require exact text and dated source evidence')
            identity=(r['slug'],r['key'])
            if identity in seen or r['key'] not in ('LMB','RMB','Q','E','R','Passive') or bundle and not any(a.get('key')==r['key'] for a in bundle.get('heroes',{}).get(r['slug'],{}).get('abilities',[])):raise ValueError('Unknown or duplicate sequence-review ability')
            if r['setup'] not in ('hold','displace','boundary','none') or r['readiness'] not in ('direct','prepared','delayed','stacked','conditional') or r['control_window'] not in ('brief','ordinary','boundary','unspecified') or r['followup'] not in ('impact','delayed','sustained','none') or not r['source'].startswith('https://pred.gg/heroes/'):raise ValueError('Unsupported sequence-review condition or source')
            seen.add(identity)
    pred_preconditions=packet.get('pred_source_preconditions',[])
    if not isinstance(pred_preconditions,list):raise ValueError('Pred.gg alternate preconditions must be a list')
    definitions={r['id']:r for r in packet.get('corrections',[])+packet.get('mechanics_resolutions',[])}
    seen_preconditions=set()
    for r in pred_preconditions:
        if not isinstance(r,dict) or set(r)!={'id','patch','before','source','source_fetched_at','reviewed_at'}:raise ValueError('Invalid Pred.gg alternate precondition')
        if r['id'] in seen_preconditions or r['id'] not in definitions or definitions[r['id']]['path'][0] not in ('items','perks'):raise ValueError('Pred.gg alternate precondition must reference one reviewed catalog field')
        if r['patch']!=packet['patch'] or not isinstance(r['before'],str) or not r['before'] or not isinstance(r['source'],str) or not r['source'].startswith('https://pred.gg/') or not r['source_fetched_at'] or not r['reviewed_at']:raise ValueError('Pred.gg alternate precondition requires dated exact source evidence')
        seen_preconditions.add(r['id'])
    capability_reviews=packet['guidance'].get('capability_reviews',[])
    if not isinstance(capability_reviews,list):raise ValueError('Capability reviews must be a list')
    seen_capability_reviews=set()
    for r in capability_reviews:
        if not isinstance(r,dict) or set(r)-{'context_only'}!={'slug','augment','ability_key','ability_text','augment_description','patch','remove','add','reason'} or 'context_only' in r and r['context_only'] is not True:raise ValueError('Capability review has unsupported fields')
        # A plan added by the build pass (21 Dec 2026, low-data plans) may review its augment on the build pass patch.
        build_patch=(packet['guidance'].get('build_patch_review') or {}).get('patch')
        if not isinstance(r['patch'],str) or not r['patch'] or r['patch'] not in (packet['patch'],build_patch) or any(not isinstance(r[k],str) or not r[k] for k in ('slug','augment','ability_key','ability_text','augment_description','reason')):raise ValueError('Capability review requires patch and exact evidence')
        if r['ability_key'] not in ('LMB','RMB','Q','E','R','Passive') or bundle and (r['slug'] not in bundle.get('heroes',{}) or not any(a.get('key')==r['ability_key'] for a in bundle['heroes'][r['slug']].get('abilities',[]))):raise ValueError('Unknown capability-review hero or ability')
        for field in ('remove','add'):
            if not isinstance(r[field],list) or any(not isinstance(t,str) for t in r[field]) or len(set(r[field]))!=len(r[field]) or any(t not in ('hard_cc','peel','containment','initiation','soft_cc','protection','amplifier','global','healing','ally_healing','self_shield') for t in r[field]):raise ValueError('Unsupported capability-review tag')
        if set(r['remove'])&set(r['add']) or bool(r['remove']+r['add'])==bool(r.get('context_only')):raise ValueError('Capability review needs distinct changes or explicit context-only review')
        identity=(r['slug'],r['augment'],r['ability_key'])
        if identity in seen_capability_reviews:raise ValueError('Duplicate capability review')
        seen_capability_reviews.add(identity)
    augment_review=packet['guidance'].get('augment_review')
    if augment_review is not None:
        if not isinstance(augment_review,dict) or set(augment_review)!={'patch','reviewed_at','selected_augments','method'} or augment_review['patch']!=packet['patch'] or any(not isinstance(augment_review[k],str) or not augment_review[k] for k in ('reviewed_at','method')) or type(augment_review['selected_augments']) is not int or augment_review['selected_augments']!=len(capability_reviews):raise ValueError('Invalid augment-review coverage')
        expected={(p.get('slug'),p.get('augment')) for p in packet['guidance'].get('builds',[]) if isinstance(p,dict)}
        if expected!={(r['slug'],r['augment']) for r in capability_reviews}:raise ValueError('Augment reviews must cover every selected default')
    damage=packet['guidance'].get('damage_review')
    if damage is not None:
        if not isinstance(damage,dict) or set(damage)!={'patch','reviewed_at','method','profiles'} or damage['patch']!=packet['patch'] or not isinstance(damage['reviewed_at'],str) or not damage['reviewed_at'] or not isinstance(damage['method'],str) or not damage['method'] or not isinstance(damage['profiles'],dict):raise ValueError('Damage review needs a patch, date, method and profiles')
        for slug,r in damage['profiles'].items():
            if bundle and slug not in bundle.get('heroes',{}):raise ValueError('Unknown damage-review hero')
            if not isinstance(r,dict) or set(r)!={'primary','ability_keys','reason','source_abilities','source'}:raise ValueError('Damage review cannot contain rates or unsupported fields')
            if not isinstance(r['primary'],list) or not r['primary'] or len(set(r['primary']))!=len(r['primary']) or any(t not in ('physical','magical') for t in r['primary']):raise ValueError('Invalid primary damage pattern')
            if not isinstance(r['ability_keys'],list) or not r['ability_keys'] or any(k not in ('LMB','RMB','Q','E','R','Passive') for k in r['ability_keys']):raise ValueError('Damage review requires supporting ability keys')
            if not isinstance(r['source_abilities'],dict) or set(r['source_abilities'])!=set(r['ability_keys']) or any(not isinstance(t,str) or not t for t in r['source_abilities'].values()):raise ValueError('Damage review requires exact ability-text preconditions')
            if not isinstance(r['reason'],str) or not r['reason'] or not isinstance(r['source'],str) or not r['source'].startswith('https://pred.gg/heroes/'+slug+'/hero'):raise ValueError('Damage review requires reasoning and the exact hero source')
    meta=packet['guidance'].get('meta_review')
    if meta is not None:
        # 20 Dec 2026 (owner's decision): a review may be authored against Statz's rank sample while Pred.gg cannot be read.
        if not isinstance(meta,dict):raise ValueError('Meta review requires an exact patch and ranked bracket')
        statz_sample=meta.get('sample_source','pred')=='statz'
        if meta.get('sample_source','pred') not in ('pred','statz'):raise ValueError('Meta review sample source must be pred or statz')
        # 21 Dec 2026 (owner's decision): an interim review grades the build pass's patch on a Statz sample still labelled the
        # packet's patch. It names that sample patch, and only a Statz-backed review may.
        interim=isinstance(meta,dict) and 'sample_patch' in meta
        interim_patch=(packet['guidance'].get('build_patch_review') or {}).get('patch')
        if interim and (not statz_sample or not isinstance(interim_patch,str) or not interim_patch or not isinstance(meta.get('patch'),str) or meta['sample_patch']!=packet['patch'] or meta.get('patch')!=interim_patch or meta.get('patch')==packet['patch']):raise ValueError('An interim meta review grades the build pass patch on a Statz sample labelled the packet patch')
        if not isinstance(meta,dict) or (meta.get('patch')!=packet['patch'] and not interim) or meta.get('bracket') not in BRACKETS or not meta.get('bracket_label') or meta.get('mode')!='RANKED':raise ValueError('Meta review requires an exact patch and ranked bracket')
        if not _zoned_iso(meta.get('reviewed_at')) or not meta.get('author') or not meta.get('method') or not isinstance(meta.get('tier_definitions'),dict) or set(meta['tier_definitions'])!={'S','A','B','C'}:raise ValueError('Meta review requires its author, date, method and grade definitions')
        entries=meta.get('entries');seen=set();plans={(x.get('slug'),x.get('role')) for x in packet['guidance'].get('builds',[])}
        # A new hero's reviewed plan can live in the dated patch supplement for the same patch (Valmont, 1.17).
        supplement=patch_support.load() if patch_support.PATH.exists() else {}
        packet_plans=set(plans)
        # A supplement plan re-reviewed for a later patch (the 1.17.2 build pass) counts on that patch too (17 Oct 2026).
        # A supplement plan carried forward by a later build pass (1.19, 21 Dec 2026) keeps the grade authored on the packet's patch.
        build_patch=(packet['guidance'].get('build_patch_review') or {}).get('patch')
        plans|={(x.get('slug'),x.get('role')) for x in supplement.get('plans',[]) if packet.get('patch') in (supplement.get('patch'),x.get('patch')) or (build_patch and x.get('patch')==build_patch)}
        if not isinstance(entries,list) or not entries:raise ValueError('Meta review has no entries')
        for row in entries:
            if not isinstance(row,dict) or not isinstance(row.get('evidence'),dict):raise ValueError('Meta review entries need an evidence object')
            identity=(row.get('slug'),row.get('role'))
            if identity in seen or identity not in plans or row.get('tier') not in ('S','A','B','C'):raise ValueError('Unknown or duplicate meta review hero/role/grade')
            seen.add(identity)
            if any(not isinstance(row.get(k),str) or not row[k].strip() for k in ('why','watch')) or not isinstance(row.get('ability_keys'),list) or not row['ability_keys']:raise ValueError('Meta review requires reasoning, conditions and named ability evidence')
            # patch_support adds a supplement hero only on its verified patch; elsewhere its tier stays inert, not invalid.
            if bundle and not (identity not in packet_plans and identity[0] not in bundle.get('heroes',{})) and (identity[0] not in bundle.get('heroes',{}) or any(k not in [a['key'] for a in bundle['heroes'][identity[0]]['abilities']] for k in row['ability_keys'])):raise ValueError('Meta review ability evidence does not match hero')
            e=row.get('evidence',{});n=_games(e.get('matches'));w=_games(e.get('wonGames'));rate=e.get('winRate')
            if n<100 or w>n or type(rate) not in (int,float) or not math.isfinite(rate) or abs(rate-100*w/n)>0.05:raise ValueError('Meta review needs a valid observed reference sample of at least 100 games')
            if not str(e.get('url','')).startswith('https://statz.gg/predecessor/heroes/' if statz_sample else 'https://pred.gg/') or not e.get('fetched_at'):raise ValueError('Meta review reference sample requires its source and fetch date')
            # The label of the sample a grade was judged on, when recorded, is the review's own or interim sample patch.
            # A Statz-backed grade must record that label (Codex VERIFY-7: without it the dialog dropped the judged label).
            if ('patch' in e or statz_sample) and (not isinstance(e.get('patch'),str) or e['patch'] not in {meta.get('patch'),meta.get('sample_patch')}-{None}):raise ValueError('Meta review reference sample label must be the review or sample patch')
            if not _zoned_iso(e.get('fetched_at')):raise ValueError('Meta review reference sample fetch date must be a zoned ISO date-time')
            # A grade cannot cite a sample fetched after it was judged (its recheck date, else the review date).
            if 'rechecked_at' not in row and dt.datetime.fromisoformat(e['fetched_at'].replace('Z','+00:00'))>dt.datetime.fromisoformat(meta['reviewed_at'].replace('Z','+00:00')):raise ValueError('Meta review reference sample was fetched after the review')
            if set(row)-{'slug','role','tier','why','watch','ability_keys','evidence','rechecked_at','previous_tier'}:raise ValueError('Unknown meta review entry fields')
            if 'previous_tier' in row and ('rechecked_at' not in row or row['previous_tier'] not in ('S','A','B','C') or row['previous_tier']==row['tier']):raise ValueError('A previous grade needs a recheck and a different grade')
            if 'rechecked_at' in row:
                try:recheck,reviewed,fetched=(dt.datetime.fromisoformat(str(v).replace('Z','+00:00')) for v in (row['rechecked_at'],meta['reviewed_at'],e['fetched_at']))
                except (TypeError,ValueError):recheck=None
                if not recheck or not isinstance(row['rechecked_at'],str) or any(x.tzinfo is None for x in (recheck,reviewed,fetched)) or recheck<=reviewed or fetched>recheck:raise ValueError('A recheck needs a zoned date after the review and after its reference sample')
    official_prefix=OFFICIAL_ORIGIN+'/en-US/news/patch-notes/'
    def official_url(value):
        if not isinstance(value,str) or not value.startswith(official_prefix): return False
        parsed=urllib.parse.urlsplit(value)
        return not parsed.query and not parsed.fragment and not parsed.username and len(parsed.path)>len('/en-US/news/patch-notes/')
    history=packet.get('definition_history_sources',[])
    if not isinstance(history,list): raise ValueError('Definition history must be a list')
    known_urls=set();history_versions=set()
    for source in history:
        if not isinstance(source,dict) or set(source)!={'version','url','fingerprint'} or not official_url(source.get('url')):
            raise ValueError('Definition history requires an official patch URL, version and fingerprint')
        if not re.fullmatch(r'\d+\.\d+(?:\.\d+)?',str(source['version'])) or not re.fullmatch(r'[a-f0-9]{64}',str(source['fingerprint'])):
            raise ValueError('Invalid definition history version or fingerprint')
        if source['url'] in known_urls or source['version'] in history_versions: raise ValueError('Duplicate definition history source')
        known_urls.add(source['url']);history_versions.add(source['version'])
    definitions=packet.get('reviewed_definitions',[])
    if not isinstance(definitions,list): raise ValueError('Reviewed definitions must be a list')
    definition_keys=set()
    for definition in definitions:
        required={'key','name','eternal','slot','description','source_precondition','sources'}
        if not isinstance(definition,dict) or not required.issubset(definition) or set(definition)-required-{'review_note','source_alternatives','uncertainties'}:
            raise ValueError('Reviewed definitions allow descriptive fields only')
        if any(not isinstance(definition[k],str) or not definition[k].strip() for k in ('key','name','eternal','description')):
            raise ValueError('A reviewed definition needs a name, key, Eternal and description')
        if definition['key'] in definition_keys or definition['slot'] not in ('BLESSING_MINOR_1','BLESSING_MINOR_2'):
            raise ValueError('Duplicate reviewed definition or invalid blessing slot')
        definition_keys.add(definition['key'])
        if 'review_note' in definition and not isinstance(definition['review_note'],str): raise ValueError('Review note must be text')
        if 'uncertainties' in definition:
            uncertainties=definition['uncertainties']
            if not isinstance(uncertainties,list) or not uncertainties or any(
                not isinstance(u,dict) or set(u)!={'field','detail'} or
                any(not isinstance(u[k],str) or not u[k].strip() for k in ('field','detail')) for u in uncertainties):
                raise ValueError('Unresolved description fields require nonempty field and detail text')
        pre=definition['source_precondition']
        if not isinstance(pre,dict) or pre.get('state') not in ('missing','exact'):
            raise ValueError('Reviewed definition requires an explicit source precondition')
        if pre['state']=='missing' and set(pre)!={'state'}: raise ValueError('Missing-source precondition has unexpected fields')
        if pre['state']=='exact' and (set(pre)!={'state','slot','description'} or any(not isinstance(pre[k],str) or not pre[k] for k in ('slot','description'))):
            raise ValueError('Exact-source precondition requires a slot and description')
        variants=definition.get('source_alternatives',[])
        if not isinstance(variants,list) or any(not isinstance(v,dict) or set(v)!={'slot','description'} or any(not isinstance(v[k],str) or not v[k] for k in ('slot','description')) for v in variants):
            raise ValueError('Alternative source preconditions require exact slots and descriptions')
        sources=definition['sources']
        if not isinstance(sources,list) or not sources: raise ValueError('Reviewed definition requires official sources')
        for source in sources:
            if not isinstance(source,dict) or set(source)!={'patch','url'} or not official_url(source.get('url')):
                raise ValueError('Reviewed definition requires official patch sources')
            if source['patch'] not in packet['article_fingerprints'] and source['patch'] not in history_versions:
                raise ValueError('Reviewed definition source must have a checked article fingerprint')
            if source['patch'] in history_versions and not any(s['version']==source['patch'] and s['url']==source['url'] for s in history):
                raise ValueError('Reviewed definition history URL does not match its patch')
    for r in packet.get('corrections',[]):
        path=r.get('path',[])
        allowed = (len(path)==5 and path[0]=='heroes' and path[2]=='abilities' and isinstance(path[3],int) and path[4] in ('menu_description','game_description','cooldown','cost')) or (len(path)==3 and path[0]=='perks' and path[2]=='description') or (path and path[0]=='items' and ((len(path)==3 and path[2]=='total_price') or (len(path)==4 and path[2]=='stats') or (len(path)==5 and path[2]=='effects' and isinstance(path[3],int) and path[4] in ('text','condition','cooldown'))))
        if not allowed or any(k in path for k in ('winRate','pickRate','banRate','playedGames','wonGames','hero_wide','roles','_teammates_raw')):
            raise ValueError('Guidance corrections may change descriptions/mechanics only; statistical fields are protected')
        if not str(r.get('source','')).startswith(OFFICIAL_ORIGIN+'/en-US/news/patch-notes/'): raise ValueError('Correction requires an official patch source')
        for key in ('id','patch','before','after'):
            if key not in r: raise ValueError('Correction missing '+key)
        for source in r.get('supporting_sources', []):
            if not isinstance(source,dict) or not str(source.get('url','')).startswith(OFFICIAL_ORIGIN+'/en-US/news/patch-notes/'):
                raise ValueError('Supporting corrections require an official patch source')
    for review in packet.get('description_reviews', []):
        path=review.get('path', [])
        if not (len(path)==5 and path[0]=='heroes' and path[2]=='abilities' and type(path[3]) is int and path[3]>=0 and path[4] in ('menu_description','game_description')):
            raise ValueError('Description reviews must identify an ability description')
        if not review.get('reason') or not str(review.get('source','')).startswith(OFFICIAL_ORIGIN+'/en-US/news/patch-notes/'):
            raise ValueError('Description review requires a reason and official source')
        if not isinstance(review.get('contains'),list) or not review['contains'] or any(not isinstance(s,str) or not s for s in review['contains']):
            raise ValueError('Description review requires exact nonempty source-value checks')
    for slug,roles in packet.get('planning_roles',{}).items():
        if bundle and slug not in bundle.get('heroes',{}): raise ValueError('Unknown planning hero')
        if not isinstance(roles,list) or any(r not in ROLES for r in roles): raise ValueError('Unknown planning role')
    build_keys=set()
    resolutions=packet.get('mechanics_resolutions',[])
    if not isinstance(resolutions,list):raise ValueError('Mechanics resolutions must be a list')
    known_dependencies={x['url']:x['fingerprint'] for x in history}
    # Main articles use their verified version URL, and history may use different casing.
    for version,fingerprint in packet['article_fingerprints'].items():
        for suffix in ('Patch_Notes_','Patch_notes_'):
            known_dependencies[official_prefix+suffix+version]=fingerprint
    ids=set()
    for rule in resolutions:
        path=rule.get('path',[])
        allowed=(len(path)==5 and path[0]=='heroes' and path[2]=='abilities' and type(path[3]) is int and path[3]>=0 and path[4]=='menu_description') or (len(path)==4 and path[0]=='items' and path[2:] == ['stats','Tenacity'])
        if not allowed:raise ValueError('Mechanics resolutions cannot change statistical fields')
        if rule.get('id') in ids or not rule.get('id') or rule.get('patch')!=packet['patch']:raise ValueError('Invalid mechanics review identity or patch')
        ids.add(rule['id'])
        if not isinstance(rule.get('after'),str) or not rule['after'] or not isinstance(rule.get('accepted_before'),list) or not rule['accepted_before'] or any(not isinstance(x,str) for x in rule['accepted_before']):raise ValueError('Mechanics review needs exact string preconditions')
        if not rule.get('official_dependencies') or any(known_dependencies.get(x.get('url'))!=x.get('fingerprint') for x in rule['official_dependencies']):raise ValueError('Mechanics review needs verified official dependencies')
        if not rule.get('sources') or any(not re.match(r'^https://(?:www\.predecessorgame\.com|pred\.gg)/',x.get('url','')) for x in rule['sources']):raise ValueError('Unsupported mechanics source')
        if path[0]=='items' and (rule.get('unit')!='rating' or not re.fullmatch(r'\d+(?:\.\d+)?',rule['after'])):raise ValueError('Tenacity must use an explicit nonnegative rating')
    for entry in packet.get('reviewed_catalog',[]):
        if entry.get('patch')!=packet['patch'] or not ((entry.get('slot')=='HERO_SPECIFIC_1' and isinstance(entry.get('hero'),str) and entry['hero'] and (bundle is None or entry['hero'] in bundle.get('heroes',{}))) or (entry.get('slot')=='ETERNAL_1' and entry.get('hero') is None)) or not entry.get('name') or not entry.get('description') or not re.match(r'^https://pred\.gg/(?:heroes/|eternals$)',entry.get('source','')):raise ValueError('Invalid reviewed catalog definition')
    for build in packet.get('guidance',{}).get('builds',[]):
        if not isinstance(build,dict):raise ValueError('Reviewed build must be an object')
        key=(build.get('slug'),build.get('role'))
        if key in build_keys or key[1] not in ROLES or bundle and key[0] not in bundle.get('heroes',{}):raise ValueError('Unknown or duplicate reviewed build role')
        build_keys.add(key)
        if build.get('patch')!=packet.get('patch') and not (build.get('patch_review') and build.get('patch')==(build_pass or {}).get('patch')):raise ValueError('Reviewed build patch differs from guidance without an independent review')
        for field in ('core','finish','blessings','skill_priority'):
            if not isinstance(build.get(field),list) or any(not isinstance(x,str) or not x.strip() for x in build[field]):raise ValueError('Reviewed build has invalid '+field)
        if len(build['core'])!=3 or len(build['finish'])!=3 or len(set(build['core']+build['finish']))!=6 or len(build['blessings'])!=2:raise ValueError('Reviewed build requires six unique items and two blessings')
        if 'item_notes' in build:
            notes=build['item_notes'];sequence=build['core']+build['finish']
            if not isinstance(notes,list) or len(notes)!=6:raise ValueError('Item reasoning needs six entries in purchase order')
            for name,note in zip(sequence,notes):
                if not isinstance(note,dict) or note.get('item')!=name or not isinstance(note.get('reason'),str) or not note['reason'].strip():raise ValueError('Item reasoning must match its purchase and include a reason')
                if not isinstance(note.get('ability_keys'),list) or not note['ability_keys'] or any(k not in ('LMB','RMB','Q','E','R','Passive') for k in note['ability_keys']):raise ValueError('Item reasoning needs valid supporting ability keys')
        trees=packet.get('loadout_catalog',{}).get('eternals')
        if trees is not None:
            tree=trees.get(build.get('eternal'))
            if not tree or any(n not in tree.get('BLESSING_MINOR_'+str(i+1),[]) for i,n in enumerate(build['blessings'])):raise ValueError('Blessing does not belong to the selected Eternal and slot')
        for field in ('title','why','caution','author','reviewed_at','crest','augment','eternal'):
            if not isinstance(build.get(field),str) or not build[field].strip():raise ValueError('Reviewed build missing '+field)
        if 'source_preconditions' in build:
            pre=build['source_preconditions']
            if not isinstance(pre,dict) or set(pre)!= {'abilities','items','perks'}:raise ValueError('Build preconditions require abilities, items and loadout descriptions')
            if not isinstance(pre['abilities'],dict) or not pre['abilities'] or any(k not in ('LMB','RMB','Q','E','R','Passive') or not isinstance(t,str) or not t.strip() for k,t in pre['abilities'].items()):raise ValueError('Build ability preconditions must contain named descriptions')
            if not isinstance(pre['items'],dict) or set(pre['items'])!=set(build['core']+build['finish']+[build['crest']]):raise ValueError('Build preconditions must cover all purchases and the crest')
            for value in pre['items'].values():
                if not isinstance(value,dict) or set(value)!={'stats','effects','completed_item'} or not isinstance(value['stats'],dict) or not isinstance(value['effects'],list) or not isinstance(value['completed_item'],bool):raise ValueError('Invalid item preconditions')
            if not isinstance(pre['perks'],dict) or set(pre['perks'])!=set([build['augment'],build['eternal']]+build['blessings']) or any(not isinstance(t,str) or not t.strip() for t in pre['perks'].values()):raise ValueError('Build preconditions must cover the selected loadout')
        for field in ('experimental_role','auto_recommend'):
            if field in build and not isinstance(build[field],bool):raise ValueError('Invalid role recommendation policy')
        if build.get('experimental_role') and build.get('auto_recommend') is not False:raise ValueError('Experimental roles must require manual selection')
        if 'review_evidence' in build:
            evidence=build['review_evidence']
            if not isinstance(evidence,dict) or evidence.get('source')!='Statz' or not str(evidence.get('url','')).startswith('https://statz.gg/predecessor/heroes/'):raise ValueError('Role observation requires its Statz source')
            checked_number(evidence.get('playedGames'),'role review sample',0)
            if not isinstance(evidence.get('playedGames'),int) or isinstance(evidence['playedGames'],bool):raise ValueError('Role review sample must be an integer')
            if timestamp_age(evidence.get('fetched_at')) is None or not evidence.get('dataset') or not evidence.get('bracket'):raise ValueError('Role observation requires a date, dataset and bracket')
        if build.get('damage') not in ('physical','magical','mixed','none') or build.get('style') not in ('tank','bruiser','assassin','attack','mage','enchanter','burst_carry','ability_carry'):raise ValueError('Invalid reviewed playstyle')
        if not build.get('sources') or any(not isinstance(x,dict) or not re.match(r'^https://(?:www\.predecessorgame\.com|omeda\.city|pred\.gg|statz\.gg)/',x.get('url','')) for x in build['sources']):raise ValueError('Reviewed builds require named supporting sources')


def serve(settings,no_open=False,port=4188,no_fetch=False):
    import webbrowser
    import msvcrt
    DATA_DIR.mkdir(exist_ok=True)
    identity=hashlib.sha256(str(TOOL_DIR).encode()).hexdigest()
    lockfile=(DATA_DIR/'app.lock').open('a+b'); lockfile.seek(0); lockfile.write(b'0');lockfile.flush();lockfile.seek(0)
    try: msvcrt.locking(lockfile.fileno(),msvcrt.LK_NBLCK,1)
    except OSError:
        # A launch may arrive while the first instance is still binding. Bounded wait, no duplicate process.
        for _ in range(20):
            try:
                instance=load_bundle(DATA_DIR/'instance.json'); url=instance['url']
                if not re.fullmatch(r'http://127\.0\.0\.1:\d+',url): raise ValueError('Invalid instance address')
                with urllib.request.urlopen(url+'/api/identity',timeout=1) as r: found=json.load(r)
                if found!={'app':APP_ID,'root':identity}: raise ValueError('Port belongs to another app')
                req=urllib.request.Request(url+('/api/refresh' if settings.get('force_history_refresh') else '/api/wake'),data=b'{}',headers={'Content-Type':'application/json','Origin':url,'X-Session-Token':instance['token']})
                try: urllib.request.urlopen(req,timeout=2).close()
                except urllib.error.HTTPError as e:
                    if e.code!=409: raise
                if not no_open: webbrowser.open(url)
                log('Reused running instance at '+url); return 0
            except (OSError,ValueError,KeyError): time.sleep(.15)
        raise RuntimeError('Another instance holds the app lock but did not respond. Close its terminal or wait before relaunching.')
    app=AppState(settings,no_fetch)
    try: server=ThreadingHTTPServer(('127.0.0.1',port),make_handler(app))
    except OSError: server=ThreadingHTTPServer(('127.0.0.1',0),make_handler(app))
    server.daemon_threads=True
    url='http://127.0.0.1:%d'%server.server_port
    atomic_write(DATA_DIR/'instance.json',json.dumps({'url':url,'token':app.token,'pid':os.getpid()}))
    log('OPEN '+url)
    if not no_fetch:
        if settings.get('force_history_refresh'):app.refresh(force_history=True)
        else:app.wake()
    else: app.update('Developer mode: automatic fetch disabled; displayed data is saved, not verified this session.')
    if not no_open: webbrowser.open(url)
    def idle():
        while not getattr(server,'stopped',False):
            time.sleep(5)
            if time.monotonic()-app.last_ping>180 and not app.status['busy']: server.shutdown(); break
    threading.Thread(target=idle,daemon=True).start()
    try: server.serve_forever(poll_interval=.2)
    finally:
        server.stopped=True; server.server_close()
        try: (DATA_DIR/'instance.json').unlink()
        except FileNotFoundError: pass
        lockfile.seek(0); msvcrt.locking(lockfile.fileno(),msvcrt.LK_UNLCK,1); lockfile.close()
    return 0


def main():
    parser=argparse.ArgumentParser(description='Predecessor Meta — local planning app')
    parser.add_argument('--refresh',action='store_true',help='Force a fresh collection, including cached Pred.gg detail pages')
    parser.add_argument('--bracket',choices=BRACKETS)
    parser.add_argument('--no-open',action='store_true')
    parser.add_argument('--launch',action='store_true',help='Start the app without a persistent console window')
    parser.add_argument('--once',action='store_true',help='Fetch, write bundle and export, then exit')
    parser.add_argument('--render-only',action='store_true')
    parser.add_argument('--no-fetch',action='store_true',help='Developer offline UI verification')
    parser.add_argument('--port',type=int,default=4188)
    parser.add_argument('--data-dir',type=Path,help='Isolated test data directory')
    args=parser.parse_args()
    global DATA_DIR,SNAP_DIR,LATEST_BUNDLE,SETTINGS_FILE,OUT_HTML
    if args.data_dir:
        DATA_DIR=args.data_dir.resolve(); SNAP_DIR=DATA_DIR/'snapshots'; LATEST_BUNDLE=DATA_DIR/'latest_bundle.json'; SETTINGS_FILE=DATA_DIR/'settings.json'; OUT_HTML=DATA_DIR/'Predecessor Meta.html'
    settings=load_settings()
    if args.refresh:settings['force_history_refresh']=True
    if args.bracket: settings['bracket']=args.bracket
    if args.launch:
        import subprocess
        DATA_DIR.mkdir(parents=True,exist_ok=True)
        childargs=[a for a in sys.argv[1:] if a!='--launch']
        with (DATA_DIR/'startup.log').open('a',encoding='utf-8') as out:
            child=subprocess.Popen([sys.executable,'-X','utf8',str(Path(__file__).resolve()),*childargs],cwd=TOOL_DIR,
                stdout=out,stderr=out,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        for _ in range(60):
            if child.poll() is not None:
                if child.returncode==0:return 0
                raise RuntimeError('The app could not start. Details are in data/startup.log.')
            try:
                instance=load_bundle(DATA_DIR/'instance.json')
                with urllib.request.urlopen(instance['url']+'/api/identity',timeout=.3) as response:
                    if json.load(response).get('app')==APP_ID:return 0
            except (OSError,ValueError,KeyError): pass
            time.sleep(.1)
        raise RuntimeError('Startup did not respond within six seconds. See data/startup.log.')
    if args.render_only:
        b=read_cached(settings['bracket'])
        if not b: raise ValueError('No saved bundle available to export')
        path=render(b); log('Exported '+str(path)); return 0
    if args.once:
        b=collect_bundle(settings,log); complete,reason=collection_verdict(b)
        if not complete and (bundle_is_complete(b)[0] or not primary_rows_valid(b)):
            b.setdefault('errors',[]).append({'source':'Collection validation','severity':'error','detail':reason if bundle_is_complete(b)[0] else primary_rows_problem(b)})
        save_bundle(b,DATA_DIR/('last_successful_'+settings['bracket']+'.json') if complete else DATA_DIR/'last_attempt.json',complete)
        if not complete and bundle_has_current_primary(b) and primary_rows_valid(b):save_bundle(b,DATA_DIR/('last_primary_'+settings['bracket']+'.json'))
        if not complete and bundle_is_publishable(b):save_bundle(b,DATA_DIR/('last_available_'+settings['bracket']+'.json'),False)
        render(b); log(json.dumps({'complete':complete,'reason':reason,'timings':b['timings'],'heroes':len(b['heroes']),'rows':len(b['tier_list']),'pairs':len(b['pairs'])})); return 0 if complete else 2
    return serve(settings,args.no_open,args.port,args.no_fetch)


if __name__=='__main__':
    try: sys.exit(main())
    except Exception as e:
        log('ERROR: '+str(e)); traceback.print_exc(); sys.exit(1)
