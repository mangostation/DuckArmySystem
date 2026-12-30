"""All Ducks together: Stop All, the Arena Boundary, Test Maneuvers, Waypoints and Go To."""

from __future__ import annotations

import asyncio
import math
import uuid

from .config import SystemConfig
from .driver import DriverError, DuckDriver
from .geometry import Pose, body_to_map, wrap_angle
from .goto import run_goto
from .maneuvers import MANEUVERS, run_maneuver
from .protocol import BodyVelocity
from .recorder import NullRecorder, Recorder
from .sim import SimDuck
from .waypoints import WaypointError, WaypointStore


class FleetError(Exception):
    pass


class Fleet:
    def __init__(self, cfg: SystemConfig, recorder: Recorder | None = None,
                 sim_realistic: bool = True, waypoints: WaypointStore | None = None):
        self.cfg = cfg
        self.waypoints = waypoints or WaypointStore(
            cfg.waypoints_path, inside=cfg.arena.inside_boundary)
        self.sim_realistic = sim_realistic
        self.sims: dict[str, SimDuck] = {}  # each duck's built-in Simulated Duck
        self.recorder = recorder or NullRecorder()
        self.drivers: dict[str, DuckDriver] = {}
        for dc in cfg.ducks:
            drv = DuckDriver(dc, self.recorder)
            drv.guard = self._guard
            drv.on_pose = self._on_pose
            self.drivers[dc.name] = drv
        self._out_of_bounds = {name: False for name in self.drivers}
        self._maneuvers: dict[str, asyncio.Task] = {}
        self._gotos: dict[str, tuple[asyncio.Task, str]] = {}  # duck -> (task, waypoint id)
        self.runs: dict[str, dict] = {}  # run_id -> maneuver result (+ measurement)
        self.last_run: dict[str, str] = {}  # duck -> run_id
        self._tasks: list[asyncio.Task] = []
        self._bg: set[asyncio.Task] = set()

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        for i, (name, drv) in enumerate(self.drivers.items()):
            sim = SimDuck(name, drv.cfg.start_pose, 0, seed=i, realistic=self.sim_realistic,
                          firmware=drv.cfg.firmware,
                          model="inhouse" if drv.cfg.model == "inhouse" else "wonderduck")
            await sim.start()
            self.sims[name] = sim
            drv.sim_port = sim.port
        for drv in self.drivers.values():
            self._tasks.append(asyncio.create_task(drv.run(), name=f"duck-{drv.name}"))

    async def close(self) -> None:
        try:
            await asyncio.wait_for(self.stop_all(), 3)
        except asyncio.TimeoutError:
            pass
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        for sim in self.sims.values():
            await sim.stop()
        self.recorder.close()

    def driver(self, name: str) -> DuckDriver:
        try:
            return self.drivers[name]
        except KeyError:
            raise FleetError(f"沒有這隻鴨子：{name}") from None

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)

    # ------------------------------------------------------------------ commands
    async def arm(self, name: str) -> None:
        await self.driver(name).arm()

    async def stop(self, name: str) -> bool:
        await self._cancel_jobs(name)
        return await self.driver(name).stop()

    async def stop_all(self) -> dict[str, bool]:
        for name in {*self._maneuvers, *self._gotos}:
            await self._cancel_jobs(name)
        names = list(self.drivers)
        results = await asyncio.gather(*(self.drivers[n].stop() for n in names),
                                       return_exceptions=True)
        return {n: (r is True) for n, r in zip(names, results)}

    def teleop(self, name: str, cmd: BodyVelocity) -> None:
        drv = self.driver(name)
        if name in self._maneuvers:
            raise FleetError("測試動作執行中，遙控已停用")
        if name in self._gotos and (cmd.vx or cmd.vy or cmd.omega):
            # the operator takes over: driving by hand cancels Go To
            self._gotos[name][0].cancel()
        drv.set_command(cmd)

    async def set_source(self, name: str, source: str) -> None:
        """Switch a duck between real and virtual. The virtual duck restarts at the Start Pose."""
        drv = self.driver(name)
        self._check_idle(name)
        if source == "sim" and drv.source != "sim":
            self.sims[name].reset(drv.cfg.start_pose)
        await drv.set_source(source)
        self._out_of_bounds[name] = False

    async def skill(self, name: str, skill: str) -> dict:
        self._check_idle(name)
        return await self.driver(name).skill(skill)

    def mouth(self, name: str, opening: float) -> None:
        self.driver(name).set_mouth(opening)

    async def rest(self, name: str) -> None:
        await self._cancel_jobs(name)
        await self.driver(name).rest()

    def reset_pose(self, name: str, pose: Pose | None = None) -> None:
        drv = self.driver(name)
        drv.reset_pose(pose)
        p = drv.pose
        self._out_of_bounds[name] = not self.cfg.arena.inside_boundary(p.x, p.y)

    # ------------------------------------------------------------------ test maneuvers
    def start_maneuver(self, name: str, maneuver: str) -> str:
        drv = self.driver(name)
        if maneuver not in MANEUVERS:
            raise FleetError(f"未知的測試動作：{maneuver}")
        self._check_idle(name)
        if not drv.can_move:
            raise FleetError("尚未啟動，無法執行測試動作")
        run_id = uuid.uuid4().hex[:8]
        task = asyncio.create_task(self._run(name, maneuver, run_id))
        self._maneuvers[name] = task
        return run_id

    async def _run(self, name: str, maneuver: str, run_id: str) -> None:
        drv = self.drivers[name]
        drv.event(f"開始測試動作：{MANEUVERS[maneuver].label}")
        try:
            result = await run_maneuver(drv, MANEUVERS[maneuver])
        except asyncio.CancelledError:
            drv.event("測試動作已中止")
            raise
        except DriverError as exc:
            drv.event(f"測試動作失敗：{exc}")
            return
        finally:
            drv.clear_command()
            self._maneuvers.pop(name, None)
        result.update({"run_id": run_id, "duck": name, "measured_end": None})
        self.runs[run_id] = result
        self.last_run[name] = run_id
        self.recorder.calibration({"kind": "maneuver", **result})
        drv.event("測試動作完成，請量測實際終點")

    async def _cancel_jobs(self, name: str) -> None:
        """Cancel this duck's running Test Maneuver or Go To and wait until it has let go."""
        tasks = [t for t in (self._maneuvers.get(name), self._gotos.get(name, (None,))[0]) if t]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _check_idle(self, name: str) -> None:
        if name in self._maneuvers:
            raise FleetError("測試動作執行中，請先停止")
        if name in self._gotos:
            raise FleetError("正在前往點位，請先停止")

    # ------------------------------------------------------------------ waypoints / go to
    def add_waypoint(self, name: str, x: float, y: float, theta: float | None = None) -> dict:
        return self.waypoints.add(name, x, y, theta).to_dict()

    def rename_waypoint(self, wp_id: str, name: str) -> dict:
        return self.waypoints.rename(wp_id, name).to_dict()

    def delete_waypoint(self, wp_id: str) -> None:
        busy = [d for d, (_, target) in self._gotos.items() if target == wp_id]
        if busy:
            raise FleetError(f"{'、'.join(busy)} 正在前往這個點位，請先停止")
        self.waypoints.delete(wp_id)

    def start_goto(self, name: str, wp_id: str) -> None:
        drv = self.driver(name)
        wp = self.waypoints.get(wp_id)
        self._check_idle(name)
        if not drv.can_move:
            raise FleetError("尚未啟動，無法前往")
        if not drv.estimator.trusted:
            raise FleetError("姿態不可信，請先校正再前往")
        task = asyncio.create_task(self._goto(name, wp))
        self._gotos[name] = (task, wp.id)

    async def _goto(self, name: str, wp) -> None:
        drv = self.drivers[name]
        drv.event(f"前往點位：{wp.name}")
        try:
            result = await run_goto(drv, wp)
        except asyncio.CancelledError:
            drv.event(f"前往 {wp.name} 已中止")
            raise
        except DriverError as exc:
            drv.event(f"前往 {wp.name} 失敗：{exc}")
            return
        finally:
            drv.clear_command()
            self._gotos.pop(name, None)
        drv.event(f"已到達 {wp.name}（推算誤差 {result['error_m'] * 100:.1f} cm）")
        self.recorder.calibration({"kind": "goto", "duck": name, **result})

    def record_measurement(self, run_id: str, measured: Pose) -> dict:
        """Store the tape-measured end pose and the dead-reckoning error against it."""
        run = self.runs.get(run_id)
        if run is None:
            raise FleetError(f"找不到測試紀錄：{run_id}")
        est, ideal = run["estimated_end"], run["ideal_end"]

        def err(p: dict) -> dict:
            dx, dy = p["x"] - measured.x, p["y"] - measured.y
            return {"dx": dx, "dy": dy, "dist": math.hypot(dx, dy),
                    "dtheta_deg": math.degrees(wrap_angle(p["theta"] - measured.theta))}

        run["measured_end"] = measured.to_dict()
        run["estimate_error"] = err(est)  # what Dead Reckoning got wrong
        run["command_error"] = err(ideal)  # how far the duck strayed from the open-loop ideal
        self.recorder.calibration({"kind": "measurement", "run_id": run_id, "duck": run["duck"],
                                   "maneuver": run["maneuver"], **{k: run[k] for k in
                                   ("start", "ideal_end", "estimated_end", "measured_end",
                                    "estimate_error", "command_error")}})
        return run

    # ------------------------------------------------------------------ arena boundary
    def _on_pose(self, drv: DuckDriver) -> None:
        p = drv.pose
        outside = not self.cfg.arena.inside_boundary(p.x, p.y)
        was_outside = self._out_of_bounds[drv.name]
        self._out_of_bounds[drv.name] = outside
        if outside and not was_outside:
            drv.event("推算姿態越過場地邊界，自動停止")
            drv.clear_command()
            self._spawn(self.stop(drv.name))

    def _guard(self, drv: DuckDriver, cmd: BodyVelocity) -> BodyVelocity:
        """While outside the boundary, only allow commands that don't push further out."""
        if not self._out_of_bounds[drv.name]:
            return cmd
        p, a = drv.pose, self.cfg.arena
        m = a.boundary_margin
        vxw, vyw = body_to_map(p.theta, cmd.vx, cmd.vy)
        outward = ((p.x < m and vxw < 0) or (p.x > a.width - m and vxw > 0)
                   or (p.y < m and vyw < 0) or (p.y > a.height - m and vyw > 0))
        return BodyVelocity(0.0, 0.0, cmd.omega) if outward else cmd

    # ------------------------------------------------------------------ view
    def snapshot(self) -> dict:
        ducks = []
        for name, drv in self.drivers.items():
            snap = drv.snapshot()
            snap["out_of_bounds"] = self._out_of_bounds[name]
            snap["maneuver_running"] = name in self._maneuvers
            snap["goto"] = self._gotos[name][1] if name in self._gotos else None
            rid = self.last_run.get(name)
            snap["last_run"] = self.runs.get(rid) if rid else None
            ducks.append(snap)
        return {"ducks": ducks, "waypoints": [w.to_dict() for w in self.waypoints.all()]}

    def describe(self) -> dict:
        a = self.cfg.arena
        return {
            "arena": {"width": a.width, "height": a.height, "boundary_margin": a.boundary_margin},
            "maneuvers": [{"name": m.name, "label": m.label} for m in MANEUVERS.values()],
            "ducks": [{"name": d.name, "model": d.model, "start_pose": d.start_pose.to_dict(),
                       "has_real": d.has_real, "can_strafe": d.can_strafe, "can_rest": d.model != "inhouse", "can_mouth": d.model != "inhouse",
                       "linear_speed": d.linear_speed, "turn_speed": d.turn_speed}
                      for d in self.cfg.ducks],
        }
