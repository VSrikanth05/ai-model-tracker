#!/usr/bin/env python3
"""
AI Model Tracker
----------------
Watches public sources (API model lists, OpenRouter, Hugging Face, GitHub,
blogs, docs pages, web-app code) for NEW AI models and features, and sends
alerts to Telegram and/or Discord.

How it works:  fetch source -> compare with what it saw last time (state/)
               -> anything new? -> alert.
The first run only saves a baseline (no alerts), so you are not flooded.

Usage:
    python tracker.py                 run every source once
    python tracker.py --loop 15       run every 15 minutes, forever
    python tracker.py --test-alert    send a test message to Telegram/Discord
    python tracker.py --only github   run only sources whose name contains "github"

Needs Python 3.11+. No extra packages.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import html
import io
import json
import os
import re
import sys
import tarfile
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATE_DIR = ROOT / "state"
FINDINGS_LOG = STATE_DIR / "findings.log"
RUNS_LOG = STATE_DIR / "runs.log"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
TIMEOUT = 30


class Skip(Exception):
    """Raised when a source can't run (e.g. missing API key). Not an error."""


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------
def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def load_dotenv(path: Path) -> None:
    """Read KEY=VALUE lines from .env into the environment (no override)."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:60] + "-" + hashlib.md5(text.encode()).hexdigest()[:6]


def http_get_bytes(url: str, headers: dict | None = None, max_bytes: int | None = None) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            data = r.read(max_bytes + 1) if max_bytes else r.read()
        if max_bytes and len(data) > max_bytes:
            raise RuntimeError(f"download bigger than {max_bytes / 1e6:.0f} MB, skipped: {url}")
        if data[:2] == b"\x1f\x8b":  # some servers gzip even when not asked
            data = gzip.decompress(data)
        return data
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code} for {url}") from None
    except urllib.error.URLError as e:
        raise RuntimeError(f"network error for {url}: {e.reason}") from None


def http_get(url: str, headers: dict | None = None) -> str:
    return http_get_bytes(url, headers).decode("utf-8", errors="replace")


def get_json(url: str, headers: dict | None = None):
    return json.loads(http_get(url, headers))


def post_json(url: str, payload: dict, headers: dict | None = None):
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "User-Agent": UA, **(headers or {})},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        body = r.read()
    try:
        return json.loads(body) if body else None
    except ValueError:
        return None


# --------------------------------------------------------------------------
# state: what we saw last time
# --------------------------------------------------------------------------
def load_state(key: str):
    p = STATE_DIR / f"{key}.json"
    if not p.exists():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def save_state(key: str, data) -> None:
    STATE_DIR.mkdir(exist_ok=True)
    (STATE_DIR / f"{key}.json").write_text(
        json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8", newline="\n"
    )


def diff_ids(key: str, current: dict[str, str]) -> list[str]:
    """
    current = {id: text to show}. Returns texts of ids never seen before.
    Remembers every id ever seen, so a model that disappears and comes back
    does not alert twice.
    """
    prev = load_state(key)
    if prev is None:
        if current:  # don't save an empty baseline (source may be blocked)
            save_state(key, sorted(current))
            log(f"  baseline saved ({len(current)} items) - alerts start next run")
        return []
    seen = set(prev)
    new = [current[i] for i in current if i not in seen]
    if new:
        save_state(key, sorted(seen | set(current))[-20000:])
    return new


# --------------------------------------------------------------------------
# source checkers - each returns a list of "new item" strings
# --------------------------------------------------------------------------
def check_json_list(src: dict, key: str, cfg: dict) -> list[str]:
    """Any JSON API that returns a list of models (OpenAI, Anthropic, Gemini, OpenRouter...)."""
    headers = dict(src.get("headers", {}))
    key_env = src.get("key_env")
    if key_env:
        api_key = os.environ.get(key_env, "").strip()
        if not api_key:
            raise Skip(f"no {key_env} in .env")
        headers[src.get("auth_header", "Authorization")] = src.get("auth_prefix", "Bearer ") + api_key
    data = get_json(src["url"], headers)
    items = data.get(src["list_key"], []) if src.get("list_key") else data
    id_key, label_key = src.get("id_key", "id"), src.get("label_key")
    track = src.get("track_fields", [])
    per = src.get("price_per", "token")
    current, fields_now = {}, {}
    for mid, it in _iter_models(items, id_key, src.get("group_key")):
        label = it.get(label_key) if label_key else None
        text = f"{mid} — {label}" if label and label != mid else mid
        if track:
            vals = [_dig(it, p) for p in track]
            fields_now[mid] = [None if v is None else str(v) for v in vals]
            text += "  [" + ", ".join(_fmt_field(p, v, per) for p, v in zip(track, vals)) + "]"
        current[mid] = text
    out = diff_ids(key, current)
    if track:
        out += _field_changes(f"{key}-fields", track, fields_now, per, src.get("min_change_pct", 10))
    return out


def _iter_models(items, id_key: str, group_key: str | None):
    """
    Yields (model_id, model_dict) from the common shapes:
      list   [{"id": ...}, ...]                     (OpenAI-style)
      dict   {"model-id": {...}, ...}               (LiteLLM prices file)
      groups {"provider": {"models": {"id": {...}}}} (models.dev, group_key="models")
    """
    if isinstance(items, dict):
        for k, v in items.items():
            if not isinstance(v, dict):
                continue
            if group_key:
                for mk, mv in (v.get(group_key) or {}).items():
                    if isinstance(mv, dict):
                        yield f"{k}/{mk}", mv
            elif k != "sample_spec":  # LiteLLM's example entry
                yield str(k), v
        return
    for it in items:
        if isinstance(it, str):
            yield it, {}
        elif isinstance(it, dict) and it.get(id_key):
            yield str(it[id_key]), it


def _dig(obj, path: str):
    """_dig(item, 'pricing.prompt') -> item['pricing']['prompt']"""
    for part in path.split("."):
        if not isinstance(obj, dict):
            return None
        obj = obj.get(part)
    return obj


def _fmt_field(path: str, v, per: str = "token") -> str:
    """per = 'token' (OpenRouter, LiteLLM: $ per token) or 'million' (models.dev)."""
    if v is None:
        return "?"
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    p = path.lower()
    if any(w in p for w in ("pricing", "cost", "price")):
        name = "out" if any(w in p for w in ("output", "completion")) else "in"
        if f == 0:
            return f"{name} FREE"
        if f < 0:
            return f"{name} variable"
        return f"{name} ${f * (1e6 if per == 'token' else 1):.4g}/M"
    if "context" in p or "input_tokens" in p:
        return f"{f / 1e6:.3g}M ctx" if f >= 1e6 else f"{f / 1e3:.3g}K ctx"
    return f"{path} {v}"


def _big_change(old, new, min_pct: float) -> bool:
    """True if a value changed by at least min_pct %, or went to/from 0 / missing."""
    try:
        o, n = float(old), float(new)
    except (TypeError, ValueError):
        return old != new
    if o == 0 or n == 0:
        return o != n
    return abs(n - o) / abs(o) * 100 >= min_pct


def _field_changes(fkey: str, track: list[str], fields_now: dict, per: str = "token",
                   min_pct: float = 10) -> list[str]:
    """Alert when a known model's price / context length changes by >= min_pct %."""
    prev = load_state(fkey)
    out = []
    if prev is None:
        save_state(fkey, fields_now)
        log(f"  price/context baseline saved ({len(fields_now)} models)")
        return out
    changed = False
    for mid, vals in fields_now.items():
        old = prev.get(mid)
        if old == vals:
            continue
        changed = True
        if old is not None:
            diffs = [f"{_fmt_field(p, o, per)} → {_fmt_field(p, n, per)}"
                     for p, o, n in zip(track, old, vals) if o != n and _big_change(o, n, min_pct)]
            if diffs:  # small price wiggles are saved silently
                out.append(f"💲 {mid}: " + "; ".join(diffs))
        prev[mid] = vals
    if changed:  # only rewrite the file when something actually changed
        save_state(fkey, prev)
    return out


