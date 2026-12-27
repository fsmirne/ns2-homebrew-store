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
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

USER_AGENT = "switch2-homebrew-manager-catalog-bot/1.0"
EXCLUDE_ASSET_PATTERNS = [
    re.compile(r"(?i)source"),
    re.compile(r"(?i)debug[-_.]?symbols"),
    re.compile(r"(?i)(?:^|[-_.])(linux|macos|darwin|win32|win64|windows)(?:[-_.]|$)"),
    re.compile(r"(?i)_pc\.exe$"),
    re.compile(r"(?i)\.exe$"),
    re.compile(r"(?i)\.dmg$"),
    re.compile(r"(?i)\.AppImage$"),
    re.compile(r"(?i)\.deb$"),
    re.compile(r"(?i)\.pkg\.tar\.zst"),
    re.compile(r"(?i)\.sha256$"),
    re.compile(r"(?i)sha256sums"),
    re.compile(r"(?i)\.txt$"),
    re.compile(r"(?i)\.md$"),
    re.compile(r"(?i)\.pdf$"),
]

SWITCH2_PREFERRED = re.compile(r"(?i)(switch2|ns2|nx2|ounce|kaihen|s2)")


def http_get(url: str, headers: dict[str, str] | None = None, timeout: int = 30) -> bytes:
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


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


def pick_best_asset(assets: list[dict[str, Any]], asset_regex: str | None = None) -> dict[str, Any] | None:
    filtered: list[dict[str, Any]] = []
    for a in assets:
        name = a.get("name", "")
        if any(p.search(name) for p in EXCLUDE_ASSET_PATTERNS):
            continue
        filtered.append(a)

    if asset_regex:
        pat = re.compile(asset_regex)
        for a in filtered:
            if pat.search(a.get("name", "")):
                return a

    # Prefer Switch 2 / Ounce named assets first, then .nro, then .zip, then .ovl
    def score(a: dict[str, Any]) -> tuple[int, int]:
        n = a.get("name", "").lower()
        ext_score = 3 if n.endswith(".nro") else (2 if n.endswith(".zip") else (1 if n.endswith(".ovl") else 0))
        if ext_score == 0:
            return (0, 0)
        s2_score = 2 if SWITCH2_PREFERRED.search(n) else (0 if "switch1" in n else 1)
        return (s2_score, ext_score)

    ranked = sorted(filtered, key=score, reverse=True)
    if ranked and score(ranked[0])[1] > 0:
        return ranked[0]
    return None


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


def compute_sha256(url: str, token: str | None = None) -> tuple[str, int]:
    headers = {"User-Agent": USER_AGENT}
    if token and "github.com" in url:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    h = hashlib.sha256()
    size = 0
    with urllib.request.urlopen(req, timeout=60) as resp:
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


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
    latest_stable: tuple[dict[str, Any], dict[str, Any]] | None = None
    latest_prerelease: tuple[dict[str, Any], dict[str, Any]] | None = None

    for rel in releases:
        asset = pick_best_asset(rel.get("assets", []), asset_regex)
        if not asset:
            continue
        if rel.get("prerelease"):
            if latest_prerelease is None:
                latest_prerelease = (rel, asset)
        else:
            latest_stable = (rel, asset)
            break

    # If >10 prereleases precede the latest stable release, query /releases/latest directly
    if latest_stable is None and len(raw_releases or []) >= 10:
        try:
            rel = github_api(f"/repos/{repo}/releases/latest", token)
            if rel and not rel.get("draft"):
                asset = pick_best_asset(rel.get("assets", []), asset_regex)
                if asset:
                    latest_stable = (rel, asset)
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
        entry_id: str,
        entry_name: str,
        is_prerelease: bool,
    ) -> dict[str, Any]:
        published = (release.get("published_at") or "")[:10]
        download_url = asset["browser_download_url"]
        filename = asset["name"]
        tag = clean_release_version(release.get("tag_name") or "", release.get("name") or "", filename)
        size = asset.get("size", 0)

        prev = prev_by_id.get(entry_id)
        checksum = ""
        if prev and prev.get("url") == download_url and prev.get("version") == tag and prev.get("checksum"):
            checksum = prev["checksum"]
            size = prev.get("size", size)
        elif compute_hashes:
            # Cap hash download at 150 MiB to keep CI fast
            if size <= 150 * 1024 * 1024:
                try:
                    print(f"  [hash] {entry_id} ({filename})...")
                    checksum, size = compute_sha256(download_url, token)
                except Exception as exc:
                    print(f"  [warn] hash failed for {entry_id}: {exc}", file=sys.stderr)

        notes = (release.get("body") or "").strip()
        if len(notes) > 2000:
            notes = notes[:1997] + "..."

        return {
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
            "icon_url": icon_url or "",
            "source": f"https://github.com/{repo}",
            "release_notes": notes,
        }

    results: list[dict[str, Any]] = []
    if latest_stable is not None:
        rel, asset = latest_stable
        results.append(build_entry(rel, asset, app["id"], app["name"], is_prerelease=False))
        if latest_prerelease is not None:
            pre_rel, pre_asset = latest_prerelease
            results.append(
                build_entry(
                    pre_rel,
                    pre_asset,
                    f"{app['id']}-prerelease",
                    f"{app['name']} (Pre-release)",
                    is_prerelease=True,
                )
            )
    elif latest_prerelease is not None:
        pre_rel, pre_asset = latest_prerelease
        results.append(build_entry(pre_rel, pre_asset, app["id"], app["name"], is_prerelease=True))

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

    catalog_items: list[dict[str, Any]] = []
    for app in apps_list:
        print(f"[check] {app['name']} ({app['repo']})...")
        host = app.get("host", "github")
        if host == "gitlab":
            item = resolve_gitlab_app(app, prev_by_id, compute_hashes=not args.no_hash)
            items = [item] if item else []
        else:
            items = resolve_github_app(app, token, prev_by_id, compute_hashes=not args.no_hash)
        for item in items:
            catalog_items.append(item)
            tag_label = " [pre-release]" if item.get("is_prerelease") else ""
            print(f"  [ok] {item['id']} @ {item['version']}{tag_label} -> {item['filename']}")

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
