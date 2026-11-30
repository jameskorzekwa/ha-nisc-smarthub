# AGENTS.md

Home Assistant custom integration `nisc_smarthub`: reads an electric utility's
NISC SmartHub portal and imports meter data as Energy dashboard statistics.

## STRUCTURE

```
custom_components/nisc_smarthub/
  api.py          HTTP client (sign-in, token renewal, usage poll, billing)
  models.py       pure parsing: responses -> energy roles (no HA, no network)
  statistics.py   external long-term statistics import
  coordinator.py  hourly refresh for sensors; starts the statistics import
  config_flow.py  user -> account -> meters; reauth
  sensor.py       billing-period, latest-day and billing sensors
tests/
  common.py       synthetic payload builders and FakePortal
```

## PORTAL API (unofficial, observed 2026-11)

- Sign-in: `POST /services/oauth/auth/v2`, form `userId` + `password` ->
  `authorizationToken`, `expiresIn` (299 s), `primaryUsername`.
- Secured calls: `Authorization: Bearer`, `X-NISC-SmartHub-Username: <email>`.
- `GET /services/secured/user-data?userId=` accounts, service locations,
  `lastBillPresReadDtTm` (start of the current billing period).
- `POST /services/secured/utility-usage/poll` answers `PENDING` until
  `COMPLETE`; repeat the same body. `screen` is `USAGE_EXPLORER` or
  `NET_METER_ANALYSIS` (the latter also takes `selectedIndustry`).
- `GET /services/secured/billing/history/overview?acctNbr=`,
  `GET /services/secured/exposed/customer-overview?email=`.
- `GET /services/memberLookup/domain?domain=<subdomain>` utility name, no auth.

## GOTCHAS

- `timeFrame: "HOURLY"` returns 15-minute points for interval meters.
- Request `startDateTime`/`endDateTime` are real UTC epoch ms. Response point
  `x` is local wall-clock time written as UTC. Convert with the HA time zone
  (`models.local_ms_to_utc`).
- Spring forward: the missing hour is simply absent. Fall back: 24 hours are
  reported for a 25-hour day.
- Series belong to meters through `series[].name == meters[].seriesId`.
  `baseSeries` belongs to no meter.
- Net meter: `USAGE_EXPLORER` has only the NET channel; delivered (FORWARD) and
  received (REVERSE, negative values) channels come from `NET_METER_ANALYSIS`.
- A production meter is a non-net FORWARD meter listed beside a net meter in
  `USAGE_EXPLORER`. `COST` exists for the net meter only and is signed.
- Interval and daily data go back about 13 months; older windows return no
  series.
- The statistics import runs as a background task after each refresh and
  rewrites the last `OVERLAP_DAYS`; running totals continue from the hour
  before the first rewritten one.
- Sensors deliberately have no `state_class`: their values arrive late, so
  recording them as statistics would date the energy wrongly.

## CONVENTIONS

- Tests request the `ha` fixture, never `hass`: the recorder must exist first.
- No real account, meter, name or address in the repository.
- HTTP is mocked with the harness's `AiohttpClientMocker` (`aioresponses` does
  not work with current aiohttp).

## COMMANDS

```sh
.venv/bin/ruff check . && .venv/bin/ruff format --check .
.venv/bin/pytest -q
bash .github/scripts/build_release.sh
```