def check_huggingface(src: dict, key: str, cfg: dict) -> list[str]:
    """Newest model repos created by each org on Hugging Face."""
    headers = {}
    if os.environ.get("HF_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['HF_TOKEN']}"
    out = []
    for org in src["orgs"]:
        url = (f"https://huggingface.co/api/models?author={urllib.parse.quote(org)}"
               f"&sort=createdAt&direction=-1&limit={src.get('per_org', 30)}")
        try:
            current = {m["id"]: f"{m['id']}  https://huggingface.co/{m['id']}"
                       for m in get_json(url, headers)}
            # one baseline per org, so adding an org later doesn't flood you
            out += diff_ids(f"{key}-{slug(org)}", current)
        except Exception as e:  # one bad org shouldn't kill the rest
            log(f"  ! {org}: {e}")
    return out


def check_github(src: dict, key: str, cfg: dict) -> list[str]:
    """Commits, pull requests and releases in key repos whose title mentions a model."""
    headers = {"Accept": "application/vnd.github+json"}
    if os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['GITHUB_TOKEN']}"
    kw = re.compile(src.get("keywords", "."), re.I)
    api = "https://api.github.com/repos"
    out = []
    for repo in src["repos"]:
        current = {}
        try:
            for c in get_json(f"{api}/{repo}/commits?per_page=50", headers):
                msg = c["commit"]["message"].splitlines()[0][:200]
                if kw.search(msg):
                    current[c["sha"]] = f"[{repo}] {msg}  {c['html_url']}"
            if src.get("pulls", True):
                # PRs show up while they're still being worked on - earlier than commits
                for p in get_json(f"{api}/{repo}/pulls?state=all&sort=created&direction=desc&per_page=30", headers):
                    if kw.search(p["title"]):
                        current[f"pr:{p['number']}"] = f"[{repo}] PR #{p['number']} {p['title'][:200]}  {p['html_url']}"
            if src.get("releases", True):
                for r in get_json(f"{api}/{repo}/releases?per_page=10", headers):
                    title = f"{r.get('tag_name', '')} {r.get('name') or ''}".strip()
                    if kw.search(title):
                        current[f"rel:{r['id']}"] = f"[{repo}] release {title}  {r['html_url']}"
            out += diff_ids(f"{key}-{slug(repo)}", current)
        except Exception as e:
            log(f"  ! {repo}: {e}")
    return out


