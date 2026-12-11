#!/usr/bin/env python3
"""
Solcast forecast logger - records what Solcast (and Open-Meteo) predicted for your roof each night,
so it can later be compared with what the system actually generated.

It never changes anything on the battery or inverter.

Each run (nightly at 9 pm Brisbane via GitHub Actions) appends to:
  data/forecast_daily.csv          one row per (run date, target date): Solcast p10 / median / p90 daily kWh
                                   (clipped at the inverter AC limit), plus the Open-Meteo estimate
  data/forecast_halfhourly.csv     every 30-min Solcast value for tomorrow (for hour-by-hour comparison)
  data/solcast_estimated_actuals.csv  Solcast's own satellite estimate of what the roof made on past days
  data/alphaess_actuals.csv        daily PV / grid / battery energy from AlphaESS (read-only, optional)

Secrets (GitHub > Settings > Secrets and variables > Actions):
  SOLCAST_API_KEY, SOLCAST_RESOURCE_IDS              required
  ALPHAESS_APP_ID, ALPHAESS_APP_SECRET, ALPHAESS_SYS_SN   optional (for alphaess_actuals.csv)

Solcast calls per run: 1 (forecast) + 1 if solcast_estimated_actuals = true. Hobbyist limit is 10/day,
shared with anything else using the same API key.

Local use:
  SOLCAST_API_KEY=... SOLCAST_RESOURCE_IDS=... python forecast_logger.py
  python forecast_logger.py --solcast-file saved_forecast.json      # parse a saved download, no API call
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import datetime as dt
import json
import os
import sys
import tomllib
import urllib.parse
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
FIELDS = ("pv_estimate10", "pv_estimate", "pv_estimate90")

DAILY_COLS = ["run_date", "run_time", "target_date", "lead_days",
              "solcast_p10_kwh", "solcast_p50_kwh", "solcast_p90_kwh",
              "solcast_p10_unclipped_kwh", "solcast_p50_unclipped_kwh", "solcast_p90_unclipped_kwh",
              "solcast_peak_p50_kw", "solcast_slots", "openmeteo_kwh"]
HH_COLS = ["run_date", "period_start", "p10_kw", "p50_kw", "p90_kw"]
EA_COLS = ["date", "solcast_est_actual_kwh", "solcast_est_actual_unclipped_kwh", "slots", "logged_on"]
AE_COLS = ["date", "pv_kwh", "grid_import_kwh", "feed_in_kwh", "batt_charge_kwh", "batt_discharge_kwh",
           "grid_charge_kwh", "ev_kwh", "logged_on"]
AE_MAP = {"pv_kwh": "epv", "grid_import_kwh": "eInput", "feed_in_kwh": "eOutput", "batt_charge_kwh": "eCharge",
          "batt_discharge_kwh": "eDischarge", "grid_charge_kwh": "eGridCharge", "ev_kwh": "eChargingPile"}


# ---------------------------------------------------------------- helpers
def load_config(path: Path) -> dict:
    with open(path, "rb") as f:
        return tomllib.load(f)


def http_json(url: str, headers: dict | None = None, timeout: int = 30):
    req = urllib.request.Request(url, headers={"User-Agent": "solcast-logger", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def read_rows(path: Path, key) -> dict:
    if not path.exists():
        return {}
    with open(path, newline="") as f:
        return {key(r): r for r in csv.DictReader(f)}


def write_rows(path: Path, cols: list[str], rows: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for k in sorted(rows):
            w.writerow({c: rows[k].get(c, "") for c in cols})


def r2(x: float) -> float:
    return round(x, 2)


# ---------------------------------------------------------------- Solcast
def solcast_periods(payload: dict, list_key: str, tz: ZoneInfo) -> list[tuple[dt.datetime, dict]]:
    """[(local period START, record)] from a Solcast forecasts / estimated_actuals response."""
    out = []
    for f in payload.get(list_key, []):
        end = dt.datetime.fromisoformat(_iso(f["period_end"])).astimezone(tz)
        mins = int(f.get("period", "PT30M").removeprefix("PT").removesuffix("M") or 30)
        out.append((end - dt.timedelta(minutes=mins), f | {"_hours": mins / 60}))
    return out


def _iso(s: str) -> str:
    # "2026-12-09T05:30:00.0000000Z" -> "2026-12-09T05:30:00+00:00"
    s = s.replace("Z", "")
    if "." in s:
        s = s.split(".")[0]
    return s + "+00:00" if "+" not in s[10:] else s


def solcast_fetch(kind: str) -> list[dict]:
    """kind = 'forecasts' or 'estimated_actuals'. Sums all resource IDs (split arrays)."""
    key = os.environ["SOLCAST_API_KEY"]
    ids = [s.strip() for s in os.environ["SOLCAST_RESOURCE_IDS"].split(",") if s.strip()]
    hours = 72 if kind == "forecasts" else 168
    return [http_json(f"https://api.solcast.com.au/rooftop_sites/{rid}/{kind}?format=json&hours={hours}",
                      headers={"Authorization": f"Bearer {key}"}) for rid in ids]


def combine(payloads: list[dict], list_key: str, tz: ZoneInfo) -> dict[dt.datetime, dict]:
    """Per-period sum across sites: {local period start: {field: kW, '_hours': h}}."""
    slots: dict[dt.datetime, dict] = {}
    for p in payloads:
        for start, f in solcast_periods(p, list_key, tz):
            s = slots.setdefault(start, {x: 0.0 for x in FIELDS} | {"_hours": f["_hours"]})
            for x in FIELDS:
                if f.get(x) is not None:
                    s[x] += float(f[x])
    return slots


def daily_totals(slots: dict, ac_limit: float) -> dict[str, dict]:
    days: dict[str, dict] = {}
    for start, s in slots.items():
        d = days.setdefault(start.date().isoformat(), {"slots": 0, "peak": 0.0} |
                            {f"{x}_c": 0.0 for x in FIELDS} | {f"{x}_u": 0.0 for x in FIELDS})
        d["slots"] += 1
        d["peak"] = max(d["peak"], s["pv_estimate"])
        for x in FIELDS:
            d[f"{x}_c"] += min(s[x], ac_limit) * s["_hours"]
            d[f"{x}_u"] += s[x] * s["_hours"]
    return days


# ---------------------------------------------------------------- Open-Meteo (free comparison)
def openmeteo_daily(cfg: dict, tz_name: str) -> dict[str, float]:
    s, a = cfg["site"], cfg["array"]
    az = ((a["azimuth_from_north_deg"] - 180 + 180) % 360) - 180      # Open-Meteo: 0=S, 90=W, -90=E
    q = {"latitude": s["latitude"], "longitude": s["longitude"], "hourly": "global_tilted_irradiance,temperature_2m",
         "tilt": a["tilt_deg"], "azimuth": az, "timezone": tz_name, "forecast_days": 4}
    h = http_json("https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode(q))["hourly"]
    out: dict[str, float] = {}
    for t, gti, temp in zip(h["time"], h["global_tilted_irradiance"], h["temperature_2m"]):
        if gti is None:
            continue
        hour_end = dt.datetime.fromisoformat(t)                        # value = mean of the preceding hour
        day = (hour_end - dt.timedelta(minutes=1)).date().isoformat()
        cell_t = (temp or 25) + gti / 800 * 25
        kw = gti / 1000 * a["kwp"] * a.get("performance_ratio", 0.8) * (1 - 0.004 * max(0, cell_t - 25))
        out[day] = out.get(day, 0.0) + min(kw, a["inverter_ac_limit_kw"])
    return out


# ---------------------------------------------------------------- AlphaESS (read-only)
async def alphaess_daily(days: list[str]) -> dict[str, dict]:
    from alphaess.alphaess import alphaess
    sn = os.environ["ALPHAESS_SYS_SN"]
    client = alphaess(os.environ["ALPHAESS_APP_ID"], os.environ["ALPHAESS_APP_SECRET"], raise_on_error=True)
    out = {}
    try:
        for i, d in enumerate(days):
            if i:
                await asyncio.sleep(11)                                # API asks for >=10 s between calls
            try:
                e = await client.getOneDateEnergyBySn(sn, d)
            except Exception as ex:
                print(f"WARNING: AlphaESS {d}: {ex}")
                continue
            if isinstance(e, list):
                e = e[0] if e else {}
            if e and e.get("epv") is not None:
                out[d] = {c: e.get(k, "") for c, k in AE_MAP.items()}
    finally:
        await client.close()
    return out


# ---------------------------------------------------------------- main
def log_forecast(cfg: dict, payloads: list[dict], now: dt.datetime, om: dict[str, float]) -> list[dict]:
    tz = now.tzinfo
    ac = cfg["array"]["inverter_ac_limit_kw"]
    slots = combine(payloads, "forecasts", tz)
    days = daily_totals(slots, ac)
    run_date = now.date()
    path = DATA / "forecast_daily.csv"
    rows = read_rows(path, lambda r: (r["run_date"], r["target_date"]))
    logged = []
    for lead in range(1, int(cfg["logging"].get("lead_days", 2)) + 1):
        td = (run_date + dt.timedelta(days=lead)).isoformat()
        d = days.get(td)
        if not d or d["slots"] < 40:                                   # need a (nearly) whole day
            print(f"WARNING: Solcast has only {d['slots'] if d else 0} periods for {td}; not logged")
            continue
        r = {"run_date": run_date.isoformat(), "run_time": now.strftime("%H:%M"), "target_date": td,
             "lead_days": lead,
             "solcast_p10_kwh": r2(d["pv_estimate10_c"]), "solcast_p50_kwh": r2(d["pv_estimate_c"]),
             "solcast_p90_kwh": r2(d["pv_estimate90_c"]),
             "solcast_p10_unclipped_kwh": r2(d["pv_estimate10_u"]), "solcast_p50_unclipped_kwh": r2(d["pv_estimate_u"]),
             "solcast_p90_unclipped_kwh": r2(d["pv_estimate90_u"]),
             "solcast_peak_p50_kw": r2(d["peak"]), "solcast_slots": d["slots"],
             "openmeteo_kwh": r2(om[td]) if td in om else ""}
        rows[(r["run_date"], td)] = r
        logged.append(r)
        print(f"Forecast for {td} (lead {lead}): p10 {r['solcast_p10_kwh']} | median {r['solcast_p50_kwh']} | "
              f"p90 {r['solcast_p90_kwh']} kWh | Open-Meteo {r['openmeteo_kwh'] or '-'} kWh")
    write_rows(path, DAILY_COLS, rows)

    if cfg["logging"].get("half_hourly", True):
        tomorrow = run_date + dt.timedelta(days=1)
        hp = DATA / "forecast_halfhourly.csv"
        hrows = read_rows(hp, lambda r: (r["run_date"], r["period_start"]))
        for start, s in slots.items():
            if start.date() == tomorrow:
                k = (run_date.isoformat(), start.strftime("%Y-%m-%d %H:%M"))
                hrows[k] = {"run_date": k[0], "period_start": k[1], "p10_kw": r2(s["pv_estimate10"]),
                            "p50_kw": r2(s["pv_estimate"]), "p90_kw": r2(s["pv_estimate90"])}
        write_rows(hp, HH_COLS, hrows)
    return logged


def log_estimated_actuals(cfg: dict, payloads: list[dict], now: dt.datetime) -> None:
    tz = now.tzinfo
    slots = combine(payloads, "estimated_actuals", tz)
    days = daily_totals(slots, cfg["array"]["inverter_ac_limit_kw"])
    path = DATA / "solcast_estimated_actuals.csv"
    rows = read_rows(path, lambda r: r["date"])
    for d, t in days.items():
        if d >= now.date().isoformat() or t["slots"] < 46:            # whole past days only
            continue
        rows[d] = {"date": d, "solcast_est_actual_kwh": r2(t["pv_estimate_c"]),
                   "solcast_est_actual_unclipped_kwh": r2(t["pv_estimate_u"]), "slots": t["slots"],
                   "logged_on": now.date().isoformat()}
    write_rows(path, EA_COLS, rows)
    print(f"Solcast estimated actuals: {len(days)} days received, {len(rows)} in log")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=str(HERE / "config.toml"))
    ap.add_argument("--solcast-file", help="parse a saved Solcast forecast JSON instead of calling the API")
    ap.add_argument("--now", help="pretend run time, e.g. 2026-12-09T21:00 (testing)")
    a = ap.parse_args()

    cfg = load_config(Path(a.config))
    tzname = cfg["site"]["timezone"]
    tz = ZoneInfo(tzname)
    now = dt.datetime.fromisoformat(a.now).replace(tzinfo=tz) if a.now else dt.datetime.now(tz)
    lg = cfg["logging"]
    failures = 0

    om: dict[str, float] = {}
    if lg.get("openmeteo", True):
        try:
            om = openmeteo_daily(cfg, tzname)
        except Exception as e:
            print(f"WARNING: Open-Meteo failed ({e})")

    try:
        payloads = [json.load(open(a.solcast_file))] if a.solcast_file else solcast_fetch("forecasts")
        log_forecast(cfg, payloads, now, om)
    except Exception as e:
        print(f"ERROR: Solcast forecast failed ({e})")
        failures += 1

    if lg.get("solcast_estimated_actuals", True) and not a.solcast_file:
        try:
            log_estimated_actuals(cfg, solcast_fetch("estimated_actuals"), now)
        except Exception as e:
            print(f"WARNING: Solcast estimated actuals failed ({e})")

    if lg.get("alphaess_actuals", True) and os.environ.get("ALPHAESS_APP_ID") and not a.solcast_file:
        path = DATA / "alphaess_actuals.csv"
        rows = read_rows(path, lambda r: r["date"])
        want = [(now.date() - dt.timedelta(days=i)).isoformat() for i in range(1, 8)]
        todo = [d for d in want if d not in rows][:4]
        try:
            got = asyncio.run(alphaess_daily(todo)) if todo else {}
            for d, v in got.items():
                rows[d] = {"date": d, **v, "logged_on": now.date().isoformat()}
                print(f"AlphaESS {d}: PV {v['pv_kwh']} kWh")
            write_rows(path, AE_COLS, rows)
        except Exception as e:
            print(f"WARNING: AlphaESS actuals failed ({e})")

    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
