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
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATE_DIR = ROOT / "state"
FINDINGS_LOG = STATE_DIR / "findings.log"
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


def http_get_bytes(url: str, headers: dict | None = None) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            data = r.read()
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


def post_json(url: str, payload: dict) -> None:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "User-Agent": UA},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        r.read()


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
    current, fields_now = {}, {}
    for it in items:
        if isinstance(it, str):
            current[it] = it
            continue
        mid = it.get(id_key)
        if not mid:
            continue
        mid = str(mid)
        label = it.get(label_key) if label_key else None
        text = f"{mid} — {label}" if label and label != mid else mid
        if track:
            vals = [_dig(it, p) for p in track]
            fields_now[mid] = [None if v is None else str(v) for v in vals]
            text += "  [" + ", ".join(_fmt_field(p, v) for p, v in zip(track, vals)) + "]"
        current[mid] = text
    out = diff_ids(key, current)
    if track:
        out += _field_changes(f"{key}-fields", track, fields_now)
    return out


def _dig(obj, path: str):
    """_dig(item, 'pricing.prompt') -> item['pricing']['prompt']"""
    for part in path.split("."):
        if not isinstance(obj, dict):
            return None
        obj = obj.get(part)
    return obj


def _fmt_field(path: str, v) -> str:
    if v is None:
        return "?"
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    if path.startswith("pricing."):
        name = path.split(".")[-1]
        if f == 0:
            return f"{name} FREE"
        if f < 0:
            return f"{name} variable"
        return f"{name} ${f * 1e6:.2f}/M"
    if "context" in path:
        return f"{f / 1e6:.3g}M ctx" if f >= 1e6 else f"{f / 1e3:.3g}K ctx"
    return f"{path} {v}"


def _field_changes(fkey: str, track: list[str], fields_now: dict) -> list[str]:
    """Alert when a known model's price / context length changes."""
    prev = load_state(fkey)
    out = []
    if prev is not None:
        for mid, vals in fields_now.items():
            old = prev.get(mid)
            if old is None or old == vals:
                continue
            diffs = [f"{_fmt_field(p, o)} → {_fmt_field(p, n)}"
                     for p, o, n in zip(track, old, vals) if o != n]
            out.append(f"💲 {mid}: " + "; ".join(diffs))
        prev.update(fields_now)
    else:
        prev = fields_now
        log(f"  price/context baseline saved ({len(fields_now)} models)")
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
        skey = f"{key}-scan-{slug(scan_pkg)}"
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
    raw = http_get_bytes(meta["dist"]["tarball"])  # already un-gzipped -> .tar
    pat = re.compile(DEFAULT_MODEL_PATTERN.encode(), re.I)
    ignore = re.compile(DEFAULT_IGNORE, re.I)
    names = set()
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:*") as tf:
        for m in tf:  # read in memory only - nothing is extracted or run
            if not m.isfile():
                continue
            data = tf.extractfile(m).read()
            for hit in pat.finditer(data):
                n = hit.group(0).decode("latin-1").lower()
                if not ignore.search(n):
                    names.add(n)
    log(f"  {len(names)} model-like names in {pkg} {version}")
    return names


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


# Lines that come and go on docs pages without meaning anything (cookie banners...)
PAGE_NOISE = r"cookie|consent|accept all|reject all|privacy (policy|settings)|opens in new tab|^customize\b"


def check_page(src: dict, key: str, cfg: dict) -> list[str]:
    """Docs / pricing / changelog page: alert on lines that were added."""
    noise = re.compile(src.get("ignore", PAGE_NOISE), re.I)
    lines = [l for l in html_to_lines(http_get(src["url"])) if not noise.search(l)]
    if not lines:
        raise RuntimeError("page has no readable text (built by JavaScript?) - use type = \"bundle\" for it")
    prev = load_state(key)
    if prev is None:
        if lines:
            save_state(key, lines)
            log(f"  baseline saved ({len(lines)} lines) - alerts start next run")
        return []
    if len(lines) < 0.3 * len(prev):
        log("  ! page looks very different (blocked? redesign?) - keeping old baseline")
        return []
    prev_set = set(prev)
    added = [l for l in lines if l not in prev_set]
    save_state(key, lines)
    if src.get("only_matching"):
        hot = hot_regex(cfg)
        added = [l for l in added if hot.search(l)]
    return [l[:300] for l in added]


