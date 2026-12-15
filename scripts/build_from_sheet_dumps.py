#!/usr/bin/env python3
"""
Builds assets/data/houses.json from saved Google Sheets connector results.

This is the path the daily scheduled refresh uses: a Claude session reads the
sheet through its Google Sheets connection, each result is saved to a file, and
this script turns those files into the data file. (update_dashboard_data.py is
the other path, for a run with its own Google service account.)

Usage:
    python3 scripts/build_from_sheet_dumps.py PATH [PATH ...]

Each PATH is a saved get_values result, or a folder of them. Exactly these
ranges are used (any end row, or none), and anything else is ignored:
    Shortlist!A1:T
    Listings!A1:F   Listings!G1:M   Listings!Z1:AG   Listings!AN1:AT
    'MLS check'!A1:L
When a folder holds several results for the same range, the newest is used.
The MLS check result supplies the status dates. A run without it still works:
the dates already in the data file are kept, and a warning is printed.

Exits non-zero, writing nothing, if the data looks incomplete.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from update_dashboard_data import (  # noqa: E402
    add_status_dates, build_houses, load_previous, write_output,
)

OUTPUT = Path(__file__).resolve().parent.parent / "assets" / "data" / "houses.json"
NEEDED_SHORTLIST = ["Address", "Zip", "Price", "MLS status", "Commute total (min)"]
NEEDED_LISTINGS = ["Listing ID", "Source", "Address", "Zip", "Map", "URL",
                   "County report (sales history)"]
WANTED = {("Shortlist", "A", "T"), ("Listings", "A", "F"), ("Listings", "G", "M"),
          ("Listings", "Z", "AG"), ("Listings", "AN", "AT")}
OPTIONAL = {("MLS check", "A", "L")}
RANGE = re.compile(r"^'?(?P<tab>[^'!]+)'?!(?P<first>[A-Z]+)1:(?P<last>[A-Z]+)\d*$")


def read_dump(path: Path):
    """A saved result is either the JSON itself or a list wrapping it as text."""
    try:
        data = json.loads(path.read_text())
    except (ValueError, UnicodeDecodeError, OSError):
        return None
    if isinstance(data, list) and data and isinstance(data[0], dict) and "text" in data[0]:
        try:
            data = json.loads(data[0]["text"])
        except ValueError:
            return None
    if isinstance(data, dict) and "range" in data and isinstance(data.get("values"), list):
        return data
    return None


def span(rng: str):
    m = RANGE.match(rng)
    return (m["tab"], m["first"], m["last"]) if m else None


def collect(paths: list[str]) -> dict[tuple, dict]:
    """Newest dump for each wanted (tab, first column, last column)."""
    files: list[Path] = []
    for p in map(Path, paths):
        files += [f for f in p.iterdir() if f.is_file()] if p.is_dir() else [p]
    newest: dict[tuple, tuple[float, dict]] = {}
    for f in files:
        if f.suffix not in (".json", ".txt"):
            continue
        dump = read_dump(f)
        key = span(dump["range"]) if dump else None
        if key not in WANTED | OPTIONAL or not dump["values"]:
            continue
        mtime = f.stat().st_mtime
        if key not in newest or mtime > newest[key][0]:
            newest[key] = (mtime, dump)
    return {key: dump for key, (_, dump) in newest.items()}


def side_by_side(chunks: list[list[list[str]]]) -> list[list[str]]:
    """Join column chunks of one tab into full-width rows."""
    widths = [len(c[0]) for c in chunks]
    rows = []
    for i in range(max(len(c) for c in chunks)):
        row: list[str] = []
        for chunk, width in zip(chunks, widths):
            cells = chunk[i] if i < len(chunk) else []
            row += list(cells[:width]) + [""] * (width - len(cells))
        rows.append(row)
    return rows


def main() -> None:
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    dumps = collect(sys.argv[1:])
    shortlist, listing_chunks, mls = None, [], None
    for key, dump in sorted(dumps.items()):
        if key[0] == "Shortlist":
            shortlist = dump["values"]
        elif key[0] == "MLS check":
            mls = dump["values"]
        else:
            listing_chunks.append(dump["values"])
        print(f"using {dump['range']}: {len(dump['values']) - 1} rows")

    absent = sorted(f"{t}!{a}1:{b}" for t, a, b in WANTED - set(dumps))
    if absent:
        sys.exit(f"No saved result for {absent}. Nothing written.")
    listings = side_by_side(listing_chunks)

    for name, header, needed in (("Shortlist", shortlist[0], NEEDED_SHORTLIST),
                                 ("Listings", listings[0], NEEDED_LISTINGS)):
        missing = [h for h in needed if h not in [x.strip() for x in header]]
        if missing:
            sys.exit(f"{name} is missing column(s) {missing}: a range was not fetched, "
                     f"or the sheet's headers changed. Nothing written.")

    houses, unmatched, no_coords = build_houses(shortlist, listings)
    if not houses:
        sys.exit("The Shortlist came back empty. Nothing written.")
    if len(no_coords) > 0.1 * len(houses):
        sys.exit(f"{len(no_coords)} of {len(houses)} houses have no coordinates, which "
                 f"suggests incomplete Listings data. Nothing written.")

    previous = load_previous(OUTPUT)
    if mls is None:
        print("warning: no 'MLS check'!A1:L result, so status dates are carried over "
              "from the existing data file and new ones are not added.")
    add_status_dates(houses, mls, previous)
    current = {h["id"]: h for h in houses}
    added = [h["address"] for i, h in current.items() if i not in previous]
    removed = [h.get("address") for i, h in previous.items() if i not in current]
    changed = [h["address"] for i, h in current.items() if i in previous and h != previous[i]]

    write_output(houses, OUTPUT)
    print(f"wrote {len(houses)} houses to {OUTPUT}")
    print(f"added {len(added)}: {added[:15]}")
    print(f"removed {len(removed)}: {removed[:15]}")
    print(f"changed {len(changed)}: {changed[:15]}")
    if unmatched:
        print(f"no Listings match for {len(unmatched)}: {unmatched[:15]}")
    if no_coords:
        print(f"no coordinates for {len(no_coords)}: {no_coords[:15]}")


if __name__ == "__main__":
    main()
