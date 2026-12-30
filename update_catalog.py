#!/usr/bin/env python3
"""
Automated Nintendo Switch 2 Homebrew Store Catalog Builder.

Reads store/sources.json and (optionally) scrapes ouncebrew/hblist for newly
added Switch 2 homebrew repositories, queries GitHub/GitLab Releases APIs,
resolves the best downloadable .nro / .zip asset, computes SHA-256 checksums
(reusing cached hashes when release tag + asset URL are unchanged), and writes
store/catalog.json.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import io
import json
import os
import re
import struct
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

USER_AGENT = "switch2-homebrew-manager-catalog-bot/1.0"
EXCLUDE_ASSET_PATTERNS = [
    re.compile(r"(?i)source"),
    re.compile(r"(?i)debug[-_.]?symbols"),
    re.compile(r"(?i)^licenses?\.zip$"),
    re.compile(r"(?i)^update-.*-to-.*\.zip$"),
    re.compile(r"(?i)(?:^|[-_.])(linux|macos|darwin|win32|win64|windows|x86_64|amd64)(?:[-_.]|$)"),
    re.compile(r"(?i)(?:^|[-_.])(web|ps5|ps4|wiiu|uwp|android|ios|aroma|portable|companion|vencord|installer)(?:[-_.]|$)"),
    re.compile(r"(?i)_pc\.exe$"),
    re.compile(r"(?i)\.exe$"),
    re.compile(r"(?i)\.dmg$"),
    re.compile(r"(?i)\.apk$"),
    re.compile(r"(?i)\.AppImage$"),
    re.compile(r"(?i)\.deb$"),
    re.compile(r"(?i)\.pkg\.tar\.zst"),
    re.compile(r"(?i)\.sha256$"),
    re.compile(r"(?i)sha256sums"),
    re.compile(r"(?i)\.txt$"),
    re.compile(r"(?i)\.md$"),
    re.compile(r"(?i)\.pdf$"),
]

SWITCH2_PREFERRED = re.compile(r"(?i)(switch2|sw2|ns2|nx2|ounce|kaihen|s2)")
SWITCH1_ONLY = re.compile(r"(?i)(?:switch1|sw1|nx1|atmosphere|nintendoswitch(?!2))")
BUNDLE_ZIP_RE = re.compile(
    r"(?i)(?:^|[-_.])(sd|install|bundle|with[-_.]?data|release[-_.]?bundle|complete|full)(?:[-_.]|\.)"
)
ZIP_SW2_ROOT_DIRS = {"switch", "kaihen", "s2", "iz2s", "atmosphere", "retroarch"}
ZIP_SW2_WRAPPER_DIRS = {"sdcard", "sd", "sdmc", "microsd"}


def http_get(url: str, headers: dict[str, str] | None = None, timeout: int = 30) -> bytes:
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers=req_headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError:
            raise
        except Exception as exc:
            last_exc = exc
            if attempt < 2:
                import time
                time.sleep(1.0 * (attempt + 1))
    assert last_exc is not None
    raise last_exc


def github_api(path: str, token: str | None) -> Any:
    url = f"https://api.github.com{path}"
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = http_get(url, headers=headers)
    return json.loads(data.decode("utf-8"))


def gitlab_latest_release(repo_path: str) -> dict[str, Any] | None:
    encoded = urllib.parse.quote(repo_path, safe="")
    url = f"https://gitlab.com/api/v4/projects/{encoded}/releases"
    try:
        releases = json.loads(http_get(url).decode("utf-8"))
        if isinstance(releases, list) and releases:
            return releases[0]
    except Exception as exc:
        print(f"  [warn] GitLab API failed for {repo_path}: {exc}", file=sys.stderr)
    return None


def slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s or "homebrew"


def normalize_sd_path(raw: str) -> str:
    """Normalize an hpak/SD path like 'sdmc:/kaihen/lib/' -> 'kaihen/lib'."""
    s = (raw or "").strip().replace("\\", "/")
    s = re.sub(r"(?i)^(sdmc|sd):", "", s)
    s = s.strip("/")
    if not s or ".." in s.split("/"):
        return ""
    return s


def normalize_sd_paths(raw_list: Any) -> list[str]:
    if not isinstance(raw_list, list):
        return []
    out: list[str] = []
    for item in raw_list:
        if isinstance(item, str):
            norm = normalize_sd_path(item)
            if norm and norm not in out:
                out.append(norm)
    return out


def parse_hpak_date(raw: str) -> str:
    """Convert hpak 'DD/MM/YYYY HH:MM' to 'YYYY-MM-DD'."""
    s = (raw or "").strip()
    m = re.match(r"^(\d{2})/(\d{2})/(\d{4})", s)
    if m:
        return f"{m.group(3)}-{m.group(2)}-{m.group(1)}"
    m2 = re.match(r"^(\d{4}-\d{2}-\d{2})", s)
    if m2:
        return m2.group(1)
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def extract_hpak_release_metadata(release: dict[str, Any]) -> dict[str, Any]:
    """Read optional hpak package.json and icon.png/jpg attached to a GitHub release."""
    meta: dict[str, Any] = {}
    assets = release.get("assets") or []
    pkg_asset = None
    icon_asset = None
    for a in assets:
        name = (a.get("name") or "").lower()
        if name == "package.json":
            pkg_asset = a
        elif name in ("icon.png", "icon.jpg", "icon.jpeg") and icon_asset is None:
            icon_asset = a

    if icon_asset and icon_asset.get("browser_download_url"):
        meta["icon_url"] = icon_asset["browser_download_url"]

    if pkg_asset and pkg_asset.get("browser_download_url"):
        try:
            pkg = json.loads(http_get(pkg_asset["browser_download_url"], timeout=15).decode("utf-8"))
            if isinstance(pkg, dict):
                deps = pkg.get("dependencies")
                if isinstance(deps, dict):
                    meta["dependencies"] = {
                        str(k).strip(): str(v).strip()
                        for k, v in deps.items()
                        if str(k).strip()
                    }
                req_del = normalize_sd_paths(pkg.get("requiredDeletion") or pkg.get("required_deletions"))
                if req_del:
                    meta["required_deletions"] = req_del
                usr_del = normalize_sd_paths(pkg.get("userDeletion") or pkg.get("user_deletions"))
                if usr_del:
                    meta["user_deletions"] = usr_del
                if isinstance(pkg.get("license"), str) and pkg["license"].strip():
                    meta["license"] = pkg["license"].strip()
                if isinstance(pkg.get("screenshots"), list):
                    meta["screenshots"] = [s for s in pkg["screenshots"] if isinstance(s, str) and s.startswith("http")]
                if isinstance(pkg.get("video"), str) and pkg["video"].startswith("http"):
                    meta["video_url"] = pkg["video"]
                elif isinstance(pkg.get("video_url"), str) and pkg["video_url"].startswith("http"):
                    meta["video_url"] = pkg["video_url"]
        except Exception as exc:
            print(f"  [warn] Failed to parse release package.json: {exc}", file=sys.stderr)
    return meta


def normalize_category(raw: str, name: str = "", description: str = "") -> str:
    """Normalize upstream category labels/abbreviations into clean store categories."""
    cat = (raw or "").strip().lower()
    text = f"{name} {description}".lower()
    mapping = {
        "game": "Games",
        "games": "Games",
        "gam": "Games",
        "port": "Games",
        "ports": "Games",
        "emu": "Emulation",
        "emulator": "Emulation",
        "emulators": "Emulation",
        "emulation": "Emulation",
        "tool": "Tools",
        "tools": "Tools",
        "uti": "Tools",
        "util": "Tools",
        "utility": "Tools",
        "utilities": "Tools",
        "sys": "System",
        "system": "System",
        "launcher": "Launchers",
        "launchers": "Launchers",
        "store": "Stores",
        "stores": "Stores",
        "media": "Media",
        "fun": "Media",
        "stream": "Streaming",
        "streaming": "Streaming",
        "transfer": "Transfer",
        "plugin": "System",
        "plugins": "System",
        "lib": "Libraries",
        "library": "Libraries",
        "libraries": "Libraries",
    }
    if cat in ("app", "apps"):
        if "emulator" in text:
            return "Emulation"
        if "ftp" in name.lower() or "mtp" in name.lower():
            return "Transfer"
        return "Tools"
    if cat in ("misc", "miscellaneous"):
        if any(k in text for k in ("certificate", "tls", "kaihen", "firmware", "system")):
            return "System"
        return "Tools"
    resolved = mapping.get(cat, raw.strip().title() if raw and raw.strip() else "Tools")
    if resolved == "Tools" and any(k in name.lower() for k in ("ftp", "mtp")):
        return "Transfer"
    return resolved


def parse_brewstore(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse entries from HerXayah/brewstore-repo catalog.json."""
    entries: list[dict[str, Any]] = []
    for pkg in payload.get("packages") or []:
        if not isinstance(pkg, dict):
            continue
        url = (pkg.get("url") or pkg.get("download_url") or "").strip()
        m_gh = re.search(r"https?://github\.com/([^/\s]+/[^/\s#?]+)", url, re.I)
        if not m_gh:
            continue
        repo = m_gh.group(1).rstrip("/").removesuffix(".git")
        raw_cat = (pkg.get("category") or "").strip().lower()
        if raw_cat in ("development", "sdk", "dev"):
            continue
        name = (pkg.get("title") or pkg.get("name") or repo.split("/")[-1]).strip()
        desc = (pkg.get("description") or f"{name} for Nintendo Switch 2.").strip()
        category = normalize_category(raw_cat, name, desc)
        entry_id = slugify(pkg.get("name") or name)
        entry: dict[str, Any] = {
            "id": entry_id,
            "name": name,
            "repo": repo,
            "host": "github",
            "category": category,
            "author": (pkg.get("author") or repo.split("/")[0]).strip(),
            "description": desc,
            "install_type": "zip_auto",
        }
        target_dir = normalize_sd_path(pkg.get("target") or "")
        if target_dir:
            entry["install_dir"] = target_dir
        entries.append(entry)
    return entries


