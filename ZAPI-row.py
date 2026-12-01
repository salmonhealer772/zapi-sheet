#!/usr/bin/env python3
"""
ZAPI-row.py — Pull ZAPI manifest and push to IPCO copy sheet,
organized by departure TIME SLOT.

Each sheet row = one time slot (anchored by Adventure departure times).
Adventure + Ferry for the same time go on the same row.
Non-time-sensitive columns (Disc, Ult, Snork/Yak) go on the date row only.

Usage:
    python3 ZAPI-row.py                  # today
    python3 ZAPI-row.py --date today
    python3 ZAPI-row.py --date tomorrow
    python3 ZAPI-row.py --date 7/31/2026
"""

import argparse
import logging
import os
import re
import sys
import time as _time
import xml.etree.ElementTree as ET
from collections import OrderedDict
from datetime import date, datetime, timedelta
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError

import gspread
from dotenv import load_dotenv

load_dotenv()

# ── Config from .env ────────────────────────────────────────────────
ZAPI_URL        = os.getenv("ZAPI_URL")
ZAPI_TOKEN      = os.getenv("ZAPI_TOKEN")
ZAPI_ACCOUNT_ID = os.getenv("ZAPI_ACCOUNT_ID")
ZAPI_USER_ID    = os.getenv("ZAPI_USER_ID")
SA_KEY_PATH     = os.getenv("SA_KEY_PATH")
SPREADSHEET_ID  = os.getenv("SPREADSHEET_ID")
SHEET_NAME      = os.getenv("SHEET_NAME")

DATE_COL = 2   # Column B

# ── Activity ID sets ────────────────────────────────────────────────
ADVENTURE_IDS        = {167, 168, 210, 211, 275}
DISCOVERY_AM_IDS     = {169, 173, 221, 268}
DISCOVERY_PM_IDS     = {170, 174, 222}
ULTIMATE_IDS         = {171, 276}
SNORKEL_YAK_IDS      = {172, 277}
FERRY_ID             = 197

PRIV_ADVENTURE_IDS   = {186, 261, 266}
PRIV_DISCOVERY_IDS   = {187, 263, 267, 278, 279, 280}
PRIV_ULTIMATE_IDS    = {252}
PRIV_SNORKEL_YAK_IDS = {253}

ALL_PRIVATE = (PRIV_ADVENTURE_IDS | PRIV_DISCOVERY_IDS |
               PRIV_ULTIMATE_IDS | PRIV_SNORKEL_YAK_IDS)
ALL_ADV_IDS = ADVENTURE_IDS | PRIV_ADVENTURE_IDS

INCLUDED_ACTIVITY_IDS = (
    ADVENTURE_IDS | DISCOVERY_AM_IDS | DISCOVERY_PM_IDS |
    ULTIMATE_IDS | SNORKEL_YAK_IDS | {FERRY_ID} | ALL_PRIVATE
)

# ── Logging ─────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.WARNING, format="%(levelname)s: %(message)s", stream=sys.stderr)
log = logging.getLogger(__name__)

# ═════════════════════════════════════════════════════════════════════
# Retry helper for Google Sheets 429 rate limits
# ═════════════════════════════════════════════════════════════════════

def retry_429(fn, *args, **kwargs):
    """Call fn(*args, **kwargs). On gspread 429 APIError, retry with
    exponential backoff: 10s, 20s, then fail. Max 3 attempts."""
    for attempt in range(3):
        try:
            return fn(*args, **kwargs)
        except gspread.exceptions.APIError as e:
            # Check if it's a 429
            is_429 = False
            try:
                if hasattr(e, 'response') and e.response is not None:
                    is_429 = (e.response.status_code == 429)
            except Exception:
                pass
            if not is_429:
                # Check the error message for [429]
                msg = str(e)
                if '[429]' not in msg and '429' not in msg:
                    raise
            if attempt >= 2:
                raise
            delay = 10 * (2 ** attempt)
            log.warning("rate limited (429), retrying in %ds (attempt %d/3)...",
                        delay, attempt + 2)
            _time.sleep(delay)

# ═════════════════════════════════════════════════════════════════════
# ZAPI helpers
# ═════════════════════════════════════════════════════════════════════