def check_npm(src: dict, key: str, cfg: dict) -> list[str]:
    """
    npm packages (CLIs like Claude Code, Codex, Gemini CLI). Alerts on every new
    version per dist-tag (latest / next / alpha / nightly...). With `scan`, it
    also downloads the new version's package and pulls out model-like names,
    so a model mentioned in the code shows up the minute the version ships.
    """
    tag_ignore = re.compile(src.get("tag_ignore", r"darwin|linux|win32|^release-|staging|^false$"), re.I)
    scan_map = src.get("scan", {})
    scan_tags = src.get("scan_tags", ["latest", "next"])
    out = []
    for pkg in src["packages"]:
        try:
            tags = get_json(f"https://registry.npmjs.org/-/package/{pkg.replace('/', '%2f')}/dist-tags")
        except Exception as e:
            log(f"  ! {pkg}: {e}")
            continue
        tags = {t: v for t, v in tags.items() if not tag_ignore.search(t)}
        current = {f"{t}@{v}": f"{pkg} {t} → {v}  https://www.npmjs.com/package/{pkg}/v/{v}"
                   for t, v in tags.items()}
        tkey = f"{key}-{slug(pkg)}"
        prev = load_state(tkey)
        out += diff_ids(tkey, current)

        scan_pkg = scan_map.get(pkg)
        if not scan_pkg:
            continue
        skey = f"{key}-scan-{slug(scan_pkg)}-{SCAN_TAG}"
        if load_state(skey) is None:
            versions = [tags["latest"]] if "latest" in tags else []  # first time: baseline
        elif prev is None:
            versions = []
        else:
            versions = list(dict.fromkeys(
                v for t, v in tags.items() if t in scan_tags and f"{t}@{v}" not in prev))
        found = {}
        for v in versions:
            for name in scan_npm_package(scan_pkg, v, src.get("max_scan_mb", 600)):
                found.setdefault(name, f"{name}   (in {scan_pkg} {v} code)")
        if found:
            out += diff_ids(skey, found)
    return out


def scan_npm_package(pkg: str, version: str, max_mb: float) -> set[str]:
    meta = get_json(f"https://registry.npmjs.org/{pkg}/{version}")
    size = meta["dist"].get("unpackedSize", 0)
    if size > max_mb * 1e6:
        log(f"  {pkg} {version} is {size / 1e6:.0f} MB > max_scan_mb={max_mb}, not scanned")
        return set()
    log(f"  scanning {pkg} {version} ({size / 1e6:.0f} MB)…")
    names = scan_archive(http_get_bytes(meta["dist"]["tarball"]))  # already un-gzipped -> .tar
    log(f"  {len(names)} model-like names in {pkg} {version}")
    return names


def scan_archive(raw: bytes) -> set[str]:
    """Model-like names inside a .tar (npm) or .zip (.vsix). Read in memory only -
    nothing is extracted to disk or run."""
    pat = re.compile(DEFAULT_MODEL_PATTERN.encode(), re.I)
    ignore = re.compile(DEFAULT_IGNORE, re.I)
    names = set()

    def scan(data: bytes):
        for hit in pat.finditer(data):
            n = hit.group(0).decode("latin-1").lower()
            if not ignore.search(n):
                names.add(n)

    if raw[:4] == b"PK\x03\x04":
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            for info in zf.infolist():
                if not info.is_dir():
                    scan(zf.read(info))
    else:
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:*") as tf:
            for m in tf:
                if m.isfile():
                    scan(tf.extractfile(m).read())
    return names


MARKETPLACE = "https://marketplace.visualstudio.com/_apis/public/gallery/extensionquery"


