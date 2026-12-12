
import os
import time
import logging
import requests

from datetime import datetime
from zoneinfo import ZoneInfo
from dotenv import load_dotenv
from iqoptionapi.stable_api import IQ_Option


# =========================================================
# CONFIGURATION
# =========================================================

load_dotenv()

IQ_EMAIL = os.getenv("IQ_EMAIL")
IQ_PASSWORD = os.getenv("IQ_PASSWORD")

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

TIMEFRAME = 60
CANDLE_COUNT = 10
POLL_INTERVAL = 5

TIMEZONE = ZoneInfo("Africa/Lagos")

OTC_PAIRS = [
    "USDJPY-OTC",
    "AUDUSD-OTC",
    "EURJPY-OTC",
    "AUDJPY-OTC",
    "GBPJPY-OTC",
    "GBPAUD-OTC",
    "GBPCAD-OTC",
    "CADJPY-OTC"
]

# Prevent duplicate notifications
last_signal_candle = {}

# Broker connection
API = None

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)


# =========================================================
# TELEGRAM NOTIFICATION
# =========================================================

def send_telegram(message):

    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        logging.error("Telegram credentials are missing.")
        return False

    url = (
        f"https://api.telegram.org/bot"
        f"{TELEGRAM_BOT_TOKEN}/sendMessage"
    )

    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message,
        "parse_mode": "HTML"
    }

    try:
        response = requests.post(
            url,
            data=payload,
            timeout=15
        )

        response.raise_for_status()

        result = response.json()

        if not result.get("ok"):
            logging.error("Telegram rejected notification.")
            return False

        return True

    except requests.RequestException as error:
        logging.error(f"Telegram error: {error}")
        return False


# =========================================================
# BROKER CONNECTION
# =========================================================

def connect_broker():

    global API

    while True:

        try:

            logging.info("Connecting to IQ Option...")

            API = IQ_Option(
                IQ_EMAIL,
                IQ_PASSWORD
            )

            check, reason = API.connect()

            if check:

                logging.info(
                    "Successfully connected to IQ Option."
                )

                send_telegram(
                    "🟢 <b>OTC ZIGZAG SCANNER ONLINE</b>\n\n"
                    "Connected to IQ Option successfully.\n"
                    "Monitoring 8 OTC currency pairs.\n"
                    "Strategy: 6-Candle Zigzag."
                )

                return True

            logging.error(
                f"Connection failed: {reason}"
            )

        except Exception as error:

            logging.error(
                f"Broker connection error: {error}"
            )

        time.sleep(10)


def ensure_connection():

    global API

    try:

        if API is None or not API.check_connect():

            logging.warning(
                "Broker disconnected. Reconnecting..."
            )

            connect_broker()

    except Exception:

        connect_broker()


# =========================================================
# OTC ASSET DISCOVERY
# =========================================================

def get_available_otc_pairs():

    ensure_connection()

    try:

        open_times = API.get_all_open_time()

        available = []

        for pair in OTC_PAIRS:

            is_open = False

            for market in ["turbo", "binary"]:

                market_data = open_times.get(
                    market, {}
                )

                asset_data = market_data.get(pair)

                if asset_data and asset_data.get("open"):
                    is_open = True
                    break

            if is_open:

                available.append(pair)

            else:

                logging.info(
                    f"{pair} is currently unavailable."
                )

        return available

    except Exception as error:

        logging.error(
            f"Asset discovery failed: {error}"
        )

        return []


# =========================================================
# CANDLE DATA
# =========================================================

def get_completed_candles(pair):

    ensure_connection()

    try:

        candles = API.get_candles(
            pair,
            TIMEFRAME,
            CANDLE_COUNT,
            time.time()
        )

        if not candles:
            return []

        now = time.time()

        # Remove the currently forming candle.
        completed = [
            candle for candle in candles
            if candle["from"] + TIMEFRAME <= now
        ]

        completed.sort(
            key=lambda candle: candle["from"]
        )

        return completed

    except Exception as error:

        logging.error(
            f"Failed to retrieve candles for {pair}: {error}"
        )

        return []


# =========================================================
# CANDLE COLOUR IDENTIFICATION
# =========================================================

def get_candle_color(candle):

    opening = candle["open"]
    closing = candle["close"]

    if closing > opening:
        return "GREEN"

    elif closing < opening:
        return "RED"

    else:
        return "DOJI"


# =========================================================
# ZIGZAG PATTERN DETECTION
# =========================================================

