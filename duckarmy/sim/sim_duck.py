"""A Simulated Duck speaking the Duck Protocol subset over HTTP + WebSocket.

Doubles as the reference implementation for the in-house ducks (ADR 0001).

firmware="studio" mimics the current WonderDuck firmware as Studio talks to it (the reference,
ADR 0003): no /health, a single /control session, no control_owned/control_owner (only
human_owner), input frames with any field beyond the required nine and actions carrying a
request_id are rejected. firmware="doc" follows the older API document.

model="inhouse" follows docs/inhouse-duck-api.md instead of WonderDuck: no strafing, a posture
state machine (limp/sitting/standing/fallen and the transitions between them) driven by
manual_prepare_drive, sit_toggle and stand_up. It is strict where
the real device is strict (unknown fields -> error, seq must increase, 150 ms input timeout) and
models odometry error: the reported velocity is the gait's intent, the true motion slips.
"""

from __future__ import annotations

import asyncio
import json
import math
import random
import socket
import time

from aiohttp import WSMsgType, web

from ..geometry import Pose, advance, quat_from_yaw, wrap_angle

INPUT_REQUIRED = {"type", "seq", "left_x", "left_y", "right_x", "right_y", "left_trigger",
                  "right_trigger", "buttons", "active"}
INPUT_OPTIONAL = {"head_stick", "mouth_held", "mouth_auto", "mouth_cancel"}
INPUT_TIMEOUT_S = 0.15
ENABLE_DELAY_S = 1.0
REST_TIME_S = 1.5  # WonderDuck rest: sits down (resting), then torque off (rested)
POSTURE_TIME_S = 1.0  # in-house duck: time to stand up, sit down or get up
INHOUSE_LIMITS = {"max_linear_speed": 0.20, "max_turn_speed": 1.00}
INHOUSE_SKILLS = ["sit_toggle", "stand_up"]
# Real WonderDuck (studio firmware): skills run through buttons, and actions are a fixed set
WONDERDUCK_BINDINGS = {"a": "sit_toggle", "b": "ground_pick", "x": "roulade", "y": "headstand",
                       "lb": "kick_left", "rb": "kick_right"}
WONDERDUCK_SKILLS = ["kick_left", "kick_right", "ground_pick", "sit_toggle"]
STUDIO_ACTIONS = ["init", "prepare_drive", "manual_prepare_drive", "toggle_policy", "drive_mode",
                  "head_mode", "head_drive_mode", "body_pose_mode", "a", "b", "x", "y", "lb", "rb",
                  "home", "rest", "shutdown", "stop", "relax"]
TRANSITIONS = ("standing_up", "sitting_down", "getting_up")


def free_port(host: str = "127.0.0.1") -> int:
    with socket.socket() as s:
        s.bind((host, 0))
        return s.getsockname()[1]


class _Session:
    def __init__(self, ws: web.WebSocketResponse, client: str):
        self.ws = ws
        self.client = client
        self.last_seq = 0
        self.sticks = (0.0, 0.0, 0.0)  # left_x, left_y, right_x
        self.last_input_t = -math.inf
        self.active = False
        self.last_controls: dict | None = None

    def armed(self, now: float) -> bool:
        return self.active and now - self.last_input_t < INPUT_TIMEOUT_S


