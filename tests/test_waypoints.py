import json
import math

import pytest

from duckarmy.config import load_config
from duckarmy.geometry import Pose
from duckarmy.goto import goto_step
from duckarmy.waypoints import Waypoint, WaypointError, WaypointStore


def test_store_persists_and_reloads(tmp_path):
    path = tmp_path / "wp.json"
    s = WaypointStore(path)
    a = s.add("夾取點", 1.2, 1.5, math.pi / 2)
    b = s.add("P2", 0.5, 0.5)
    s.rename(b.id, "門口")
    s2 = WaypointStore(path)  # restart
    assert [(w.name, w.x, w.y) for w in s2.all()] == [("夾取點", 1.2, 1.5), ("門口", 0.5, 0.5)]
    assert s2.get(a.id).theta == pytest.approx(math.pi / 2)
    assert s2.get(b.id).theta is None
    s2.delete(a.id)
    assert [w.name for w in WaypointStore(path).all()] == ["門口"]
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["waypoints"][0]["theta_deg"] is None  # human-editable, degrees like start_pose


def test_store_validates():
    s = WaypointStore(None, inside=lambda x, y: 0.1 <= x <= 1.9 and 0.1 <= y <= 1.9)
    s.add("A", 1, 1)
    for name in ("", "   ", "A", "x" * 31):
        with pytest.raises(WaypointError):
            s.add(name, 1, 1)
    with pytest.raises(WaypointError, match="邊界"):
        s.add("B", 1.95, 1)
    with pytest.raises(WaypointError):
        s.delete("nope")


def test_corrupt_file_is_an_error_not_an_empty_list(tmp_path):
    path = tmp_path / "wp.json"
    path.write_text("{broken", encoding="utf-8")
    with pytest.raises(WaypointError):
        WaypointStore(path)
    assert path.read_text(encoding="utf-8") == "{broken"  # left alone


def test_waypoints_file_sits_next_to_the_config(tmp_path):
    cfg_path = tmp_path / "lab.toml"
    cfg_path.write_text('[[duck]]\nname = "d"\nmodel = "wonderduck"\nstart_pose = [0.5, 0.5, 90]\n',
                        encoding="utf-8")
    assert load_config(cfg_path).waypoints_path == tmp_path / "waypoints.json"


def test_goto_step_phases():
    wp = Waypoint("1", "t", 1.0, 1.0, theta=0.0)
    cmd, phase = goto_step(Pose(1.0, 0.0, -math.radians(30)), wp, 0.1, 0.8)  # target 120° to the left
    assert phase == "turning" and cmd.omega == pytest.approx(0.8) and cmd.vy == 0
    assert 0 < cmd.vx < 0.05  # creeps forward while turning
    cmd, _ = goto_step(Pose(1.0, 0.0, math.radians(210)), wp, 0.1, 0.8)  # target 120° to the right
    assert cmd.omega == pytest.approx(-0.8)
    cmd, phase = goto_step(Pose(1.0, 0.0, math.pi / 2), wp, 0.1, 0.8)  # facing it
    assert phase == "walking" and cmd.vx == pytest.approx(0.1) and abs(cmd.omega) < 1e-9
    cmd, phase = goto_step(Pose(1.0, 0.99, math.pi / 2), wp, 0.1, 0.8)  # there, wrong heading
    assert phase == "facing" and cmd.omega < 0 and cmd.vx == 0
    _, phase = goto_step(Pose(1.0, 0.99, 0.05), wp, 0.1, 0.8)
    assert phase == "arrived"
