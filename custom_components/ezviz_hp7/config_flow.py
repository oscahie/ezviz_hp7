"""Config flow for EZVIZ HP7 integration."""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult, section
from homeassistant.helpers.storage import Store
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import Hp7Api
from .channel99 import Channel99CodeRequired, Channel99Error, login_session
from .const import (
    CONF_CHANNEL99_SESSION,
    DOMAIN,
    CONF_REGION,
    CONF_SERIAL,
    CONF_MONITOR_SERIAL,
    CONF_OWNER_USERNAME,
    CONF_OWNER_PASSWORD,
    CONF_RELAY_PORT,
    CONF_RELAY_BIND,
    DEFAULT_RELAY_BIND,
    CONF_AGGRESSIVE_MPEGTS,
    CONF_VIDEO_CODEC,
    VIDEO_CODEC_AUTO,
    VIDEO_CODECS,
    CONF_STREAM_SOURCE,
    STREAM_SOURCE_CLOUD,
    STREAM_SOURCES,
    CONF_STREAM_MODE,
    STREAM_MODE_AUTO,
    STREAM_MODES,
    CONF_DIAGNOSTIC_DUMPS,
    CONF_ENCRYPTION_KEY,
    CONF_VERIFICATION_CODE,
    CONF_STREAM_QUALITY,
    STREAM_QUALITY_MAIN,
    STREAM_QUALITIES,
)
from .pylocalapi.exceptions import EzvizAuthVerificationCode
from .push import channel99_store

CONF_SMS_CODE = "sms_code"

# Options form layout: the live-video fields sit in an expanded section, the
# relay / troubleshooting knobs in a collapsed one. Saved options stay flat;
# only the form nests them.
SECTION_VIDEO = "video"
SECTION_ADVANCED = "advanced"
SECTION_MONITOR_OWNER = "monitor_owner"
_SECTIONS = (SECTION_VIDEO, SECTION_ADVANCED, SECTION_MONITOR_OWNER)


def _radio(options: list[str], translation_key: str) -> SelectSelector:
    """One-option-per-line picker whose labels come from translations."""
    return SelectSelector(
        SelectSelectorConfig(
            options=options,
            mode=SelectSelectorMode.LIST,
            translation_key=translation_key,
        )
    )


def _flatten_sections(user_input: dict[str, Any]) -> dict[str, Any]:
    """Merge the form's section sub-dicts back into one flat dict."""
    flat = {k: v for k, v in user_input.items() if k not in _SECTIONS}
    for key in _SECTIONS:
        sub = user_input.get(key)
        if isinstance(sub, dict):
            flat.update(sub)
    return flat
SMS_SCHEMA = vol.Schema({vol.Required(CONF_SMS_CODE): str})

_LOGGER = logging.getLogger(__name__)

# Schema for initial username/password entry
DATA_SCHEMA = vol.Schema(
    {
        vol.Required("username"): str,
        vol.Required("password"): str,
        vol.Required(CONF_REGION, default="eu"): vol.In(
            ["eu", "us", "cn", "as", "sa", "ru"]
        ),
    }
)

# Schema for manual serial entry
SERIAL_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_SERIAL): str,
    }
)


