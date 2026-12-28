from duckarmy.protocol import BodyVelocity, can_move, input_msg, velocity_to_sticks

READY_CONTROLS = {"armed": True, "control_owned": True, "mode": "drive"}
READY_STATUS = {"robotd_connected": True, "healthy": True, "motion_enabled": True,
                "motion_homed": True, "rest_phase": "idle", "fallen": False, "limp": False}


def test_input_has_exactly_documented_fields():
    msg = input_msg(7)
    assert set(msg) == {"type", "seq", "left_x", "left_y", "right_x", "right_y", "head_stick",
                        "left_trigger", "right_trigger", "buttons", "active", "mouth_held"}
    assert msg["seq"] == 7 and msg["active"] is True and msg["buttons"] == []


def test_velocity_to_sticks_scales_signs_and_clamps():
    s = velocity_to_sticks(BodyVelocity(0.05, 0.1, 0.6), linear_speed=0.1, turn_speed=0.3)
    assert s.left_y == 0.5
    assert s.left_x == -1.0  # leftward -> negative stick under the default sign
    assert s.right_x == -1.0  # clamped


def test_can_move_requires_every_condition():
    assert can_move(READY_CONTROLS, READY_STATUS)
    assert not can_move({**READY_CONTROLS, "control_owned": False}, READY_STATUS)
    assert not can_move(READY_CONTROLS, {**READY_STATUS, "fallen": True})
    assert not can_move(READY_CONTROLS, {k: v for k, v in READY_STATUS.items() if k != "motion_homed"})
