#!/usr/bin/env python3
"""Agitlytics EIA refined-products expansion: weekly PADD and daily spot.

Run at repo root with EIA_API_KEY in environment:
  python scripts/update_eia_refined_expansion.py --mode regional
  python scripts/update_eia_refined_expansion.py --mode spot

The existing weekly supply/demand downloader is deliberately not modified.
No credentials are printed or stored in output.
"""
from __future__ import annotations
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

REPO_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = REPO_ROOT / "data"
API_BASE = "https://api.eia.gov/v2"
TEMP_CODES = (429, 500, 502, 503, 504)
PADD_NAMES = {1: "East Coast", 2: "Midwest", 3: "Gulf Coast", 4: "Rocky Mountain", 5: "West Coast"}


def regional_definitions():
    out = {}
    for n, name in PADD_NAMES.items():
        pairs = {
            "utilization": (f"W_NA_YUP_R{n}0_PER", "percent", "Refinery operable utilization"),
            "crude_inputs": (f"WCRRIP{n}2", "million barrels per day", "Refinery crude inputs"),
            "gasoline_production": (f"WGFRPP{n}2", "million barrels per day", "Refiner/blender finished gasoline net production"),
            "distillate_production": (f"WDIRPP{n}2", "million barrels per day", "Refiner/blender distillate net production"),
            "jet_production": (f"WKJRPP{n}2", "million barrels per day", "Refiner/blender kerosene-type jet fuel net production"),
            "gasoline_imports": (f"WGTIM_R{n}0-Z00_2", "million barrels per day", "Imports of total motor gasoline"),
            "distillate_imports": (f"WDIIM_R{n}0-Z00_2", "million barrels per day", "Imports of distillate fuel oil"),
            "jet_imports": (f"WKJIM_R{n}0-Z00_2", "million barrels per day", "Imports of kerosene-type jet fuel"),
        }
        for metric, (code, unit, description) in pairs.items():
            key = f"padd{n}_{metric}"
            out[key] = {"code": code, "series_id": f"PET.{code}.W", "unit": unit,
                        "name": f"PADD {n} {name}: {description}", "padd": n,
                        "metric": metric, "frequency": "weekly"}
    return out


def spot_definitions():
    # The California grades are explicitly NOT fungible with the Gulf/NY grades.
    return {
        "gas_gc": ("EER_EPMRU_PF4_RGC_DPG", "Gasoline", "Gulf Coast", "Conventional regular FOB"),
        "gas_ny": ("EER_EPMRU_PF4_Y35NY_DPG", "Gasoline", "New York Harbor", "Conventional regular FOB"),
        "gas_la": ("EER_EPMRR_PF4_Y05LA_DPG", "Gasoline", "Los Angeles", "Reformulated RBOB regular"),
        "diesel_gc": ("EER_EPD2DXL0_PF4_RGC_DPG", "Diesel", "Gulf Coast", "ULSD No. 2"),
        "diesel_ny": ("EER_EPD2DXL0_PF4_Y35NY_DPG", "Diesel", "New York Harbor", "ULSD No. 2"),
        "diesel_la": ("EER_EPD2DC_PF4_Y05LA_DPG", "Diesel", "Los Angeles", "ULSD CARB (different specification)"),
        "jet_gc": ("EER_EPJK_PF4_RGC_DPG", "Jet fuel", "Gulf Coast", "Kerosene-type jet fuel FOB"),
    }


def request_json(url, params, *, attempts=5):
    url = url + "?" + urlencode(params, doseq=True)
    for attempt in range(attempts):
        try:
            req = Request(url, headers={"Accept": "application/json", "User-Agent": "Agitlytics-Refined-Products-Research/1.0"})
            with urlopen(req, timeout=55) as resp:
                return json.load(resp)
        except HTTPError as exc:
            if exc.code not in TEMP_CODES or attempt == attempts - 1:
                # Deliberately avoid repr(exc) or exc.url: URL contains private API key.
                raise RuntimeError(f"HTTP {exc.code}") from None
            delay = min(50, 2 ** (attempt + 1))
            print(f"Temporary EIA HTTP {exc.code}; retrying in {delay}s", flush=True)
            time.sleep(delay)
        except (URLError, TimeoutError, OSError):
            if attempt == attempts - 1:
                raise RuntimeError("EIA network timeout/connection failure") from None
            time.sleep(min(50, 2 ** (attempt + 1)))
    raise RuntimeError("EIA request exhausted retry budget")


