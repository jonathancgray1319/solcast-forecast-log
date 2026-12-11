# Solcast forecast logger

Logs what Solcast predicted for the roof every night, so it can be compared with what the system actually made.
**Read-only - it never changes anything on the battery or inverter.**

## What it records (in `data/`)

| File | One row per | Contents |
|---|---|---|
| `forecast_daily.csv` | night × target day | Solcast p10 / median / p90 daily kWh for **tomorrow (lead 1)** and **the day after (lead 2)**, clipped at the 8 kW inverter limit (unclipped too), peak kW, and a free Open-Meteo estimate for comparison |
| `forecast_halfhourly.csv` | night × 30-min period | Every Solcast p10 / median / p90 value for tomorrow, to compare against the AlphaESS 5-min export hour by hour |
| `solcast_estimated_actuals.csv` | day | Solcast's own satellite estimate of what the roof made (whole past days). Separates *forecast* error (cloud prediction) from *site model* error (tilt / azimuth / shading / efficiency settings) |
| `alphaess_actuals.csv` | day | Optional, read-only: daily PV, grid import, feed-in, battery charge/discharge, grid-to-battery and EV energy from AlphaESS |

All times are Brisbane local. Re-running on the same night replaces that night's rows rather than duplicating them.

## Solcast usage
2 calls per night (forecast + estimated actuals). The hobbyist limit is 10 per day **per API key**, shared with the
smart-charge repo and any website downloads. Set `solcast_estimated_actuals = false` in `config.toml` to use 1 call.

## Setup (about 10 minutes)
1. GitHub > **New repository** > name e.g. `solcast-forecast-log`, **Private**, no README > Create.
2. **Add file > Upload files** - upload everything from this package *except* the `.github` folder
   (`forecast_logger.py`, `config.toml`, `requirements.txt`, `README.md`, and the `tests` folder). Commit.
3. **Add file > Create new file** - name it exactly `.github/workflows/forecast-log.yml` (typing the slashes creates
   the folders), paste in the contents of `forecast-log.yml`, commit.
4. **Settings > Secrets and variables > Actions > New repository secret** - add the same values as the smart-charge repo:
   - `SOLCAST_API_KEY`, `SOLCAST_RESOURCE_IDS` (required)
   - `ALPHAESS_APP_ID`, `ALPHAESS_APP_SECRET`, `ALPHAESS_SYS_SN` (optional, for `alphaess_actuals.csv`)
5. **Settings > Actions > General > Workflow permissions** - select **Read and write permissions**, Save
   (lets the job commit the `data/` files).
6. **Actions** tab > enable workflows if asked > **Solcast forecast log** > **Run workflow** to test.
   A `data` folder should appear in the repo with the CSV files.

From then on it runs every night at about 9 pm.

## Getting the data out
Open any file in `data/` > **Download raw file**. For the comparison, send:
- `data/forecast_daily.csv` (and `data/solcast_estimated_actuals.csv`, `data/alphaess_actuals.csv` if present)
- the AlphaESS power-data export (5-min) covering the same dates.

## Tests
`python tests/test_logger.py` (offline; uses a saved Solcast download).
