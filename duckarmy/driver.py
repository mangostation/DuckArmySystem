"""One Duck's connection: keeps the 40 ms input heartbeat, tracks controls/status,
feeds Dead Reckoning, and exposes arm / stop / body-velocity commands.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import deque
from typing import Callable

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from .config import DuckConfig
from .estimator import DeadReckoner
from .geometry import Pose
from .protocol import (
    NEUTRAL,
    ZERO,
    BodyVelocity,
    Sticks,
    action_msg,
    can_move,
    input_msg,
    owns_control,
    set_speed_msg,
    velocity_to_sticks,
)
from .recorder import NullRecorder, Recorder

CONTROLS_FIELDS = ("human_connected", "armed", "control_owned", "control_owner", "human_owner", "mode",
                   "linear_speed", "turn_speed")
STATUS_FIELDS = ("posture", "skills", "robotd_connected", "healthy", "health_degraded", "health_reason",
                 "motion_enabled", "motion_homed", "rest_phase", "fallen", "limp",
                 "battery_percent", "battery_volts", "current_velocity", "imu_quat",
                 "tracking_phase", "obstacle_active",
                 "motor_name", "motor_id", "motor_temp_c")  # WonderDuck: its hottest motor


class DriverError(Exception):
    pass


Guard = Callable[["DuckDriver", BodyVelocity], BodyVelocity]


class DuckDriver:
    INPUT_PERIOD = 0.04  # s, required by the Duck Protocol
    COMMAND_TTL = 0.3  # s, a body velocity command expires unless refreshed

    def __init__(self, cfg: DuckConfig, recorder: Recorder | None = None):
        self.cfg = cfg
        self.name = cfg.name
        self.recorder = recorder or NullRecorder()
        self.estimator = DeadReckoner(cfg.start_pose, cfg.yaw_source, cfg.velocity_scale)
        self.controls: dict = {}
        self.limits: dict = {}  # lease.limits: max_linear_speed / max_turn_speed, if the duck sends them
        self.status: dict = {}
        self.link = "connecting"  # connecting | online | lost
        self.ever_online = False
        self.source = cfg.source  # "real" | "sim"; switchable at run time
        self.sim_port: int | None = None  # the built-in Simulated Duck, set by the Fleet
        self._switching = False
        self._retarget = asyncio.Event()
        # Stop latch: set by stop, a new connection and a lost link; cleared only by arm().
        # Current firmware keeps accepting motion input after `stop`, so without this a stray
        # teleop key after Stop All would make the duck walk again.
        self.halted = True
        self.last_error: str | None = None
        self.events: deque[tuple[float, str]] = deque(maxlen=30)
        self.guard: Guard | None = None
        self.on_pose: Callable[["DuckDriver"], None] | None = None
        self._ws = None
        self._seq = 0
        self._request_id = 0
        self._pending: dict[int, asyncio.Future] = {}  # by request_id ("doc" firmware)
        self._pending_by_name: dict[str, asyncio.Future] = {}  # by action name ("studio")
        self._action_lock = asyncio.Lock()  # without request_id, actions must go one at a time
        self._cmd: BodyVelocity = ZERO
        self._cmd_deadline = 0.0
        self._last_logged_sticks: tuple | None = None
        self._mouth = 0.0  # WonderDuck mouth opening (left_trigger), held for MOUTH_TTL
        self._mouth_deadline = 0.0
        self._status_times: deque[float] = deque(maxlen=100)

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _now() -> float:
        return asyncio.get_running_loop().time()

    def event(self, text: str) -> None:
        self.events.append((time.time(), text))
        self.recorder.log(self.name, "event", {"text": text})

    def _set_error(self, text: str) -> None:
        repeat = text == self.last_error
        self.last_error = text
        if not repeat:  # a per-frame rejection would otherwise flood events and the log
            self.event(f"錯誤：{text}")

    @property
    def online(self) -> bool:
        return self.link == "online"

    @property
    def device_can_move(self) -> bool:
        """The device would accept motion input (ignores our stop latch)."""
        return self.online and can_move(self.controls, self.status)

    @property
    def can_move(self) -> bool:
        """Non-zero motion is allowed: the device is ready and the operator has armed since the
        last stop."""
        return self.device_can_move and not self.halted

    @property
    def pose(self) -> Pose:
        return self.estimator.pose

    # ------------------------------------------------------------------ connection
    def target_url(self) -> str | None:
        if self.source == "sim":
            if self.sim_port is None:
                return None
            return self.cfg.control_url_for("127.0.0.1", self.sim_port)
        return self.cfg.control_url

    async def run(self) -> None:
        """Connect forever. A drop makes the duck Lost; motion never resumes on its own."""
        backoff = 0.5
        while True:
            url = self.target_url()
            if url is None:
                await self._wait_retarget(0.5)
                continue
            try:
                async with connect(url, open_timeout=5, close_timeout=2) as ws:
                    backoff = 0.5
                    await self._session(ws)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - any failure means "not connected"
                text = f"連線中斷：{type(exc).__name__}: {exc}"
                if text != self.last_error:  # don't spam the same error while retrying
                    self._set_error(text)
            self._link_down()
            if await self._wait_retarget(backoff):
                backoff = 0.5  # switched source: connect to the new target right away
            else:
                backoff = min(backoff * 2, 5.0)

    async def _wait_retarget(self, timeout: float) -> bool:
        try:
            await asyncio.wait_for(self._retarget.wait(), timeout)
        except asyncio.TimeoutError:
            return False
        self._retarget.clear()
        return True

    async def set_source(self, source: str) -> None:
        """Switch between the real duck and its Simulated Duck. Only while stopped."""
        if source not in ("real", "sim"):
            raise DriverError(f"未知的來源：{source}")
        if source == self.source:
            return
        if source == "real" and not self.cfg.has_real:
            raise DriverError("這隻鴨子沒有設定實機位址，只能用虛擬")
        if self.can_move:
            raise DriverError("請先停止這隻鴨子再切換")
        self.halted = True
        self.clear_command()
        self.source = source
        self._switching = True
        ws, self._ws = self._ws, None
        self.link = "connecting"  # immediately: the old session must not look like the new one
        if ws is not None:
            await ws.close()  # run() notices, calls _link_down, then reconnects
        else:
            self._link_down()
        self._retarget.set()

    async def _session(self, ws) -> None:
        self._ws = ws
        self._seq = 0
        self._cmd = ZERO
        self._last_logged_sticks = None
        self.controls, self.status = {}, {}
        self.link = "online"
        self.halted = True
        self.ever_online = True
        self.last_error = None
        self.event("已連線")
        reader = asyncio.create_task(self._reader(ws))
        writer = asyncio.create_task(self._input_loop(ws))
        try:
            done, _ = await asyncio.wait({reader, writer}, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in (reader, writer):
                task.cancel()
            await asyncio.gather(reader, writer, return_exceptions=True)
            self._ws = None

    def _link_down(self) -> None:
        self.halted = True
        if self._switching:  # a deliberate switch is not a Lost duck
            self._switching = False
            self.link = "connecting"
            self.last_error = None
            self.controls, self.status = {}, {}
            self._cmd = ZERO
            self.estimator.reset(self.cfg.start_pose)
            self.event(f"已切換為{'實機' if self.source == 'real' else '虛擬'}，姿態回到起始姿態")
            for fut in [*self._pending.values(), *self._pending_by_name.values()]:
                if not fut.done():
                    fut.set_exception(DriverError("已切換來源"))
            self._pending.clear()
            self._pending_by_name.clear()
            return
        if self.ever_online and self.link != "lost":
            self.link = "lost"
            self.estimator.mark_untrusted("失聯")
            self.event("失聯：姿態不可信，重連後需重新啟動並校正")
        self._cmd = ZERO
        for fut in [*self._pending.values(), *self._pending_by_name.values()]:
            if not fut.done():
                fut.set_exception(DriverError("連線中斷，結果未知"))
        self._pending.clear()
        self._pending_by_name.clear()

    async def _reader(self, ws) -> None:
        async for raw in ws:
            try:
                msg = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if isinstance(msg, dict):
                self._handle(msg)

    def _handle(self, msg: dict) -> None:
        kind = msg.get("type")
        if not (kind == "error" and msg.get("message") == self.last_error):
            self.recorder.log(self.name, "rx", msg)
        if kind == "lease":
            self.limits = dict(msg["limits"]) if isinstance(msg.get("limits"), dict) else {}
        if kind in ("lease", "controls") and isinstance(msg.get("controls"), dict):
            self.controls = dict(msg["controls"])
        elif kind == "status" and isinstance(msg.get("status"), dict):
            was_fallen = self.status.get("fallen") is True
            self.status = dict(msg["status"])
            if self.status.get("fallen") is True and not was_fallen:
                self.halted = True  # a fall latches like a stop: re-arm after getting up
                self._cmd = ZERO
                self.event("偵測到跌倒，已停止；起身後請再按啟動")
            t = self._now()
            self._status_times.append(t)
            self.estimator.update(t, self.status.get("current_velocity"), self.status.get("imu_quat"))
            if self.on_pose is not None:
                self.on_pose(self)
        elif kind == "action_result":
            if "request_id" in msg:
                fut = self._pending.pop(msg["request_id"], None)
            else:
                fut = self._pending_by_name.pop(msg.get("name"), None)
            if fut is not None and not fut.done():
                fut.set_result(msg)
        elif kind == "error":
            text = str(msg.get("message", "設備返回錯誤"))
            # Studio firmware rejects a bad action with an error, not an action_result:
            # fail the pending action it names instead of waiting for its timeout.
            for name, fut in list(self._pending_by_name.items()):
                if f"`{name}`" in text and not fut.done():
                    fut.set_exception(DriverError(f"{name}：{text}"))
            self._set_error(text)
            return
        # unknown types and fields are tolerated, as the protocol requires

    async def _input_loop(self, ws) -> None:
        next_t = self._now()
        while True:
            sticks = self._current_sticks()
            mouth = self._mouth if self._now() <= self._mouth_deadline else 0.0
            self._seq += 1
            msg = input_msg(self._seq, sticks, firmware=self.cfg.firmware, mouth=mouth)
            await asyncio.wait_for(ws.send(json.dumps(msg)), 0.1)
            if (sticks, mouth) != self._last_logged_sticks:  # log changes only, not every heartbeat
                self.recorder.log(self.name, "tx", msg)
                self._last_logged_sticks = (sticks, mouth)
            next_t += self.INPUT_PERIOD
            now = self._now()
            if now - next_t > 3 * self.INPUT_PERIOD:
                next_t = now  # fell behind; resync instead of bursting
            await asyncio.sleep(max(0.0, next_t - now))

    def _current_sticks(self) -> Sticks:
        if self._now() > self._cmd_deadline:
            self._cmd = ZERO
        if not self.can_move:
            self._cmd = ZERO  # never resume a non-zero command after losing control
            return NEUTRAL
        cmd = self._cmd
        if self.guard is not None and not cmd.is_zero:
            cmd = self.guard(self, cmd)
        if cmd.is_zero:
            return NEUTRAL
        c = self.cfg
        return velocity_to_sticks(cmd, c.linear_speed, c.turn_speed,
                                  c.lateral_stick_sign, c.turn_stick_sign)

    async def _send(self, msg: dict) -> None:
        if self._ws is None or not self.online:
            raise DriverError("未連線")
        try:
            await asyncio.wait_for(self._ws.send(json.dumps(msg)), 0.5)
        except ConnectionClosed:
            raise DriverError("連線已中斷") from None
        except asyncio.TimeoutError:
            raise DriverError("送出逾時") from None
        self.recorder.log(self.name, "tx", msg)

    async def _action(self, name: str, timeout: float) -> dict:
        fut = asyncio.get_running_loop().create_future()
        if self.cfg.firmware == "doc":
            self._request_id += 1
            rid = self._request_id
            self._pending[rid] = fut
            try:
                await self._send(action_msg(name, rid))
                return await asyncio.wait_for(fut, timeout)
            except asyncio.TimeoutError:
                raise DriverError(f"{name}：逾時未回應，結果未知") from None
            finally:
                self._pending.pop(rid, None)
        try:
            await asyncio.wait_for(self._action_lock.acquire(), timeout)
        except asyncio.TimeoutError:
            raise DriverError(f"{name}：前一個動作尚未回應") from None
        try:
            self._pending_by_name[name] = fut
            await self._send(action_msg(name))
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            raise DriverError(f"{name}：逾時未回應，結果未知") from None
        finally:
            self._pending_by_name.pop(name, None)
            self._action_lock.release()

    async def _wait_until(self, pred: Callable[[], bool], timeout: float, what: str) -> None:
        end = self._now() + timeout
        while not pred():
            if not self.online:
                raise DriverError(f"{what}：連線中斷")
            if self._now() > end:
                raise DriverError(f"{what}：逾時")
            await asyncio.sleep(0.02)

    # ------------------------------------------------------------------ public API
    async def arm(self) -> None:
        """Operator-confirmed Arm: manual_prepare_drive, then confirm control and set limits."""
        if not self.online:
            raise DriverError("未連線")
        if self.can_move:
            return
        if self.status.get("healthy") is False:
            raise DriverError(self.status.get("health_reason") or "設備未通過健康檢查")
        if self.status.get("rest_phase") == "resting":
            raise DriverError("正在卸力，請等它完成再啟動")
        # Check before standing up: a set_speed over the duck's limits is rejected after the fact
        for key, limit_key, unit in (("linear_speed", "max_linear_speed", "m/s"),
                                     ("turn_speed", "max_turn_speed", "rad/s")):
            limit = self.limits.get(limit_key)
            if isinstance(limit, (int, float)) and getattr(self.cfg, key) > limit + 1e-9:
                raise DriverError(f"設定的 {key} {getattr(self.cfg, key):.2f} {unit} 超過鴨子回報的上限 "
                                  f"{limit:.2f}，請改設定檔或鴨子韌體的上限")
        if not self.device_can_move:  # already standing and ready: only the latch needs clearing
            await self._wait_until(lambda: self.controls.get("armed") is True, 5, "輸入通道就緒")
            res = await self._action("manual_prepare_drive", 10)
            if res.get("accepted") is not True:
                raise DriverError(res.get("reason") or "啟動請求被拒絕")
            # from rest the duck has to stand up first, which takes longer than enabling
            await self._wait_until(lambda: self.device_can_move, 15, "等待可運動狀態")
        lin, turn = self.cfg.linear_speed, self.cfg.turn_speed
        await self._send(set_speed_msg(lin, turn))
        await self._wait_until(
            lambda: abs((self.controls.get("linear_speed") or -1) - lin) < 1e-6
            and abs((self.controls.get("turn_speed") or -1) - turn) < 1e-6,
            3, "速度上限設定")
        # Only the old doc has center_head; current firmware rejects it as an unknown variant
        if self.cfg.center_head_on_arm and self.cfg.firmware == "doc":
            try:
                res = await self._action("center_head", 3)
                if res.get("accepted") is not True:
                    self.event(f"頭部回中被拒：{res.get('reason')}")
            except DriverError as exc:
                self.event(f"頭部回中：{exc}")
        if not self.device_can_move:
            raise DriverError("啟動途中失去可運動狀態")
        self.halted = False
        self.event("已啟動")

    @property
    def can_rest(self) -> bool:
        """WonderDuck has a rest action (Studio's 休息: sit down, then motor torque off)."""
        return self.cfg.model != "inhouse"

    async def rest(self) -> None:
        """Motors off (Studio's 休息卸力): the duck sits down first, then releases torque.

        Latches like a stop; Arm brings it back up (manual_prepare_drive).
        """
        if not self.can_rest:
            raise DriverError("這隻鴨子沒有卸力功能")
        if not self.online:
            raise DriverError("未連線")
        self.halted = True
        self.clear_command()
        res = await self._action("rest", 5)
        if res.get("accepted") is not True:
            raise DriverError(res.get("reason") or "卸力被拒絕")
        # until status shows the rest, Arm would think the duck is still standing
        await self._wait_until(lambda: self.status.get("rest_phase") not in (None, "idle")
                               or self.status.get("motion_enabled") is False, 3, "等待卸力開始")
        self.event("卸力：坐下後關閉馬達扭力；按「啟動」恢復站立")

    async def stop(self) -> bool:
        """Latch, zero the command and send the device-level stop. Returns whether it was accepted."""
        self.halted = True
        self.clear_command()
        self._mouth_deadline = 0.0  # close the mouth too
        if not self.online:
            self.event("停止：未連線，請現場確認")
            return False
        try:
            res = await self._action("stop", 2)
        except DriverError as exc:
            self._set_error(f"停止未確認，請現場確認：{exc}")
            return False
        ok = res.get("accepted") is True
        self.event("已停止" if ok else f"停止被拒：{res.get('reason')}")
        return ok

    # Operator-triggerable skills, labels as in WonderDuck Studio. In-house ducks have the first
    # two (docs/inhouse-duck-api.md); WonderDuck runs its skills through gamepad button bindings.
    SKILL_LABELS = {"sit_toggle": "坐下／站起", "stand_up": "跌倒起身", "kick_left": "左踢",
                    "kick_right": "右踢", "ground_pick": "地面撿取", "roulade": "翻滾", "headstand": "倒立"}
    UI_SKILLS = tuple(SKILL_LABELS)

    @property
    def available_skills(self) -> list[str]:
        """Skills this duck reports in status.skills. A button binding alone is not enough: the
        WonderDuck binds x/y to roulade/headstand but rejects them ("no skill named roulade")."""
        return [n for n in dict.fromkeys(self.status.get("skills") or []) if n in self.SKILL_LABELS]

    async def skill(self, name: str) -> dict:
        """Run a posture skill. Accepted means started; progress shows in status."""
        if name not in self.UI_SKILLS:
            raise DriverError(f"不支援的動作：{name}")
        if not self.online:
            raise DriverError("未連線")
        if name not in self.available_skills:
            raise DriverError(f"這隻鴨子沒有回報 {name} 技能")
        self.clear_command()
        # WonderDuck runs skills through gamepad buttons: controls.bindings maps a button
        # ("a", "b", ...) to a skill, and the action name is the button. In-house ducks
        # (docs/inhouse-duck-api.md) take the skill name itself.
        bindings = self.controls.get("bindings") or {}
        button = next((b for b, skill in bindings.items() if skill == name), None)
        res = await self._action(button or name, 5)
        if res.get("accepted") is not True:
            raise DriverError(res.get("reason") or f"{name} 被拒絕")
        self.event(self.SKILL_LABELS[name] + "：已開始")
        return {"accepted": True, "reason": res.get("reason")}

    def set_command(self, cmd: BodyVelocity, ttl: float | None = None) -> None:
        """Body Velocity Command, held for ttl seconds unless refreshed."""
        lin, turn = self.cfg.linear_speed, self.cfg.turn_speed
        vy = cmd.vy if self.cfg.can_strafe else 0.0
        self._cmd = BodyVelocity(
            max(-lin, min(lin, cmd.vx)),
            max(-lin, min(lin, vy)),
            max(-turn, min(turn, cmd.omega)),
        )
        self._cmd_deadline = self._now() + (self.COMMAND_TTL if ttl is None else ttl)

    MOUTH_TTL = 0.5  # s: the page re-sends while the button is held; a lost page closes the mouth

    @property
    def can_mouth(self) -> bool:
        return self.cfg.model != "inhouse"  # in-house ducks have no mouth (docs/inhouse-duck-api.md)

    def set_mouth(self, opening: float) -> None:
        """Open the mouth (0..1) while this keeps being called; it closes MOUTH_TTL after the last call."""
        if not self.can_mouth:
            raise DriverError("這隻鴨子沒有嘴部控制")
        if not self.online:
            raise DriverError("未連線")
        self._mouth = max(0.0, min(1.0, float(opening)))
        self._mouth_deadline = self._now() + self.MOUTH_TTL if self._mouth > 0 else 0.0

    def clear_command(self) -> None:
        self._cmd = ZERO
        self._cmd_deadline = 0.0

    @property
    def command(self) -> BodyVelocity:
        return self._cmd

    def reset_pose(self, pose: Pose | None = None) -> None:
        """Pose Correction; None resets to the Start Pose."""
        self.estimator.reset(pose or self.cfg.start_pose)
        self.event("姿態已校正")

    def status_hz(self) -> float | None:
        if len(self._status_times) < 2:
            return None
        span = self._status_times[-1] - self._status_times[0]
        return (len(self._status_times) - 1) / span if span > 0 else None

    def snapshot(self) -> dict:
        pose = self.estimator.pose
        return {
            "name": self.name,
            "model": self.cfg.model,
            "host": f"{self.cfg.host}:{self.cfg.port}" if self.cfg.host else None,
            "source": self.source,
            "has_real": self.cfg.has_real,
            "can_rest": self.can_rest,
            "can_mouth": self.can_mouth,
            "skills": self.available_skills,
            "link": self.link,
            "can_move": self.can_move,
            "halted": self.halted,
            "owns_control": self.online and owns_control(self.controls),
            "controls": {k: self.controls.get(k) for k in CONTROLS_FIELDS},
            "status": {k: self.status.get(k) for k in STATUS_FIELDS if k in self.status},
            "status_hz": self.status_hz(),
            "pose": pose.to_dict(),
            "trusted": self.estimator.trusted,
            "untrusted_reason": self.estimator.untrusted_reason,
            "command": {"vx": self._cmd.vx, "vy": self._cmd.vy, "omega": self._cmd.omega},
            "limits": {"linear_speed": self.cfg.linear_speed, "turn_speed": self.cfg.turn_speed},
            "start_pose": self.cfg.start_pose.to_dict(),
            "last_error": self.last_error,
            "events": [{"t": t, "text": s} for t, s in list(self.events)[-8:]],
        }