def detect_zigzag(candles):

    """
    CALL:
    RED -> GREEN -> RED -> GREEN -> RED -> GREEN -> GREEN

    PUT:
    GREEN -> RED -> GREEN -> RED -> GREEN -> RED -> RED

    The first six candles must alternate.
    The seventh candle must confirm the direction
    of the sixth candle.
    """

    if len(candles) < 7:
        return None

    # Examine the latest seven completed candles.
    recent = candles[-7:]

    colors = [
        get_candle_color(candle)
        for candle in recent
    ]

    # Doji invalidates the pattern.
    if "DOJI" in colors:
        return None

    first_six = colors[:6]

    # Verify six-candle alternation.
    for index in range(1, 6):

        if first_six[index] == first_six[index - 1]:
            return None

    confirmation = colors[6]

    # CALL: R-G-R-G-R-G-G
    if (
        first_six == [
            "RED",
            "GREEN",
            "RED",
            "GREEN",
            "RED",
            "GREEN"
        ]
        and confirmation == "GREEN"
    ):

        return "CALL"

    # PUT: G-R-G-R-G-R-R
    if (
        first_six == [
            "GREEN",
            "RED",
            "GREEN",
            "RED",
            "GREEN",
            "RED"
        ]
        and confirmation == "RED"
    ):

        return "PUT"

    return None


# =========================================================
# SIGNAL GENERATION
# =========================================================

def generate_signal(pair, direction, candles):

    confirmation_candle = candles[-1]

    candle_timestamp = confirmation_candle["from"]

    # Duplicate signal prevention.
    if last_signal_candle.get(pair) == candle_timestamp:
        return

    local_time = datetime.fromtimestamp(
        candle_timestamp + TIMEFRAME,
        tz=TIMEZONE
    )

    if direction == "CALL":

        signal_emoji = "🟢"
        direction_text = "CALL"

    else:

        signal_emoji = "🔴"
        direction_text = "PUT"

    pattern = " → ".join(
        get_candle_color(candle)
        for candle in candles[-7:]
    )

    message = (
        "🚨 <b>OTC ZIGZAG SIGNAL</b>\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        f"💱 <b>PAIR:</b> {pair}\n"
        f"{signal_emoji} <b>DIRECTION:</b> {direction_text}\n"
        f"⏱ <b>TIMEFRAME:</b> 1 MINUTE\n"
        f"🕒 <b>TIME:</b> {local_time.strftime('%I:%M:%S %p')}\n"
        f"📅 <b>DATE:</b> {local_time.strftime('%d-%m-%Y')}\n\n"
        f"📊 <b>PATTERN:</b>\n{pattern}\n\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "✅ Six-candle alternation confirmed\n"
        "✅ Seventh-candle confirmation received\n"
        "🤖 <b>OTC ZIGZAG SCANNER</b>"
    )

    if send_telegram(message):

        last_signal_candle[pair] = candle_timestamp

        logging.info(
            f"{direction} SIGNAL | {pair}"
        )


# =========================================================
# SCAN INDIVIDUAL OTC PAIR
# =========================================================

def scan_pair(pair):

    try:

        candles = get_completed_candles(pair)

        if len(candles) < 7:

            logging.info(
                f"{pair}: Insufficient candle data."
            )

            return

        direction = detect_zigzag(candles)

        if direction:

            generate_signal(
                pair,
                direction,
                candles
            )

        else:

            logging.info(
                f"{pair}: No zigzag pattern detected."
            )

    except Exception as error:

        logging.error(
            f"Scanning error for {pair}: {error}"
        )


# =========================================================
# MAIN SCANNER
# =========================================================

def main():

    logging.info(
        "Starting OTC Zigzag Scanner..."
    )

    connect_broker()

    available_pairs = get_available_otc_pairs()

    if not available_pairs:

        logging.warning(
            "No OTC pairs currently available."
        )

    while True:

        try:

            ensure_connection()

            # Refresh available assets periodically.
            if int(time.time()) % 300 < POLL_INTERVAL:

                available_pairs = get_available_otc_pairs()

            if not available_pairs:

                logging.warning(
                    "No available OTC assets. Retrying..."
                )

                time.sleep(10)
                continue

            logging.info(
                f"Scanning {len(available_pairs)} OTC pairs..."
            )

            for pair in available_pairs:

                scan_pair(pair)

                time.sleep(0.5)

            time.sleep(POLL_INTERVAL)

        except KeyboardInterrupt:

            logging.info(
                "Scanner stopped by user."
            )

            send_telegram(
                "🔴 <b>OTC ZIGZAG SCANNER STOPPED</b>"
            )

            break

        except Exception as error:

            logging.error(
                f"Main scanner error: {error}"
            )

            time.sleep(10)


# =========================================================
# APPLICATION ENTRY POINT
# =========================================================

if __name__ == "__main__":

    if not all([
        IQ_EMAIL,
        IQ_PASSWORD,
        TELEGRAM_BOT_TOKEN,
        TELEGRAM_CHAT_ID
    ]):

        raise ValueError(
            "Missing environment variables. "
            "Check your .env file."
        )

    main()
