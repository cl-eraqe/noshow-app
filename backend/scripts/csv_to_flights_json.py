"""
Merges a schedule export into backend/flights.json.

Usage: python csv_to_flights_json.py <input.csv|.xlsx> [output.json]
Default output: ../flights.json

The export is a partial picture — one day's departures, a few hundred flights
out of the ~1,800 the app knows. So it is merged, not substituted: a flight in
the file overwrites the entry it matches, one that is new is added, and one the
file does not mention is left alone. Replacing wholesale would delete every
flight that happened not to fly that day.

Pass --replace to rebuild from scratch instead, for a genuinely complete export.

Input columns — Arabic or English headers, in any order:

    رقم الرحلة / Flight Number      required
    الرمز / Destination / IATA      required, the 3-letter airport code
    المجدول / STD                   required, HH:MM
    الصالة / Terminal               required (H/N/T1/T4 or Hajj/North/...)

City, country and nationality are NOT read from here. They depend only on the
airport code, so they live once per airport in airports.json rather than being
repeated on every flight to it. A code missing from that file is reported at
the end so it can be added once.

Terminal: always taken from the file's own column, flight by flight. The
same airline can fly from two terminals — most of all in Hajj season — so
nothing here decides a terminal by airline, and nothing overrides the file.
A row with a blank or unrecognised terminal is imported as UNKNOWN and
listed at the end.

Domestic flights are skipped: the app covers international departures only.
A row counts as domestic when the file's Type column says so, or when its
destination is a Saudi airport.

Last seen: every international flight in the file has the day it was listed
recorded in flights-seen.json, next to the output, keeping the latest day per
flight. A merge only rewrites what changed, so flights.json cannot tell a
flight still flying from one that stopped months ago; this file can. The day
comes from the file's Date column when it has one, else from --date=YYYY-MM-DD,
else today in Jeddah. With --seen-only the dates are recorded and the flights
themselves are left untouched.
"""

import csv
import datetime
import json
import re
import sys
from pathlib import Path

TERMINAL_ALIASES = {
    "H": "Hajj", "HAJJ": "Hajj",
    "N": "North", "NORTH": "North",
    "T1": "T1", "T": "T1", "1": "T1",
    "T4": "T4", "4": "T4",
}

# Header synonyms, so an Arabic or English export both work unchanged.
HEADERS = {
    "flight":      ("رقم الرحلة", "flight number", "flight", "flight_number", "flightnumber"),
    "destination": ("الرمز", "destination", "iata", "code", "dest"),
    "std":         ("المجدول", "std", "scheduled", "time"),
    "terminal":    ("الصالة", "terminal"),
    "type":        ("النوع", "type"),          # optional: International / Domestic
    "date":        ("التاريخ", "date"),        # optional: the day the row was listed
}

# Saudi airports, for files without a Type column.
SAUDI_AIRPORTS = {
    "ABT", "AHB", "AJF", "AQI", "BHH", "DMM", "DWD", "EAM", "EJH", "ELQ", "GIZ",
    "HAS", "HOF", "JED", "KMC", "MED", "NUM", "RAE", "RAH", "RSI", "RUH", "SHW",
    "TIF", "TUI", "TUU", "ULH", "URY", "WAE", "YNB",
}


def normalize_flight_number(value):
    """SV0309 / sv 309 / 6.00E+92 -> SV309 / 6E92.

    Excel turns 6E0092 into scientific notation on save, and exports pad
    numbers with leading zeros; the app stores neither.
    """
    s = str(value).strip()
    m = re.match(r"^(\d+)(?:\.\d+)?[Ee]\+?(\d+)$", s)   # Excel scientific
    if m:
        s = f"{m.group(1)}E{m.group(2)}"
    s = s.upper().replace(" ", "")
    m = re.match(r"^([A-Z\d]{2})0*(\d+)$", s)           # drop leading zeros
    return m.group(1) + m.group(2) if m else s


def format_std(raw):
    """Normalize a scheduled time to HH:MM, from text or an Excel time cell."""
    if hasattr(raw, "strftime"):
        return raw.strftime("%H:%M")
    s = str(raw).strip()
    m = re.match(r"^(\d{1,2}):(\d{2})", s)
    return f"{int(m.group(1)):02d}:{m.group(2)}" if m else s


