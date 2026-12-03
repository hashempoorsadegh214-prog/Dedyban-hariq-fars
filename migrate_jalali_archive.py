#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Two-phase Jalali migration for Dedyban-hariq-fars.

Phase 1:
    Validate all archive files and fires.json in memory.
    No disk writes are allowed during validation.

Phase 2:
    Create complete backups.
    Write staged files.
    Replace original files.
    Roll back all changed files if any operation fails.

Files outside the latest 30-day window are preserved and migrated.
"""

import json
import os
import shutil
import sys
import tempfile

from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo


TEHRAN_TZ = ZoneInfo("Asia/Tehran")
UTC_TZ = timezone.utc

FA_DIGITS = str.maketrans(
    "0123456789",
    "۰۱۲۳۴۵۶۷۸۹"
)

ARCHIVE_DIR = Path("data/archive")
FIRES_FILE = Path("fires.json")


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


def jalali_datetime(value):

    return (
        f"{jalali_date(value)} "
        f"{jalali_time(value)}"
    )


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
                "acq_datetime_utc must be timezone-aware"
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
            "Missing acquisition timestamp"
        )

    if (
        from_datetime is not None
        and from_fields is not None
        and from_datetime.replace(second=0, microsecond=0)
        != from_fields.replace(second=0, microsecond=0)
    ):
        raise ValueError(
            "UTC timestamp conflicts with acquisition date/time"
        )

    return from_datetime or from_fields


def enrich_fire(raw):

    if not isinstance(raw, dict):
        raise ValueError(
            "Fire record must be a JSON object"
        )

    record = dict(raw)

    if "latitude" in record and "lat" not in record:
        record["lat"] = float(record["latitude"])

    if "longitude" in record and "lng" not in record:
        record["lng"] = float(record["longitude"])

    if "lat" not in record or "lng" not in record:
        raise ValueError(
            "Record lacks lat/lng coordinates"
        )

    lat = float(record["lat"])
    lng = float(record["lng"])

    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        raise ValueError("Invalid coordinates")

    record["lat"] = round(lat, 5)
    record["lng"] = round(lng, 5)

    utc_dt = parse_fire_timestamp(record)

    local_dt = utc_dt.astimezone(TEHRAN_TZ)

    j_date = jalali_date(local_dt)
    j_time = jalali_time(local_dt)

    record["acq_datetime_utc"] = (
        utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    )

    record["local_date"] = (
        local_dt.date().isoformat()
    )

    record["acq_datetime_local"] = (
        local_dt.isoformat()
    )

    record["local_date_jalali"] = j_date
    record["local_time_jalali"] = j_time

    record["local_datetime_jalali"] = (
        f"{j_date} {j_time}"
    )

    return record


def parse_local_datetime(value, field_name):

    if not value:
        return None

    parsed = datetime.fromisoformat(
        str(value).replace("Z", "+00:00")
    )

    if parsed.tzinfo is None:
        raise ValueError(
            f"{field_name} must contain timezone information"
        )

    return parsed.astimezone(TEHRAN_TZ)


def validate_archive(path):

    with path.open(
        "r",
        encoding="utf-8"
    ) as file:

        data = json.load(file)

    if not isinstance(data, dict):
        raise ValueError(
            f"Invalid archive root: {path}"
        )

    filename_date = path.stem

    try:

        archive_day = datetime.strptime(
            filename_date,
            "%Y-%m-%d"
        ).date()

    except ValueError:

        raise ValueError(
            f"Invalid archive filename date: {path}"
        )

    data_date = data.get("date", filename_date)

    if data_date != filename_date:
        raise ValueError(
            f"Archive date does not match filename: {path}"
        )

    fires = data.get("fires")

    if not isinstance(fires, list):
        raise ValueError(
            f"Archive fires must be a list: {path}"
        )

    enriched = []

    for index, fire in enumerate(fires):

        try:

            item = enrich_fire(fire)

            if item["local_date"] != archive_day.isoformat():
                raise ValueError(
                    "Record local_date does not match archive date"
                )

            enriched.append(item)

        except Exception as error:

            raise ValueError(
                f"{path}, record {index}: {error}"
            ) from None

    data["date"] = filename_date
    data["date_jalali"] = jalali_date(archive_day)
    data["timezone"] = "Asia/Tehran"

    data["fires"] = enriched
    data["total_count"] = len(enriched)

    updated_utc = data.get("updated_at_utc")

    if updated_utc:

        parsed = datetime.fromisoformat(
            str(updated_utc).replace("Z", "+00:00")
        )

        if parsed.tzinfo is None:
            raise ValueError(
                f"updated_at_utc must be timezone-aware: {path}"
            )

        local_updated = parsed.astimezone(TEHRAN_TZ)

        data["updated_at_local"] = (
            local_updated.isoformat()
        )

    return data


def validate_fires_json(path):

    if not path.exists():
        raise ValueError("fires.json does not exist")

    with path.open(
        "r",
        encoding="utf-8"
    ) as file:

        data = json.load(file)

    if not isinstance(data, dict):
        raise ValueError("fires.json root must be an object")

    fires = data.get("fires")

    if not isinstance(fires, list):
        raise ValueError(
            "fires.json must contain a fires list"
        )

    enriched = []

    for index, fire in enumerate(fires):

        try:

            enriched.append(
                enrich_fire(fire)
            )

        except Exception as error:

            raise ValueError(
                f"fires.json record {index}: {error}"
            ) from None

    data["fires"] = enriched
    data["total_count"] = len(enriched)
    data["timezone"] = "Asia/Tehran"
    data["archive_days"] = 30

    for field in (
        "window_start_local",
        "window_end_local"
    ):

        value = data.get(field)

        if value:

            parsed = datetime.strptime(
                value,
                "%Y-%m-%d"
            ).date()

            jalali_field = (
                "window_start_jalali"
                if field == "window_start_local"
                else "window_end_jalali"
            )

            data[jalali_field] = jalali_date(parsed)

    updated_utc = data.get("updated_at_utc")
    updated_local = data.get("updated_at_local")

    if updated_utc:

        utc_dt = datetime.fromisoformat(
            str(updated_utc).replace("Z", "+00:00")
        )

        if utc_dt.tzinfo is None:
            raise ValueError(
                "updated_at_utc must be timezone-aware"
            )

        local_dt = utc_dt.astimezone(TEHRAN_TZ)

    elif updated_local:

        local_dt = parse_local_datetime(
            updated_local,
            "updated_at_local"
        )

    else:

        raise ValueError(
            "fires.json lacks a valid update timestamp"
        )

    data["updated_at_local"] = local_dt.isoformat()
    data["updated_at_jalali"] = jalali_datetime(local_dt)

    return data


def save_transactionally(pending):

    backup_dir = Path(
        tempfile.mkdtemp(
            prefix="fars_jalali_migration_"
        )
    )

    staged = {}
    backups = {}
    replaced = []

    try:

        # Prepare every output before replacing any original file.
        for target, content in pending.items():

            target.parent.mkdir(
                parents=True,
                exist_ok=True
            )

            temp = tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=target.parent,
                prefix="tmp_migration_",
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

        # Back up all original files.
        for index, target in enumerate(pending):

            backup = backup_dir / str(index)

            shutil.copy2(
                target,
                backup
            )

            backups[target] = backup

        # Replace originals only after all staging and backups succeed.
        for target, temp in staged.items():

            os.replace(temp, target)
            replaced.append(target)

    except Exception as error:

        print(
            f"Migration write failed: {error}",
            file=sys.stderr
        )

        rollback_errors = []

        for target in reversed(replaced):

            try:

                shutil.copy2(
                    backups[target],
                    target
                )

            except Exception as rollback_error:

                rollback_errors.append(
                    f"{target}: {rollback_error}"
                )

        if rollback_errors:

            print(
                "CRITICAL: Rollback errors:",
                file=sys.stderr
            )

            for message in rollback_errors:
                print(message, file=sys.stderr)

        raise

    finally:

        for temp in staged.values():

            if temp.exists():
                temp.unlink()

        shutil.rmtree(
            backup_dir,
            ignore_errors=True
        )


def migrate_all():

    if not ARCHIVE_DIR.exists():
        raise ValueError(
            "Archive directory data/archive does not exist"
        )

    archive_paths = sorted(
        ARCHIVE_DIR.glob("????-??-??.json")
    )

    if not archive_paths:
        raise ValueError(
            "No daily archive files were found"
        )

    print("PHASE 1: VALIDATION")

    pending = {}

    total_records = 0

    for path in archive_paths:

        print(f"Validating: {path}")

        updated = validate_archive(path)

        total_records += len(updated["fires"])

        pending[path] = updated

    print("Validating fires.json")

    fires_data = validate_fires_json(FIRES_FILE)

    total_records += len(fires_data["fires"])

    pending[FIRES_FILE] = fires_data

    print(
        f"Validation successful: "
        f"{len(pending)} files, "
        f"{total_records} records."
    )

    print("PHASE 2: TRANSACTIONAL MIGRATION")

    save_transactionally(pending)

    print("MIGRATION SUCCESSFUL")

    print(
        f"Archive files migrated: {len(archive_paths)}"
    )

    print(
        f"Total records enriched: {total_records}"
    )

    print(
        "All original archive dates were preserved."
    )


if __name__ == "__main__":

    try:

        migrate_all()

    except Exception as error:

        print(
            f"FATAL MIGRATION ERROR: {error}",
            file=sys.stderr
        )

        sys.exit(1)