DEFAULT_MODEL_PATTERN = (
    r"\b(?:"
    r"(?:gpt|o[1-9]|claude|gemini|gemma|llama|qwen|deepseek|sora|veo|imagen|lyria|nano-banana)"
    r"-[a-z0-9][a-z0-9.\-]{0,40}[a-z0-9]"
    # grok needs a version number (grok-4-fast), else CSS hashes like grok-1dxz92u match
    r"|grok-\d+(?:\.\d+)?(?:-[a-z0-9][a-z0-9.\-]{0,30}[a-z0-9])?\b"
    r")"
)
# UI/CSS names that look like models but aren't (gemini-u-top-priority-bg ...)
DEFAULT_IGNORE = (
    r"-bg\b|-text\b|gradient|css|uiserver|hover|dialog|banner|tile|loading|"
    r"-link\b|-icon|-button|\.(mp3|mp4|png|svg|webp|js)$|suggestion|signed-out|panel"
)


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
    pat = re.compile(src.get("pattern", DEFAULT_MODEL_PATTERN), re.I)
    ignore_src = src.get("ignore", DEFAULT_IGNORE)
    ignore = re.compile(ignore_src, re.I) if ignore_src else None
    found = {}
    for t in texts:
        for m in pat.finditer(t):
            name = m.group(0).lower()
            if not (ignore and ignore.search(name)):
                found[name] = name
    log(f"  scanned {len(texts)} files, {len(found)} model-like names")
    return diff_ids(key, found)


CHECKERS = {
    "json_list": check_json_list,
    "huggingface": check_huggingface,
    "github": check_github,
    "npm": check_npm,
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


def send_alert(text: str) -> None:
    tg_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    tg_chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    discord = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if tg_token and tg_chat:
        try:
            for c in chunks(text, 4000):
                post_json(f"https://api.telegram.org/bot{tg_token}/sendMessage",
                          {"chat_id": tg_chat, "text": c, "disable_web_page_preview": True})
        except Exception as e:
            log(f"! Telegram send failed: {e}")
    if discord:
        try:
            for c in chunks(text, 1900):
                post_json(discord, {"content": c})
                time.sleep(1)  # stay under Discord's rate limit
        except Exception as e:
            log(f"! Discord send failed: {e}")
    if not ((tg_token and tg_chat) or discord):
        log("(no Telegram/Discord set in .env - printing only)")


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------
def run_once(cfg: dict, only: str | None = None) -> int:
    total = 0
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
            continue
        if not items:
            continue
        total += len(items)
        block = format_block(src, items, cfg)
        print("\n" + block + "\n", flush=True)
        STATE_DIR.mkdir(exist_ok=True)
        with FINDINGS_LOG.open("a", encoding="utf-8") as f:
            f.write(f"\n=== {datetime.now(timezone.utc).isoformat(timespec='seconds')}\n{block}\n")
        send_alert(block)
    log(f"done - {total} new item(s)")
    return total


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
    args = ap.parse_args()

    load_dotenv(ROOT / ".env")
    cfg = tomllib.loads(Path(args.config).read_text(encoding="utf-8"))
    global TIMEOUT
    TIMEOUT = cfg.get("settings", {}).get("timeout_seconds", 30)

    if args.test_alert:
        send_alert("✅ AI Model Tracker test message - alerts are working.")
        if os.environ.get("TELEGRAM_BOT_TOKEN") or os.environ.get("DISCORD_WEBHOOK_URL"):
            log("test alert sent (check Telegram/Discord)")
        return

    while True:
        run_once(cfg, args.only)
        if not args.loop:
            break
        log(f"sleeping {args.loop} min…")
        time.sleep(args.loop * 60)


if __name__ == "__main__":
    main()
