from duckarmy.protocol import BodyVelocity, action_msg, can_move, input_msg, velocity_to_sticks

READY_CONTROLS = {"armed": True, "control_owned": True, "mode": "drive"}
READY_STATUS = {"robotd_connected": True, "healthy": True, "motion_enabled": True,
                "motion_homed": True, "rest_phase": "idle", "fallen": False, "limp": False}


REQUIRED_INPUT = {"type", "seq", "left_x", "left_y", "right_x", "right_y",
                  "left_trigger", "right_trigger", "buttons", "active"}


def test_minimal_input_has_only_required_fields():
    msg = input_msg(7)  # current firmware rejects anything else
    assert set(msg) == REQUIRED_INPUT
    assert msg["seq"] == 7 and msg["active"] is True and msg["buttons"] == []


def test_doc_input_adds_documented_optionals():
    assert set(input_msg(7, firmware="doc")) == REQUIRED_INPUT | {"head_stick", "mouth_held"}


def test_action_request_id_only_when_given():
    assert action_msg("stop") == {"type": "action", "name": "stop"}
    assert action_msg("stop", 3)["request_id"] == 3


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


# Deployed WonderDuck firmware: no control_owned/control_owner, one /control session only.
LEGACY_CONTROLS = {"armed": True, "mode": "drive", "human_connected": True, "human_owner": "web"}


def test_can_move_on_firmware_without_control_owned():
    assert can_move(LEGACY_CONTROLS, READY_STATUS)
    assert can_move({**LEGACY_CONTROLS, "human_owner": None}, READY_STATUS)
    assert not can_move({**LEGACY_CONTROLS, "human_owner": "gamepad"}, READY_STATUS)
    assert not can_move({**LEGACY_CONTROLS, "human_connected": False}, READY_STATUS)
    assert not can_move(LEGACY_CONTROLS, {**READY_STATUS, "rest_phase": "rested"})
