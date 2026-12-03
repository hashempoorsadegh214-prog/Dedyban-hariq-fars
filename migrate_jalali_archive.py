#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Safe, transactional two-phase migration script for Dedyban-hariq-fars.
Adds Jalali (Shamsi) dates and Tehran timestamps to all existing archive files and fires.json.

Guarantees:
  Phase 1: Validates all files, timestamps, and schema in memory. If any record is invalid,
           the process aborts immediately with zero disk writes.
  Phase 2: Creates temporary backup, applies atomic replacement (os.replace). If an error
           occurs during writing, automatically rolls back all modified files.
"""

import glob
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
FA_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")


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


def enrich_fire(item: dict) -> dict:
    rec = dict(item)

    # حفظ هماهنگی نام فیلدهای نقشه
    if "latitude" in rec and "lat" not in rec:
        rec["lat"] = round(float(rec["latitude"]), 5)
    if "longitude" in rec and "lng" not in rec:
        rec["lng"] = round(float(rec["longitude"]), 5)

    utc_dt = None
    if rec.get("acq_datetime_utc"):
        raw_utc = str(rec["acq_datetime_utc"]).strip()
        if not (raw_utc.endswith("Z") or "+" in raw_utc or "-" in raw_utc[10:]):
            raise ValueError(f"acq_datetime_utc must be timezone-aware: {raw_utc}")
        iso_str = raw_utc.replace("Z", "+00:00")
        utc_dt = datetime.fromisoformat(iso_str).astimezone(UTC_TZ)
    elif rec.get("acq_date") and rec.get("acq_time"):
        d_str = str(rec["acq_date"]).strip()
        t_str = str(rec["acq_time"]).strip().zfill(4)
        naive_dt = datetime.strptime(f"{d_str} {t_str}", "%Y-%m-%d %H%M")
        utc_dt = naive_dt.replace(tzinfo=UTC_TZ)
    else:
        raise ValueError(f"Record lacks valid timestamp fields: {rec}")

    local_dt = utc_dt.astimezone(TEHRAN_TZ)
    j_date = format_jalali_date(local_dt.year, local_dt.month, local_dt.day)
    j_time = format_jalali_time(local_dt.hour, local_dt.minute)

    rec["acq_datetime_utc"] = utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    rec["local_date"] = local_dt.strftime("%Y-%m-%d")
    rec["acq_datetime_local"] = local_dt.isoformat()
    rec["local_date_jalali"] = j_date
    rec["local_time_jalali"] = j_time
    rec["local_datetime_jalali"] = f"{j_date} {j_time}"
    return rec


def migrate_all():
    archive_paths = sorted(glob.glob("data/archive/????-??-??.json"))
    pending_updates = {}
    total_records_checked = 0
    invalid_records_count = 0

    print("=== Phase 1: In-Memory Validation ===")
    print(f"Checking {len(archive_paths)} daily archive files...")

    # اعتبارسنجی آرشیو روزانه
    for ap in archive_paths:
        try:
            with open(ap, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            print(f"FATAL: Could not read JSON file {ap}: {e}", file=sys.stderr)
            sys.exit(1)

        date_str = data.get("date") or Path(ap).stem
        try:
            gy, gm, gd = map(int, date_str.split("-"))
            data["date_jalali"] = format_jalali_date(gy, gm, gd)
        except Exception as e:
            print(f"FATAL: Invalid date format in {ap}: {e}", file=sys.stderr)
            sys.exit(1)

        data["timezone"] = "Asia/Tehran"
        fires = data.get("fires", [])
        enriched_list = []

        for idx, fire in enumerate(fires):
            total_records_checked += 1
            try:
                enr = enrich_fire(fire)
                enriched_list.append(enr)
            except Exception as e:
                invalid_records_count += 1
                print(f"ERROR: {ap} record #{idx} validation failed: {e}", file=sys.stderr)

        if invalid_records_count > 0:
            print(f"FATAL: Aborting migration due to {invalid_records_count} invalid records.", file=sys.stderr)
            sys.exit(1)

        data["fires"] = enriched_list
        data["total_count"] = len(enriched_list)
        pending_updates[Path(ap)] = data

    # اعتبارسنجی fires.json
    fires_path = Path("fires.json")
    if fires_path.exists():
        print("Checking fires.json...")
        try:
            with fires_path.open("r", encoding="utf-8") as f:
                fj = json.load(f)
        except Exception as e:
            print(f"FATAL: Corrupted fires.json: {e}", file=sys.stderr)
            sys.exit(1)

        if "fires" in fj:
            enriched_fires = []
            for idx, fire in enumerate(fj["fires"]):
                total_records_checked += 1
                try:
                    enriched_fires.append(enrich_fire(fire))
                except Exception as e:
                    invalid_records_count += 1
                    print(f"ERROR: fires.json record #{idx} validation failed: {e}", file=sys.stderr)

            if invalid_records_count > 0:
                print("FATAL: Validation failed in fires.json. Aborting.", file=sys.stderr)
                sys.exit(1)

            fj["fires"] = enriched_fires
            fj["total_count"] = len(enriched_fires)

        if fj.get("window_start_local"):
            y, m, d = map(int, fj["window_start_local"].split("-"))
            fj["window_start_jalali"] = format_jalali_date(y, m, d)

        if fj.get("window_end_local"):
            y, m, d = map(int, fj["window_end_local"].split("-"))
            fj["window_end_jalali"] = format_jalali_date(y, m, d)

        if fj.get("updated_at_local"):
            try:
                dt = datetime.fromisoformat(fj["updated_at_local"])
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=TEHRAN_TZ)
                else:
                    dt = dt.astimezone(TEHRAN_TZ)
                fj["updated_at_jalali"] = f"{format_jalali_date(dt.year, dt.month, dt.day)} {format_jalali_time(dt.hour, dt.minute)}"
            except Exception as e:
                print(f"FATAL: parsing updated_at_local in fires.json: {e}", file=sys.stderr)
                sys.exit(1)

        pending_updates[fires_path] = fj

    print(f"Validation successful. Verified {total_records_checked} total records across {len(pending_updates)} files.")

    # --- Phase 2: فاز ذخیره‌سازی با پشتیبان‌گیری و قابلیت Rollback ---
    print("\n=== Phase 2: Transactional Atomic Persistence ===")
    backup_dir = Path(tempfile.mkdtemp(prefix="fars_fire_mig_bak_"))
    backed_up_files = []
    written_files = []

    try:
        # ایجاد نسخه پشتیبان
        for target_path in pending_updates.keys():
            if target_path.exists():
                rel_path = target_path.name
                dest = backup_dir / rel_path
                shutil.copy2(target_path, dest)
                backed_up_files.append((target_path, dest))

        # نوشتن اتمیک فایل‌ها
        for target_path, content in pending_updates.items():
            temp_file = tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=target_path.parent,
                prefix="tmp_mig_",
                suffix=".json",
                delete=False
            )
            json.dump(content, temp_file, ensure_ascii=False, indent=2)
            temp_file.flush()
            os.fsync(temp_file.fileno())
            temp_file.close()

            os.replace(temp_file.name, target_path)
            written_files.append(target_path)

        print("All files updated successfully on disk.")

    except Exception as err:
        print(f"\nCRITICAL: Error during file write: {err}. Initiating rollback...", file=sys.stderr)
        for orig, backup in backed_up_files:
            try:
                shutil.copy2(backup, orig)
            except Exception as rb_err:
                print(f"Rollback failed for {orig}: {rb_err}", file=sys.stderr)
        sys.exit(1)

    finally:
        # پاک‌سازی دایرکتوری موقت پشتیبان
        if backup_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)

    print("\n================ Migration Summary ================")
    print(f"Archive files migrated: {len(archive_paths)}")
    print(f"Main fires.json migrated: {'Yes' if fires_path in pending_updates else 'No'}")
    print(f"Total fire records verified and enriched: {total_records_checked}")
    print(f"Invalid records: {invalid_records_count}")
    print(f"Backed up files: {len(backed_up_files)}")
    print("Result: SUCCESS (Zero data loss, all Jalali fields generated)")


if __name__ == "__main__":
    migrate_all()
