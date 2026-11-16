#!/usr/bin/env python3
"""Sync GitHub pinned repositories into data/auto.json and project-card SVGs.

Run from anywhere with:  python -I scripts/sync_projects.py

Manual projects live in data/manual.json and are always rendered first. Pinned repositories are
appended in pinned order, de-duplicated against manual project URLs and the sync.json exclude list.
data/manual.json and data/overrides.json are read-only inputs for this script; README tables are
hand-maintained and are never touched.

Auto cards use the repository OpenGraph preview, cached under data/.cache/covers/. A failed fetch
falls back to the cached cover, then to a gradient.

On any failure the previous auto.json / SVGs are left untouched and the exit code is 1; a cover
failure alone only degrades that card.
"""

from __future__ import annotations

import base64
import html
import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
ASSETS = ROOT / "assets"
CACHE = DATA / ".cache"

MANUAL_PATH = DATA / "manual.json"
SYNC_PATH = DATA / "sync.json"
OVERRIDES_PATH = DATA / "overrides.json"
AUTO_PATH = DATA / "auto.json"

SVGS = {"light": ASSETS / "projects-light.svg", "dark": ASSETS / "projects-dark.svg"}
COVERS = CACHE / "covers"

OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
REPO_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
MANUAL_REPO_RE = re.compile(r"https://github\.com/([A-Za-z0-9-]+)/([A-Za-z0-9._-]+)", re.I)
CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
WHITESPACE_RE = re.compile(r"\s+")
TAG_RE = re.compile(r"<[A-Za-z/][^>]*>")

MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

CARD_W = 320
CARD_H = 260
CARD_GAP = 24
START_X = 24
STRIDE = CARD_W + CARD_GAP
SECONDS_PER_CARD = 8

THEMES = {
    "light": {
        "bg": "#ffffff",
        "card": "#ffffff",
        "border": "#e3e8ee",
        "accent": "#2563eb",
        "title": "#20242c",
        "muted": "#58606b",
        "grads": [
            ("#dbeafe", "#eff6ff"),
            ("#e0f2fe", "#f0f9ff"),
            ("#ede9fe", "#f5f3ff"),
            ("#dcfce7", "#f0fdf4"),
            ("#fee2e2", "#fef2f2"),
        ],
    },
    "dark": {
        "bg": "#0d1117",
        "card": "#161b22",
        "border": "#30363d",
        "accent": "#4d8df7",
        "title": "#e6edf3",
        "muted": "#9198a1",
        "grads": [
            ("#1e3a8a", "#0f172a"),
            ("#0c4a6e", "#0f172a"),
            ("#4c1d95", "#0f172a"),
            ("#14532d", "#0f172a"),
            ("#7f1d1d", "#0f172a"),
        ],
    },
}


class SyncError(Exception):
    pass


def fail(message: str) -> None:
    raise SyncError(message)


def warn(message: str) -> None:
    print("WARN: " + message, file=sys.stderr)


def clean(value, limit: int) -> str:
    """Strip markup/control characters, collapse whitespace and truncate."""
    if value is None:
        return ""
    text = html.unescape(str(value))
    text = TAG_RE.sub(" ", text)
    text = CONTROL_RE.sub("", text)
    text = WHITESPACE_RE.sub(" ", text).strip()
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def xml(value, limit: int) -> str:
    """Escape a value for SVG text content."""
    return html.escape(clean(value, limit), quote=True)


