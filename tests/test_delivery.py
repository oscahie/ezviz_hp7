"""Simulated cloud, MQTT and HA. No physical device or network required."""
import asyncio
import json
from threading import Event
from time import monotonic
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import paho.mqtt.client as mqtt
import pytest

from custom_components.ezviz_hp7 import delivery
from custom_components.ezviz_hp7.coordinator import Hp7Coordinator
from custom_components.ezviz_hp7.event import Hp7UnlockEvent
from custom_components.ezviz_hp7.longlink._longlink_session import Channel99Session
from custom_components.ezviz_hp7.push import Hp7PushListener
from custom_components.ezviz_hp7.pylocalapi.camera import EzvizCamera

SERIAL = "PRIVATE-DEVICE"
WHEN = "2026-12-23 11:54:03"


@pytest.mark.parametrize("transport", ["channel99", "legacy"])
async def test_origin_publish_and_redaction(hass, tmp_path, transport):
    api = MagicMock()
    api.get_key_list.return_value = []
    api.get_biometric_key_names.return_value = {}
    api.fetch_unlock_log.return_value = []
    api.get_recent_alarms.return_value = []
    api.get_event_status.return_value = {"last_alarm_time": None}
    coord = Hp7Coordinator(hass, api, SERIAL)
    coord.delivery.path = tmp_path / "trace"
    listener = Hp7PushListener(hass, api, coord)
    event = Hp7UnlockEvent(coord, SERIAL, "HP7")
    event.hass = hass
    unsub = coord.async_add_listener(event._handle_coordinator_update)
    await coord._async_refresh(raise_on_entry_error=True)
    msg = {"deviceSerial": SERIAL, "msgId": "sensitive-id", "timeStr": WHEN,
           "pic": "signed-link", "title": "private name"}

    def fetch(*args):
        camera = EzvizCamera(api, SERIAL, {})
        camera._alarm_list()
        return {"last_alarm_time": WHEN}

    api.get_event_status.side_effect = fetch
    api.get_device_messages_list.return_value = {"message": [msg]}
    api.get_recent_alarms.return_value = [
        {"alarmId": "sensitive-id", "alarmStartTime": 1234, "alarmStartTimeStr": WHEN,
         "alarmType": 10242, "customerType": "Monitor"}]
    info = delivery.push_info({"ext": {"msgId": "sensitive-id", "time": WHEN,
                                        "customerType": "private name"}}, transport, True)
    coord.delivery.emit("push", **info)
    with patch.object(event, "async_write_ha_state"), patch.object(event, "_trigger_event"):
        await listener._refresh(None, info=info, received=monotonic(), delay=4)
        await coord._async_refresh(scheduled=True)
        await coord.async_refresh()
    unsub()
    await listener.async_stop()
    await hass.async_block_till_done()
    raw = coord.delivery.path.read_text()
    assert all(v not in raw for v in (SERIAL, "sensitive-id", "signed-link", "private name"))
    rows = [json.loads(s) for s in raw.splitlines()]
    runs = [r for r in rows if r["kind"] == "refresh"]
    assert [r["source"] for r in runs] == ["setup", transport, "poll", "requested"]
    api.get_status.assert_not_called()
    assert all(r["lane"] == "events" for r in runs)
    cycle = runs[1]
    assert cycle["push_ref"] == info["push_ref"] and cycle["delay_s"] == 4
    assert cycle["message_id"] == info["message_id"] == cycle["published"][0]["alarm_id"]
    assert cycle["query_start"] <= cycle["query_end"] <= cycle["published"][0]["at"]
    assert cycle["published"][0]["entity"] == "event.unlock"
    assert "published" not in runs[2] and "push_ref" not in runs[2]
    assert coord.delivery.path.stat().st_mode & 0o777 == 0o600
    assert delivery.CYCLE.get() is delivery.CAUSE.get() is None


async def test_ignored_push_and_stale_cloud(hass, tmp_path):
    api = MagicMock()
    api.get_event_status.return_value = {}
    coord = Hp7Coordinator(hass, api, SERIAL)
    coord.delivery.path = tmp_path / "trace"
    coord.data = {"old": True}
    listener = Hp7PushListener(hass, api, coord)
    listener._on_message({"ext": {"device_serial": "different"}}, transport="channel99")
    assert not listener._refresh_unsubs
    await coord._async_refresh(scheduled=True)
    await hass.async_block_till_done()
    snapshot = coord.delivery.snapshot()
    assert snapshot["health"]["last_received"] and snapshot["health"]["last_accepted"] is None
    assert not snapshot["recent"][-1]["status_ok"] and coord.data == {"old": True}
    await listener.async_stop()


def test_loop_exit_without_exception():
    observe = MagicMock()
    session = Channel99Session(("host", 1), b"x", lambda: "", {}, MagicMock(),
                               MagicMock(), observe=observe)
    client = MagicMock()
    client.loop.return_value = mqtt.MQTT_ERR_CONN_LOST
    session._client = lambda _: client
    session._run_mqtt(SimpleNamespace(broker={"Address": "host", "Port": 1}), Event())
    observe.assert_called_once_with("loop_exit", result=int(mqtt.MQTT_ERR_CONN_LOST))


def test_retention(tmp_path, monkeypatch):
    monkeypatch.setattr(delivery, "_MAX_BYTES", 1)
    delivery._append(tmp_path / "trace", [{"i": i} for i in range(7)])
    assert sorted(json.loads(f.read_text())["i"] for f in tmp_path.iterdir()) == [3, 4, 5, 6]


async def test_io_error_is_nonfatal(hass, tmp_path):
    trace = delivery.Timeline(hass, SERIAL)
    trace.path = tmp_path / "missing" / "trace"
    trace.emit("test")
    await hass.async_block_till_done()
    assert trace.dropped == 1 and trace.write_error == "FileNotFoundError"


async def test_poll_waiting_for_push_refresh_keeps_its_origin(hass, tmp_path):
    api = MagicMock()
    api.get_key_list.return_value = []
    api.get_biometric_key_names.return_value = {}
    api.fetch_unlock_log.return_value = []
    entered = asyncio.Event()
    release = Event()

    def status(*args):
        hass.loop.call_soon_threadsafe(entered.set)
        release.wait(3)
        return {"last_alarm_time": None}

    api.get_event_status.side_effect = status
    coord = Hp7Coordinator(hass, api, SERIAL)
    coord.delivery.path = tmp_path / "trace"
    listener = Hp7PushListener(hass, api, coord)
    info = delivery.push_info({}, "channel99", True)
    task = asyncio.create_task(listener._refresh(None, info=info, received=monotonic(), delay=0))
    await asyncio.wait_for(entered.wait(), 2)
    poll = asyncio.create_task(coord._handle_refresh_interval())
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(task, poll)
    await hass.async_block_till_done()
    runs = list(coord.delivery.recent)
    assert [r["source"] for r in runs] == ["channel99", "poll"]
    assert "push_ref" not in runs[1]
    await listener.async_stop()
