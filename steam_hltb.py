import argparse
import copy
import csv
import getpass
import json
import os
import re
import sys
import time
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import quote_plus, urljoin

import requests
from dotenv import load_dotenv

ENV_FILE = Path(__file__).resolve().parent / ".env"
CACHE_FILE = Path("hltb_cache.json")
LOW_MATCH_THRESHOLD = 0.75
HLTB_BASE = "https://howlongtobeat.com"
TOKEN_TTL_SECONDS = 600  # Refresh tokens/capture every 10 minutes (HLTB expires ~15m)


class ChallengeOrBlockedError(Exception):
    """Raised when HLTB/Fastly rejects requests or serves a bot challenge."""


def clean_symbols(title: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[™®©]", "", title)).strip()


def strip_edition_suffix(title: str) -> str:
    cleaned = clean_symbols(title)
    cleaned = re.sub(
        r"\s*[-:]?\s*\b("
        r"Game of the Year Edition|GOTY Edition|GOTY|Definitive Edition|"
        r"Enhanced Edition|Remastered|Special Edition|Complete Edition|"
        r"Ultimate Edition|Director's Cut|Deluxe Edition|Gold Edition|Steam Edition"
        r")\b.*$",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    return re.sub(r"\s+", " ", cleaned).strip()


def compute_similarity(query: str, candidate: str) -> float:
    q = re.sub(r"[^a-z0-9]+", " ", query.lower().replace("&", " and ")).strip()
    c = re.sub(r"[^a-z0-9]+", " ", candidate.lower().replace("&", " and ")).strip()
    if not q or not c:
        return 0.0
    return SequenceMatcher(None, q, c).ratio()


def seconds_to_hours(val):
    try:
        num = float(val)
        return round(num / 3600.0, 1) if num > 0 else None
    except (TypeError, ValueError):
        return None


def parse_hltb_time_text(text: str):
    cleaned = (text or "").replace(",", "").strip()
    if not cleaned or cleaned == "--":
        return None
    match = re.search(
        r"(?:(\d+(?:\.\d+)?)\s*(½)?|(½))\s*(Hours?|Mins?)",
        cleaned,
        flags=re.IGNORECASE,
    )
    if not match:
        return None
    if match.group(1):
        val = float(match.group(1)) + (0.5 if match.group(2) else 0.0)
    else:
        val = 0.5
    if match.group(4).lower().startswith("min"):
        val /= 60.0
    return round(val, 1) if val > 0 else None


def is_challenge_page(text: str, title: str = "") -> bool:
    sample = f"{title}\n{text[:4000]}".lower()
    markers = ("client challenge", "just a moment", "attention required", "access denied")
    return any(marker in sample for marker in markers)


def normalize_api_results(items: list[dict]) -> list[dict]:
    normalized = []
    for item in items:
        name = item.get("game_name", "")
        if not name:
            continue
        normalized.append(
            {
                "game_name": name,
                "main_story": seconds_to_hours(item.get("comp_main")),
                "main_extra": seconds_to_hours(item.get("comp_plus")),
                "completionist": seconds_to_hours(item.get("comp_100")),
            }
        )
    return normalized


def build_default_payload(query: str) -> dict:
    return {
        "searchType": "games",
        "searchTerms": query.split(),
        "searchPage": 1,
        "size": 20,
        "searchOptions": {
            "games": {
                "userId": 0,
                "platform": "",
                "sortCategory": "popular",
                "rangeCategory": "main",
                "rangeTime": {"min": None, "max": None},
                "gameplay": {"perspective": "", "flow": "", "genre": "", "difficulty": ""},
                "rangeYear": {"min": "", "max": ""},
                "modifier": "",
            },
            "users": {"sortCategory": "postcount"},
            "lists": {"sortCategory": "follows"},
            "filter": "",
            "sort": 0,
            "randomizer": 0,
        },
        "useCache": True,
    }


def get_credentials() -> tuple[str, str]:
    load_dotenv(ENV_FILE)
    api_key = os.environ.get("STEAM_API_KEY", "").strip()
    steam_id = os.environ.get("STEAM_ID", "").strip()

    if not api_key:
        api_key = getpass.getpass("Steam Web API Key: ").strip()
    if not steam_id:
        steam_id = input("SteamID64 (17 digits): ").strip()

    if not api_key or not steam_id:
        print("Error: Both Steam API key and SteamID64 are required.")
        sys.exit(1)
    return api_key, steam_id


def fetch_steam_games(api_key: str, steam_id: str, include_free: bool) -> list[dict]:
    url = "https://api.steampowered.com/IPlayerService/GetOwnedGames/v0001/"
    params = {
        "key": api_key,
        "steamid": steam_id,
        "include_appinfo": 1,
        "include_played_free_games": 1 if include_free else 0,
        "format": "json",
    }
    resp = requests.get(url, params=params, timeout=20)
    resp.raise_for_status()
    games = resp.json().get("response", {}).get("games", [])
    if not games:
        print(
            "No games returned. Double-check your SteamID64, API key, "
            "and confirm 'Game details' is set to Public in Steam Privacy Settings."
        )
        sys.exit(1)

    games.sort(key=lambda g: g.get("name", "").lower())
    return games


def load_cache(path: Path) -> dict:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}
    return {}


def save_cache(path: Path, cache: dict) -> None:
    path.write_text(json.dumps(cache, indent=2, ensure_ascii=False), encoding="utf-8")


class CurlCffiHLTB:
    name = "curl_cffi"

    def __init__(self):
        from curl_cffi import requests as cffi_requests

        self.session = cffi_requests.Session(impersonate="chrome")
        self.endpoints: list[str] = []
        self.auth_headers: dict[str, str] = {}
        self.last_init = 0.0
        self._refresh_auth(discover_endpoints=True)

    def _discover_endpoints(self, html: str) -> list[str]:
        scripts = re.findall(r'<script[^>]+src="([^"]+_next/static/[^"]+\.js)"', html)
        scripts.sort(key=lambda s: (0 if "_app" in s else 1, len(s)))
        discovered = []
        skip_parts = ("/init", "/logout", "/auth", "/stats", "/user", "/submit")

        for src in scripts[:12]:
            try:
                js_resp = self.session.get(
                    urljoin(HLTB_BASE, src),
                    headers={"Referer": f"{HLTB_BASE}/"},
                    timeout=15,
                )
                if js_resp.status_code != 200:
                    continue
                for path in re.findall(r'["\'](/api/(?:find|search|seek|s/[A-Za-z0-9_-]+))["\']', js_resp.text):
                    if not any(part in path for part in skip_parts) and path not in discovered:
                        discovered.append(path)
            except Exception:
                continue

        for fallback in ("/api/find", "/api/search"):
            if fallback not in discovered:
                discovered.append(fallback)
        return discovered

    def _refresh_auth(self, discover_endpoints: bool = False) -> None:
        if discover_endpoints or not self.endpoints:
            home = self.session.get(
                f"{HLTB_BASE}/",
                headers={"Referer": f"{HLTB_BASE}/"},
                timeout=15,
            )
            if home.status_code != 200 or is_challenge_page(home.text):
                raise ChallengeOrBlockedError(f"Homepage returned HTTP {home.status_code} or a Fastly challenge.")
            self.endpoints = self._discover_endpoints(home.text)

        init_url = f"{HLTB_BASE}/api/s/init?t={int(time.time() * 1000)}"
        init_resp = self.session.get(
            init_url,
            headers={"Referer": f"{HLTB_BASE}/", "Accept": "application/json"},
            timeout=15,
        )
        ctype = init_resp.headers.get("content-type", "").lower()
        if init_resp.status_code != 200 or "json" not in ctype or is_challenge_page(init_resp.text):
            raise ChallengeOrBlockedError(f"/api/s/init returned HTTP {init_resp.status_code} ({ctype or 'unknown'}).")

        data = init_resp.json()
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Referer": f"{HLTB_BASE}/",
            "Origin": HLTB_BASE,
        }
        if data.get("token"):
            headers["x-auth-token"] = str(data["token"])
        if data.get("hpKey") and data.get("hpVal") is not None:
            headers["x-hp-key"] = str(data["hpKey"])
            headers["x-hp-val"] = str(data["hpVal"])

        self.auth_headers = headers
        self.last_init = time.time()

    def search(self, query: str) -> list[dict]:
        if time.time() - self.last_init > TOKEN_TTL_SECONDS:
            self._refresh_auth(discover_endpoints=False)

        payload = build_default_payload(query)
        refreshed_once = False
        last_err = None

        for path in list(self.endpoints):
            url = urljoin(HLTB_BASE, path)
            resp = self.session.post(url, headers=self.auth_headers, json=payload, timeout=15)
            ctype = resp.headers.get("content-type", "").lower()

            if resp.status_code == 403 or is_challenge_page(resp.text):
                if not refreshed_once:
                    refreshed_once = True
                    self._refresh_auth(discover_endpoints=False)
                    resp = self.session.post(url, headers=self.auth_headers, json=payload, timeout=15)
                    ctype = resp.headers.get("content-type", "").lower()
                if resp.status_code == 403 or is_challenge_page(resp.text):
                    raise ChallengeOrBlockedError(f"Search rejected on {path} (HTTP {resp.status_code}).")

            if resp.status_code in (404, 405):
                continue

            if resp.status_code == 200 and "json" in ctype:
                data = resp.json()
                if isinstance(data, dict) and isinstance(data.get("data"), list):
                    self.endpoints.remove(path)
                    self.endpoints.insert(0, path)
                    return normalize_api_results(data["data"])

            last_err = f"{path} returned HTTP {resp.status_code} ({ctype})"

        raise ChallengeOrBlockedError(last_err or "No working HLTB search endpoint found via curl_cffi.")

    def close(self) -> None:
        try:
            self.session.close()
        except Exception:
            pass