def check_vscode(src: dict, key: str, cfg: dict) -> list[str]:
    """
    VS Code Marketplace extensions (Copilot Chat, Gemini Code Assist, Cline...).
    Alerts on new versions, pre-releases included. Extensions listed in `scan`
    are downloaded on a new version and searched for model names.
    """
    ids = src["extensions"]
    body = {"filters": [{"criteria": [{"filterType": 7, "value": x} for x in ids],
                         "pageSize": len(ids)}],
            "flags": 1 | 16 | 128}  # versions + version properties + asset URLs
    d = post_json(MARKETPLACE, body, {"Accept": "application/json;api-version=7.2-preview.1"})
    scan_set = {s.lower() for s in src.get("scan", [])}
    keep = src.get("versions", 10)
    max_bytes = int(src.get("max_scan_mb", 300) * 1e6)
    out = []
    for e in d["results"][0]["extensions"]:
        ext_id = f"{e['publisher']['publisherName']}.{e['extensionName']}"
        seen = {}  # newest first: version -> (is_prerelease, asset_uri)
        for v in e["versions"]:
            if v["version"] in seen:
                continue  # same version for another platform
            pre = any(p.get("key") == "Microsoft.VisualStudio.Code.PreRelease" and p.get("value") == "true"
                      for p in v.get("properties", []))
            seen[v["version"]] = (pre, v.get("assetUri"))
            if len(seen) >= keep:
                break
        current = {ver: f"{ext_id} {'pre-release ' if pre else ''}{ver}  "
                        f"https://marketplace.visualstudio.com/items?itemName={ext_id}"
                   for ver, (pre, _) in seen.items()}
        tkey = f"{key}-{slug(ext_id)}"
        prev = load_state(tkey)
        out += diff_ids(tkey, current)

        if ext_id.lower() not in scan_set or not seen:
            continue
        skey = f"{key}-scan-{slug(ext_id)}-{SCAN_TAG}"
        if load_state(skey) is None:
            versions = [next(iter(seen))]  # first time: baseline from the newest
        elif prev is None:
            versions = []
        else:
            versions = [v for v in seen if v not in prev][:3]
        found = {}
        for ver in versions:
            try:
                log(f"  scanning {ext_id} {ver}…")
                raw = http_get_bytes(f"{seen[ver][1]}/Microsoft.VisualStudio.Services.VSIXPackage",
                                     max_bytes=max_bytes)
                names = scan_archive(raw)
                log(f"  {len(names)} model-like names in {ext_id} {ver}")
                for n in names:
                    found.setdefault(n, f"{n}   (in {ext_id} {ver} code)")
            except Exception as ex:
                log(f"  ! scan {ext_id} {ver}: {ex}")
        if found:
            out += diff_ids(skey, found)
    return out


def parse_feed(raw: bytes) -> list[tuple[str, str, str]]:
    """RSS or Atom -> [(id, title, link)]"""
    root = ET.fromstring(raw)
    out = []
    for el in root.iter():
        if el.tag.split("}")[-1] not in ("item", "entry"):
            continue
        title = link = guid = ""
        for ch in el:
            t = ch.tag.split("}")[-1]
            if t == "title":
                title = (ch.text or "").strip()
            elif t == "link" and (not link) and ch.get("rel") in (None, "alternate"):
                link = ch.get("href") or (ch.text or "").strip()
            elif t in ("guid", "id"):
                guid = (ch.text or "").strip()
        out.append((link or guid or title, title, link))
    return out


def check_rss(src: dict, key: str, cfg: dict) -> list[str]:
    """New posts on company blogs / news feeds."""
    out = []
    for feed in src["feeds"]:
        try:
            current = {ident: f"{title}  {link}"
                       for ident, title, link in parse_feed(http_get_bytes(feed))}
            out += diff_ids(f"{key}-{slug(feed)}", current)
        except Exception as e:
            log(f"  ! {feed}: {e}")
    return out


