"""EZVIZ HP7 integration for Home Assistant."""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.config_entries import ConfigEntry
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store

from .const import (
    CONF_CHANNEL99_SESSION,
    DOMAIN,
    PLATFORMS,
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
    STREAM_SOURCE_LOCAL_SDK,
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
from .api import Hp7Api, is_auth_required
from .channel99 import Channel99CodeRequired, login_session
from .coordinator import Hp7Coordinator
from .push import Hp7PushListener, channel99_store
from .device_info import DEFAULT_MODEL, detect_model

_LOGGER = logging.getLogger(__name__)

# Started without the EZVIZ cloud: how often the login is tried again.
CLOUD_RETRY_INTERVAL = timedelta(minutes=5)
CLOUD_OFFLINE_ISSUE = "cloud_offline_"
# Only the live cameras run without the cloud.
OFFLINE_PLATFORMS = ["camera"]


def _local_store(hass: HomeAssistant, entry: ConfigEntry) -> Store:
    """What the port-8000 live video needs without the cloud: LAN IP, camera
    key and model, kept in ``.storage`` like the EZVIZ login itself."""
    return Store(hass, 1, f"{DOMAIN}.local.{entry.entry_id}")


def _token_store(hass: HomeAssistant, entry: ConfigEntry) -> Store:
    """The last session token EZVIZ handed out (ids rotate on each refresh)."""
    return Store(hass, 1, f"{DOMAIN}.token.{entry.entry_id}")


async def _async_load_token(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any] | None:
    """The persisted token, else the one captured when the entry was made.

    The token in the entry goes stale: EZVIZ rotates the session and refresh
    ids on every refresh, so after a restart the old refresh id is refused
    and a full login follows, which on accounts with 2FA sends a new code at
    every start (and, after a few, EZVIZ throttles the account: code 1041).
    """
    saved = await _token_store(hass, entry).async_load()
    if isinstance(saved, dict) and isinstance(saved.get("token"), dict):
        return saved["token"]
    return entry.data.get("token")


async def _async_forget_password(
    hass: HomeAssistant, entry: ConfigEntry, api: Hp7Api, password: str
) -> None:
    """Entries made before: set channel 99 up with the password, drop it.

    Runs before the update listener is added, so it doesn't reload the entry.
    """
    data = {k: v for k, v in entry.data.items() if k != "password"}
    if not data.get(CONF_CHANNEL99_SESSION):
        host = (api.current_token or {}).get("api_url") or api._url
        try:
            data[CONF_CHANNEL99_SESSION] = await hass.async_add_executor_job(
                login_session, entry.data["username"], password, host
            )
            # Keys from the old password logins don't go with this session.
            await channel99_store(hass, entry.entry_id).async_remove()
        except Channel99CodeRequired:
            # The re-authentication flow takes that code.
            entry.async_start_reauth(hass)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("EZVIZ channel-99 login failed: %s", exc)
    hass.config_entries.async_update_entry(entry, data=data)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up EZVIZ HP7 from a config entry.
    
    Args:
        hass: Home Assistant instance.
        entry: Config entry with credentials and device info.
        
    Returns:
        True if setup was successful, False otherwise.
        
    Raises:
        ConfigEntryNotReady: If API is not reachable.
    """
    username: str = entry.data["username"]
    # Only entries made before the password stopped being stored have one:
    # used once below to set channel 99 up, then removed.
    password: str | None = entry.data.get("password") or None
    region: str = entry.data["region"]
    serial: str = entry.data["serial"]
    token: dict[str, Any] | None = await _async_load_token(hass, entry)
    monitor_serial_raw = entry.options.get(
        CONF_MONITOR_SERIAL, entry.data.get(CONF_MONITOR_SERIAL)
    )
    # Accept legacy single-string OR comma-separated list (HP7 bifamigliare =
    # 1 camera + 2 monitors in two separate apartments).
    monitor_serials: list[str] = []
    if isinstance(monitor_serial_raw, str):
        for chunk in monitor_serial_raw.split(","):
            chunk = chunk.strip()
            if chunk:
                monitor_serials.append(chunk)
    elif isinstance(monitor_serial_raw, (list, tuple)):
        for chunk in monitor_serial_raw:
            if isinstance(chunk, str) and chunk.strip():
                monitor_serials.append(chunk.strip())
    monitor_serial = monitor_serials or None
    # Live-relay fixed TCP port (0 = pick a free one at start). Lets external
    # consumers (go2rtc, mediamtx, Frigate) keep a stable URL across HA
    # restarts.
    try:
        relay_port = int(
            entry.options.get(
                CONF_RELAY_PORT, entry.data.get(CONF_RELAY_PORT, 0)
            )
            or 0
        )
    except (TypeError, ValueError):
        relay_port = 0
    if relay_port < 0 or relay_port > 65535:
        relay_port = 0
    relay_bind = str(
        entry.options.get(
            CONF_RELAY_BIND, entry.data.get(CONF_RELAY_BIND, DEFAULT_RELAY_BIND)
        )
        or DEFAULT_RELAY_BIND
    ).strip()
    aggressive_mpegts = bool(
        entry.options.get(
            CONF_AGGRESSIVE_MPEGTS,
            entry.data.get(CONF_AGGRESSIVE_MPEGTS, False),
        )
    )
    video_codec = str(
        entry.options.get(
            CONF_VIDEO_CODEC,
            entry.data.get(CONF_VIDEO_CODEC, VIDEO_CODEC_AUTO),
        )
        or VIDEO_CODEC_AUTO
    ).lower()
    if video_codec not in VIDEO_CODECS:
        video_codec = VIDEO_CODEC_AUTO
    stream_source = str(
        entry.options.get(
            CONF_STREAM_SOURCE,
            entry.data.get(CONF_STREAM_SOURCE, STREAM_SOURCE_CLOUD),
        )
        or STREAM_SOURCE_CLOUD
    ).lower()
    if stream_source not in STREAM_SOURCES:
        stream_source = STREAM_SOURCE_CLOUD
    stream_mode = str(
        entry.options.get(
            CONF_STREAM_MODE,
            entry.data.get(CONF_STREAM_MODE, STREAM_MODE_AUTO),
        )
        or STREAM_MODE_AUTO
    ).lower()
    if stream_mode not in STREAM_MODES:
        stream_mode = STREAM_MODE_AUTO
    stream_quality = str(
        entry.options.get(
            CONF_STREAM_QUALITY,
            entry.data.get(CONF_STREAM_QUALITY, STREAM_QUALITY_MAIN),
        )
        or STREAM_QUALITY_MAIN
    ).lower()
    if stream_quality not in STREAM_QUALITIES:
        stream_quality = STREAM_QUALITY_MAIN
    encryption_key = str(
        entry.options.get(
            CONF_ENCRYPTION_KEY, entry.data.get(CONF_ENCRYPTION_KEY, "")
        )
        or ""
    ).strip()
    verification_code = str(
        entry.options.get(
            CONF_VERIFICATION_CODE, entry.data.get(CONF_VERIFICATION_CODE, "")
        )
        or ""
    ).strip()
    diagnostic_dumps = bool(
        entry.options.get(
            CONF_DIAGNOSTIC_DUMPS,
            entry.data.get(CONF_DIAGNOSTIC_DUMPS, False),
        )
    )

    if not token and not password:
        raise ConfigEntryAuthFailed("EZVIZ session token missing")

    store = _local_store(hass, entry)
    try:
        api = Hp7Api(username, password, region, token=token)
        await hass.async_add_executor_job(api.login)
        await hass.async_add_executor_job(api.detect_capabilities, serial)
    except Exception as exc:
        if is_auth_required(exc):
            # Retrying would ask EZVIZ for a new code at every attempt until
            # it throttles the account (1041): ask the user instead.
            raise ConfigEntryAuthFailed(f"EZVIZ login needed: {exc}") from exc
        stored = await store.async_load() or {}
        if (
            stream_source == STREAM_SOURCE_LOCAL_SDK
            and verification_code
            and stored.get("ip")
        ):
            return await _async_setup_offline(
                hass, entry, store, stored, exc,
                Hp7Api(username, password, region, token=token),
                {
                    "serial": serial,
                    "monitor_serial": monitor_serial,
                    "relay_port": relay_port,
                    "relay_bind": relay_bind,
                    "aggressive_mpegts": aggressive_mpegts,
                    "video_codec": video_codec,
                    "stream_source": stream_source,
                    "stream_mode": stream_mode,
                    "stream_quality": stream_quality,
                    "diagnostic_dumps": diagnostic_dumps,
                    "encryption_key": encryption_key,
                    "verification_code": verification_code,
                },
            )
        # Deliberately not logged at ERROR: raising ConfigEntryNotReady is
        # how a *retryable* setup failure is reported, and Home Assistant
        # already logs it once and then retries with backoff. Logging it
        # ourselves as well produced an alarming ERROR on every attempt for
        # what is usually a transient DNS or cloud hiccup, which made the
        # integration look broken when the real fault was elsewhere (#49:
        # HA core's own resolver was timing out).
        _LOGGER.debug("EZVIZ HP7 setup deferred: %s", exc)
        raise ConfigEntryNotReady(f"Cannot connect to EZVIZ HP7: {exc}") from exc

    if password:
        await _async_forget_password(hass, entry, api, password)

    # Monitor owner account (optional): a shared account gets 403 on the
    # monitor's ChimeMusic, so route those reads/writes through the owner.
    owner_user = str(entry.options.get(CONF_OWNER_USERNAME) or "").strip()
    owner_pass = str(entry.options.get(CONF_OWNER_PASSWORD) or "")
    if owner_user and owner_pass and monitor_serial:
        owner_api = Hp7Api(owner_user, owner_pass, region)
        try:
            await hass.async_add_executor_job(owner_api.login)
        except Exception as exc:  # noqa: BLE001
            # Not fatal: the rest of the entry works on its own account; the
            # monitor switches just stay unknown as without this option.
            _LOGGER.warning(
                "EZVIZ HP7: monitor owner account login failed, monitor "
                "settings stay unavailable: %s",
                exc,
            )
        else:
            api.set_owner_account(owner_api, monitor_serial)

    # Detect device model (HP7 / CP7 / ...) from the cloud so DeviceInfo
    # shows the right label. Falls back to DEFAULT_MODEL on any error.
    try:
        model = await hass.async_add_executor_job(detect_model, api, serial)
    except Exception as exc:  # noqa: BLE001
        _LOGGER.debug("Model detection failed (%s): %s", serial, exc)
        model = DEFAULT_MODEL

    coordinator = Hp7Coordinator(
        hass, api, serial, monitor_serial, config_entry=entry
    )
    try:
        await coordinator.async_config_entry_first_refresh()
    except ConfigEntryAuthFailed:
        raise
    except Exception as exc:
        _LOGGER.debug("EZVIZ HP7 first refresh deferred: %s", exc)
        raise ConfigEntryNotReady(f"Failed to fetch EZVIZ HP7 data: {exc}") from exc

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        "api": api,
        "serial": serial,
        "monitor_serial": monitor_serial,
        "model": model,
        "relay_port": relay_port,
        "relay_bind": relay_bind,
        "aggressive_mpegts": aggressive_mpegts,
        "video_codec": video_codec,
        "stream_source": stream_source,
        "stream_mode": stream_mode,
        "stream_quality": stream_quality,
        "diagnostic_dumps": diagnostic_dumps,
        "encryption_key": encryption_key,
        "verification_code": verification_code,
        "coordinator": coordinator,
    }

    # Cloud push -> immediate refresh, so rings/unlocks don't wait for the poll.
    push = Hp7PushListener(hass, api, coordinator)
    hass.data[DOMAIN][entry.entry_id]["push"] = push
    entry.async_create_background_task(hass, push.async_start(), "ezviz_hp7_push")

    _async_register_services(hass)
    from .unlock_log import async_setup_unlock_log

    await async_setup_unlock_log(hass)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))

    token_store = _token_store(hass, entry)

    async def _save_token(*_: Any) -> None:
        """Persist the live token when a refresh rotated its ids."""
        current = api.current_token
        if not isinstance(current, dict) or not current.get("rf_session_id"):
            return
        stored = await token_store.async_load()
        if not isinstance(stored, dict) or stored.get("token") != current:
            await token_store.async_save({"token": dict(current)})
            _LOGGER.debug("EZVIZ HP7: persisted the rotated session token")

    await _save_token()
    entry.async_on_unload(
        async_track_time_interval(hass, _save_token, timedelta(minutes=5))
    )
    entry.async_on_unload(lambda: hass.async_create_task(_save_token()))

    # The cloud answers: forget an earlier "started without the cloud"
    # notice, and remember what a start without it would need.
    ir.async_delete_issue(hass, DOMAIN, f"{CLOUD_OFFLINE_ISSUE}{entry.entry_id}")
    if stream_source == STREAM_SOURCE_LOCAL_SDK:
        entry.async_create_background_task(
            hass,
            _async_remember_local(hass, store, api, serial, model, resolve_ip=True),
            "ezviz_hp7_remember_local",
        )
    
    return True


async def _async_remember_local(
    hass: HomeAssistant,
    store: Store,
    api: Hp7Api,
    serial: str,
    model: str,
    resolve_ip: bool = False,
) -> None:
    """Store the LAN IP, camera key and model when they changed."""
    try:
        if resolve_ip:
            await hass.async_add_executor_job(api.get_local_ip, serial)
        local = api.remembered_local(serial)
        if not local.get("ip"):
            return
        old = await store.async_load() or {}
        new = {**old, **local, "model": model}
        if new != old:
            await store.async_save(new)
            _LOGGER.debug("EZVIZ HP7: stored the local stream data for %s", serial)
    except Exception as exc:  # noqa: BLE001
        _LOGGER.debug("EZVIZ HP7: could not store the local stream data: %s", exc)


async def _async_setup_offline(
    hass: HomeAssistant,
    entry: ConfigEntry,
    store: Store,
    stored: dict[str, Any],
    error: Exception,
    api: Hp7Api,
    settings: dict[str, Any],
) -> bool:
    """Start with only the live cameras when EZVIZ cannot be reached.

    The port-8000 stream needs the LAN IP and the verification code, both
    known without the cloud once the entry has run with it. Everything else
    (events, unlocking, settings) needs the cloud: the login is tried again
    every few minutes and the entry reloads when it works.
    """
    serial = settings["serial"]
    model = str(stored.get("model") or DEFAULT_MODEL)
    api.offline = True
    api.seed_local(serial, stored.get("ip"), stored.get("camera_key"))
    _LOGGER.warning(
        "EZVIZ cannot be reached (%s). Starting %s with the local live video "
        "only; events, unlocking and settings come back when EZVIZ answers",
        error, serial,
    )
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        **settings,
        "api": api,
        "model": model,
        "coordinator": None,
        "offline": True,
        "platforms": OFFLINE_PLATFORMS,
    }
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"{CLOUD_OFFLINE_ISSUE}{entry.entry_id}",
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="cloud_offline",
        translation_placeholders={"title": entry.title},
    )
    _async_register_services(hass)
    await hass.config_entries.async_forward_entry_setups(entry, OFFLINE_PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))

    retrying = False

    async def _retry_cloud(_now: Any) -> None:
        nonlocal retrying
        if retrying:
            return
        retrying = True
        try:
            probe = Hp7Api(
                entry.data["username"], entry.data.get("password") or None,
                entry.data["region"], token=await _async_load_token(hass, entry),
            )
            await hass.async_add_executor_job(probe.login)
            await hass.async_add_executor_job(probe.close)
        except Exception as exc:  # noqa: BLE001
            if not is_auth_required(exc):
                _LOGGER.debug("EZVIZ still not reachable: %s", exc)
                return
            # EZVIZ answers but wants a login: the reload asks the user.
        finally:
            retrying = False
        _LOGGER.info("EZVIZ answers again; reloading %s", serial)
        hass.config_entries.async_schedule_reload(entry.entry_id)

    entry.async_on_unload(
        async_track_time_interval(hass, _retry_cloud, CLOUD_RETRY_INTERVAL)
    )
    return True


def _async_register_services(hass: HomeAssistant) -> None:
    """Register the integration's services (idempotent).

    services.yaml and the README have advertised unlock_door / unlock_gate
    since early releases, but nothing ever registered them, so calling them
    from an automation failed. Registered here, together with the encryption
    toggle needed when the EZVIZ app hides it (#47).
    """
    if hass.services.has_service(DOMAIN, "unlock_door"):
        return

    def _first_api() -> Hp7Api | None:
        for data in hass.data.get(DOMAIN, {}).values():
            api = data.get("api")
            if api is not None:
                return api
        return None

    def _resolve(call_serial: str | None) -> tuple[Any, str] | None:
        for data in hass.data.get(DOMAIN, {}).values():
            serial = data.get("serial")
            if call_serial in (None, "", serial):
                return data.get("api"), serial
        api = _first_api()
        return (api, call_serial) if api and call_serial else None

    async def _unlock(call, gate: bool) -> None:
        target = _resolve(call.data.get("serial"))
        if target is None:
            _LOGGER.error("EZVIZ HP7: no configured device for this service call")
            return
        api, serial = target
        fn = api.unlock_gate if gate else api.unlock_door
        await hass.async_add_executor_job(fn, serial)

    async def _handle_unlock_gate(call) -> None:
        await _unlock(call, gate=True)

    async def _handle_unlock_door(call) -> None:
        await _unlock(call, gate=False)

    async def _handle_set_encryption(call) -> None:
        target = _resolve(call.data.get("serial"))
        if target is None:
            _LOGGER.error("EZVIZ HP7: no configured device for this service call")
            return
        api, serial = target
        await hass.async_add_executor_job(
            api.set_video_encryption,
            serial,
            bool(call.data.get("enable", False)),
            str(call.data.get("verification_code", "")),
        )

    async def _handle_fetch_key(call) -> None:
        """Fetch the camera encryption key and store it in the entry options.

        Call once with no code to make EZVIZ send the one-time password,
        then again with it (#47).
        """
        code = str(call.data.get("code", "")).strip()
        for entry_id, data in hass.data.get(DOMAIN, {}).items():
            api = data.get("api")
            serial = data.get("serial")
            if api is None or not serial:
                continue
            try:
                key = await hass.async_add_executor_job(
                    api.fetch_camera_key_with_code, serial, code
                )
            except Exception as exc:  # noqa: BLE001
                _LOGGER.error(
                    "EZVIZ HP7: key fetch failed for %s: %s. If EZVIZ just "
                    "sent you a one-time password, call this action again "
                    "with code: \"<that code>\".", serial, exc,
                )
                continue
            if not key:
                _LOGGER.warning(
                    "EZVIZ HP7: no key returned for %s — check your mail/SMS "
                    "for a one-time password and call this action again with "
                    "it in the 'code' field.", serial,
                )
                continue
            entry = hass.config_entries.async_get_entry(entry_id)
            if entry is not None:
                hass.config_entries.async_update_entry(
                    entry,
                    options={**entry.options, CONF_ENCRYPTION_KEY: key},
                )
                _LOGGER.warning(
                    "EZVIZ HP7: stored the camera encryption key for %s — "
                    "the entry will reload and decrypt the stream.", serial,
                )

    hass.services.async_register(
        DOMAIN, "fetch_encryption_key", _handle_fetch_key
    )
    hass.services.async_register(DOMAIN, "unlock_gate", _handle_unlock_gate)
    hass.services.async_register(DOMAIN, "unlock_door", _handle_unlock_door)
    hass.services.async_register(
        DOMAIN, "set_video_encryption", _handle_set_encryption
    )


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry.
    
    Args:
        hass: Home Assistant instance.
        entry: Config entry to unload.
        
    Returns:
        True if unload was successful.
    """
    # Stop the per-entry live stream relay (if any) before tearing down platforms.
    try:
        from .live_camera import async_unload_live_entities

        await async_unload_live_entities(hass, entry)
    except Exception as exc:  # noqa: BLE001
        _LOGGER.debug("Live camera teardown ignored: %s", exc)

    entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id) or {}
    platforms = entry_data.get("platforms", PLATFORMS)
    # The camera key is often fetched only when the stream first opens, after
    # setup has stored what it knew: store it now for a start without cloud.
    if (
        not entry_data.get("offline")
        and entry_data.get("stream_source") == STREAM_SOURCE_LOCAL_SDK
        and entry_data.get("api") is not None
    ):
        await _async_remember_local(
            hass, _local_store(hass, entry), entry_data["api"],
            entry_data["serial"], str(entry_data.get("model") or DEFAULT_MODEL),
        )

    unload_ok = await hass.config_entries.async_unload_platforms(entry, platforms)

    if unload_ok:
        data = hass.data.get(DOMAIN, {}).pop(entry.entry_id, {})
        push: Hp7PushListener | None = data.get("push")
        if push:
            await push.async_stop()
        api: Hp7Api | None = data.get("api")
        if api:
            # api.close() does a synchronous HTTP logout (requests.delete);
            # calling it directly here runs it on the event loop and HA flags
            # a blocking call, aborting the unload and leaving every entity
            # `unavailable` until a full restart (#36, hehsni — happens on
            # every codec/option change since that reloads the entry).
            await hass.async_add_executor_job(api.close)
        _LOGGER.debug("EZVIZ HP7 integration unloaded for entry %s", entry.entry_id)
    
    return unload_ok


async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload a config entry (e.g. after an options change).

    Delegates to ``hass.config_entries.async_reload`` (which drives the
    LOADED -> UNLOAD -> SETUP_IN_PROGRESS state machine, so
    ``async_config_entry_first_refresh`` is legal) — but **schedules** it
    instead of awaiting inline. Awaiting async_reload directly from the
    update listener deadlocks during bootstrap: the listener can fire
    while setup still holds the entry lock, and since our setup does slow
    cloud calls (login / euauth), HA's startup waits on it and times out
    ("Setup timed out for bootstrap waiting on async_reload_entry").
    Scheduling lets the listener return immediately; the reload runs once
    the lock is free.
    """
    hass.async_create_task(
        hass.config_entries.async_reload(entry.entry_id),
        f"ezviz_hp7 reload {entry.entry_id}",
    )


async def async_remove_config_entry_device(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    device_entry: dr.DeviceEntry,
) -> bool:
    """Allow users to delete orphan / phantom devices from the UI.

    Without this hook HA only shows 'Disable' on devices that still have
    a config_entry link, which traps phantom monitor entries left over
    from the pre-0.10.5 auto-suggested serial (#33). We allow the delete
    for any device whose identifier doesn't match the main camera serial
    in this entry, and also for the camera itself if the user wants a
    full reset.
    """
    return True
