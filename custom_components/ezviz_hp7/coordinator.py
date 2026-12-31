"""Data update coordinator for EZVIZ HP7."""
from __future__ import annotations

import asyncio
from contextvars import copy_context
import inspect
import logging
import time
from datetime import timedelta
from typing import Any, TYPE_CHECKING

from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)

from . import delivery
from .const import DOMAIN, EVENT_INTERVAL_SEC, SETTINGS_INTERVAL_SEC

# alarmType of a door-lock unlock record in the EZVIZ alarm list.
ALARM_TYPE_UNLOCK_LOCK = 10242
# Lock (10242) and gate (10243) openings, both kept in the unlock log.
UNLOCK_LOG_TYPES = (10242, 10243)
UNLOCK_LOG_MAX_AGE = 1800.0
# Repairs notice id prefix for a monitor whose settings (ChimeMusic) fail.
MONITOR_SETTINGS_ISSUE = "monitor_settings_"


# Categories whose customerType is an enrolment name, not a method name.
BIOMETRIC_CATEGORIES = ("unlock_face", "unlock_palm", "unlock_qr")

# Opt-in naming convention (README): an enrolment name that starts with one
# of these prefixes ("[F] Oscar") names its method. EZVIZ reports face and
# palm unlocks only by the enrolment name, so this is the way to tell them
# apart when a person is enrolled by face and palm under the same name.
# "[Q]" (QR code) is untested: no QR unlock record has been seen yet.
METHOD_PREFIXES = {
    "[F]": "unlock_face",
    "[P]": "unlock_palm",
    "[Q]": "unlock_qr",
}

# customerType of the non-biometric unlock methods seen on HP7 / HP7 Pro.
UNLOCK_CATEGORY_BY_CUSTOMER = {
    "Card": "unlock_rfid",
    "EZVIZ app": "unlock_app",
    "Passcode": "unlock_code",
}


def split_method_prefix(name: str) -> tuple[str | None, str]:
    """(category, name without the prefix) for "[F] Oscar"; (None, name) otherwise."""
    for prefix, category in METHOD_PREFIXES.items():
        if name.startswith(prefix):
            rest = name[len(prefix):].strip()
            if rest:
                return category, rest
    return None, name


def unlock_category_from_name(
    who: str | None, biometric_names: dict[str, list[str]] | None
) -> str | None:
    """Unlock category ("unlock_face", "unlock_palm", ...) from a customerType.

    The HP7 Pro puts the enrolment name in ``customerType`` for face and palm
    unlocks ("Oscar unlock the lock"); no field of the alarm record, message
    list or push says "face" or "palm". In order:
      1. a "[F]" / "[P]" name prefix (METHOD_PREFIXES) names the method;
      2. a name in exactly one of the device's FaceInfo/VeinInfo lists
         (a name in both lists gives no category: it cannot be told);
      3. card, app and code unlocks carry a fixed ``customerType``
         ("Card", "EZVIZ app", "Passcode").
    """
    if not isinstance(who, str) or not who:
        return None
    category, _ = split_method_prefix(who)
    if category:
        return category
    if biometric_names:
        hits = [cat for cat, names in biometric_names.items() if who in names]
        if len(hits) == 1:
            return hits[0]
    return UNLOCK_CATEGORY_BY_CUSTOMER.get(who)


def unlock_category_from_detail(
    detail: dict[str, Any] | None, biometric_names: dict[str, list[str]] | None
) -> str | None:
    """Unlock category of a lock-unlock alarm record (see unlock_category_from_name)."""
    if not isinstance(detail, dict) or detail.get("alarmType") != ALARM_TYPE_UNLOCK_LOCK:
        return None
    return unlock_category_from_name(detail.get("customerType"), biometric_names)


def unlock_user(who: str | None, category: str | None) -> str | None:
    """Who unlocked: the enrolment name for face/palm/QR, less a method prefix.

    Other methods name the method, not a person, so they give None.
    """
    if not who or category not in BIOMETRIC_CATEGORIES:
        return None
    return split_method_prefix(who)[1]


if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from .api import Hp7Api

_LOGGER = logging.getLogger(__name__)