def _text(el, tag, default=""):
    child = el.find(tag)
    return (child.text or "").strip() if child is not None else default

def _int(el, tag, default=0):
    try:    return int(_text(el, tag))
    except (ValueError, TypeError): return default

def _partial_time(s):
    if not s: return ""
    return s.strip().split()[-1]

def build_request_xml(query_date):
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<request>
  <zapiToken>{ZAPI_TOKEN}</zapiToken>
  <zapiAccountId>{ZAPI_ACCOUNT_ID}</zapiAccountId>
  <zapiUserId>{ZAPI_USER_ID}</zapiUserId>
  <zapiMethod>
    <methodName>zapiGetManifestEntireDayByDate</methodName>
    <date>{query_date.strftime('%Y-%m-%d')}</date>
  </zapiMethod>
</request>"""

def extract_bookings(root, query_date):
    date_str = query_date.strftime("%Y-%m-%d")
    activities = root.find("activities")
    if activities is None:
        for tag in ("methodResponse", "result", "data", "response"):
            w = root.find(tag)
            if w is not None:
                activities = w.find("activities")
                if activities is not None: break
    if activities is None:
        raise ValueError("could not find <activities> in API response")

    for act in activities.findall("activity"):
        aid = _int(act, "activityId")
        if aid not in INCLUDED_ACTIVITY_IDS: continue

        times_el = act.find("activityTimes")
        activity_times = []
        if times_el is not None:
            for t in times_el.findall("activityTime"):
                activity_times.append(_partial_time(_text(t, ".")))

        bookings_el = act.find("bookings") or act.find("allBookings")
        if bookings_el is None: continue

        for b in bookings_el.findall("booking"):
            pax = b.find("passengers")
            adults = children = seniors = infants = 0
            if pax is not None:
                adults   = _int(pax, "adults")
                children = _int(pax, "children")
                seniors  = _int(pax, "seniors")
                infants  = _int(pax, "infants")
            total = adults + children + seniors + infants

            btime = _partial_time(_text(b, "activityTime"))
            if not btime and activity_times:
                btime = activity_times[0]

            yield {
                "activityDate": date_str,
                "activityId": aid,
                "activityTime": btime,
                "adults": adults, "children": children,
                "seniors": seniors, "infants": infants,
                "totalGuests": total,
            }

def fetch_manifest(query_date):
    req = Request(ZAPI_URL, data=build_request_xml(query_date).encode(),
                  headers={"Content-Type": "application/xml"}, method="POST")
    try:
        with urlopen(req, timeout=30) as resp:
            raw = resp.read()
    except HTTPError as e:
        raise RuntimeError(f"HTTP {e.code}") from e
    except URLError as e:
        raise RuntimeError(f"connection error: {e.reason}") from e
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as e:
        raise RuntimeError(f"XML parse error: {e}") from e
    err = root.findtext("errorMessage")
    if err: raise RuntimeError(f"ZAPI error: {err}")
    return list(extract_bookings(root, query_date))

# ═════════════════════════════════════════════════════════════════════
# Time helpers
# ═════════════════════════════════════════════════════════════════════

_TIME_RE = re.compile(r'(\d{1,2}):(\d{2})\s*(AM|PM|am|pm)?')

def parse_time_label(cell_value):
    """Extract the FIRST HH:MM pattern from a cell value.
    Returns normalized 'H:MM' (24h, no leading zero) or None."""
    if not cell_value: return None
    m = _TIME_RE.search(str(cell_value))
    if not m: return None
    hour = int(m.group(1)); minute = int(m.group(2))
    ampm = (m.group(3) or "").upper()
    if ampm == "PM" and hour < 12: hour += 12
    if ampm == "AM" and hour == 12: hour = 0
    return f"{hour}:{minute:02d}"

def normalize_time(t):
    """Normalize ZAPI activityTime to 'H:MM' 24h (no leading zero on hour)."""
    t = t.strip()
    m = _TIME_RE.search(t)
    if not m:
        m2 = re.match(r'(\d{1,2}):(\d{2})$', t)
        if m2: return f"{int(m2.group(1))}:{int(m2.group(2)):02d}"
        return t
    hour = int(m.group(1)); minute = int(m.group(2))
    ampm = (m.group(3) or "").upper()
    if ampm == "PM" and hour < 12: hour += 12
    if ampm == "AM" and hour == 12: hour = 0
    return f"{hour}:{minute:02d}"

def time_sort_key(t):
    try:
        h, m = t.split(":")
        return int(h) * 60 + int(m)
    except (ValueError, AttributeError):
        return 9999

def time_diff_minutes(a, b):
    """Absolute difference in minutes between two 'HH:MM' times."""
    return abs(time_sort_key(a) - time_sort_key(b))

# ═════════════════════════════════════════════════════════════════════
# Sheet helpers  (all take pre-fetched col_b to avoid redundant reads)
# ═════════════════════════════════════════════════════════════════════

def find_date_row(col_b, query_date):
    """Fuzzy-match query_date against pre-fetched column B list."""
    day_str = str(query_date.day)
    month_full = query_date.strftime("%B").lower()
    month_abbr = query_date.strftime("%b").lower()
    month_num = query_date.month
    day_num = query_date.day

    for i, val in enumerate(col_b, 1):
        if not val: continue
        norm = val.strip().rstrip(",").strip()
        norm_lower = norm.lower()

        if (re.search(r'\b' + re.escape(day_str) + r'\b', norm_lower) and
            (month_full in norm_lower or month_abbr in norm_lower)):
            return i

        m = re.search(r'(\d{1,2})/(\d{1,2})/(\d{2,4})', norm)
        if m and int(m.group(1)) == month_num and int(m.group(2)) == day_num:
            return i

    raise ValueError(f"date {query_date} not found in column B")

def get_date_block(col_b, date_row):
    """Return list of row numbers from date_row until next date in col B."""
    rows = [date_row]
    for i, val in enumerate(col_b[date_row:], date_row + 1):
        if val and val.strip():
            break
        rows.append(i)
    return rows

def read_date_block_slots(ws, col_b, date_row):
    """Read the full date block. Returns (row_numbers, slots_list).
    Uses one ws.get() call, no redundant col B reads."""
    block = get_date_block(col_b, date_row)
    all_vals = retry_429(ws.get, f"A{block[0]}:AE{block[-1]}")
    slots = []
    for idx, row_num in enumerate(block):
        rv = all_vals[idx] if idx < len(all_vals) else []
        c_val = rv[2] if len(rv) > 2 else ""
        slots.append({
            "row": row_num,
            "time_label": parse_time_label(c_val),
            "adv_cell": str(c_val).strip() if c_val else "",
        })
    return block, slots

# ═════════════════════════════════════════════════════════════════════
# Cell formatting
# ═════════════════════════════════════════════════════════════════════

def format_adv_cell(pub, prv, time_label):
    """Format Adventure cell value for a time slot.
    Always includes the time label: '9:30 19' or '9:30 0' or '9:30 19\\n\\n*P*\\n4'."""
    if pub == 0 and prv == 0:
        return f"{time_label} 0"
    if prv:
        return f"{time_label} {pub}\n\n*P*\n{prv}"
    return f"{time_label} {pub}"

def format_other_cell(pub, prv):
    """Format non-Adventure cell."""
    if prv:
        return f"{pub}\n\n*P*\n{prv}"
    return str(pub)

# ═════════════════════════════════════════════════════════════════════
# Aggregation
# ═════════════════════════════════════════════════════════════════════

def aggregate_by_time(bookings):
    """Group ZAPI bookings. Adventure times define slots.
    Ferry distributed to closest Adventure slot."""
    adv_slots = OrderedDict()
    for b in bookings:
        aid = b["activityId"]
        t = normalize_time(b["activityTime"])
        if aid in ADVENTURE_IDS:
            s = adv_slots.setdefault(t, {"adv_pub": 0, "adv_prv": 0,
                                          "ferry_adults": 0, "ferry_children": 0})
            s["adv_pub"] += b["totalGuests"]
        elif aid in PRIV_ADVENTURE_IDS:
            s = adv_slots.setdefault(t, {"adv_pub": 0, "adv_prv": 0,
                                          "ferry_adults": 0, "ferry_children": 0})
            s["adv_prv"] += b["totalGuests"]

    adv_slots = OrderedDict(
        sorted(adv_slots.items(), key=lambda x: time_sort_key(x[0])))
    adv_times = list(adv_slots.keys())

    non_time = {
        "disc_am_pub": 0, "disc_am_prv": 0,
        "disc_pm_pub": 0, "disc_pm_prv": 0,
        "ult_pub": 0, "ult_prv": 0,
        "snork_pub": 0, "snork_prv": 0,
    }
    # Per-tour-type ZAPI times (set on first booking of each type)
    non_time_times = {
        "disc_am": None,
        "disc_pm": None,
        "ult": None,
        "snork": None,
    }

    ferry_only = []

    for b in bookings:
        aid = b["activityId"]
        if aid in ALL_ADV_IDS: continue
        if aid == FERRY_ID:
            ftime = normalize_time(b["activityTime"])
            if adv_times:
                closest = min(adv_times, key=lambda at: time_diff_minutes(ftime, at))
                adv_slots[closest]["ferry_adults"] += b["adults"]
                adv_slots[closest]["ferry_children"] += b["children"]
            else:
                ferry_only.append(b)
        elif aid in DISCOVERY_AM_IDS:
            non_time["disc_am_pub"] += b["totalGuests"]
            if non_time_times["disc_am"] is None:
                non_time_times["disc_am"] = normalize_time(b["activityTime"])
        elif aid in PRIV_DISCOVERY_IDS:
            non_time["disc_pm_prv"] += b["totalGuests"]
            if non_time_times["disc_pm"] is None:
                non_time_times["disc_pm"] = normalize_time(b["activityTime"])
        elif aid in DISCOVERY_PM_IDS:
            non_time["disc_pm_pub"] += b["totalGuests"]
            if non_time_times["disc_pm"] is None:
                non_time_times["disc_pm"] = normalize_time(b["activityTime"])
        elif aid in ULTIMATE_IDS:
            non_time["ult_pub"] += b["totalGuests"]
            if non_time_times["ult"] is None:
                non_time_times["ult"] = normalize_time(b["activityTime"])
        elif aid in PRIV_ULTIMATE_IDS:
            non_time["ult_prv"] += b["totalGuests"]
            if non_time_times["ult"] is None:
                non_time_times["ult"] = normalize_time(b["activityTime"])
        elif aid in SNORKEL_YAK_IDS:
            non_time["snork_pub"] += b["totalGuests"]
            if non_time_times["snork"] is None:
                non_time_times["snork"] = normalize_time(b["activityTime"])
        elif aid in PRIV_SNORKEL_YAK_IDS:
            non_time["snork_prv"] += b["totalGuests"]
            if non_time_times["snork"] is None:
                non_time_times["snork"] = normalize_time(b["activityTime"])

    if not adv_slots and ferry_only:
        adv_slots["00:00"] = {"adv_pub": 0, "adv_prv": 0,
                               "ferry_adults": 0, "ferry_children": 0}
        for b in ferry_only:
            adv_slots["00:00"]["ferry_adults"] += b["adults"]
            adv_slots["00:00"]["ferry_children"] += b["children"]

    return adv_slots, non_time, non_time_times

# ═════════════════════════════════════════════════════════════════════
# Slot matching
# ═════════════════════════════════════════════════════════════════════

def match_slots(adv_times, sheet_slots):
    """Match ZAPI Adventure times to sheet rows."""
    adv_set = set(adv_times)

    matched_times = set()
    matched_rows = {}
    for s in sheet_slots:
        if s["time_label"] and s["time_label"] in adv_set:
            matched_rows[s["time_label"]] = (s["row"], s["time_label"])
            matched_times.add(s["time_label"])

    unmatched_sheet = []
    for s in sheet_slots:
        lbl = s["time_label"]
        if lbl not in matched_times or s["row"] != matched_rows.get(lbl, (None,))[0]:
            unmatched_sheet.append((s["row"], s["time_label"]))

    matches = []
    used = 0
    for at in adv_times:
        if at in matched_rows:
            row, label = matched_rows[at]
            matches.append((at, row, label))
        elif used < len(unmatched_sheet):
            row, label = unmatched_sheet[used]
            matches.append((at, row, label))
            used += 1
        else:
            matches.append((at, -1, at))

    return matches

# ═════════════════════════════════════════════════════════════════════
# Display
# ═════════════════════════════════════════════════════════════════════

DISPLAY_COLS = [
    (3, "Adv"), (6, "DiscAM"), (9, "DiscPM"),
    (12, "Ult"), (15, "Snork/Yak"),
    (30, "AdultTIX"), (31, "ChildTIX"),
]
DISPLAY_COL_INDICES = [c for c, _ in DISPLAY_COLS]
COL_LABELS = [label for _, label in DISPLAY_COLS]

# Fixed column widths for consistent output across every run
COL_WIDTHS = [18, 16, 16, 10, 16, 16, 15]

# Separator line width: prefix(17) + sum(COL_WIDTHS) + 2*6 gaps = 17 + 107 + 12 = 136
SEP_WIDTH = 136

def strip_time_prefix(val):
    """Remove leading HH:MM or HH:MM:SS prefix from a cell value.
    '09:30 16 *P* 8' -> '16 *P* 8'
    '10:30 21' -> '21'
    '19' -> '19'"""
    m = re.match(r'\d{1,2}:\d{2}(?::\d{2})?\s+', val)
    if m:
        return val[m.end():]
    return val

def extract_display_vals(row_vals):
    """Extract display columns from a pre-fetched row values list.
    Strips time label prefixes from the Adv column."""
    vals = []
    for i, col_idx in enumerate(DISPLAY_COL_INDICES):
        v = str(row_vals[col_idx - 1]).strip() if col_idx <= len(row_vals) and row_vals[col_idx - 1] else ""
        v = v.replace("\n", " ").strip()
        while "  " in v:
            v = v.replace("  ", " ")
        vals.append(v)
    return vals

def print_separator():
    print("-" * SEP_WIDTH)

def format_data_line(row_label, label, vals):
    """Format: 'BEFORE row 352-353 [9:30/10:30]:  Adv=19/16  ...'"""
    if label == "AFTER":
        prefix = f"AFTER  row {row_label}:  "
    else:
        prefix = f"BEFORE row {row_label}:  "
    parts = []
    for i, v in enumerate(vals):
        parts.append(f"{COL_LABELS[i]}={v}".ljust(COL_WIDTHS[i]))
    return prefix + "  ".join(parts)

def print_header():
    """Print the column header line once."""
    prefix = "                 "  # 17 chars: matches "BEFORE row 999:  "
    padded = [COL_LABELS[i].ljust(COL_WIDTHS[i]) for i in range(len(COL_LABELS))]
    print()
    print(prefix + "  ".join(padded))
    print()

# ═════════════════════════════════════════════════════════════════════
# Push
# ═════════════════════════════════════════════════════════════════════

def push_to_sheet(ws, col_b, date_row, adv_slots, non_time, non_time_times, bookings_exist):
    """Match, display, and write to the sheet.
    Uses cached col_b to avoid redundant column reads.
    Batches row reads into single ws.get() calls."""

    # ── Read current state (1 read) ──
    existing_rows, sheet_slots = read_date_block_slots(ws, col_b, date_row)
    adv_times = list(adv_slots.keys())
    matches = match_slots(adv_times, sheet_slots)

    # ── Insert new rows if needed ──
    new_needed = sum(1 for _, sr, _ in matches if sr == -1)
    if new_needed > 0:
        insert_at = existing_rows[-1] + 1
        log.info("need %d new sub-rows; inserting at row %d", new_needed, insert_at)
        for _ in range(new_needed):
            ws.insert_row([], index=insert_at)
        existing_rows, sheet_slots = read_date_block_slots(ws, col_b, date_row)
        matches = match_slots(adv_times, sheet_slots)
        still_new = sum(1 for _, sr, _ in matches if sr == -1)
        if still_new > 0:
            raise RuntimeError("row insertion failed to create enough sub-rows")

    first_row = existing_rows[0]

    # ── Build update list ──
    updates = []
    written_rows = set()

    if bookings_exist:
        # Time label for date-row non-time-split columns
        date_time = matches[0][0]

        for (zt, sheet_row, _existing_label) in matches:
            sdata = adv_slots.get(zt, {"adv_pub": 0, "adv_prv": 0,
                                        "ferry_adults": 0, "ferry_children": 0})
            adv_val = format_adv_cell(sdata["adv_pub"], sdata["adv_prv"], zt)
            updates.append((sheet_row, 3, adv_val))
            updates.append((sheet_row, 30, f"{zt} {sdata['ferry_adults']}"))
            updates.append((sheet_row, 31, f"{zt} {sdata['ferry_children']}"))
            written_rows.add(sheet_row)

        disc_am_time = non_time_times.get("disc_am") or date_time
        disc_pm_time = non_time_times.get("disc_pm") or date_time
        ult_time     = non_time_times.get("ult") or date_time
        snork_time   = non_time_times.get("snork") or date_time
        updates.append((first_row, 6,  f"{disc_am_time} {format_other_cell(non_time['disc_am_pub'], non_time['disc_am_prv'])}"))
        updates.append((first_row, 9,  f"{disc_pm_time} {format_other_cell(non_time['disc_pm_pub'], non_time['disc_pm_prv'])}"))
        updates.append((first_row, 12, f"{ult_time} {format_other_cell(non_time['ult_pub'], non_time['ult_prv'])}"))
        updates.append((first_row, 15, f"{snork_time} {format_other_cell(non_time['snork_pub'], non_time['snork_prv'])}"))
        written_rows.add(first_row)

    else:
        # Zero bookings: write plain "0" (no time prefix — no ZAPI times exist)
        all_rows = existing_rows[:]
        row0 = all_rows[0]
        updates.append((row0, 3, "0"))
        updates.append((row0, 6, "0"))
        updates.append((row0, 9, "0"))
        updates.append((row0, 12, "0"))
        updates.append((row0, 15, "0"))
        updates.append((row0, 30, "0"))
        updates.append((row0, 31, "0"))
        written_rows.add(row0)
        for sr in all_rows[1:]:
            updates.append((sr, 3, "0"))
            updates.append((sr, 30, "0"))
            updates.append((sr, 31, "0"))
            written_rows.add(sr)

    sorted_rows = sorted(written_rows)

    # ── Read BEFORE data (store, don't print yet) ──
    before_block = retry_429(ws.get, f"A{existing_rows[0]}:AE{existing_rows[-1]}")
    before_vals = {}  # row_num -> vals list
    for row_num in sorted_rows:
        idx = row_num - existing_rows[0]
        rv = before_block[idx] if 0 <= idx < len(before_block) else []
        before_vals[row_num] = extract_display_vals(rv)

    # ── Write (with retry on 429) ──
    cells = [gspread.Cell(r, c, v) for r, c, v in updates]
    try:
        retry_429(ws.update_cells, cells, value_input_option="USER_ENTERED")
    except Exception:
        print()
        print("*** IT BROKE — sheet may be in an inconsistent state ***")
        raise

    # ── Read AFTER data ──
    min_row = min(sorted_rows)
    max_row = max(sorted_rows)
    after_block = retry_429(ws.get, f"A{min_row}:AE{max_row}")
    after_vals = {}
    for row_num in sorted_rows:
        idx = row_num - min_row
        rv = after_block[idx] if 0 <= idx < len(after_block) else []
        after_vals[row_num] = extract_display_vals(rv)

    # ── Collapse into one BEFORE/AFTER pair ──
    # Time slots (from ZAPI or sheet labels for zero-bookings)
    if bookings_exist:
        # Build time list matching sorted_rows order
        row_times = []
        for row_num in sorted_rows:
            for zt, sr, _ in matches:
                if sr == row_num:
                    row_times.append(zt)
                    break
            else:
                row_times.append("?")
    else:
        # Zero bookings: no ZAPI times available
        row_times = [""] * len(sorted_rows)

    # Build collapsed values for time-split and non-time-split columns
    # Indices: 0=Adv, 1=DiscAM, 2=DiscPM, 3=Ult, 4=Snork/Yak, 5=AdultTIX, 6=ChildTIX
    TIME_SPLIT = {0, 5, 6}  # Adv, AdultTIX, ChildTIX

    def collapse(vals_dict):
        """Collapse per-row values into one list of 7 display values.
        Values already carry their time prefixes from the sheet cells."""
        result = []
        for col_i in range(7):
            if col_i in TIME_SPLIT:
                parts = []
                for j, r in enumerate(sorted_rows):
                    v = vals_dict[r][col_i] or "0"
                    parts.append(v)
                result.append("/".join(parts))
            else:
                v = vals_dict[sorted_rows[0]][col_i] or ""
                result.append(v)
        return result

    before_collapsed = collapse(before_vals)
    after_collapsed = collapse(after_vals)

    # Row label
    first_r = sorted_rows[0]
    last_r = sorted_rows[-1]
    times_str = "/".join(t for t in row_times if t)
    if len(sorted_rows) == 1:
        if times_str:
            row_label = f"{first_r} [{times_str}]"
        else:
            row_label = str(first_r)
    else:
        if times_str:
            row_label = f"{first_r}-{last_r} [{times_str}]"
        else:
            row_label = f"{first_r}-{last_r}"

    # ── Print ──
    print_header()
    print(format_data_line(row_label, "BEFORE", before_collapsed))
    print_separator()
    print(format_data_line(row_label, "AFTER", after_collapsed))

# ═════════════════════════════════════════════════════════════════════
# CLI
# ═════════════════════════════════════════════════════════════════════

def parse_date_arg(arg):
    arg = arg.strip().lower()
    if arg == "today":
        return date.today()
    if arg == "tomorrow":
        return date.today() + timedelta(days=1)
    for fmt in ("%m/%d/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(arg, fmt).date()
        except ValueError:
            continue
    raise argparse.ArgumentTypeError(
        f"invalid date '{arg}': expected 'today', 'tomorrow', or M/D/YYYY")

def main():
    parser = argparse.ArgumentParser(description="Pull ZAPI and push by time slot")
    parser.add_argument("-d", "--date", type=parse_date_arg, default=date.today(),
                        help="Date: 'today', 'tomorrow', or M/D/YYYY")
    args = parser.parse_args()
    query_date = args.date

    # ── 1. Pull ZAPI ──
    log.info("=== Pulling ZAPI for %s ===", query_date)
    try:
        bookings = fetch_manifest(query_date)
    except Exception as e:
        log.error("ZAPI pull failed: %s", e)
        sys.exit(1)
    log.info("fetched %d booking(s)", len(bookings))

    # ── 2. Aggregate ──
    adv_slots, non_time, non_time_times = aggregate_by_time(bookings)
    adv_times = list(adv_slots.keys())
    log.info("adventure time slots: %s", adv_times if adv_times else "(none)")
    for t, s in adv_slots.items():
        log.info("  %s: adv_pub=%d adv_prv=%d ferry_ad=%d ferry_ch=%d",
                 t, s["adv_pub"], s["adv_prv"], s["ferry_adults"], s["ferry_children"])
    log.info("non-time: disc_am=%d/%d disc_pm=%d/%d ult=%d/%d snork=%d/%d",
             non_time["disc_am_pub"], non_time["disc_am_prv"],
             non_time["disc_pm_pub"], non_time["disc_pm_prv"],
             non_time["ult_pub"], non_time["ult_prv"],
             non_time["snork_pub"], non_time["snork_prv"])

    # ── 3. Auth ──
    if not SA_KEY_PATH or not os.path.isfile(SA_KEY_PATH):
        log.error("SA key not found: %s", SA_KEY_PATH)
        sys.exit(1)
    try:
        gc = gspread.service_account(filename=SA_KEY_PATH)
        sh = gc.open_by_key(SPREADSHEET_ID)
        ws = sh.worksheet(SHEET_NAME)
    except Exception as e:
        log.error("sheets auth/open failed: %s", e)
        sys.exit(1)
    log.info("opened sheet '%s'", ws.title)

    # ── 4. Read column B once (cached for all downstream use) ──
    try:
        col_b = retry_429(ws.col_values, DATE_COL)
    except Exception as e:
        log.error("failed to read column B: %s", e)
        sys.exit(1)

    # ── 5. Find date row ──
    try:
        date_row = find_date_row(col_b, query_date)
    except ValueError as e:
        log.error(e)
        sys.exit(1)
    log.info("date row = %d", date_row)

    # ── 6. Push ──
    log.info("=== Pushing ===")
    try:
        push_to_sheet(ws, col_b, date_row, adv_slots, non_time, non_time_times, len(bookings) > 0)
    except Exception as e:
        log.error("push failed: %s", e)
        raise

    log.info("=== Done ===")

if __name__ == "__main__":
    main()
