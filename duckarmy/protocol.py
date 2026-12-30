"""Duck Protocol messages (a subset of the WonderDuck /control interface, see ADR 0001).

The device rejects unknown fields, so builders here emit exactly the documented ones.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class BodyVelocity:
    """Body Velocity Command: forward vx and leftward vy in m/s, counter-clockwise omega in rad/s."""

    vx: float = 0.0
    vy: float = 0.0
    omega: float = 0.0

    @property
    def is_zero(self) -> bool:
        return self.vx == 0 and self.vy == 0 and self.omega == 0


ZERO = BodyVelocity()


@dataclass(frozen=True)
class Sticks:
    left_x: float = 0.0
    left_y: float = 0.0
    right_x: float = 0.0

    @property
    def is_neutral(self) -> bool:
        return self.left_x == 0 and self.left_y == 0 and self.right_x == 0


NEUTRAL = Sticks()


def _clamp(v: float, lo: float = -1.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, v))


def velocity_to_sticks(
    cmd: BodyVelocity,
    linear_speed: float,
    turn_speed: float,
    lateral_stick_sign: float = -1.0,
    turn_stick_sign: float = -1.0,
) -> Sticks:
    """Map a body velocity onto drive-mode sticks, assuming full deflection == set_speed limit."""
    return Sticks(
        left_x=_clamp(lateral_stick_sign * cmd.vy / linear_speed),
        left_y=_clamp(cmd.vx / linear_speed),
        right_x=_clamp(turn_stick_sign * cmd.omega / turn_speed),
    )


# "studio": what WonderDuck Studio speaks on the current (newer than documented) firmware. This is
#   the reference (ADR 0003). /control without ?client, input takes only the required fields,
#   action takes no request_id (its action_result is matched by name), no control_owned.
# "doc": the older API document (firmware v0.1.5 / service 0.2.0), kept for comparison.
FIRMWARES = ("studio", "doc")


def input_msg(seq: int, sticks: Sticks = NEUTRAL, active: bool = True,
              firmware: str = "studio", mouth: float = 0.0) -> dict:
    """The required fields; "doc" firmware also gets head_stick and an explicit mouth_held.

    mouth: 0 = closed .. 1 = open. Studio's 嘴部開合 slider drives left_trigger the same way.
    """
    msg = {
        "type": "input",
        "seq": seq,
        "left_x": sticks.left_x,
        "left_y": sticks.left_y,
        "right_x": sticks.right_x,
        "right_y": 0,
        "left_trigger": mouth,
        "right_trigger": 0,
        "buttons": [],
        "active": active,
    }
    if firmware == "doc":
        msg["head_stick"] = [0, 0]
        msg["mouth_held"] = mouth > 0.5
    return msg


def action_msg(name: str, request_id: int | None = None) -> dict:
    msg = {"type": "action", "name": name}
    if request_id is not None:
        msg["request_id"] = request_id
    return msg


def set_speed_msg(linear_speed: float, turn_speed: float) -> dict:
    return {"type": "set_speed", "linear_speed": linear_speed, "turn_speed": turn_speed}


def owns_control(controls: dict) -> bool:
    """Whether this session holds manual control.

    Firmware matching the API doc reports control_owned. Current firmware (what Studio talks to)
    does not: it allows a single /control session and reports only human_owner, which is
    "web" (our session) or "gamepad" (a physical controller) or null; Studio treats anything
    but "gamepad" as usable, and so do we.
    """
    if "control_owned" in controls:
        return controls["control_owned"] is True
    return (controls.get("human_connected") is True
            and controls.get("human_owner") in (None, "web", "app"))


def can_move(controls: dict, status: dict) -> bool:
    """All conditions the WonderDuck docs require before sending non-zero motion input."""
    return (
        controls.get("armed") is True
        and owns_control(controls)
        and controls.get("mode") == "drive"
        and status.get("robotd_connected") is True
        and status.get("healthy") is True
        and status.get("motion_enabled") is True
        and status.get("motion_homed") is True
        and status.get("rest_phase") == "idle"
        and status.get("fallen") is not True
        and status.get("limp") is not True
    )
