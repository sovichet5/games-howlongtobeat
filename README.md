# Game Backlog — HowLongToBeat Exporter

Python scripts that export your **Steam** and **Epic Games** libraries, look up completion times on [HowLongToBeat](https://howlongtobeat.com/), and save clean, spreadsheet-ready **CSV** files with a shared local cache.

## Features

- **Separate store scripts:** Run `steam_hltb.py` and `epic_hltb.py` independently.
- **Playtime tracking (Steam):** Automatically calculates hours remaining for Main Story and Main + Sides, plus status (`Unplayed`, `In Progress`, `Past Main`, `Unmatched`).
- **Two-stage HLTB lookup:** Uses `curl_cffi` (Chrome TLS impersonation + `/api/s/init` token headers) first, and automatically falls back to **Playwright (Chromium)** if HowLongToBeat/Fastly serves a `403` or `"Client Challenge"`.
- **Shared caching:** Stores results in `hltb_cache.json` so re-runs are fast and games owned on both Steam and Epic are only queried once.
- **Mismatch flagging:** Scores title similarity and marks low-confidence (`< 75%`) or unmatched games with `Needs Review = Yes`.
- **Safe interrupts:** Pressing `Ctrl+C` mid-run saves the cache and exports everything collected so far.

## Project Structure

```text
.
├── steam_hltb.py      # Exports Steam library + playtime + HLTB times -> steam_backlog.csv
├── epic_hltb.py       # Exports Epic library + HLTB times -> epic_backlog.csv
├── .env.example       # Optional blank template for Steam credentials
├── .gitignore         # Keeps .env, cache, CSVs, and venv out of Git
└── README.md
```

Generated locally (ignored by `.gitignore`): `.env`, `hltb_cache.json`, `steam_backlog.csv`, `epic_backlog.csv`.

## Setup

### 1. Create a virtual environment & install dependencies

```bash
python -m venv .venv
```

Activate it:
- **PowerShell:** `.venv\Scripts\Activate.ps1`
- **Bash/macOS/Linux:** `source .venv/bin/activate`

Install the packages and Playwright's Chromium binary:

```bash
pip install requests python-dotenv curl_cffi playwright legendary-gl
playwright install chromium
```

> `legendary-gl` is only needed if you want your **full** Epic Games library (including uninstalled games). Skip it if you only care about currently installed Epic games.

---

### 2. Configure Steam (`steam_hltb.py`)

1. Get a **Steam Web API Key** at `https://steamcommunity.com/dev/apikey` (`localhost` works as the domain name for personal use).
2. Find your 17-digit **SteamID64** in Steam under **Account details**.
3. In Steam, open **Edit Profile → Privacy Settings** and set **Game details** to **Public** (required for the API to return your library).
4. Create a `.env` file in the project root:

```dotenv
STEAM_API_KEY=your_steam_web_api_key_here
STEAM_ID=76561198000000000
```

*(If `.env` is missing, the script will fall back to environment variables or prompt you interactively. Never commit `.env` to Git.)*

---

### 3. Configure Epic Games (`epic_hltb.py`)

No `.env` file or API key is required. `epic_hltb.py` checks two sources in order:

1. **`legendary` CLI (recommended — full library):**
   Sign in once through Epic's web page:
   ```bash
   legendary auth
   ```
   After logging in, copy only the value of `"authorizationCode"` (without quotes) and paste it into the terminal. Confirm login and warm up the metadata cache once:
   ```bash
   legendary status
   legendary --api-timeout 30 list
   ```
   *(Login tokens are stored in `~/.config/legendary/`, outside this repository.)*

2. **Local launcher manifests (automatic fallback — installed games only):**
   If `legendary` isn't installed or logged in, the script scans local `.item` manifests at:
   - **Windows:** `C:\ProgramData\Epic\EpicGamesLauncher\Data\Manifests`
   - **macOS:** `~/Library/Application Support/Epic/EpicGamesLauncher/Data/Manifests`

> **Note:** Neither `legendary list` nor local `.item` manifests expose Epic playtime, so `epic_backlog.csv` only contains HLTB completion estimates.

## Usage

Test on 5 games first:

```bash
python steam_hltb.py --limit 5
python epic_hltb.py --limit 5
```

Run full exports:

```bash
python steam_hltb.py
python epic_hltb.py
```

### `steam_hltb.py` Options

| Flag | Default | Description |
|---|---|---|
| `--output PATH` | `steam_backlog.csv` | Output CSV file path |
| `--limit N` | `0` (all) | Limit number of games (useful for testing) |
| `--include-free` | off | Include free-to-play games you've launched |
| `--delay SEC` | `1.5` | Seconds to wait between HLTB requests |
| `--refresh-cache` | off | Ignore existing cache and re-query HLTB |
| `--backend` | `auto` | `auto` (`curl_cffi` → Playwright), `curl`, or `playwright` |
| `--headless` | off | Run Playwright without opening a visible browser window |

### `epic_hltb.py` Options

| Flag | Default | Description |
|---|---|---|
| `--output PATH` | `epic_backlog.csv` | Output CSV file path |
| `--limit N` | `0` (all) | Limit number of games (useful for testing) |
| `--epic-backend` | `auto` | `auto` (`legendary` → manifests), `legendary`, or `manifests` |
| `--manifests PATH` | auto | Custom path to Epic Launcher `Manifests` folder |
| `--include-dlc` | off | Include DLC/add-on entries from Epic |
| `--delay SEC` | `1.5` | Seconds to wait between HLTB requests |
| `--refresh-cache` | off | Re-query Epic entries without wiping cached Steam data |
| `--backend` | `auto` | `auto` (`curl_cffi` → Playwright), `curl`, or `playwright` |
| `--headless` | off | Run Playwright without opening a visible browser window |

## Output CSV Format

Both files are saved as UTF-8 with BOM (`utf-8-sig`) so special characters open cleanly in Excel, Google Sheets, and LibreOffice.

- **`steam_backlog.csv`:** `Game`, `Steam Hours`, `Main Story (h)`, `Main + Sides (h)`, `Completionist (h)`, `Left - Main (h)`, `Left - Main+Sides (h)`, `Status`, `HLTB Match`, `Match %`, `Needs Review`, `Steam App ID`
- **`epic_backlog.csv`:** `Game`, `Main Story (h)`, `Main + Sides (h)`, `Completionist (h)`, `Status`, `HLTB Match`, `Match %`, `Needs Review`, `Epic App ID`

Filter by `Needs Review = Yes` to quickly inspect unmatched titles (multiplayer-only games, soundtracks, tools) or low-confidence matches.

## Troubleshooting

- **Steam returns 0 games:** Double-check `STEAM_API_KEY`, `STEAM_ID` (17-digit SteamID64), and confirm **Game details** is set to **Public** in Steam Privacy Settings.
- **HowLongToBeat `403` / Fastly challenge:** The script automatically switches from `curl_cffi` to Playwright. If Chromium opens, leave it visible until the challenge clears. You can also skip straight to `--backend playwright` or increase `--delay` (e.g., `--delay 3.0`).
- **Failed lookups aren't cached:** Errors and blocked requests are not saved to `hltb_cache.json`, so re-running the script retries only what failed.
- **`legendary list --json` times out on first run:** On large libraries, the first metadata sync can exceed the default timeout. Run `legendary --api-timeout 30 list` once in your terminal to finish caching metadata locally, and if `epic_hltb.py` still times out on the subprocess call, pass `--api-timeout 30` and increase `timeout=300` in `fetch_epic_via_legendary()`.
- **Epic Manifests folder not found:** Either install and authenticate `legendary-gl` (recommended), or pass your `.item` manifests directory explicitly with `--manifests "PATH"`.

## Disclaimer

HowLongToBeat does not provide an official public API. These scripts rely on HLTB's web search behavior and may need updates if the site's endpoints or bot-protection rules change.