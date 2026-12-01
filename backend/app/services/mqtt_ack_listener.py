"""MQTT acknowledgement listener for the light relay (topic relayACK).

Runs INSIDE the FastAPI process: main.py calls start_listener() on startup and stop_listener() on
shutdown, so `uvicorn app.main:app` is the only command needed. paho's own background thread
(loop_start) does the network work and reconnects automatically; the API starts even if the broker or
the database is down.

relayACK reports the ACTUAL relay state after switching (1 = ON, 0 = OFF). Each valid message is stored in
ack_data (history) and in device_state (latest state) in ONE transaction - see database.record_ack().

Never run a second copy (for example the old standalone script) next to the server: every
acknowledgement would be stored twice.

Settings come from the environment (backend/.env): MQTT_HOST, MQTT_PORT, MQTT_USERNAME, MQTT_PASSWORD
(same as the publisher), plus optional MQTT_ACK_TOPIC (default relayACK), MQTT_ACK_CLIENT_ID and
MQTT_ACK_LISTENER_ENABLED=false to switch the listener off.
"""
import json
import logging
import os
import threading
import time
from typing import Optional, Tuple

import paho.mqtt.client as mqtt

logger = logging.getLogger("nfc-welcome.ack")

DEFAULT_ACK_TOPIC = "relayACK"
MAX_DEVICE_ID_LENGTH = 17           # ack_data."NM" is VARCHAR(17)
STORE_ATTEMPTS = 3


class AckPayloadError(ValueError):
    """The acknowledgement payload is not usable."""


def parse_ack_payload(raw: bytes) -> Tuple[str, int]:
    """Validate one relayACK payload. Returns (device_id lower-case, state 0|1) or raises AckPayloadError."""
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise AckPayloadError("payload is not valid UTF-8 JSON") from None
    if not isinstance(data, dict):
        raise AckPayloadError("JSON payload must be an object")

    device_id = data.get("NM")
    if not isinstance(device_id, str) or not device_id.strip():
        raise AckPayloadError("missing or invalid NM")
    device_id = device_id.strip().lower()
    if len(device_id) > MAX_DEVICE_ID_LENGTH:
        raise AckPayloadError("NM is longer than 17 characters")

    value = data.get("state")
    if isinstance(value, bool) or value is None:
        raise AckPayloadError("missing or invalid state")
    if isinstance(value, str):
        value = value.strip()
        value = int(value) if value in ("0", "1") else None
    if value not in (0, 1) or not isinstance(value, int):
        raise AckPayloadError("state must be 0 or 1")
    return device_id, value


def _settings() -> Optional[dict]:
    username = os.getenv("MQTT_USERNAME", "").strip()
    password = os.getenv("MQTT_PASSWORD", "")
    if not username or not password:
        return None
    return {
        "host": os.getenv("MQTT_HOST", "10.1.1.177"),       # same default as the publisher in app/router/voice.py
        "port": int(os.getenv("MQTT_PORT", "1883")),
        "username": username,
        "password": password,
        "topic": os.getenv("MQTT_ACK_TOPIC", DEFAULT_ACK_TOPIC).strip() or DEFAULT_ACK_TOPIC,
        # pid suffix: two processes can never kick each other off the broker with the same client id
        "client_id": f"{os.getenv('MQTT_ACK_CLIENT_ID', 'ack_data_listener').strip() or 'ack_data_listener'}-{os.getpid()}",
    }


class AckListener:
    def __init__(self, host: str, port: int, username: str, password: str, topic: str, client_id: str):
        self._host, self._port, self._topic = host, port, topic
        self._client = mqtt.Client(callback_api_version=mqtt.CallbackAPIVersion.VERSION2, client_id=client_id)
        self._client.username_pw_set(username, password)
        self._client.reconnect_delay_set(min_delay=1, max_delay=30)
        self._client.on_connect = self._on_connect
        self._client.on_disconnect = self._on_disconnect
        self._client.on_message = self._on_message

    def start(self) -> None:
        self._client.connect_async(self._host, self._port, keepalive=60)    # never blocks, retries in background
        self._client.loop_start()

    def stop(self) -> None:
        self._client.disconnect()
        self._client.loop_stop()

    # -- paho callbacks (run in paho's network thread) --
    def _on_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            logger.error("MQTT ack listener could not connect: %s", reason_code)
            return
        logger.info("MQTT ack listener connected to %s:%s", self._host, self._port)
        result, _ = client.subscribe(self._topic, qos=1)        # also runs after every automatic reconnect
        if result == mqtt.MQTT_ERR_SUCCESS:
            logger.info("Subscribed to topic %s", self._topic)
        else:
            logger.error("Could not subscribe to topic %s (code %s)", self._topic, result)

    def _on_disconnect(self, client, userdata, disconnect_flags, reason_code, properties):
        logger.warning("MQTT ack listener disconnected (%s); reconnecting automatically", reason_code)

    def _on_message(self, client, userdata, message):
        if message.retain:
            # A retained message is the broker replaying OLD state on (re)subscribe, not a fresh switch result.
            logger.info("Ignoring retained message on %s", message.topic)
            return
        try:
            device_id, state = parse_ack_payload(message.payload)
        except AckPayloadError as exc:
            logger.warning("Ignoring malformed acknowledgement on %s: %s", message.topic, exc)
            return
        self._store(device_id, state)

    def _store(self, device_id: str, state: int) -> None:
        from app import database        # imported late: database.py reads DATABASE_URL when first imported
        for attempt in range(1, STORE_ATTEMPTS + 1):
            try:
                ack_id = database.record_ack(device_id, state)
                logger.info("Stored acknowledgement id=%s NM=%s state=%s", ack_id, device_id, state)
                return
            except Exception as exc:    # database down, constraint error, ...: the listener must keep running
                logger.error("Could not store acknowledgement (attempt %d/%d): %s",
                             attempt, STORE_ATTEMPTS, type(exc).__name__)
                if attempt < STORE_ATTEMPTS:
                    time.sleep(0.5 * attempt)
        logger.error("Giving up on acknowledgement NM=%s state=%s; the command will report a timeout",
                     device_id, state)


_listener: Optional[AckListener] = None
_guard = threading.Lock()


def start_listener() -> bool:
    """Start the background listener once. Never raises: a broken listener must not stop the API."""
    global _listener
    if os.getenv("MQTT_ACK_LISTENER_ENABLED", "true").strip().lower() in ("0", "false", "no", "off"):
        logger.info("MQTT ack listener disabled by MQTT_ACK_LISTENER_ENABLED")
        return False
    with _guard:
        if _listener is not None:
            return True
        try:
            settings = _settings()
            if settings is None:
                logger.error("MQTT_USERNAME / MQTT_PASSWORD are not set: ack listener NOT started, "
                             "so light commands cannot be confirmed")
                return False
            listener = AckListener(**settings)
            listener.start()
        except Exception:
            logger.exception("MQTT ack listener failed to start")
            return False
        _listener = listener
        logger.info("MQTT ack listener started (topic %s)", settings["topic"])
        return True


def stop_listener() -> None:
    global _listener
    with _guard:
        listener, _listener = _listener, None
    if listener is not None:
        try:
            listener.stop()
            logger.info("MQTT ack listener stopped")
        except Exception:
            logger.exception("Error while stopping the MQTT ack listener")


def main() -> None:
    """Standalone mode for debugging only: python -m app.services.mqtt_ack_listener (not next to the server)."""
    from pathlib import Path
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [%(name)s] %(message)s")
    if not start_listener():
        raise SystemExit(1)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        stop_listener()


if __name__ == "__main__":
    main()