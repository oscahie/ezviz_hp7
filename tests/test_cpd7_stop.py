"""Closing a CPD7 session must tell the doorbell to stop it."""
from __future__ import annotations

import re

import pytest

from custom_components.ezviz_hp7.cpd7 import lan_client
from custom_components.ezviz_hp7.cpd7.lan_client import Cpd7LanClient

KEY = b"0123456789abcdef"


class _Socket:
    def close(self):
        pass

    def shutdown(self, how):
        pass


@pytest.fixture
def doorbell(monkeypatch):
    """Fake doorbell: hands out session ids and records the ones stopped."""
    state = {"stopped": [], "next": 100, "up": True}

    def connect(address, timeout=None):
        if not state["up"]:
            raise OSError("unreachable")
        return _Socket()

    def send(self, sock, seq, cmd, xml, tag):
        if cmd == lan_client.CMD_STOP:
            state["stopped"].append(int(re.search(rb"<Session>(\d+)", xml)[1]))
        if cmd == lan_client.CMD_INVITE:
            state["next"] += 1
            return {}, b"<Session>%d</Session>" % state["next"]
        return {}, b"<Result>0</Result>"

    monkeypatch.setattr(lan_client.socket, "create_connection", connect)
    monkeypatch.setattr(lan_client, "_discover_local_ip", lambda host: "192.0.2.1")
    monkeypatch.setattr(Cpd7LanClient, "_send_cmd", send)
    monkeypatch.setattr(lan_client, "_OPEN_SESSIONS", {})
    return state


def _open() -> Cpd7LanClient:
    client = Cpd7LanClient("192.0.2.2", "BW0000001", KEY)
    client.start()
    return client


def test_close_stops_the_session_once(doorbell):
    client = _open()
    doorbell["stopped"].clear()
    client.close()
    client.close()
    assert doorbell["stopped"] == [101]


def test_session_left_by_a_network_drop_is_stopped_before_the_next(doorbell):
    client = _open()
    doorbell["up"] = False
    client.close()
    doorbell["up"] = True
    doorbell["stopped"].clear()
    client = _open()
    assert doorbell["stopped"] == [101]
    client.close()
    assert doorbell["stopped"] == [101, 102]
