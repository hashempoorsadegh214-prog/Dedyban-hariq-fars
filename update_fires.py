#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
دریافت کانون‌های حرارتی VIIRS برای استان فارس
- محدوده مستطیلی درخواست FIRMS به‌صورت خودکار از fars.json خوانده می‌شود.
- پس از دریافت، هر نقطه با هندسه دقیق استان فارس کنترل می‌شود.
- در صورت خطای هر منبع، fires.json قبلی حفظ می‌شود.
- خروجی فقط پس از اعتبارسنجی کامل، به‌صورت اتمیک جایگزین می‌شود.
"""

import csv
import io
import json
import math
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import requests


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
LOOKBACK_DAYS = 1
REQUEST_TIMEOUT = 60

REQUIRED_COLUMNS = {"latitude", "longitude"}


def load_fars_geometry():
    """بارگذاری هندسه استان از فایل GeoJSON موجود در مخزن."""
    if not BOUNDARY_FILE.is_file():
        raise RuntimeError(f"فایل مرز استان پیدا نشد: {BOUNDARY_FILE.name}")

    try:
        with BOUNDARY_FILE.open("r", encoding="utf-8") as file:
            geojson = json.load(file)
    except Exception as exc:
        raise RuntimeError(f"خواندن {BOUNDARY_FILE.name} ناموفق بود: {exc}") from exc

    geometries = []

    def collect_geometry(obj):
        if not isinstance(obj, dict):
            return

        obj_type = obj.get("type")

        if obj_type == "FeatureCollection":
            for feature in obj.get("features", []):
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
        raise RuntimeError("در fars.json هیچ هندسه Polygon یا MultiPolygon معتبری پیدا نشد.")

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
