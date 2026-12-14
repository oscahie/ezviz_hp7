"""The account password is not stored; channel 99 runs on its login session."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.exceptions import ConfigEntryAuthFailed
from pytest_homeassistant_custom_component.common import MockConfigEntry

import custom_components.ezviz_hp7 as integration
from custom_components.ezviz_hp7 import api as api_mod, config_flow
from custom_components.ezviz_hp7.api import Hp7Api, is_auth_required
from custom_components.ezviz_hp7.channel99 import Channel99CodeRequired
from custom_components.ezviz_hp7.const import DOMAIN
from custom_components.ezviz_hp7.push import channel99_store
from custom_components.ezviz_hp7.pylocalapi.exceptions import EzvizAuthTokenExpired

TOKEN = {"session_id": "s1", "rf_session_id": "r1", "api_url": "api.example"}
SESSION = {"session_id": "c1", "user_id": "u1", "api_host": "api.example"}
DATA = {"username": "u", "region": "eu", "serial": "S", "token": TOKEN}


@pytest.fixture(autouse=True)
def _custom(hass, enable_custom_integrations):
    hass.config.components.update({"ffmpeg", "stream"})


async def test_old_entry_sets_channel_99_up_then_forgets_the_password(hass, hass_storage):
    entry = MockConfigEntry(domain=DOMAIN, data={**DATA, "password": "p"})
    entry.add_to_hass(hass)
    await channel99_store(hass, entry.entry_id).async_save({"user_id": "u1", "keys": {"k": 1}})
    login = MagicMock(return_value=SESSION)
    with patch.object(integration, "login_session", login):
        await integration._async_forget_password(hass, entry, Hp7Api("u", "p", token=TOKEN), "p")
    login.assert_called_once_with("u", "p", "api.example")
    assert "password" not in entry.data
    assert entry.data["channel99_session"] == SESSION
    assert await channel99_store(hass, entry.entry_id).async_load() is None


async def test_password_is_dropped_even_if_channel_99_login_fails(hass, hass_storage):
    entry = MockConfigEntry(domain=DOMAIN, data={**DATA, "password": "p"})
    entry.add_to_hass(hass)
    with (
        patch.object(integration, "login_session", side_effect=Channel99CodeRequired("x")),
        patch.object(MockConfigEntry, "async_start_reauth") as reauth,
    ):
        await integration._async_forget_password(hass, entry, Hp7Api("u", "p", token=TOKEN), "p")
    assert "password" not in entry.data and "channel99_session" not in entry.data
    reauth.assert_called_once()  # the flow asks for that code


async def test_setup_without_token_or_password_asks_to_sign_in(hass):
    entry = MockConfigEntry(domain=DOMAIN, data={**DATA, "token": None})
    entry.add_to_hass(hass)
    with pytest.raises(ConfigEntryAuthFailed):
        await integration.async_setup_entry(hass, entry)


class _FakeApi:
    def __init__(self, username, password, region="eu", token=None):
        self.password = password
        self.token = TOKEN
        self.current_token = TOKEN
        self._url = "api.example"

    def login(self, sms_code=None):
        return True


async def _reauth(hass, entry, login_session):
    with (
        patch.object(config_flow, "Hp7Api", _FakeApi),
        patch.object(config_flow, "login_session", login_session),
        patch.object(integration, "async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_REAUTH, "entry_id": entry.entry_id},
            data=entry.data,
        )
        assert result["step_id"] == "reauth_confirm"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"password": "p"}
        )
        if result.get("step_id") == "channel99_code":
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], {"sms_code": "123456"}
            )
        await hass.async_block_till_done()
    return result


async def test_reauth_stores_both_sessions_and_no_password(hass, hass_storage):
    entry = MockConfigEntry(domain=DOMAIN, data={**DATA, "channel99_session": {"old": 1}})
    entry.add_to_hass(hass)
    await channel99_store(hass, entry.entry_id).async_save({"user_id": "u1", "keys": {"k": 1}})
    result = await _reauth(hass, entry, MagicMock(return_value=SESSION))
    assert result["reason"] == "reauth_successful"
    assert "password" not in entry.data
    assert entry.data["channel99_session"] == SESSION
    assert hass_storage[f"{DOMAIN}.token.{entry.entry_id}"]["data"] == {"token": TOKEN}
    assert await channel99_store(hass, entry.entry_id).async_load() is None


async def test_reauth_asks_for_the_channel_99_code(hass, hass_storage):
    entry = MockConfigEntry(domain=DOMAIN, data=DATA)
    entry.add_to_hass(hass)
    login = MagicMock(side_effect=[Channel99CodeRequired("sent"), SESSION])
    result = await _reauth(hass, entry, login)
    assert result["reason"] == "reauth_successful"
    assert login.call_args.args == ("u", "p", "api.example", "123456")
    assert entry.data["channel99_session"] == SESSION


def test_session_that_cant_be_renewed_needs_a_login():
    api = Hp7Api("u", None, token=TOKEN)
    client = MagicMock()
    client.login.side_effect = EzvizAuthTokenExpired(
        "Token expired, Login with username and password required"
    )
    with patch.object(api_mod, "EzvizClient", return_value=client):
        assert api.force_relogin() is False
    assert api.auth_required is True
    assert is_auth_required(RuntimeError("timeout")) is False
