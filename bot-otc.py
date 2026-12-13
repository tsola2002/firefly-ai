
import os
import sys
import time
import logging
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv

from iqoptionapi.stable_api import IQ_Option
import iqoptionapi.stable_api as stable_api


# ============================================================
# CONFIGURATION
# ============================================================

load_dotenv()

IQ_EMAIL = os.getenv("IQ_EMAIL")
IQ_PASSWORD = os.getenv("IQ_PASSWORD")

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

TIMEFRAME = 60
CANDLE_COUNT = 15
POLL_INTERVAL = 15

RECONNECT_DELAY = 5
MAPPING_REFRESH_INTERVAL = 300

TIMEZONE = ZoneInfo("Africa/Lagos")

# OTC PAIRS FROM bot-otc.py
OTC_PAIRS = [
    "USDJPY-OTC",
    "AUDUSD-OTC",
    "EURJPY-OTC",
    "AUDJPY-OTC",
    "GBPJPY-OTC",
    "GBPAUD-OTC",
    "GBPCAD-OTC",
    "CADJPY-OTC",
]

# Prevent duplicate notifications
sent_signals = set()

# Dynamic OTC mappings
OTC_ACTIVE_IDS = {}

# Thread synchronization
mapping_lock = threading.Lock()

# Connection state
iq = None
connected = False

last_mapping_refresh = 0


# ============================================================
# LOGGING
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(
            "firefly_otc_zigzag_scanner.log",
            encoding="utf-8"
        )
    ]
)

logger = logging.getLogger("OTC-ZIGZAG")


# ============================================================
# GENERAL HELPERS
# ============================================================

def normalize_pair(pair):
    """
    Normalize currency pair names for comparison.
    """

    return (
        str(pair)
        .upper()
        .replace("_", "-")
        .replace(" ", "")
    )


def get_wat_time(timestamp=None):
    """
    Convert Unix timestamp to Nigerian time.
    """

    if timestamp is None:
        timestamp = time.time()

    return datetime.fromtimestamp(
        timestamp,
        tz=TIMEZONE
    ).strftime("%Y-%m-%d %H:%M:%S WAT")


def send_telegram(message):
    """
    Send a Telegram notification.
    """

    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        logger.warning(
            "Telegram credentials missing. "
            "Printing signal locally instead."
        )
        print(message)
        return False

    url = (
        f"https://api.telegram.org/"
        f"bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    )

    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message,
        "parse_mode": "HTML"
    }

    try:
        response = requests.post(
            url,
            json=payload,
            timeout=15
        )

        response.raise_for_status()

        result = response.json()

        if result.get("ok"):
            logger.info("Telegram notification sent.")
            return True

        logger.error("Telegram error: %s", result)

    except requests.RequestException as exc:
        logger.error("Telegram request failed: %s", exc)

    return False


# ============================================================
# IQ OPTION CONNECTION
# ============================================================

def connect_iq_option():
    """
    Establish IQ Option connection.
    """

    global iq, connected

    if not IQ_EMAIL or not IQ_PASSWORD:
        logger.error(
            "IQ_EMAIL or IQ_PASSWORD missing in .env"
        )
        return False

    try:
        logger.info("Connecting to IQ Option...")

        iq = IQ_Option(
            IQ_EMAIL,
            IQ_PASSWORD
        )

        check, reason = iq.connect()

        if check:
            connected = True

            logger.info(
                "Successfully connected to IQ Option."
            )

            return True

        connected = False

        logger.error(
            "IQ Option connection failed: %s",
            reason
        )

        return False

    except Exception as exc:
        connected = False

        logger.exception(
            "Connection exception: %s",
            exc
        )

        return False


def ensure_connection():
    """
    Maintain an active IQ Option connection.
    """

    global connected

    try:
        if iq is not None and iq.check_connect():
            connected = True
            return True

    except Exception:
        pass

    connected = False

    logger.warning(
        "IQ Option connection lost. Reconnecting..."
    )

    while True:

        if connect_iq_option():

            logger.info(
                "Connection restored. Refreshing OTC mappings."
            )

            if refresh_otc_mappings():
                return True

            logger.warning(
                "Connected, but OTC mapping refresh failed."
            )

        time.sleep(RECONNECT_DELAY)


