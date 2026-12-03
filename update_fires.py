#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""NASA FIRMS collector for Fars with daily 30-day archive.

Modes:
  daily    : refresh the latest 10 Iran-local calendar days
  backfill : fetch the full 30 Iran-local calendar days

For each VIIRS family, the collector selects NRT or SP according to NASA's
/data_availability endpoint. Requests are split into at most five UTC days.
"""

import argparse
import csv
import io
import json
import math
import os
import re
import sys
import time
import tempfile
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

BASE_DIR = Path(__file__).resolve().parent
BOUNDARY_FILE = BASE_DIR / "fars.json"
OUTPUT_FILE = BASE_DIR / "fires.json"
ARCHIVE_DIR = BASE_DIR / "data" / "archive"
MAP_KEY = os.environ.get("FIRMS_MAP_KEY", "").strip()
API_BASE = "https://firms.modaps.eosdis.nasa.gov/api"
AREA_API = f"{API_BASE}/area/csv"
AVAILABILITY_API = f"{API_BASE}/data_availability/csv"
TZ_NAME = "Asia/Tehran"
TZ = ZoneInfo(TZ_NAME)
LOOKBACK_DAYS = 10
ARCHIVE_DAYS = 30
MAX_DAYS_PER_REQUEST = 5
TIMEOUT = 90
RETRIES = 3
RETRY_DELAY = 3
FAMILIES = {
    "VIIRS_NOAA20": ("VIIRS_NOAA20_NRT", "VIIRS_NOAA20_SP"),
    "VIIRS_NOAA21": ("VIIRS_NOAA21_NRT", "VIIRS_NOAA21_SP"),
    "VIIRS_SNPP": ("VIIRS_SNPP_NRT", "VIIRS_SNPP_SP"),
}
REQUIRED_COLUMNS = {"latitude", "longitude", "acq_date", "acq_time"}


def utc_now():
    return datetime.now(timezone.utc)


def local_now():
    return utc_now().astimezone(TZ)


def iso_utc(value=None):
    value = value or utc_now()
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def iso_local(value=None):
    value = value or local_now()
    return value.astimezone(TZ).isoformat(timespec="seconds")


def fnum(value):
    try:
        x = float(str(value).strip())
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def norm_header(value):
    return str(value or "").strip().lstrip("\ufeff").lower()


def parse_acq(acq_date, acq_time):
    ds, ts = str(acq_date or "").strip(), str(acq_time or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", ds) or not re.fullmatch(r"\d{1,4}", ts):
        raise ValueError("Invalid acquisition date/time")
    ts = ts.zfill(4)
    hh, mm = int(ts[:2]), int(ts[2:])
    if hh > 23 or mm > 59:
        raise ValueError("Invalid acquisition time")
    return datetime.combine(date.fromisoformat(ds), dtime(hh, mm), tzinfo=timezone.utc)


def fire_key(f):
    return (str(f.get("satellite", "")).upper(), str(f.get("acq_datetime_utc", "")),
            f'{float(f["lat"]):.6f}', f'{float(f["lng"]):.6f}',
            f'{float(f.get("brightness", 0.0)):.2f}')


def dedupe(fires):
    found, result = set(), []
    for fire in fires:
        key = fire_key(fire)
        if key not in found:
            found.add(key)
            result.append(fire)
    result.sort(key=lambda f: (f.get("acq_datetime_utc", ""), f.get("satellite", ""), f.get("lat", 0), f.get("lng", 0)))
    return result


def load_geometry():
    if not BOUNDARY_FILE.is_file():
        raise RuntimeError(f"Missing boundary file: {BOUNDARY_FILE.name}")
    with BOUNDARY_FILE.open(encoding="utf-8") as fp:
        geo = json.load(fp)
    geoms = []

    def collect(obj):
        if not isinstance(obj, dict):
            return
        typ = obj.get("type")
        if typ == "FeatureCollection":
            for feat in obj.get("features", []):
                collect(feat)
        elif typ == "Feature":
            collect(obj.get("geometry"))
        elif typ == "GeometryCollection":
            for g in obj.get("geometries", []):
                collect(g)
        elif typ in ("Polygon", "MultiPolygon"):
            geoms.append(obj)

    collect(geo)
    polygons, xs, ys = [], [], []
    for geom in geoms:
        poly_list = [geom.get("coordinates", [])] if geom["type"] == "Polygon" else geom.get("coordinates", [])
        for poly in poly_list:
            rings = []
            for ring in poly:
                clean = []
                for coord in ring:
                    if not isinstance(coord, (list, tuple)) or len(coord) < 2:
                        continue
                    x, y = fnum(coord[0]), fnum(coord[1])
                    if x is not None and y is not None and -180 <= x <= 180 and -90 <= y <= 90:
                        clean.append((x, y))
                if len(clean) >= 4:
                    rings.append(clean)
            if rings:
                polygons.append(rings)
                xs.extend(x for x, _ in rings[0])
                ys.extend(y for _, y in rings[0])
    if not polygons:
        raise RuntimeError("No valid Polygon/MultiPolygon found in fars.json")
    west, east = math.floor(min(xs) * 10000) / 10000, math.ceil(max(xs) * 10000) / 10000
    south, north = math.floor(min(ys) * 10000) / 10000, math.ceil(max(ys) * 10000) / 10000
    bbox = f"{west:.4f},{south:.4f},{east:.4f},{north:.4f}"
    print(f"[FARS] Loaded {len(polygons)} polygon(s); BBOX={bbox}")
    return polygons, bbox


def on_segment(x, y, a, b, eps=1e-10):
    x1, y1 = a; x2, y2 = b
    cross = (y-y1)*(x2-x1) - (x-x1)*(y2-y1)
    if abs(cross) > eps:
        return False
    dot = (x-x1)*(x2-x1) + (y-y1)*(y2-y1)
    length2 = (x2-x1)**2 + (y2-y1)**2
    return dot >= -eps and dot-length2 <= eps


def in_ring(x, y, ring):
    inside = False
    if len(ring) < 4:
        return False
    for i, a in enumerate(ring):
        b = ring[(i+1) % len(ring)]
        if on_segment(x, y, a, b):
            return True
        x1, y1 = a; x2, y2 = b
        if (y1 > y) != (y2 > y):
            cross_x = x1 + (y-y1)*(x2-x1)/(y2-y1)
            if x < cross_x:
                inside = not inside
    return inside


def in_fars(lon, lat, polygons):
    for poly in polygons:
        if poly and in_ring(lon, lat, poly[0]) and not any(in_ring(lon, lat, hole) for hole in poly[1:]):
            return True
    return False


def local_window(mode):
    end = local_now().date()
    days = ARCHIVE_DAYS if mode == "backfill" else LOOKBACK_DAYS
    start = end - timedelta(days=days-1)
    # Iran is UTC+03:30: a local date can overlap two UTC dates.
    return start, end, start - timedelta(days=1), end


def read_csv(text, label):
    if not text or not text.strip() or text.lstrip().startswith("<"):
        raise RuntimeError(f"Empty/HTML response from {label}")
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise RuntimeError(f"Missing CSV header from {label}")
    columns = {norm_header(h) for h in reader.fieldnames if h}
    if not REQUIRED_COLUMNS.issubset(columns):
        raise RuntimeError(f"Missing required columns from {label}: {sorted(REQUIRED_COLUMNS-columns)}")
    return [{norm_header(k): v for k, v in row.items() if k is not None} for row in reader if row]


def get_csv(session, url, label):
    last = None
    for attempt in range(1, RETRIES+1):
        try:
            response = session.get(url, timeout=TIMEOUT)
            response.raise_for_status()
            return response.text
        except requests.RequestException as exc:
            last = exc
            if attempt < RETRIES:
                time.sleep(RETRY_DELAY * attempt)
    raise RuntimeError(f"FIRMS request failed ({label}): {last}") from last


def get_availability(session):
    url = f"{AVAILABILITY_API}/{MAP_KEY}/ALL"
    response = get_csv(session, url, "data_availability")
    reader = csv.DictReader(io.StringIO(response))
    if not reader.fieldnames:
        raise RuntimeError("FIRMS data_availability returned no CSV header")
    result = {}
    for row in reader:
        row = {norm_header(k): v for k, v in row.items() if k is not None}
        data_id = str(row.get("data_id", "")).strip()
        try:
            minimum = date.fromisoformat(str(row.get("min_date", ""))[:10])
            maximum = date.fromisoformat(str(row.get("max_date", ""))[:10])
        except ValueError:
            continue
        if data_id:
            result[data_id] = (minimum, maximum)
    if not result:
        raise RuntimeError("Could not parse FIRMS data_availability response")
    print(f"[FIRMS] Availability metadata loaded for {len(result)} products")
    return result


def plan_product_windows(start_utc, end_utc, nrt, sp):
    """Return contiguous <=5-day requests, preferring NRT then SP per date."""
    daily = []
    day = start_utc
    while day <= end_utc:
        product = None
        if nrt in availability_range and availability_range[nrt][0] <= day <= availability_range[nrt][1]:
            product = nrt
        elif sp in availability_range and availability_range[sp][0] <= day <= availability_range[sp][1]:
            product = sp
        daily.append((day, product))
        day += timedelta(days=1)
    windows, i = [], 0
    while i < len(daily):
        day, product = daily[i]
        if product is None:
            i += 1
            continue
        j = i + 1
        while j < len(daily) and daily[j][1] == product and (daily[j][0]-day).days < MAX_DAYS_PER_REQUEST:
            j += 1
        windows.append((product, day, (daily[j-1][0]-day).days+1))
        i = j
    return windows, sum(1 for _, p in daily if p is not None), sum(1 for _, p in daily if p is None)


def normalize_row(row, product, polygons, local_start, local_end):
    lat, lon = fnum(row.get("latitude")), fnum(row.get("longitude"))
    if lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None, "invalid_coordinates"
    try:
        acquired = parse_acq(row.get("acq_date"), row.get("acq_time"))
    except (TypeError, ValueError):
        return None, "invalid_datetime"
    local = acquired.astimezone(TZ)
    local_day = local.date()
    if not local_start <= local_day <= local_end:
        return None, "outside_local_window"
    if not in_fars(lon, lat, polygons):
        return None, "outside_fars"
    brightness = None
    for field in ("bright_ti4", "bright_ti5", "brightness"):
        if row.get(field) not in (None, ""):
            brightness = fnum(row[field])
            if brightness is not None:
                break
    satellite = product.replace("VIIRS_", "").replace("_NRT", "").replace("_SP", "")
    fire = {
        "lat": round(lat, 6), "lng": round(lon, 6),
        "brightness": round(brightness if brightness is not None else 0.0, 2),
        "confidence": str(row.get("confidence") or "unknown").strip(),
        "acq_date": acquired.strftime("%Y-%m-%d"),
        "acq_time": acquired.strftime("%H%M"),
        "acq_datetime_utc": iso_utc(acquired),
        "local_date": local_day.isoformat(),
        "acq_datetime_local": iso_local(local),
        "satellite": satellite, "source": product,
        "processing": "NRT" if product.endswith("_NRT") else "SP",
    }
    for src, dst in (("frp", "frp"), ("daynight", "daynight"), ("scan", "scan"), ("track", "track"), ("instrument", "instrument"), ("version", "version")):
        value = row.get(src)
        if value not in (None, ""):
            number = fnum(value)
            fire[dst] = number if number is not None else str(value).strip()
    return fire, "inside_fars"


def collect(polygons, bbox, start_utc, end_utc, local_start, local_end):
    global availability_range
    combined, status = [], {}
    with requests.Session() as session:
        session.headers.update({"User-Agent": "Fars-Fire-Monitor/2.0"})
        availability_range = get_availability(session)
        for family, (nrt, sp) in FAMILIES.items():
            windows, covered_days, unavailable_days = plan_product_windows(start_utc, end_utc, nrt, sp)
            counts = {"success": True, "requests": 0, "available_days": covered_days, "unavailable_days": unavailable_days,
                      "raw": 0, "valid": 0, "inside_fars": 0, "outside_fars": 0,
                      "outside_local_window": 0, "invalid_coordinates": 0, "invalid_datetime": 0,
                      "duplicates_removed": 0, "products": {}}
            family_fires = []
            for product, start, span in windows:
                end = start + timedelta(days=span-1)
                url = f"{AREA_API}/{MAP_KEY}/{product}/{bbox}/{span}/{start.isoformat()}"
                rows = read_csv(get_csv(session, url, f"{product} {start}..{end}"), product)
                counts["requests"] += 1
                prod = counts["products"].setdefault(product, {"requests": 0, "raw": 0})
                prod["requests"] += 1; prod["raw"] += len(rows)
                counts["raw"] += len(rows)
                for row in rows:
                    fire, reason = normalize_row(row, product, polygons, local_start, local_end)
                    if reason in ("invalid_coordinates", "invalid_datetime"):
                        counts[reason] += 1
                    elif reason == "inside_fars":
                        counts["valid"] += 1; counts["inside_fars"] += 1; family_fires.append(fire)
                    elif reason == "outside_fars":
                        counts["valid"] += 1; counts["outside_fars"] += 1
                    elif reason == "outside_local_window":
                        counts["valid"] += 1; counts["outside_local_window"] += 1
                print(f"[FIRMS] {product} {start}..{end}: {len(rows)} rows")
            before = len(family_fires)
            family_fires = dedupe(family_fires)
            counts["duplicates_removed"] = before - len(family_fires)
            combined.extend(family_fires)
            status[nrt] = counts
            print(f"[FIRMS] {family}: requests={counts['requests']}, in-Fars={counts['inside_fars']}, unavailable UTC days={unavailable_days}")
    before = len(combined)
    combined = dedupe(combined)
    return combined, status, before-len(combined)


def validate_fire(fire):
    if not isinstance(fire, dict):
        raise RuntimeError("Invalid fire record")
    required = ("lat", "lng", "brightness", "confidence", "acq_date", "acq_time", "acq_datetime_utc", "local_date", "satellite", "source")
    for key in required:
        if key not in fire:
            raise RuntimeError(f"Missing fire field: {key}")
    lat, lon, bright = fnum(fire["lat"]), fnum(fire["lng"]), fnum(fire["brightness"])
    if lat is None or lon is None or bright is None or not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise RuntimeError("Invalid fire numeric values")
    acquired = parse_acq(fire["acq_date"], fire["acq_time"])
    if iso_utc(acquired) != fire["acq_datetime_utc"]:
        raise RuntimeError("UTC timestamp mismatch")
    if acquired.astimezone(TZ).date().isoformat() != fire["local_date"]:
        raise RuntimeError("Iran-local date mismatch")


def read_archive(path):
    if not path.exists():
        return []
    with path.open(encoding="utf-8") as fp:
        payload = json.load(fp)
    fires = payload if isinstance(payload, list) else payload.get("fires") if isinstance(payload, dict) else None
    if not isinstance(fires, list):
        raise RuntimeError(f"Invalid archive structure: {path}")
    for fire in fires:
        validate_fire(fire)
        if fire["local_date"] != path.stem:
            raise RuntimeError(f"Archive date mismatch: {path}")
    return fires


def build_archive(new_fires, collect_start, end_day, retention_start):
    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    old_by_day = {}
    for path in ARCHIVE_DIR.glob("????-??-??.json"):
        try:
            d = date.fromisoformat(path.stem)
        except ValueError:
            continue
        if retention_start <= d <= end_day:
            old_by_day[path.stem] = read_archive(path)
    new_by_day = {}
    for fire in new_fires:
        new_by_day.setdefault(fire["local_date"], []).append(fire)
    updates = {}
    day = collect_start
    while day <= end_day:
        key = day.isoformat()
        merged = dedupe(old_by_day.get(key, []) + new_by_day.get(key, []))
        updates[ARCHIVE_DIR / f"{key}.json"] = {
            "date": key, "timezone": TZ_NAME, "updated_at_utc": iso_utc(),
            "total_count": len(merged), "fires": merged,
        }
        day += timedelta(days=1)
    # Preserve the older portion of the retained 30-day archive on daily runs.
    for key, old in old_by_day.items():
        d = date.fromisoformat(key)
        if d < collect_start:
            kept = dedupe(old)
            updates[ARCHIVE_DIR / f"{key}.json"] = {
                "date": key, "timezone": TZ_NAME, "updated_at_utc": iso_utc(),
                "total_count": len(kept), "fires": kept,
            }
    current = []
    first_current = end_day - timedelta(days=LOOKBACK_DAYS-1)
    for day in (first_current + timedelta(days=i) for i in range(LOOKBACK_DAYS)):
        payload = updates.get(ARCHIVE_DIR / f"{day.isoformat()}.json")
        if payload:
            current.extend(payload["fires"])
    current = dedupe(current)
    deletes = []
    for path in ARCHIVE_DIR.glob("????-??-??.json"):
        try:
            d = date.fromisoformat(path.stem)
        except ValueError:
            continue
        if d < retention_start or d > end_day:
            deletes.append(path)
    return updates, current, deletes


def write_temp(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.stem}_", suffix=".tmp", delete=False)
    temp = Path(handle.name)
    try:
        with handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n"); handle.flush(); os.fsync(handle.fileno())
        with temp.open(encoding="utf-8") as fp:
            json.load(fp)
        return temp
    except Exception:
        temp.unlink(missing_ok=True)
        raise


def commit_transaction(payloads, delete_paths):
    temps, backups, deleted, replaced = {}, {}, {}, []
    try:
        for path, payload in payloads.items():
            temps[path] = write_temp(path, payload)
        for path in payloads:
            backups[path] = path.read_bytes() if path.exists() else None
        for path in payloads:
            os.replace(temps[path], path); replaced.append(path)
        for path in delete_paths:
            if path.exists():
                deleted[path] = path.read_bytes(); path.unlink()
        print(f"[FARS] Transaction committed: {len(replaced)} files; deleted {len(deleted)} expired files")
    except Exception:
        print("[FARS] Transaction failed; attempting rollback", file=sys.stderr)
        for path in reversed(replaced):
            previous = backups[path]
            try:
                if previous is None:
                    path.unlink(missing_ok=True)
                else:
                    rollback_temp = path.with_name(path.name + ".rollback.tmp")
                    rollback_temp.write_bytes(previous); os.replace(rollback_temp, path)
            except OSError as exc:
                print(f"[FARS] Rollback warning for {path}: {exc}", file=sys.stderr)
        for path, content in deleted.items():
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                restore_temp = path.with_name(path.name + ".restore.tmp")
                restore_temp.write_bytes(content); os.replace(restore_temp, path)
            except OSError as exc:
                print(f"[FARS] Restore warning for {path}: {exc}", file=sys.stderr)
        raise
    finally:
        for temp in temps.values():
            temp.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("daily", "backfill"), default="daily")
    args = parser.parse_args()
    if not MAP_KEY:
        raise RuntimeError("FIRMS_MAP_KEY secret is missing")
    started = utc_now()
    local_start, end_day, utc_start, utc_end = local_window(args.mode)
    retention_start = end_day - timedelta(days=ARCHIVE_DAYS-1)
    # Daily mode only fetches the latest 10 days; backfill fetches all 30.
    collect_start = local_start
    print(f"[FARS] Mode={args.mode}; timezone={TZ_NAME}")
    print(f"[FARS] Collection local dates: {collect_start}..{end_day}")
    print(f"[FARS] UTC request dates: {utc_start}..{utc_end}")
    polygons, bbox = load_geometry()
    fires, source_status, duplicates = collect(polygons, bbox, utc_start, utc_end, collect_start, end_day)
    updates, current_fires, deletes = build_archive(fires, collect_start, end_day, retention_start)
    payload = {
        "updated_at_utc": iso_utc(), "updated_at_local": iso_local(), "timezone": TZ_NAME,
        "window_start_local": (end_day-timedelta(days=LOOKBACK_DAYS-1)).isoformat(),
        "window_end_local": end_day.isoformat(), "archive_days": ARCHIVE_DAYS,
        "archive_backfill_completed": args.mode == "backfill" or all((ARCHIVE_DIR / f"{(end_day-timedelta(days=i)).isoformat()}.json").exists() for i in range(ARCHIVE_DAYS)),
        "collection_mode": args.mode, "total_count": len(current_fires),
        "source_status": source_status, "duplicates_removed_total": duplicates, "fires": current_fires,
    }
    if payload["total_count"] != len(payload["fires"]):
        raise RuntimeError("fires.json count validation failed")
    for path, archive_payload in updates.items():
        if archive_payload["total_count"] != len(archive_payload["fires"]):
            raise RuntimeError(f"Archive count mismatch: {path}")
        for fire in archive_payload["fires"]:
            validate_fire(fire)
            if fire["local_date"] != archive_payload["date"]:
                raise RuntimeError(f"Archive date mismatch: {path}")
    files = dict(updates); files[OUTPUT_FILE] = payload
    commit_transaction(files, deletes)
    print(f"[FARS] Current 10-day records: {len(current_fires)}")
    print(f"[FARS] Archive daily files in update: {len(updates)}")
    print(f"[FARS] Archive retention: {ARCHIVE_DAYS} days")
    print(f"[FARS] Completed in {(utc_now()-started).total_seconds():.1f}s")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"[FARS ERROR] {exc}", file=sys.stderr)
        sys.exit(1)
