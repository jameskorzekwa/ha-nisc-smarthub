"""Constants for the NISC SmartHub integration."""

from __future__ import annotations

from datetime import timedelta

DOMAIN = "nisc_smarthub"

CONF_ACCOUNT = "account"
CONF_SERVICE_LOCATION = "service_location"
CONF_PRODUCTION_METER = "production_meter"
CONF_UTILITY_NAME = "utility_name"

UPDATE_INTERVAL = timedelta(hours=1)

SCREEN_USAGE_EXPLORER = "USAGE_EXPLORER"
SCREEN_NET_METER_ANALYSIS = "NET_METER_ANALYSIS"

# SmartHub calls its finest resolution "HOURLY"; meters that record 15-minute
# intervals return 15-minute points for it.
TIME_FRAME_INTERVAL = "HOURLY"
TIME_FRAME_DAILY = "DAILY"

# Energy roles. They are the statistic id suffixes and the keys of every
# energy mapping in this integration.
GRID_IMPORT = "grid_import"
GRID_EXPORT = "grid_export"
SOLAR_PRODUCTION = "solar_production"
ENERGY_COST = "energy_cost"
EXPORT_CREDIT = "export_credit"

ENERGY_ROLES = (GRID_IMPORT, GRID_EXPORT, SOLAR_PRODUCTION)
MONEY_ROLES = (ENERGY_COST, EXPORT_CREDIT)

# Statistics import windows.
BACKFILL_DAYS = 400  # SmartHub keeps roughly 13 months of interval data
CHUNK_DAYS = 60
OVERLAP_DAYS = 3
