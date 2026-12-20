#!/usr/bin/env python3
"""Download EIA monthly finished gasoline, distillate and jet fuel exports by PADD.

Produces data/eia-refined-regional-monthly.json for the Agitlytics refined-products
monitor. Existing weekly EIA data files/workflows are not touched.

The 15 source series are EIA monthly exports in THOUSAND BARRELS PER DAY:
  PET.MGFEXP12.M through PET.MGFEXP52.M (finished motor gasoline)
  PET.MDIEXP12.M through PET.MDIEXP52.M (distillate fuel oil)
  PET.MKJEXP12.M through PET.MKJEXP52.M (kerosene-type jet fuel)
We convert k bbl/day to million bbl/day by dividing by 1000.

EIA sometimes suppresses or does not publish small PADD-level figures. Missing
observations remain missing; they must NOT be treated as zero.
"""
from __future__ import annotations

import json
import math
import os
from datetime import datetime, timezone
from pathlib import Path
import re
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "data" / "eia-refined-regional-monthly.json"
BASE = "https://api.eia.gov/v2/seriesid/"
PADD_NAMES = {1: "East Coast", 2: "Midwest", 3: "Gulf Coast",
              4: "Rocky Mountain", 5: "West Coast"}
PRODUCTS = {
    "gasoline": ("MGFEXP", "Finished motor gasoline exports"),
    "distillate": ("MDIEXP", "Distillate fuel oil exports"),
    "jet": ("MKJEXP", "Kerosene-type jet fuel exports"),
}
RETRYABLE = {429, 500, 502, 503, 504}


def series_definitions():
    """Generate product/PADD keys expected by the dashboard."""
    out = {}
    for product, (prefix, description) in PRODUCTS.items():
        for n, region in PADD_NAMES.items():
            code = f"{prefix}{n}2"
            key = f"padd{n}_{product}_exports"
            out[key] = {
                "code": code,
                "series_id": f"PET.{code}.M",
                "metric": f"{product}_exports",
                "padd": n,
                "name": f"PADD {n} — {region}: {description}",
                "unit": "million barrels per day",
                "source_unit": "thousand barrels per day",
            }
    return out


def load_eia_json(series_id: str, api_key: str, attempts: int = 5):
    # Never log the full URL because it contains the API key.
    params = {"api_key": api_key, "length": 5000}
    url = BASE + series_id + "?" + urlencode(params)
    for attempt in range(attempts):
        try:
            req = Request(url, headers={"Accept": "application/json",
                                        "User-Agent": "Agitlytics-PADD-Monthly-Exports/1.0"})
            with urlopen(req, timeout=50) as response:
                return json.load(response)
        except HTTPError as err:
            if err.code not in RETRYABLE or attempt == attempts - 1:
                raise RuntimeError(f"EIA HTTP {err.code} for {series_id}") from None
            wait = min(48, 2 ** (attempt + 1))
            print(f"  Temporary EIA HTTP {err.code}; retrying in {wait}s", flush=True)
            time.sleep(wait)
        except (URLError, TimeoutError, OSError):
            if attempt == attempts - 1:
                raise RuntimeError(f"EIA network error for {series_id}") from None
            wait = min(48, 2 ** (attempt + 1))
            print(f"  EIA connection issue; retrying in {wait}s", flush=True)
            time.sleep(wait)
    raise RuntimeError("Retry budget exhausted")


def parse_rows(payload):
    """Convert monthly rate data to date/value rows used by the browser.

    The month is represented by its first calendar day, e.g. 2026-09 ->
    2026-09-01, for compatibility with the existing date-range controls.
    This is a *monthly rate*, not a daily observation on September 1.
    """
    if payload.get("error"):
        raise RuntimeError("EIA returned an API error payload")
    raw = payload.get("response", {}).get("data")
    if not isinstance(raw, list):
        raise RuntimeError("EIA returned no response.data array")
    result = {}
    for row in raw:
        period = str(row.get("period") or "")
        if re.fullmatch(r"\d{4}-\d{2}", period):
            period += "-01"
        elif not re.fullmatch(r"\d{4}-\d{2}-\d{2}", period):
            continue
        try:
            value = float(row["value"])
        except (KeyError, TypeError, ValueError):
            continue
        if not math.isfinite(value):
            continue
        # Explicit 0 is a valid observation. NA, blank, and W are omitted.
        result[period] = {"date": period, "value": round(value / 1000.0, 5)}
    return [result[d] for d in sorted(result)]


def run():
    api_key = os.environ.get("EIA_API_KEY", "").strip()
    if len(api_key) < 10 or api_key.upper().startswith("YOUR"):
        print("ERROR: EIA_API_KEY is not configured", file=sys.stderr)
        return 2

    specs = series_definitions()
    previous = {}
    if OUTPUT.exists():
        try:
            previous = json.loads(OUTPUT.read_text(encoding="utf-8")).get("series", {})
        except (OSError, ValueError, TypeError):
            print("WARNING: Unable to read cached export series; starting fresh")

    series = {}
    failed = []
    for key, spec in specs.items():
        print(f"Retrieving {key} [{spec['series_id']}]", flush=True)
        try:
            payload = load_eia_json(spec["series_id"], api_key)
            rows = parse_rows(payload)
            if not rows:
                raise RuntimeError("No usable monthly observations")
            old = previous.get(key, {})
            old_rows = old.get("data") or []
            if (old.get("series_id") == spec["series_id"] and old_rows and
                    old_rows[-1].get("date", "") > rows[-1]["date"]):
                print(f"  Keeping newer cached series through {old_rows[-1]['date']}")
                series[key] = old
            else:
                series[key] = {**spec, "frequency": "monthly", "data": rows}
                print(f"  {len(rows)} months; latest {rows[-1]['date']} = {rows[-1]['value']:.5f} MMbbl/d")
        except RuntimeError as err:
            failed.append({"key": key, "reason": str(err)})
            old = previous.get(key, {})
            if old.get("series_id") == spec["series_id"] and old.get("data"):
                series[key] = old
                print(f"  WARNING: {err}; retained cached series")
            else:
                print(f"  WARNING: {err}; missing series stays unavailable")
        time.sleep(0.15)

    if not series:
        print("ERROR: No monthly export series available; old JSON left untouched", file=sys.stderr)
        return 1

    # Alert rather than silently publishing partial first-run data when all
    # five series of a product were unavailable.
    for product in PRODUCTS:
        if not any(k.endswith(f"_{product}_exports") for k in series):
            print(f"ERROR: No {product} export data were retrieved", file=sys.stderr)
            return 1

    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "source": "U.S. Energy Information Administration — Petroleum Supply Monthly",
        "frequency": "monthly",
        "retrieved_utc": datetime.now(timezone.utc).isoformat(),
        "latest_date": max((v["data"][-1]["date"] for v in series.values() if v.get("data")), default=None),
        "units": "million barrels per day (monthly average)",
        "note": "Finished motor gasoline excludes blending components. Regional PADD exports are monthly, not weekly. Missing or withheld observations are not zero.",
        "series": series,
        "failed_series": failed,
    }
    temp = OUTPUT.with_suffix(".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    temp.replace(OUTPUT)
    print(f"Saved {OUTPUT} with {len(series)}/{len(specs)} PADD series; {len(failed)} retrieval failures")
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
