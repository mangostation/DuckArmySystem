import math

import pytest

from duckarmy.estimator import DeadReckoner
from duckarmy.geometry import Pose, advance, quat_from_yaw, wrap_angle, yaw_from_quat


@pytest.mark.parametrize("yaw", [0.0, 0.5, -2.0, math.pi - 0.01])
def test_quat_yaw_roundtrip(yaw):
    assert yaw_from_quat(quat_from_yaw(yaw)) == pytest.approx(yaw)


def test_wrap_angle():
    assert wrap_angle(3 * math.pi / 2) == pytest.approx(-math.pi / 2)


def feed(dr, samples, dt=0.05):
    t = 0.0
    for vel, quat in samples:
        dr.update(t, vel, quat)
        t += dt
    return dr.pose


def test_forward_along_heading_from_imu_with_arbitrary_offset():
    # duck starts facing +y (90°); IMU's own frame reads 30° at that moment
    dr = DeadReckoner(Pose(0.5, 0.5, math.pi / 2))
    q = quat_from_yaw(math.radians(30))
    pose = feed(dr, [([0.1, 0, 0], q)] * 21)  # 20 intervals * 0.05 s * 0.1 m/s = 0.1 m
    assert pose.x == pytest.approx(0.5, abs=1e-9)
    assert pose.y == pytest.approx(0.6)
    assert pose.theta == pytest.approx(math.pi / 2)


def test_lateral_is_to_the_left():
    dr = DeadReckoner(Pose(1, 1, 0), yaw_source="velocity")
    pose = feed(dr, [([0, 0.1, 0], None)] * 21)
    assert (pose.x, pose.y) == (pytest.approx(1), pytest.approx(1.1))


def test_turn_from_velocity_matches_ideal_arc():
    dr = DeadReckoner(Pose(0, 0, 0), yaw_source="velocity")
    pose = feed(dr, [([0.1, 0, 0.5], None)] * 41, dt=0.05)  # 2 s
    ideal = advance(Pose(0, 0, 0), 0.1, 0, 0.5, 2.0)
    assert pose.theta == pytest.approx(ideal.theta)
    assert math.hypot(pose.x - ideal.x, pose.y - ideal.y) < 0.005


def test_velocity_scale_flips_axis():
    dr = DeadReckoner(Pose(1, 1, 0), yaw_source="velocity", velocity_scale=(1, -1, 1))
    pose = feed(dr, [([0, 0.1, 0], None)] * 21)
    assert pose.y == pytest.approx(0.9)


def test_gap_marks_untrusted_and_does_not_integrate():
    dr = DeadReckoner(Pose(1, 1, 0), yaw_source="velocity")
    dr.update(0.0, [0.1, 0, 0])
    dr.update(2.0, [0.1, 0, 0])  # 2 s gap
    assert not dr.trusted
    assert dr.pose.x == pytest.approx(1)


def test_reset_restores_trust_and_recaptures_yaw_offset():
    dr = DeadReckoner(Pose(0, 0, 0))
    dr.update(0.0, [0, 0, 0], quat_from_yaw(1.0))
    dr.mark_untrusted("lost")
    dr.reset(Pose(1, 1, math.pi))
    assert dr.trusted
    dr.update(1.0, [0, 0, 0], quat_from_yaw(1.2))
    assert dr.pose.theta == pytest.approx(-math.pi, abs=1e-9) or dr.pose.theta == pytest.approx(math.pi)
    dr.update(1.05, [0, 0, 0], quat_from_yaw(1.3))
    assert wrap_angle(dr.pose.theta - math.pi) == pytest.approx(0.1)