def _looks_like_long_serial(serial: str) -> bool:
    """Check if serial looks like a long/stable identifier.
    
    Args:
        serial: Serial string to check.
        
    Returns:
        True if serial appears to be a long identifier.
    """
    # Heuristic: long serials usually contain dashes or are quite long
    return ("-" in serial) or (len(serial) >= 12)


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Config flow for EZVIZ HP7 integration."""

    VERSION = 1

    @staticmethod
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> "OptionsFlow":
        """Return the options flow.

        Home Assistant 2024.12+ injects `config_entry` automatically as a
        base-class property — we must not pass it to the constructor or
        assign it from a subclass, or the UI gets a 500.
        """
        return OptionsFlow()

    def __init__(self) -> None:
        """Initialize config flow."""
        self._cached_creds: dict[str, Any] | None = None
        self._device_options: dict[str, str] | None = None
        self._serial_to_unique: dict[str, str] | None = None
        self._pending_api: Hp7Api | None = None  # set during 2FA flow
        self._reauth_entry: config_entries.ConfigEntry | None = None
        # Channel 99 needs its own (app-profile) login, done while the
        # password is at hand; it may ask for a code of its own.
        self._channel99_tried = False
        self._channel99_code: str | None = None
        self._channel99_host = ""
        self._after_channel99: Callable[[], Awaitable[FlowResult]] | None = None
        self._main_api: Hp7Api | None = None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle user data entry step.
        
        Args:
            user_input: User provided data.
            
        Returns:
            Form config or next step.
        """
        if user_input is None:
            return self.async_show_form(step_id="user", data_schema=DATA_SCHEMA)

        # Try to authenticate and list devices
        try:
            api = Hp7Api(
                user_input["username"],
                user_input["password"],
                user_input[CONF_REGION],
            )
            ok = await self.hass.async_add_executor_job(api.login)
            if not ok:
                raise ValueError("Login returned False")
        except EzvizAuthVerificationCode:
            # Cloud already pushed the SMS code; hand off to async_step_sms.
            self._cached_creds = user_input
            self._pending_api = api
            return await self.async_step_sms()
        except ValueError as exc:
            _LOGGER.error("EZVIZ authentication failed: %s", exc)
            return self.async_show_form(
                step_id="user",
                data_schema=DATA_SCHEMA,
                errors={"base": "auth"},
            )
        except Exception as exc:
            _LOGGER.error("EZVIZ API error: %s", exc)
            return self.async_show_form(
                step_id="user",
                data_schema=DATA_SCHEMA,
                errors={"base": "cannot_connect"},
            )

        return await self._post_login(api, user_input)

    async def _post_login(
        self, api: Hp7Api, user_input: dict[str, Any]
    ) -> FlowResult:
        """Branch to pick-serial or enter-serial after a successful login."""
        if api.token:
            user_input["token"] = api.token
        if not self._channel99_tried:
            self._cached_creds = user_input
            return await self._async_channel99_login(
                api, lambda: self._post_login(api, user_input)
            )

        devices: dict[str, dict[str, Any]] = {}
        try:
            if hasattr(api, "list_devices"):
                devices = await self.hass.async_add_executor_job(api.list_devices)
        except Exception as exc:
            _LOGGER.error("EZVIZ device list error: %s", exc)
            return self.async_show_form(
                step_id="user",
                data_schema=DATA_SCHEMA,
                errors={"base": "cannot_connect"},
            )

        options: dict[str, str] = {}
        serial_to_unique: dict[str, str] = {}

        for serial_key, info in (devices or {}).items():
            name = (info.get("name") or info.get("device_name") or "Device").strip()
            api_unique = (
                info.get("device_id")
                or info.get("uuid")
                or info.get("serial_long")
                or info.get("full_serial")
                or None
            )
            if _looks_like_long_serial(serial_key):
                shown_serial = serial_key
            else:
                shown_serial = (
                    info.get("serial_long") or info.get("full_serial") or None
                )
            if not shown_serial:
                continue
            unique_id = api_unique or shown_serial
            if shown_serial in options or unique_id in serial_to_unique.values():
                continue
            options[shown_serial] = f"{name} ({shown_serial})"
            serial_to_unique[shown_serial] = unique_id

        self._cached_creds = user_input

        if options:
            self._device_options = options
            self._serial_to_unique = serial_to_unique
            return await self.async_step_pick_serial()
        return await self.async_step_enter_serial()

    async def async_step_sms(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Ask for the 2FA SMS code and re-attempt login with it.

        Reached from async_step_user when the EZVIZ cloud answers with code
        6002 (MFA enabled). pylocalapi has already triggered the SMS push, so
        we just need to collect the code from the user.
        """
        if self._pending_api is None or self._cached_creds is None:
            # State lost (e.g. flow resumed in a weird way): bounce back to the
            # credentials step rather than crash.
            return await self.async_step_user()

        if user_input is None:
            return self.async_show_form(step_id="sms", data_schema=SMS_SCHEMA)

        raw = str(user_input.get(CONF_SMS_CODE, "")).strip()
        try:
            code_int = int(raw)
        except ValueError:
            return self.async_show_form(
                step_id="sms",
                data_schema=SMS_SCHEMA,
                errors={"base": "invalid_sms"},
            )

        api = self._pending_api
        try:
            await self.hass.async_add_executor_job(api.login, code_int)
        except EzvizAuthVerificationCode:
            return self.async_show_form(
                step_id="sms",
                data_schema=SMS_SCHEMA,
                errors={"base": "invalid_sms"},
            )
        except Exception as exc:  # noqa: BLE001
            _LOGGER.error("EZVIZ SMS auth failed: %s", exc)
            return self.async_show_form(
                step_id="sms",
                data_schema=SMS_SCHEMA,
                errors={"base": "cannot_connect"},
            )

        self._pending_api = None
        if self._reauth_entry is not None:
            return await self._async_finish_reauth(api)
        return await self._post_login(api, self._cached_creds)

    # ---- Channel 99 --------------------------------------------------------

    async def _async_channel99_login(
        self, api: Hp7Api, then: Callable[[], Awaitable[FlowResult]]
    ) -> FlowResult:
        """App-profile login for channel 99; the session goes in the entry.

        Without it the integration still works, doorbell calls just arrive by
        polling; the push listener then asks for re-authentication.
        """
        self._channel99_tried = True
        self._main_api = api
        creds = self._cached_creds or {}
        self._channel99_host = self._channel99_host or str(
            (api.token or {}).get("api_url") or api._url
        )
        try:
            creds[CONF_CHANNEL99_SESSION] = await self.hass.async_add_executor_job(
                login_session,
                creds["username"],
                creds["password"],
                self._channel99_host,
                self._channel99_code,
            )
        except Channel99CodeRequired:
            self._after_channel99 = then
            return self.async_show_form(step_id="channel99_code", data_schema=SMS_SCHEMA)
        except Channel99Error as exc:
            if self._channel99_code:
                return self.async_show_form(
                    step_id="channel99_code",
                    data_schema=SMS_SCHEMA,
                    errors={"base": "invalid_sms"},
                )
            _LOGGER.warning("EZVIZ channel-99 login failed: %s", exc)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("EZVIZ channel-99 login failed: %s", exc)
        return await then()

    async def async_step_channel99_code(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """The code EZVIZ sent for the channel-99 (app-profile) login."""
        if user_input is None or self._after_channel99 is None:
            return self.async_show_form(step_id="channel99_code", data_schema=SMS_SCHEMA)
        self._channel99_code = str(user_input.get(CONF_SMS_CODE, "")).strip()
        then = self._after_channel99
        assert self._main_api is not None
        return await self._async_channel99_login(self._main_api, then)

    # ---- Re-authentication -------------------------------------------------

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> FlowResult:
        """EZVIZ wants a new login (session expired, code asked)."""
        self._reauth_entry = self._get_reauth_entry()
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Ask for the account password; it only lives in this flow."""
        entry = self._reauth_entry
        assert entry is not None
        schema = vol.Schema({vol.Required("password"): str})
        placeholders = {"username": entry.data["username"]}
        if user_input is None:
            return self.async_show_form(
                step_id="reauth_confirm",
                data_schema=schema,
                description_placeholders=placeholders,
            )
        password = str(user_input["password"])
        self._cached_creds = {**entry.data, "password": password}
        api = Hp7Api(entry.data["username"], password, entry.data[CONF_REGION])
        try:
            await self.hass.async_add_executor_job(api.login)
        except EzvizAuthVerificationCode:
            self._pending_api = api
            return await self.async_step_sms()
        except Exception as exc:  # noqa: BLE001
            _LOGGER.error("EZVIZ HP7 re-authentication failed: %s", exc)
            return self.async_show_form(
                step_id="reauth_confirm",
                data_schema=schema,
                description_placeholders=placeholders,
                errors={"base": "auth" if "ncorrect" in str(exc) else "cannot_connect"},
            )
        return await self._async_finish_reauth(api)

    async def _async_finish_reauth(self, api: Hp7Api) -> FlowResult:
        """Channel-99 login, then store both sessions (not the password)."""
        entry = self._reauth_entry
        assert entry is not None
        if not self._channel99_tried:
            return await self._async_channel99_login(
                api, lambda: self._async_finish_reauth(api)
            )
        token = api.current_token
        await Store(self.hass, 1, f"{DOMAIN}.token.{entry.entry_id}").async_save(
            {"token": dict(token or {})}
        )
        data = {
            k: v for k, v in entry.data.items()
            if k not in ("password", CONF_CHANNEL99_SESSION)
        }
        data["token"] = token
        session = (self._cached_creds or {}).get(CONF_CHANNEL99_SESSION)
        if session:
            data[CONF_CHANNEL99_SESSION] = session
            # Long-link keys belong to the previous session.
            await channel99_store(self.hass, entry.entry_id).async_remove()
        return self.async_update_reload_and_abort(entry, data=data)

    def _creds_to_store(self) -> dict[str, Any]:
        """Entry data from the login steps, without the account password."""
        return {
            k: v for k, v in (self._cached_creds or {}).items() if k != "password"
        }

    async def async_step_pick_serial(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle device selection from list.
        
        Args:
            user_input: User selected device.
            
        Returns:
            Form config or config entry.
        """
        assert self._device_options is not None, "Device list not prepared"

        schema = vol.Schema(
            {vol.Required(CONF_SERIAL): vol.In(list(self._device_options.keys()))}
        )

        if user_input is None:
            return self.async_show_form(
                step_id="pick_serial",
                data_schema=schema,
                description_placeholders={
                    "devices": ", ".join(self._device_options.values())
                },
            )

        serial = user_input[CONF_SERIAL]

        # Use stable unique ID if available
        unique_id = None
        if self._serial_to_unique:
            unique_id = self._serial_to_unique.get(serial)

        await self.async_set_unique_id(unique_id or serial)
        self._abort_if_unique_id_configured()

        data = {**self._creds_to_store(), CONF_SERIAL: serial}
        title = f"EZVIZ HP7 ({serial})"
        return self.async_create_entry(title=title, data=data)

    async def async_step_enter_serial(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle manual serial entry.
        
        Args:
            user_input: User provided serial number.
            
        Returns:
            Form config or config entry.
        """
        if user_input is None:
            return self.async_show_form(
                step_id="enter_serial",
                data_schema=SERIAL_SCHEMA,
            )

        serial = user_input[CONF_SERIAL].strip()

        # Normalize serial
        await self.async_set_unique_id(serial)
        self._abort_if_unique_id_configured()

        data = {**self._creds_to_store(), CONF_SERIAL: serial}
        title = f"EZVIZ HP7 ({serial})"
        return self.async_create_entry(title=title, data=data)


class OptionsFlow(config_entries.OptionsFlow):
    """Options flow to configure optional indoor monitor serial.

    Note: do NOT assign `self.config_entry` in __init__ — Home Assistant
    2024.12+ makes that a base-class property and assigning to it from a
    subclass raises and surfaces in the UI as 500 "Server got itself in
    trouble".
    """

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Manage options."""
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input = _flatten_sections(user_input)
            owner_user = str(user_input.get(CONF_OWNER_USERNAME) or "").strip()
            owner_pass = str(user_input.get(CONF_OWNER_PASSWORD) or "")
            if owner_user and not owner_pass:
                errors["base"] = "owner_password_missing"
            elif owner_user:
                errors.update(
                    await self.hass.async_add_executor_job(
                        _check_owner_login,
                        owner_user,
                        owner_pass,
                        self.config_entry.data.get(CONF_REGION, "eu"),
                    )
                )
        if user_input is not None and not errors:
            monitor = (user_input.get(CONF_MONITOR_SERIAL) or "").strip()
            try:
                relay_port = int(user_input.get(CONF_RELAY_PORT) or 0)
            except (TypeError, ValueError):
                relay_port = 0
            if relay_port < 0 or relay_port > 65535:
                relay_port = 0
            relay_bind = (
                str(user_input.get(CONF_RELAY_BIND) or DEFAULT_RELAY_BIND)
            ).strip() or DEFAULT_RELAY_BIND
            aggressive = bool(user_input.get(CONF_AGGRESSIVE_MPEGTS, False))
            codec = str(
                user_input.get(CONF_VIDEO_CODEC) or VIDEO_CODEC_AUTO
            ).lower()
            if codec not in VIDEO_CODECS:
                codec = VIDEO_CODEC_AUTO
            source = str(
                user_input.get(CONF_STREAM_SOURCE) or STREAM_SOURCE_CLOUD
            ).lower()
            if source not in STREAM_SOURCES:
                source = STREAM_SOURCE_CLOUD
            mode = str(
                user_input.get(CONF_STREAM_MODE) or STREAM_MODE_AUTO
            ).lower()
            if mode not in STREAM_MODES:
                mode = STREAM_MODE_AUTO
            quality = str(
                user_input.get(CONF_STREAM_QUALITY) or STREAM_QUALITY_MAIN
            ).lower()
            if quality not in STREAM_QUALITIES:
                quality = STREAM_QUALITY_MAIN
            dumps = bool(user_input.get(CONF_DIAGNOSTIC_DUMPS, False))
            enc_key = str(user_input.get(CONF_ENCRYPTION_KEY) or "").strip()
            verify_code = str(
                user_input.get(CONF_VERIFICATION_CODE) or ""
            ).strip()
            return self.async_create_entry(
                title="",
                data={
                    CONF_MONITOR_SERIAL: monitor,
                    CONF_RELAY_PORT: relay_port,
                    CONF_RELAY_BIND: relay_bind,
                    CONF_AGGRESSIVE_MPEGTS: aggressive,
                    CONF_VIDEO_CODEC: codec,
                    CONF_STREAM_SOURCE: source,
                    CONF_STREAM_MODE: mode,
                    CONF_STREAM_QUALITY: quality,
                    CONF_DIAGNOSTIC_DUMPS: dumps,
                    CONF_ENCRYPTION_KEY: enc_key,
                    CONF_VERIFICATION_CODE: verify_code,
                    CONF_OWNER_USERNAME: owner_user,
                    CONF_OWNER_PASSWORD: owner_pass if owner_user else "",
                },
            )

        # No auto-suggest. CP5/CP7 (single-piece doorbells) report a
        # composite serial too — `BE9259083-BE9140879` — but the part before
        # the dash is NOT a real monitor; querying ChimeMusic on it returns
        # 403 and spawns a phantom device in HA. Users with HP7 / HP7
        # bifamigliare can type the real monitor serial(s) here manually.
        current = self.config_entry.options.get(
            CONF_MONITOR_SERIAL,
            self.config_entry.data.get(CONF_MONITOR_SERIAL, ""),
        )
        if isinstance(current, (list, tuple)):
            current = ", ".join(str(s) for s in current if s)

        current_port = self.config_entry.options.get(
            CONF_RELAY_PORT,
            self.config_entry.data.get(CONF_RELAY_PORT, 0),
        )
        try:
            current_port_int = int(current_port or 0)
        except (TypeError, ValueError):
            current_port_int = 0

        current_bind = (
            str(
                self.config_entry.options.get(
                    CONF_RELAY_BIND,
                    self.config_entry.data.get(
                        CONF_RELAY_BIND, DEFAULT_RELAY_BIND
                    ),
                )
                or DEFAULT_RELAY_BIND
            ).strip()
            or DEFAULT_RELAY_BIND
        )

        current_aggressive = bool(
            self.config_entry.options.get(
                CONF_AGGRESSIVE_MPEGTS,
                self.config_entry.data.get(CONF_AGGRESSIVE_MPEGTS, False),
            )
        )

        current_codec = str(
            self.config_entry.options.get(
                CONF_VIDEO_CODEC,
                self.config_entry.data.get(CONF_VIDEO_CODEC, VIDEO_CODEC_AUTO),
            )
            or VIDEO_CODEC_AUTO
        ).lower()
        if current_codec not in VIDEO_CODECS:
            current_codec = VIDEO_CODEC_AUTO

        current_source = str(
            self.config_entry.options.get(
                CONF_STREAM_SOURCE,
                self.config_entry.data.get(CONF_STREAM_SOURCE, STREAM_SOURCE_CLOUD),
            )
            or STREAM_SOURCE_CLOUD
        ).lower()
        if current_source not in STREAM_SOURCES:
            current_source = STREAM_SOURCE_CLOUD

        current_mode = str(
            self.config_entry.options.get(
                CONF_STREAM_MODE,
                self.config_entry.data.get(CONF_STREAM_MODE, STREAM_MODE_AUTO),
            )
            or STREAM_MODE_AUTO
        ).lower()
        if current_mode not in STREAM_MODES:
            current_mode = STREAM_MODE_AUTO

        current_quality = str(
            self.config_entry.options.get(
                CONF_STREAM_QUALITY,
                self.config_entry.data.get(
                    CONF_STREAM_QUALITY, STREAM_QUALITY_MAIN
                ),
            )
            or STREAM_QUALITY_MAIN
        ).lower()
        if current_quality not in STREAM_QUALITIES:
            current_quality = STREAM_QUALITY_MAIN

        current_enc_key = str(
            self.config_entry.options.get(
                CONF_ENCRYPTION_KEY,
                self.config_entry.data.get(CONF_ENCRYPTION_KEY, ""),
            )
            or ""
        )
        current_verify_code = str(
            self.config_entry.options.get(
                CONF_VERIFICATION_CODE,
                self.config_entry.data.get(CONF_VERIFICATION_CODE, ""),
            )
            or ""
        )
        current_dumps = bool(
            self.config_entry.options.get(
                CONF_DIAGNOSTIC_DUMPS,
                self.config_entry.data.get(CONF_DIAGNOSTIC_DUMPS, False),
            )
        )

        video = vol.Schema(
            {
                vol.Optional(
                    CONF_STREAM_SOURCE, default=current_source
                ): _radio(STREAM_SOURCES, CONF_STREAM_SOURCE),
                vol.Optional(
                    CONF_VERIFICATION_CODE, default=current_verify_code
                ): str,
                vol.Optional(
                    CONF_ENCRYPTION_KEY, default=current_enc_key
                ): str,
                vol.Optional(
                    CONF_STREAM_QUALITY, default=current_quality
                ): _radio(STREAM_QUALITIES, CONF_STREAM_QUALITY),
                vol.Optional(
                    CONF_STREAM_MODE, default=current_mode
                ): _radio(STREAM_MODES, CONF_STREAM_MODE),
                vol.Optional(
                    CONF_VIDEO_CODEC, default=current_codec
                ): _radio(VIDEO_CODECS, CONF_VIDEO_CODEC),
            }
        )
        advanced = vol.Schema(
            {
                vol.Optional(
                    CONF_RELAY_PORT, default=current_port_int
                ): vol.All(vol.Coerce(int), vol.Range(min=0, max=65535)),
                vol.Optional(CONF_RELAY_BIND, default=current_bind): str,
                vol.Optional(
                    CONF_AGGRESSIVE_MPEGTS, default=current_aggressive
                ): bool,
                vol.Optional(
                    CONF_DIAGNOSTIC_DUMPS, default=current_dumps
                ): bool,
            }
        )
        current_owner_user = str(
            self.config_entry.options.get(CONF_OWNER_USERNAME) or ""
        )
        current_owner_pass = str(
            self.config_entry.options.get(CONF_OWNER_PASSWORD) or ""
        )
        monitor_owner = vol.Schema(
            {
                vol.Optional(
                    CONF_OWNER_USERNAME, default=current_owner_user
                ): str,
                vol.Optional(
                    CONF_OWNER_PASSWORD, default=current_owner_pass
                ): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                ),
            }
        )
        fields: dict[Any, Any] = {
            vol.Optional(CONF_MONITOR_SERIAL, default=current or ""): str,
        }
        # The owner account only serves the monitor's settings, so the
        # section shows up once a monitor serial has been saved.
        if str(current or "").strip():
            fields[vol.Required(SECTION_MONITOR_OWNER)] = section(
                monitor_owner, {"collapsed": not current_owner_user}
            )
        fields[vol.Required(SECTION_VIDEO)] = section(
            video, {"collapsed": False}
        )
        fields[vol.Required(SECTION_ADVANCED)] = section(
            advanced, {"collapsed": True}
        )
        schema = vol.Schema(fields)
        return self.async_show_form(
            step_id="init", data_schema=schema, errors=errors
        )


def _check_owner_login(username: str, password: str, region: str) -> dict[str, str]:
    """Log in once with the monitor owner's account; return form errors."""
    api = Hp7Api(username, password, region)
    try:
        api.login()
    except EzvizAuthVerificationCode:
        return {"base": "owner_mfa"}
    except Exception as exc:  # noqa: BLE001
        _LOGGER.debug("EZVIZ HP7: monitor owner login failed: %s", exc)
        return {"base": "owner_auth"}
    finally:
        try:
            api.close()
        except Exception:  # noqa: BLE001
            pass
    return {}
