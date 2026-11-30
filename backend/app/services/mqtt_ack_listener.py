import json
import logging
import os
import time

import paho.mqtt.client as mqtt
import psycopg2


# ---------------- MQTT CONFIGURATION ----------------

MQTT_HOST = "10.1.1.177"
MQTT_PORT = 1883
MQTT_USERNAME = "mqtt_user_iiot"
MQTT_PASSWORD = "Neilsoft@1"
MQTT_TOPIC = "relayACK"

# ---------------- POSTGRESQL CONFIGURATION ----------------

DATABASE_URL = os.environ.get(
    "DATABASE_URL",
    "postgresql://postgres:postgres@localhost:5432/nfc_attendance"
)

# ---------------- LOGGING ----------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)


def save_ack_data(nm, state):
    """Insert one MQTT acknowledgement into PostgreSQL."""

    connection = None

    try:
        connection = psycopg2.connect(DATABASE_URL)

        with connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO public.ack_data ("NM", state)
                    VALUES (%s, %s)
                    """,
                    (nm, state)
                )

        logging.info(
            "Saved acknowledgement | NM=%s | state=%s",
            nm,
            state
        )

    except psycopg2.Error:
        logging.exception("Failed to insert acknowledgement into PostgreSQL")
        raise

    finally:
        if connection is not None:
            connection.close()


def on_connect(client, userdata, flags, reason_code, properties):
    """Subscribe to the acknowledgement topic after connecting."""

    if reason_code.is_failure:
        logging.error("MQTT connection failed: %s", reason_code)
        return

    logging.info("Connected to MQTT broker at %s:%s", MQTT_HOST, MQTT_PORT)

    result, message_id = client.subscribe(MQTT_TOPIC, qos=1)

    if result == mqtt.MQTT_ERR_SUCCESS:
        logging.info("Subscribed to topic: %s", MQTT_TOPIC)
    else:
        logging.error("Failed to subscribe to topic: %s", MQTT_TOPIC)


def on_message(client, userdata, message):
    """Parse MQTT JSON and save its NM/state values."""

    try:
        payload = message.payload.decode("utf-8")
        data = json.loads(payload)

        if not isinstance(data, dict):
            raise ValueError("JSON payload must be an object")

        nm = data.get("NM")
        state_value = data.get("state")

        if not isinstance(nm, str) or not nm.strip():
            raise ValueError("Missing or invalid NM")

        nm = nm.strip()

        if len(nm) > 17:
            raise ValueError("NM must not exceed 17 characters")

        if state_value is None or isinstance(state_value, bool):
            raise ValueError("Missing or invalid state")

        state = int(state_value)

        logging.info(
            "MQTT message received | topic=%s | NM=%s | state=%s",
            message.topic,
            nm,
            state
        )

        save_ack_data(nm, state)

    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError):
        logging.exception("Invalid MQTT message; skipping payload")

    except psycopg2.Error:
        # Log the database failure; the listener stays running.
        logging.error("Database insert failed for the received message")


def main():
    if not MQTT_PASSWORD:
        raise RuntimeError(
            "MQTT_PASSWORD is not set. Set it in PowerShell before running."
        )

    client = mqtt.Client(
        callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
        client_id="ack_data_listener"
    )

    client.username_pw_set(MQTT_USERNAME, MQTT_PASSWORD)

    client.on_connect = on_connect
    client.on_message = on_message

    # Retry connection if the broker becomes unavailable.
    client.reconnect_delay_set(min_delay=1, max_delay=30)

    logging.info("Connecting to MQTT broker...")

    client.connect(MQTT_HOST, MQTT_PORT, keepalive=60)

    # Continuously receive messages and handle reconnections.
    client.loop_forever(retry_first_connection=True)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        logging.info("MQTT listener stopped by user")