class PlaywrightHLTB:
    name = "playwright"

    def __init__(self, headless: bool = False):
        from playwright.sync_api import sync_playwright

        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(headless=headless)
        self._context = self._browser.new_context(viewport={"width": 1280, "height": 800})
        self._page = self._context.new_page()
        self.captured: dict | None = None
        self.last_capture = 0.0

        self._page.on("request", self._on_request)
        self._capture_session()

    def _on_request(self, req) -> None:
        if self.captured is not None:
            return
        if req.method.upper() != "POST" or "/api/" not in req.url:
            return
        raw = req.post_data or ""
        if not raw:
            return
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            return
        if isinstance(body, dict) and "searchTerms" in body:
            safe_headers = {
                k: v
                for k, v in req.headers.items()
                if k.lower() == "content-type" or k.lower().startswith("x-")
            }
            self.captured = {"url": req.url, "headers": safe_headers, "body": body}

    def _wait_for_challenge_clear(self, timeout_s: int = 60) -> None:
        deadline = time.time() + timeout_s
        notified = False
        while time.time() < deadline:
            try:
                title = self._page.title()
                html = self._page.content()
            except Exception:
                self._page.wait_for_timeout(1000)
                continue
            if not is_challenge_page(html, title):
                return
            if not notified:
                print("Fastly challenge detected — waiting for it to clear in the browser window...")
                notified = True
            self._page.wait_for_timeout(1000)
        raise ChallengeOrBlockedError("Timed out waiting for Fastly challenge to clear in Playwright.")

    def _capture_session(self) -> None:
        self.captured = None
        self._page.goto(f"{HLTB_BASE}/?q=Portal", wait_until="domcontentloaded", timeout=30000)
        self._wait_for_challenge_clear()

        for _ in range(20):
            if self.captured is not None:
                break
            self._page.wait_for_timeout(500)

        if self.captured is None:
            self._page.goto(f"{HLTB_BASE}/?q=Portal", wait_until="domcontentloaded", timeout=30000)
            self._wait_for_challenge_clear()
            for _ in range(20):
                if self.captured is not None:
                    break
                self._page.wait_for_timeout(500)

        self.last_capture = time.time()
        if self.captured:
            print(f"Playwright captured live HLTB endpoint: {self.captured['url']}")
        else:
            print("Playwright could not intercept JSON search API; using rendered page scraping.")

    def _search_dom(self, query: str) -> list[dict]:
        self._page.goto(
            f"{HLTB_BASE}/?q={quote_plus(query)}",
            wait_until="domcontentloaded",
            timeout=30000,
        )
        self._wait_for_challenge_clear()
        self._page.wait_for_timeout(2000)

        raw_cards = self._page.evaluate(
            r"""() => {
                const links = Array.from(document.querySelectorAll('a[href^="/game/"]'));
                const seen = new Set();
                const out = [];
                for (const a of links) {
                    const name = (a.textContent || "").trim();
                    const href = a.getAttribute("href") || "";
                    if (!name || seen.has(href)) continue;
                    seen.add(href);
                    let card = a.parentElement;
                    for (let i = 0; i < 4 && card; i++) {
                        if (card.innerText && (card.innerText.includes("Main Story") || card.innerText.includes("Completionist"))) {
                            break;
                        }
                        card = card.parentElement;
                    }
                    out.push({ name, text: card ? card.innerText : "" });
                }
                return out;
            }"""
        )

        results = []
        for card in raw_cards:
            text = card.get("text", "")
            main_m = re.search(r"Main Story\s*\n\s*([^\n]+)", text, flags=re.IGNORECASE)
            extra_m = re.search(r"Main \+ (?:Extra|Sides)\s*\n\s*([^\n]+)", text, flags=re.IGNORECASE)
            comp_m = re.search(r"Completionist\s*\n\s*([^\n]+)", text, flags=re.IGNORECASE)
            results.append(
                {
                    "game_name": card["name"],
                    "main_story": parse_hltb_time_text(main_m.group(1)) if main_m else None,
                    "main_extra": parse_hltb_time_text(extra_m.group(1)) if extra_m else None,
                    "completionist": parse_hltb_time_text(comp_m.group(1)) if comp_m else None,
                }
            )
        return results

    def search(self, query: str) -> list[dict]:
        if self.captured is None:
            return self._search_dom(query)

        if time.time() - self.last_capture > TOKEN_TTL_SECONDS:
            self._capture_session()
            if self.captured is None:
                return self._search_dom(query)

        for attempt in range(2):
            body = copy.deepcopy(self.captured["body"])
            body["searchTerms"] = query.split()
            body["searchPage"] = 1

            resp = self._page.evaluate(
                """async ({url, headers, body}) => {
                    const r = await fetch(url, {
                        method: "POST",
                        headers,
                        body: JSON.stringify(body),
                        credentials: "include",
                    });
                    const text = await r.text();
                    return {
                        status: r.status,
                        contentType: r.headers.get("content-type") || "",
                        text,
                    };
                }""",
                {"url": self.captured["url"], "headers": self.captured["headers"], "body": body},
            )

            if resp["status"] == 200 and "json" in resp["contentType"].lower():
                data = json.loads(resp["text"])
                if isinstance(data, dict) and isinstance(data.get("data"), list):
                    return normalize_api_results(data["data"])

            if attempt == 0 and (resp["status"] == 403 or is_challenge_page(resp["text"])):
                self._capture_session()
                if self.captured is None:
                    return self._search_dom(query)
                continue

            break

        return self._search_dom(query)

    def close(self) -> None:
        for action in (
            lambda: self._context.close(),
            lambda: self._browser.close(),
            lambda: self._pw.stop(),
        ):
            try:
                action()
            except Exception:
                pass