def fetch_hpak_repos(repo_urls: list[str]) -> list[dict[str, Any]]:
    """Fetch packages from one or more hpak repo.json URLs."""
    packages: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for url in repo_urls:
        try:
            print(f"[sync] Fetching hpak repo: {url}")
            payload = json.loads(http_get(url, timeout=20).decode("utf-8"))
            base_url = url.rsplit("/", 1)[0]
            for pkg in payload.get("packages") or []:
                if not isinstance(pkg, dict):
                    continue
                hpak_name = (pkg.get("name") or "").strip()
                if not hpak_name or hpak_name.lower() in seen_names:
                    continue
                seen_names.add(hpak_name.lower())
                pkg["_repo_base"] = base_url
                packages.append(pkg)
            print(f"[sync] Loaded {len(payload.get('packages') or [])} packages from {url}")
        except Exception as exc:
            print(f"[warn] Failed to fetch hpak repo {url}: {exc}", file=sys.stderr)
    return packages


def parse_hblist(markdown: str) -> list[dict[str, Any]]:
    """Parse the Markdown table from ouncebrew/hblist/docs/index.md."""
    entries: list[dict[str, Any]] = []
    for line in markdown.splitlines():
        line = line.strip()
        if not line.startswith("|") or line.startswith("|---") or "| Name" in line:
            continue
        cols = [c.strip() for c in line.strip("|").split("|")]
        if len(cols) < 6:
            continue
        name, open_src, download, category, author, item_type = cols[:6]
        if download.lower() == "bundled":
            continue
        m_gh = re.search(r"https://github\.com/([^/\s\)]+/[^/\s\)]+)", open_src)
        m_gl = re.search(r"https://gitlab\.com/([^/\s\)]+/[^/\s\)]+)", open_src)
        entry: dict[str, Any] = {
            "id": slugify(name),
            "name": name,
            "category": category or "Uncategorized",
            "author": author or "Community",
            "description": f"{name} ({item_type}) for Nintendo Switch 2.",
            "install_type": "zip_auto",
        }
        if m_gh:
            entry["repo"] = m_gh.group(1).rstrip("/")
            entry["host"] = "github"
        elif m_gl:
            entry["repo"] = m_gl.group(1).rstrip("/")
            entry["host"] = "gitlab"
        else:
            continue
        entries.append(entry)
    return entries


