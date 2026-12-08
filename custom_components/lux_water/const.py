import re

DOMAIN = "lux_water"
BASE_URL = "https://l-w.ru"
ALLOWED_HOST = "l-w.ru"

EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def is_valid_email(value: str | None) -> bool:
    return bool(value and EMAIL_PATTERN.match(value.strip()))

PRODUCT_ID = 77684
PRODUCT_NAME = "Вода 19л дп"
PRODUCT_QUANTITY = 2
COURIER_CARD_NAME = "картой курьеру"
TZ_YEKATERINBURG = "Asia/Yekaterinburg"

CONF_LOGIN = "login"
CONF_PASSWORD = "password"
CONF_ADDRESS_ID = "address_id"
CONF_ADDRESS_NAME = "address_name"
CONF_COMMENT = "comment"

CONF_MY_ENABLED = "my_enabled"
CONF_MY_URL = "my_url"
CONF_MY_TOKEN = "my_token"
CONF_MY_EVENTS = "my_events"
CONF_RESOLVE_UNCERTAIN = "resolve_uncertain"
CONF_FORCE_RESOLVE_UNCERTAIN = "force_resolve_uncertain"
CONF_REQUIRE_CONFIRMATION = "require_confirmation"
CONF_CONFIRMATION_DEVICE = "confirmation_device"

DEFAULT_COMMENT = "Позвоните перед доставкой"
DEFAULT_MY_URL = "https://my.lybkov.ru/api/v1/notifications"
DEFAULT_REQUIRE_CONFIRMATION = False
CONFIRMATION_TIMEOUT_SECONDS = 300

EVENT_ORDER_SUCCESS = "order_success"
EVENT_AUTH_ERROR = "auth_error"
EVENT_ORDER_ERROR = "order_error"
EVENT_ORDER_UNCERTAIN = "order_uncertain"
EVENT_DELIVERY_UNAVAILABLE = "delivery_unavailable"
EVENT_PRODUCT_UNAVAILABLE = "product_unavailable"
EVENT_PAYMENT_UNAVAILABLE = "payment_unavailable"
EVENT_DUPLICATE_BLOCKED = "duplicate_blocked"
EVENT_ORDER_STARTED = "order_started"

EVENT_LEVELS = {
    EVENT_ORDER_SUCCESS: "success",
    EVENT_AUTH_ERROR: "error",
    EVENT_ORDER_ERROR: "error",
    EVENT_ORDER_UNCERTAIN: "critical",
    EVENT_DELIVERY_UNAVAILABLE: "warning",
    EVENT_PRODUCT_UNAVAILABLE: "warning",
    EVENT_PAYMENT_UNAVAILABLE: "warning",
    EVENT_DUPLICATE_BLOCKED: "warning",
    EVENT_ORDER_STARTED: "info",
}

DEFAULT_MY_EVENTS = [
    EVENT_ORDER_SUCCESS,
    EVENT_AUTH_ERROR,
    EVENT_ORDER_ERROR,
    EVENT_ORDER_UNCERTAIN,
    EVENT_DELIVERY_UNAVAILABLE,
    EVENT_PRODUCT_UNAVAILABLE,
    EVENT_PAYMENT_UNAVAILABLE,
    EVENT_DUPLICATE_BLOCKED,
]

STATUS_READY = "ready"
STATUS_AWAITING_CONFIRMATION = "awaiting_confirmation"
STATUS_ORDERING = "ordering"
STATUS_UNCERTAIN = "uncertain"
STATUS_ERROR = "error"

MY_MAX_PAYLOAD_BYTES = 65536
MY_RATE_LIMIT_PER_MIN = 60

MY_STATUS_DISABLED = "disabled"
MY_STATUS_NOT_CONFIGURED = "not_configured"
MY_STATUS_NOT_VERIFIED = "not_verified"
MY_STATUS_CONNECTED = "connected"
MY_STATUS_RETRYING = "retrying"
MY_STATUS_ERROR = "error"

CONF_MY_QUEUE_ACTION = "my_queue_action"
QUEUE_ACTION_KEEP = "keep"
QUEUE_ACTION_DELETE = "delete"