def normalize_rows(payload, *, unit, frequency, code):
    if payload.get("error"):
        raise RuntimeError("EIA returned an error payload")
    response = payload.get("response", {})
    rows = response.get("data") or []
    if not isinstance(rows, list):
        raise RuntimeError("EIA response.data not a list")
    normalized = {}
    for row in rows:
        period = str(row.get("period") or "")
        valid_date = bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", period))
        if not valid_date:
            continue
        if str(row.get("series", code)).upper() != code.upper():
            continue
        try:
            value = float(row["value"])
        except (ValueError, KeyError, TypeError):
            continue
        if not (float("-inf") < value < float("inf")):
            continue
        if unit == "million barrels per day":
            value /= 1000
        normalized[period] = {"date": period, "value": round(value, 5)}
    return [normalized[k] for k in sorted(normalized)]


def fetch_regional(api_key, spec):
    payload = request_json(f"{API_BASE}/seriesid/{spec['series_id']}", {"api_key": api_key, "length": 5000})
    return normalize_rows(payload, unit=spec["unit"], frequency="weekly", code=spec["code"])


def fetch_spot(api_key, code):
    params = {"api_key": api_key, "frequency": "daily", "data[0]": "value",
              "facets[series][]": code, "sort[0][column]": "period",
              "sort[0][direction]": "desc", "length": 5000, "offset": 0}
    payload = request_json(f"{API_BASE}/petroleum/pri/spt/data/", params)
    return normalize_rows(payload, unit="dollars per gallon", frequency="daily", code=code)


def run(mode):
    api_key = os.environ.get("EIA_API_KEY", "").strip()
    if len(api_key) < 10 or api_key.upper().startswith("YOUR"):
        print("ERROR: GitHub secret EIA_API_KEY is unset or contains placeholder text", file=sys.stderr)
        return 2
    regional = mode == "regional"
    outfile = DATA_DIR / ("eia-refined-regional-weekly.json" if regional else "eia-refined-spot-daily.json")
    previous = {}
    if outfile.exists():
        try:
            previous = json.loads(outfile.read_text(encoding="utf-8")).get("series", {})
        except (OSError, ValueError):
            print("Warning: could not read previous JSON; regenerating", flush=True)
    output = {}
    failures = []
    specs = regional_definitions() if regional else spot_definitions()
    for key, spec in specs.items():
        code = spec["code"] if regional else spec[0]
        print(f"Fetching {mode} {key} / {code}", flush=True)
        try:
            rows = fetch_regional(api_key, spec) if regional else fetch_spot(api_key, code)
            if not rows:
                raise RuntimeError("No valid observations returned")
            previous_rows = previous.get(key, {}).get("data") or []
            if previous_rows and previous_rows[-1].get("date", "") > rows[-1]["date"]:
                print("  Keeping more recent previously published data", flush=True)
                output[key] = previous[key]
                continue
            if regional:
                output[key] = {"name": spec["name"], "series_id": spec["series_id"],
                               "unit": spec["unit"], "padd": spec["padd"], "metric": spec["metric"], "data": rows}
            else:
                code, product, area, grade = spec
                output[key] = {"name": f"{area} {grade}", "series_id": f"PET.{code}.D",
                               "unit": "dollars per gallon", "product": product, "region": area,
                               "specification": grade, "data": rows}
            print(f"  {len(rows)} observations; newest {rows[-1]['date']}", flush=True)
        except RuntimeError as exc:
            failures.append({"key": key, "reason": str(exc)})
            print(f"  WARNING {key}: {exc}", flush=True)
            if key in previous and previous[key].get("data"):
                output[key] = previous[key]
                print("  Retained cached observations for this series", flush=True)
        time.sleep(0.2)
    if not output:
        print("ERROR: no usable EIA series, refusing to overwrite existing data", file=sys.stderr)
        return 1
    newest = max((x["data"][-1]["date"] for x in output.values() if x.get("data")), default=None)
    body = {"source": "U.S. Energy Information Administration", "frequency": "weekly" if regional else "daily",
            "retrieved_utc": datetime.now(timezone.utc).isoformat(), "latest_date": newest,
            "series": output, "failed_series": failures,
            "note": ("Weekly regional exports are not in this dataset; EIA's PADD export statistics are monthly. "
                     "Weekly imports reflect foreign arrivals by PADD; production is net production."
                    if regional else "Source is EIA-published third-party wholesale spot benchmarks, not OPIS physical assessments. "
                    "Gulf Coast and NY Harbor conventional gasoline are matched; LA RBOB is a distinct grade. "
                    "Gulf Coast and NY Harbor ULSD are matched; LA CARB ULSD is a distinct grade.")}
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    temp = outfile.with_suffix(".tmp")
    temp.write_text(json.dumps(body, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
    temp.replace(outfile)
    print(f"Wrote {outfile.relative_to(REPO_ROOT)} — {len(output)}/{len(specs)} series; {len(failures)} retrieval failures", flush=True)
    # If one series fails, leave the previously successful ones usable and report it in JSON.
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("regional", "spot"), required=True)
    args = parser.parse_args()
    raise SystemExit(run(args.mode))