def build_backend(mode: str, headless: bool):
    if mode in ("auto", "curl"):
        try:
            print("Initializing HLTB client via curl_cffi...")
            return CurlCffiHLTB()
        except ImportError:
            if mode == "curl":
                raise
            print("curl_cffi not installed — switching to Playwright...")
        except ChallengeOrBlockedError as exc:
            if mode == "curl":
                raise
            print(f"curl_cffi blocked ({exc}) — switching to Playwright...")

    print("Initializing HLTB client via Playwright (Chromium)...")
    return PlaywrightHLTB(headless=headless)


def best_match(query: str, results: list[dict]) -> tuple[dict | None, float]:
    best_item = None
    best_sim = 0.0
    for item in results:
        sim = compute_similarity(query, item["game_name"])
        if sim > best_sim:
            best_sim = sim
            best_item = item
    return best_item, best_sim


def lookup_hltb(client, title: str) -> dict:
    primary_query = clean_symbols(title)
    fallback_query = strip_edition_suffix(title)

    try:
        results = client.search(primary_query)
        best, best_sim = best_match(primary_query, results)

        if fallback_query and fallback_query.lower() != primary_query.lower() and best_sim < LOW_MATCH_THRESHOLD:
            alt_results = client.search(fallback_query)
            alt, alt_sim = best_match(fallback_query, alt_results)
            if alt and alt_sim > best_sim:
                best = alt
                best_sim = alt_sim
    except ChallengeOrBlockedError:
        raise
    except Exception as exc:
        return {"status": "error", "error": str(exc)}

    if not best:
        return {
            "status": "not_found",
            "hltb_name": "",
            "similarity": 0.0,
            "main_story": None,
            "main_extra": None,
            "completionist": None,
        }

    return {
        "status": "matched",
        "hltb_name": best["game_name"],
        "similarity": round(best_sim, 3),
        "main_story": best["main_story"],
        "main_extra": best["main_extra"],
        "completionist": best["completionist"],
    }


