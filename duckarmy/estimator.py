"""Dead Reckoning: Pose from body velocity integration + IMU yaw (see ADR 0002)."""

from __future__ import annotations

import math
from typing import Sequence

from .geometry import Pose, body_to_map, wrap_angle, yaw_from_quat


class DeadReckoner:
    """Integrates status samples into a Pose on the Map.

    Heading comes from imu_quat yaw (offset so that the first sample after a reset matches the
    reset pose), or from integrating the reported turn rate. Position integrates the forward and
    lateral velocity held from the previous sample, rotated by the mid-interval heading.
    """

    def __init__(
        self,
        start_pose: Pose,
        yaw_source: str = "imu_quat",
        velocity_scale: Sequence[float] = (1.0, 1.0, 1.0),
        max_gap_s: float = 0.5,
        deadband: float = 0.005,
    ):
        self.yaw_source = yaw_source
        self.velocity_scale = tuple(velocity_scale)
        self.max_gap_s = max_gap_s
        self.deadband = deadband
        self.pose = start_pose
        self.trusted = True
        self.untrusted_reason: str | None = None
        self._yaw_offset: float | None = None
        self._last_t: float | None = None
        self._last_vel: tuple[float, float, float] = (0.0, 0.0, 0.0)

    # --- Pose Correction -------------------------------------------------------------------
    def reset(self, pose: Pose) -> None:
        """Overwrite the estimate (manual correction now; camera/markers later)."""
        self.pose = pose
        self.trusted = True
        self.untrusted_reason = None
        self._yaw_offset = None
        self._last_t = None
        self._last_vel = (0.0, 0.0, 0.0)

    def mark_untrusted(self, reason: str) -> None:
        self.trusted = False
        self.untrusted_reason = reason
        self._last_t = None  # never integrate across the outage
        self._last_vel = (0.0, 0.0, 0.0)

    # --- integration -----------------------------------------------------------------------
    def _scaled_velocity(self, velocity) -> tuple[float, float, float]:
        if velocity is None or len(velocity) < 3:
            return (0.0, 0.0, 0.0)
        out = []
        for v, k in zip(velocity[:3], self.velocity_scale):
            v = float(v) * k
            out.append(0.0 if abs(v) < self.deadband else v)
        return tuple(out)  # type: ignore[return-value]

    def _imu_heading(self, quat) -> float | None:
        if self.yaw_source != "imu_quat" or quat is None or len(quat) != 4:
            return None
        raw = yaw_from_quat(quat)
        if self._yaw_offset is None:
            self._yaw_offset = wrap_angle(self.pose.theta - raw)
        return wrap_angle(raw + self._yaw_offset)

    def update(self, t: float, velocity=None, quat=None) -> Pose:
        """Feed one status sample taken at monotonic time t (seconds)."""
        vel = self._scaled_velocity(velocity)
        heading = self._imu_heading(quat)

        if self._last_t is None:
            self._last_t = t
            self._last_vel = vel
            if heading is not None:
                self.pose = Pose(self.pose.x, self.pose.y, heading)
            return self.pose

        dt = t - self._last_t
        if dt <= 0:
            return self.pose
        if dt > self.max_gap_s:
            self.mark_untrusted(f"status gap {dt:.2f}s")
            self._last_t = t
            self._last_vel = vel
            if heading is not None:
                self.pose = Pose(self.pose.x, self.pose.y, heading)
            return self.pose

        vf, vl, w = self._last_vel
        theta0 = self.pose.theta
        theta1 = heading if heading is not None else wrap_angle(theta0 + w * dt)
        mid = theta0 + wrap_angle(theta1 - theta0) / 2
        dx, dy = body_to_map(mid, vf, vl)
        self.pose = Pose(self.pose.x + dx * dt, self.pose.y + dy * dt, theta1)
        self._last_t = t
        self._last_vel = vel
        return self.pose


def heading_deg(pose: Pose) -> float:
    return math.degrees(pose.theta)
