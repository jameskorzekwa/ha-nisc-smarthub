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
  `authorizationToken`, `expiresIn` (299 s), `primaryUsername`. A refusal is
  HTTP 200 with `status` and no token: `FAILURE` (wrong email or password, or
  locked login; indistinguishable), `TWO_FACTOR_INVALID` (a code is needed),
  `OLD_CREDENTIALS` (password must be changed on the website). `SUCCESS` and
  `NO_ACCOUNTS` are the accepted statuses.
- `GET /services/two-factor?userId=&isLogin=true` -> JSON boolean, no auth. The
  sign-in page asks this before sending the password. Never call
  `POST /services/two-factor/send`: it sends the user a code.
- Lockout rule, no auth: `GET /ui/assets/environments/environment.json` ->
  `spillwayUrl`; then `GET {spillwayUrl}/api/smarthub-settings/api/verified/v2/settings/login`
  with header `X-NISC-DOMAIN: <subdomain>` -> `failedLoginLockoutLimit`,
  `userLockedMessage`.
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
- Refused sign-ins lock logins (limits as low as 3 seen). One refusal is final:
  the client raises the same error again without a request, the coordinator
  writes `sign_in_hold` into the entry data, and `async_setup_entry` raises
  `ConfigEntryAuthFailed` without a request while it is set. Only the
  reauth/reconfigure flow clears it. Never add a code path that sends a stored
  password again after a refusal. Outages and garbled answers are not refusals.
- The config flow owns its HTTP session (`auto_cleanup=False`, detached in
  `async_remove`). A session from plain `async_create_clientsession` made
  while an entry is being set up is closed by Home Assistant when that setup
  fails, which is when the reauth dialog is created; 0.2.0 crashed there.
  Nothing that only decorates a dialog may raise out of a flow step.
- Entry minor version 2 added the hold; migrating from 1.1 sets
  `sign_in_hold: upgrade` because 1.1 could not tell whether the password had
  been refused.
- The "latest day" sensors use the newest day the imported readings fully
  cover (`_async_covered_until`), not simply yesterday.

## CONVENTIONS

- Tests request the `ha` fixture, never `hass`: the recorder must exist first.
- Test entries need `minor_version=2`, or the migration puts them on hold.
- No real account, meter, name or address in the repository.
- HTTP is mocked with the harness's `AiohttpClientMocker` (`aioresponses` does
  not work with current aiohttp).

## COMMANDS

```sh
.venv/bin/ruff check . && .venv/bin/ruff format --check .
.venv/bin/pytest -q
bash .github/scripts/build_release.sh
```
