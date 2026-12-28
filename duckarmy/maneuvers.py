"""Test Maneuvers: fixed open-loop timed moves used to measure dead-reckoning error."""

from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass

from .driver import DriverError, DuckDriver
from .geometry import Pose, advance
from .protocol import BodyVelocity

SETTLE_S = 0.6  # pause between segments and before reading the final estimate


@dataclass(frozen=True)
class Segment:
    kind: str  # forward | lateral | turn | pause
    amount: float  # metres (forward/lateral, + = forward/left), radians (turn, + = CCW), seconds


@dataclass(frozen=True)
class Maneuver:
    name: str
    label: str
    segments: tuple[Segment, ...]


def _square(side: float) -> tuple[Segment, ...]:
    return tuple(s for _ in range(4) for s in (Segment("forward", side), Segment("turn", math.pi / 2)))


MANEUVERS: dict[str, Maneuver] = {m.name: m for m in [
    Maneuver("forward_0_5m", "前進 0.5 m", (Segment("forward", 0.5),)),
    Maneuver("forward_1m", "前進 1 m", (Segment("forward", 1.0),)),
    Maneuver("backward_0_5m", "後退 0.5 m", (Segment("forward", -0.5),)),
    Maneuver("lateral_left_0_3m", "左橫移 0.3 m", (Segment("lateral", 0.3),)),
    Maneuver("turn_left_90", "原地左轉 90°", (Segment("turn", math.pi / 2),)),
    Maneuver("turn_right_90", "原地右轉 90°", (Segment("turn", -math.pi / 2),)),
    Maneuver("turn_left_360", "原地左轉 360°", (Segment("turn", 2 * math.pi),)),
    Maneuver("square_0_5m", "0.5 m 正方形（逆時針）", _square(0.5)),
]}


def segment_command(seg: Segment, linear_speed: float, turn_speed: float) -> tuple[BodyVelocity, float]:
    """Full-limit command and its duration for one segment."""
    sign = 1.0 if seg.amount >= 0 else -1.0
    if seg.kind == "forward":
        return BodyVelocity(vx=sign * linear_speed), abs(seg.amount) / linear_speed
    if seg.kind == "lateral":
        return BodyVelocity(vy=sign * linear_speed), abs(seg.amount) / linear_speed
    if seg.kind == "turn":
        return BodyVelocity(omega=sign * turn_speed), abs(seg.amount) / turn_speed
    if seg.kind == "pause":
        return BodyVelocity(), abs(seg.amount)
    raise ValueError(seg.kind)


def ideal_end_pose(start: Pose, maneuver: Maneuver, linear_speed: float, turn_speed: float) -> Pose:
    pose = start
    for seg in maneuver.segments:
        cmd, dur = segment_command(seg, linear_speed, turn_speed)
        pose = advance(pose, cmd.vx, cmd.vy, cmd.omega, dur)
    return pose


async def run_maneuver(driver: DuckDriver, maneuver: Maneuver) -> dict:
    """Drive the maneuver; returns start, ideal end and estimated end poses."""
    if not driver.can_move:
        raise DriverError("尚未啟動，無法執行測試動作")
    cfg = driver.cfg
    loop = asyncio.get_running_loop()
    start = driver.pose
    start_trusted = driver.estimator.trusted
    try:
        for seg in maneuver.segments:
            cmd, duration = segment_command(seg, cfg.linear_speed, cfg.turn_speed)
            end = loop.time() + duration
            while loop.time() < end:
                if not driver.can_move:
                    raise DriverError("執行中失去可運動狀態，已中止")
                driver.set_command(cmd, ttl=0.2)
                await asyncio.sleep(min(0.05, max(0.0, end - loop.time())))
            driver.clear_command()
            await asyncio.sleep(SETTLE_S)
    finally:
        driver.clear_command()
    estimated = driver.pose
    return {
        "maneuver": maneuver.name,
        "label": maneuver.label,
        "start": start.to_dict(),
        "ideal_end": ideal_end_pose(start, maneuver, cfg.linear_speed, cfg.turn_speed).to_dict(),
        "estimated_end": estimated.to_dict(),
        "trusted": start_trusted and driver.estimator.trusted,
        "linear_speed": cfg.linear_speed,
        "turn_speed": cfg.turn_speed,
        "velocity_scale": list(cfg.velocity_scale),
        "yaw_source": cfg.yaw_source,
    }