# ============================================================
# DYNAMIC ACTIVE ID DISCOVERY
# ============================================================

def extract_active_mappings(data):
    """
    Extract active ID -> active name mappings from
    api_option_init_all() Binary and Turbo structures.

    Supports different nested response structures.
    """

    mappings = {}

    def walk(node):

        if isinstance(node, dict):

            # Common structure:
            # {"id": 1, "name": "EURUSD-OTC"}

            name = (
                node.get("name")
                or node.get("underlying")
                or node.get("active_name")
            )

            active_id = (
                node.get("active_id")
                or node.get("activeId")
                or node.get("id")
            )

            if name is not None and active_id is not None:

                try:
                    mappings[int(active_id)] = str(name)
                except (ValueError, TypeError):
                    pass

            # Another common structure:
            # {"1": {"name": "EURUSD-OTC"}}

            for key, value in node.items():

                if isinstance(value, dict):

                    if str(key).isdigit():

                        nested_name = (
                            value.get("name")
                            or value.get("underlying")
                            or value.get("active_name")
                        )

                        if nested_name:
                            mappings[int(key)] = str(nested_name)

                    walk(value)

                elif isinstance(value, list):

                    for item in value:
                        walk(item)

    walk(data)

    return mappings


def refresh_otc_mappings():
    """
    Refresh Binary and Turbo OTC active IDs using
    api_option_init_all().

    Updates stable_api.OP_code.ACTIVES.
    """

    global OTC_ACTIVE_IDS
    global last_mapping_refresh

    if iq is None:
        return False

    try:

        logger.info(
            "Refreshing Binary and Turbo OTC active mappings..."
        )

        init_data = iq.api_option_init_all()

        if not isinstance(init_data, dict):
            logger.error(
                "api_option_init_all returned an invalid response."
            )
            return False

        discovered = {}

        # Only inspect Binary and Turbo instruments.
        for option_type in ("binary", "turbo"):

            section = init_data.get(option_type)

            if not section:
                logger.warning(
                    "No %s instruments found in initialization data.",
                    option_type
                )
                continue

            section_mappings = extract_active_mappings(
                section
            )

            discovered.update(section_mappings)

            logger.info(
                "%s mappings discovered: %d",
                option_type.upper(),
                len(section_mappings)
            )

        # Supplement with the existing OP_code mapping
        # where available, but never use it as the
        # source of OTC availability.

        existing = getattr(
            stable_api.OP_code,
            "ACTIVES",
            {}
        )

        if isinstance(existing, dict):

            for active_id, name in existing.items():

                try:
                    discovered.setdefault(
                        int(active_id),
                        str(name)
                    )
                except (ValueError, TypeError):
                    continue

        new_otc_ids = {}

        wanted_pairs = {
            normalize_pair(pair)
            for pair in OTC_PAIRS
        }

        for active_id, name in discovered.items():

            normalized_name = normalize_pair(name)

            if normalized_name in wanted_pairs:

                new_otc_ids[normalized_name] = int(
                    active_id
                )

                # Maintain the library's global mapping.
                stable_api.OP_code.ACTIVES[int(active_id)] = name

        missing = wanted_pairs - set(new_otc_ids.keys())

        with mapping_lock:

            OTC_ACTIVE_IDS = new_otc_ids.copy()

        last_mapping_refresh = time.time()

        logger.info(
            "OTC active mappings refreshed: %d/%d",
            len(OTC_ACTIVE_IDS),
            len(OTC_PAIRS)
        )

        for pair, active_id in sorted(
            OTC_ACTIVE_IDS.items()
        ):

            logger.info(
                "Mapped %-12s -> Active ID: %s",
                pair,
                active_id
            )

        if missing:

            logger.warning(
                "OTC pairs not currently mapped: %s",
                ", ".join(sorted(missing))
            )

        return bool(OTC_ACTIVE_IDS)

    except Exception as exc:

        logger.exception(
            "Failed to refresh OTC mappings: %s",
            exc
        )

        return False