class _PollingCoordinator(DataUpdateCoordinator):
    """Two independent HA timers and error streaks, one authenticated session."""

    lane: str
    interval: int

    def __init__(
        self,
        hass: HomeAssistant,
        api: Hp7Api,
        serial: str,
        monitor_serial: str | None = None,
        config_entry: ConfigEntry | None = None,
        *,
        events: Hp7Coordinator | None = None,
    ) -> None:
        """Initialize coordinator.

        Args:
            hass: Home Assistant instance.
            api: EZVIZ HP7 API instance.
            serial: Camera serial number.
            monitor_serial: Optional indoor monitor serial.
            config_entry: HA config entry. Required by recent HA versions
                (2024.12+) to use async_config_entry_first_refresh; older
                releases accept it as a no-op kwarg too.
        """
        # Newer HA (2024.10+) requires DataUpdateCoordinator subclasses to
        # carry their owning ConfigEntry before async_config_entry_first_refresh
        # can be used. The kwarg name is `config_entry` — pass it through when
        # the base class actually declares it, fall back to plain init on
        # older builds.
        kwargs: dict[str, Any] = {
            "name": f"EZVIZ HP7 {self.lane}",
            "update_interval": timedelta(seconds=self.interval),
        }
        params = inspect.signature(DataUpdateCoordinator.__init__).parameters
        if "config_entry" in params and config_entry is not None:
            kwargs["config_entry"] = config_entry
        super().__init__(hass, _LOGGER, **kwargs)

        # Some HA builds accept the kwarg but don't set the attribute, or
        # reload paths arrive here without a current_entry context: assign
        # explicitly so async_config_entry_first_refresh's check passes.
        if config_entry is not None and getattr(self, "config_entry", None) is None:
            try:
                self.config_entry = config_entry  # type: ignore[assignment]
            except AttributeError:
                pass

        self.api = api
        self.serial = serial
        self.monitor_serial = monitor_serial
        self._fail_streak = 0
        self._events = events if events is not None else self
        self.delivery = events.delivery if events is not None else delivery.Timeline(hass, serial)
        self._cloud_lock = events._cloud_lock if events is not None else asyncio.Lock()

    async def _cloud(self, function, *args):
        # Serialize individual requests on the shared requests.Session. Do not
        # hold the lock over a whole cycle or block the HA event loop.
        waiting = time.monotonic()
        async with self._cloud_lock:
            cycle = delivery.CYCLE.get()
            if cycle is not None:
                cycle["session_wait_ms"] = round(
                    cycle.get("session_wait_ms", 0) + delivery.elapsed(waiting), 3
                )
            return await self.hass.async_add_executor_job(copy_context().run, function, *args)

    async def _async_refresh(self, *args, **kwargs):
        """Use Core's actual scheduled flag. Never infer origin from a timeout."""
        cause = delivery.CAUSE.get()
        if kwargs.get("scheduled"):
            origin = {"source": "poll"}
        elif cause and cause[0] is asyncio.current_task():
            origin = cause[1]
        elif kwargs.get("raise_on_entry_error"):
            origin = {"source": "setup"}
        else:
            origin = {"source": "requested"}
        start = time.monotonic()
        cycle = dict(origin, lane=self.lane, interval_s=self.interval,
                     lan_viewers=self._events.has_lan_viewers(),
                     start=delivery.stamp(), health=self.delivery.health())
        token = delivery.CYCLE.set(cycle)
        try:
            await super()._async_refresh(*args, **kwargs)
            cycle["ha_success"] = self.last_update_success
        finally:
            delivery.CYCLE.reset(token)
            self.delivery.emit("refresh", **cycle, elapsed_ms=delivery.elapsed(start))

    async def _async_update_data(self) -> dict[str, Any]:
        delivery.mark(status_start=delivery.stamp())
        try:
            data = await self._fetch()
            failure = None if data else "empty status from cloud"
        except Exception as exc:  # noqa: BLE001
            failure = type(exc).__name__
            delivery.mark(status_error=failure)
        delivery.mark(status_end=delivery.stamp(), status_ok=failure is None)

        if failure is not None:
            self._fail_streak += 1
            # Keep serving the previous cycle's values while the outage is
            # short and we actually have something to serve.
            if self._fail_streak <= 4 and self.data:
                _LOGGER.warning(
                    "EZVIZ %s fetch failed (%d in a row), keeping last "
                    "known values: %s",
                    self.lane, self._fail_streak,
                    failure,
                )
                return self.data
            # Right past the grace window, try re-authenticating once: an
            # expired session would otherwise fail every poll until restart,
            # which matches "unknown for hours" reports (#36). Do it a single
            # time so we don't hammer login (and trip rate-limits) during a
            # genuine cloud outage.
            if self._fail_streak == 5 and time.monotonic() >= self._events._relogin_after:
                _LOGGER.warning(
                    "EZVIZ cloud failing for %d cycles — forcing re-login",
                    self._fail_streak,
                )
                self._events._relogin_after = time.monotonic() + SETTINGS_INTERVAL_SEC
                await self._cloud(self.api.force_relogin)
            # Sustained outage (or no prior data): mark entities unavailable.
            raise UpdateFailed(f"EZVIZ cloud fetch failed: {failure}")

        # Success — clear the streak and continue with fresh data.
        self._fail_streak = 0

        return await self._complete(data)