class SimDuck:
    def __init__(self, name: str, start_pose: Pose, port: int, host: str = "127.0.0.1",
                 seed: int | None = 0, realistic: bool = True, status_hz: float = 20.0,
                 firmware: str = "studio", model: str = "wonderduck"):
        if firmware not in ("studio", "doc"):
            raise ValueError(firmware)
        if model not in ("wonderduck", "inhouse"):
            raise ValueError(model)
        self.firmware = firmware
        self.model = model
        self.posture = "limp"  # in-house only, see docs/inhouse-duck-api.md section 6
        self._posture_done: tuple[str, float] | None = None
        self.name = name
        self.host = host
        self.port = port
        self.status_hz = status_hz
        rng = random.Random(seed)
        self.rng = rng
        self.realistic = realistic
        self.true_pose = start_pose
        self.vel = [0.0, 0.0, 0.0]  # gait's body velocity: forward, left, CCW
        # how much of the intended motion actually happens (slip), per axis
        self.efficiency = ((rng.uniform(0.85, 0.97), rng.uniform(0.80, 0.95), rng.uniform(0.90, 1.0))
                           if realistic else (1.0, 1.0, 1.0))
        self.imu_yaw_offset = rng.uniform(-math.pi, math.pi) if realistic else 0.0
        self.imu_drift_rad_s = 0.0003 if realistic else 0.0
        self.speed = {"linear_speed": 0.10, "turn_speed": 0.30}
        self.motion_enabled = False
        self.motion_homed = False
        self.healthy = True
        self.fallen = False
        self.battery_percent = 80.0
        self.owner: _Session | None = None
        self.sessions: set[_Session] = set()
        self._runner: web.AppRunner | None = None
        self._tasks: list[asyncio.Task] = []
        self._enable_at: float | None = None
        self.rest_phase = "idle"  # WonderDuck: idle / resting / rested
        self._rested_at: float | None = None

    def reset(self, pose: Pose) -> None:
        """Put the duck back at pose, standing still and not yet enabled (like after a restart)."""
        self.true_pose = pose
        self.vel = [0.0, 0.0, 0.0]
        self.motion_enabled = self.motion_homed = False
        self._enable_at = None
        self.owner = None
        self.fallen = False
        self.posture = "limp"
        self._posture_done = None
        self.rest_phase, self._rested_at = "idle", None

    @property
    def inhouse(self) -> bool:
        return self.model == "inhouse"

    def knock_over(self) -> None:
        """Test hook: the duck falls (in-house posture machine, or the WonderDuck fallen flag)."""
        self.vel = [0.0, 0.0, 0.0]
        self._posture_done = None
        self.posture = "fallen"
        self.fallen = True

    def _begin(self, transition: str, final: str) -> None:
        self.posture = transition
        self._posture_done = (final, self._now() + POSTURE_TIME_S)

    def _can_walk(self) -> bool:
        if self.inhouse:
            return self.motion_enabled and self.posture == "standing"
        return self.motion_enabled and not self.fallen

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        app = web.Application()
        app.add_routes([
            web.get("/health", self._health),
            web.get("/capabilities", self._capabilities),
            web.get("/control", self._control),
        ])
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        await web.TCPSite(self._runner, self.host, self.port).start()
        if self.port == 0:  # let the OS choose, then report what it chose (no free_port race)
            self.port = self._runner.addresses[0][1]
        self._tasks = [asyncio.create_task(self._physics()), asyncio.create_task(self._publisher())]

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        for s in list(self.sessions):
            await s.ws.close()
        if self._runner is not None:
            await self._runner.cleanup()

    # ------------------------------------------------------------------ HTTP
    async def _health(self, _req):
        if self.firmware == "studio":
            return web.json_response({"error": "文件不存在"}, status=404)
        return web.json_response({"ready": True, "version": "sim-0.2.0"})

    async def _capabilities(self, _req):
        if self.firmware == "studio":
            return web.json_response({"error": "文件不存在"}, status=404)
        return web.json_response({"tof_enabled": False, "head_imu_enabled": False})

    # ------------------------------------------------------------------ state views
    @staticmethod
    def _now() -> float:
        return time.monotonic()

    def _controls_for(self, s: _Session) -> dict:
        owner = self.owner
        controls = {
            "mode": "drive", "human_connected": True, "armed": s.armed(self._now()),
            "control_owned": owner is s,
            "control_owner": owner.client if owner else None,
            "human_owner": owner.client if owner else None,
            "human_busy": False,
            "linear_speed": self.speed["linear_speed"], "turn_speed": self.speed["turn_speed"],
            "obstacle": {"enabled": False, "threshold_mm": 500, "clear_delay_ms": 200},
        }
        if self.firmware == "studio":
            del controls["control_owned"], controls["control_owner"]
            controls["human_owner"] = "web" if (owner is not None or self.inhouse) else None
            if not self.inhouse:
                controls["bindings"] = dict(WONDERDUCK_BINDINGS)
        return controls

    def _imu_yaw(self) -> float:
        return wrap_angle(self.true_pose.theta + self.imu_yaw_offset)

    def _status(self) -> dict:
        noise = (lambda: self.rng.gauss(0, 0.002)) if self.realistic else (lambda: 0.0)
        if self.inhouse:
            status = {
                "posture": self.posture,
                "robotd_connected": True, "healthy": self.healthy,
                "motion_enabled": self.motion_enabled,
                "motion_homed": self.posture == "standing",
                "rest_phase": "idle",
                "fallen": self.posture in ("fallen", "getting_up"),
                "limp": not self.motion_enabled,
                "current_velocity": [self.vel[0] + noise(), 0.0, self.vel[2] + noise()],
                "imu_quat": quat_from_yaw(self._imu_yaw()),
                "imu_gyro": [0.0, 0.0, self.vel[2] * self.efficiency[2]],
                "skills": list(INHOUSE_SKILLS),
                "battery_volts": round(7.0 + 1.4 * self.battery_percent / 100, 2),
            }
            if not self.healthy:
                status["health_reason"] = "模擬故障"
            return status
        return {
            "robotd_connected": True, "healthy": self.healthy, "health_degraded": False,
            "motion_enabled": self.motion_enabled, "motion_homed": self.motion_homed,
            "rest_phase": self.rest_phase, "robot_mode": "walk", "policy": "sim",
            "fallen": self.fallen, "limp": self.rest_phase == "rested",
            "battery_volts": round(7.0 + 1.4 * self.battery_percent / 100, 2),
            "battery_percent": round(self.battery_percent),
            "skills": list(WONDERDUCK_SKILLS) if self.firmware == "studio" else [],
            "motor_name": "right_knee", "motor_id": 13, "motor_temp_c": 45.0,  # hottest motor
            "current_velocity": [self.vel[0] + noise(), self.vel[1] + noise(), self.vel[2] + noise()],
            "imu_gyro": [0.0, 0.0, self.vel[2] * self.efficiency[2]],
            "imu_quat": quat_from_yaw(self._imu_yaw()),
        }

    async def _send(self, s: _Session, msg: dict) -> None:
        if not s.ws.closed:
            try:
                await s.ws.send_str(json.dumps(msg, ensure_ascii=False))
            except ConnectionError:
                pass

    async def _push_controls(self, s: _Session, force: bool = False) -> None:
        c = self._controls_for(s)
        if force or c != s.last_controls:
            s.last_controls = c
            await self._send(s, {"type": "controls", "controls": c})

    # ------------------------------------------------------------------ loops
    async def _physics(self) -> None:
        tau = 0.15
        last = self._now()
        while True:
            await asyncio.sleep(0.01)
            now = self._now()
            dt, last = now - last, now  # real elapsed time: sleep overshoots, sim time must not lag
            if self._enable_at is not None and now >= self._enable_at:
                self.motion_enabled = self.motion_homed = True
                self._enable_at = None
            if self._rested_at is not None and now >= self._rested_at:
                self.rest_phase, self._rested_at = "rested", None
            if self._posture_done is not None and now >= self._posture_done[1]:
                self.posture = self._posture_done[0]
                self.fallen = self.posture == "fallen"
                self._posture_done = None
            target = (0.0, 0.0, 0.0)
            s = self.owner
            if s is not None and s.armed(now) and self._can_walk():
                lx, ly, rx = s.sticks
                lin, turn = self.speed["linear_speed"], self.speed["turn_speed"]
                target = (ly * lin, -lx * lin, -rx * turn)  # +left_x = right, +right_x = turn right
                if self.inhouse:
                    target = (target[0], 0.0, target[2])  # cannot strafe: left_x is ignored
            k = min(1.0, dt / tau)
            self.vel = [v + (t - v) * k for v, t in zip(self.vel, target)]
            e = self.efficiency
            self.true_pose = advance(self.true_pose, self.vel[0] * e[0], self.vel[1] * e[1],
                                     self.vel[2] * e[2], dt)
            self.imu_yaw_offset += self.imu_drift_rad_s * dt
            self.battery_percent = max(0.0, self.battery_percent - dt * 0.001)

    async def _publisher(self) -> None:
        period = 1.0 / self.status_hz
        while True:
            await asyncio.sleep(period)
            msg = {"type": "status", "status": self._status()}
            for s in list(self.sessions):
                await self._push_controls(s)
                await self._send(s, msg)

    # ------------------------------------------------------------------ /control
    async def _control(self, req: web.Request):
        ws = web.WebSocketResponse(heartbeat=0.5)
        await ws.prepare(req)
        if self.firmware == "studio" and self.sessions:
            await ws.send_str(json.dumps({"type": "error",
                                          "message": "已有其他网页正在控制，请关闭其他控制页面后重试"},
                                         ensure_ascii=False))
            await ws.close()
            return ws
        s = _Session(ws, req.query.get("client", "app"))
        self.sessions.add(s)
        s.last_controls = self._controls_for(s)
        if self.inhouse:
            await self._send(s, {"type": "lease", "controls": s.last_controls,
                                 "limits": dict(INHOUSE_LIMITS), "model": "inhouse",
                                 "firmware_version": "sim-1.0.0"})
        else:
            await self._send(s, {"type": "lease", "vision_token": f"sim-{id(s):x}",
                                 "controls": s.last_controls, "head_home_pitch_raw": 1820,
                                 "mouth_sound_clips": []})
        await self._send(s, {"type": "status", "status": self._status()})
        try:
            async for raw in ws:
                if raw.type != WSMsgType.TEXT:
                    continue
                try:
                    msg = json.loads(raw.data)
                except ValueError:
                    await self._error(s, "JSON 格式無效")
                    continue
                if not isinstance(msg, dict):
                    await self._error(s, "訊息必須是 JSON 物件")
                    continue
                await self._dispatch(s, msg)
        finally:
            self.sessions.discard(s)
            if self.owner is s:
                self.owner = None
        return ws

    async def _error(self, s: _Session, message: str) -> None:
        await self._send(s, {"type": "error", "message": message})

    async def _dispatch(self, s: _Session, msg: dict) -> None:
        kind = msg.get("type")
        if kind == "input":
            await self._on_input(s, msg)
        elif kind == "action":
            await self._on_action(s, msg)
        elif kind == "set_speed":
            await self._on_set_speed(s, msg)
        else:
            await self._error(s, f"不支援的訊息類型：{kind}")

    async def _on_input(self, s: _Session, msg: dict) -> None:
        keys = set(msg)
        optional = INPUT_OPTIONAL if self.firmware == "doc" else set()
        missing, extra = INPUT_REQUIRED - keys, keys - INPUT_REQUIRED - optional
        if missing or extra:
            await self._error(s, f"input 欄位無效：缺少 {sorted(missing)}，多出 {sorted(extra)}")
            return
        axes = [msg[k] for k in ("left_x", "left_y", "right_x", "right_y")]
        if not all(isinstance(v, (int, float)) and -1 <= v <= 1 for v in axes):
            await self._error(s, "搖桿值超出 [-1,1]")
            return
        seq = msg["seq"]
        if not isinstance(seq, int) or seq <= s.last_seq:
            return  # duplicate or rewound seq: dropped silently, as on the device
        s.last_seq = seq
        s.active = msg["active"] is True
        s.sticks = (float(msg["left_x"]), float(msg["left_y"]), float(msg["right_x"]))
        s.last_input_t = self._now()

    async def _on_action(self, s: _Session, msg: dict) -> None:
        allowed = {"type", "name", "request_id"} if self.firmware == "doc" else {"type", "name"}
        if set(msg) - allowed or not isinstance(msg.get("name"), str):
            extra = sorted(set(msg) - allowed)
            await self._error(s, f"invalid control message: unknown field `{extra[0]}`, expected `name`"
                              if extra else "action 欄位無效")
            return
        name = msg["name"]
        if self.firmware == "studio" and not self.inhouse and name not in STUDIO_ACTIONS:
            # current firmware: a fixed set of actions; skills go through buttons (a, b, ...)
            await self._error(s, f"invalid control message: unknown variant `{name}`, expected one of "
                              + ", ".join(f"`{a}`" for a in STUDIO_ACTIONS))
            return
        accepted, reason = False, None
        if self.inhouse:
            accepted, reason = self._inhouse_action(s, name)
        elif name == "manual_prepare_drive":
            if not s.armed(self._now()):
                reason = "輸入未就緒"
            elif self.owner is not None and self.owner is not s:
                reason = "其他控制來源占用中"
            elif not self.healthy:
                reason = "設備未通過健康檢查"
            elif self.rest_phase == "resting":
                reason = "正在休息"
            else:
                self.owner = s
                self.rest_phase, self._rested_at = "idle", None  # from rested: stand back up
                if not self.motion_enabled:
                    self._enable_at = self._now() + ENABLE_DELAY_S
                accepted, reason = True, "enabled — driving"
        elif name == "rest":
            # sit down, then all motor torque off; manual_prepare_drive stands it back up
            self.vel = [0.0, 0.0, 0.0]
            self.motion_enabled = self.motion_homed = False
            self._enable_at = None
            self.rest_phase, self._rested_at = "resting", self._now() + REST_TIME_S
            accepted = True
        elif name == "stop":
            # doc: stop ends the control intent. Current firmware (studio) only stops the current
            # motion; Studio keeps driving afterwards without a new manual_prepare_drive.
            if self.firmware == "doc":
                self.owner = None
            self.vel = [0.0, 0.0, 0.0]
            accepted = True
        elif name == "center_head":
            accepted = self.owner is s
            reason = None if accepted else "運動控制未就緒"
        elif self.firmware == "studio" and name in WONDERDUCK_BINDINGS:
            # a button press runs its bound skill; the sim only acknowledges it
            skill = WONDERDUCK_BINDINGS[name]
            accepted = self.owner is s and skill in WONDERDUCK_SKILLS
            reason = (None if accepted else "運動控制未就緒" if self.owner is not s
                      else f'no skill named "{skill}"; this robot has ' + ", ".join(WONDERDUCK_SKILLS))
            if accepted:
                self.vel = [0.0, 0.0, 0.0]
        elif name == "drive_mode":
            await self._push_controls(s, force=True)
            return
        else:
            reason = f"模擬鴨子不支援 {name}"
        result = {"type": "action_result", "name": name, "accepted": accepted, "reason": reason}
        if "request_id" in msg:
            result["request_id"] = msg["request_id"]
        await self._send(s, result)
        for other in list(self.sessions):
            await self._push_controls(other)

    def _inhouse_action(self, s: _Session, name: str) -> tuple[bool, str | None]:
        """docs/inhouse-duck-api.md section 5.2."""
        moving = any(abs(v) > 0.01 for v in self.vel)
        if name == "stop":
            self.vel = [0.0, 0.0, 0.0]
            return True, None
        if name == "manual_prepare_drive":
            if not s.armed(self._now()):
                return False, "輸入未就緒"
            if not self.healthy:
                return False, "設備未通過健康檢查"
            if self.posture in ("fallen", "getting_up"):
                return False, "跌倒中，請先 stand_up"
            if self.posture in TRANSITIONS:
                return False, "正在變換姿勢"
            self.owner = s
            if self.posture in ("limp", "sitting"):
                self.motion_enabled = True
                self._begin("standing_up", "standing")
            return True, None
        if name == "sit_toggle":
            if not self.motion_enabled:
                return False, "馬達未上力"
            if self.posture in ("fallen", "getting_up"):
                return False, "跌倒中"
            if self.posture in TRANSITIONS:
                return False, "正在變換姿勢"
            if moving:
                return False, "行走中，請先停下"
            if self.posture == "standing":
                self._begin("sitting_down", "sitting")
            else:
                self._begin("standing_up", "standing")
            return True, None
        if name == "stand_up":
            if not self.motion_enabled:
                return False, "馬達未上力"
            if self.posture == "getting_up":
                return False, "正在起身"
            if self.posture != "fallen":
                return False, "沒有跌倒，不需要起身"
            self._begin("getting_up", "standing")
            self.fallen = False
            return True, None
        return False, f"不支援 {name}"

    async def _on_set_speed(self, s: _Session, msg: dict) -> None:
        if set(msg) != {"type", "linear_speed", "turn_speed"}:
            await self._error(s, "set_speed 需要 linear_speed 與 turn_speed")
            return
        lin, turn = msg["linear_speed"], msg["turn_speed"]
        max_lin = (INHOUSE_LIMITS["max_linear_speed"] if self.inhouse
                   else 0.40 if self.firmware == "studio" else 0.30)
        if not (isinstance(lin, (int, float)) and 0 <= lin <= max_lin
                and isinstance(turn, (int, float)) and 0 <= turn <= 1.0):
            await self._error(s, "速度超出範圍")
            return
        if self.owner is not None and self.owner is not s:
            await self._error(s, "其他會話占用控制權")
            return
        self.speed = {"linear_speed": float(lin), "turn_speed": float(turn)}
        for other in list(self.sessions):
            await self._push_controls(other, force=other is s)
