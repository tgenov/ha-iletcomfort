"""Constants for the iLetComfort integration."""

DOMAIN = "iletcomfort"
PLATFORMS = [
    "climate",
    "sensor",
    "switch",
    "select",
    "binary_sensor",
    "number",
    "water_heater",
]

CONF_APPLIANCE_CODE = "appliance_code"
CONF_REGION = "region"

REGION_US = "us"
REGION_EU = "eu"
REGION_URLS = {
    REGION_US: "https://us.dollin.net",
    REGION_EU: "https://eu.dollin.net",
}
DEFAULT_REGION = REGION_US

DEFAULT_SCAN_INTERVAL = 60

# Set once a KJRH-120L (sn8 17100003) status frame has shown body[8:10] == 01 01.
# Those bytes are the Zone 1 / Zone 2 power state and drop to 00 00 when Zone 1
# is off (status snapshot 2026-11-18), so the observation is kept in entry.data
# instead of being re-read from the current frame.
CONF_KJRH120L_ZONE1_CAPABLE = "kjrh120l_zone1_capable"

# HA-primary mode with MQTT push (#314, #347): the latched session energy
# counter source, kept across restarts (a stored "push" is kept; a stored
# "poll" falls back to "push" once when 0x10 cannot deliver, see
# health.on_counter_source_restored) so a restart does not switch the source
# and lower a TOTAL_INCREASING counter. A dict {"source": "poll" | "push",
# "final": bool, "dialect": <dialect label>}. Cleared on a dialect change and
# when the operation mode or the HA-primary push option changes.
CONF_COUNTER_SOURCE = "counter_source"

# --- Operation modes / MQTT real-time push (issue #55) ---------------------
# Legacy v0.9-v0.11 option. True migrates at runtime to phone-app mode and is
# removed the next time the options form is saved.
CONF_ENABLE_MQTT_PUSH = "enable_mqtt_push"
DEFAULT_ENABLE_MQTT_PUSH = False

# HA-primary is the default and preserves the original polling + write behavior.
# Phone-app mode uses session-independent certificate push only: no periodic
# account polling and no writes that could evict the official app's session.
CONF_OPERATION_MODE = "operation_mode"
OPERATION_MODE_HA_PRIMARY = "ha_primary"
OPERATION_MODE_PHONE_APP = "phone_app"
DEFAULT_OPERATION_MODE = OPERATION_MODE_HA_PRIMARY

# HA-primary mode can also listen for MQTT push frames (#312, #313). Off by
# default. Push starts only when the selected dialect allows it
# (``ProtocolAdapter.supports_primary_push``); polling and writes continue.
CONF_HA_PRIMARY_PUSH = "ha_primary_push"
DEFAULT_HA_PRIMARY_PUSH = False
# Kill switch for HA-primary push (epic #312, available since #317). Set it to
# False to hide the option again and treat a stored True as off, for example
# if the vendor closes the MQTT path. Read it as ``const.PRIMARY_PUSH_AVAILABLE``
# (module attribute) so tests can patch it.
PRIMARY_PUSH_AVAILABLE = True

# Opt-in standard Midea C3 control for sn8 171H120F units whose status frame
# matches the C3 basic layout. Hardware-validated on a Rotenso Aquami only, so
# it stays off until the owner confirms their unit behaves the same way.
CONF_C3_BASIC_CONTROL = "c3_basic_control"
DEFAULT_C3_BASIC_CONTROL = False

# Opt-in import of the vendor energy history into long-term statistics (#278).
# Off by default: the backfill sends one request per day of history and
# creates new external statistics.
CONF_ENERGY_HISTORY = "energy_history_import"
DEFAULT_ENERGY_HISTORY = False
# The last day that the energy-history backfill completed (ISO date, entry.data).
CONF_ENERGY_BACKFILL_DAY = "energy_backfill_day"
# The backfill day that failed in the last run(s): {"day": ISO date, "count": n}.
CONF_ENERGY_BACKFILL_FAILURES = "energy_backfill_failures"
# Number of backfill days that were skipped after repeated failures.
CONF_ENERGY_BACKFILL_SKIPPED = "energy_backfill_skipped"

# AWS IoT MQTT broker (TLS, mutual-cert auth). Endpoint/port come from the cert
# response; this port is the documented default and a fallback.
MQTT_DEFAULT_PORT = 8883
MQTT_KEEPALIVE = 60

# C3 devices publish full status snapshots while idle, commonly around every
# 15 minutes. Captures also show occasional missed cycles, so require three
# missed cycles before treating an otherwise-connected push channel as stale.
MQTT_STATUS_STALE_AFTER = 45 * 60
# How long the MQTT link may be down before the push-only data counts as
# missed (#315, #368). HA-primary mode with push: the push-only entities go
# unavailable after it. Both push modes: after a longer outage the 0x04
# status flags read unknown until the next live 0x04 frame. Reconnects of
# about 2 s (rc=7, seen on #129) must not flap them.
PUSH_OUTAGE_GRACE_SECONDS = 60
