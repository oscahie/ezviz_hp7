"""HP7 Pro keypad backlight and call-button light (switch type 3)."""
from __future__ import annotations

from unittest.mock import MagicMock

from custom_components.ezviz_hp7.api import Hp7Api

SERIAL = "BK0000000-BK0000001"

# Shape read from a real HP7 Pro door station (values anonymised).
INFO = {
    "FEATURE_INFO": {
        "0": {
            "DoorLock": {
                "LightCtrl": {},
                "DoorLockMgr": {"TryErrLock": {"enabled": True, "errCount": 5}},
            }
        },
        "1": {
            "Video": {
                "LightCtrl": {},
                "KeypadMgr": {
                    "KeypadLinkageParam": {
                        "soundPromptParam": {"buttonSound": True},
                        "LEDPromptParam": {"backlightEnabled": False},
                    }
                },
            }
        },
    },
    "SWITCH": [{"type": 3, "enable": True}, {"type": 7, "enable": False}],
}


def _api():
    api = Hp7Api("u", "p")
    api._client = MagicMock()
    api._token = {"session": "x"}
    return api


def test_reads_both_states():
    out = _api()._parse_extra_states(SERIAL, INFO)
    assert out["indicator_light_on"] is True
    assert out["keypad_backlight_on"] is False
    assert out["privacy_on"] is False


def test_models_without_them_report_nothing():
    out = _api()._parse_extra_states(SERIAL, {"SWITCH": [{"type": 7, "enable": True}]})
    assert "indicator_light_on" not in out
    assert "keypad_backlight_on" not in out


def test_backlight_write_keeps_the_button_sound():
    api = _api()
    api._parse_extra_states(SERIAL, INFO)
    assert api.set_keypad_backlight(SERIAL, True)
    kwargs = api._client.set_iot_feature.call_args.kwargs
    assert api._client.set_iot_feature.call_args.args == (SERIAL,)
    assert kwargs["resource_identifier"] == "Video"
    assert kwargs["local_index"] == "1"
    assert kwargs["domain_id"] == "KeypadMgr"
    assert kwargs["action_id"] == "KeypadLinkageParam"
    assert kwargs["value"] == {
        "value": {
            "soundPromptParam": {"buttonSound": True},
            "LEDPromptParam": {"backlightEnabled": True},
        }
    }
    # The value read at status time is not changed in place.
    assert INFO["FEATURE_INFO"]["1"]["Video"]["KeypadMgr"]["KeypadLinkageParam"][
        "LEDPromptParam"
    ]["backlightEnabled"] is False


def test_indicator_write_uses_switch_type_3():
    api = _api()
    assert api.set_indicator_light(SERIAL, False)
    api._client.switch_status.assert_called_once_with(SERIAL, 3, False)


def test_old_hp7_reports_keypad_block_but_has_no_keypad():
    """CS-HPD7-R100: same KeypadMgr block, no wrong-code lock-out, no keypad."""
    old = {
        "FEATURE_INFO": {"1": INFO["FEATURE_INFO"]["1"]},
        "SWITCH": [{"type": 3, "enable": True}],
    }
    out = _api()._parse_extra_states(SERIAL, old)
    assert "keypad_backlight_on" not in out
    assert out["indicator_light_on"] is True


def test_ring_sound_and_watermark_states():
    info = {"SWITCH": [{"type": 39, "enable": 1}, {"type": 702, "enable": False}]}
    out = _api()._parse_extra_states(SERIAL, info)
    assert out["ring_sound_on"] is True
    assert out["logo_watermark_on"] is False


def test_ring_sound_and_watermark_absent_when_not_reported():
    out = _api()._parse_extra_states(SERIAL, {"SWITCH": [{"type": 7, "enable": True}]})
    assert "ring_sound_on" not in out
    assert "logo_watermark_on" not in out


def test_ring_sound_and_watermark_writes():
    api = _api()
    assert api.set_ring_sound(SERIAL, False)
    api._client.switch_status.assert_called_with(SERIAL, 39, False)
    assert api.set_logo_watermark(SERIAL, True)
    api._client.switch_status.assert_called_with(SERIAL, 702, True)
    api._client.switch_status.side_effect = RuntimeError("boom")
    assert api.set_logo_watermark(SERIAL, False) is False