class Hp7SettingsCoordinator(_PollingCoordinator):
    """Device state, settings and enrolments. Never reads the event inbox."""

    lane = "settings"
    interval = SETTINGS_INTERVAL_SEC

    def __init__(self, events: Hp7Coordinator, config_entry: ConfigEntry | None):
        super().__init__(events.hass, events.api, events.serial, events.monitor_serial,
                         config_entry, events=events)
        self.keys: list[dict[str, Any]] | None = None
        self.biometric_names: dict[str, list[str]] | None = None

    async def _fetch(self):
        try:
            return await self._cloud(self.api.get_status, self.serial, self.monitor_serial)
        finally:
            self._sync_monitor_issues()

    async def _complete(self, data):
        # Do not query KeyMgr on a switch/volume write or on a push.
        cycle = delivery.CYCLE.get() or {}
        if cycle.get("source") in {"setup", "poll"} or self.data is None:
            keys = await self._cloud(self.api.get_key_list, self.serial)
            if keys is not None:
                self.keys = keys
            names = await self._cloud(self.api.get_biometric_key_names, self.serial)
            if names is not None:
                self.biometric_names = names
        return data

    def _sync_monitor_issues(self) -> None:
        """Raise / clear a Repairs notice per monitor whose settings fail."""
        from homeassistant.helpers import issue_registry as ir

        monitors = self.monitor_serial
        if isinstance(monitors, str):
            monitors = [monitors]
        for ms in monitors or []:
            issue_id = f"{MONITOR_SETTINGS_ISSUE}{ms}"
            problem = self.api.chime_problem(ms)
            if problem is None:
                ir.async_delete_issue(self.hass, DOMAIN, issue_id)
                continue
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=f"monitor_settings_{problem['kind']}",
                translation_placeholders={
                    "serial": ms,
                    "minutes": str(problem.get("minutes", "")),
                    "error": str(problem.get("error") or "")[:200],
                },
            )


