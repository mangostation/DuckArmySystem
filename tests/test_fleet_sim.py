"""End-to-end: the Controller against Simulated Ducks over real sockets."""

import asyncio
import functools
import json
import math
import socket

import pytest

from duckarmy.config import parse_config
from duckarmy.driver import DriverError
from duckarmy.fleet import Fleet, FleetError
from duckarmy.geometry import Pose
from duckarmy.protocol import BodyVelocity
from duckarmy.sim import SimDuck


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def run_async(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        asyncio.run(asyncio.wait_for(fn(*args, **kwargs), 30))
    return wrapper


async def wait_until(pred, timeout=5.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not pred():
        if loop.time() > end:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.02)


class Rig:
    """N simulated ducks + a Fleet connected to them."""

    def __init__(self, poses_deg, realistic=False, linear_speed=0.2, turn_speed=0.6, margin=0.1,
                 firmware="studio"):
        self.ports = [free_port() for _ in poses_deg]
        data = {
            "arena": {"width": 2.0, "height": 2.0, "boundary_margin": margin},
            "duck": [{"name": f"d{i}", "model": "sim", "host": "127.0.0.1", "port": port,
                      "start_pose": list(p), "linear_speed": linear_speed, "turn_speed": turn_speed,
                      "firmware": firmware}
                     for i, (p, port) in enumerate(zip(poses_deg, self.ports))],
        }
        self.cfg = parse_config(data)
        self.sims = [SimDuck(d.name, d.start_pose, d.port, seed=i, realistic=realistic,
                             firmware=firmware)
                     for i, d in enumerate(self.cfg.ducks)]
        self.fleet = Fleet(self.cfg)

    async def __aenter__(self):
        for s in self.sims:
            await s.start()
        await self.fleet.start()
        await wait_until(lambda: all(d.online for d in self.fleet.drivers.values()))
        return self

    async def __aexit__(self, *exc):
        await self.fleet.close()
        for s in self.sims:
            await s.stop()

    def drv(self, i=0):
        return self.fleet.drivers[f"d{i}"]


async def drive(fleet, name, cmd, seconds):
    loop = asyncio.get_running_loop()
    end = loop.time() + seconds
    while loop.time() < end:
        try:
            fleet.teleop(name, cmd)
        except FleetError:
            pass
        await asyncio.sleep(0.05)
    try:
        fleet.teleop(name, BodyVelocity())  # key released: zero now, don't wait for the TTL
    except FleetError:
        pass


@run_async
async def test_three_ducks_arm_and_stop_all():
    async with Rig([(0.4, 0.4, 90), (1.0, 0.4, 90), (1.6, 0.4, 90)]) as rig:
        await asyncio.gather(*(rig.fleet.arm(n) for n in rig.fleet.drivers))
        assert all(d.can_move for d in rig.fleet.drivers.values())
        assert all(d.controls["linear_speed"] == 0.2 for d in rig.fleet.drivers.values())
        result = await rig.fleet.stop_all()
        assert result == {"d0": True, "d1": True, "d2": True}
        await wait_until(lambda: not any(d.can_move for d in rig.fleet.drivers.values()))


@run_async
async def test_commands_are_neutral_until_armed():
    async with Rig([(1.0, 1.0, 0)]) as rig:
        await drive(rig.fleet, "d0", BodyVelocity(vx=0.2), 0.5)
        assert rig.sims[0].true_pose.x == pytest.approx(1.0, abs=1e-6)


@run_async
async def test_forward_and_turn_move_the_estimate_the_right_way():
    async with Rig([(1.0, 0.5, 90)]) as rig:
        await rig.fleet.arm("d0")
        await drive(rig.fleet, "d0", BodyVelocity(vx=0.2), 2.0)
        await asyncio.sleep(0.5)
        p, true = rig.drv().pose, rig.sims[0].true_pose
        assert p.y - 0.5 == pytest.approx(0.4, abs=0.05)  # ~0.2 m/s * 2 s
        assert abs(p.x - 1.0) < 0.01
        assert math.hypot(p.x - true.x, p.y - true.y) < 0.02  # ideal sim: estimate == truth

        await drive(rig.fleet, "d0", BodyVelocity(omega=0.6), 1.0)  # CCW
        await asyncio.sleep(0.5)
        assert rig.drv().pose.theta > math.pi / 2 + 0.4


@run_async
async def test_arena_boundary_stops_then_blocks_outward_motion():
    async with Rig([(1.0, 0.25, -90)], margin=0.1) as rig:  # facing -y, 15 cm from the line
        await rig.fleet.arm("d0")
        await drive(rig.fleet, "d0", BodyVelocity(vx=0.2), 2.0)
        await wait_until(lambda: not rig.drv().can_move)
        snap = rig.fleet.snapshot()["ducks"][0]
        assert snap["out_of_bounds"]
        stopped_y = rig.drv().pose.y
        assert stopped_y < 0.1

        await rig.fleet.arm("d0")  # operator re-arms: outward is still refused...
        await drive(rig.fleet, "d0", BodyVelocity(vx=0.2), 1.0)
        assert rig.drv().pose.y == pytest.approx(stopped_y, abs=0.03)
        await drive(rig.fleet, "d0", BodyVelocity(vx=-0.2), 1.5)  # ...inward is allowed
        await asyncio.sleep(0.3)
        assert rig.drv().pose.y > 0.1
        assert not rig.fleet.snapshot()["ducks"][0]["out_of_bounds"]


@run_async
async def test_disconnect_makes_duck_lost_until_rearm_and_correction():
    async with Rig([(1.0, 1.0, 0)]) as rig:
        await rig.fleet.arm("d0")
        await rig.sims[0].stop()
        await wait_until(lambda: rig.drv().link == "lost")
        assert not rig.drv().estimator.trusted

        sim = SimDuck("d0", Pose(1.0, 1.0, 0), rig.ports[0], realistic=False)
        rig.sims[0] = sim
        await sim.start()
        await wait_until(lambda: rig.drv().online, timeout=8)
        assert not rig.drv().can_move  # no automatic resumption
        assert not rig.drv().estimator.trusted
        rig.fleet.reset_pose("d0")
        await rig.fleet.arm("d0")
        assert rig.drv().estimator.trusted and rig.drv().can_move


@run_async
async def test_maneuver_then_measurement_records_errors():
    async with Rig([(0.5, 0.5, 0)], realistic=True, linear_speed=0.3) as rig:
        await rig.fleet.arm("d0")
        run_id = rig.fleet.start_maneuver("d0", "forward_0_5m")
        await wait_until(lambda: run_id in rig.fleet.runs, timeout=8)
        run = rig.fleet.runs[run_id]
        assert run["ideal_end"]["x"] - run["start"]["x"] == pytest.approx(0.5, abs=1e-3)
        true = rig.sims[0].true_pose
        rec = rig.fleet.record_measurement(run_id, true)
        # realistic sim slips: true motion is shorter than reported velocity says
        assert rec["estimate_error"]["dx"] > 0.0
        assert rec["estimate_error"]["dist"] < 0.15


@run_async
async def test_sim_rejects_unknown_fields_like_the_device():
    async with Rig([(1.0, 1.0, 0)]) as rig:
        await rig.drv()._send({"type": "set_speed", "linear_speed": 0.1, "turn_speed": 0.3,
                               "bogus": 1})
        await wait_until(lambda: rig.drv().last_error is not None)


@run_async
async def test_studio_firmware_arms_and_moves_with_minimal_input():
    """Current firmware: one session, no control_owned, rejects extra input fields."""
    async with Rig([(1.0, 0.5, 90)], firmware="studio") as rig:
        assert "control_owned" not in rig.drv().controls
        rig.drv().cfg.center_head_on_arm = True  # current firmware has no center_head: must not be sent
        await rig.fleet.arm("d0")
        assert not any("center_head" in t or "頭部回中" in t for _, t in rig.drv().events)
        await drive(rig.fleet, "d0", BodyVelocity(vx=0.2), 1.0)
        await asyncio.sleep(0.4)
        assert rig.drv().pose.y > 0.6
        assert rig.drv().last_error is None


@run_async
async def test_doc_dialect_against_studio_firmware_is_rejected_and_never_arms():
    async with Rig([(1.0, 1.0, 0)], firmware="studio") as rig:
        rig.drv().cfg.firmware = "doc"  # misconfigured: send head_stick/mouth_held
        await asyncio.sleep(0.3)  # let the input-ready state lapse
        with pytest.raises(DriverError):
            await rig.fleet.arm("d0")
        assert "head_stick" in rig.drv().last_error
        # one error event, not one per 40 ms frame
        assert sum("head_stick" in e for _, e in rig.drv().events) == 1


@run_async
async def test_studio_firmware_allows_only_one_control_session():
    async with Rig([(1.0, 1.0, 0)], firmware="studio") as rig:
        from websockets.asyncio.client import connect
        async with connect(rig.cfg.ducks[0].control_url) as ws:
            msg = json.loads(await ws.recv())
            assert msg["type"] == "error" and "其他网页" in msg["message"]


@run_async
async def test_doc_firmware_still_supported():
    """The older API document's dialect (request_id, control_owned, ?client=app)."""
    async with Rig([(1.0, 0.5, 90)], firmware="doc") as rig:
        assert rig.cfg.ducks[0].control_url.endswith("/control?client=app")
        assert "control_owned" in rig.drv().controls
        await rig.fleet.arm("d0")
        await drive(rig.fleet, "d0", BodyVelocity(vx=0.2), 1.0)
        await asyncio.sleep(0.4)
        assert rig.drv().pose.y > 0.6
        assert await rig.fleet.stop("d0")


@run_async
async def test_stop_latches_until_rearm_even_if_firmware_would_keep_driving():
    async with Rig([(1.0, 0.5, 90)], firmware="studio") as rig:
        await rig.fleet.arm("d0")
        await rig.fleet.stop_all()
        assert rig.drv().device_can_move  # current firmware: stop doesn't revoke control...
        y0 = rig.sims[0].true_pose.y
        await drive(rig.fleet, "d0", BodyVelocity(vx=0.2), 0.8)
        assert rig.sims[0].true_pose.y == pytest.approx(y0, abs=1e-3)  # ...but our latch holds
        await rig.fleet.arm("d0")
        await drive(rig.fleet, "d0", BodyVelocity(vx=0.2), 0.8)
        await asyncio.sleep(0.3)
        assert rig.sims[0].true_pose.y > y0 + 0.08


def _cfg(ducks, margin=0.1):
    return parse_config({"arena": {"width": 2.0, "height": 2.0, "boundary_margin": margin},
                         "duck": ducks})


@run_async
async def test_virtual_only_duck_uses_built_in_sim():
    cfg = _cfg([{"name": "v", "model": "inhouse", "start_pose": [1.0, 0.5, 90],
                 "linear_speed": 0.2}])
    fleet = Fleet(cfg, sim_realistic=False)
    await fleet.start()
    try:
        drv = fleet.drivers["v"]
        assert drv.source == "sim" and not drv.cfg.has_real
        await wait_until(lambda: drv.online)
        await fleet.arm("v")
        await drive(fleet, "v", BodyVelocity(vx=0.2), 1.0)
        await asyncio.sleep(0.4)
        assert drv.pose.y > 0.6
        with pytest.raises(DriverError):
            await fleet.set_source("v", "real")  # no host configured
    finally:
        await fleet.close()


@run_async
async def test_switch_real_to_virtual_and_back():
    real = SimDuck("r", Pose(1.0, 0.5, math.pi / 2), 0, realistic=False, firmware="studio")
    await real.start()
    cfg = _cfg([{"name": "r", "model": "wonderduck", "host": "127.0.0.1", "port": real.port,
                 "start_pose": [1.0, 0.5, 90], "linear_speed": 0.2}])
    fleet = Fleet(cfg, sim_realistic=False)
    await fleet.start()
    drv = fleet.drivers["r"]
    try:
        await wait_until(lambda: drv.online)
        assert drv.source == "real" and real.sessions  # connected to the "real" duck

        await fleet.arm("r")
        with pytest.raises(DriverError):
            await fleet.set_source("r", "sim")  # must stop first
        await fleet.stop("r")

        await fleet.set_source("r", "sim")
        await wait_until(lambda: drv.online and drv.source == "sim")
        await wait_until(lambda: not real.sessions)  # real duck's single session released
        assert drv.link == "online" and drv.estimator.trusted  # a switch is not "Lost"
        assert not drv.can_move  # must re-arm after switching
        await fleet.arm("r")
        await drive(fleet, "r", BodyVelocity(vx=0.2), 1.0)
        await asyncio.sleep(0.4)
        assert fleet.sims["r"].true_pose.y > 0.6  # the virtual duck walked...
        assert real.true_pose.y == pytest.approx(0.5, abs=1e-6)  # ...the real one did not

        await fleet.stop("r")
        await fleet.set_source("r", "real")
        await wait_until(lambda: drv.online and real.sessions)
        assert drv.pose.y == pytest.approx(0.5)  # back at the Start Pose
    finally:
        await fleet.close()
        await real.stop()


@run_async
async def test_inhouse_duck_follows_its_api_spec():
    """docs/inhouse-duck-api.md: walk (no strafe), sit_toggle, stand_up, fall latch."""
    cfg = _cfg([{"name": "ih", "model": "inhouse", "start_pose": [1.0, 0.5, 90],
                 "linear_speed": 0.2, "turn_speed": 0.6}])
    fleet = Fleet(cfg, sim_realistic=False)
    await fleet.start()
    drv, sim = fleet.drivers["ih"], fleet.sims["ih"]
    posture = lambda: drv.status.get("posture")  # noqa: E731
    try:
        await wait_until(lambda: drv.online and posture() == "limp")
        assert drv.status["skills"] == ["sit_toggle", "stand_up"]

        await fleet.arm("ih")  # manual_prepare_drive: limp -> standing_up -> standing
        assert posture() == "standing" and drv.can_move

        await drive(fleet, "ih", BodyVelocity(vx=0.2, vy=0.2), 1.0)  # strafe is dropped
        await asyncio.sleep(0.4)
        assert sim.true_pose.y > 0.6 and sim.true_pose.x == pytest.approx(1.0, abs=1e-3)

        await wait_until(lambda: max(map(abs, drv.status["current_velocity"])) < 0.005)
        await fleet.skill("ih", "sit_toggle")  # rejected while still decelerating, so wait
        await wait_until(lambda: posture() == "sitting")
        assert not drv.can_move  # sitting: motion_homed false
        with pytest.raises(DriverError):
            await fleet.skill("ih", "stand_up")  # not fallen
        await fleet.skill("ih", "sit_toggle")
        await wait_until(lambda: posture() == "standing" and drv.can_move)

        sim.knock_over()
        await wait_until(lambda: posture() == "fallen" and drv.halted)
        await fleet.skill("ih", "stand_up")
        await wait_until(lambda: posture() == "standing")
        assert not drv.can_move  # the fall latched: operator must re-arm
        await fleet.arm("ih")
        assert drv.can_move
    finally:
        await fleet.close()


@run_async
async def test_arm_refuses_speeds_over_the_ducks_own_limits():
    """lease.limits caps set_speed: Arm says so up front instead of standing up and failing."""
    cfg = _cfg([{"name": "ih", "model": "inhouse", "start_pose": [1.0, 0.5, 90],
                 "linear_speed": 0.6, "turn_speed": 0.6}])  # the sim duck allows 0.20 m/s
    fleet = Fleet(cfg, sim_realistic=False)
    await fleet.start()
    drv = fleet.drivers["ih"]
    try:
        await wait_until(lambda: drv.online and drv.status.get("posture") == "limp")
        assert drv.limits["max_linear_speed"] == pytest.approx(0.20)
        with pytest.raises((DriverError, FleetError), match="max_linear_speed|上限"):
            await fleet.arm("ih")
        assert drv.status.get("posture") == "limp"  # never asked to stand up
    finally:
        await fleet.close()


@run_async
async def test_wonderduck_skill_goes_through_its_button():
    """Current firmware has no sit_toggle action: the skill runs via the button bound to it."""
    async with Rig([(1.0, 0.5, 90)], firmware="studio") as rig:
        await rig.fleet.arm("d0")
        d = rig.drv()
        assert d.controls["bindings"]["a"] == "sit_toggle"
        res = await d.skill("sit_toggle")
        assert res["accepted"] is True
        assert d.last_error is None
        # only the skills the duck reports: x/y are bound to roulade/headstand, which it lacks
        assert d.snapshot()["skills"] == ["kick_left", "kick_right", "ground_pick", "sit_toggle"]
        for skill in ("kick_left", "kick_right", "ground_pick"):
            assert (await d.skill(skill))["accepted"] is True
        assert d.last_error is None
        with pytest.raises(DriverError):
            await d.skill("roulade")
        with pytest.raises(DriverError):  # not in this duck's skills
            await d.skill("stand_up")


@run_async
async def test_rejected_action_fails_at_once_and_does_not_block_stop():
    async with Rig([(1.0, 0.5, 90)], firmware="studio") as rig:
        await rig.fleet.arm("d0")
        d = rig.drv()
        t0 = asyncio.get_running_loop().time()
        with pytest.raises(DriverError, match="unknown variant"):
            await d._action("sit_toggle", 5)
        assert asyncio.get_running_loop().time() - t0 < 1.0
        assert await d.stop() is True


@run_async
async def test_rest_releases_motors_and_arm_stands_back_up():
    async with Rig([(1.0, 0.5, 90)], firmware="studio") as rig:
        d = rig.drv()
        await rig.fleet.arm("d0")
        await rig.fleet.rest("d0")
        assert d.halted and not d.can_move
        with pytest.raises(DriverError, match="卸力"):  # still sitting down
            await d.arm()
        await wait_until(lambda: d.status.get("rest_phase") == "rested" and d.status.get("limp") is True)
        await rig.fleet.arm("d0")
        assert d.can_move and d.status.get("rest_phase") == "idle"
        await drive(rig.fleet, "d0", BodyVelocity(vx=0.2), 0.8)
        await asyncio.sleep(0.4)
        assert d.pose.y > 0.55


@run_async
async def test_goto_walks_to_a_waypoint_and_operator_can_take_over():
    async with Rig([(0.5, 0.5, 90)], linear_speed=0.3, turn_speed=1.0) as rig:
        f, d = rig.fleet, rig.drv()
        wp = f.add_waypoint("目標", 1.2, 0.9, 0.0)  # behind-right of the duck, arrive facing +x
        with pytest.raises(FleetError):  # not armed yet
            f.start_goto("d0", wp["id"])
        await f.arm("d0")
        f.start_goto("d0", wp["id"])
        assert f.snapshot()["ducks"][0]["goto"] == wp["id"]
        with pytest.raises(FleetError):  # cannot delete a point a duck is walking to
            f.delete_waypoint(wp["id"])
        await wait_until(lambda: "d0" not in f._gotos, timeout=20)
        p = d.pose
        assert math.hypot(p.x - 1.2, p.y - 0.9) < 0.08
        assert abs(math.degrees(p.theta)) < 12
        assert any("已到達" in t for _, t in d.events)

        # going back, then pressing a key cancels Go To
        back = f.add_waypoint("回去", 0.5, 0.5)
        f.start_goto("d0", back["id"])
        await asyncio.sleep(0.5)
        f.teleop("d0", BodyVelocity(vx=0.1))
        await wait_until(lambda: "d0" not in f._gotos)
        assert any("已中止" in t for _, t in d.events)
        f.delete_waypoint(back["id"])
        assert [w["name"] for w in f.snapshot()["waypoints"]] == ["目標"]


@run_async
async def test_web_waypoint_ops_round_trip():
    """Through the web socket, like the page: add, go to, rename, delete."""
    import aiohttp
    from duckarmy.web.server import WebServer
    async with Rig([(0.5, 0.5, 90)], linear_speed=0.3, turn_speed=1.0) as rig:
        web_srv = WebServer(rig.fleet)
        port = free_port()
        await web_srv.start("127.0.0.1", port)
        try:
            async with aiohttp.ClientSession() as http, http.ws_connect(f"http://127.0.0.1:{port}/ws") as ws:
                n = 0

                async def op(**m):
                    nonlocal n
                    n += 1
                    await ws.send_json({**m, "id": n})
                    while True:
                        r = await ws.receive_json()
                        if r.get("type") == "reply" and r["id"] == n:
                            return r

                r = await op(op="wp_add", name="A", x=0.5, y=0.9, theta=None)
                assert r["ok"], r
                wp = r["result"]["id"]
                assert (await op(op="arm", duck="d0"))["ok"]
                assert (await op(op="goto", duck="d0", wp=wp))["ok"]
                await wait_until(lambda: "d0" not in rig.fleet._gotos, timeout=10)
                assert (await op(op="wp_rename", wp=wp, name="B"))["result"]["name"] == "B"
                assert (await op(op="wp_delete", wp=wp))["ok"]
                assert rig.fleet.snapshot()["waypoints"] == []
        finally:
            await web_srv.stop()


@run_async
async def test_mouth_opens_while_held_and_closes_by_itself():
    async with Rig([(1.0, 0.5, 90)], firmware="studio") as rig:
        d = rig.drv()
        sent = []
        d.recorder.log = lambda duck, direction, msg: sent.append(msg) if msg.get("type") == "input" else None
        rig.fleet.mouth("d0", 1)
        await wait_until(lambda: sent and sent[-1]["left_trigger"] == 1, 2)
        opened = asyncio.get_running_loop().time()
        # the page stopped re-sending: closes by itself, not before the TTL
        await wait_until(lambda: sent[-1]["left_trigger"] == 0, d.MOUTH_TTL + 2)
        assert asyncio.get_running_loop().time() - opened >= d.MOUTH_TTL - 0.25
        assert d.last_error is None  # the device takes it (sim is strict about input fields)
        d.cfg.model = "inhouse"
        with pytest.raises(DriverError):
            rig.fleet.mouth("d0", 1)
