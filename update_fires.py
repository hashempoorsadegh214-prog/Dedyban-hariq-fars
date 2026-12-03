#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
دریافت کانون‌های حرارتی VIIRS برای استان فارس

- محدوده درخواست FIRMS از فایل fars.json استخراج می‌شود.
- نقاط دریافتی با هندسه دقیق استان فارس فیلتر می‌شوند.
- بازه ۱۰ روزه در درخواست‌های حداکثر ۵ روزه دریافت می‌شود.
- در صورت خطای هر منبع، خروجی قبلی حفظ می‌شود.
- فایل خروجی پس از اعتبارسنجی کامل، به‌صورت اتمیک جایگزین می‌شود.
"""

import csv
import io
import json
import math
import os
import sys
import tempfile
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests


# ---------------------------------------------------------
# تنظیمات
# ---------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent

BOUNDARY_FILE = BASE_DIR / "fars.json"
OUTPUT_FILE = BASE_DIR / "fires.json"

MAP_KEY = os.environ.get("FIRMS_MAP_KEY", "").strip()

SOURCES = [
    "VIIRS_NOAA20_NRT",
    "VIIRS_NOAA21_NRT",
    "VIIRS_SNPP_NRT",
]

API_BASE = "https://firms.modaps.eosdis.nasa.gov/api/area/csv"

LOOKBACK_DAYS = 10
MAX_DAYS_PER_REQUEST = 5

REQUEST_TIMEOUT = 60

REQUIRED_COLUMNS = {"latitude", "longitude"}


# ---------------------------------------------------------
# خواندن مرز استان فارس
# ---------------------------------------------------------

def load_fars_geometry():
    """بارگذاری هندسه استان از فایل GeoJSON."""

    if not BOUNDARY_FILE.is_file():
        raise RuntimeError(
            f"فایل مرز استان پیدا نشد: {BOUNDARY_FILE.name}"
        )

    try:
        with BOUNDARY_FILE.open("r", encoding="utf-8") as file:
            geojson = json.load(file)

    except Exception as exc:
        raise RuntimeError(
            f"خواندن فایل مرز استان ناموفق بود: {exc}"
        ) from exc

    geometries = []

    def collect_geometry(obj):

        if not isinstance(obj, dict):
            return

        obj_type = obj.get("type")

        if obj_type == "FeatureCollection":

            for feature in obj.get("features", []):
                if isinstance(feature, dict):
                    collect_geometry(feature.get("geometry", {}))

        elif obj_type == "Feature":

            collect_geometry(obj.get("geometry", {}))

        elif obj_type == "GeometryCollection":

            for geometry in obj.get("geometries", []):
                collect_geometry(geometry)

        elif obj_type in ("Polygon", "MultiPolygon"):

            geometries.append(obj)

    collect_geometry(geojson)

    if not geometries:
        raise RuntimeError(
            "در fars.json هندسه Polygon یا MultiPolygon پیدا نشد."
        )

    polygons = []
    all_lons = []
    all_lats = []

    for geometry in geometries:

        if geometry["type"] == "Polygon":
            polygon_list = [geometry.get("coordinates", [])]

        else:
            polygon_list = geometry.get("coordinates", [])

        for polygon in polygon_list:

            if not polygon or not polygon[0]:
                continue

            rings = []

            for ring in polygon:

                clean_ring = []

                for coordinate in ring:

                    if not isinstance(coordinate, (list, tuple)):
                        continue

                    if len(coordinate) < 2:
                        continue

                    try:
                        lon = float(coordinate[0])
                        lat = float(coordinate[1])

                    except (TypeError, ValueError):
                        continue

                    if not (
                        math.isfinite(lon)
                        and math.isfinite(lat)
                    ):
                        continue

                    if not (-180 <= lon <= 180):
                        continue

                    if not (-90 <= lat <= 90):
                        continue

                    clean_ring.append((lon, lat))

                    all_lons.append(lon)
                    all_lats.append(lat)

                if len(clean_ring) >= 4:
                    rings.append(clean_ring)

            if rings:
                polygons.append(rings)

    if not polygons or not all_lons or not all_lats:
        raise RuntimeError(
            "هندسه معتبر و دارای مختصات قابل استفاده در fars.json وجود ندارد."
        )

    # گرد کردن BBOX به سمت بیرون برای جلوگیری از حذف نقاط مرزی
    west = math.floor(min(all_lons) * 10000) / 10000
    east = math.ceil(max(all_lons) * 10000) / 10000
    south = math.floor(min(all_lats) * 10000) / 10000
    north = math.ceil(max(all_lats) * 10000) / 10000

    bbox = f"{west:.4f},{south:.4f},{east:.4f},{north:.4f}"

    print(f"[FARS] Boundary loaded: {len(polygons)} polygon(s)")
    print(f"[FARS] FIRMS bounding box: {bbox}")

    return polygons, bbox


# ---------------------------------------------------------
# بررسی قرارگیری نقطه در حلقه
# ---------------------------------------------------------

def point_on_segment(lon, lat, a, b, epsilon=1e-10):
    """بررسی قرارگیری نقطه روی یک قطعه خط."""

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

    if dot - length_squared > epsilon:
        return False

    return True


def point_in_ring(lon, lat, ring):
    """الگوریتم Ray Casting برای بررسی نقطه در حلقه."""

    inside = False

    count = len(ring)

    if count < 4:
        return False

    for index in range(count):

        x1, y1 = ring[index]
        x2, y2 = ring[(index + 1) % count]

        if point_on_segment(
            lon, lat,
            (x1, y1),
            (x2, y2)
        ):
            return True

        intersects = (
            (y1 > lat) != (y2 > lat)
        )

        if intersects:

            denominator = y2 - y1

            if denominator == 0:
                continue

            crossing_lon = (
                x1
                + (lat - y1)
                * (x2 - x1)
                / denominator
            )

            if lon < crossing_lon:
                inside = not inside

    return inside


# ---------------------------------------------------------
# بررسی قرارگیری نقطه در استان
# ---------------------------------------------------------

def point_in_fars(lon, lat, polygons):
    """
    بررسی نقطه در Polygon یا MultiPolygon.
    حلقه اول پوسته و حلقه‌های بعدی حفره هستند.
    """

    for polygon in polygons:

        if not polygon:
            continue

        exterior = polygon[0]

        if not point_in_ring(lon, lat, exterior):
            continue

        inside_hole = False

        for hole in polygon[1:]:

            if point_in_ring(lon, lat, hole):
                inside_hole = True
                break

        if not inside_hole:
            return True

    return False


# ---------------------------------------------------------
# دریافت داده از FIRMS
# ---------------------------------------------------------

def fetch_source(source, bbox):
    """
    دریافت داده یک منبع ماهواره‌ای.

    محدودیت FIRMS:
    حداکثر ۵ روز در هر درخواست.

    برای دریافت ۱۰ روز:
    درخواست اول: ۵ روز اخیر
    درخواست دوم: ۵ روز قبل از آن
    """

    if LOOKBACK_DAYS < 1:
        raise RuntimeError(
            "LOOKBACK_DAYS باید حداقل یک روز باشد."
        )

    if MAX_DAYS_PER_REQUEST > 5:
        raise RuntimeError(
            "حداکثر بازه مجاز هر درخواست FIRMS پنج روز است."
        )

    all_rows = []
    column_map = None

    today_utc = datetime.now(timezone.utc).date()

    remaining_days = LOOKBACK_DAYS

    # اولین درخواست، جدیدترین روزها را دریافت می‌کند.
    first_request = True

    while remaining_days > 0:

        chunk_days = min(
            MAX_DAYS_PER_REQUEST,
            remaining_days
        )

        start_date = (
            today_utc
            - timedelta(days=LOOKBACK_DAYS - remaining_days)
            - timedelta(days=chunk_days - 1)
        )

        if first_request:

            # دریافت جدیدترین بازه بدون تعیین تاریخ
            url = (
                f"{API_BASE}/"
                f"{MAP_KEY}/"
                f"{source}/"
                f"{bbox}/"
                f"{chunk_days}"
            )

            request_description = (
                f"latest {chunk_days} days"
            )

        else:

            # دریافت بازه‌های قدیمی‌تر با تاریخ شروع مشخص
            url = (
                f"{API_BASE}/"
                f"{MAP_KEY}/"
                f"{source}/"
                f"{bbox}/"
                f"{chunk_days}/"
                f"{start_date.isoformat()}"
            )

            end_date = start_date + timedelta(
                days=chunk_days - 1
            )

            request_description = (
                f"{start_date} to {end_date}"
            )

        print(
            f"[FIRMS] Requesting {source}: "
            f"{request_description}"
        )

        try:

            response = requests.get(
                url,
                timeout=REQUEST_TIMEOUT
            )

            response.raise_for_status()

        except requests.RequestException as exc:

            raise RuntimeError(
                f"دریافت داده از {source} "
                f"برای بازه {request_description} "
                f"ناموفق بود: {exc}"
            ) from exc

        content = response.text.strip()

        if not content:
            raise RuntimeError(
                f"پاسخ {source} برای "
                f"{request_description} خالی است."
            )

        if content.lower().startswith(
            ("error", "invalid", "unauthorized")
        ):
            raise RuntimeError(
                f"خطای API در {source}: {content[:300]}"
            )

        try:

            reader = csv.DictReader(
                io.StringIO(content)
            )

            if not reader.fieldnames:
                raise RuntimeError(
                    f"CSV منبع {source} فاقد header است."
                )

            # استانداردسازی نام ستون‌ها
            current_columns = {
                name.strip().lstrip("\ufeff").lower(): name
                for name in reader.fieldnames
                if name
            }

            if not REQUIRED_COLUMNS.issubset(
                current_columns.keys()
            ):
                raise RuntimeError(
                    f"ستون‌های latitude و longitude "
                    f"در {source} وجود ندارند."
                )

            # نگاشت استاندارد برای همه درخواست‌ها
            normalized_column_map = {
                name: name
                for name in current_columns
            }

            if column_map is None:

                column_map = normalized_column_map

            elif set(column_map) != set(normalized_column_map):

                raise RuntimeError(
                    f"ساختار ستون‌های CSV در درخواست‌های "
                    f"{source} یکسان نیست."
                )

            # تبدیل نام ستون‌های CSV به نام استاندارد
            rows = []

            for raw_row in reader:

                normalized_row = {}

                for standard_name, original_name in current_columns.items():

                    normalized_row[standard_name] = (
                        raw_row.get(original_name, "")
                    )

                rows.append(normalized_row)

        except csv.Error as exc:

            raise RuntimeError(
                f"خواندن CSV منبع {source} ناموفق بود: {exc}"
            ) from exc

        all_rows.extend(rows)

        print(
            f"[FIRMS] {source}: "
            f"{len(rows)} records in this request"
        )

        remaining_days -= chunk_days
        first_request = False

    print(
        f"[FIRMS] {source}: "
        f"{len(all_rows)} total raw records "
        f"for {LOOKBACK_DAYS} days"
    )

    return all_rows, column_map


# ---------------------------------------------------------
# پردازش داده‌ها
# ---------------------------------------------------------

def process_fires(polygons, bbox):
    """دریافت منابع و استخراج نقاط معتبر داخل فارس."""

    all_fires = []

    for source in SOURCES:

        rows, column_map = fetch_source(
            source,
            bbox
        )

        valid_coordinates = 0
        source_fires = []

        for row in rows:

            try:

                lat = float(
                    row[column_map["latitude"]]
                )

                lon = float(
                    row[column_map["longitude"]]
                )

            except (KeyError, TypeError, ValueError):
                continue

            if not (
                math.isfinite(lat)
                and math.isfinite(lon)
            ):
                continue

            if not (
                -90 <= lat <= 90
                and -180 <= lon <= 180
            ):
                continue

            valid_coordinates += 1

            if not point_in_fars(
                lon,
                lat,
                polygons
            ):
                continue

            brightness = 0.0

            for brightness_column in (
                "bright_ti4",
                "bright_ti5",
                "brightness"
            ):

                original_column = column_map.get(
                    brightness_column
                )

                if original_column:

                    try:

                        brightness = float(
                            row.get(original_column, 0) or 0
                        )

                        if not math.isfinite(brightness):
                            brightness = 0.0

                    except (TypeError, ValueError):
                        brightness = 0.0

                    break

            confidence_column = column_map.get(
                "confidence"
            )

            date_column = column_map.get(
                "acq_date"
            )

            time_column = column_map.get(
                "acq_time"
            )

            source_fires.append({

                "lat": round(lat, 4),

                "lng": round(lon, 4),

                "brightness": brightness,

                "confidence": str(
                    row.get(confidence_column, "nominal")
                    if confidence_column
                    else "nominal"
                ),

                "acq_date": str(
                    row.get(date_column, "")
                    if date_column
                    else ""
                ),

                "acq_time": str(
                    row.get(time_column, "")
                    if time_column
                    else ""
                ).zfill(4),

                "satellite": source.split("_")[1]

            })

        if rows and valid_coordinates == 0:
            raise RuntimeError(
                f"هیچ مختصات معتبری از {source} دریافت نشد."
            )

        print(
            f"[FIRMS] {source}: "
            f"{len(source_fires)} points inside Fars"
        )

        all_fires.extend(source_fires)

    return all_fires


# ---------------------------------------------------------
# اعتبارسنجی خروجی
# ---------------------------------------------------------

def validate_payload(payload):
    """کنترل ساختار و مقادیر خروجی پیش از ذخیره."""

    if not isinstance(payload, dict):
        raise RuntimeError("ساختار خروجی JSON معتبر نیست.")

    required_keys = {
        "updated_at_utc",
        "total_count",
        "fires"
    }

    if not required_keys.issubset(payload):
        raise RuntimeError("فیلدهای اصلی خروجی ناقص هستند.")

    fires = payload["fires"]

    if not isinstance(fires, list):
        raise RuntimeError("فیلد fires باید یک فهرست باشد.")

    if payload["total_count"] != len(fires):
        raise RuntimeError("تعداد نقاط با total_count برابر نیست.")

    for fire in fires:

        if not isinstance(fire, dict):
            raise RuntimeError("یک رکورد آتش‌سوزی نامعتبر است.")

        for key in (
            "lat",
            "lng",
            "brightness",
            "confidence",
            "acq_date",
            "acq_time",
            "satellite"
        ):

            if key not in fire:
                raise RuntimeError(
                    f"فیلد {key} در یکی از رکوردها وجود ندارد."
                )

        lat = float(fire["lat"])
        lon = float(fire["lng"])

        if not (
            math.isfinite(lat)
            and math.isfinite(lon)
        ):
            raise RuntimeError("مختصات غیرمعتبر در خروجی وجود دارد.")

        if not (
            -90 <= lat <= 90
            and -180 <= lon <= 180
        ):
            raise RuntimeError("مختصات خارج از محدوده جغرافیایی است.")


# ---------------------------------------------------------
# ذخیره امن و اتمیک
# ---------------------------------------------------------

def save_payload(payload):
    """ذخیره موقت، اعتبارسنجی و جایگزینی اتمیک فایل خروجی."""

    validate_payload(payload)

    temporary_path = None

    try:

        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=BASE_DIR,
            prefix="fires_",
            suffix=".tmp",
            delete=False
        ) as temporary_file:

            temporary_path = Path(
                temporary_file.name
            )

            json.dump(
                payload,
                temporary_file,
                ensure_ascii=False,
                indent=2
            )

            temporary_file.flush()
            os.fsync(temporary_file.fileno())

        # بررسی مجدد فایل نوشته‌شده
        with temporary_path.open(
            "r",
            encoding="utf-8"
        ) as file:

            checked_payload = json.load(file)

        validate_payload(checked_payload)

        # جایگزینی اتمیک؛ فایل قبلی تا این لحظه حفظ می‌شود
        os.replace(
            temporary_path,
            OUTPUT_FILE
        )

        print(
            "[FARS] fires.json successfully updated."
        )

    finally:

        if (
            temporary_path
            and temporary_path.exists()
        ):

            try:
                temporary_path.unlink()
            except OSError:
                pass


# ---------------------------------------------------------
# اجرای اصلی
# ---------------------------------------------------------

def main():

    if not MAP_KEY:

        raise RuntimeError(
            "متغیر محرمانه FIRMS_MAP_KEY تنظیم نشده است."
        )

    print("[FARS] Starting fire data update...")

    print(
        f"[FARS] Requested observation window: "
        f"{LOOKBACK_DAYS} days"
    )

    polygons, bbox = load_fars_geometry()

    fires = process_fires(
        polygons,
        bbox
    )

    print(
        f"[FARS] Total valid fire points: {len(fires)}"
    )

    payload = {

        "updated_at_utc": datetime.now(
            timezone.utc
        ).strftime("%Y-%m-%d %H:%M:%S UTC"),

        "total_count": len(fires),

        "fires": fires

    }

    save_payload(payload)

    print("[FARS] Update completed successfully.")


if __name__ == "__main__":

    try:
        main()

    except Exception as exc:

        print(
            f"[FARS ERROR] {exc}",
            file=sys.stderr
        )

        sys.exit(1)
