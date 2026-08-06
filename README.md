# FusionSolar Northbound API — exploration

Working with the Huawei FusionSolar (SmartPVMS) Northbound API.

| File | Purpose |
| --- | --- |
| `fusionsolar_api.ipynb` | Everything: connectivity test (Part A) + hourly data download (Part B). |
| `fusionsolar_client.py` | The API client the notebook imports. |

## Setup

```bash
cp .env.example .env      # then fill in domain + credentials
pip install -r requirements.txt
jupyter lab fusionsolar_api.ipynb
```

Run Part A top to bottom to confirm the account works, then set the date range in Part B and run
the download.

## Credentials

`FUSIONSOLAR_USERNAME` / `FUSIONSOLAR_PASSWORD` are a **Northbound API account**, not a normal
FusionSolar web login. The plant owner creates one under
*System → Company Management → Northbound Management*, and must explicitly grant it access to the
plants you want to read.

`FUSIONSOLAR_DOMAIN` is region-specific (`intl.`, `eu5.`, `au5.`, `sg5.` …) — use the same host you
see in the FusionSolar web console URL.

## Endpoints used

| Endpoint | Purpose |
| --- | --- |
| `POST /thirdData/login` | Authenticate; returns `XSRF-TOKEN` in the **response headers** |
| `POST /thirdData/stations` | Paginated plant list (replaces `getStationList`) |
| `POST /thirdData/getStationList` | Legacy plant list — used as fallback |
| `POST /thirdData/getStationRealKpi` | Real-time plant power, yield, health |
| `POST /thirdData/getKpiStationHour` | **Hourly data — one day per call** |
| `POST /thirdData/getDevList` | Devices on a plant |
| `POST /thirdData/getDevRealKpi` | Real-time device metrics |
| `POST /thirdData/queryAlarmList` | Alarms in a time window |

`getKpiStationDay`, `getKpiStationMonth` and `getKpiStationYear` are deliberately **not** used —
Part B derives daily totals from the hourly rows instead.

## Hourly downloads: the quota is the constraint

`getKpiStationHour` returns **one day** of hourly rows per call, for up to 100 plants:

```
calls = (days in range) x ceil(plants / 100)
```

The documented quota is roughly `Roundup(plants/100) + 24` calls per calendar day. With under 100
plants that is about **25 calls/day — so ~25 days of hourly history per sitting.** A longer range
has to be pulled across several days.

The notebook is built for that:

- a **budget check** cell warns before you start if the range exceeds your quota
- every day is written to `cache/hourly/<date>_batch<n>.csv` **as it arrives**
- after three consecutive `407`s it stops early instead of hammering an exhausted quota
- re-running skips days already cached, so an interrupted pull resumes where it stopped

Set `FORCE_REFRESH = True` to re-pull days you already have.

### `PLANT_UTC_OFFSET` matters

The backend resolves *which day you asked for* using the **plant's** timezone, so a naive
midnight-UTC timestamp can land on the wrong day. `day_collect_time()` aims at 12:00 local instead.
Set `PLANT_UTC_OFFSET = 7` for Thailand.

## Gotchas the client handles for you

- **`failCode` is what matters.** The API returns HTTP 200 on business failures; a call only
  succeeded if `success == true` *and* `failCode == 0`.
- **Token expiry (`failCode 305`).** 30-minute idle timeout. The client re-logs in once and retries.
- **Rate limiting (`failCode 407`).** The client backs off ~65s and retries up to 3 times.
- **One session per account.** Logging in anywhere else instantly invalidates the notebook's token.
  Use separate API accounts for dev and production.
- **Account lockout (`failCode 20400`).** ~5 failed logins in 10 minutes locks the account for 30
  minutes — fix `.env` before re-running rather than retrying blindly.
- **Field rename.** `stations` returns `plantCode`/`plantName`; `getStationList` returns
  `stationCode`/`stationName`. `list_all_stations()` normalizes both to `stationCode`.
- **`getDevRealKpi` takes one device type per call**, so devices are grouped by `devTypeId`.

## Notes

- `collectTime` parameters are Unix timestamps in **milliseconds**.
- `real_health_state`: `1` = disconnected, `2` = faulty, `3` = healthy.
- `dataItemMap` field names vary by platform version, so the notebook splats them into the frame
  as-is rather than hardcoding a schema, and auto-detects the yield column (`inverter_power` on
  most deployments; `ongrid_power` is grid-exported energy).
- Rollups distinguish additive columns (summed) from ratios like `performance_ratio` (averaged).
- Excel cannot store timezone-aware datetimes, so `timestamp_local` is kept tz-naive and
  `timestamp_utc` is stripped on export.
- `.env`, `output/` and `cache/` are git-ignored.
