"""Device control for the assistant: send a light command and report what the RELAY actually did.

Flow of set_light():
  1. read the latest known relay state (device_state, fed by the relayACK listener);
  2. if it is fresh and already the requested state -> already_in_state, nothing is published;
  3. note the newest acknowledgement id (the BASELINE) BEFORE publishing;
  4. publish with the EXISTING publisher publish_light_state() (app/router/voice.py);
  5. wait for an acknowledgement with id > baseline for this device;
  6. matching state -> state_changed; otherwise a precise failure status.

relayACK reports the relay state after switching. That confirms the relay, NOT that a bulb lit up.
Commands are serialised per device, so an acknowledgement can only belong to the command in flight.

Settings (environment, all optional):
  DEVICE_ACK_TIMEOUT_SECONDS      5      how long to wait for the acknowledgement
  DEVICE_ACK_POLL_SECONDS         0.25   database polling interval while waiting
  DEVICE_STATE_MAX_AGE_SECONDS    21600  a known state older than this is "stale" (0 = always stale)
  DEVICE_STALE_POLICY             command_anyway | strict
        strict:          stale/unknown state -> unknown_state, nothing is sent
        command_anyway:  stale/unknown state -> send the command and trust only the acknowledgement
                         (needed while the ESP only acknowledges after a command; otherwise the light
                         could never be switched again once the last acknowledgement gets old)
  DEVICE_OFFLINE_AFTER_SECONDS    0      >0: no acknowledgement for this long AND the command timed out
                                         -> device_offline. Only meaningful if the ESP sends heartbeats.
"""
import asyncio
import logging
import os
import time
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

from fastapi.concurrency import run_in_threadpool

from app import database
# from app.router.voice import _mqtt_settings, publish_light_state
from app.router.voice import  publish_light_state

logger = logging.getLogger("nfc-welcome.device")

ALREADY_IN_STATE = "already_in_state"
STATE_CHANGED = "state_changed"
CONFIRMATION_TIMEOUT = "confirmation_timeout"
DEVICE_OFFLINE = "device_offline"
UNKNOWN_STATE = "unknown_state"
PUBLISH_FAILED = "publish_failed"

MQTT_TIMEOUT_SECONDS = 12.0          # paho's own connect timeout is 5 s; this is the overall cap for publishing


@dataclass(frozen=True)
class DeviceCommandResult:
    status: str                        # one of the constants above
    requested_state: str               # "on" | "off"
    light_state: Optional[str] = None  # relay state known to be true now ("on"/"off"), else None
    reason: Optional[str] = None       # machine-readable detail, e.g. no_ack, state_mismatch, stale_state

    @property
    def success(self) -> bool:
        return self.status in (ALREADY_IN_STATE, STATE_CHANGED)


# ----------------------------------------------------------------------------- settings
def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        logger.warning("%s is not a number - using default %s", name, default)
        return default


def _ack_timeout() -> float:
    return max(0.1, _env_float("DEVICE_ACK_TIMEOUT_SECONDS", 5.0))


def _poll_interval() -> float:
    return max(0.02, _env_float("DEVICE_ACK_POLL_SECONDS", 0.25))


def _state_max_age() -> float:
    return max(0.0, _env_float("DEVICE_STATE_MAX_AGE_SECONDS", 21600.0))


def _offline_after() -> float:
    return max(0.0, _env_float("DEVICE_OFFLINE_AFTER_SECONDS", 0.0))


def _strict_policy() -> bool:
    return os.getenv("DEVICE_STALE_POLICY", "command_anyway").strip().lower() == "strict"


def _label(value: int) -> str:
    return "on" if value == 1 else "off"


# ----------------------------------------------------------------------------- per-device lock
_locks: Dict[Tuple[int, str], asyncio.Lock] = {}


def _lock_for(device_id: str) -> asyncio.Lock:
    key = (id(asyncio.get_running_loop()), device_id)
    lock = _locks.get(key)
    if lock is None:
        lock = _locks[key] = asyncio.Lock()
    return lock


# ----------------------------------------------------------------------------- public API
async def set_light(state: str) -> DeviceCommandResult:
    """state is "on" or "off". Returns a DeviceCommandResult; never raises for device/MQTT/DB problems."""
    if state not in ("on", "off"):
        raise ValueError("state must be 'on' or 'off'")
    try:
        device_id = _mqtt_settings()["device_name"].strip().lower()      # same config the publisher uses
    except Exception:
        logger.error("MQTT settings are incomplete; the light command cannot be sent")
        return DeviceCommandResult(PUBLISH_FAILED, state, reason="mqtt_not_configured")

    async with _lock_for(device_id):          # one command per device at a time
        return await _set_light_locked(device_id, state)


