# NISC SmartHub for Home Assistant

Brings the meter data your electric utility shows in its **SmartHub** customer
portal (`<utility>.smarthub.coop`) into Home Assistant: energy taken from the
grid, energy returned to the grid, and, where the utility has a separate
production meter, what your solar system produced. The data goes into the
Energy dashboard at the hour it was actually used.

SmartHub is the portal that NISC provides to hundreds of electric cooperatives
and municipal utilities. It has no public API. This integration signs in with
your portal email and password and reads the same JSON the portal's own web
page reads, so it can stop working if NISC changes the portal.

## What you get

### Energy dashboard statistics

Utility meters report hours late, so the history is imported as long-term
statistics rather than recorded from sensor states. Each one is an hourly
total, built from the meter's 15-minute readings:

| Statistic | Meaning | Energy dashboard slot |
|---|---|---|
| `<utility> grid import` | kWh delivered by the grid | Grid consumption |
| `<utility> grid export` | kWh sent back to the grid | Return to grid |
| `<utility> solar production` | kWh measured by the production meter | Solar production |
| `<utility> energy cost` | Energy charges the portal calculates | Cost of grid consumption |
| `<utility> export credit` | Credit for exported energy | Compensation for return to grid |

With grid import, grid export and solar production in place, the Energy
dashboard works out home consumption and self-consumed solar by itself.

The first run imports everything the portal still has (about 13 months). After
that the last three days are re-read every hour, so late or corrected readings
replace what was imported before.

### Sensors

| Sensor | Meaning |
|---|---|
| Billing period grid import / grid export / solar production / home consumption | kWh since the last billed meter read |
| Billing period energy cost | Energy charges so far this period, less export credit |
| Latest day grid import / grid export / solar production / home consumption | kWh for the most recent day whose readings are all in (the `date` attribute says which) |
| Last bill | Amount of the newest bill, with its date and billing period |
| Balance due | Current balance, with its due date |
| Data available through | End of the newest reading that has been imported |

Export, solar and home-consumption sensors only appear when the account has
the meters for them. The energy cost covers per-kWh charges only; fixed and
demand charges appear on the bill, not in the portal's interval data.

## Requirements

- Home Assistant 2025.11 or newer, with the recorder enabled.
- A SmartHub portal login that signs in with an email and password. A login
  protected by two-factor authentication cannot be used; the integration asks
  the portal before signing in and tells you if a code would be needed.
- Home Assistant's time zone must be the utility's time zone. The portal
  reports readings in local wall-clock time.

## Installation

1. In HACS, open the three-dot menu and choose **Custom repositories**.
2. Add `https://github.com/jameskorzekwa/ha-nisc-smarthub` as an **Integration**.
3. Install **NISC SmartHub** and restart Home Assistant.

## Setup

1. Go to **Settings → Devices & services → Add integration** and choose
   **NISC SmartHub**.
2. Enter the portal address (for example `example.smarthub.coop`), your email
   and your password.
3. If the sign-in has more than one service location, choose one. Add the
   integration again for each further location.
4. If the location has a net meter and another meter, you are asked whether
   the other meter is your solar production meter.

Then open **Settings → Dashboards → Energy** and assign the statistics as in
the table above. They appear in the pickers a minute or two after setup, once
the first import has finished.

## Changing the email or password

Open the integration, choose **Reconfigure** from the entry's menu, and enter
the email and password that work on the portal's website. The email may be a
different one, as long as that login can see the same account and service
location. History and the Energy dashboard setup are kept: they belong to the
account, not to the login.

## When the portal refuses the sign-in

SmartHub portals can lock a login after a few refused sign-ins (some after
three), and unlocking it can mean a call to the utility. The portal gives the
same answer for a wrong password and for a locked login, so the two cannot be
told apart. The integration is therefore strict:

- A refused sign-in is **never retried on its own**, not at the next update
  and not after a restart. Home Assistant shows **Sign in again** instead, and
  the portal is not contacted until you answer it.
- The **Sign in again** dialog says why it is asking, shows the portal's own
  lockout rule when the portal publishes one, and accepts a different email.
- Before entering a password there, check that it works on the portal's
  website. Every refused try counts toward the lock.

After updating from 0.1.0, Home Assistant asks you to sign in again once. That
version did not record refusals and retried the stored password at every
start, so whether the stored password is still good is unknown, and trying it
could be the refusal that locks the login.

## How the numbers are derived

- **Net-metered accounts.** Grid import and export come from the delivered and
  received channels of the net meter (the portal's *Net Meter Analysis*
  screen), not from the sign of the net reading, so import and export inside
  the same 15 minutes are both counted.
- **Production meter.** A second, ordinary meter at a net-metered location is
  offered as the solar production meter. It measures what the solar system
  generates, which is more than what reaches the grid.
- **Home consumption** is grid import − grid export + solar production.
- **Accounts without a net meter** get grid import and energy cost from their
  single meter. This path is covered by tests but has not been run against a
  live portal.

## Limitations

- Readings usually appear four to six hours after the fact, and the delay is
  the utility's. Nothing here is live.
- On the day clocks go back, the portal reports 24 hours for a 25-hour day, so
  one hour of that night has no statistic.
- The password is stored in Home Assistant's config entry, like every
  integration that signs in with a password.

## Development

```sh
python -m venv .venv && .venv/bin/pip install -r requirements-test.txt
.venv/bin/ruff check . && .venv/bin/ruff format --check .
.venv/bin/pytest -q
```

All test data is synthetic. Merges to `main` that pass the checks are released
automatically.