def format_date(raw):
    """Normalize a listing day to YYYY-MM-DD, from text or an Excel date cell."""
    if hasattr(raw, "strftime"):
        return raw.strftime("%Y-%m-%d")
    s = str(raw or "").strip()[:10]
    try:
        return datetime.datetime.strptime(s, "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        return None


def jeddah_today():
    return (datetime.datetime.utcnow() + datetime.timedelta(hours=3)).strftime("%Y-%m-%d")


def normalize_terminal(raw):
    if raw is None:
        return None
    val = str(raw).strip().upper()
    return TERMINAL_ALIASES.get(val) if val else None


def _detect_encoding(path):
    """Pick the encoding to read a CSV with.

    The import used to hardcode cp1252, which cannot represent Turkish 'ş' —
    Eskişehir arrived as "Eski?ehir" with no error raised.
    """
    for enc in ("utf-8-sig", "cp1252"):
        try:
            with open(path, encoding=enc) as f:
                f.read()
            return enc
        except UnicodeDecodeError:
            continue
    return "latin-1"


def _match_headers(names):
    """Map our four field names onto whatever this file calls its columns."""
    found = {}
    for field, aliases in HEADERS.items():
        for i, name in enumerate(names):
            if str(name or "").strip().lower() in aliases:
                found[field] = i
                break
    return found


def read_rows(path):
    """Return (header_names, rows) from a .csv or .xlsx."""
    if path.suffix.lower() in (".xlsx", ".xlsm"):
        import openpyxl
        ws = openpyxl.load_workbook(path, data_only=True).active
        values = list(ws.values)
        return list(values[0]), [r for r in values[1:] if r and r[0] is not None]
    with open(path, encoding=_detect_encoding(path)) as f:
        reader = csv.reader(f)
        header = next(reader)
        return header, [r for r in reader if r and r[0].strip()]


def main():
    if len(sys.argv) < 2:
        print("Usage: python csv_to_flights_json.py <input.csv|.xlsx> [output.json]")
        sys.exit(1)

    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    replace = "--replace" in sys.argv
    seen_only = "--seen-only" in sys.argv
    date_arg = next((a.split("=", 1)[1] for a in sys.argv[1:] if a.startswith("--date=")), None)
    if date_arg and not format_date(date_arg):
        print(f"ERROR: --date must be YYYY-MM-DD, got {date_arg!r}")
        sys.exit(1)

    input_path = Path(args[0])
    base_dir = Path(__file__).parent.parent
    output_path = Path(args[1]) if len(args) >= 2 else base_dir / "flights.json"
    seen_path = output_path.with_name("flights-seen.json")
    airports_path = base_dir / "airports.json"

    header, rows = read_rows(input_path)
    cols = _match_headers(header)
    missing = [f for f in ("flight", "destination", "std", "terminal") if f not in cols]
    if missing:
        print(f"ERROR: could not find column(s) for {', '.join(missing)}")
        print(f"       file headers: {header}")
        sys.exit(1)

    airports = json.loads(airports_path.read_text(encoding="utf-8")) if airports_path.exists() else {}

    # Start from what we already have, unless a full rebuild was asked for.
    existing = {}
    if output_path.exists() and not replace:
        existing = json.loads(output_path.read_text(encoding="utf-8"))
    flights = dict(existing)

    # A file without a Date column is taken as one day's list: --date, else today.
    default_day = format_date(date_arg) if date_arg else None
    if "date" not in cols and not default_day:
        default_day = jeddah_today()
        print(f"No Date column and no --date: recording these flights as seen on {default_day}.")
    seen = json.loads(seen_path.read_text(encoding="utf-8")) if seen_path.exists() else {}
    seen_days = set()

    added, updated, unchanged = [], [], 0
    unknown_terminal, unknown_airport = [], {}
    domestic = 0
    for row in rows:
        fn = normalize_flight_number(row[cols["flight"]])
        if not fn:
            continue

        dest = str(row[cols["destination"]] or "").strip().upper()
        kind = str(row[cols["type"]] or "").strip().lower() if "type" in cols else ""
        if kind == "domestic" or dest in SAUDI_AIRPORTS:
            domestic += 1
            continue
        terminal = normalize_terminal(row[cols["terminal"]]) or "UNKNOWN"
        if terminal == "UNKNOWN":
            unknown_terminal.append((fn, row[cols["terminal"]]))
        if dest and dest not in airports:
            unknown_airport.setdefault(dest, []).append(fn)

        day = (format_date(row[cols["date"]]) if "date" in cols else None) or default_day
        if day and (fn in flights or not seen_only):
            seen_days.add(day)
            if day > seen.get(fn, ""):
                seen[fn] = day
        if seen_only:
            continue

        entry = {
            "destination": dest,
            "std": format_std(row[cols["std"]]),
            "terminal": terminal,
        }
        before = flights.get(fn)
        if before is None:
            added.append(fn)
        elif before != entry:
            updated.append((fn, before, entry))
        else:
            unchanged += 1
        flights[fn] = entry

    seen_path.write_text(
        json.dumps(dict(sorted(seen.items())), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    span = f"{min(seen_days)} to {max(seen_days)}" if seen_days else "no day"
    if seen_only:
        print(f"{len(rows)} row(s) in the file -> last seen {span} recorded in {seen_path}")
        print(f"  {len(seen)} flights have a last-seen day; flights untouched")
        return

    output_path.write_text(
        json.dumps(dict(sorted(flights.items())), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    kept = len(flights) - len(added) - len(updated) - unchanged
    print(f"{len(rows)} row(s) in the file -> {output_path}")
    print(f"  last seen {span} recorded in {seen_path.name}")
    if domestic:
        print(f"  skipped   {domestic:>5}   domestic (outside the app's scope)")
    print(f"  added     {len(added):>5}")
    print(f"  updated   {len(updated):>5}")
    print(f"  unchanged {unchanged:>5}")
    if not replace:
        print(f"  untouched {kept:>5}   (not in this file, left as they were)")
    print(f"  total     {len(flights):>5} flights")

    if updated:
        print(f"\nCHANGED — the file disagreed with what we had:")
        for fn, b, a_ in updated[:30]:
            diffs = [f"{k}: {b.get(k)} -> {a_[k]}" for k in a_ if b.get(k) != a_[k]]
            print(f"  {fn:<9} {'; '.join(diffs)}")
        if len(updated) > 30:
            print(f"  ... and {len(updated) - 30} more")

    if unknown_terminal:
        print(f"\nWARNING: {len(unknown_terminal)} flight(s) with no recognised terminal "
              f"(imported as UNKNOWN):")
        for fn, raw in unknown_terminal:
            print(f"  {fn:<9} file: {raw!r}")

    if unknown_airport:
        print(f"\nWARNING: {len(unknown_airport)} airport code(s) missing from airports.json — "
              f"flights to them will have no nationality until added:")
        for code, fns in sorted(unknown_airport.items()):
            print(f"  {code}  ({len(fns)} flight(s): {', '.join(fns[:3])})")


if __name__ == "__main__":
    main()