async def _set_light_locked(device_id: str, state: str) -> DeviceCommandResult:
    wanted = 1 if state == "on" else 0

    # 1. current state
    try:
        row = await run_in_threadpool(database.get_device_state, device_id)
    except Exception as exc:
        logger.error("Could not read the light state: %s", type(exc).__name__)
        return DeviceCommandResult(UNKNOWN_STATE, state, reason="state_lookup_failed")

    fresh = row is not None and _state_max_age() > 0 and float(row["age_seconds"]) <= _state_max_age()
    if fresh:
        if int(row["state"]) == wanted:
            logger.info("Light already %s (acknowledged %.0fs ago); nothing published", state, row["age_seconds"])
            return DeviceCommandResult(ALREADY_IN_STATE, state, light_state=state)
    else:
        reason = "no_state_recorded" if row is None else "stale_state"
        if _strict_policy():
            logger.warning("Light state unknown (%s); strict policy, nothing published", reason)
            return DeviceCommandResult(UNKNOWN_STATE, state, reason=reason)
        logger.info("Light state unknown (%s); sending the command and trusting only the acknowledgement", reason)

    # 2. baseline BEFORE publishing: acknowledgements up to this id are old news
    try:
        baseline = await run_in_threadpool(database.get_latest_ack_id, device_id)
    except Exception as exc:
        logger.error("Could not read the acknowledgement baseline: %s", type(exc).__name__)
        return DeviceCommandResult(UNKNOWN_STATE, state, reason="ack_baseline_failed")

    # 3. publish with the existing publisher
    try:
        await asyncio.wait_for(run_in_threadpool(publish_light_state, "1" if wanted else "0"),
                               timeout=MQTT_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        logger.error("Publishing the light command timed out after %.0fs", MQTT_TIMEOUT_SECONDS)
        return DeviceCommandResult(PUBLISH_FAILED, state, reason="publish_timeout")
    except Exception:
        logger.exception("Could not publish the light command to MQTT")
        return DeviceCommandResult(PUBLISH_FAILED, state, reason="publish_error")
    logger.info("Light command '%s' published; waiting for the relay acknowledgement", state)

    # 4. wait for a NEW acknowledgement
    matched, observed, lookup_errors = await _wait_for_ack(device_id, baseline, wanted)
    if matched:
        logger.info("Relay confirmed '%s'", state)
        return DeviceCommandResult(STATE_CHANGED, state, light_state=state)

    if observed is not None:
        logger.warning("Relay reported '%s' after a '%s' command", _label(observed), state)
        return DeviceCommandResult(CONFIRMATION_TIMEOUT, state, light_state=_label(observed), reason="state_mismatch")

    offline_after = _offline_after()
    if offline_after > 0:
        try:
            latest = await run_in_threadpool(database.get_device_state, device_id)
        except Exception:
            latest = None
        if latest is None or float(latest["age_seconds"]) > offline_after:
            logger.warning("No acknowledgement and no sign of life for over %.0fs: device offline", offline_after)
            return DeviceCommandResult(DEVICE_OFFLINE, state, reason="no_recent_ack")

    reason = "ack_lookup_failed" if lookup_errors else "no_ack"
    logger.warning("No acknowledgement within %.1fs (%s)", _ack_timeout(), reason)
    return DeviceCommandResult(CONFIRMATION_TIMEOUT, state, reason=reason)


async def _wait_for_ack(device_id: str, after_id: int, wanted: int) -> Tuple[bool, Optional[int], int]:
    """Poll for acknowledgements newer than `after_id`.
    Returns (matched, last_mismatching_state_or_None, number_of_failed_lookups)."""
    deadline = time.monotonic() + _ack_timeout()
    interval = _poll_interval()
    observed: Optional[int] = None
    errors = 0
    while True:
        try:
            rows = await run_in_threadpool(database.find_ack_after, device_id, after_id)
        except Exception as exc:
            errors += 1
            logger.warning("Acknowledgement lookup failed: %s", type(exc).__name__)
            rows = []
        for row in rows:
            after_id = max(after_id, int(row["id"]))
            if int(row["state"]) == wanted:
                return True, None, errors
            observed = int(row["state"])        # the relay reported the OTHER state; keep waiting for a match
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False, observed, errors
        await asyncio.sleep(min(interval, remaining))