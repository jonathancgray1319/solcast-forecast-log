"""Offline tests: python tests/test_logger.py"""
import datetime as dt, json, os, sys, tempfile
from pathlib import Path
from zoneinfo import ZoneInfo
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import forecast_logger as fl

fl.DATA = Path(tempfile.mkdtemp()) / "data"
cfg = fl.load_config(Path(__file__).resolve().parents[1] / "config.toml")
tz = ZoneInfo("Australia/Brisbane")
SAMPLE = Path(__file__).resolve().parent / "sample_solcast_forecast.json"   # real Solcast download, 9 Dec 15:36

# 1. Daily totals from the real download (run "at 9 pm on 9 Dec")
payload = json.load(open(SAMPLE))
now = dt.datetime(2026, 12, 9, 21, 0, tzinfo=tz)
logged = fl.log_forecast(cfg, [payload], now, {"2026-12-10": 40.1})
r = {x["target_date"]: x for x in logged}
assert "2026-12-10" in r, logged
assert (round(r["2026-12-10"]["solcast_p10_kwh"], 1), round(r["2026-12-10"]["solcast_p50_kwh"], 1),
        round(r["2026-12-10"]["solcast_p90_kwh"], 1)) == (22.8, 44.6, 51.9), r["2026-12-10"]
assert r["2026-12-10"]["openmeteo_kwh"] == 40.1
assert "2026-12-11" not in r, "11 Dec is only partly covered by this download and must be skipped"
print("1) daily totals OK:", {k: r["2026-12-10"][k] for k in ("solcast_p10_kwh", "solcast_p50_kwh", "solcast_p90_kwh", "solcast_slots")})

# 2. Half-hourly rows for tomorrow, re-run replaces rather than duplicates
fl.log_forecast(cfg, [payload], now, {})
hh = list(csv_rows := __import__("csv").DictReader(open(fl.DATA / "forecast_halfhourly.csv")))
assert len(hh) == 48, len(hh)
daily = list(__import__("csv").DictReader(open(fl.DATA / "forecast_daily.csv")))
assert len(daily) == 1, daily
print(f"2) half-hourly OK: {len(hh)} rows, no duplicates on re-run")

# 3. Estimated actuals: whole past days only
def ea(day, kw):
    out = []
    for i in range(48):
        start = dt.datetime.fromisoformat(day).replace(tzinfo=tz) + dt.timedelta(minutes=30 * i)
        end = (start + dt.timedelta(minutes=30)).astimezone(dt.timezone.utc)
        out.append({"pv_estimate": kw if 12 <= i < 36 else 0, "period_end": end.strftime("%Y-%m-%dT%H:%M:%S.0000000Z"), "period": "PT30M"})
    return out
fake = {"estimated_actuals": ea("2026-12-08", 3.0) + ea("2026-12-09", 9.0)[:30]}
fl.log_estimated_actuals(cfg, [fake], now)
rows = list(__import__("csv").DictReader(open(fl.DATA / "solcast_estimated_actuals.csv")))
assert [x["date"] for x in rows] == ["2026-12-08"] and float(rows[0]["solcast_est_actual_kwh"]) == 36.0, rows
print("3) estimated actuals OK:", rows[0])

# 4. Clipping at the 8 kW inverter limit
fake2 = {"estimated_actuals": ea("2026-12-07", 9.0)}
fl.log_estimated_actuals(cfg, [fake2], now)
rows = {x["date"]: x for x in __import__("csv").DictReader(open(fl.DATA / "solcast_estimated_actuals.csv"))}
assert float(rows["2026-12-07"]["solcast_est_actual_kwh"]) == 96.0 and float(rows["2026-12-07"]["solcast_est_actual_unclipped_kwh"]) == 108.0
print("4) clipping OK")
print("ALL TESTS PASSED")
