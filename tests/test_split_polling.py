"""Regression tests for separate HP7 event and device polls."""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, call

import pytest

from custom_components.ezviz_hp7.api import Hp7Api
from custom_components.ezviz_hp7.coordinator import Hp7Coordinator

SERIAL = "test-station"


@pytest.mark.parametrize("subtype", [2701, 10242])
def test_event_request_is_inbox_only(subtype):
    api = Hp7Api("test", token={"session": "test"})
    client = api._client = MagicMock()
    client.get_device_infos.return_value = {
        "STATUS": {"optionals": {"timeZone": 1}},
        "deviceInfos": {"status": 1},
        "WIFI": {"signal": 78},
    }
    client.get_dev_config.return_value = {"valueInfo": "{}"}
    settings = api.get_status(SERIAL)
    assert settings["cam_timezone"] == 1
    assert settings["status"] == 1
    assert "last_alarm_time" not in settings
    client.get_device_messages_list.assert_not_called()
    client.reset_mock()
    client.get_device_messages_list.return_value = {"message": [{
        "deviceSerial": SERIAL, "timeStr": "2026-12-23 11:53:08",
        "msgId": "test", "title": "test event", "subType": subtype,
    }]}
    event = api.get_event_status(SERIAL, settings["cam_timezone"])
    assert event["last_alarm_time"]
    assert "status" not in event
    assert client.method_calls == [
        call.get_device_messages_list(serials=SERIAL, limit=1, date="", end_time="")
    ]


@pytest.mark.parametrize("viewers", [0, 1])
async def test_separate_intervals_and_errors(hass, tmp_path, viewers):
    api = MagicMock()
    api.get_status.return_value = {"status": 1, "cam_timezone": 1}
    api.get_event_status.return_value = {"last_alarm_time": None}
    api.get_key_list.return_value = []
    api.get_biometric_key_names.return_value = {}
    api.fetch_unlock_log.return_value = []
    events = Hp7Coordinator(hass, api, SERIAL)
    events.live_relay = SimpleNamespace(
        _active_lan=True, _active_clients=viewers, _snapshot_clients=0
    )
    settings = events.settings
    events.delivery.path = tmp_path / "trace"
    await settings._async_refresh(scheduled=True)
    await events._async_refresh(scheduled=True)
    assert events.update_interval == timedelta(seconds=10)
    assert settings.update_interval == timedelta(seconds=60)
    api.get_status.assert_called_once_with(SERIAL, None)
    api.get_event_status.assert_called_once_with(SERIAL, 1)
    await hass.async_block_till_done()
    first, second = events.delivery.recent
    assert (first["lane"], first["interval_s"]) == ("settings", 60)
    assert (second["lane"], second["interval_s"]) == ("events", 10)
    assert second["lan_viewers"] is bool(viewers)
    api.get_status.side_effect = TimeoutError
    await settings.async_refresh()
    await events._async_refresh(scheduled=True)
    assert settings._fail_streak == 1 and events._fail_streak == 0
    assert api.get_status.call_count == api.get_event_status.call_count == 2
    api.get_status.side_effect = None
    api.get_event_status.return_value = {}
    await events._async_refresh(scheduled=True)
    await settings.async_refresh()
    assert settings._fail_streak == 0 and events._fail_streak == 1
    api.get_key_list.assert_called_once()
    api.get_biometric_key_names.assert_called_once()
    await hass.async_block_till_done()
