"""The `control_light` tool: calls device_service.set_light(), which publishes through the EXISTING publisher
(publish_light_state in app/router/voice.py -> MQTT topic relayCtr) and waits for the relay's own
acknowledgement on relayACK. This module never publishes anything itself."""
import logging
import os
from typing import Any, Dict

from app.services import device_service
from app.tools.registry import Tool, ToolContext, ToolResult

logger = logging.getLogger("nfc-welcome.tools")

DESCRIPTION = (
    "Turns the office/lab light relay on or off. Call this ONLY when the person is clearly asking you, right now, "
    "to turn the light on or off (e.g. 'turn on the light', 'could you switch the lights off'). "
    "Do NOT call it for questions or discussion about lights ('how do LEDs work', 'why turn lights off when "
    "leaving'), for hypotheticals, or for future/conditional requests ('turn it on when I leave') - nothing here "
    "can schedule or react to events. If the person wants the light changed but did not say on or off, ask them "
    "which one instead of calling the tool. Never call it with a guessed state."
)

PARAMETERS = {
    "type": "object",
    "properties": {"state": {"type": "string", "enum": ["on", "off"], "description": "Desired light state."}},
    "required": ["state"],
    "additionalProperties": False,
}


def _authorized(ctx: ToolContext) -> bool:
    """Every NFC-authenticated employee may control the light, unless DEVICE_CONTROL_ALLOWED_EMPLOYEE_IDS
    (comma-separated employee ids / card ids) is set - then only those employees may."""
    allowed = {p.strip() for p in os.getenv("DEVICE_CONTROL_ALLOWED_EMPLOYEE_IDS", "").split(",") if p.strip()}
    return not allowed or ctx.employee_code in allowed


# async def _handle(arguments: Dict[str, Any], ctx: ToolContext) -> ToolResult:
#     state = arguments["state"]
#     if await device_service.set_light(state):
#         return ToolResult(
#             success=True,
#             # Deliberate wording: a published message is not proof the relay switched (no feedback channel).
#             message=(f"The command to turn the light {state} was sent to the device broker. The light's actual "
#                      "state is not confirmed. Say the command was sent; do not claim the light definitely changed."),
#             user_message=f"I've sent the command to turn {state} the light.",
#             data={"state": state},
#         )
#     return ToolResult(
#         success=False,
#         message="The command could NOT be sent (the device broker is unreachable or rejected it). Nothing was changed.",
#         user_message="I couldn't send the light command. Please try again.",
#         data={"state": state},
#     )


def build_light_tool() -> Tool:
    return Tool(name="control_light", description=DESCRIPTION, parameters=PARAMETERS, handler=_handle,
                device="light", once_per_turn=True, authorize=_authorized)
def _user_message(result: device_service.DeviceCommandResult) -> str:
    """The sentence the assistant speaks. Chosen by the BACKEND from the status, so it is always truthful."""
    s = result.requested_state
    return {
        device_service.ALREADY_IN_STATE: f"The lights are already {s}.",
        device_service.STATE_CHANGED: f"The lights have been turned {s}.",
        device_service.CONFIRMATION_TIMEOUT: f"I sent the command, but couldn't confirm whether the lights turned {s}.",
        device_service.DEVICE_OFFLINE: "I can't reach the light controller right now.",
        device_service.UNKNOWN_STATE: "I can't verify the current light state right now.",
        device_service.PUBLISH_FAILED: "I couldn't send the light command.",
    }.get(result.status, "I couldn't complete the light command.")


def _llm_message(result: device_service.DeviceCommandResult) -> str:
    """What the LLM sees: facts only, including what is NOT known."""
    s = result.requested_state
    return {
        device_service.ALREADY_IN_STATE: f"The relay was already {s}. No command was sent.",
        device_service.STATE_CHANGED: f"The relay controller reported that the relay is now {s}.",
        device_service.CONFIRMATION_TIMEOUT: (f"The command was sent, but the controller did NOT confirm that the relay "
                                              f"is {s}. The real state is unknown."),
        device_service.DEVICE_OFFLINE: "The light controller is not responding. Nothing was confirmed.",
        device_service.UNKNOWN_STATE: "The current relay state could not be verified. No command was sent.",
        device_service.PUBLISH_FAILED: "The command could NOT be sent. Nothing was changed.",
    }.get(result.status, "The result is unknown. Nothing was confirmed.")


async def _handle(arguments: Dict[str, Any], ctx: ToolContext) -> ToolResult:
    state = arguments["state"]
    result = await device_service.set_light(state)
    logger.info("control_light %s -> %s%s", state, result.status, f" ({result.reason})" if result.reason else "")
    return ToolResult(
        success=result.success,                 # True ONLY for already_in_state / state_changed
        message=_llm_message(result),
        user_message=_user_message(result),
        data={"status": result.status, "requested_state": state,
              "light_state": result.light_state, "reason": result.reason},
    )
