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


def input_msg(seq: int, sticks: Sticks = NEUTRAL, active: bool = True) -> dict:
    return {
        "type": "input",
        "seq": seq,
        "left_x": sticks.left_x,
        "left_y": sticks.left_y,
        "right_x": sticks.right_x,
        "right_y": 0,
        "head_stick": [0, 0],
        "left_trigger": 0,
        "right_trigger": 0,
        "buttons": [],
        "active": active,
        "mouth_held": False,
    }


def action_msg(name: str, request_id: int) -> dict:
    return {"type": "action", "name": name, "request_id": request_id}


def set_speed_msg(linear_speed: float, turn_speed: float) -> dict:
    return {"type": "set_speed", "linear_speed": linear_speed, "turn_speed": turn_speed}


def can_move(controls: dict, status: dict) -> bool:
    """All conditions the WonderDuck docs require before sending non-zero motion input."""
    return (
        controls.get("armed") is True
        and controls.get("control_owned") is True
        and controls.get("mode") == "drive"
        and status.get("robotd_connected") is True
        and status.get("healthy") is True
        and status.get("motion_enabled") is True
        and status.get("motion_homed") is True
        and status.get("rest_phase") == "idle"
        and status.get("fallen") is not True
        and status.get("limp") is not True
    )