def get_active_id(pair):
    """
    Retrieve the active ID for an OTC pair.
    """

    normalized = normalize_pair(pair)

    with mapping_lock:

        return OTC_ACTIVE_IDS.get(normalized)


# ============================================================
# CANDLE RETRIEVAL
# ============================================================

def get_completed_candles(pair):
    """
    Retrieve completed one-minute candles.

    Excludes candles whose closing timestamp is
    still in the future.
    """

    active_id = get_active_id(pair)

    if active_id is None:
        logger.debug(
            "No active ID available for %s",
            pair
        )
        return None

    try:

        candles = iq.get_candles(
            active_id,
            TIMEFRAME,
            CANDLE_COUNT,
            time.time()
        )

        if not candles:
            return None

        now = time.time()

        completed = []

        for candle in candles:

            candle_end = candle.get("to")

            if candle_end is None:
                continue

            # Only accept candles that have closed.
            if candle_end <= now:
                completed.append(candle)

        completed.sort(
            key=lambda candle: candle["from"]
        )

        return completed

    except Exception as exc:

        logger.error(
            "Candle retrieval failed for %s: %s",
            pair,
            exc
        )

        return None


# ============================================================
# CANDLE COLOR DETECTION
# ============================================================

def get_candle_color(candle):
    """
    Determine whether a candle is GREEN, RED or DOJI.
    """

    open_price = candle.get("open")
    close_price = candle.get("close")

    if open_price is None or close_price is None:
        return None

    if close_price > open_price:
        return "GREEN"

    if close_price < open_price:
        return "RED"

    return "DOJI"


# ============================================================
# ZIGZAG STRATEGY
# ============================================================

def detect_zigzag_pattern(candles):
    """
    Detect the seven-candle zigzag strategy.

    CALL:
    RED -> GREEN -> RED -> GREEN -> RED -> GREEN -> GREEN

    PUT:
    GREEN -> RED -> GREEN -> RED -> GREEN -> RED -> RED

    The first six candles must alternate.
    The seventh candle must confirm the sixth candle.
    """

    if not candles or len(candles) < 7:
        return None

    last_seven = candles[-7:]

    colors = [
        get_candle_color(candle)
        for candle in last_seven
    ]

    # Ignore incomplete or doji sequences.
    if any(color not in ("RED", "GREEN") for color in colors):
        return None

    first_six = colors[:6]

    # Verify strict alternation across the first six candles.
    for index in range(5):

        if first_six[index] == first_six[index + 1]:
            return None

    # Seventh candle must confirm the sixth candle.
    if colors[6] != colors[5]:
        return None

    # CALL pattern:
    # R G R G R G G

    if colors == [
        "RED",
        "GREEN",
        "RED",
        "GREEN",
        "RED",
        "GREEN",
        "GREEN"
    ]:

        return {
            "direction": "CALL",
            "option": "HIGHER",
            "pattern": colors,
            "confirmation_candle": last_seven[-1]
        }

    # PUT pattern:
    # G R G R G R R

    if colors == [
        "GREEN",
        "RED",
        "GREEN",
        "RED",
        "GREEN",
        "RED",
        "RED"
    ]:

        return {
            "direction": "PUT",
            "option": "LOWER",
            "pattern": colors,
            "confirmation_candle": last_seven[-1]
        }

    return None


# ============================================================
# SIGNAL GENERATION
# ============================================================

