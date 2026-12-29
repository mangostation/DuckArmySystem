"""Go To: walk a duck to a Waypoint, closed-loop on its dead-reckoned Pose.

Turn toward the target, walk to it while steering, then (if the waypoint has a heading)
turn to face it. Only forward walking and turning are used, so in-house ducks (no strafe)
work the same. Accuracy is that of Dead Reckoning: arriving means the *estimate* is there.
"""
from __future__ import annotations

import asyncio
import math

from .driver import DriverError, DuckDriver
from .geometry import Pose, wrap_angle
from .protocol import BodyVelocity
from .waypoints import Waypoint

ARRIVE_M = 0.05  # position reached when the estimate is this close
HEADING_TOL = math.radians(8)  # final heading reached
TURN_FIRST = math.radians(35)  # bearing error above this: turn before walking
# While turning toward the target, keep creeping forward: WonderDuck's gait barely turns
# in place at low speed but turns well while walking (radius = creep / turn speed, a few cm).
CREEP = 0.3
CREEP_MIN_DIST = 0.15  # closer than this, turn without creeping, or it would circle the point
K_LIN = 1.5  # 1/s: slow down over the last stretch
MIN_LIN = 0.4  # ... but not below this fraction of linear_speed (small commands stall the gait)
K_ANG = 2.0  # 1/s: steering gain while walking
PERIOD_S = 0.05


def goto_step(pose: Pose, wp: Waypoint, linear_speed: float, turn_speed: float
              ) -> tuple[BodyVelocity, str]:
    """One control step: the command and the phase (turning / walking / facing / arrived)."""
    dx, dy = wp.x - pose.x, wp.y - pose.y
    dist = math.hypot(dx, dy)
    if dist > ARRIVE_M:
        err = wrap_angle(math.atan2(dy, dx) - pose.theta)
        if abs(err) > TURN_FIRST:
            creep = CREEP * linear_speed if dist > CREEP_MIN_DIST else 0.0
            return BodyVelocity(vx=creep, omega=math.copysign(turn_speed, err)), "turning"
        vx = max(MIN_LIN * linear_speed, min(linear_speed, K_LIN * dist))
        omega = max(-turn_speed, min(turn_speed, K_ANG * err))
        return BodyVelocity(vx=vx, omega=omega), "walking"
    if wp.theta is not None:
        err = wrap_angle(wp.theta - pose.theta)
        if abs(err) > HEADING_TOL:
            return BodyVelocity(omega=math.copysign(turn_speed, err)), "facing"
    return BodyVelocity(), "arrived"


def goto_timeout(pose: Pose, wp: Waypoint, linear_speed: float, turn_speed: float) -> float:
    """Generous time budget: three times the straight-line walk, plus two full turns, plus 10 s."""
    dist = math.hypot(wp.x - pose.x, wp.y - pose.y)
    return 10.0 + 3.0 * dist / linear_speed + 2.0 * (2 * math.pi) / turn_speed


async def run_goto(driver: DuckDriver, wp: Waypoint, on_phase=None) -> dict:
    """Drive until arrived; raises DriverError if the duck stops being movable or time runs out."""
    if not driver.can_move:
        raise DriverError("尚未啟動，無法前往")
    if not driver.estimator.trusted:
        raise DriverError("姿態不可信，請先校正再前往")
    cfg = driver.cfg
    loop = asyncio.get_running_loop()
    start = driver.pose
    deadline = loop.time() + goto_timeout(start, wp, cfg.linear_speed, cfg.turn_speed)
    phase = None
    try:
        while True:
            if not driver.can_move:
                raise DriverError("前往途中失去可運動狀態，已中止")
            if not driver.estimator.trusted:
                raise DriverError("前往途中姿態變得不可信，已中止")
            if loop.time() > deadline:
                raise DriverError("逾時未到達，已中止（原地轉不動或被擋住？）")
            cmd, new_phase = goto_step(driver.pose, wp, cfg.linear_speed, cfg.turn_speed)
            if new_phase != phase:
                phase = new_phase
                if on_phase is not None:
                    on_phase(phase)
            if phase == "arrived":
                break
            driver.set_command(cmd, ttl=0.3)
            await asyncio.sleep(PERIOD_S)
    finally:
        driver.clear_command()
    end = driver.pose
    return {"waypoint": wp.to_dict(), "start": start.to_dict(), "end": end.to_dict(),
            "error_m": math.hypot(wp.x - end.x, wp.y - end.y)}
