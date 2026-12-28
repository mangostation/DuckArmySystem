"""Map geometry.

Map frame: origin at the arena's bottom-left corner, x to the right, y up,
theta measured counter-clockwise from +x. Metres and radians.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Sequence


@dataclass(frozen=True)
class Pose:
    x: float
    y: float
    theta: float

    def to_dict(self) -> dict:
        return {"x": self.x, "y": self.y, "theta": self.theta}

    @classmethod
    def from_seq(cls, seq: Sequence[float]) -> "Pose":
        x, y, theta = seq
        return cls(float(x), float(y), float(theta))


def wrap_angle(a: float) -> float:
    """Wrap an angle to [-pi, pi)."""
    return (a + math.pi) % (2 * math.pi) - math.pi


def yaw_from_quat(q: Sequence[float]) -> float:
    """Yaw (rotation about z) of a [w, x, y, z] quaternion."""
    w, x, y, z = q
    return math.atan2(2.0 * (w * z + x * y), 1.0 - 2.0 * (y * y + z * z))


def quat_from_yaw(yaw: float) -> list[float]:
    return [math.cos(yaw / 2), 0.0, 0.0, math.sin(yaw / 2)]


def body_to_map(theta: float, v_forward: float, v_lateral: float) -> tuple[float, float]:
    """Rotate a body-frame velocity (forward, left) into the map frame."""
    c, s = math.cos(theta), math.sin(theta)
    return v_forward * c - v_lateral * s, v_forward * s + v_lateral * c


def advance(pose: Pose, v_forward: float, v_lateral: float, omega: float, dt: float) -> Pose:
    """Exact motion under a constant body velocity (twist) for dt seconds."""
    th0 = pose.theta
    th1 = th0 + omega * dt
    if abs(omega * dt) < 1e-9:
        ic, is_ = math.cos(th0) * dt, math.sin(th0) * dt
    else:
        ic = (math.sin(th1) - math.sin(th0)) / omega  # integral of cos(theta) over dt
        is_ = -(math.cos(th1) - math.cos(th0)) / omega  # integral of sin(theta) over dt
    dx = v_forward * ic - v_lateral * is_
    dy = v_forward * is_ + v_lateral * ic
    return Pose(pose.x + dx, pose.y + dy, wrap_angle(th1))