def generate_signal(pair, result):
    """
    Build a formatted trading signal.
    """

    direction = result["direction"]
    option = result["option"]

    confirmation = result["confirmation_candle"]

    candle_timestamp = confirmation.get("from")

    signal_time = get_wat_time(
        candle_timestamp
    )

    signal_key = (
        normalize_pair(pair),
        direction,
        candle_timestamp
    )

    if signal_key in sent_signals:
        return

    sent_signals.add(signal_key)

    pattern = " → ".join(
        result["pattern"]
    )

    message = (
        "🔥 <b>FIREFLY OTC ZIGZAG SIGNAL</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        f"💱 <b>PAIR:</b> {pair}\n"
        f"📊 <b>DIRECTION:</b> {direction}\n"
        f"🎯 <b>OPTION:</b> {option}\n"
        f"⏱ <b>TIMEFRAME:</b> 1 MINUTE\n"
        f"🕒 <b>CONFIRMATION:</b> {signal_time}\n\n"
        f"📈 <b>PATTERN:</b>\n"
        f"{pattern}\n\n"
        "✅ <b>SEVENTH CANDLE CONFIRMED</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "⚠️ Signal only. No automatic trade execution."
    )

    logger.info(
        "SIGNAL DETECTED | %s | %s | %s",
        pair,
        direction,
        signal_time
    )

    print("\n" + "=" * 60)
    print(message.replace("<b>", "").replace("</b>", ""))
    print("=" * 60 + "\n")

    send_telegram(message)


# ============================================================
# PAIR SCANNER
# ============================================================

def scan_pair(pair):
    """
    Scan one OTC currency pair.
    """

    candles = get_completed_candles(pair)

    if candles is None or len(candles) < 7:
        return

    result = detect_zigzag_pattern(candles)

    if result:

        generate_signal(
            pair,
            result
        )


def scan_all_otc_pairs():
    """
    Scan all configured OTC pairs.
    """

    with mapping_lock:

        available_pairs = [
            pair for pair in OTC_PAIRS
            if normalize_pair(pair) in OTC_ACTIVE_IDS
        ]

    if not available_pairs:

        logger.warning(
            "No OTC pairs currently mapped."
        )

        return

    for pair in available_pairs:

        if not ensure_connection():
            return

        try:

            scan_pair(pair)

        except Exception as exc:

            logger.exception(
                "Error scanning %s: %s",
                pair,
                exc
            )


# ============================================================
# MAIN SCANNER LOOP
# ============================================================

def start_scanner():
    """
    Start the continuous OTC zigzag scanner.
    """

    global last_mapping_refresh

    logger.info("=" * 60)
    logger.info("FIREFLY OTC ZIGZAG SCANNER")
    logger.info("=" * 60)

    logger.info(
        "Configured OTC pairs: %d",
        len(OTC_PAIRS)
    )

    logger.info(
        "Timeframe: %d seconds",
        TIMEFRAME
    )

    logger.info(
        "Candle count: %d",
        CANDLE_COUNT
    )

    logger.info(
        "Polling interval: %d seconds",
        POLL_INTERVAL
    )

    # Initial connection.
    while not connect_iq_option():

        logger.warning(
            "Retrying IQ Option connection in %d seconds...",
            RECONNECT_DELAY
        )

        time.sleep(RECONNECT_DELAY)

    # Initial active-ID discovery.
    while not refresh_otc_mappings():

        logger.warning(
            "Retrying OTC mapping discovery..."
        )

        time.sleep(RECONNECT_DELAY)

    logger.info(
        "OTC scanner successfully initialized."
    )

    logger.info(
        "Scanner started at %s",
        get_wat_time()
    )

    while True:

        try:

            if not ensure_connection():
                continue

            # Periodically refresh OTC active IDs.
            if (
                time.time() - last_mapping_refresh
                >= MAPPING_REFRESH_INTERVAL
            ):

                refresh_otc_mappings()

            # Scan all available OTC pairs.
            scan_all_otc_pairs()

            logger.info(
                "Scan completed. Next scan in %d seconds.",
                POLL_INTERVAL
            )

            time.sleep(POLL_INTERVAL)

        except KeyboardInterrupt:

            logger.warning(
                "Scanner stopped by user."
            )

            break

        except Exception as exc:

            logger.exception(
                "Unexpected scanner error: %s",
                exc
            )

            time.sleep(RECONNECT_DELAY)

    logger.info(
        "FIREFLY OTC SCANNER TERMINATED."
    )


# ============================================================
# ENTRY POINT
# ============================================================

if __name__ == "__main__":

    try:

        start_scanner()

    except KeyboardInterrupt:

        logger.warning(
            "Application interrupted."
        )

    except Exception as exc:

        logger.exception(
            "Fatal application error: %s",
            exc
        )

        sys.exit(1)
