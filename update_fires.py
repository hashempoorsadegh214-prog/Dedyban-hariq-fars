#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
FARS FIRE MONITOR
NASA FIRMS VIIRS collector and 30-day archive.

Features:
- Three VIIRS NRT sources.
- Exact Fars boundary filtering.
- Polygon, MultiPolygon and hole support.
- Iran-local 10-calendar-day collection window.
- FIRMS requests limited to 5 days.
- Daily archive with 30-day retention.
- Merge repeated daily observations.
- Preserve observations from different satellites.
- Atomic JSON writes with rollback.
- Preserve previous output if any source fails.
"""

import csv
import io
import json
import math
import os
import re
import sys
import time
import tempfile

from datetime import (
    date,
    datetime,
    time as datetime_time,
    timedelta,
    timezone,
)

from pathlib import Path
from zoneinfo import ZoneInfo

import requests


# =========================================================
# CONFIGURATION
# =========================================================

BASE_DIR = Path(__file__).resolve().parent

BOUNDARY_FILE = BASE_DIR / "fars.json"
OUTPUT_FILE = BASE_DIR / "fires.json"
ARCHIVE_DIR = BASE_DIR / "data" / "archive"

MAP_KEY = os.environ.get("FIRMS_MAP_KEY", "").strip()

SOURCES = [
    "VIIRS_NOAA20_NRT",
    "VIIRS_NOAA21_NRT",
    "VIIRS_SNPP_NRT",
]

API_BASE = (
    "https://firms.modaps.eosdis.nasa.gov/api/area/csv"
)

TIMEZONE_NAME = "Asia/Tehran"
IRAN_TZ = ZoneInfo(TIMEZONE_NAME)

LOOKBACK_DAYS = 10
ARCHIVE_DAYS = 30

MAX_DAYS_PER_REQUEST = 5

REQUEST_TIMEOUT = 90
MAX_RETRIES = 3
RETRY_DELAY_SECONDS = 3

REQUIRED_COLUMNS = {
    "latitude",
    "longitude",
    "acq_date",
    "acq_time",
}


# =========================================================
# TIME AND DATA UTILITIES
# =========================================================

def utc_now():
    return datetime.now(timezone.utc)


def iran_now():
    return utc_now().astimezone(IRAN_TZ)


def iso_utc(value=None):
    value = value or utc_now()

    return (
        value.astimezone(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def iso_iran(value=None):
    value = value or iran_now()

    return value.astimezone(IRAN_TZ).isoformat(
        timespec="seconds"
    )


def safe_float(value):

    try:
        number = float(str(value).strip())

        if math.isfinite(number):
            return number

    except (TypeError, ValueError):
        pass

    return None


def normalize_header(value):

    return (
        str(value or "")
        .strip()
        .lstrip("\ufeff")
        .lower()
    )


def parse_acquisition_datetime(acq_date, acq_time):

    date_text = str(acq_date or "").strip()
    time_text = str(acq_time or "").strip()

    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_text):
        raise ValueError("Invalid acquisition date.")

    if not re.fullmatch(r"\d{1,4}", time_text):
        raise ValueError("Invalid acquisition time.")

    time_text = time_text.zfill(4)

    hour = int(time_text[:2])
    minute = int(time_text[2:])

    if hour > 23 or minute > 59:
        raise ValueError("Invalid acquisition hour.")

    acquisition_date = date.fromisoformat(date_text)

    return datetime.combine(
        acquisition_date,
        datetime_time(hour, minute),
        tzinfo=timezone.utc,
    )


def observation_key(fire):

    return (
        str(fire.get("satellite", "")).upper(),
        str(fire.get("acq_datetime_utc", "")),
        f'{float(fire["lat"]):.6f}',
        f'{float(fire["lng"]):.6f}',
        f'{float(fire.get("brightness", 0.0)):.2f}',
    )


def deduplicate_fires(fires):

    seen = set()
    result = []

    for fire in fires:

        key = observation_key(fire)

        if key in seen:
            continue

        seen.add(key)
        result.append(fire)

    result.sort(
        key=lambda item: (
            item.get("acq_datetime_utc", ""),
            item.get("satellite", ""),
            item.get("lat", 0),
            item.get("lng", 0),
        )
    )

    return result


# =========================================================
# LOAD FARS BOUNDARY
# =========================================================

def load_fars_geometry():

    if not BOUNDARY_FILE.is_file():

        raise RuntimeError(
            f"Fars boundary file not found: "
            f"{BOUNDARY_FILE.name}"
        )

    try:

        with BOUNDARY_FILE.open(
            "r",
            encoding="utf-8"
        ) as file:

            geojson = json.load(file)

    except Exception as exc:

        raise RuntimeError(
            f"Cannot read Fars boundary: {exc}"
        ) from exc

    geometries = []

    def collect_geometry(obj):

        if not isinstance(obj, dict):
            return

        obj_type = obj.get("type")

        if obj_type == "FeatureCollection":

            features = obj.get("features", [])

            if not isinstance(features, list):
                raise RuntimeError(
                    "Invalid FeatureCollection."
                )

            for feature in features:

                if isinstance(feature, dict):
                    collect_geometry(
                        feature.get("geometry", {})
                    )

        elif obj_type == "Feature":

            collect_geometry(
                obj.get("geometry", {})
            )

        elif obj_type == "GeometryCollection":

            for geometry in obj.get("geometries", []):
                collect_geometry(geometry)

        elif obj_type in ("Polygon", "MultiPolygon"):

            geometries.append(obj)

    collect_geometry(geojson)

    if not geometries:

        raise RuntimeError(
            "No Polygon or MultiPolygon found in fars.json."
        )

    polygons = []
    all_lons = []
    all_lats = []

    for geometry in geometries:

        if geometry["type"] == "Polygon":

            polygon_list = [
                geometry.get("coordinates", [])
            ]

        else:

            polygon_list = geometry.get(
                "coordinates", []
            )

        for polygon in polygon_list:

            if not polygon:
                continue

            rings = []

            for ring in polygon:

                clean_ring = []

                for coordinate in ring:

                    if (
                        not isinstance(
                            coordinate,
                            (list, tuple)
                        )
                        or len(coordinate) < 2
                    ):
                        continue

                    lon = safe_float(coordinate[0])
                    lat = safe_float(coordinate[1])

                    if lon is None or lat is None:
                        continue

                    if not (
                        -180 <= lon <= 180
                        and -90 <= lat <= 90
                    ):
                        continue

                    clean_ring.append((lon, lat))

                if len(clean_ring) >= 4:
                    rings.append(clean_ring)

            if rings:

                polygons.append(rings)

                for lon, lat in rings[0]:

                    all_lons.append(lon)
                    all_lats.append(lat)

    if not polygons:

        raise RuntimeError(
            "No valid polygon coordinates found."
        )

    west = math.floor(min(all_lons) * 10000) / 10000
    east = math.ceil(max(all_lons) * 10000) / 10000

    south = math.floor(min(all_lats) * 10000) / 10000
    north = math.ceil(max(all_lats) * 10000) / 10000

    bbox = (
        f"{west:.4f},"
        f"{south:.4f},"
        f"{east:.4f},"
        f"{north:.4f}"
    )

    print(
        f"[FARS] Boundary loaded: "
        f"{len(polygons)} polygon(s)"
    )

    print(f"[FARS] FIRMS BBOX: {bbox}")

    return polygons, bbox


# =========================================================
# POINT IN POLYGON
# =========================================================

def point_on_segment(
    lon,
    lat,
    a,
    b,
    epsilon=1e-10
):

    x1, y1 = a
    x2, y2 = b

    cross = (
        (lat - y1) * (x2 - x1)
        - (lon - x1) * (y2 - y1)
    )

    if abs(cross) > epsilon:
        return False

    dot = (
        (lon - x1) * (x2 - x1)
        + (lat - y1) * (y2 - y1)
    )

    if dot < -epsilon:
        return False

    length_squared = (
        (x2 - x1) ** 2
        + (y2 - y1) ** 2
    )

    return dot - length_squared <= epsilon


def point_in_ring(lon, lat, ring):

    inside = False

    if len(ring) < 4:
        return False

    for index in range(len(ring)):

        x1, y1 = ring[index]
        x2, y2 = ring[(index + 1) % len(ring)]

        if point_on_segment(
            lon,
            lat,
            (x1, y1),
            (x2, y2)
        ):
            return True

        if (y1 > lat) != (y2 > lat):

            crossing_lon = (
                x1
                + (lat - y1)
                * (x2 - x1)
                / (y2 - y1)
            )

            if lon < crossing_lon:
                inside = not inside

    return inside


def point_in_fars(lon, lat, polygons):

    for polygon in polygons:

        if not polygon:
            continue

        if not point_in_ring(
            lon,
            lat,
            polygon[0]
        ):
            continue

        inside_hole = any(
            point_in_ring(lon, lat, hole)
            for hole in polygon[1:]
        )

        if not inside_hole:
            return True

    return False


# =========================================================
# LOCAL DATE WINDOW
# =========================================================

def get_local_window():

    today_local = iran_now().date()

    start_local = (
        today_local
        - timedelta(days=LOOKBACK_DAYS - 1)
    )

    # روز محلی ایران از ساعت 20:30 UTC روز قبل شروع می‌شود.
    # بنابراین برای پوشش کامل روزهای محلی باید روز UTC
    # قبل از شروع بازه نیز درخواست شود.

    start_utc_date = (
        start_local - timedelta(days=1)
    )

    end_utc_date = today_local

    return (
        start_local,
        today_local,
        start_utc_date,
        end_utc_date,
    )


def build_request_windows(start_date, end_date):

    windows = []

    cursor = start_date

    while cursor <= end_date:

        remaining = (
            end_date - cursor
        ).days + 1

        span = min(
            MAX_DAYS_PER_REQUEST,
            remaining
        )

        windows.append((cursor, span))

        cursor += timedelta(days=span)

    return windows


# =========================================================
# FIRMS CSV PROCESSING
# =========================================================

def parse_csv_response(content, source, description):

    if not content or not content.strip():

        raise RuntimeError(
            f"Empty response from {source}: {description}"
        )

    stripped = content.lstrip()

    if stripped.startswith("<"):

        raise RuntimeError(
            f"HTML response from {source}."
        )

    if stripped.lower().startswith(
        ("error", "invalid", "unauthorized", "not found")
    ):

        raise RuntimeError(
            f"FIRMS API error: {stripped[:250]}"
        )

    try:

        reader = csv.DictReader(
            io.StringIO(content)
        )

        if not reader.fieldnames:

            raise RuntimeError(
                f"CSV header missing: {source}"
            )

        column_map = {}

        for original in reader.fieldnames:

            normalized = normalize_header(original)

            if normalized:
                column_map[normalized] = original

        missing = (
            REQUIRED_COLUMNS
            - set(column_map)
        )

        if missing:

            raise RuntimeError(
                f"Required CSV columns missing "
                f"from {source}: {sorted(missing)}"
            )

        rows = []

        for row in reader:

            if not row:
                continue

            normalized_row = {
                normalize_header(key): value
                for key, value in row.items()
                if key is not None
            }

            rows.append(normalized_row)

        # CSV دارای header و بدون ردیف، پاسخ معتبر صفر رکورد است.
        return rows

    except csv.Error as exc:

        raise RuntimeError(
            f"CSV parsing failed for {source}: {exc}"
        ) from exc


def fetch_csv_window(
    session,
    source,
    bbox,
    start_date,
    days
):

    end_date = (
        start_date
        + timedelta(days=days - 1)
    )

    description = (
        f"{start_date} to {end_date}"
    )

    url = (
        f"{API_BASE}/"
        f"{MAP_KEY}/"
        f"{source}/"
        f"{bbox}/"
        f"{days}/"
        f"{start_date.isoformat()}"
    )

    last_error = None

    for attempt in range(
        1,
        MAX_RETRIES + 1
    ):

        try:

            response = session.get(
                url,
                timeout=REQUEST_TIMEOUT
            )

            response.raise_for_status()

            rows = parse_csv_response(
                response.text,
                source,
                description
            )

            return rows

        except (
            requests.RequestException,
            RuntimeError
        ) as exc:

            last_error = exc

            if attempt < MAX_RETRIES:

                wait = (
                    RETRY_DELAY_SECONDS
                    * attempt
                )

                print(
                    f"[FIRMS] Retry "
                    f"{attempt}/{MAX_RETRIES - 1}: "
                    f"{source}"
                )

                time.sleep(wait)

    raise RuntimeError(
        f"Request failed for {source}, "
        f"{description}: {last_error}"
    ) from last_error


def fetch_source(
    source,
    bbox,
    request_windows
):

    all_rows = []

    request_count = 0

    with requests.Session() as session:

        session.headers.update({
            "User-Agent": (
                "Fars-Fire-Monitor/1.0"
            )
        })

        for start_date, days in request_windows:

            end_date = (
                start_date
                + timedelta(days=days - 1)
            )

            print(
                f"[FIRMS] Requesting {source}: "
                f"{start_date} to {end_date}"
            )

            rows = fetch_csv_window(
                session,
                source,
                bbox,
                start_date,
                days
            )

            all_rows.extend(rows)

            request_count += 1

            print(
                f"[FIRMS] {source}: "
                f"{len(rows)} rows"
            )

    return all_rows, request_count


# =========================================================
# NORMALIZE FIRE RECORDS
# =========================================================

def normalize_fire_row(
    row,
    source,
    polygons,
    start_local,
    end_local
):

    lat = safe_float(
        row.get("latitude")
    )

    lon = safe_float(
        row.get("longitude")
    )

    if lat is None or lon is None:
        return None, "invalid_coordinates"

    if not (
        -90 <= lat <= 90
        and -180 <= lon <= 180
    ):
        return None, "invalid_coordinates"

    try:

        acquired_utc = parse_acquisition_datetime(
            row.get("acq_date"),
            row.get("acq_time")
        )

    except (TypeError, ValueError):

        return None, "invalid_datetime"

    acquired_local = acquired_utc.astimezone(
        IRAN_TZ
    )

    local_date = acquired_local.date()

    if not (
        start_local <= local_date <= end_local
    ):

        return None, "outside_local_window"

    if not point_in_fars(
        lon,
        lat,
        polygons
    ):

        return None, "outside_fars"

    brightness = None

    for field in (
        "bright_ti4",
        "bright_ti5",
        "brightness"
    ):

        if row.get(field) not in (None, ""):

            brightness = safe_float(
                row.get(field)
            )

            if brightness is not None:
                break

    if brightness is None:
        brightness = 0.0

    confidence = str(
        row.get("confidence") or "unknown"
    ).strip()

    satellite = (
        source
        .replace("VIIRS_", "")
        .replace("_NRT", "")
    )

    fire = {

        "lat": round(lat, 6),

        "lng": round(lon, 6),

        "brightness": round(brightness, 2),

        "confidence": confidence,

        "acq_date": acquired_utc.strftime(
            "%Y-%m-%d"
        ),

        "acq_time": acquired_utc.strftime(
            "%H%M"
        ),

        "acq_datetime_utc": iso_utc(
            acquired_utc
        ),

        "local_date": local_date.isoformat(),

        "acq_datetime_local": iso_iran(
            acquired_local
        ),

        "satellite": satellite,

        "source": source,

    }

    optional_fields = (
        ("frp", "frp"),
        ("daynight", "daynight"),
        ("scan", "scan"),
        ("track", "track"),
        ("instrument", "instrument"),
        ("version", "version"),
    )

    for source_field, output_field in optional_fields:

        value = row.get(source_field)

        if value not in (None, ""):

            number = safe_float(value)

            fire[output_field] = (
                number
                if number is not None
                else str(value).strip()
            )

    return fire, "inside_fars"


# =========================================================
# COLLECT ALL SOURCES
# =========================================================

def collect_all_sources(
    polygons,
    bbox,
    request_windows,
    start_local,
    end_local
):

    combined_fires = []

    source_status = {}

    for source in SOURCES:

        rows, request_count = fetch_source(
            source,
            bbox,
            request_windows
        )

        counts = {

            "success": True,

            "requests": request_count,

            "raw": len(rows),

            "valid": 0,

            "inside_fars": 0,

            "outside_fars": 0,

            "outside_local_window": 0,

            "invalid_coordinates": 0,

            "invalid_datetime": 0,

            "duplicates_removed": 0,

        }

        source_fires = []

        for row in rows:

            fire, status = normalize_fire_row(
                row,
                source,
                polygons,
                start_local,
                end_local
            )

            if status in (
                "invalid_coordinates",
                "invalid_datetime"
            ):

                counts[status] += 1
                continue

            counts["valid"] += 1

            if status == "inside_fars":

                counts["inside_fars"] += 1
                source_fires.append(fire)

            elif status in counts:

                counts[status] += 1

        before = len(source_fires)

        source_fires = deduplicate_fires(
            source_fires
        )

        counts["duplicates_removed"] = (
            before - len(source_fires)
        )

        combined_fires.extend(
            source_fires
        )

        source_status[source] = counts

        print(
            f"[FIRMS] {source}: "
            f"raw={counts['raw']}, "
            f"valid={counts['valid']}, "
            f"inside={counts['inside_fars']}, "
            f"duplicates={counts['duplicates_removed']}"
        )

    before_all = len(combined_fires)

    combined_fires = deduplicate_fires(
        combined_fires
    )

    duplicate_count = (
        before_all - len(combined_fires)
    )

    return (
        combined_fires,
        source_status,
        duplicate_count,
    )


# =========================================================
# READ EXISTING DAILY ARCHIVE
# =========================================================

def read_existing_archive(path):

    if not path.exists():
        return []

    try:

        with path.open(
            "r",
            encoding="utf-8"
        ) as file:

            payload = json.load(file)

    except Exception as exc:

        raise RuntimeError(
            f"Archive file is corrupted: {path}: {exc}"
        ) from exc

    if isinstance(payload, list):

        fires = payload

    elif (
        isinstance(payload, dict)
        and isinstance(payload.get("fires"), list)
    ):

        fires = payload["fires"]

    else:

        raise RuntimeError(
            f"Invalid archive structure: {path}"
        )

    for item in fires:

        validate_fire(item)

        if item["local_date"] != path.stem:

            raise RuntimeError(
                f"Archive date mismatch: {path}"
            )

    return fires


# =========================================================
# BUILD 30-DAY ARCHIVE
# =========================================================

def build_archive_updates(
    new_fires,
    start_local,
    end_local,
    archive_cutoff
):

    ARCHIVE_DIR.mkdir(
        parents=True,
        exist_ok=True
    )

    existing_by_day = {}

    for path in sorted(
        ARCHIVE_DIR.glob("????-??-??.json")
    ):

        try:
            archive_date = date.fromisoformat(
                path.stem
            )
        except ValueError:
            continue

        if (
            archive_cutoff
            <= archive_date
            <= end_local
        ):

            existing_by_day[path.stem] = (
                read_existing_archive(path)
            )

    new_by_day = {}

    for fire in new_fires:

        new_by_day.setdefault(
            fire["local_date"],
            []
        ).append(fire)

    updates = {}

    # روزهای ۱۰ روز اخیر:
    # داده جدید با آرشیو قبلی همان روز ادغام می‌شود.
    for offset in range(LOOKBACK_DAYS):

        day = (
            start_local
            + timedelta(days=offset)
        )

        day_key = day.isoformat()

        old_fires = existing_by_day.get(
            day_key,
            []
        )

        latest_fires = new_by_day.get(
            day_key,
            []
        )

        merged_fires = deduplicate_fires(
            old_fires + latest_fires
        )

        payload = {

            "date": day_key,

            "timezone": TIMEZONE_NAME,

            "updated_at_utc": iso_utc(),

            "total_count": len(merged_fires),

            "fires": merged_fires,

        }

        updates[
            ARCHIVE_DIR / f"{day_key}.json"
        ] = payload

    # روزهای ۱۱ تا ۳۰ قبلاً ذخیره شده‌اند و حفظ می‌شوند.
    for day_key, fires in existing_by_day.items():

        archive_date = date.fromisoformat(
            day_key
        )

        if archive_date < start_local:

            retained = deduplicate_fires(
                fires
            )

            updates[
                ARCHIVE_DIR / f"{day_key}.json"
            ] = {

                "date": day_key,

                "timezone": TIMEZONE_NAME,

                "updated_at_utc": iso_utc(),

                "total_count": len(retained),

                "fires": retained,

            }

    # خروجی جاری شامل ۱۰ روز اخیر است.
    current_fires = []

    for offset in range(LOOKBACK_DAYS):

        day = (
            start_local
            + timedelta(days=offset)
        )

        day_key = day.isoformat()

        archive_payload = updates.get(
            ARCHIVE_DIR / f"{day_key}.json"
        )

        if archive_payload:

            current_fires.extend(
                archive_payload["fires"]
            )

    current_fires = deduplicate_fires(
        current_fires
    )

    # فایل‌های قدیمی‌تر از ۳۰ روز پس از ذخیره موفق حذف می‌شوند.
    delete_paths = []

    for path in ARCHIVE_DIR.glob("????-??-??.json"):

        try:
            archive_date = date.fromisoformat(
                path.stem
            )
        except ValueError:
            continue

        if (
            archive_date < archive_cutoff
            or archive_date > end_local
        ):

            delete_paths.append(path)

    return (
        updates,
        current_fires,
        delete_paths,
    )


# =========================================================
# VALIDATION
# =========================================================

def validate_fire(fire):

    if not isinstance(fire, dict):

        raise RuntimeError(
            "Invalid fire record."
        )

    required = (

        "lat",
        "lng",
        "brightness",
        "confidence",
        "acq_date",
        "acq_time",
        "acq_datetime_utc",
        "local_date",
        "satellite",
        "source",

    )

    for key in required:

        if key not in fire:

            raise RuntimeError(
                f"Missing fire field: {key}"
            )

    lat = safe_float(fire["lat"])
    lon = safe_float(fire["lng"])
    brightness = safe_float(
        fire["brightness"]
    )

    if (
        lat is None
        or lon is None
        or brightness is None
    ):

        raise RuntimeError(
            "Invalid numeric fire data."
        )

    if not (
        -90 <= lat <= 90
        and -180 <= lon <= 180
    ):

        raise RuntimeError(
            "Coordinates outside valid range."
        )

    parsed = parse_acquisition_datetime(
        fire["acq_date"],
        fire["acq_time"]
    )

    if iso_utc(parsed) != fire["acq_datetime_utc"]:

        raise RuntimeError(
            "UTC timestamp mismatch."
        )

    expected_local_date = (
        parsed
        .astimezone(IRAN_TZ)
        .date()
        .isoformat()
    )

    if expected_local_date != fire["local_date"]:

        raise RuntimeError(
            "Local date mismatch."
        )


def validate_payload(payload):

    if not isinstance(payload, dict):

        raise RuntimeError(
            "Invalid JSON payload."
        )

    if not isinstance(
        payload.get("fires"),
        list
    ):

        raise RuntimeError(
            "fires must be a list."
        )

    if payload.get("total_count") != len(
        payload["fires"]
    ):

        raise RuntimeError(
            "total_count mismatch."
        )

    for fire in payload["fires"]:
        validate_fire(fire)


# =========================================================
# TRANSACTIONAL JSON STORAGE
# =========================================================

def write_json_temp(target_path, payload):

    target_path.parent.mkdir(
        parents=True,
        exist_ok=True
    )

    handle = tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=target_path.parent,
        prefix=f".{target_path.stem}_",
        suffix=".tmp",
        delete=False,
    )

    temp_path = Path(handle.name)

    try:

        with handle:

            json.dump(
                payload,
                handle,
                ensure_ascii=False,
                indent=2
            )

            handle.write("\n")

            handle.flush()

            os.fsync(
                handle.fileno()
            )

        with temp_path.open(
            "r",
            encoding="utf-8"
        ) as check_file:

            json.load(check_file)

        return temp_path

    except Exception:

        temp_path.unlink(
            missing_ok=True
        )

        raise


def commit_json_transaction(
    payload_by_path,
    delete_paths
):

    temp_files = {}
    backups = {}
    deleted_backups = {}

    replaced = []

    try:

        # مرحله اول: آماده‌سازی همه فایل‌ها
        for target, payload in payload_by_path.items():

            temp_files[target] = write_json_temp(
                target,
                payload
            )

        # مرحله دوم: نسخه پشتیبان
        for target in payload_by_path:

            backups[target] = (
                target.read_bytes()
                if target.exists()
                else None
            )

        # مرحله سوم: جایگزینی فایل‌ها
        for target in payload_by_path:

            os.replace(
                temp_files[target],
                target
            )

            replaced.append(target)

        # مرحله چهارم: حذف آرشیوهای منقضی
        for path in delete_paths:

            if path.exists():

                deleted_backups[path] = (
                    path.read_bytes()
                )

                path.unlink()

        print(
            f"[FARS] Transaction committed: "
            f"{len(replaced)} files."
        )

    except Exception:

        print(
            "[FARS] Transaction failed. "
            "Restoring previous files."
        )

        # بازگردانی فایل‌های جایگزین‌شده
        for target in reversed(replaced):

            previous = backups.get(target)

            try:

                if previous is None:

                    target.unlink(
                        missing_ok=True
                    )

                else:

                    target.write_bytes(
                        previous
                    )

            except OSError as rollback_error:

                print(
                    f"[FARS] Rollback warning: "
                    f"{target}: {rollback_error}"
                )

        # بازگردانی فایل‌های حذف‌شده
        for path, content in deleted_backups.items():

            try:

                path.parent.mkdir(
                    parents=True,
                    exist_ok=True
                )

                path.write_bytes(content)

            except OSError as rollback_error:

                print(
                    f"[FARS] Archive restore warning: "
                    f"{path}: {rollback_error}"
                )

        raise

    finally:

        for temp_path in temp_files.values():

            try:

                temp_path.unlink(
                    missing_ok=True
                )

            except OSError:
                pass


# =========================================================
# MAIN
# =========================================================

def main():

    if not MAP_KEY:

        raise RuntimeError(
            "FIRMS_MAP_KEY secret is missing."
        )

    if not (
        1 <= MAX_DAYS_PER_REQUEST <= 5
    ):

        raise RuntimeError(
            "FIRMS request limit must be 1 to 5 days."
        )

    if (
        LOOKBACK_DAYS < 1
        or ARCHIVE_DAYS < LOOKBACK_DAYS
    ):

        raise RuntimeError(
            "Invalid archive configuration."
        )

    started_utc = utc_now()

    (
        start_local,
        end_local,
        start_utc,
        end_utc,
    ) = get_local_window()

    request_windows = build_request_windows(
        start_utc,
        end_utc
    )

    archive_cutoff = (
        end_local
        - timedelta(days=ARCHIVE_DAYS - 1)
    )

    print("[FARS] Starting NASA FIRMS update.")

    print(
        f"[FARS] Timezone: {TIMEZONE_NAME}"
    )

    print(
        f"[FARS] Local window: "
        f"{start_local} to {end_local}"
    )

    print(
        f"[FARS] UTC request dates: "
        f"{start_utc} to {end_utc}"
    )

    print(
        f"[FARS] Number of request chunks: "
        f"{len(request_windows)}"
    )

    polygons, bbox = load_fars_geometry()

    (
        fires,
        source_status,
        duplicate_count,
    ) = collect_all_sources(
        polygons,
        bbox,
        request_windows,
        start_local,
        end_local,
    )

    if len(source_status) != len(SOURCES):

        raise RuntimeError(
            "Not all FIRMS sources completed successfully."
        )

    if not all(
        item.get("success")
        for item in source_status.values()
    ):

        raise RuntimeError(
            "At least one FIRMS source failed."
        )

    (
        archive_updates,
        current_fires,
        delete_paths,
    ) = build_archive_updates(
        fires,
        start_local,
        end_local,
        archive_cutoff,
    )

    payload = {

        "updated_at_utc": iso_utc(),

        "updated_at_local": iso_iran(),

        "timezone": TIMEZONE_NAME,

        "window_start_local": start_local.isoformat(),

        "window_end_local": end_local.isoformat(),

        "archive_days": ARCHIVE_DAYS,

        "total_count": len(current_fires),

        "source_status": source_status,

        "duplicates_removed_total": duplicate_count,

        "fires": current_fires,

    }

    validate_payload(payload)

    # اعتبارسنجی آرشیو پیش از ذخیره
    for path, archive_payload in archive_updates.items():

        if archive_payload["total_count"] != len(
            archive_payload["fires"]
        ):

            raise RuntimeError(
                f"Archive count mismatch: {path}"
            )

        for fire in archive_payload["fires"]:

            validate_fire(fire)

            if fire["local_date"] != archive_payload["date"]:

                raise RuntimeError(
                    f"Archive date mismatch: {path}"
                )

    files_to_commit = dict(
        archive_updates
    )

    files_to_commit[OUTPUT_FILE] = payload

    # ذخیره همه فایل‌ها در یک مرحله تراکنشی
    commit_json_transaction(
        files_to_commit,
        delete_paths
    )

    elapsed = (
        utc_now() - started_utc
    ).total_seconds()

    print(
        f"[FARS] Current 10-day records: "
        f"{len(current_fires)}"
    )

    print(
        f"[FARS] Archive files updated: "
        f"{len(archive_updates)}"
    )

    print(
        f"[FARS] Expired files removed: "
        f"{len(delete_paths)}"
    )

    print(
        f"[FARS] Completed in {elapsed:.1f} seconds."
    )


if __name__ == "__main__":

    try:

        main()

    except Exception as exc:

        print(
            f"[FARS ERROR] {exc}",
            file=sys.stderr
        )

        sys.exit(1)
