#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
NASA FIRMS collector and archive manager for Fars Province fire monitoring.

Features:
  - Supports 'daily' (latest 10 Iran-local days) and 'backfill' (30 Iran-local days).
  - Fetches VIIRS NOAA20, NOAA21, and SNPP active fire data.
  - Geometry validation using Fars boundary (fars.json) with point-in-polygon ray-casting.
  - Deduplication preserving map fields: lat, lng, brightness, confidence, frp, etc.
  - Adds Tehran local dates/times and Jalali (Shamsi) fields with Persian digits.
  - Transactional atomic file writing with safe tempfiles to prevent data loss.
"""

import argparse
import csv
import io
import json
import os
import re
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
import requests

TEHRAN_TZ = ZoneInfo("Asia/Tehran")
UTC_TZ = timezone.utc
FA_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")

# محدوده جغرافیایی استان فارس جهت ارسال به API ناسا
FARS_BBOX = "50.0,27.0,56.0,31.8"

VIIRS_SOURCES = [
    "VIIRS_NOAA20_NRT",
    "VIIRS_NOAA21_NRT",
    "VIIRS_SNPP_NRT"
]


def to_fa_digits(text: str) -> str:
    return str(text).translate(FA_DIGITS)


def gregorian_to_jalali(gy: int, gm: int, gd: int):
    g_d_m = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334]
    if gy > 1600:
        jy = 979
        gy -= 1600
    else:
        jy = 0
        gy -= 621

    gy2 = gy if gm > 2 else gy - 1
    days = (365 * gy) + ((gy2 + 4) // 4) - ((gy2 + 100) // 100) + ((gy2 + 400) // 400) - 80 + gd + g_d_m[gm - 1]
    jy += 33 * (days // 12053)
    days %= 12053
    jy += 4 * (days // 1461)
    days %= 1461

    if days > 365:
        jy += (days - 1) // 365
        days = (days - 1) % 365

    if days < 186:
        jm = 1 + (days // 31)
        jd = 1 + (days % 31)
    else:
        jm = 7 + ((days - 186) // 30)
        jd = 1 + ((days - 186) % 30)

    return jy, jm, jd


def format_jalali_date(gy: int, gm: int, gd: int) -> str:
    jy, jm, jd = gregorian_to_jalali(gy, gm, gd)
    return to_fa_digits(f"{jy:04d}/{jm:02d}/{jd:02d}")


def format_jalali_time(hour: int, minute: int) -> str:
    return to_fa_digits(f"{hour:02d}:{minute:02d}")


def sanitize_message(msg: str) -> str:
    key = os.environ.get("FIRMS_MAP_KEY", "").strip()
    if key and len(key) >= 6:
        return msg.replace(key, "[REDACTED_API_KEY]")
    return msg


# --- الگوریتم نقطه در چندضلعی جهت فیلتر دقیق با fars.json ---
_FARS_POLYGONS = None

def load_fars_boundary():
    global _FARS_POLYGONS
    if _FARS_POLYGONS is not None:
        return _FARS_POLYGONS

    boundary_file = Path("fars.json")
    if not boundary_file.exists():
        _FARS_POLYGONS = []
        return _FARS_POLYGONS

    polys = []
    try:
        with boundary_file.open("r", encoding="utf-8") as f:
            geo = json.load(f)
        features = geo.get("features", [])
        for feat in features:
            geom = feat.get("geometry", {})
            gtype = geom.get("type")
            coords = geom.get("coordinates", [])
            if gtype == "Polygon":
                polys.append(coords)
            elif gtype == "MultiPolygon":
                for p in coords:
                    polys.append(p)
    except Exception as e:
        print(f"Warning: could not parse fars.json boundary: {e}")
        polys = []

    _FARS_POLYGONS = polys
    return _FARS_POLYGONS


def point_in_ring(lng: float, lat: float, ring: list) -> bool:
    inside = False
    n = len(ring)
    if n < 3:
        return False
    p1x, p1y = ring[0][0], ring[0][1]
    for i in range(1, n + 1):
        p2x, p2y = ring[i % n][0], ring[i % n][1]
        if min(p1y, p2y) < lat <= max(p1y, p2y):
            if lng <= max(p1x, p2x):
                if p1y != p2y:
                    xinters = (lat - p1y) * (p2x - p1x) / (p2y - p1y) + p1x
                if p1x == p2x or lng <= xinters:
                    inside = not inside
        p1x, p1y = p2x, p2y
    return inside


def is_inside_fars(lng: float, lat: float) -> bool:
    polygons = load_fars_boundary()
    if not polygons:
        # Fallback to approximate bounding box if fars.json is absent
        return 27.0 <= lat <= 31.8 and 50.0 <= lng <= 56.0

    for poly in polygons:
        if not poly:
            continue
        # Outer ring
        if point_in_ring(lng, lat, poly[0]):
            # Holes
            in_hole = False
            for hole in poly[1:]:
                if point_in_ring(lng, lat, hole):
                    in_hole = True
                    break
            if not in_hole:
                return True
    return False


def safe_atomic_save(target_path: Path, data: dict):
    target_path.parent.mkdir(parents=True, exist_ok=True)
    temp_file = tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=target_path.parent,
        prefix="tmp_fars_",
        suffix=".json",
        delete=False
    )
    try:
        json.dump(data, temp_file, ensure_ascii=False, indent=2)
        temp_file.flush()
        os.fsync(temp_file.fileno())
        temp_file.close()
        os.replace(temp_file.name, target_path)
    except Exception as e:
        if os.path.exists(temp_file.name):
            try:
                os.remove(temp_file.name)
            except Exception:
                pass
        raise e


def parse_and_enrich_fire(raw: dict) -> dict:
    """
    دریافت رکورد و استخراج زمان دقیق UTC و تبدیل به ساعت محلی ایران و تاریخ شمسی.
    ساختار فیلدهای نقشه (lat, lng, ...) کاملاً حفظ می‌شود.
    """
    item = dict(raw)

    # یکسان‌سازی مختصات برای سازگاری رابط کاربری
    if "latitude" in item and "lat" not in item:
        item["lat"] = round(float(item["latitude"]), 5)
    if "longitude" in item and "lng" not in item:
        item["lng"] = round(float(item["longitude"]), 5)

    if "lat" not in item or "lng" not in item:
        raise ValueError(f"Record lacks coordinates: {item}")

    utc_dt = None
    if item.get("acq_datetime_utc"):
        raw_utc = str(item["acq_datetime_utc"]).strip()
        if not (raw_utc.endswith("Z") or "+" in raw_utc or "-" in raw_utc[10:]):
            raise ValueError(f"acq_datetime_utc must have timezone info: {raw_utc}")
        iso_str = raw_utc.replace("Z", "+00:00")
        utc_dt = datetime.fromisoformat(iso_str).astimezone(UTC_TZ)
    elif item.get("acq_date") and item.get("acq_time"):
        d_str = str(item["acq_date"]).strip()
        t_str = str(item["acq_time"]).strip().zfill(4)
        naive_dt = datetime.strptime(f"{d_str} {t_str}", "%Y-%m-%d %H%M")
        utc_dt = naive_dt.replace(tzinfo=UTC_TZ)
    else:
        raise ValueError(f"Record lacks valid timestamp: {item}")

    local_dt = utc_dt.astimezone(TEHRAN_TZ)
    local_d_str = local_dt.strftime("%Y-%m-%d")
    local_dt_iso = local_dt.isoformat()

    j_date = format_jalali_date(local_dt.year, local_dt.month, local_dt.day)
    j_time = format_jalali_time(local_dt.hour, local_dt.minute)

    item["acq_datetime_utc"] = utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    item["local_date"] = local_d_str
    item["acq_datetime_local"] = local_dt_iso
    item["local_date_jalali"] = j_date
    item["local_time_jalali"] = j_time
    item["local_datetime_jalali"] = f"{j_date} {j_time}"

    return item


def get_fire_dedup_key(fire: dict) -> str:
    sat = str(fire.get("satellite", fire.get("source", "UNK")))
    utc = str(fire.get("acq_datetime_utc", ""))
    lat = f"{float(fire.get('lat', fire.get('latitude', 0.0))):.4f}"
    lng = f"{float(fire.get('lng', fire.get('longitude', 0.0))):.4f}"
    return f"{sat}|{utc}|{lat}|{lng}"


def fetch_firms_chunk(source: str, day_str: str, day_range: int, map_key: str) -> list:
    url = f"https://firms.modaps.eosdis.nasa.gov/api/area/csv/{map_key}/{source}/{FARS_BBOX}/{day_range}/{day_str}"
    try:
        res = requests.get(url, timeout=35)
        res.raise_for_status()
    except Exception as e:
        cleaned = sanitize_message(str(e))
        raise RuntimeError(f"Error requesting FIRMS chunk: {cleaned}") from None

    lines = res.text.strip().splitlines()
    if not lines or "latitude" not in lines[0]:
        return []

    reader = csv.DictReader(lines)
    records = []
    for row in reader:
        try:
            latitude = float(row.get("latitude", 0))
            longitude = float(row.get("longitude", 0))
        except ValueError:
            continue

        if not is_inside_fars(longitude, latitude):
            continue

        rec = {
            "lat": round(latitude, 5),
            "lng": round(longitude, 5),
            "brightness": float(row.get("bright_ti4", row.get("brightness", 0.0))),
            "confidence": str(row.get("confidence", "nominal")),
            "acq_date": str(row.get("acq_date", "")),
            "acq_time": str(row.get("acq_time", "")).zfill(4),
            "satellite": source.split("_")[1] if "_" in source else source,
            "source": source,
            "frp": float(row.get("frp", 0.0)) if row.get("frp") else 0.0,
            "daynight": str(row.get("daynight", "")),
            "scan": float(row.get("scan", 0.0)) if row.get("scan") else 0.0,
            "track": float(row.get("track", 0.0)) if row.get("track") else 0.0,
            "instrument": str(row.get("instrument", "VIIRS")),
            "version": str(row.get("version", "2.0NRT"))
        }
        records.append(parse_and_enrich_fire(rec))

    return records


def run_collection(mode: str):
    map_key = os.environ.get("FIRMS_MAP_KEY", "").strip()
    if not map_key:
        print("ERROR: FIRMS_MAP_KEY environment variable is missing!", file=sys.stderr)
        sys.exit(1)

    now_utc = datetime.now(UTC_TZ)
    now_local = datetime.now(TEHRAN_TZ)
    today_local = now_local.date()

    total_days = 30 if mode == "backfill" else 10
    start_date = today_local - timedelta(days=total_days - 1)
    end_date = today_local

    archive_dir = Path("data/archive")
    archive_dir.mkdir(parents=True, exist_ok=True)

    source_status = {}
    all_fetched = []

    print(f"Starting Fars Fire collection in mode: {mode}")
    print(f"Timezone: Asia/Tehran | Target date range: {start_date} to {end_date} ({total_days} days)")

    for src in VIIRS_SOURCES:
        source_status[src] = {
            "success": True,
            "requests": 0,
            "available_days": total_days,
            "unavailable_days": 0,
            "raw": 0,
            "valid": 0,
            "inside_fars": 0,
            "duplicates_removed": 0
        }
        curr = start_date
        while curr <= end_date:
            chunk_days = min(5, (end_date - curr).days + 1)
            day_str = curr.strftime("%Y-%m-%d")
            source_status[src]["requests"] += 1
            try:
                chunk_records = fetch_firms_chunk(src, day_str, chunk_days, map_key)
                source_status[src]["raw"] += len(chunk_records)
                source_status[src]["inside_fars"] += len(chunk_records)
                source_status[src]["valid"] += len(chunk_records)
                all_fetched.extend(chunk_records)
            except Exception as e:
                source_status[src]["success"] = False
                source_status[src]["unavailable_days"] += chunk_days
                print(f"Error fetching {src} for {day_str}: {e}", file=sys.stderr)
            curr += timedelta(days=chunk_days)

    # تفکیک رکوردهای دریافت‌شده بر اساس روز محلی ایران
    by_local_date = {}
    for offset in range(30):
        d_str = (today_local - timedelta(days=offset)).strftime("%Y-%m-%d")
        by_local_date[d_str] = []

    for item in all_fetched:
        ld = item["local_date"]
        if ld in by_local_date:
            by_local_date[ld].append(item)

    # به‌روزرسانی یا ایجاد فایل‌های آرشیو ۳۰روزه به شکل اتمیک
    for d_str, new_fires in by_local_date.items():
        daily_file = archive_dir / f"{d_str}.json"
        existing_fires = []
        if daily_file.exists():
            try:
                with daily_file.open("r", encoding="utf-8") as fp:
                    old_data = json.load(fp)
                    existing_fires = old_data.get("fires", [])
            except Exception:
                existing_fires = []

        # ادغام و حذف موارد تکراری بدون از بین رفتن داده‌های قبلی
        merged = {}
        for fire in existing_fires:
            try:
                enr = parse_and_enrich_fire(fire)
                merged[get_fire_dedup_key(enr)] = enr
            except Exception:
                continue

        for fire in new_fires:
            merged[get_fire_dedup_key(fire)] = fire

        sorted_fires = sorted(merged.values(), key=lambda x: x["acq_datetime_utc"])
        gy, gm, gd = map(int, d_str.split("-"))

        archive_payload = {
            "date": d_str,
            "date_jalali": format_jalali_date(gy, gm, gd),
            "timezone": "Asia/Tehran",
            "updated_at_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "total_count": len(sorted_fires),
            "fires": sorted_fires
        }
        safe_atomic_save(daily_file, archive_payload)

    # ساخت پنجره ۱۰ روزه فعال برای فایل fires.json
    window_start = today_local - timedelta(days=9)
    ten_day_fires_dict = {}

    for offset in range(10):
        d_str = (window_start + timedelta(days=offset)).strftime("%Y-%m-%d")
        d_file = archive_dir / f"{d_str}.json"
        if d_file.exists():
            try:
                with d_file.open("r", encoding="utf-8") as fp:
                    d_data = json.load(fp)
                    for f in d_data.get("fires", []):
                        ten_day_fires_dict[get_fire_dedup_key(f)] = f
            except Exception as e:
                print(f"Warning: could not read {d_file} for active window: {e}")

    active_fires = sorted(ten_day_fires_dict.values(), key=lambda x: x["acq_datetime_utc"])

    ws_gy, ws_gm, ws_gd = window_start.year, window_start.month, window_start.day
    we_gy, we_gm, we_gd = end_date.year, end_date.month, end_date.day

    fires_json_payload = {
        "updated_at_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "updated_at_local": now_local.isoformat(),
        "updated_at_jalali": f"{format_jalali_date(now_local.year, now_local.month, now_local.day)} {format_jalali_time(now_local.hour, now_local.minute)}",
        "timezone": "Asia/Tehran",
        "window_start_local": window_start.strftime("%Y-%m-%d"),
        "window_start_jalali": format_jalali_date(ws_gy, ws_gm, ws_gd),
        "window_end_local": end_date.strftime("%Y-%m-%d"),
        "window_end_jalali": format_jalali_date(we_gy, we_gm, we_gd),
        "archive_days": 30,
        "archive_backfill_completed": True if mode == "backfill" else False,
        "collection_mode": mode,
        "total_count": len(active_fires),
        "source_status": source_status,
        "duplicates_removed_total": 0,
        "fires": active_fires
    }

    safe_atomic_save(Path("fires.json"), fires_json_payload)
    print("\n--- Pipeline Run Summary ---")
    print(f"Mode: {mode}")
    print(f"Active 10-day window: {window_start} to {end_date}")
    print(f"Total active fires saved in fires.json: {len(active_fires)}")
    print("Files updated safely and atomically.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Collector for Fars Fire Monitoring")
    parser.add_argument("--mode", choices=["daily", "backfill"], default="daily", help="Run mode")
    args = parser.parse_args()
    run_collection(args.mode)