class Hp7Coordinator(_PollingCoordinator):
    """Alarm inbox, snapshots and unlocks. Pushes target only this coordinator."""

    lane = "events"
    interval = EVENT_INTERVAL_SEC

    def __init__(self, hass, api, serial, monitor_serial=None, config_entry=None):
        super().__init__(hass, api, serial, monitor_serial, config_entry)
        self._relogin_after = 0.0
        self.settings = Hp7SettingsCoordinator(self, config_entry)
        self._last_alarm_time: str | None = None
        self._last_alarm_detail: dict[str, Any] | None = None
        # Unlock log (message list): rows, the newest unlock alarm it has
        # seen, and when it was read (monotonic).
        self._unlock_log: list[dict[str, Any]] | None = None
        self._unlock_log_marker: Any = None
        self._unlock_log_read: float = 0.0
        # Log reads still owed after a call or unlock push (one per refresh
        # the push schedules: the message list fills in a few seconds late).
        self._unlock_log_reads_due = 0
        self._last_unlock: dict[str, Any] | None = None
        # Retain LAN activity as a diagnostic only, never as a timer input.
        self.live_relay: Any = None
        self.live_relay_sub: Any = None

    def has_lan_viewers(self) -> bool:
        return any(
            relay is not None
            and getattr(relay, "_active_lan", False)
            and getattr(relay, "_active_clients", 0)
            - getattr(relay, "_snapshot_clients", 0) > 0
            for relay in (self.live_relay, self.live_relay_sub)
        )

    async def _fetch(self):
        timezone = (self.settings.data or {}).get("cam_timezone")
        return await self._cloud(self.api.get_event_status, self.serial, timezone)

    async def _complete(self, data):
        alarm_time = data.get("last_alarm_time")
        delivery.mark(last_alarm=delivery.local_time(alarm_time),
                      changed=bool(alarm_time and alarm_time != self._last_alarm_time))
        if alarm_time and alarm_time != self._last_alarm_time:
            delivery.mark(details_start=delivery.stamp())
            recent = await self._cloud(
                self.api.get_recent_alarms, self.serial
            )
            delivery.mark(details_end=delivery.stamp(), details_ok=recent is not None,
                          details=[{"id": delivery.fingerprint(a.get("alarmId")),
                                    "local": delivery.local_time(a.get("alarmStartTimeStr")),
                                    "type": delivery.code(a.get("alarmType"))}
                                   for a in (recent or [])[:5]])
            if recent:
                self._last_alarm_detail = recent[0]
                # Newest lock-unlock record, which a detection alarm right
                # after it would otherwise hide from the sensors.
                self._last_unlock = next(
                    (
                        a for a in recent
                        if a.get("alarmType") == ALARM_TYPE_UNLOCK_LOCK
                    ),
                    self._last_unlock,
                )
            self._last_alarm_time = alarm_time
            if recent:
                newest_unlock = next(
                    (
                        a.get("alarmStartTime") for a in recent
                        if a.get("alarmType") in UNLOCK_LOG_TYPES
                    ),
                    None,
                )
                if newest_unlock is not None and newest_unlock != self._unlock_log_marker:
                    self._unlock_log_marker = newest_unlock
                    self._unlock_log_read = 0.0  # read the log again now
        if self._last_alarm_detail is not None:
            data["latest_alarm_detail"] = self._last_alarm_detail

        if self.settings.keys is not None:
            data["keys"] = self.settings.keys

        # Use cached enrolment names for the unlock log.
        await self._async_refresh_unlock_log()
        if self._unlock_log is not None:
            data["unlock_log"] = self._unlock_log
        if self._last_unlock is not None:
            category = unlock_category_from_detail(
                self._last_unlock, self.settings.biometric_names
            )
            data["unlock"] = {
                "time": self._last_unlock.get("alarmStartTime"),
                "category": category,
                # Face/palm records name the enrolment ("Oscar",
                # "[F] Oscar"); other methods name the method.
                "user": unlock_user(
                    self._last_unlock.get("customerType"), category
                ),
                # customerType exactly as EZVIZ sent it.
                "name": self._last_unlock.get("customerType"),
                # Palm records leave the template unfilled:
                # "{object} unlock the lock".
                "message": str(self._last_unlock.get("alarmMessage") or "").replace(
                    "{object}", str(self._last_unlock.get("customerType") or "")
                ),
                "record": self._last_unlock,
            }

        return data

    def unlock_log_event_pushed(self, reads: int) -> None:
        """A call or unlock was pushed: read the log on the next ``reads`` refreshes."""
        self._unlock_log_reads_due = max(self._unlock_log_reads_due, reads)

    async def _async_refresh_unlock_log(self) -> None:
        """Read the unlock log at start, after a new unlock or pushed call,
        and twice an hour.

        A gate opening (10243), an unlock hidden between two polls or a call
        without channel-99 push is caught by the half-hourly read at the
        latest.
        """
        if self._unlock_log_reads_due > 0:
            self._unlock_log_reads_due -= 1
        elif (
            self._unlock_log is not None
            and self._unlock_log_read
            and time.monotonic() - self._unlock_log_read < UNLOCK_LOG_MAX_AGE
        ):
            return
        self._unlock_log_read = time.monotonic()
        names = self.settings.biometric_names

        def _categorize(who: str) -> str | None:
            return unlock_category_from_detail(
                {"alarmType": ALARM_TYPE_UNLOCK_LOCK, "customerType": who}, names
            )

        delivery.mark(history_start=delivery.stamp())
        log = await self._cloud(
            self.api.fetch_unlock_log, self.serial, _categorize
        )
        delivery.mark(history_end=delivery.stamp(), history_ok=log is not None,
                      history=[{"id": delivery.fingerprint(item.get("id")),
                                "local": delivery.local_time(item.get("time_str"))}
                               for item in (log or [])[:3]])
        if log is not None:
            self._unlock_log = log
