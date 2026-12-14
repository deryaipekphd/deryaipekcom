#!/usr/bin/env python3
"""
Pulls the 'Shortlist' tab of Ipek's House Research Google Sheet, geocodes each
address (with a committed cache so repeat runs are fast and don't hammer the
geocoder), derives a human-readable source site from each listing URL, and
writes a static JSON file the dashboard page fetches at runtime.

Auth: a Google service account, read-only, shared as a Viewer on the sheet.
Credentials come from the GOOGLE_SERVICE_ACCOUNT_JSON environment variable
(the raw JSON key contents) so nothing is written to disk in CI beyond what
google-auth needs internally.

Env vars:
  GOOGLE_SERVICE_ACCOUNT_JSON  - required. Service account key JSON (as text).
  SHEET_ID                     - required. Spreadsheet ID.
  SHEET_RANGE                  - optional. Defaults to "Shortlist!A1:T700".
  OUTPUT_PATH                  - optional. Defaults to "assets/data/houses.json".
  GEOCODE_CACHE_PATH           - optional. Defaults to "assets/data/geocode-cache.json".
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

try:
    from google.oauth2 import service_account
    from googleapiclient.discovery import build
except ImportError:
    print(
        "Missing deps. pip install google-auth google-api-python-client",
        file=sys.stderr,
    )
    raise

SCOPES = ["https://www.googleapis.com/auth/spreadsheets.readonly"]

# Domain -> friendly source name. Fallback is the bare domain.
SOURCE_NAMES = {
    "zillow.com": "Zillow",
    "redfin.com": "Redfin",
    "realtor.com": "Realtor.com",
    "homes.com": "Homes.com",
    "rockethomes.com": "Rocket Homes",
    "howardhanna.com": "Howard Hanna",
    "huntrealestate.com": "HUNT Real Estate ERA",
    "remax.com": "RE/MAX",
    "remax.net": "RE/MAX",
    "kw.com": "Keller Williams",
    "coldwellbanker.com": "Coldwell Banker",
    "coldwellbankerhomes.com": "Coldwell Banker",
    "homesearchupdate.com": "Listing alert (portal link)",
    "mail.zillow.com": "Zillow",
    "click.mail.zillow.com": "Zillow",
}

HEADER_ROW = [
    "address", "town", "zip", "price", "beds", "baths", "sqft", "garage",
    "hoa", "commute_ipek", "commute_eli", "commute_total", "south_facing",
    "env_risk", "municipality", "crime_rate", "first_seen", "url",
    "mls_status", "on_market_date",
]


def load_env_or_die(name: str) -> str:
    val = os.environ.get(name)
    if not val:
        print(f"Missing required env var: {name}", file=sys.stderr)
        sys.exit(1)
    return val


def fetch_sheet_rows(sheet_id: str, sheet_range: str) -> list[list[str]]:
    sa_json = load_env_or_die("GOOGLE_SERVICE_ACCOUNT_JSON")
    info = json.loads(sa_json)
    creds = service_account.Credentials.from_service_account_info(info, scopes=SCOPES)
    service = build("sheets", "v4", credentials=creds)
    result = (
        service.spreadsheets()
        .values()
        .get(spreadsheetId=sheet_id, range=sheet_range)
        .execute()
    )
    return result.get("values", [])


def rows_to_records(rows: list[list[str]]) -> list[dict]:
    if not rows:
        return []
    records = []
    for row in rows[1:]:  # skip header
        if not row or not row[0].strip():
            continue
        padded = row + [""] * (len(HEADER_ROW) - len(row))
        rec = dict(zip(HEADER_ROW, padded))
        records.append(rec)
    return records


def source_from_url(url: str) -> str:
    if not url:
        return ""
    try:
        host = urllib.parse.urlparse(url).netloc.lower()
    except Exception:
        return ""
    host = host[4:] if host.startswith("www.") else host
    if host in SOURCE_NAMES:
        return SOURCE_NAMES[host]
    # try registrable domain (last two labels) as a fallback match
    parts = host.split(".")
    if len(parts) >= 2:
        base = ".".join(parts[-2:])
        if base in SOURCE_NAMES:
            return SOURCE_NAMES[base]
    return host or ""


def load_cache(path: Path) -> dict:
    if path.exists():
        try:
            return json.loads(path.read_text())
        except Exception:
            return {}
    return {}


def geocode_census(full_address: str) -> tuple[float, float] | None:
    """One-line US Census geocoder. Free, no key, matches the methodology
    already used elsewhere in Ipek's sheet (see Constraints tab, S1)."""
    base = "https://geocoding.geo.census.gov/geocoder/locations/onelineaddress"
    qs = urllib.parse.urlencode(
        {"address": full_address, "benchmark": "Public_AR_Current", "format": "json"}
    )
    url = f"{base}?{qs}"
    try:
        with urllib.request.urlopen(url, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        print(f"  geocode error for {full_address!r}: {e}", file=sys.stderr)
        return None
    matches = data.get("result", {}).get("addressMatches", [])
    if not matches:
        return None
    coords = matches[0]["coordinates"]
    return float(coords["y"]), float(coords["x"])  # lat, lon


def geocode_all(records: list[dict], cache: dict) -> dict:
    updated = dict(cache)
    for rec in records:
        key = f"{rec['address']}, {rec['town']}, NY {rec['zip']}".strip()
        if key in updated and updated[key]:
            continue
        latlon = geocode_census(key)
        if latlon:
            updated[key] = {"lat": latlon[0], "lon": latlon[1]}
            print(f"  geocoded: {key} -> {latlon}")
        else:
            updated[key] = None
            print(f"  NOT FOUND: {key}")
        time.sleep(0.3)  # be polite to the free geocoder
    return updated


def to_number(s: str):
    s = (s or "").strip()
    if not s:
        return None
    try:
        if "." in s:
            return float(s)
        return int(s)
    except ValueError:
        try:
            return float(s)
        except ValueError:
            return None


def build_output(records: list[dict], geocache: dict) -> list[dict]:
    out = []
    for rec in records:
        key = f"{rec['address']}, {rec['town']}, NY {rec['zip']}".strip()
        geo = geocache.get(key)
        out.append(
            {
                "address": rec["address"],
                "town": rec["town"],
                "zip": rec["zip"],
                "lat": geo["lat"] if geo else None,
                "lon": geo["lon"] if geo else None,
                "price": to_number(rec["price"]),
                "beds": to_number(rec["beds"]),
                "baths": to_number(rec["baths"]),
                "sqft": to_number(rec["sqft"]),
                "garage": rec["garage"],
                "hoa": rec["hoa"],
                "commute_ipek_min": to_number(rec["commute_ipek"]),
                "commute_eli_min": to_number(rec["commute_eli"]),
                "commute_total_min": to_number(rec["commute_total"]),
                "south_facing": rec["south_facing"],
                "env_risk_score": to_number(rec["env_risk"]),
                "municipality": rec["municipality"],
                "crime_rate_per_1000": to_number(rec["crime_rate"]),
                "first_seen": rec["first_seen"],
                "on_market_date": rec["on_market_date"],
                "mls_status": rec["mls_status"],
                "url": rec["url"],
                "source": source_from_url(rec["url"]),
            }
        )
    return out


def main() -> None:
    sheet_id = os.environ.get("SHEET_ID") or load_env_or_die("SHEET_ID")
    sheet_range = os.environ.get("SHEET_RANGE", "Shortlist!A1:T700")
    output_path = Path(os.environ.get("OUTPUT_PATH", "assets/data/houses.json"))
    cache_path = Path(os.environ.get("GEOCODE_CACHE_PATH", "assets/data/geocode-cache.json"))

    print(f"Fetching {sheet_range} from sheet {sheet_id}...")
    rows = fetch_sheet_rows(sheet_id, sheet_range)
    records = rows_to_records(rows)
    print(f"Got {len(records)} shortlisted rows.")

    cache = load_cache(cache_path)
    cache = geocode_all(records, cache)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(cache, indent=2, sort_keys=True))

    houses = build_output(records, cache)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(
            {
                "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "count": len(houses),
                "houses": houses,
            },
            indent=2,
        )
    )
    print(f"Wrote {len(houses)} houses to {output_path}")


if __name__ == "__main__":
    main()
