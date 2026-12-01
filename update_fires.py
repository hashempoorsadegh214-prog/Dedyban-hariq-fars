import os
import io
import json
import requests
import pandas as pd
from datetime import datetime, timezone

# محدوده تقریبی استان فارس (غرب، جنوب، شرق، شمال)
FARS_BBOX = "50.0,27.0,56.0,31.8"

# کلید FIRMS از متغیرهای محرمانه گیت‌هاب خوانده می‌شود
MAP_KEY = os.environ.get("FIRMS_MAP_KEY", "").strip()

# منابع داده: ۳ ماهواره‌ی فعال VIIRS با تفکیک ۳۷۵ متری
SOURCES = [
    "VIIRS_NOAA20_NRT",
    "VIIRS_NOAA21_NRT",
    "VIIRS_SNPP_NRT"
]

def fetch_viirs_data():
    if not MAP_KEY:
        print("Error: FIRMS_MAP_KEY is not set!")
        return []

    all_fires = []
    
    for src in SOURCES:
        url = f"https://firms.modaps.eosdis.nasa.gov/api/area/csv/{MAP_KEY}/{src}/{FARS_BBOX}/1"
        try:
            print(f"Fetching from {src}...")
            resp = requests.get(url, timeout=30)
            if resp.status_code == 200 and "latitude" in resp.text:
                df = pd.read_csv(io.StringIO(resp.text))
                # فیلتر یا ساده‌سازی ستون‌های مورد نیاز
                for _, row in df.iterrows():
                    all_fires.append({
                        "lat": round(float(row["latitude"]), 4),
                        "lng": round(float(row["longitude"]), 4),
                        "brightness": float(row.get("bright_ti4", 0)),
                        "confidence": str(row.get("confidence", "nominal")),
                        "acq_date": str(row.get("acq_date", "")),
                        "acq_time": str(row.get("acq_time", "")).zfill(4),
                        "satellite": src.split("_")[1]
                    })
            else:
                print(f"No data or error from {src}: Status {resp.status_code}")
        except Exception as e:
            print(f"Request failed for {src}: {e}")

    return all_fires

def main():
    fires = fetch_viirs_data()
    print(f"Total fire points detected in Fars: {len(fires)}")
    
    data_payload = {
        "updated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "total_count": len(fires),
        "fires": fires
    }
    
    with open("fires.json", "w", encoding="utf-8") as f:
        json.dump(data_payload, f, ensure_ascii=False, indent=2)
    print("fires.json successfully generated.")

if __name__ == "__main__":
    main()
