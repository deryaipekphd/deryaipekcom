#!/usr/bin/env python3
"""
Builds assets/data/houses.json for house-hunt.html from the House Research
Google Sheet.

The Shortlist tab decides which houses appear. Each shortlisted row is joined
to the Listings tab (by address + zip) to pick up what the Shortlist does not
carry: coordinates (from the Map column), every source that reported the
listing, lot size, year built, style, basement, central air, heat, school
district and the county report link. The MLS check tab adds the day each house
entered its current status, and the sold date and price where Listings has none.

Coordinates come from the sheet. The Census geocoder is only a fallback for a
shortlisted row with no match or no coordinates in Listings, and its answers
are cached in assets/data/geocode-cache.json.

Auth: a Google service account, read-only, shared as a Viewer on the sheet.

Env vars:
  GOOGLE_SERVICE_ACCOUNT_JSON  - required. Service account key JSON (as text).
  SHEET_ID                     - required. Spreadsheet ID.
  SHORTLIST_RANGE              - optional. Default "Shortlist!A1:T".
  LISTINGS_RANGE               - optional. Default "Listings!A1:AZ".
  MLS_RANGE                    - optional. Default "'MLS check'!A1:L".
  OUTPUT_PATH                  - optional. Default "assets/data/houses.json".
  GEOCODE_CACHE_PATH           - optional. Default "assets/data/geocode-cache.json".
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

SCOPES = ["https://www.googleapis.com/auth/spreadsheets.readonly"]

# Domain -> friendly name, used only when Listings has no Source for a row.
SOURCE_NAMES = {
    "zillow.com": "Zillow",
    "redfin.com": "Redfin",
    "realtor.com": "Realtor.com",
    "homes.com": "Homes.com",
    "rockethomes.com": "Rocket Homes",
    "howardhanna.com": "Howard Hanna",
    "huntrealestate.com": "HUNT",
    "remax.com": "RE/MAX",
    "remax.net": "RE/MAX",
    "kw.com": "Keller Williams",
    "coldwellbanker.com": "Coldwell Banker",
    "coldwellbankerhomes.com": "Coldwell Banker",
}

# Shortlist header -> output key
SHORTLIST_FIELDS = {
    "Address": "address",
    "Town": "town",
    "Zip": "zip",
    "Price": "price",
    "Beds": "beds",
    "Baths": "baths",
    "Sq ft": "sqft",
    "Garage": "garage",
    "HOA": "hoa",
    "Commute Ipek (min)": "commute_ipek_min",
    "Commute Eli (min)": "commute_eli_min",
    "Commute total (min)": "commute_total_min",
    "South-facing": "south_facing",
    "Env risk score": "env_risk_score",
    "Municipality": "municipality",
    "Crime rate /1,000": "crime_rate_per_1000",
    "First seen": "first_seen",
    "URL": "url",
    "MLS status": "mls_status",
    "On market date (MLS)": "on_market_date",
}

# Listings header -> output key (only what the Shortlist lacks)
LISTINGS_FIELDS = {
    "Listing ID": "id",
    "Source": "sources",
    "Lot (ac)": "lot_acres",
    "Year built": "year_built",
    "Style": "style",
    "Basement": "basement",
    "Central air": "central_air",
    "Heat": "heat",
    "School district": "school_district",
    "County report (sales history)": "county_report_url",
    "Sold date": "sold_date",
    "Sold price": "sold_price",
    "Map": "_map",
    "URL": "_url",
}

NUMERIC = {
    "price", "beds", "baths", "sqft", "commute_ipek_min", "commute_eli_min",
    "commute_total_min", "env_risk_score", "crime_rate_per_1000",
}

MAP_COORDS = re.compile(r"query=(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)")


def norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def to_number(s):
    s = (s or "").strip().replace(",", "").replace("$", "")
    if not s:
        return None
    try:
        f = float(s)
    except ValueError:
        return None
    return int(f) if f.is_integer() else f


def table(rows: list[list[str]], fields: dict[str, str]) -> list[dict]:
    """Rows -> dicts, picking columns by header name so that reordering or
    adding columns in the sheet does not break the join."""
    if not rows:
        return []
    header = [h.strip() for h in rows[0]]
    cols = {h: i for i, h in enumerate(header)}
    missing = [h for h in fields if h not in cols]
    if missing:
        print(f"  warning: sheet has no column(s) {missing}", file=sys.stderr)
    out = []
    for row in rows[1:]:
        rec = {}
        for h, key in fields.items():
            i = cols.get(h)
            rec[key] = row[i].strip() if i is not None and i < len(row) else ""
        out.append(rec)
    return out


def index_listings(rows: list[list[str]]) -> tuple[dict, dict]:
    """Two lookups into Listings: (address, zip) and address alone."""
    fields = dict(LISTINGS_FIELDS, **{"Address": "address", "Zip": "zip"})
    by_addr_zip, by_addr = {}, {}
    for rec in table(rows, fields):
        a = norm(rec["address"])
        if not a:
            continue
        for index, key in ((by_addr_zip, (a, rec["zip"].strip())), (by_addr, a)):
            old = index.get(key)
            if old is None:
                index[key] = rec
                continue
            # Same address twice: the row with coordinates leads, and the
            # other one fills in whatever it left blank.
            lead, other = (
                (rec, old)
                if not MAP_COORDS.search(old["_map"]) and MAP_COORDS.search(rec["_map"])
                else (old, rec)
            )
            index[key] = {k: lead[k] or other[k] for k in lead}
    return by_addr_zip, by_addr


def source_from_url(url: str) -> str:
    try:
        host = urllib.parse.urlparse(url or "").netloc.lower()
    except ValueError:
        return ""
    parts = host.split(".")
    for n in (3, 2):
        base = ".".join(parts[-n:])
        if base in SOURCE_NAMES:
            return SOURCE_NAMES[base]
    return ""


def safe_url(url: str) -> str:
    url = (url or "").strip()
    return url if url.lower().startswith(("https://", "http://")) else ""


def geocode_census(full_address: str):
    base = "https://geocoding.geo.census.gov/geocoder/locations/onelineaddress"
    qs = urllib.parse.urlencode(
        {"address": full_address, "benchmark": "Public_AR_Current", "format": "json"}
    )
    try:
        with urllib.request.urlopen(f"{base}?{qs}", timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as e:  # network trouble must not sink the whole run
        print(f"  geocode error for {full_address!r}: {e}", file=sys.stderr)
        return None
    matches = data.get("result", {}).get("addressMatches", [])
    if not matches:
        return None
    c = matches[0]["coordinates"]
    return float(c["y"]), float(c["x"])


def build_houses(shortlist_rows, listings_rows, geocache=None, geocode=None):
    """Join Shortlist to Listings. `geocode` is a callable used only for rows
    the sheet has no coordinates for; pass None to skip the fallback."""
    geocache = {} if geocache is None else geocache
    by_addr_zip, by_addr = index_listings(listings_rows)
    houses, unmatched, no_coords = [], [], []

    for rec in table(shortlist_rows, SHORTLIST_FIELDS):
        if not rec["address"]:
            continue
        a = norm(rec["address"])
        match = by_addr_zip.get((a, rec["zip"])) or by_addr.get(a)
        if match is None:
            unmatched.append(rec["address"])
            match = {k: "" for k in LISTINGS_FIELDS.values()}

        house = {k: (to_number(v) if k in NUMERIC else v) for k, v in rec.items()}
        # Stable key for the star ratings: the Listing ID, or the address when
        # the row has no match in Listings.
        house["id"] = match["id"] or f"{a}|{rec['zip']}"
        house["url"] = safe_url(rec["url"]) or safe_url(match["_url"])
        house["sources"] = (
            [s.strip() for s in match["sources"].split(";") if s.strip()]
            or [s for s in [source_from_url(house["url"])] if s]
        )
        for key in ("lot_acres", "year_built"):
            house[key] = to_number(match[key])
        for key in ("style", "basement", "central_air", "heat", "school_district"):
            house[key] = match[key]
        house["county_report_url"] = safe_url(match["county_report_url"])
        house["sold_date"] = match["sold_date"]
        house["sold_price"] = to_number(match["sold_price"])

        lat = lon = None
        m = MAP_COORDS.search(match["_map"])
        if m:
            lat, lon = float(m.group(1)), float(m.group(2))
        else:
            key = f"{rec['address']}, {rec['town']}, NY {rec['zip']}"
            if key not in geocache and geocode is not None:
                hit = geocode(key)
                geocache[key] = {"lat": hit[0], "lon": hit[1]} if hit else None
                time.sleep(0.3)
            if geocache.get(key):
                lat, lon = geocache[key]["lat"], geocache[key]["lon"]
        if lat is None:
            no_coords.append(rec["address"])
        house["lat"], house["lon"] = lat, lon
        houses.append(house)

    return houses, unmatched, no_coords


MLS_FIELDS = {
    "Listing ID": "id",
    "Address (as in Listings)": "address",
    "Zip": "zip",
    "Checked on": "checked_on",
    "Close date (MLS)": "close_date",
    "Close price (MLS)": "close_price",
    "Status history": "history",
}
ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}")
ENDED = re.compile(r"closed|sold|off market", re.I)


def iso_date(text) -> str:
    m = ISO_DATE.match((text or "").strip())
    return m.group(0) if m else ""


def add_status_dates(houses, mls_rows=None, previous=None) -> None:
    """Adds "status_since" to each house, and fills a missing sold date and
    price from the MLS check tab.

    status_since is the day the house entered its current status: the last
    entry for that status in the tab's "Status history" (written as
    "YYYY-MM-DD: Status; ..."). A closed or off-market house with no history
    falls back to its "Checked on" date. The page hides old closed and
    off-market houses by this date, so once a date is known it is kept: if the
    previous data file had the house in the same status with an earlier date,
    that date stays. `previous` maps house id to the house from that file.
    """
    previous = previous or {}
    by_key, by_id = {}, {}
    for rec in table(mls_rows or [], MLS_FIELDS):
        if rec["address"]:
            by_key[(norm(rec["address"]), rec["zip"])] = rec
        if rec["id"]:
            by_id[rec["id"]] = rec
    for house in houses:
        row = by_key.get((norm(house["address"]), house["zip"])) or by_id.get(house["id"]) or {}
        status = house.get("mls_status") or ""
        if not house.get("sold_date"):
            house["sold_date"] = iso_date(row.get("close_date"))
        if house.get("sold_price") is None:
            house["sold_price"] = to_number(row.get("close_price"))
        since = ""
        for entry in (row.get("history") or "").split(";"):
            day, _, what = entry.strip().partition(":")
            if iso_date(day) and norm(what) == norm(status):
                since = iso_date(day)
        if not since and ENDED.search(status):
            since = iso_date(row.get("checked_on"))
        before = previous.get(house["id"]) or {}
        kept = before.get("status_since") or ""
        if kept and before.get("mls_status") == status and (not since or kept < since):
            since = kept
        house["status_since"] = since


def load_previous(output_path: Path) -> dict:
    try:
        return {h.get("id"): h for h in json.loads(output_path.read_text())["houses"]}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def write_output(houses, output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(
            {
                "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "count": len(houses),
                "houses": houses,
            },
            indent=1,
        )
    )


def fetch_ranges(sheet_id: str, ranges: list[str]) -> list[list[list[str]]]:
    from google.oauth2 import service_account
    from googleapiclient.discovery import build

    raw = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")
    if not raw:
        sys.exit("Missing required env var: GOOGLE_SERVICE_ACCOUNT_JSON")
    creds = service_account.Credentials.from_service_account_info(
        json.loads(raw), scopes=SCOPES
    )
    service = build("sheets", "v4", credentials=creds, cache_discovery=False)
    result = (
        service.spreadsheets()
        .values()
        .batchGet(spreadsheetId=sheet_id, ranges=ranges)
        .execute()
    )
    return [vr.get("values", []) for vr in result.get("valueRanges", [])]


def main() -> None:
    sheet_id = os.environ.get("SHEET_ID") or sys.exit("Missing required env var: SHEET_ID")
    shortlist_range = os.environ.get("SHORTLIST_RANGE", "Shortlist!A1:T")
    listings_range = os.environ.get("LISTINGS_RANGE", "Listings!A1:AZ")
    output_path = Path(os.environ.get("OUTPUT_PATH", "assets/data/houses.json"))
    cache_path = Path(os.environ.get("GEOCODE_CACHE_PATH", "assets/data/geocode-cache.json"))

    mls_range = os.environ.get("MLS_RANGE", "'MLS check'!A1:L")
    shortlist_rows, listings_rows, mls_rows = fetch_ranges(
        sheet_id, [shortlist_range, listings_range, mls_range]
    )
    print(f"Shortlist rows: {len(shortlist_rows) - 1}, Listings rows: {len(listings_rows) - 1}")

    cache = json.loads(cache_path.read_text()) if cache_path.exists() else {}
    houses, unmatched, no_coords = build_houses(
        shortlist_rows, listings_rows, cache, geocode_census
    )
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(cache, indent=1, sort_keys=True))

    if not houses:
        sys.exit("Shortlist came back empty; leaving the existing data file alone.")
    add_status_dates(houses, mls_rows, load_previous(output_path))
    write_output(houses, output_path)
    print(f"Wrote {len(houses)} houses to {output_path}")
    if unmatched:
        print(f"No Listings match for {len(unmatched)}: {unmatched}")
    if no_coords:
        print(f"No coordinates for {len(no_coords)}: {no_coords}")


if __name__ == "__main__":
    main()
