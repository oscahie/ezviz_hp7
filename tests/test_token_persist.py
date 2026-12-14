"""The rotated session token survives a restart (no new MFA code at each start)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ezviz_hp7 import _async_load_token, _token_store
from custom_components.ezviz_hp7.api import Hp7Api
from custom_components.ezviz_hp7.const import DOMAIN

OLD = {"session_id": "s0", "rf_session_id": "r0", "api_url": "x", "feature_code": "f"}
NEW = {"session_id": "s1", "rf_session_id": "r1", "api_url": "x", "feature_code": "f"}


@pytest.fixture(autouse=True)
def _custom(hass, enable_custom_integrations):
    hass.config.components.update({"ffmpeg", "stream"})


def _entry():
    return MockConfigEntry(
        domain=DOMAIN,
        data={"username": "u", "password": "p", "region": "eu", "serial": "S", "token": OLD},
    )


async def test_entry_token_used_until_one_is_persisted(hass, hass_storage):
    entry = _entry()
    entry.add_to_hass(hass)
    assert await _async_load_token(hass, entry) == OLD


async def test_persisted_token_wins_over_the_entry_one(hass, hass_storage):
    entry = _entry()
    entry.add_to_hass(hass)
    await _token_store(hass, entry).async_save({"token": NEW})
    assert await _async_load_token(hass, entry) == NEW


def test_current_token_follows_the_client_refresh():
    api = Hp7Api("u", "p", "eu", token=OLD)
    assert api.current_token == OLD
    api._client = SimpleNamespace(_token=NEW)  # pylocalapi rotated the ids
    assert api.current_token == NEW
    assert api.token == OLD