def export_to_csv(rows: list[dict], output_path: Path) -> None:
    if not rows:
        print("Nothing to export.")
        return

    headers = [
        "Game",
        "Steam Hours",
        "Main Story (h)",
        "Main + Sides (h)",
        "Completionist (h)",
        "Left - Main (h)",
        "Left - Main+Sides (h)",
        "Status",
        "HLTB Match",
        "Match %",
        "Needs Review",
        "Steam App ID",
    ]

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(headers)

        for item in rows:
            steam_hours = item["steam_hours"]
            main_story = item["main_story"]
            main_extra = item["main_extra"]
            completionist = item["completionist"]
            hltb_name = item["hltb_name"]
            sim = item["similarity"] or 0.0

            left_main = round(max(0.0, main_story - steam_hours), 1) if main_story is not None else ""
            left_extra = round(max(0.0, main_extra - steam_hours), 1) if main_extra is not None else ""

            if main_story is None:
                status = "Unmatched"
            elif steam_hours == 0:
                status = "Unplayed"
            elif steam_hours >= main_story:
                status = "Past Main"
            else:
                status = "In Progress"

            needs_review = "Yes" if (not hltb_name or sim < LOW_MATCH_THRESHOLD) else ""

            writer.writerow(
                [
                    item["name"],
                    steam_hours,
                    main_story if main_story is not None else "",
                    main_extra if main_extra is not None else "",
                    completionist if completionist is not None else "",
                    left_main,
                    left_extra,
                    status,
                    hltb_name,
                    f"{round(sim * 100)}%",
                    needs_review,
                    item["appid"],
                ]
            )

    matched_count = sum(1 for r in rows if r["main_story"] is not None)
    total_played = sum(r["steam_hours"] for r in rows)
    total_left_main = sum(
        max(0.0, r["main_story"] - r["steam_hours"]) for r in rows if r["main_story"] is not None
    )

    print(f"\nSaved CSV to: {output_path.resolve()}")
    print(
        f"Summary: {len(rows)} games ({matched_count} matched) | "
        f"Played: {total_played:.1f}h | Left (Main Story): {total_left_main:.1f}h"
    )


