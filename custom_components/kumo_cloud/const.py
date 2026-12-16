"""Constants for the Kumo Cloud integration."""

DOMAIN = "kumo_cloud"

# Config entry keys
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

# Coordinator polling
DEFAULT_SCAN_INTERVAL = 60

# A command the cloud accepted is shown until a read shows it, or until this
# long after the cloud accepted that command. Then a full poll starts, and the
# command is dropped when that poll finishes, whether it succeeded or failed (a
# slow poll with retries can take minutes). Each command has its own window:
# a later command does not extend an earlier one's. A command not sent yet is
# never dropped by the window. The cloud reports a command a poll or more after
# accepting it.
PENDING_WINDOW = 5 * DEFAULT_SCAN_INTERVAL

# Windows ending this close together end with one read. Sends to a unit are
# MIN_SEND_GAP apart, so a mode change and the setpoints sent after it end with
# one read, not two; a command's window ends at most this much early.
WINDOW_SLACK = 10.0

# Sends to one unit are at least this many seconds apart: the cloud may drop
# rapid commands or apply them out of order.
MIN_SEND_GAP = 5.0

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
