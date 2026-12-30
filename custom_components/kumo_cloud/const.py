"""Constants for the Kumo Cloud integration."""

DOMAIN = "kumo_cloud"

# Config entry keys
CONF_SENSORS_ONLY = "sensors_only"
# Send a heat/cool command again when a later check finds the unit undid it. Off by
# default; the change applies without a reload.
CONF_RESEND_UNDONE = "resend_undone"
CONF_SITE_ID = "site_id"
CONF_ACCESS_TOKEN = "access_token"
CONF_REFRESH_TOKEN = "refresh_token"

# Kumo Cloud REST API
API_BASE_URL = "https://app-prod.kumocloud.com"
API_VERSION = "v3"
API_APP_VERSION = "3.2.4"
SOCKET_URL = "https://socket-prod.kumocloud.com"
TOKEN_REFRESH_INTERVAL = 1200  # seconds (20 min)
TOKEN_EXPIRY_MARGIN = 300  # refresh this many seconds before expiry

# Kumo operationMode values (raw API; see climate.py for HVACMode mapping)
OPERATION_MODE_OFF = "off"
OPERATION_MODE_COOL = "cool"
OPERATION_MODE_HEAT = "heat"
OPERATION_MODE_DRY = "dry"
OPERATION_MODE_VENT = "vent"
OPERATION_MODE_AUTO = "auto"
OPERATION_MODE_AUTO_COOL = "autoCool"
OPERATION_MODE_AUTO_HEAT = "autoHeat"

# While an adapter reconnects, the cloud can serve a placeholder record:
# these fields are the string "unset" and roomTemp is 0. Neither is a reading.
PLACEHOLDER_VALUE = "unset"
PLACEHOLDER_FIELDS = ("operationMode", "fanSpeed", "airDirection")

# Coordinator polling
DEFAULT_SCAN_INTERVAL = 60

# Optimistic settings expire after two normal polls, even without updatedAt.
COMMAND_CACHE_TTL = 2 * DEFAULT_SCAN_INTERVAL

# A false connection flag may be overridden by device telemetry for at most
# five normal polling intervals. Re-reading the same cloud snapshot does not
# extend this window.
DEVICE_TELEMETRY_MAX_AGE = 5 * DEFAULT_SCAN_INTERVAL

# Cloud push (Socket.IO). The 60 s poll keeps running as the fallback.
PUSH_RECONNECT_MIN = 2  # seconds
# A connection that lasts PUSH_RECONNECT_MAX seconds resets the backoff.
PUSH_RECONNECT_MAX = 60  # seconds
PUSH_CONNECT_TIMEOUT = 10  # seconds
# Device fields the entities read. Other pushed fields are dropped, and a null
# value never replaces a polled one (pushes send humidity as null).
PUSH_DEVICE_FIELDS = (
    "roomTemp",
    "spCool",
    "spHeat",
    "spAuto",
    "operationMode",
    "power",
    "fanSpeed",
    "airDirection",
    "humidity",
    "connected",
    "updatedAt",
)
