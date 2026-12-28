# Nintendo Switch 2 Homebrew Store (`ns2-homebrew-store`)

Automated homebrew catalog for **Nintendo Switch 2** (`kaiHEN` / `ounce-hbmenu` ecosystem), designed to power [`ns2-homebrew-manager`](https://github.com/fsmirne/ns2-homebrew-manager) and any compatible Switch 2 homebrew client.

## How It Works
1. **`sources.json`** defines curated Switch 2 homebrew repositories (such as `kaiHEN`, `Kai-MTP`, `NS2xUSBDirect`, `JKSV-NS2`, `hpak`, `OunceShell`, `ounce-hbmenu`) with optional regex asset filters and install layout hints.
2. **`update_catalog.py`** merges `sources.json` with newly discovered repositories from [`ouncebrew/hblist`](https://github.com/ouncebrew/hblist) and the community directory at [`switch2homebrew.com`](https://switch2homebrew.com/) (skipping SDK/development entries and validating `.zip` archives to ensure they contain actual Switch 2 `.nro`/`.ovl`/`switch/`/`kaihen/` payloads), queries the GitHub and GitLab Releases APIs, selects the best Switch 2 `.nro` / `.zip` asset, computes SHA-256 checksums, and writes `catalog.json`.
3. **GitHub Actions** (`.github/workflows/update-store.yml`) runs automatically every **6 hours** (and whenever `sources.json` changes) and commits updated `catalog.json` entries whenever upstream authors publish new releases.

## Catalog URL
```text
https://raw.githubusercontent.com/fsmirne/ns2-homebrew-store/main/catalog.json
```

## Running Locally
```bash
# With SHA-256 checksums (recommended, set GITHUB_TOKEN to avoid rate limits)
python3 update_catalog.py --sources sources.json --output catalog.json

# Fast metadata-only refresh (no binary downloads)
python3 update_catalog.py --sources sources.json --output catalog.json --no-hash
```

## Contributing a Homebrew App
Open a pull request adding an entry to `sources.json`:
```json
{
  "id": "my-homebrew",
  "name": "My Homebrew",
  "repo": "author/my-homebrew",
  "category": "Tools",
  "author": "author",
  "description": "Short description of what it does on Switch 2.",
  "install_type": "nro",
  "asset_regex": "\\.nro$"
}
```
Supported `install_type` values:
- `nro` — installs into `sd:/switch/<id>/<filename>.nro`
- `zip_sd_root` — extracts directly to the microSD root (`sd:/`)
- `zip_auto` — inspects the archive: extracts to `sd:/` if it contains `switch/`, `kaihen/`, `atmosphere/`, `bootloader/`, or `hbmenu.nro`, otherwise extracts into `sd:/switch/<id>/`