def html_to_lines(raw: str) -> list[str]:
    s = re.sub(r"(?is)<(script|style|noscript|svg|head)[^>]*>.*?</\1>", " ", raw)
    s = re.sub(r"(?i)<br\s*/?>|</(p|div|li|h[1-6]|tr|td|th|section|article|pre|code|table)>", "\n", s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    lines, seen = [], set()
    for line in s.splitlines():
        line = re.sub(r"\s+", " ", line).strip()
        if len(line) >= 3 and line not in seen:
            seen.add(line)
            lines.append(line)
    return lines


def _line_hash(line: str) -> str:
    return hashlib.sha1(line.encode("utf-8")).hexdigest()[:12]


# Lines that come and go on docs pages without meaning anything (cookie banners...)
PAGE_NOISE = r"cookie|consent|accept all|reject all|privacy (policy|settings)|opens in new tab|^customize\b"


def check_page(src: dict, key: str, cfg: dict) -> list[str]:
    """Docs / pricing / changelog page: alert on lines that were added."""
    noise = re.compile(src.get("ignore", PAGE_NOISE), re.I)
    lines = [l for l in html_to_lines(http_get(src["url"])) if not noise.search(l)]
    if not lines:
        raise RuntimeError("page has no readable text (built by JavaScript?) - use type = \"bundle\" for it")
    # State keeps short fingerprints of lines, not the lines themselves, and is
    # only rewritten when the set of lines really changed - keeps the repo small.
    now = {_line_hash(l) for l in lines}
    prev = load_state(key)
    if isinstance(prev, list):  # old format: full lines
        prev = {"hashes": sorted({_line_hash(l) for l in prev})}
    if prev is None:
        save_state(key, {"hashes": sorted(now)})
        log(f"  baseline saved ({len(lines)} lines) - alerts start next run")
        return []
    prev_set = set(prev["hashes"])
    if len(now) < 0.3 * len(prev_set):
        log("  ! page looks very different (blocked? redesign?) - keeping old baseline")
        return []
    added = [l for l in lines if _line_hash(l) not in prev_set]
    if now != prev_set:
        save_state(key, {"hashes": sorted(now)})
    if src.get("only_matching"):
        hot = hot_regex(cfg)
        added = [l for l in added if hot.search(l)]
    return [l[:300] for l in added]


DEFAULT_MODEL_PATTERN = (
    r"\b(?:"
    r"(?:gpt|o[1-9]|claude|gemini|gemma|llama|qwen|deepseek|sora|veo|imagen|lyria|nano-banana"
    r"|minimax|glm|kimi|nova|genie|mimo"                           # other model families
    r"|astra|krypton|helium|gluon|cobalt|argon|neon|pixelbot)"     # known codenames
    r"-[a-z0-9][a-z0-9.\-]{0,40}[a-z0-9]"
    # grok needs a version number (grok-4-fast), else CSS hashes like grok-1dxz92u match
    r"|grok-\d+(?:\.\d+)?(?:-[a-z0-9][a-z0-9.\-]{0,30}[a-z0-9])?\b"
    r")"
)
# UI/CSS names that look like models but aren't (gemini-u-top-priority-bg, cobalt-blue ...)
DEFAULT_IGNORE = (
    r"-bg\b|-text\b|gradient|css|uiserver|hover|dialog|banner|tile|loading|"
    r"-link\b|-icon|-button|\.(mp3|mp4|png|svg|webp|js)$|suggestion|signed-out|panel|"
    r"-(blue|red|green|gray|grey|white|black|purple|orange|yellow|pink)\b|-\d00\b"
)


def pattern_tag(pattern: str) -> str:
    """Short fingerprint of a pattern. Scan baselines are keyed by it, so changing
    the pattern starts a fresh baseline instead of alerting on every old name."""
    return "p" + hashlib.md5(pattern.encode()).hexdigest()[:6]


# Package scans (npm, VS Code) use the default pattern; the tag in their state
# file name changes whenever the pattern does, which starts a fresh baseline.
SCAN_TAG = pattern_tag(DEFAULT_MODEL_PATTERN + DEFAULT_IGNORE)


def check_bundle(src: dict, key: str, cfg: dict) -> list[str]:
    """
    Download a web app's HTML + JavaScript files and pull out model-like names
    (e.g. 'gemini-4-pro-preview'). New names often show up in code before launch.
    """
    page_url = src["url"]
    raw = http_get(page_url)
    script_urls = re.findall(r"""<script[^>]+src=["']([^"']+)["']""", raw, re.I)
    script_urls += re.findall(r"""<link[^>]+href=["']([^"']+\.m?js)["']""", raw, re.I)  # modulepreload
    script_urls = list(dict.fromkeys(script_urls))  # dedupe, keep order
    texts = [raw]
    for s in script_urls[: src.get("max_scripts", 40)]:
        try:
            texts.append(http_get(urllib.parse.urljoin(page_url, s)))
        except Exception as e:
            log(f"  ! script {s[:60]}: {e}")
    pattern = src.get("pattern", DEFAULT_MODEL_PATTERN)
    pat = re.compile(pattern, re.I)
    ignore_src = src.get("ignore", DEFAULT_IGNORE)
    ignore = re.compile(ignore_src, re.I) if ignore_src else None
    found = {}
    for t in texts:
        for m in pat.finditer(t):
            name = m.group(0).lower()
            if not (ignore and ignore.search(name)):
                found[name] = name
    log(f"  scanned {len(texts)} files, {len(found)} model-like names")
    return diff_ids(f"{key}-{pattern_tag(pattern + ignore_src)}", found)


CHECKERS = {
    "json_list": check_json_list,
    "huggingface": check_huggingface,
    "github": check_github,
    "npm": check_npm,
    "vscode": check_vscode,
    "rss": check_rss,
    "page": check_page,
    "bundle": check_bundle,
}


# --------------------------------------------------------------------------
# alerts
# --------------------------------------------------------------------------
def hot_regex(cfg: dict) -> re.Pattern:
    words = cfg.get("alerts", {}).get("hot", [])
    return re.compile("|".join(f"(?:{w})" for w in words) if words else r"(?!x)x", re.I)


def format_block(src: dict, items: list[str], cfg: dict) -> str:
    hot = hot_regex(cfg)
    items = sorted(items, key=lambda x: not hot.search(x))  # hot ones first
    limit = cfg.get("settings", {}).get("max_items_per_alert", 15)
    lines = [f"🛰 {src['name']} — {len(items)} new"]
    for it in items[:limit]:
        lines.append(("🔥 " if hot.search(it) else "• ") + it)
    if len(items) > limit:
        lines.append(f"…and {len(items) - limit} more")
    if src.get("link") or src.get("url"):
        lines.append(f"↗ {src.get('link') or src.get('url')}")
    return "\n".join(lines)


def chunks(text: str, size: int):
    while text:
        yield text[:size]
        text = text[size:]


# Discord: each kind of alert goes to its own channel. The webhook for channel X
# comes from DISCORD_WEBHOOK_X; if that one isn't set, DISCORD_WEBHOOK_URL is used,
# so nothing is lost while you're still setting channels up.
DISCORD_CHANNELS = {
    "hot":    "every 🔥 item from any source",
    "code":   "model names found in web-app, npm and VS Code code + new versions",
    "models": "new models on OpenRouter, LiteLLM, Vercel, OpenCode, Hugging Face",
    "prices": "price and context-length changes",
    "github": "commits, pull requests and releases",
    "news":   "official blogs, news, docs and changelogs",
}
TYPE_CHANNEL = {"bundle": "code", "npm": "code", "vscode": "code",
                "json_list": "models", "huggingface": "models",
                "github": "github", "rss": "news", "page": "news"}


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def discord_url(channel: str) -> str:
    if channel == "hot":  # extra copy - never falls back, or the main channel gets doubles
        return _env("DISCORD_WEBHOOK_HOT")
    return _env(f"DISCORD_WEBHOOK_{channel.upper()}") or _env("DISCORD_WEBHOOK_URL")


def telegram_ready() -> bool:
    return bool(_env("TELEGRAM_BOT_TOKEN") and _env("TELEGRAM_CHAT_ID"))


def send_telegram(text: str) -> None:
    try:
        for c in chunks(text, 4000):
            post_json(f"https://api.telegram.org/bot{_env('TELEGRAM_BOT_TOKEN')}/sendMessage",
                      {"chat_id": _env("TELEGRAM_CHAT_ID"), "text": c, "disable_web_page_preview": True})
    except Exception as e:
        log(f"! Telegram send failed: {type(e).__name__}")  # never print the URL: it holds the token


def webhook_problem(url: str) -> str:
    """Says what's wrong with a webhook secret without ever printing it."""
    if re.fullmatch(r"https://(?:\w+\.)?discord(?:app)?\.com/api/webhooks/\d+/[\w-]+", url):
        return ""
    if "=" in url and url.split("=", 1)[0].isupper():
        return "it starts with a NAME= part - paste only the https://discord.com/api/webhooks/... link"
    if not url.startswith("https://"):
        return "it doesn't start with https:// - paste only the https://discord.com/api/webhooks/... link"
    if "discord" not in url:
        return "it isn't a discord.com webhook link"
    if any(c.isspace() for c in url) or url.startswith(("'", '"')) or url.endswith(("'", '"')):
        return "it has spaces or quotes in it"
    return f"it doesn't look like a full webhook link ({len(url)} characters, a full one is about 120)"


def send_discord(url: str, text: str, channel: str = "") -> None:
    bad = webhook_problem(url)
    if bad:
        log(f"! Discord webhook{f' for #{channel}' if channel else ''} is wrong: {bad}")
        return
    try:
        for c in chunks(text, 1900):
            post_json(url, {"content": c, "flags": 4})  # 4 = no link previews, keeps channels tidy
            time.sleep(1)  # stay under Discord's rate limit
    except Exception as e:
        log(f"! Discord send failed{f' (#{channel})' if channel else ''}: {type(e).__name__}")


def split_discord(cfg: dict) -> bool:
    """[alerts] discord_channels = true -> one channel per kind; false -> all in one."""
    return bool(cfg.get("alerts", {}).get("discord_channels", False))


def deliver(src: dict, items: list[str], cfg: dict) -> None:
    """
    Telegram: one message per source. Discord: one message per source in the main
    channel (DISCORD_WEBHOOK_URL), or - with discord_channels = true - items split
    into channels by kind, plus a copy of every 🔥 item in the hot channel.
    [alerts] telegram / discord = "all" or "hot" limits either one to 🔥 items.
    """
    modes = cfg.get("alerts", {})
    hot = hot_regex(cfg)
    only_hot = lambda its: [i for i in its if hot.search(i)]

    tg_items = only_hot(items) if modes.get("telegram", "all") == "hot" else items
    if telegram_ready() and tg_items:
        send_telegram(format_block(src, tg_items, cfg))

    if not split_discord(cfg):
        dc_items = only_hot(items) if modes.get("discord", "all") == "hot" else items
        if dc_items and _env("DISCORD_WEBHOOK_URL"):
            send_discord(_env("DISCORD_WEBHOOK_URL"), format_block(src, dc_items, cfg))
        if not (telegram_ready() or _env("DISCORD_WEBHOOK_URL")):
            log("(no Telegram/Discord set in .env - printing only)")
        return

    groups: dict[str, list[str]] = {}
    for it in items:
        ch = "prices" if it.startswith("💲") else src.get("channel") or TYPE_CHANNEL.get(src["type"], "news")
        groups.setdefault(ch, []).append(it)
    for ch, its in groups.items():
        if modes.get("discord", "all") == "hot":
            its = only_hot(its)
        url = discord_url(ch)
        if its and url:
            send_discord(url, format_block(src, its, cfg), ch)
    if only_hot(items) and discord_url("hot"):
        send_discord(discord_url("hot"), format_block(src, only_hot(items), cfg), "hot")

    if not (telegram_ready() or _env("DISCORD_WEBHOOK_URL")
            or any(discord_url(c) for c in DISCORD_CHANNELS)):
        log("(no Telegram/Discord set in .env - printing only)")


def send_test_alert(cfg: dict) -> None:
    """One Telegram message, and one message in every Discord channel you've set up."""
    where = "GitHub (24/7 runs)" if _env("GITHUB_ACTIONS") else "your PC"
    sent = []
    if telegram_ready():
        send_telegram(f"✅ AI Model Tracker test from {where} - Telegram alerts are working.")
        sent.append("Telegram")
    if _env("DISCORD_WEBHOOK_URL"):
        what = ("Gets anything whose own channel isn't set up." if split_discord(cfg)
                else "Every alert and the daily ✅ status report come here.")
        send_discord(_env("DISCORD_WEBHOOK_URL"), f"✅ AI Model Tracker test from {where}. {what}")
        sent.append("Discord")
    for ch, desc in (DISCORD_CHANNELS.items() if split_discord(cfg) else []):
        url = _env(f"DISCORD_WEBHOOK_{ch.upper()}")
        if url:
            send_discord(url, f"✅ Test from {where} - this is the **{ch}** channel. It gets: {desc}.", ch)
            sent.append(f"Discord #{ch}")
    log("test sent to: " + (", ".join(sent) if sent else "nothing - no Telegram/Discord set in .env"))


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------
def local_now(cfg: dict) -> datetime:
    """Now in your time zone ([settings] timezone = "+05:30"), for logs and the daily report."""
    m = re.fullmatch(r"([+-])(\d{1,2}):?(\d{2})?", cfg.get("settings", {}).get("timezone", "+00:00"))
    sign, hh, mm = (m.groups() if m else ("+", "0", "0"))
    off = (int(hh) * 60 + int(mm or 0)) * (1 if sign == "+" else -1)
    from datetime import timedelta
    name = cfg.get("settings", {}).get("timezone_name")
    tz = timezone(timedelta(minutes=off), name) if name else timezone(timedelta(minutes=off))
    return datetime.now(tz)


def write_run_log(cfg: dict, stats: dict) -> None:
    """One line per run in state/runs.log (newest last, keeps about a month)."""
    now = local_now(cfg)
    line = (f"{now:%Y-%m-%d %H:%M} {now.tzname()}  ok={stats['ok']} errors={len(stats['errors'])} "
            f"new={stats['new']}  took={stats['secs']}s")
    if stats["found"]:
        line += "  new from: " + ", ".join(f"{n} ({c})" for n, c in stats["found"].items())
    if stats["errors"]:
        line += "  failed: " + ", ".join(stats["errors"])
    STATE_DIR.mkdir(exist_ok=True)
    keep = cfg.get("settings", {}).get("run_log_lines", 3000)
    old = RUNS_LOG.read_text(encoding="utf-8").splitlines() if RUNS_LOG.exists() else []
    RUNS_LOG.write_text("\n".join((old + [line])[-keep:]) + "\n", encoding="utf-8", newline="\n")


def heartbeat(cfg: dict, stats: dict) -> None:
    """
    Counts runs since the last report and, once a day at [alerts] status_hour (your
    time), posts "✅ tracker alive: N runs, N new, errors..." to Telegram and Discord.
    So silence never leaves you guessing whether it's still running.
    """
    hb = load_state("heartbeat") or {}
    hb["runs"] = hb.get("runs", 0) + 1
    hb["new"] = hb.get("new", 0) + stats["new"]
    errs = hb.setdefault("errors", {})
    for name in stats["errors"]:
        errs[name] = errs.get(name, 0) + 1
    now = local_now(cfg)
    hb.setdefault("since", f"{now:%d %b %H:%M}")
    hour = cfg.get("alerts", {}).get("status_hour", 9)
    if hour is not False and hb.get("sent_on") != f"{now:%Y-%m-%d}" and now.hour >= int(hour):
        lines = [f"✅ AI Model Tracker is running — daily status ({now:%d %b %H:%M} {now.tzname()})",
                 f"• {hb['runs']} run{'s' if hb['runs'] != 1 else ''} since {hb['since']}, last one just now",
                 f"• {hb['new']} new item(s) found and sent" if hb["new"] else "• no new items since the last report",
                 f"• {stats['ok']} sources checked OK this run"]
        if errs:
            lines.append("• sources with errors: " + ", ".join(f"{n} ({c}x)" for n, c in errs.items()))
        lines.append("Full run log: state/runs.log in the GitHub repo")
        text = "\n".join(lines)
        log("daily status:\n" + text)
        if telegram_ready():
            send_telegram(text)
        if _env("DISCORD_WEBHOOK_URL"):
            send_discord(_env("DISCORD_WEBHOOK_URL"), text)
        hb = {"sent_on": f"{now:%Y-%m-%d}", "runs": 0, "new": 0, "errors": {},
              "since": f"{now:%d %b %H:%M}"}
    save_state("heartbeat", hb)


def run_once(cfg: dict, only: str | None = None) -> int:
    total = 0
    started = time.time()
    stats = {"ok": 0, "errors": [], "new": 0, "found": {}}
    for src in cfg.get("source", []):
        if not src.get("enabled", True):
            continue
        if only and only.lower() not in src["name"].lower():
            continue
        log(f"→ {src['name']}")
        try:
            items = CHECKERS[src["type"]](src, slug(src["name"]), cfg)
        except Skip as e:
            log(f"  skipped: {e}")
            continue
        except Exception as e:
            log(f"  ! error: {e}")
            stats["errors"].append(src["name"])
            continue
        stats["ok"] += 1
        if not items:
            continue
        total += len(items)
        stats["found"][src["name"]] = len(items)
        block = format_block(src, items, cfg)
        print("\n" + block + "\n", flush=True)
        STATE_DIR.mkdir(exist_ok=True)
        with FINDINGS_LOG.open("a", encoding="utf-8", newline="\n") as f:
            f.write(f"\n=== {datetime.now(timezone.utc).isoformat(timespec='seconds')}\n{block}\n")
        deliver(src, items, cfg)
    log(f"done - {total} new item(s), {stats['ok']} sources OK, {len(stats['errors'])} with errors")
    if not only:  # test runs of one source don't count
        stats.update(new=total, secs=round(time.time() - started))
        write_run_log(cfg, stats)
        heartbeat(cfg, stats)
    return total


def find_chat_id() -> None:
    """Asks Telegram which chats have messaged your bot and prints their IDs."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        log("Put TELEGRAM_BOT_TOKEN=<token from @BotFather> in .env first.")
        return
    try:
        data = get_json(f"https://api.telegram.org/bot{token}/getUpdates")
    except Exception:
        log("Telegram refused the token - copy it again from @BotFather.")
        return
    chats = {}
    for u in data.get("result", []):
        msg = u.get("message") or u.get("channel_post") or u.get("my_chat_member") or {}
        chat = msg.get("chat")
        if chat:
            chats[chat["id"]] = chat.get("title") or chat.get("first_name") or chat.get("username") or ""
    if not chats:
        log("No messages yet. Open your bot in Telegram, press Start / send 'hi', then run this again.")
        return
    for cid, name in chats.items():
        print(f"TELEGRAM_CHAT_ID={cid}    ({name})")
    log("Copy that line into .env (and add it as a GitHub secret).")


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="AI model tracker")
    ap.add_argument("--config", default=str(ROOT / "config.toml"))
    ap.add_argument("--loop", type=float, metavar="MINUTES", help="repeat every N minutes")
    ap.add_argument("--only", help="run only sources whose name contains this text")
    ap.add_argument("--test-alert", action="store_true", help="send a test message and exit")
    ap.add_argument("--find-chat-id", action="store_true",
                    help="print your Telegram chat ID (needs TELEGRAM_BOT_TOKEN in .env)")
    args = ap.parse_args()

    load_dotenv(ROOT / ".env")
    cfg = tomllib.loads(Path(args.config).read_text(encoding="utf-8"))
    global TIMEOUT
    TIMEOUT = cfg.get("settings", {}).get("timeout_seconds", 30)

    if args.find_chat_id:
        find_chat_id()
        return

    if args.test_alert:
        send_test_alert(cfg)
        return

    while True:
        run_once(cfg, args.only)
        if not args.loop:
            break
        log(f"sleeping {args.loop} min…")
        time.sleep(args.loop * 60)


if __name__ == "__main__":
    main()