def main():
    parser = argparse.ArgumentParser(
        description="Export Steam library and HowLongToBeat times into a CSV file."
    )
    parser.add_argument("--output", default="steam_backlog.csv", help="Output .csv path")
    parser.add_argument("--limit", type=int, default=0, help="Limit number of games (for testing)")
    parser.add_argument("--include-free", action="store_true", help="Include free-to-play games")
    parser.add_argument("--delay", type=float, default=1.5, help="Seconds between HLTB requests")
    parser.add_argument("--refresh-cache", action="store_true", help="Ignore existing HLTB cache")
    parser.add_argument(
        "--backend",
        choices=("auto", "curl", "playwright"),
        default="auto",
        help="HLTB backend strategy (default: auto = curl_cffi then Playwright fallback)",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Run Playwright headless instead of showing a Chromium window",
    )
    args = parser.parse_args()

    api_key, steam_id = get_credentials()
    print("Fetching Steam library...")
    games = fetch_steam_games(api_key, steam_id, include_free=args.include_free)
    if args.limit > 0:
        games = games[: args.limit]
    print(f"Found {len(games)} games to process.\n")

    cache = {} if args.refresh_cache else load_cache(CACHE_FILE)
    client = None
    hltb_disabled = False
    rows = []

    try:
        for idx, game in enumerate(games, start=1):
            appid = int(game["appid"])
            key = str(appid)
            name = game.get("name", f"App {appid}")
            steam_hours = round(game.get("playtime_forever", 0) / 60.0, 1)

            if key in cache:
                entry = cache[key]
                source = "cache"
            elif hltb_disabled:
                entry = {
                    "status": "error",
                    "error": "HLTB skipped (blocked)",
                    "hltb_name": "",
                    "similarity": 0.0,
                    "main_story": None,
                    "main_extra": None,
                    "completionist": None,
                }
                source = "skipped"
            else:
                if client is None:
                    try:
                        client = build_backend(args.backend, args.headless)
                    except Exception as exc:
                        print(f"\nHLTB initialization failed ({exc}). Exporting Steam library without HLTB times.")
                        hltb_disabled = True
                        entry = {
                            "status": "error",
                            "error": str(exc),
                            "hltb_name": "",
                            "similarity": 0.0,
                            "main_story": None,
                            "main_extra": None,
                            "completionist": None,
                        }
                        source = "skipped"

                if not hltb_disabled and client is not None:
                    try:
                        entry = lookup_hltb(client, name)
                    except ChallengeOrBlockedError as exc:
                        if args.backend == "auto" and client.name == "curl_cffi":
                            print(f"\ncurl_cffi blocked mid-run ({exc}) — switching to Playwright...")
                            client.close()
                            try:
                                client = PlaywrightHLTB(headless=args.headless)
                                entry = lookup_hltb(client, name)
                            except Exception as pw_exc:
                                print(f"Playwright also failed ({pw_exc}). Exporting remaining Steam games as-is.")
                                hltb_disabled = True
                                entry = {"status": "error", "error": str(pw_exc)}
                        else:
                            print(f"\nHLTB blocked ({exc}). Exporting remaining Steam games as-is.")
                            hltb_disabled = True
                            entry = {"status": "error", "error": str(exc)}

                    source = client.name if client and not hltb_disabled else "skipped"
                    if entry["status"] != "error":
                        cache[key] = entry
                        if idx % 10 == 0:
                            save_cache(CACHE_FILE, cache)
                    if not hltb_disabled:
                        time.sleep(args.delay)

            main_str = f"{entry['main_story']}h" if entry.get("main_story") else "N/A"
            note = f" (err: {entry['error']})" if entry.get("status") == "error" and entry.get("error") else ""
            print(f"[{idx}/{len(games)}] {name} — Main: {main_str} | Played: {steam_hours}h [{source}]{note}")

            rows.append(
                {
                    "appid": appid,
                    "name": name,
                    "steam_hours": steam_hours,
                    "hltb_name": entry.get("hltb_name", ""),
                    "similarity": entry.get("similarity", 0.0),
                    "main_story": entry.get("main_story"),
                    "main_extra": entry.get("main_extra"),
                    "completionist": entry.get("completionist"),
                }
            )
    except KeyboardInterrupt:
        print("\nInterrupted — saving progress collected so far...")
    finally:
        if client is not None:
            client.close()
        save_cache(CACHE_FILE, cache)
        export_to_csv(rows, Path(args.output))


if __name__ == "__main__":
    main()