def read_json(path: Path):
    try:
        with path.open(encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        fail(f"missing {path.relative_to(ROOT).as_posix()}")
    except json.JSONDecodeError as exc:
        fail(f"invalid JSON in {path.relative_to(ROOT).as_posix()}: {exc}")


def write_bytes(path: Path, data: bytes) -> bool:
    """Atomically write data; return False when the file already has that content."""
    try:
        if path.read_bytes() == data:
            return False
    except FileNotFoundError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return True


def http_get(url: str, user_agent: str, headers: dict | None = None) -> tuple[int, bytes, object]:
    request = urllib.request.Request(url, headers={"User-Agent": user_agent, **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, response.read(), response.headers
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read() or b"", exc.headers
    except (urllib.error.URLError, OSError) as exc:
        fail(f"request failed for {url}: {getattr(exc, 'reason', exc)}")


def load_config() -> dict:
    config = read_json(SYNC_PATH)
    if not isinstance(config, dict):
        fail("data/sync.json must be an object")
    owner = config.get("owner")
    if not isinstance(owner, str) or not OWNER_RE.match(owner):
        fail("data/sync.json owner is missing or invalid")
    exclude = config.get("exclude", [])
    if not isinstance(exclude, list) or not all(isinstance(item, str) for item in exclude):
        fail("data/sync.json exclude must be a list of strings")
    config["exclude"] = {item.lower() for item in exclude}
    config["exclude_forks"] = bool(config.get("exclude_forks", True))
    max_auto = config.get("max_auto", 12)
    config["max_auto"] = max_auto if isinstance(max_auto, int) and max_auto > 0 else 12
    user_agent = config.get("user_agent")
    config["user_agent"] = (
        user_agent if isinstance(user_agent, str) and user_agent.strip() else "soykng-profile-projects-sync"
    )
    return config


def manual_entries() -> list[dict]:
    entries = read_json(MANUAL_PATH)
    if not isinstance(entries, list) or not entries:
        fail("data/manual.json must be a non-empty list")
    for index, entry in enumerate(entries, 1):
        if not isinstance(entry, dict) or not clean(entry.get("title"), 80):
            fail(f"data/manual.json entry {index} needs a title")
    return entries


def manual_repo_keys(entries: list[dict]) -> set[str]:
    keys = set()
    for entry in entries:
        match = MANUAL_REPO_RE.match(str(entry.get("url") or ""))
        if match:
            keys.add(match.group(2).lower())
    return keys


def fetch_repos(config: dict) -> list[dict]:
    cache_body = CACHE / "repos.json"
    cache_etag = CACHE / "repos.etag"
    headers = {"Accept": "application/vnd.github+json"}
    if cache_body.exists() and cache_etag.exists():
        headers["If-None-Match"] = cache_etag.read_text(encoding="utf-8").strip()
    url = f"https://api.github.com/users/{config['owner']}/repos?per_page=100&type=owner"
    status, body, response_headers = http_get(url, config["user_agent"], headers)
    if status == 304:
        if not cache_body.exists():
            fail("API answered 304 but the cache is missing")
        body = cache_body.read_bytes()
    elif status == 200:
        write_bytes(cache_body, body)
        etag = response_headers.get("ETag") if response_headers else None
        if etag:
            write_bytes(cache_etag, (etag + "\n").encode("utf-8"))
    else:
        fail(f"repos API returned HTTP {status}")
    try:
        repos = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        fail(f"invalid repos API payload: {exc}")
    if not isinstance(repos, list):
        fail("repos API payload is not a list")
    return repos


def fetch_pinned(config: dict) -> list[str]:
    status, body, _ = http_get(f"https://github.com/{config['owner']}", config["user_agent"])
    if status != 200:
        fail(f"pinned page returned HTTP {status}")
    page = body.decode("utf-8", "replace")
    match = re.search(r"<ol[^>]*js-pinned-items-reorder-list[^>]*>(.*?)</ol>", page, re.S)
    chunk = match.group(1) if match else page
    names: list[str] = []
    seen = set()
    for raw in re.findall(r'<span class="repo">\s*([^<]+?)\s*</span>', chunk):
        name = html.unescape(raw).strip()
        key = name.lower()
        if REPO_RE.match(name) and key not in seen:
            seen.add(key)
            names.append(name)
    if not names:
        fail("no pinned repositories found")
    return names


def readme_summary(owner: str, repo: str, user_agent: str) -> str:
    try:
        for filename in ("README.md", "readme.md", "README.MD"):
            status, body, _ = http_get(
                f"https://raw.githubusercontent.com/{owner}/{repo}/HEAD/{filename}", user_agent
            )
            if status != 200:
                continue
            for line in body.decode("utf-8", "replace").splitlines():
                stripped = line.strip()
                if not stripped or stripped[0] in "#!<[|=:`-*":
                    continue
                text = clean(stripped, 200)
                if text:
                    return text
    except SyncError as exc:
        warn(f"could not read the README of {repo}: {exc}")
    return ""


def repo_cover(owner: str, repo: str, user_agent: str) -> bytes | None:
    """Return PNG cover bytes for a repository, refreshing the cache when the fetch succeeds."""
    cache_path = COVERS / f"{repo}.png"
    try:
        status, body, _ = http_get(
            f"https://opengraph.githubassets.com/1/{owner}/{repo}", user_agent
        )
        if status == 200 and body:
            if not body.startswith(b"\x89PNG\r\n\x1a\n"):
                warn(f"cover for {repo} is not a PNG; using the cache")
            else:
                try:
                    write_bytes(cache_path, body)
                except OSError as exc:
                    warn(f"could not cache the cover of {repo}: {exc}")
                return body
        else:
            warn(f"cover for {repo} returned HTTP {status}; using the cache")
    except SyncError as exc:
        warn(f"could not fetch the cover of {repo}: {exc}")
    try:
        return cache_path.read_bytes() or None
    except FileNotFoundError:
        return None


def build_auto(config: dict, repos: list[dict], pinned: list[str], skip: set[str], overrides: dict) -> list[dict]:
    by_name = {}
    for repo in repos:
        name = repo.get("name")
        if isinstance(name, str):
            by_name[name.lower()] = repo
    items = []
    seen = set()
    for rank, name in enumerate(pinned, 1):
        key = name.lower()
        if key in seen:
            continue
        seen.add(key)
        if key in skip or key in config["exclude"]:
            continue
        override = overrides.get(key) or {}
        if not isinstance(override, dict):
            override = {}
        if override.get("hide"):
            continue
        meta = by_name.get(key)
        if meta is None:
            warn(f"skipping {name}: no metadata from the repos API")
            continue
        if config["exclude_forks"] and meta.get("fork"):
            continue
        if len(items) >= config["max_auto"]:
            warn(f"auto list capped at {config['max_auto']} items; {name} and later skipped")
            break

        title = override.get("title") or meta.get("name") or name
        summary = clean(override.get("summary") or meta.get("description"), 240)
        if not summary:
            summary = readme_summary(config["owner"], name, config["user_agent"])
        if not summary:
            summary = "Open-source repository on GitHub"

        pushed = str(meta.get("pushed_at") or "")
        month_match = re.match(r"^(\d{4})-(\d{2})", pushed)
        if month_match:
            year = month_match.group(1)
            month_number = int(month_match.group(2))
            month_number = month_number if 1 <= month_number <= 12 else 1
            period = f"Updated {MONTHS[month_number - 1]} {year}"
        else:
            period = "Updated recently"

        items.append(
            {
                "repo": name,
                "title": clean(title, 60),
                "period": period,
                "summary": summary if len(summary) <= 160 else clean(summary, 160),
                "stack": clean(meta.get("language") or "GitHub", 30),
                "pinned_rank": rank,
            }
        )
    return items


def commit(outputs: dict[Path, bytes]) -> list[str]:
    """Write all changed outputs; stage temp files first so failures leave no partial update."""
    staged: list[tuple[str, Path]] = []
    changed: list[str] = []
    try:
        for path, data in outputs.items():
            try:
                if path.read_bytes() == data:
                    continue
            except FileNotFoundError:
                pass
            path.parent.mkdir(parents=True, exist_ok=True)
            handle, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
            try:
                with os.fdopen(handle, "wb") as stream:
                    stream.write(data)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            staged.append((tmp, path))
            changed.append(path.relative_to(ROOT).as_posix())
        for tmp, path in staged:
            os.replace(tmp, path)
    except BaseException:
        for tmp, _ in staged:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        raise
    return changed


def cards_from(manual: list[dict], auto: list[dict], config: dict) -> list[dict]:
    cards = []
    for entry in manual:
        cover = str(entry.get("cover") or "").strip()
        encoded = None
        if cover:
            try:
                encoded = base64.b64encode((ROOT / cover).read_bytes()).decode("ascii")
            except FileNotFoundError:
                warn(f"missing cover {cover}; using a gradient instead")
        cards.append(
            {
                "kind": "cover" if encoded else "gradient",
                "cover": encoded,
                "mime": "image/jpeg",
                "slice": False,
                "period": entry.get("period"),
                "title": entry.get("title"),
                "summary": entry.get("card_summary") or entry.get("summary"),
                "stack": entry.get("stack"),
            }
        )
    for entry in auto:
        image = repo_cover(config["owner"], entry["repo"], config["user_agent"])
        cards.append(
            {
                "kind": "cover" if image else "gradient",
                "cover": base64.b64encode(image).decode("ascii") if image else None,
                "mime": "image/png",
                "slice": True,
                "period": entry.get("period"),
                "title": entry.get("title"),
                "summary": entry.get("summary"),
                "stack": entry.get("stack"),
            }
        )
    return cards


def render_svg(theme_name: str, cards: list[dict]) -> str:
    theme = THEMES[theme_name]
    count = len(cards)
    gradients = []
    for index, card in enumerate(cards):
        if card["kind"] != "cover":
            first, second = theme["grads"][index % len(theme["grads"])]
            gradients.append(
                f'    <linearGradient id="grad-{index}" x1="0" y1="0" x2="1" y2="1">'
                f'<stop offset="0" stop-color="{first}"/><stop offset="1" stop-color="{second}"/></linearGradient>'
            )

    def card_markup(position: int) -> str:
        index = position % count
        card = cards[index]
        x = START_X + position * STRIDE
        if card["kind"] == "cover":
            background = f'    <use href="#cover-{index}"/>'
        else:
            background = f'    <rect width="{CARD_W}" height="120" fill="url(#grad-{index})"/>'
        return "\n".join(
            [
                f'  <g transform="translate({x} 0)">',
                f'    <rect width="{CARD_W}" height="{CARD_H}" fill="{theme["card"]}"/>',
                background,
                f'    <rect width="{CARD_W}" height="{CARD_H}" fill="none" stroke="{theme["border"]}"/>',
                f'    <text x="24" y="158" font-family="\'SFMono-Regular\', Consolas, monospace" '
                f'font-size="13" letter-spacing=".5" fill="{theme["accent"]}">{xml(card.get("period"), 30)}</text>',
                f'    <rect x="24" y="166" width="24" height="2" fill="{theme["accent"]}"/>',
                f'    <text x="24" y="194" font-family="\'Segoe UI\', Helvetica, Arial, sans-serif" '
                f'font-size="24" font-weight="600" fill="{theme["title"]}">{xml(card.get("title"), 22)}</text>',
                f'    <text x="24" y="222" font-family="\'Segoe UI\', Helvetica, Arial, sans-serif" '
                f'font-size="15" fill="{theme["muted"]}">{xml(card.get("summary"), 40)}</text>',
                f'    <text x="24" y="248" font-family="\'SFMono-Regular\', Consolas, monospace" '
                f'font-size="13" fill="{theme["muted"]}">{xml(card.get("stack"), 30)}</text>',
                "  </g>",
            ]
        )

    images = [
        f'    <image id="cover-{index}" width="{CARD_W}" height="120" '
        f'href="data:{card["mime"]};base64,{card["cover"]}"'
        f'{" preserveAspectRatio=\"xMidYMid slice\"" if card["slice"] else ""}/>'
        for index, card in enumerate(cards)
        if card["kind"] == "cover"
    ]
    labels = ", ".join(clean(card.get("title"), 26) for card in cards)
    shift = count * STRIDE
    duration = count * SECONDS_PER_CARD

    sequence = "\n".join(card_markup(position) for position in range(count * 2))
    return "\n".join(
        [
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 880 260" width="880" height="260" '
            f'role="img" aria-label="{xml(f"{count} sliding project cards: {labels}", 300)}">',
            "  <defs>",
            *images,
            *gradients,
            "  </defs>",
            f'  <rect width="880" height="260" fill="{theme["bg"]}"/>',
            "  <g>",
            f'    <animateTransform attributeName="transform" type="translate" from="0 0" '
            f'to="-{shift} 0" dur="{duration}s" repeatCount="indefinite"/>',
            sequence,
            "  </g>",
            "</svg>",
            "",
        ]
    )


def main() -> int:
    try:
        config = load_config()
        manual = manual_entries()
        overrides = read_json(OVERRIDES_PATH)
        if not isinstance(overrides, dict):
            fail("data/overrides.json must be an object")

        pinned = fetch_pinned(config)
        repos = fetch_repos(config)
        auto = build_auto(config, repos, pinned, manual_repo_keys(manual), overrides)

        auto_document = json.dumps(
            {"owner": config["owner"], "items": auto}, ensure_ascii=False, indent=2
        ) + "\n"
        cards = cards_from(manual, auto, config)
        rendered = {
            lang: render_svg(theme, cards) for lang, theme in (("light", "light"), ("dark", "dark"))
        }

        outputs: dict[Path, bytes] = {AUTO_PATH: auto_document.encode("utf-8")}
        for theme, text in rendered.items():
            outputs[SVGS[theme]] = text.encode("utf-8")

        changed = commit(outputs)

        if changed:
            print(f"synced {len(auto)} auto project(s); updated: {', '.join(changed)}")
        else:
            print(f"unchanged ({len(auto)} auto project(s))")
        return 0
    except SyncError as exc:
        print("ERROR: " + str(exc), file=sys.stderr)
        return 1
    except OSError as exc:
        print("ERROR: " + str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