def parse_switch2homebrew(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse entries from switch2homebrew.com/api/catalog."""
    entries: list[dict[str, Any]] = []
    for item in payload.get("entries", []):
        if item.get("statusGroup") == "reference":
            continue
        raw_cat = (item.get("category") or "").lower()
        if raw_cat == "development":
            continue
        links = item.get("links") or []
        if not links:
            continue

        repo = None
        host = None
        for link in links:
            url = link.get("url") or ""
            m_gh = re.search(r"https?://github\.com/([^/\s?#]+/[^/\s?#]+)", url)
            if m_gh:
                repo = m_gh.group(1).rstrip("/").removesuffix(".git")
                host = "github"
                break
            m_gl = re.search(r"https?://gitlab\.com/([^/\s?#]+/[^/\s?#]+)", url)
            if m_gl:
                repo = m_gl.group(1).rstrip("/").removesuffix(".git")
                host = "gitlab"
                break
        if not repo or not host:
            continue

        group = (item.get("group") or "").lower()
        if raw_cat == "emulation":
            category = "Emulation"
        elif raw_cat == "ports":
            category = "Games"
        elif raw_cat == "media":
            category = "Streaming" if ("pc, console" in group or "cloud" in group or "stream" in group) else "Media"
        elif raw_cat == "utilities":
            if "transfer" in group:
                category = "Transfer"
            elif "menus and storefronts" in group:
                category = "Launchers"
            else:
                category = "Tools"
        else:
            category = "Tools"

        author = repo.split("/")[0]
        for credit in item.get("credits") or []:
            role = (credit.get("role") or "").lower()
            if role in ("developer", "maintainer", "port", "author") and credit.get("name"):
                author = credit["name"]
                break

        name = (item.get("name") or "").strip() or repo.split("/")[1]
        desc = (item.get("description") or "").strip()
        entries.append(
            {
                "id": slugify(item.get("id") or name),
                "name": name,
                "repo": repo,
                "host": host,
                "category": category,
                "author": author,
                "description": desc or f"{name} for Nintendo Switch 2.",
                "install_type": "zip_auto",
                "auto_discovered": True,
            }
        )
    return entries


def rank_assets(assets: list[dict[str, Any]], asset_regex: str | None = None) -> list[dict[str, Any]]:
    filtered: list[dict[str, Any]] = []
    for a in assets:
        name = a.get("name", "")
        if any(p.search(name) for p in EXCLUDE_ASSET_PATTERNS):
            continue
        filtered.append(a)

    if asset_regex:
        pat = re.compile(asset_regex)
        matched = [a for a in filtered if pat.search(a.get("name", ""))]
        if matched:
            return matched

    def score(a: dict[str, Any]) -> tuple[int, int, int, int]:
        n = a.get("name", "").lower()
        if n.endswith(".zip"):
            is_bundle = 1 if BUNDLE_ZIP_RE.search(n) else 0
            ext_score = 4 if is_bundle else 2
        elif n.endswith(".nro"):
            is_bundle = 0
            ext_score = 3
        elif n.endswith(".ovl"):
            is_bundle = 0
            ext_score = 1
        else:
            return (0, 0, 0, 0)

        is_sw1 = bool(SWITCH1_ONLY.search(n))
        not_sw1 = 0 if is_sw1 else 1
        s2_score = 2 if SWITCH2_PREFERRED.search(n) else (0 if is_sw1 else 1)
        return (not_sw1, is_bundle if not_sw1 else 0, s2_score, ext_score)

    ranked = [a for a in filtered if score(a)[3] > 0]
    ranked.sort(key=score, reverse=True)
    return ranked


def pick_best_asset(assets: list[dict[str, Any]], asset_regex: str | None = None) -> dict[str, Any] | None:
    ranked = rank_assets(assets, asset_regex)
    return ranked[0] if ranked else None


def zip_names_are_valid_switch2(names: list[str]) -> bool:
    """Return True if a .zip archive contains Switch 2 homebrew payloads (.nro/.ovl/switch/kaihen)."""
    has_payload = False
    has_pc_binary = False
    for raw in names:
        p = raw.replace("\\", "/").strip("/")
        if not p or p.startswith("__MACOSX/"):
            continue
        low = p.lower()
        parts = [seg for seg in low.split("/") if seg]
        if not parts:
            continue
        if low.endswith((".nro", ".ovl")):
            has_payload = True
        elif parts[0] in ZIP_SW2_ROOT_DIRS or (len(parts) >= 2 and parts[0] in ZIP_SW2_WRAPPER_DIRS and parts[1] in ZIP_SW2_ROOT_DIRS):
            has_payload = True
        elif low.endswith((".exe", ".dll", ".dmg", ".apk", ".appimage")):
            has_pc_binary = True
    if has_payload:
        return True
    if has_pc_binary:
        return False
    return False


def validate_remote_zip_tail(url: str, size: int, token: str | None = None) -> bool:
    """Validate a large (>150 MiB) remote .zip by reading its Central Directory via HTTP Range."""
    if size <= 0:
        return False
    tail_len = min(size, 256 * 1024)
    start = size - tail_len
    headers = {"User-Agent": USER_AGENT, "Range": f"bytes={start}-{size - 1}"}
    if token and "github.com" in url:
        headers["Authorization"] = f"Bearer {token}"
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=30) as resp:
            tail = resp.read()
        eocd_pos = tail.rfind(b"PK\x05\x06")
        if eocd_pos < 0 or len(tail) - eocd_pos < 22:
            return False
        cd_size, cd_offset = struct.unpack_from("<II", tail, eocd_pos + 12)
        cd_in_tail = cd_offset - start
        if cd_in_tail >= 0 and cd_in_tail + cd_size <= len(tail):
            cd_data = tail[cd_in_tail : cd_in_tail + cd_size]
        elif cd_size <= 4 * 1024 * 1024:
            headers["Range"] = f"bytes={cd_offset}-{cd_offset + cd_size - 1}"
            req2 = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req2, timeout=30) as resp2:
                cd_data = resp2.read()
        else:
            return False

        names: list[str] = []
        pos = 0
        while pos + 46 <= len(cd_data):
            if cd_data[pos : pos + 4] != b"PK\x01\x02":
                break
            name_len, extra_len, comment_len = struct.unpack_from("<HHH", cd_data, pos + 28)
            name_bytes = cd_data[pos + 46 : pos + 46 + name_len]
            names.append(name_bytes.decode("utf-8", errors="replace"))
            pos += 46 + name_len + extra_len + comment_len
        return zip_names_are_valid_switch2(names)
    except Exception:
        return False


def infer_install_type(filename: str, configured: str | None) -> str:
    if configured and configured != "auto":
        if configured == "nro" and not filename.lower().endswith(".nro"):
            return "zip_auto"
        return configured
    if filename.lower().endswith(".nro"):
        return "nro"
    if filename.lower().endswith(".zip"):
        return "zip_auto"
    return "nro"


SWITCH_DIR_RE = re.compile(
    r"(?:^|[\s`\"'(:/\\])(?:(?:sdmc|sd):)?/?switch/([A-Za-z0-9._-]+)/",
    re.IGNORECASE,
)


def infer_install_dir(
    filename: str,
    configured: str | None,
    release_notes: str,
    base_id: str,
    entry_id: str,
) -> str:
    if configured:
        s = re.sub(r"(?i)^(?:sdmc|sd):", "", configured.strip()).strip("/\\")
        if s:
            return s
    if filename.lower().endswith(".nro"):
        for m in SWITCH_DIR_RE.finditer(release_notes or ""):
            # Skip matches inside URLs like https://github.com/user/switch/blob/...
            start = m.start()
            token_start = start
            while token_start > 0 and release_notes[token_start - 1] not in " \t\r\n`\"'([":
                token_start -= 1
            if release_notes[token_start:start].lower().startswith(("http://", "https://")):
                continue
            seg = m.group(1)
            seg_low = seg.lower()
            if seg.startswith(".") or seg_low == "apps" or seg_low.endswith((".nro", ".ovl", ".zip")):
                continue
            return f"switch/{seg}"
        if entry_id.endswith("-prerelease") and base_id:
            return f"switch/{base_id}"
    return ""


def download_hash_and_validate(
    url: str,
    filename: str,
    validate_zip: bool,
    token: str | None = None,
) -> tuple[str, int, bool]:
    """Download asset, compute SHA-256, and optionally validate .zip Switch 2 contents."""
    headers = {"User-Agent": USER_AGENT}
    if token and "github.com" in url:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    h = hashlib.sha256()
    size = 0
    is_zip = validate_zip and filename.lower().endswith(".zip")
    tmp = tempfile.SpooledTemporaryFile(max_size=16 * 1024 * 1024) if is_zip else None
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                h.update(chunk)
                size += len(chunk)
                if tmp is not None:
                    tmp.write(chunk)
        valid = True
        if tmp is not None:
            tmp.seek(0)
            try:
                with zipfile.ZipFile(tmp) as zf:
                    valid = zip_names_are_valid_switch2(zf.namelist())
            except zipfile.BadZipFile:
                valid = False
        return h.hexdigest(), size, valid
    finally:
        if tmp is not None:
            tmp.close()


def compute_sha256(url: str, token: str | None = None) -> tuple[str, int]:
    digest, size, _ = download_hash_and_validate(url, "", validate_zip=False, token=token)
    return digest, size


SEMVER_RE = re.compile(r"(?i)(?:^|[^0-9])(v?\d+\.\d+(?:\.\d+)*(?:[-_.a-z0-9]*)?)")
NOISY_TAG_RE = re.compile(r"(?i)^(test|ci|build|nightly|release|latest|dev|auto)([-_].*)?$")


def clean_release_version(tag: str, release_name: str, filename: str) -> str:
    tag = (tag or "").strip()
    if tag and not NOISY_TAG_RE.match(tag):
        return tag
    for candidate in (release_name or "", filename or ""):
        m = SEMVER_RE.search(candidate)
        if m:
            ver = m.group(1).strip("-_.")
            # Strip trailing platform suffixes like -Switch2 or .zip
            ver = re.sub(r"(?i)[-_.]?(switch2|ns2|nx2|ounce|zip|nro)$", "", ver)
            if ver:
                return ver if ver.lower().startswith("v") else f"v{ver}"
    return tag or release_name or "0.0.0"


def resolve_github_app(
    app: dict[str, Any],
    token: str | None,
    prev_by_id: dict[str, dict[str, Any]],
    compute_hashes: bool,
) -> list[dict[str, Any]]:
    repo = app["repo"]
    cached_fallback = [
        prev_by_id[k]
        for k in (app["id"], f"{app['id']}-prerelease")
        if k in prev_by_id
    ]
    try:
        raw_releases = github_api(f"/repos/{repo}/releases?per_page=10", token)
    except urllib.error.HTTPError as e:
        print(f"  [warn] GitHub HTTP {e.code} for {repo}", file=sys.stderr)
        return cached_fallback
    except Exception as exc:
        print(f"  [warn] GitHub error for {repo}: {exc}", file=sys.stderr)
        return cached_fallback

    releases = [r for r in (raw_releases or []) if not r.get("draft")]
    if not releases:
        print(f"  [skip] {repo}: no releases found")
        return []

    asset_regex = app.get("asset_regex")
    validate_zips = not bool(asset_regex)

    def select_valid_asset(
        rel: dict[str, Any], entry_id: str
    ) -> tuple[dict[str, Any], str, int] | None:
        """Pick the highest-ranked valid Switch 2 asset from a release, returning (asset, checksum, size)."""
        ranked = rank_assets(rel.get("assets", []), asset_regex)
        prev = prev_by_id.get(entry_id) or prev_by_id.get(app["id"])
        for asset in ranked:
            download_url = asset["browser_download_url"]
            filename = asset["name"]
            tag = clean_release_version(rel.get("tag_name") or "", rel.get("name") or "", filename)
            size = asset.get("size", 0)

            # Reuse cached hash & prior validation when tag + URL match
            if prev and prev.get("url") == download_url and prev.get("version") == tag and prev.get("checksum"):
                return asset, prev["checksum"], prev.get("size", size)

            is_zip = filename.lower().endswith(".zip")
            if is_zip and validate_zips:
                if size <= 150 * 1024 * 1024:
                    if compute_hashes:
                        try:
                            print(f"  [hash+check] {entry_id} ({filename})...")
                            checksum, actual_size, valid = download_hash_and_validate(
                                download_url, filename, validate_zip=True, token=token
                            )
                        except Exception as exc:
                            print(f"  [warn] download failed for {entry_id} ({filename}): {exc}", file=sys.stderr)
                            continue
                        if not valid:
                            print(f"  [reject-zip] {repo}: {filename} has no Switch 2 payload (.nro/.ovl/switch/kaihen)")
                            continue
                        return asset, checksum, actual_size
                    else:
                        if not validate_remote_zip_tail(download_url, size, token=token):
                            print(f"  [reject-zip] {repo}: {filename} has no Switch 2 payload (.nro/.ovl/switch/kaihen)")
                            continue
                        return asset, "", size
                else:
                    if not validate_remote_zip_tail(download_url, size, token=token):
                        print(f"  [reject-zip] {repo}: large zip {filename} has no Switch 2 payload")
                        continue
                    return asset, "", size

            checksum = ""
            if compute_hashes and size <= 150 * 1024 * 1024:
                try:
                    print(f"  [hash] {entry_id} ({filename})...")
                    checksum, size = compute_sha256(download_url, token)
                except Exception as exc:
                    print(f"  [warn] hash failed for {entry_id}: {exc}", file=sys.stderr)
            return asset, checksum, size
        return None

    latest_stable: tuple[dict[str, Any], dict[str, Any], str, int] | None = None
    latest_prerelease: tuple[dict[str, Any], dict[str, Any], str, int] | None = None

    for rel in releases:
        if rel.get("prerelease"):
            if latest_prerelease is None:
                picked = select_valid_asset(rel, f"{app['id']}-prerelease")
                if picked:
                    latest_prerelease = (rel, picked[0], picked[1], picked[2])
        else:
            picked = select_valid_asset(rel, app["id"])
            if picked:
                latest_stable = (rel, picked[0], picked[1], picked[2])
                break

    # If >10 prereleases precede the latest stable release, query /releases/latest directly
    if latest_stable is None and len(raw_releases or []) >= 10:
        try:
            rel = github_api(f"/repos/{repo}/releases/latest", token)
            if rel and not rel.get("draft"):
                picked = select_valid_asset(rel, app["id"])
                if picked:
                    latest_stable = (rel, picked[0], picked[1], picked[2])
        except Exception:
            pass

    if latest_stable is None and latest_prerelease is None:
        print(f"  [skip] {repo}: no compatible .nro/.zip asset in recent releases")
        return []

    # Reuse repo metadata if description is generic & detect GitHub fork lineage
    description = app.get("description", "")
    icon_url = app.get("icon_url")
    is_fork = False
    upstream_repo = repo.lower()
    try:
        repo_meta = github_api(f"/repos/{repo}", token)
        if repo_meta.get("description") and (not description or description.endswith("for Nintendo Switch 2.")):
            description = repo_meta["description"]
        if not icon_url and repo_meta.get("owner", {}).get("avatar_url"):
            icon_url = repo_meta["owner"]["avatar_url"] + "&s=128"
        is_fork = bool(repo_meta.get("fork"))
        if is_fork:
            root = (repo_meta.get("source") or repo_meta.get("parent") or {}).get("full_name")
            if root:
                upstream_repo = root.lower()
    except Exception:
        pass

    def build_entry(
        release: dict[str, Any],
        asset: dict[str, Any],
        checksum: str,
        size: int,
        entry_id: str,
        entry_name: str,
        is_prerelease: bool,
    ) -> dict[str, Any]:
        published = (release.get("published_at") or "")[:10]
        download_url = asset["browser_download_url"]
        filename = asset["name"]
        tag = clean_release_version(release.get("tag_name") or "", release.get("name") or "", filename)

        notes = (release.get("body") or "").strip()
        if len(notes) > 2000:
            notes = notes[:1997] + "..."

        rel_meta = extract_hpak_release_metadata(release)
        resolved_icon = rel_meta.get("icon_url") or icon_url or ""

        entry = {
            "id": entry_id,
            "name": entry_name,
            "filename": filename,
            "url": download_url,
            "version": tag,
            "last_update": published or datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            "category": app.get("category", "Uncategorized"),
            "author": app.get("author", repo.split("/")[0]),
            "description": description or f"{app['name']} for Nintendo Switch 2.",
            "install_type": infer_install_type(filename, app.get("install_type")),
            "install_dir": infer_install_dir(filename, app.get("install_dir"), notes, app["id"], entry_id),
            "exclusive_group": app.get("exclusive_group", ""),
            "fork_group": app.get("fork_group", ""),
            "is_fork": is_fork,
            "is_prerelease": is_prerelease,
            "upstream_repo": upstream_repo,
            "size": size,
            "checksum": checksum,
            "icon_url": resolved_icon,
            "source": f"https://github.com/{repo}",
            "release_notes": notes,
        }
        for key in ("dependencies", "required_deletions", "user_deletions", "license", "screenshots", "video_url"):
            if rel_meta.get(key):
                entry[key] = rel_meta[key]
        return entry

    results: list[dict[str, Any]] = []
    if latest_stable is not None:
        rel, asset, checksum, size = latest_stable
        results.append(build_entry(rel, asset, checksum, size, app["id"], app["name"], is_prerelease=False))
        if latest_prerelease is not None:
            pre_rel, pre_asset, pre_checksum, pre_size = latest_prerelease
            results.append(
                build_entry(
                    pre_rel,
                    pre_asset,
                    pre_checksum,
                    pre_size,
                    f"{app['id']}-prerelease",
                    f"{app['name']} (Pre-release)",
                    is_prerelease=True,
                )
            )
    elif latest_prerelease is not None:
        pre_rel, pre_asset, pre_checksum, pre_size = latest_prerelease
        results.append(build_entry(pre_rel, pre_asset, pre_checksum, pre_size, app["id"], app["name"], is_prerelease=True))

    return results


def resolve_gitlab_app(
    app: dict[str, Any],
    prev_by_id: dict[str, dict[str, Any]],
    compute_hashes: bool,
) -> dict[str, Any] | None:
    repo = app["repo"]
    release = gitlab_latest_release(repo)
    if not release:
        return prev_by_id.get(app["id"])

    links = release.get("assets", {}).get("links", [])
    assets = [{"name": l.get("name", ""), "browser_download_url": l.get("direct_asset_url") or l.get("url", ""), "size": 0} for l in links]
    asset = pick_best_asset(assets, app.get("asset_regex"))
    if not asset:
        return None

    tag = release.get("tag_name") or "0.0.0"
    published = (release.get("released_at") or "")[:10]
    download_url = asset["browser_download_url"]
    filename = asset["name"]
    if not (filename.lower().endswith(".nro") or filename.lower().endswith(".zip")):
        filename = os.path.basename(urllib.parse.urlparse(download_url).path) or f"{app['id']}.zip"

    prev = prev_by_id.get(app["id"])
    checksum = ""
    size = 0
    if prev and prev.get("url") == download_url and prev.get("version") == tag and prev.get("checksum"):
        checksum = prev["checksum"]
        size = prev.get("size", 0)
    elif compute_hashes:
        try:
            checksum, size = compute_sha256(download_url)
        except Exception:
            pass

    notes = (release.get("description") or "")[:2000]
    return {
        "id": app["id"],
        "name": app["name"],
        "filename": filename,
        "url": download_url,
        "version": tag,
        "last_update": published or datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "category": app.get("category", "Uncategorized"),
        "author": app.get("author", repo.split("/")[0]),
        "description": app.get("description", f"{app['name']} for Nintendo Switch 2."),
        "install_type": infer_install_type(filename, app.get("install_type")),
        "install_dir": infer_install_dir(filename, app.get("install_dir"), notes, app["id"], app["id"]),
        "is_prerelease": False,
        "size": size,
        "checksum": checksum,
        "icon_url": app.get("icon_url", ""),
        "source": f"https://gitlab.com/{repo}",
        "release_notes": notes,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Update Switch 2 Homebrew Store catalog.json")
    parser.add_argument("--sources", default="store/sources.json", help="Path to sources.json")
    parser.add_argument("--output", default="store/catalog.json", help="Path to output catalog.json")
    parser.add_argument("--no-hash", action="store_true", help="Skip downloading assets to compute SHA-256")
    parser.add_argument("--no-hblist", action="store_true", help="Skip syncing ouncebrew/hblist")
    parser.add_argument("--no-switch2homebrew", action="store_true", help="Skip syncing switch2homebrew.com")
    parser.add_argument("--no-brewstore", action="store_true", help="Skip syncing HerXayah/brewstore-repo")
    parser.add_argument("--no-hpak", action="store_true", help="Skip syncing hpak repositories")
    parser.add_argument("--workers", type=int, default=8, help="Concurrent worker threads for release resolution")
    args = parser.parse_args()

    sources_path = Path(args.sources)
    output_path = Path(args.output)
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")

    sources = json.loads(sources_path.read_text(encoding="utf-8"))
    prev_by_id: dict[str, dict[str, Any]] = {}
    if output_path.exists():
        try:
            prev_catalog = json.loads(output_path.read_text(encoding="utf-8"))
            for item in prev_catalog.get("apps", []):
                prev_by_id[item["id"]] = item
        except Exception:
            pass

    # Merge curated sources + hblist (curated takes priority by repo or id)
    apps_list: list[dict[str, Any]] = list(sources.get("apps", []))
    seen_repos = {a["repo"].lower() for a in apps_list if "repo" in a}
    seen_ids = {a["id"].lower() for a in apps_list}

    if sources.get("sync_hblist") and not args.no_hblist:
        hblist_url = sources.get("hblist_url")
        if hblist_url:
            try:
                print(f"[sync] Fetching community list: {hblist_url}")
                md = http_get(hblist_url).decode("utf-8")
                discovered = parse_hblist(md)
                added = 0
                for d in discovered:
                    if d["repo"].lower() in seen_repos or d["id"].lower() in seen_ids:
                        continue
                    apps_list.append(d)
                    seen_repos.add(d["repo"].lower())
                    seen_ids.add(d["id"].lower())
                    added += 1
                print(f"[sync] Discovered {added} additional repos from hblist")
            except Exception as exc:
                print(f"[warn] Failed to fetch hblist: {exc}", file=sys.stderr)

    if sources.get("sync_switch2homebrew") and not args.no_switch2homebrew:
        s2h_url = sources.get("switch2homebrew_url")
        if s2h_url:
            try:
                print(f"[sync] Fetching community catalog: {s2h_url}")
                payload = json.loads(http_get(s2h_url).decode("utf-8"))
                discovered = parse_switch2homebrew(payload)
                added = 0
                for d in discovered:
                    if d["repo"].lower() in seen_repos:
                        continue
                    base_id = d["id"]
                    candidate_id = base_id
                    suffix = 2
                    while candidate_id.lower() in seen_ids:
                        candidate_id = f"{base_id}-{suffix}"
                        suffix += 1
                    d["id"] = candidate_id
                    apps_list.append(d)
                    seen_repos.add(d["repo"].lower())
                    seen_ids.add(d["id"].lower())
                    added += 1
                print(f"[sync] Discovered {added} additional repos from switch2homebrew.com")
            except Exception as exc:
                print(f"[warn] Failed to fetch switch2homebrew.com: {exc}", file=sys.stderr)

    if sources.get("sync_brewstore") and not args.no_brewstore:
        bs_url = sources.get("brewstore_url")
        if bs_url:
            try:
                print(f"[sync] Fetching Brewstore catalog: {bs_url}")
                payload = json.loads(http_get(bs_url).decode("utf-8"))
                discovered = parse_brewstore(payload)
                added = 0
                for d in discovered:
                    if d["repo"].lower() in seen_repos:
                        continue
                    base_id = d["id"]
                    candidate_id = base_id
                    suffix = 2
                    while candidate_id.lower() in seen_ids:
                        candidate_id = f"{base_id}-{suffix}"
                        suffix += 1
                    d["id"] = candidate_id
                    apps_list.append(d)
                    seen_repos.add(d["repo"].lower())
                    seen_ids.add(d["id"].lower())
                    added += 1
                print(f"[sync] Discovered {added} additional repos from Brewstore")
            except Exception as exc:
                print(f"[warn] Failed to fetch Brewstore catalog: {exc}", file=sys.stderr)

    def resolve_one(app: dict[str, Any]) -> list[dict[str, Any]]:
        print(f"[check] {app['name']} ({app['repo']})...")
        host = app.get("host", "github")
        if host == "gitlab":
            item = resolve_gitlab_app(app, prev_by_id, compute_hashes=not args.no_hash)
            return [item] if item else []
        return resolve_github_app(app, token, prev_by_id, compute_hashes=not args.no_hash)

    catalog_items: list[dict[str, Any]] = []
    max_workers = max(1, min(args.workers, 16))
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        for items in executor.map(resolve_one, apps_list):
            for item in items:
                catalog_items.append(item)
                tag_label = " [pre-release]" if item.get("is_prerelease") else ""
                print(f"  [ok] {item['id']} @ {item['version']}{tag_label} -> {item['filename']}")

    # Enrich existing catalog entries & add hpak-only packages (libraries, ports, etc.)
    if sources.get("sync_hpak") and not args.no_hpak:
        hpak_urls = sources.get("hpak_repos") or []
        hpak_pkgs = fetch_hpak_repos(hpak_urls)
        existing_ids = {item["id"].lower() for item in catalog_items}

        def extract_gh_repo(u: str) -> str:
            m = re.search(r"https?://github\.com/([^/\s]+/[^/\s#?]+)", u or "", re.I)
            return m.group(1).rstrip("/").removesuffix(".git").lower() if m else ""

        by_gh_repo: dict[str, list[dict[str, Any]]] = {}
        by_id_map: dict[str, dict[str, Any]] = {}
        for item in catalog_items:
            by_id_map[item["id"].lower()] = item
            gh = extract_gh_repo(item.get("source", ""))
            if gh:
                by_gh_repo.setdefault(gh, []).append(item)

        enriched_count = 0
        added_hpak_count = 0
        for pkg in hpak_pkgs:
            hpak_id = (pkg.get("name") or "").strip()
            gh_repo = extract_gh_repo(pkg.get("url") or pkg.get("source") or "")
            deps = {
                str(k).strip(): str(v).strip()
                for k, v in (pkg.get("dependencies") or {}).items()
                if str(k).strip()
            } if isinstance(pkg.get("dependencies"), dict) else {}
            req_del = normalize_sd_paths(pkg.get("requiredDeletion"))
            usr_del = normalize_sd_paths(pkg.get("userDeletion"))
            pkg_license = (pkg.get("license") or "").strip()
            pkg_install_dir = normalize_sd_path(pkg.get("path") or "")
            pkg_screenshots = [s for s in (pkg.get("screenshots") or []) if isinstance(s, str) and s.startswith("http")]
            pkg_video = pkg.get("video") if isinstance(pkg.get("video"), str) and pkg["video"].startswith("http") else ""

            matched: list[dict[str, Any]] = []
            if hpak_id.lower() in by_id_map:
                matched = [by_id_map[hpak_id.lower()]]
            elif gh_repo and gh_repo in by_gh_repo:
                matched = by_gh_repo[gh_repo]

            if matched:
                for m in matched:
                    m["hpak_id"] = hpak_id
                    if deps and not m.get("dependencies"):
                        m["dependencies"] = deps
                    if req_del and not m.get("required_deletions"):
                        m["required_deletions"] = req_del
                    if usr_del and not m.get("user_deletions"):
                        m["user_deletions"] = usr_del
                    if pkg_license and not m.get("license"):
                        m["license"] = pkg_license
                    if pkg_install_dir and not m.get("install_dir"):
                        m["install_dir"] = pkg_install_dir
                    if pkg_screenshots and not m.get("screenshots"):
                        m["screenshots"] = pkg_screenshots
                    if pkg_video and not m.get("video_url"):
                        m["video_url"] = pkg_video
                enriched_count += 1
            else:
                dl_url = (pkg.get("source") or pkg.get("direct_url") or "").strip()
                filename = (pkg.get("file") or "").strip()
                if not dl_url or not filename:
                    continue
                entry_id = slugify(hpak_id)
                if entry_id in existing_ids:
                    continue
                existing_ids.add(entry_id)
                install_type = "zip_sd_root" if filename.lower().endswith(".zip") else ("nro" if filename.lower().endswith(".nro") else "file")
                notes_parts = [p for p in [pkg.get("details") or "", pkg.get("changelog") or ""] if p and p != "N/A"]
                notes = "\n\n".join(notes_parts).strip()[:2000]
                item: dict[str, Any] = {
                    "id": entry_id,
                    "hpak_id": hpak_id,
                    "name": (pkg.get("title") or hpak_id).strip(),
                    "filename": filename,
                    "url": dl_url,
                    "version": str(pkg.get("version") or "0.0.0").strip(),
                    "last_update": parse_hpak_date(pkg.get("UpdateDateTime") or pkg.get("updated") or ""),
                    "category": (pkg.get("category") or "Tools").strip(),
                    "author": (pkg.get("author") or "Community").strip(),
                    "description": (pkg.get("description") or f"{hpak_id} for Nintendo Switch 2.").strip(),
                    "install_type": install_type,
                    "install_dir": pkg_install_dir,
                    "exclusive_group": gh_repo,
                    "fork_group": "",
                    "is_fork": False,
                    "is_prerelease": False,
                    "upstream_repo": gh_repo,
                    "size": int(pkg.get("size") or 0),
                    "checksum": (pkg.get("sha256") or "").strip().lower(),
                    "icon_url": (pkg.get("icon") or "").strip(),
                    "source": (pkg.get("url") or dl_url).strip(),
                    "release_notes": notes,
                }
                if deps:
                    item["dependencies"] = deps
                if req_del:
                    item["required_deletions"] = req_del
                if usr_del:
                    item["user_deletions"] = usr_del
                if pkg_license:
                    item["license"] = pkg_license
                if pkg_screenshots:
                    item["screenshots"] = pkg_screenshots
                if pkg_video:
                    item["video_url"] = pkg_video
                catalog_items.append(item)
                added_hpak_count += 1
        print(f"[sync] hpak: enriched {enriched_count} apps, added {added_hpak_count} new packages")

    # Auto-detect fork & pre-release families: any 2+ apps sharing the same upstream_repo
    # get grouped under fork_group and marked mutually exclusive.
    by_upstream: dict[str, list[dict[str, Any]]] = {}
    for item in catalog_items:
        key = (item.get("fork_group") or item.get("upstream_repo") or "").lower()
        if key:
            by_upstream.setdefault(key, []).append(item)

    for key, members in by_upstream.items():
        if len(members) >= 2:
            for m in members:
                if not m.get("fork_group"):
                    m["fork_group"] = key
                if not m.get("exclusive_group"):
                    m["exclusive_group"] = m["fork_group"]
        else:
            for m in members:
                if not m.get("exclusive_group"):
                    m["exclusive_group"] = key

    for item in catalog_items:
        item["category"] = normalize_category(
            item.get("category", ""),
            item.get("name", ""),
            item.get("description", ""),
        )

    catalog_items.sort(key=lambda x: (x.get("category", ""), x.get("name", "").lower()))

    catalog = {
        "schema_version": 1,
        "name": sources.get("name", "Switch 2 Homebrew Store"),
        "description": sources.get("description", ""),
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "apps": catalog_items,
    }

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(catalog, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"\n[done] Wrote {len(catalog_items)} apps to {output_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
