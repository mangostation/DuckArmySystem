"""Web UI backend: serves the 2D Map page and a WebSocket for snapshots and operator commands.

Bind to localhost unless the network is trusted: like the ducks themselves, there is no auth.
"""

from __future__ import annotations

import asyncio
import json
import math
from pathlib import Path

from aiohttp import WSMsgType, web

from ..driver import DriverError
from ..fleet import Fleet, FleetError
from ..geometry import Pose
from ..protocol import BodyVelocity
from ..waypoints import WaypointError

STATIC = Path(__file__).parent / "static"
SNAPSHOT_PERIOD = 0.1


def _pose_arg(raw: dict | None, degrees: bool) -> Pose | None:
    if raw is None:
        return None
    theta = float(raw["theta"])
    return Pose(float(raw["x"]), float(raw["y"]), math.radians(theta) if degrees else theta)


class WebServer:
    def __init__(self, fleet: Fleet):
        self.fleet = fleet
        self.app = web.Application()
        self.app.add_routes([
            web.get("/", self._index),
            web.get("/api/describe", self._describe),
            web.get("/ws", self._ws),
        ])
        self._runner: web.AppRunner | None = None

    async def start(self, host: str, port: int) -> None:
        self._runner = web.AppRunner(self.app)
        await self._runner.setup()
        await web.TCPSite(self._runner, host, port).start()

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()

    async def _index(self, _req):
        return web.FileResponse(STATIC / "index.html")

    async def _describe(self, _req):
        return web.json_response(self.fleet.describe())

    async def _ws(self, req: web.Request):
        ws = web.WebSocketResponse(heartbeat=5)
        await ws.prepare(req)
        await ws.send_json({"type": "describe", **self.fleet.describe()})

        async def push():
            try:
                while not ws.closed:
                    await ws.send_str(json.dumps({"type": "snapshot", **self.fleet.snapshot()},
                                                 ensure_ascii=False))
                    await asyncio.sleep(SNAPSHOT_PERIOD)
            except ConnectionError:
                pass  # browser went away

        pusher = asyncio.create_task(push())
        handlers: set[asyncio.Task] = set()
        try:
            async for raw in ws:
                if raw.type != WSMsgType.TEXT:
                    continue
                try:
                    msg = json.loads(raw.data)
                except ValueError:
                    continue
                # each op runs on its own so a slow Arm never delays Stop All
                task = asyncio.create_task(self._handle(ws, msg))
                handlers.add(task)
                task.add_done_callback(handlers.discard)
        finally:
            pusher.cancel()
        return ws

    async def _handle(self, ws: web.WebSocketResponse, msg: dict) -> None:
        rid = msg.get("id")
        try:
            result = await self._op(msg)
            reply = {"type": "reply", "id": rid, "ok": True, "result": result}
        except (DriverError, FleetError, WaypointError, KeyError, ValueError, TypeError) as exc:
            reply = {"type": "reply", "id": rid, "ok": False, "error": str(exc)}
        if rid is not None and not ws.closed:
            await ws.send_str(json.dumps(reply, ensure_ascii=False))

    async def _op(self, msg: dict):
        f = self.fleet
        op = msg.get("op")
        duck = msg.get("duck")
        if op == "stop_all":
            return await f.stop_all()
        if op == "stop":
            return await f.stop(duck)
        if op == "arm":
            await f.arm(duck)
            return None
        if op == "teleop":
            f.teleop(duck, BodyVelocity(float(msg.get("vx", 0)), float(msg.get("vy", 0)),
                                        float(msg.get("omega", 0))))
            return None
        if op == "mouth":
            f.mouth(duck, float(msg.get("open", 0)))
            return None
        if op == "rest":
            await f.rest(duck)
            return None
        if op == "skill":
            return await f.skill(duck, msg["name"])
        if op == "set_source":
            await f.set_source(duck, msg["source"])
            return None
        if op == "reset_pose":
            f.reset_pose(duck, _pose_arg(msg.get("pose"), degrees=False))
            return None
        if op == "maneuver":
            return {"run_id": f.start_maneuver(duck, msg["name"])}
        if op == "wp_add":
            theta = msg.get("theta")
            return f.add_waypoint(msg["name"], float(msg["x"]), float(msg["y"]),
                                  None if theta is None else float(theta))
        if op == "wp_rename":
            return f.rename_waypoint(msg["wp"], msg["name"])
        if op == "wp_delete":
            f.delete_waypoint(msg["wp"])
            return None
        if op == "goto":
            f.start_goto(duck, msg["wp"])  # "id" is the request id
            return None
        if op == "measure":
            return f.record_measurement(msg["run_id"], _pose_arg(msg["pose"], degrees=True))
        raise ValueError(f"unknown op {op}")
