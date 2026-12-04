#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
NASA FIRMS collector and archive manager for Fars Province.

Modes:
  daily:    Fetch latest 10 Iran-local days; preserve 30-day archive.
  backfill: Rebuild latest 30 Iran-local days.

All timestamps are normalized to UTC and Asia/Tehran.
All fire records include Jalali date/time fields.
Existing archive data is validated before it is merged.
No files are written if any FIRMS request fails.
"""

import argparse
import csv
import json
import os
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests


TEHRAN_TZ = ZoneInfo("Asia/Tehran")
UTC_TZ = timezone.utc

FA_DIGITS = str.maketrans(
    "0123456789",
    "۰۱۲۳۴۵۶۷۸۹"
)

FARS_BBOX = "50.0,27.0,56.0,31.8"

VIIRS_SOURCES = [
    "VIIRS_NOAA20_NRT",
    "VIIRS_NOAA21_NRT",
    "VIIRS_SNPP_NRT"
]

ARCHIVE_DIR = Path("data/archive")
FIRES_FILE = Path("fires.json")

ARCHIVE_DAYS = 30
ACTIVE_DAYS = 10


def to_fa_digits(value):
    return str(value).translate(FA_DIGITS)


def gregorian_to_jalali(gy, gm, gd):

    g_d_m = [
        0, 31, 59, 90, 120, 151,
        181, 212, 243, 273, 304, 334
    ]

    if gy > 1600:
        jy = 979
        gy -= 1600
    else:
        jy = 0
        gy -= 621

    gy2 = gy if gm > 2 else gy - 1

    days = (
        365 * gy
        + ((gy2 + 4) // 4)
        - ((gy2 + 100) // 100)
        + ((gy2 + 400) // 400)
        - 80
        + gd
        + g_d_m[gm - 1]
    )

    jy += 33 * (days // 12053)
    days %= 12053

    jy += 4 * (days // 1461)
    days %= 1461

    if days > 365:
        jy += (days - 1) // 365
        days = (days - 1) % 365

    if days < 186:
        jm = 1 + days // 31
        jd = 1 + days % 31
    else:
        jm = 7 + (days - 186) // 30
        jd = 1 + (days - 186) % 30

    return jy, jm, jd


def jalali_date(value):

    jy, jm, jd = gregorian_to_jalali(
        value.year,
        value.month,
        value.day
    )

    return to_fa_digits(
        f"{jy:04d}/{jm:02d}/{jd:02d}"
    )


def jalali_time(value):

    return to_fa_digits(
        f"{value.hour:02d}:{value.minute:02d}"
    )


def iso_utc(value=None):

    value = value or datetime.now(UTC_TZ)

    if value.tzinfo is None:
        raise ValueError("UTC datetime must be timezone-aware")

    return value.astimezone(UTC_TZ).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def iso_local(value=None):

    value = value or datetime.now(TEHRAN_TZ)

    if value.tzinfo is None:
        raise ValueError("Local datetime must be timezone-aware")

    return value.astimezone(TEHRAN_TZ).isoformat()


def sanitize_message(message):

    key = os.environ.get("FIRMS_MAP_KEY", "").strip()

    if key and len(key) >= 6:
        return str(message).replace(
            key,
            "[REDACTED_API_KEY]"
        )

    return str(message)


def format_jalali_datetime(value):

    return (
        f"{jalali_date(value)} "
        f"{jalali_time(value)}"
    )


def load_fars_boundary():

    boundary_file = Path("fars.json")

    if not boundary_file.exists():
        raise FileNotFoundError(
            "Required boundary file fars.json was not found."
        )

    with boundary_file.open(
        "r",
        encoding="utf-8"
    ) as file:
        geo = json.load(file)

    if not isinstance(geo, dict):
        raise ValueError("Invalid GeoJSON root")

    features = geo.get("features")

    if not isinstance(features, list) or not features:
        raise ValueError("fars.json has no valid features")

    polygons = []

    for feature in features:

        geometry = feature.get("geometry") or {}

        geometry_type = geometry.get("type")
        coordinates = geometry.get("coordinates", [])

        if geometry_type == "Polygon":
            polygons.append(coordinates)

        elif geometry_type == "MultiPolygon":
            polygons.extend(coordinates)

    if not polygons:
        raise ValueError(
            "No Polygon or MultiPolygon geometry found in fars.json"
        )

    return polygons


_FARS_POLYGONS = None


def point_in_ring(lng, lat, ring):

    inside = False
    count = len(ring)

    if count < 3:
        return False

    p1x, p1y = ring[0][0], ring[0][1]

    for index in range(1, count + 1):

        p2x, p2y = (
            ring[index % count][0],
            ring[index % count][1]
        )

        if min(p1y, p2y) < lat <= max(p1y, p2y):

            if lng <= max(p1x, p2x):

                if p1y != p2y:
                    xinters = (
                        (lat - p1y)
                        * (p2x - p1x)
                        / (p2y - p1y)
                        + p1x
                    )
                else:
                    xinters = p1x

                if p1x == p2x or lng <= xinters:
                    inside = not inside

        p1x, p1y = p2x, p2y

    return inside


def is_inside_fars(lng, lat):

    global _FARS_POLYGONS

    if _FARS_POLYGONS is None:
        _FARS_POLYGONS = load_fars_boundary()

    for polygon in _FARS_POLYGONS:

        if not polygon:
            continue

        if not point_in_ring(
            lng,
            lat,
            polygon[0]
        ):
            continue

        inside_hole = any(
            point_in_ring(lng, lat, hole)
            for hole in polygon[1:]
        )

        if not inside_hole:
            return True

    return False


def filter_inside_fars(fires):

    """Drop any record whose coordinates fall outside Fars province.

    This is the single authoritative gate: it is applied on fetch,
    on archive read, and again before writing, so legacy archives
    polluted by older builds are cleaned up automatically.
    """

    kept = []
    dropped = 0

    for fire in fires:

        try:
            lng = float(
                fire.get("lng", fire.get("longitude"))
            )
            lat = float(
                fire.get("lat", fire.get("latitude"))
            )
        except (KeyError, TypeError, ValueError):
            dropped += 1
            continue

        if is_inside_fars(lng, lat):
            kept.append(fire)
        else:
            dropped += 1

    return kept, dropped


def parse_fire_timestamp(record):

    utc_value = record.get("acq_datetime_utc")

    date_value = record.get("acq_date")
    time_value = record.get("acq_time")

    from_datetime = None
    from_fields = None

    if utc_value:

        raw = str(utc_value).strip()

        parsed = datetime.fromisoformat(
            raw.replace("Z", "+00:00")
        )

        if parsed.tzinfo is None:
            raise ValueError(
                "acq_datetime_utc must include timezone information"
            )

        from_datetime = parsed.astimezone(UTC_TZ)

    if date_value and time_value:

        time_text = str(time_value).strip()

        if not time_text.isdigit():
            raise ValueError("Invalid acq_time")

        time_text = time_text.zfill(4)

        if len(time_text) != 4:
            raise ValueError("Invalid acq_time length")

        parsed = datetime.strptime(
            f"{date_value} {time_text}",
            "%Y-%m-%d %H%M"
        )

        from_fields = parsed.replace(
            tzinfo=UTC_TZ
        )

    if from_datetime is None and from_fields is None:
        raise ValueError(
            "Fire record has no valid acquisition timestamp"
        )

    if (
        from_datetime is not None
        and from_fields is not None
        and from_datetime.replace(second=0, microsecond=0)
        != from_fields.replace(second=0, microsecond=0)
    ):
        raise ValueError(
            "acq_datetime_utc conflicts with acq_date/acq_time"
        )

    return from_datetime or from_fields


def parse_and_enrich_fire(raw):

    if not isinstance(raw, dict):
        raise ValueError("Fire record must be a JSON object")

    item = dict(raw)

    if "latitude" in item and "lat" not in item:
        item["lat"] = float(item["latitude"])

    if "longitude" in item and "lng" not in item:
        item["lng"] = float(item["longitude"])

    if "lat" not in item or "lng" not in item:
        raise ValueError("Fire record lacks coordinates")

    lat = float(item["lat"])
    lng = float(item["lng"])

    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        raise ValueError("Invalid fire coordinates")

    item["lat"] = round(lat, 5)
    item["lng"] = round(lng, 5)

    utc_dt = parse_fire_timestamp(item)

    local_dt = utc_dt.astimezone(TEHRAN_TZ)

    j_date = jalali_date(local_dt)
    j_time = jalali_time(local_dt)

    item["acq_datetime_utc"] = iso_utc(utc_dt)

    item["local_date"] = local_dt.date().isoformat()
    item["acq_datetime_local"] = local_dt.isoformat()

    item["local_date_jalali"] = j_date
    item["local_time_jalali"] = j_time
    item["local_datetime_jalali"] = (
        f"{j_date} {j_time}"
    )

    return item


def get_fire_dedup_key(fire):

    satellite = str(
        fire.get(
            "satellite",
            fire.get("source", "UNK")
        )
    )

    utc = str(fire["acq_datetime_utc"])

    lat = f"{float(fire['lat']):.4f}"
    lng = f"{float(fire['lng']):.4f}"

    return f"{satellite}|{utc}|{lat}|{lng}"


def deduplicate(fires):

    result = {}

    for fire in fires:

        enriched = parse_and_enrich_fire(fire)

        result[get_fire_dedup_key(enriched)] = enriched

    return sorted(
        result.values(),
        key=lambda item: item["acq_datetime_utc"]
    )


def fetch_firms_chunk(
    source,
    day_string,
    day_range,
    map_key
):

    url = (
        "https://firms.modaps.eosdis.nasa.gov/api/area/csv/"
        f"{map_key}/{source}/{FARS_BBOX}/"
        f"{day_range}/{day_string}"
    )

    try:

        response = requests.get(
            url,
            timeout=45
        )

        response.raise_for_status()

    except Exception as error:

        raise RuntimeError(
            sanitize_message(error)
        ) from None

    lines = response.text.strip().splitlines()

    if not lines:
        return []

    if "latitude" not in lines[0].lower():
        raise ValueError(
            f"Unexpected FIRMS response for {source}: "
            f"{sanitize_message(response.text[:200])}"
        )

    reader = csv.DictReader(lines)

    records = []
    raw_count = 0

    for row in reader:

        raw_count += 1

        try:

            latitude = float(row["latitude"])
            longitude = float(row["longitude"])

            if not is_inside_fars(
                longitude,
                latitude
            ):
                continue

            record = {
                "lat": round(latitude, 5),
                "lng": round(longitude, 5),

                "brightness": float(
                    row.get(
                        "bright_ti4",
                        row.get("brightness", 0)
                    ) or 0
                ),

                "confidence": str(
                    row.get("confidence", "nominal")
                ),

                "acq_date": str(
                    row.get("acq_date", "")
                ),

                "acq_time": str(
                    row.get("acq_time", "")
                ).zfill(4),

                "satellite": (
                    source.split("_")[1]
                    if "_" in source
                    else source
                ),

                "source": source,

                "frp": float(
                    row.get("frp", 0) or 0
                ),

                "daynight": str(
                    row.get("daynight", "")
                ),

                "scan": float(
                    row.get("scan", 0) or 0
                ),

                "track": float(
                    row.get("track", 0) or 0
                ),

                "instrument": str(
                    row.get("instrument", "VIIRS")
                ),

                "version": str(
                    row.get("version", "2.0NRT")
                )
            }

            records.append(
                parse_and_enrich_fire(record)
            )

        except Exception as error:

            raise ValueError(
                f"Invalid FIRMS record from {source}: {error}"
            ) from None

    return records, raw_count


def read_archive(path):

    if not path.exists():
        return []

    try:

        with path.open(
            "r",
            encoding="utf-8"
        ) as file:
            data = json.load(file)

    except Exception as error:

        raise ValueError(
            f"Cannot read archive {path}: {error}"
        ) from None

    if not isinstance(data, dict):
        raise ValueError(
            f"Invalid archive structure: {path}"
        )

    fires = data.get("fires")

    if not isinstance(fires, list):
        raise ValueError(
            f"Archive fires must be a list: {path}"
        )

    expected_date = path.stem

    fires, _dropped = filter_inside_fars(fires)

    enriched = []

    for index, fire in enumerate(fires):

        try:

            item = parse_and_enrich_fire(fire)

            if item["local_date"] != expected_date:
                raise ValueError(
                    "Record local_date does not match archive filename"
                )

            enriched.append(item)

        except Exception as error:

            raise ValueError(
                f"{path}, record {index}: {error}"
            ) from None

    return deduplicate(enriched)


def build_archive_payload(day, fires, now_utc):

    return {
        "date": day.isoformat(),
        "date_jalali": jalali_date(day),
        "timezone": "Asia/Tehran",
        "updated_at_utc": iso_utc(now_utc),
        "updated_at_local": iso_local(
            now_utc.astimezone(TEHRAN_TZ)
        ),
        "total_count": len(fires),
        "fires": fires
    }


def save_transactionally(updates, deletes):

    backup_dir = Path(
        tempfile.mkdtemp(
            prefix="fars_fire_transaction_"
        )
    )

    staged = {}
    backups = {}
    changed = []

    try:

        for target, content in updates.items():

            target.parent.mkdir(
                parents=True,
                exist_ok=True
            )

            temp = tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=target.parent,
                prefix="tmp_fars_",
                suffix=".json",
                delete=False
            )

            try:

                json.dump(
                    content,
                    temp,
                    ensure_ascii=False,
                    indent=2
                )

                temp.flush()
                os.fsync(temp.fileno())

            finally:
                temp.close()

            staged[target] = Path(temp.name)

        all_targets = set(updates) | set(deletes)

        for index, target in enumerate(all_targets):

            if target.exists():

                backup = backup_dir / str(index)

                backup.parent.mkdir(
                    parents=True,
                    exist_ok=True
                )

                backup.write_bytes(
                    target.read_bytes()
                )

                backups[target] = backup

        for target, temp in staged.items():

            os.replace(temp, target)
            changed.append(target)

        for target in deletes:

            if target.exists():
                target.unlink()
                changed.append(target)

    except Exception:

        for target in reversed(changed):

            try:

                if target in backups:
                    target.write_bytes(
                        backups[target].read_bytes()
                    )

                elif target.exists():
                    target.unlink()

            except Exception as rollback_error:

                print(
                    f"ROLLBACK ERROR for {target}: "
                    f"{rollback_error}",
                    file=sys.stderr
                )

        raise

    finally:

        for temp in staged.values():

            if temp.exists():
                temp.unlink()

        import shutil

        shutil.rmtree(
            backup_dir,
            ignore_errors=True
        )


def run_collection(mode):

    map_key = os.environ.get(
        "FIRMS_MAP_KEY",
        ""
    ).strip()

    if not map_key:
        raise RuntimeError(
            "FIRMS_MAP_KEY environment variable is missing"
        )

    if mode not in ("daily", "backfill"):
        raise ValueError("Unsupported collection mode")

    now_utc = datetime.now(UTC_TZ)
    now_local = now_utc.astimezone(TEHRAN_TZ)

    today = now_local.date()

    fetch_days = (
        ARCHIVE_DAYS
        if mode == "backfill"
        else ACTIVE_DAYS
    )

    fetch_start = today - timedelta(
        days=fetch_days - 1
    )

    retention_start = today - timedelta(
        days=ARCHIVE_DAYS - 1
    )

    print(
        f"Mode: {mode} | "
        f"Collection: {fetch_start} to {today}"
    )

    all_fires = []
    source_status = {}

    for source in VIIRS_SOURCES:

        status = {
            "success": True,
            "requests": 0,
            "raw": 0,
            "valid": 0,
            "inside_fars": 0,
            "dropped_outside_fars": 0,
            "unavailable_days": 0
        }

        current = fetch_start

        while current <= today:

            chunk_days = min(
                5,
                (today - current).days + 1
            )

            status["requests"] += 1

            try:

                chunk, raw_count = fetch_firms_chunk(
                    source,
                    current.isoformat(),
                    chunk_days,
                    map_key
                )

                status["raw"] += raw_count
                status["valid"] += len(chunk)
                status["inside_fars"] += len(chunk)
                status["dropped_outside_fars"] += (
                    raw_count - len(chunk)
                )

                all_fires.extend(chunk)

            except Exception as error:

                status["success"] = False

                status["unavailable_days"] += chunk_days

                print(
                    f"FIRMS ERROR {source} "
                    f"{current}: {error}",
                    file=sys.stderr
                )

                raise RuntimeError(
                    "Collection aborted. "
                    "No archive files have been modified."
                ) from None

            current += timedelta(days=chunk_days)

        source_status[source] = status

    new_by_day = {}

    for offset in range(fetch_days):

        day = fetch_start + timedelta(days=offset)

        new_by_day[day.isoformat()] = []

    for fire in all_fires:

        day_string = fire["local_date"]

        if day_string in new_by_day:
            new_by_day[day_string].append(fire)

    ARCHIVE_DIR.mkdir(
        parents=True,
        exist_ok=True
    )

    updates = {}

    # Read and validate every retained archive before writing anything.
    existing_by_day = {}

    for path in ARCHIVE_DIR.glob("????-??-??.json"):

        try:
            archive_day = date.fromisoformat(path.stem)
        except ValueError:
            continue

        if retention_start <= archive_day <= today:

            existing_by_day[path.stem] = read_archive(path)

    # Rebuild fetched days; preserve the remaining retained days.
    for offset in range(ARCHIVE_DAYS):

        day = retention_start + timedelta(days=offset)

        if day > today:
            break

        key = day.isoformat()

        old_fires = existing_by_day.get(key, [])

        if key in new_by_day:

            merged = deduplicate(
                old_fires + new_by_day[key]
            )

        else:

            merged = old_fires

        updates[
            ARCHIVE_DIR / f"{key}.json"
        ] = build_archive_payload(
            day,
            merged,
            now_utc
        )

    # Build active 10-day fires.json from the validated archive payloads.
    active_start = today - timedelta(
        days=ACTIVE_DAYS - 1
    )

    active_fires = []

    for offset in range(ACTIVE_DAYS):

        day = active_start + timedelta(days=offset)

        archive_path = ARCHIVE_DIR / f"{day.isoformat()}.json"

        if archive_path in updates:
            archive_data = updates[archive_path]
        else:
            archive_data = json.loads(
                archive_path.read_text(encoding="utf-8")
            )

        active_fires.extend(
            archive_data["fires"]
        )

    active_fires = deduplicate(active_fires)

    active_fires, purged_active = filter_inside_fars(
        active_fires
    )

    if purged_active:
        print(
            f"Purged {purged_active} out-of-boundary "
            f"records from the active window.",
            file=sys.stderr
        )

    fires_payload = {
        "updated_at_utc": iso_utc(now_utc),
        "updated_at_local": iso_local(now_utc),
        "updated_at_jalali": format_jalali_datetime(
            now_local
        ),
        "timezone": "Asia/Tehran",

        "window_start_local": active_start.isoformat(),
        "window_start_jalali": jalali_date(active_start),

        "window_end_local": today.isoformat(),
        "window_end_jalali": jalali_date(today),

        "archive_days": ARCHIVE_DAYS,
        "archive_backfill_completed": (
            True
            if mode == "backfill"
            else False
        ),

        "collection_mode": mode,
        "total_count": len(active_fires),
        "source_status": source_status,
        "duplicates_removed_total": 0,
        "fires": active_fires
    }

    updates[FIRES_FILE] = fires_payload

    deletes = []

    for path in ARCHIVE_DIR.glob("????-??-??.json"):

        try:
            archive_day = date.fromisoformat(path.stem)
        except ValueError:
            continue

        if archive_day < retention_start or archive_day > today:
            deletes.append(path)

    save_transactionally(
        updates,
        deletes
    )

    print("Collection completed successfully.")
    print(f"Archive days: {ARCHIVE_DAYS}")
    print(f"Active fires: {len(active_fires)}")


if __name__ == "__main__":

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--mode",
        choices=["daily", "backfill"],
        default="daily"
    )

    arguments = parser.parse_args()

    try:

        run_collection(arguments.mode)

    except Exception as error:

        print(
            f"FATAL: {sanitize_message(error)}",
            file=sys.stderr
        )

        sys.exit(1)
