"""EZVIZ HP7 API client."""
from __future__ import annotations

import calendar
import hashlib
import json
import logging
import time
from typing import Any

import requests
from homeassistant.util import dt as dt_util
from requests.exceptions import RequestException

from .pylocalapi.client import EzvizClient
from .pylocalapi.exceptions import EzvizAuthVerificationCode
from .pylocalapi.camera import EzvizCamera
from .pylocalapi.cas import EzvizCAS
from .pylocalapi import talk
from .pylocalapi.cloud_stream import get_vtdu_token_v2

_LOGGER = logging.getLogger(__name__)

DEFAULT_DOOR_LOCK_NO = 2
DEFAULT_GATE_LOCK_NO = 1
# How long a fetched ChimeMusic blob stays valid. Must be > the coordinator
# poll interval so consecutive ticks reuse it (#44).
CHIME_CACHE_TTL = 60.0
# After this many failed ChimeMusic reads in a row, stop asking every poll
# and back off: CHIME_RETRY_BACKOFF, doubling on each further failure up to
# CHIME_RETRY_BACKOFF_MAX. It never gives up.
CHIME_FAIL_LIMIT = 3
CHIME_RETRY_BACKOFF = 120.0
CHIME_RETRY_BACKOFF_MAX = 1800.0
# Failing this long without one good read -> a Repairs notice.
CHIME_ISSUE_AFTER = 3600.0
# On a failed read, keep showing the last good ChimeMusic for up to this long
# rather than flipping the entities to unknown on a single cloud hiccup.
CHIME_STALE_MAX = 900.0
# Spacing between token re-login attempts once the client has lost its token,
# so a sustained cloud outage doesn't turn into a login on every 15 s poll —
# the rate-limit risk the coordinator's single-shot force_relogin avoids.
TOKEN_RELOGIN_BACKOFF = 300.0
# A hang-up press with no doorbell call in the cloud ring log for this long
# logs a warning. The monitor stops ringing on its own after 20 s.
RING_RECENT_SECONDS = 60

REGION_URLS: dict[str, str] = {
    "eu": "apiieu.ezvizlife.com",
    "us": "apiisa.ezvizlife.com",
    "cn": "apiicn.ezvizlife.com",
    "as": "apiias.ezvizlife.com",
    "sa": "apiisa.ezvizlife.com",
    "ru": "apirus.ezvizru.com",
}


def _local_wall_epoch() -> float:
    """Now in the clock the ring log's ``time`` field uses.

    That field is the device's local wall time counted as if it were UTC
    (09:57 CET comes back as 09:57 UTC), so compare it with Home Assistant's
    local time read the same way. Assumes HA and the doorbell share a zone.
    """
    now = dt_util.now()
    return calendar.timegm(now.timetuple()) + now.microsecond / 1e6


class Hp7Api:
    """EZVIZ HP7 API client for cloud and local operations."""

    def __init__(
        self,
        username: str,
        password: str | None = None,
        region: str = "eu",
        token: dict[str, Any] | None = None,
    ) -> None:
        """Initialize EZVIZ HP7 API client.

        Args:
            username: EZVIZ account username.
            password: EZVIZ account password.
            region: API region (eu, us, cn, as, sa, ru).
            token: Optional cached authentication token.
        """
        self._username = username
        self._password = password
        self._region = region
        self._token = token
        self._client: EzvizClient | None = None
        # Monotonic deadline gating the tokenless re-login in ensure_client.
        self._token_relogin_after: float = 0.0
        # Set by force_relogin when only a new login (password) can help.
        self.auth_required = False
        self._url = REGION_URLS.get(region, REGION_URLS["eu"])
        self.supports_door = True
        self.supports_gate = True
        # LAN AES control-key cache: bare_serial -> (key_bytes, monotonic_ts).
        # The key is fetched from EZVIZ CAS (after a p2p-register that
        # authorises this client) and is stable until the doorbell is
        # re-paired, so we cache it for the session.
        self._lan_aes_cache: dict[str, tuple[bytes, float]] = {}
        # bare_serial -> last good LAN IP (survives cloud 504s, see
        # get_local_ip).
        self._lan_ip_cache: dict[str, str] = {}
        # serial -> (ChimeMusic dict, monotonic_ts). Short-TTL cache so the
        # five chime getters in one coordinator tick share one HTTP fetch.
        self._chime_config_cache: dict[str, tuple[dict[str, Any], float]] = {}
        # serial -> consecutive ChimeMusic failures (cache as dead after N
        # even when the error message is empty).
        self._chime_fail_counts: dict[str, int] = {}
        # serial -> monotonic time before which ChimeMusic isn't re-read
        # (set after CHIME_FAIL_LIMIT failures in a row).
        self._chime_retry_after: dict[str, float] = {}
        # serial -> (monotonic time of the first failure of the current
        # streak, last error text). Cleared by a good read.
        self._chime_failing: dict[str, tuple[float, str]] = {}
        # Serials for which EZVIZ told us "device does not exist". We
        # cache them in-memory for the session so we stop hammering the
        # ChimeMusic endpoint on every 30s coordinator tick (#33 — old
        # auto-suggested phantom monitor serials still sit in entry
        # options for users upgrading from <=0.10.4).
        self._chime_dead_serials: set[str] = set()
        # Serials whose FEATURE_INFO / SWITCH maps have already been logged.
        # These blobs are multiple KB; logging them once per session is a
        # diagnostic, logging them every poll is a flood.
        # bare_serial -> camera encryption key, used to decrypt the video
        # payloads when Image/Video Encryption is enabled (#47).
        self._cam_key_cache: dict[str, str] = {}
        # Bare serials for which the cloud answered 20002 (rights elevation
        # required) to a key request. EZVIZ e-mails a 4-digit code when that
        # happens (subject "[Device Encryption] Security Code", valid 30
        # minutes), so this is what tells the rest of the integration that a
        # code is in the user's inbox right now (#47).
        self.key_needs_otp: set[str] = set()
        self._feature_logged: set[str] = set()
        self._switch_logged: set[str] = set()
        # serial -> (local index, resource, KeypadLinkageParam) of the keypad.
        self._keypad: dict[str, tuple[str, str, dict[str, Any]]] = {}
        # Set when the entry started without the EZVIZ cloud: the LAN IP and
        # camera key come only from what was stored on disk, and nothing
        # tries to log in on the way (each attempt would stall a stream
        # start until the cloud request times out).
        self.offline = False
        # Optional second client logged in with the EZVIZ account that OWNS
        # the indoor monitor(s). A shared account sees the monitor in its
        # device list, but the cloud refuses it the monitor's settings
        # (ChimeMusic read/write -> HTTP 403 "current user has no access to
        # resource"), so the monitor's ChimeMusic (ring on/off, volume,
        # ringtones) goes through this client for the serials listed.
        self._owner: Hp7Api | None = None
        self._owner_serials: set[str] = set()

    def set_owner_account(self, owner: "Hp7Api | None", serials: Any) -> None:
        """Route the given monitor serials' ChimeMusic through ``owner``."""
        self._owner = owner
        self._owner_serials = {
            s.strip() for s in (serials or []) if isinstance(s, str) and s.strip()
        }
        # Serials marked unreachable through the shared account get a new try.
        for s in self._owner_serials:
            self._chime_dead_serials.discard(s)
            self._chime_fail_counts.pop(s, None)
            self._chime_retry_after.pop(s, None)
            self._chime_failing.pop(s, None)
            self._chime_config_cache.pop(s, None)

    def _chime_api(self, serial: str) -> "Hp7Api":
        """The client whose account may read/write ``serial``'s ChimeMusic."""
        if self._owner is not None and serial in self._owner_serials:
            return self._owner
        return self

    def seed_local(self, serial: str, ip: str | None, camera_key: str | None) -> None:
        """Preload the LAN IP and camera key remembered from an earlier run."""
        bare = self._bare_serial(serial)
        if ip:
            self._lan_ip_cache[bare] = str(ip)
        if camera_key:
            self._cam_key_cache[bare] = str(camera_key)

    def remembered_local(self, serial: str) -> dict[str, str]:
        """What the port-8000 stream needs without the cloud, as known now."""
        bare = self._bare_serial(serial)
        out: dict[str, str] = {}
        if self._lan_ip_cache.get(bare):
            out["ip"] = self._lan_ip_cache[bare]
        if self._cam_key_cache.get(bare):
            out["camera_key"] = self._cam_key_cache[bare]
        return out


    @property
    def current_token(self) -> dict[str, Any] | None:
        """The live token, including the ids rotated by session refreshes.

        ``token`` is the one captured at login; pylocalapi rotates
        ``session_id``/``rf_session_id`` on every refresh, so persisting
        ``token`` would keep a refresh id EZVIZ no longer accepts.
        """
        client = self._client
        live = getattr(client, "_token", None) if client is not None else None
        return live if isinstance(live, dict) else self._token

    @property
    def token(self) -> dict[str, Any] | None:
        """Get the current authentication token.

        Returns:
            Authentication token dict or None if not authenticated.
        """
        return self._token

    def ensure_client(self) -> None:
        """Ensure EzvizClient is initialized.

        Creates the client if it doesn't exist and handles token authentication.

        Raises:
            RuntimeError: If client initialization fails.
        """
        if self._client and self._token:
            return

        if self._client:
            # Client without a token: force_relogin() cleared _token, then the
            # login inside this method raised *after* _client was assigned, and
            # the old `if self._client: return` made that permanent — unlock and
            # snapshots dead (silently: _try_unlock logs nothing) until a restart,
            # while polling kept working off the client's own session. Retry just
            # the login, spaced out, and keep the client on failure so polling is
            # unaffected (#59).
            if time.monotonic() < self._token_relogin_after:
                return
            self._token_relogin_after = time.monotonic() + TOKEN_RELOGIN_BACKOFF
            try:
                self._login_and_store_token()
            except Exception as exc:  # noqa: BLE001
                _LOGGER.warning("EZVIZ HP7: token re-login failed: %s", exc)
            return

        try:
            self._client = EzvizClient(
                account=self._username,
                password=self._password,
                url=self._url,
                token=self._token,
            )

            if not self._token:
                self._login_and_store_token()
        except EzvizAuthVerificationCode:
            # Let the config flow catch this and show the SMS step.
            self._client = None
            raise
        except Exception as exc:
            _LOGGER.error("Failed to initialize EzvizClient: %s", exc)
            raise RuntimeError(f"Failed to initialize EZVIZ client: {exc}") from exc

    def _login_and_store_token(self, sms_code: int | None = None) -> None:
        """Authenticate with EZVIZ server and store token.

        Raises:
            ValueError: If login fails.
            EzvizAuthVerificationCode: If the account requires SMS-based 2FA
                (the cloud has already pushed the code).
        """
        if not self._client:
            raise RuntimeError("Client not initialized")

        try:
            self._token = self._client.login(sms_code=sms_code)
            _LOGGER.debug("EZVIZ HP7 authentication successful")
        except (ValueError, KeyError) as exc:
            _LOGGER.error("EZVIZ HP7 authentication failed: %s", exc)
            raise ValueError(f"Authentication failed: {exc}") from exc

    def force_relogin(self) -> bool:
        """Drop the client and re-authenticate from stored credentials.

        ``ensure_client`` short-circuits when a client already exists and
        never re-logins, so an expired session/token would otherwise keep
        failing every poll until HA restarts. The coordinator calls this once
        after a sustained cloud-failure streak to self-heal a dead token.
        Returns True if re-login succeeded.

        Without a stored password the live token is kept and the new client
        renews it; if EZVIZ refuses, the coordinator asks to re-authenticate.
        """
        live = self.current_token
        self._client = None
        self._token = None if self._password else live
        self.auth_required = False
        try:
            self.ensure_client()
            if not self._password and self._client is not None:
                self._token = self._client.login()  # refresh the live token
            return self._client is not None
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("EZVIZ HP7: forced re-login failed: %s", exc)
            self.auth_required = is_auth_required(exc)
            return False

    def start_channel99(
        self,
        session: dict[str, Any] | None,
        state: dict[str, Any],
        save_state: Any,
        on_message: Any,
    ) -> Any:
        """Start the channel-99 long link (calls + alarms) and return it.

        Runs on the Android-profile session made by the config flow
        (``channel99.login_session``), so the main session is untouched.
        Raises ``Channel99Error`` (or a network error) when it can't.
        Blocking; run in an executor.
        """
        from .channel99 import Channel99Push

        host = (self._token or {}).get("api_url") or self._url
        push = Channel99Push(
            self._username, host, session, state, save_state, on_message
        )
        try:
            push.start()
        except Exception:
            push.stop()
            raise
        return push

    def start_push(self, on_message: Any) -> Any:
        """Connect to the EZVIZ push (MQTT) service and return the client.

        The session is refreshed first: REST calls survive a stale sessionId
        but the push start rejects it with 401. Blocking; run in an executor.
        """
        from .pylocalapi.constants import FEATURE_CODE
        from .pylocalapi.mqtt import MQTTClient

        self.ensure_client()
        if not self._client:
            raise RuntimeError("Client not initialized")
        self._token = self._client.login()
        token = self._client.export_token()
        # The push service delivers to only the latest client registered with
        # a given "mac": with the per-host default, a second entry on another
        # EZVIZ account (e.g. a shared one) silently took the first one's
        # pushes. Make it unique per account.
        mac = hashlib.md5(
            f"{FEATURE_CODE}:{token.get('username')}".encode()
        ).hexdigest()
        push = MQTTClient(
            token,
            self._client._session,
            on_message_callback=on_message,
            mac=mac,
        )
        # The broker drops the link at ~60 s without traffic, so ping more
        # often than the library's 60 s default (which reconnected every minute).
        push.connect(keepalive=30)
        return push

    def login(self, sms_code: int | None = None) -> bool:
        """Authenticate with EZVIZ server.

        Args:
            sms_code: Optional 2FA code (requested via config_flow after the
                cloud answers with code 6002).

        Returns:
            True if authentication was successful.

        Raises:
            RuntimeError: If authentication fails.
            EzvizAuthVerificationCode: If MFA is required.
        """
        if sms_code is not None:
            # Re-entering with the SMS code: build a fresh client and force
            # login through the code-aware path.
            from .pylocalapi.client import EzvizClient

            # Start from a clean token: a stale refresh id would make
            # pylocalapi refresh first, get 403 and log in again *without*
            # the code, i.e. ask for yet another code.
            self._client = EzvizClient(
                account=self._username,
                password=self._password,
                url=self._url,
                token=None,
            )
            self._login_and_store_token(sms_code=sms_code)
            return True
        self.ensure_client()
        return True

    def detect_capabilities(self, serial: str) -> None:
        """Detect device capabilities from EZVIZ API.

        Args:
            serial: Device serial number.
        """
        self.ensure_client()
        try:
            if self._client:
                self._client.get_device_infos(serial)
                _LOGGER.debug("EZVIZ HP7 device %s capabilities detected", serial)
        except (KeyError, AttributeError, ValueError) as exc:
            _LOGGER.debug("Failed to detect capabilities for %s: %s", serial, exc)

        # Set default capabilities
        self.supports_door = True
        self.supports_gate = True

    def list_devices(self) -> dict[str, dict[str, Any]]:
        """List all paired EZVIZ devices.

        Returns:
            Dictionary mapping device serial to device info.
        """
        self.ensure_client()
        if not self._client:
            return {}

        try:
            devices = self._client.get_device_infos()
        except (KeyError, AttributeError, ValueError) as exc:
            _LOGGER.warning("Failed to list devices: %s", exc)
            return {}

        result: dict[str, dict[str, Any]] = {}
        for serial, data in devices.items():
            device_info = data.get("deviceInfos", {})
            name = device_info.get("name") or device_info.get("deviceName") or "Device"
            result[serial] = {"device_name": name}
        return result

    def close(self) -> None:
        """Close API connection and cleanup resources."""
        if self._owner is not None:
            self._owner.close()
            self._owner = None
        if self._client:
            try:
                self._client.logout()
            except Exception as exc:
                _LOGGER.debug("Error during logout: %s", exc)
            finally:
                self._client = None

    # ── LAN (CPD7) streaming credentials ────────────────────────────────
    #
    # The local stream path needs two things from the cloud:
    #   1. A p2p-register POST that authorises this client to open the
    #      doorbell's LAN streaming ports. Without it, CAS get-encryption
    #      returns Result=1052170 (no Session). This was THE blocker that
    #      made the local path look impossible.
    #   2. The 16-byte AES-128 control key from CAS get-encryption, keyed
    #      on the BARE serial (the part before the dash).
    # Credit: the p2p-register requirement and the CPD7 LAN protocol were
    # discovered by albrzmr (https://github.com/albrzmr/ezviz_hp7).

    LAN_AES_KEY_TTL = 3600.0

    @staticmethod
    def _bare_serial(serial: str) -> str:
        return serial.split("-", 1)[0]

    def get_related_device(self, serial: str) -> str:
        """Return the camera-module sub-serial for the InviteStream.

        HP7 composite serials are ``MAIN-CAM``; the camera module is the
        part after the dash. Falls back to the main serial otherwise (the
        doorbell sometimes accepts that).
        """
        if "-" in serial:
            return serial.split("-", 1)[1]
        return serial

    def _p2p_register(self) -> None:
        """Authorise this client to open the doorbell's LAN streaming ports.

        Best-effort POST mirroring what the official app sends right before
        a live-view session. No raise on failure.
        """
        self.ensure_client()
        if not self._client:
            return
        session_id = None
        try:
            session_id = self._client.export_token().get("session_id")
        except Exception:  # noqa: BLE001
            session_id = None
        if not session_id:
            return
        url = f"https://{self._url}/v3/p2pbusiness/configurations/p2p"
        headers = {
            "appId": "ys7",
            "clientType": "1",
            "netType": "WIFI",
            "User-Agent": "EZVIZ/CloudClient",
        }
        try:
            resp = requests.post(
                url, headers=headers, data={"sessionId": session_id}, timeout=8.0
            )
            _LOGGER.debug("EZVIZ HP7: p2p register -> %d", resp.status_code)
        except RequestException as exc:
            _LOGGER.debug("EZVIZ HP7: p2p register failed (best-effort): %s", exc)

    def fetch_lan_aes_key(self, serial: str, force: bool = False) -> bytes:
        """Return the 16-byte AES-128 LAN control key for the device.

        Runs the p2p-register, then queries CAS get-encryption on the bare
        serial. Cached per session. Raises RuntimeError if unavailable.
        """
        bare = self._bare_serial(serial)
        if not force:
            cached = self._lan_aes_cache.get(bare)
            if cached and (time.monotonic() - cached[1]) < self.LAN_AES_KEY_TTL:
                return cached[0]

        self.ensure_client()
        if not self._client:
            raise RuntimeError("EZVIZ client not initialised for LAN key fetch")

        self._p2p_register()
        cas = EzvizCAS(self._client.export_token())
        try:
            info = cas.cas_get_encryption(bare)
            session = (info or {}).get("Response", {}).get("Session", {})
            key_str = str(session.get("@Key") or "")
            if len(key_str) != 16:
                # DirectConnect fallback: some devices (e.g. the HP7/HPD7
                # doorbell) only mint a Session when the request carries a
                # <Url> element. Result=1052173 = no-Session on the plain
                # request. Retry with the device's streaming ticket as <Url>.
                info = cas.cas_get_encryption(
                    bare, url=self._direct_connect_url(bare)
                )
                session = (info or {}).get("Response", {}).get("Session", {})
                key_str = str(session.get("@Key") or "")
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"CAS get-encryption failed: {exc}") from exc

        if len(key_str) != 16:
            result = str((info or {}).get("Response", {}).get("Result"))
            # 1052175 (and friends): CAS accepts the request but refuses to
            # mint a LAN key. Most common cause on CP5/CP7 is Image/Video
            # Encryption being ON — the local stream isn't supported in that
            # mode (PLAY succeeds but no plaintext bytes arrive). Surface a
            # human hint instead of a bare CAS code. Credit @albrzmr.
            hint = ""
            if result in ("1052175", "1052170"):
                hint = (
                    " — if this is a CP5/CP7, turn OFF Image/Video Encryption "
                    "in the EZVIZ app (device Settings); the LAN stream needs "
                    "it disabled"
                )
            raise RuntimeError(
                f"invalid LAN AES key from CAS (Result={result}, "
                f"key={key_str!r}){hint}"
            )
        key_bytes = key_str.encode("ascii")
        self._lan_aes_cache[bare] = (key_bytes, time.monotonic())
        return key_bytes

    def _direct_connect_url(self, bare: str) -> str:
        """Streaming-ticket URL for the CAS DirectConnect ``<Url>`` element.

        Falls back to an empty string, which still triggers the Session on
        devices that need the element (CAS does not validate its content).
        """
        try:
            resp = self._client._request_json(  # noqa: SLF001
                "GET", f"/v3/streaming/ticket/{bare}/1"
            )
            return str((resp or {}).get("ticket") or "")
        except Exception:  # noqa: BLE001
            return ""

    def invalidate_lan_aes_key(self, serial: str | None = None) -> None:
        """Drop cached LAN AES key(s); call when decrypt fails (re-pair)."""
        if serial is None:
            self._lan_aes_cache.clear()
        else:
            self._lan_aes_cache.pop(self._bare_serial(serial), None)

    def get_local_ip(self, serial: str) -> str | None:
        """Resolve the doorbell's LAN IP from its CONNECTION metadata.

        Cached per session: the LAN stream path must keep working even when
        the EZVIZ cloud is slow / returns 504 (get_device_infos -> pagelist
        can time out). Once we've resolved the IP once, reuse it so the LAN
        source doesn't depend on the cloud being healthy on every open.
        """
        bare = self._bare_serial(serial)
        if self.offline:
            return self._lan_ip_cache.get(bare)
        try:
            self.ensure_client()
            if not self._client:
                raise RuntimeError("client unavailable")
            from .pylocalapi.local_stream import _local_sdk_endpoint_from_client

            endpoint = _local_sdk_endpoint_from_client(self._client, serial)
            host = getattr(endpoint, "host", None)
            if host:
                self._lan_ip_cache[bare] = str(host)
                return str(host)
            raise RuntimeError("no host in CONNECTION metadata")
        except Exception as exc:  # noqa: BLE001
            cached = self._lan_ip_cache.get(bare)
            if cached:
                _LOGGER.debug(
                    "EZVIZ HP7: local IP resolve failed for %s (%s) — using "
                    "cached %s",
                    serial, exc, cached,
                )
                return cached
            _LOGGER.debug("EZVIZ HP7: local IP resolve failed for %s: %s", serial, exc)
            return None

    def _unlock_session_ready(self, serial: str) -> bool:
        """Return True if a remote unlock can be sent, logging why not if it can't.

        Checked once per press: unlock_door/unlock_gate each try two lock
        numbers, and a missing session would otherwise be logged twice.
        Without this log a dead session showed up only as the button's
        generic "Unlock ... failed", which hid #59/#63 for days.
        """
        try:
            self.ensure_client()
        except RuntimeError as exc:
            _LOGGER.warning(
                "Remote unlock skipped (serial=%s): no EZVIZ cloud client: %s",
                serial, exc,
            )
            return False
        if not self._token or not self._client:
            _LOGGER.warning(
                "Remote unlock skipped (serial=%s): no EZVIZ cloud token, the "
                "last login failed (see earlier log lines). Reload the "
                "integration if this persists",
                serial,
            )
            return False
        return True

    def _try_unlock(self, serial: str, lock_no: int) -> bool:
        """Attempt to unlock a specific lock.

        Args:
            serial: Device serial number.
            lock_no: Lock number to unlock.

        Returns:
            True if unlock was successful.
        """
        try:
            self.ensure_client()
        except RuntimeError:
            # The coordinator's force_relogin can drop the client between the
            # session check and this call; ensure_client already logged why.
            return False
        if not self._token or not self._client:
            _LOGGER.debug(
                "Remote unlock skipped (serial=%s, lock_no=%s): session lost "
                "mid-press", serial, lock_no,
            )
            return False

        user_id = self._token.get("username") or self._username
        try:
            self._client.remote_unlock(serial, user_id, lock_no)
            _LOGGER.info("Remote unlock OK (serial=%s, lock_no=%s)", serial, lock_no)
            return True
        except (KeyError, AttributeError, ValueError, Exception) as exc:
            _LOGGER.warning(
                "Remote unlock failed (serial=%s, lock_no=%s): %s", serial, lock_no, exc
            )
            return False

    def unlock_door(self, serial: str) -> bool:
        """Unlock the door lock.

        Args:
            serial: Device serial number.

        Returns:
            True if unlock was successful.
        """
        if not self._unlock_session_ready(serial):
            return False
        return self._try_unlock(serial, DEFAULT_DOOR_LOCK_NO) or self._try_unlock(
            serial, DEFAULT_GATE_LOCK_NO
        )

    def unlock_gate(self, serial: str) -> bool:
        """Unlock the gate lock.

        Args:
            serial: Device serial number.

        Returns:
            True if unlock was successful.
        """
        if not self._unlock_session_ready(serial):
            return False
        return self._try_unlock(serial, DEFAULT_GATE_LOCK_NO) or self._try_unlock(
            serial, DEFAULT_DOOR_LOCK_NO
        )

    def hang_up_call(self, serial: str) -> bool:
        """Hang up a ringing doorbell call, as answering in the app does.

        Opens a cloud talk session and closes it once the doorbell has joined
        (see ``pylocalapi.talk``); the indoor monitor and the phones stop
        ringing. Works whether or not a call is ringing, so it acts at once;
        a press with no recent call only logs a warning.

        Returns:
            True if the doorbell joined the talk session.
        """
        try:
            self.ensure_client()
            client = self._client
            tts = client._api_get_pagelist(page_filter="TTS", json_key="TTS")[serial]
            host = tts.get("externalIp") or tts["domain"]
            token = get_vtdu_token_v2(client)["tokens"][0]
            talk.hang_up(host, int(tts["port"]), serial, token)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("EZVIZ HP7: hang up failed (serial=%s): %s", serial, exc)
            return False
        if not self._call_ringing_recently(serial):
            _LOGGER.warning(
                "EZVIZ HP7: hang up pressed but no doorbell call in the last %ss "
                "(serial=%s); nothing to hang up",
                RING_RECENT_SECONDS,
                serial,
            )
            return True
        _LOGGER.info("EZVIZ HP7: call hung up (serial=%s)", serial)
        return True

    def _call_ringing_recently(self, serial: str) -> bool:
        """Whether the cloud ring log has a call from the last minute.

        The ring message shows up a few seconds after the ring, so this is
        checked after hanging up, never before. Unknown counts as ringing.
        """
        try:
            payload = self._client._request_json(
                "GET",
                "/v3/unifiedmsg/list",
                params={"serials": serial, "stype": "2701", "limit": 1, "date": "", "endTime": ""},
            )
            ring_ms = int(((payload.get("message") or [{}])[0]).get("time") or 0)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("EZVIZ HP7: ring log lookup failed: %s", exc)
            return True
        return _local_wall_epoch() - ring_ms / 1000 < RING_RECENT_SECONDS

    # Range of the ChimeMusic ``volume`` field. The app's slider goes to 100
    # and the HP7 Pro door station refuses 101. On the Pro door station this
    # is the same setting as CustomVoice_Volume, so it also sets how loud the
    # unlock beep is (the old 0-7 cap left it almost silent).
    VOLUME_MAX = 100

    _CHIME_DEFAULTS = {
        "doorbell": 10,
        "pir": 0,
        "volume": 7,
        "doorbell_enable": 1,
        "pir_enable": 0,
    }

    def _get_chime_config(self, serial: str) -> dict[str, Any] | None:
        """Fetch full ChimeMusic config dict, or None on error.

        Catches every exception type the pylocalapi raises (its custom
        HTTPError isn't a RequestException subclass — a 403 on a
        non-monitor serial used to escape and tank the whole coordinator
        update, see #33 Sergio CP5).
        """
        api = self._chime_api(serial)
        api.ensure_client()
        if not api._client:
            return None
        if serial in self._chime_dead_serials:
            return None
        # Short-TTL cache: get_status calls five chime getters (state,
        # volume, ringtone, pir_state, pir_ringtone) per serial, each of
        # which used to re-fetch the SAME ChimeMusic blob — ~10 identical
        # HTTP GETs per device + monitor every 15s poll, hammering the
        # EZVIZ cloud (log spam, 504 risk). Cache the blob briefly so the
        # five getters in one tick share a single fetch.
        # TTL must exceed the poll interval, otherwise every cycle re-fetches
        # (10 s vs a 15 s poll meant the cache never hit across ticks). The
        # ChimeMusic endpoint is proxied to the doorbell, and that traffic
        # competes with its LAN streaming task (#44), so we keep the blob for
        # a full minute. Writes invalidate the entry explicitly, and the
        # switches are optimistic (0.13.21), so the UI still reacts instantly.
        cached = self._chime_config_cache.get(serial)
        now = time.monotonic()
        if cached is not None and (now - cached[1]) < CHIME_CACHE_TTL:
            return cached[0]
        if now < self._chime_retry_after.get(serial, 0.0):
            return self._stale_chime(serial)
        try:
            result = api._client.get_dev_config(serial, 1, "ChimeMusic")
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug(
                "EZVIZ HP7: get_dev_config(ChimeMusic, %s) failed: %s",
                serial,
                exc,
            )
            # "Not found" / "no access" answers are cached for the whole
            # session so we don't re-issue the same losing request every
            # poll. Other failures (cloud hiccups, timeouts, and the
            # pylocalapi HTTPError that stringifies to '') only back off for
            # a while after CHIME_FAIL_LIMIT in a row: that still keeps a
            # phantom monitor serial (e.g. CP5's BE9259083, #33) from
            # spamming ~10 GETs every tick, but a real monitor recovers on
            # its own. The count used to never reset on success, so three
            # scattered hiccups over a night took a working monitor offline
            # until the next restart.
            text = (str(exc) or repr(exc)).lower()
            first = self._chime_failing.get(serial, (now, ""))[0]
            self._chime_failing[serial] = (first, str(exc) or repr(exc))
            if (
                "2000" in text
                or "not exist" in text
                or "不存在" in text
                or "403" in text
                or "forbidden" in text
            ):
                self._chime_dead_serials.add(serial)
                _LOGGER.info(
                    "EZVIZ HP7: caching %s as unreachable for chime config "
                    "(will skip until restart): %s",
                    serial,
                    exc,
                )
                return None
            fails = self._chime_fail_counts.get(serial, 0) + 1
            self._chime_fail_counts[serial] = fails
            if fails >= CHIME_FAIL_LIMIT:
                backoff = min(
                    CHIME_RETRY_BACKOFF * 2 ** (fails - CHIME_FAIL_LIMIT),
                    CHIME_RETRY_BACKOFF_MAX,
                )
                self._chime_retry_after[serial] = now + backoff
                _LOGGER.info(
                    "EZVIZ HP7: chime config for %s failed %d times in a row, "
                    "retrying in %d s: %s",
                    serial,
                    fails,
                    int(backoff),
                    exc,
                )
            return self._stale_chime(serial)
        value = result.get("valueInfo") or result.get("value")
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError as exc:
                _LOGGER.warning("EZVIZ HP7: ChimeMusic value parse failed: %s", exc)
                return None
        if isinstance(value, dict):
            self._chime_config_cache[serial] = (value, time.monotonic())
            self._chime_fail_counts.pop(serial, None)
            self._chime_retry_after.pop(serial, None)
            self._chime_failing.pop(serial, None)
            return value
        return None

    def chime_problem(self, serial: str) -> dict[str, Any] | None:
        """Why ``serial``'s ChimeMusic can't be read, if worth a notice.

        ``{"kind": "refused", "error": ...}`` when the cloud answered "not
        found" / "no access" (not retried until reload), ``{"kind":
        "failing", "minutes": ..., "error": ...}`` after CHIME_ISSUE_AFTER
        without one good read, else None.
        """
        failing = self._chime_failing.get(serial)
        if failing is None:
            return None
        first, error = failing
        if serial in self._chime_dead_serials:
            return {"kind": "refused", "error": error}
        elapsed = time.monotonic() - first
        if elapsed >= CHIME_ISSUE_AFTER:
            return {"kind": "failing", "minutes": int(elapsed // 60), "error": error}
        return None

    def _stale_chime(self, serial: str) -> dict[str, Any] | None:
        """Last good ChimeMusic if it is recent enough, else None."""
        cached = self._chime_config_cache.get(serial)
        if cached is not None and (time.monotonic() - cached[1]) < CHIME_STALE_MAX:
            return cached[0]
        return None

    def _set_chime_fields(self, serial: str, **fields: int) -> bool:
        """Patch one or more ChimeMusic fields, preserving the rest."""
        api = self._chime_api(serial)
        api.ensure_client()
        if not api._client:
            return False
        current = self._get_chime_config(serial) or {}
        config = {**self._CHIME_DEFAULTS, **current, **fields}
        value = json.dumps(config, separators=(",", ":"))
        url = (
            f"https://{api._url}/v3/devconfig/v1/keyValue"
            f"/{serial}/1/op"
        )
        params = {"key": "ChimeMusic", "value": value}
        try:
            resp = api._client._session.put(url, params=params, timeout=15)
            resp.raise_for_status()
            # Drop the cached blob so the next read reflects the new value.
            self._chime_config_cache.pop(serial, None)
            return True
        except (RequestException, ValueError) as exc:
            _LOGGER.error("EZVIZ HP7: _set_chime_fields failed: %s", exc)
            return False

    def _set_chime(self, serial: str, doorbell_enable: int) -> bool:
        """Legacy wrapper kept for backwards-compatible call sites."""
        return self._set_chime_fields(serial, doorbell_enable=doorbell_enable)

    def enable_chime(self, serial: str) -> bool:
        """Enable monitor chime sound (doorbell_enable=1)."""
        return self._set_chime_fields(serial, doorbell_enable=1)

    def disable_chime(self, serial: str) -> bool:
        """Disable monitor chime sound (doorbell_enable=0)."""
        return self._set_chime_fields(serial, doorbell_enable=0)

    # PIR sound notification (motion alert chime).

    def set_chime_pir_enable(self, serial: str, enable: bool) -> bool:
        return self._set_chime_fields(serial, pir_enable=int(bool(enable)))

    def get_chime_pir_state(self, serial: str) -> bool | None:
        cfg = self._get_chime_config(serial)
        if cfg is None:
            return None
        return cfg.get("pir_enable") in (1, "1", True)

    # Ringtone selection (0-N, exact range depends on firmware).

    def set_chime_ringtone(self, serial: str, ringtone: int) -> bool:
        return self._set_chime_fields(serial, doorbell=max(0, int(ringtone)))

    def get_chime_ringtone(self, serial: str) -> int | None:
        cfg = self._get_chime_config(serial)
        if cfg is None:
            return None
        try:
            return int(cfg.get("doorbell", 0))
        except (TypeError, ValueError):
            return None

    def set_chime_pir_ringtone(self, serial: str, ringtone: int) -> bool:
        return self._set_chime_fields(serial, pir=max(0, int(ringtone)))

    def get_chime_pir_ringtone(self, serial: str) -> int | None:
        cfg = self._get_chime_config(serial)
        if cfg is None:
            return None
        try:
            return int(cfg.get("pir", 0))
        except (TypeError, ValueError):
            return None

    def get_chime_state(self, serial: str) -> bool | None:
        """Return doorbell_enable state (True/False), or None on error."""
        config = self._get_chime_config(serial)
        if config is None:
            return None
        return config.get("doorbell_enable") in (1, "1", True)

    def get_chime_volume(self, serial: str) -> int | None:
        """Return chime volume (0-VOLUME_MAX), or None on error."""
        config = self._get_chime_config(serial)
        if config is None:
            return None
        try:
            return int(config.get("volume", 7))
        except (TypeError, ValueError):
            return None

    def set_chime_volume(self, serial: str, volume: int) -> bool:
        """Set ChimeMusic volume (0-VOLUME_MAX), preserving other fields."""
        api = self._chime_api(serial)
        api.ensure_client()
        if not api._client:
            return False
        volume = max(0, min(self.VOLUME_MAX, int(volume)))
        current = self._get_chime_config(serial) or {}
        config = {**self._CHIME_DEFAULTS, **current, "volume": volume}
        value = json.dumps(config, separators=(",", ":"))
        url = (
            f"https://{api._url}/v3/devconfig/v1/keyValue"
            f"/{serial}/1/op"
        )
        params = {"key": "ChimeMusic", "value": value}
        try:
            resp = api._client._session.put(url, params=params, timeout=15)
            resp.raise_for_status()
            self._chime_config_cache.pop(serial, None)
            return True
        except (RequestException, ValueError) as exc:
            _LOGGER.error("EZVIZ HP7: set_chime_volume failed: %s", exc)
            return False

    # ------------------------------------------------------------------
    # DND / Privacy / Defence — wrappers around pylocalapi calls
    # ------------------------------------------------------------------

    # SwitchType.PRIVACY (camera blackout) = 7.
    _PRIVACY_SWITCH_TYPE = 7
    # SwitchType.CHIME_INDICATOR_LIGHT (HP7 doorbell label/name LED) = 611.
    _LABEL_LIGHT_SWITCH_TYPE = 611
    # The light at the call button ("Doorbell indicator" in the EZVIZ app);
    # reported as switch type 3 by the HP7 Pro door station.
    _INDICATOR_LIGHT_SWITCH_TYPE = 3
    # "Doorbell Ring Sound" in the EZVIZ app (door station settings).
    _RING_SOUND_SWITCH_TYPE = 39
    # "Logo watermark" in the EZVIZ app: the EZVIZ logo drawn on the video.
    # The app hides this toggle on the HP7 door stations, but the door
    # station reports the switch and honours writes to it.
    _LOGO_WATERMARK_SWITCH_TYPE = 702
    # HP7 Pro keypad: FEATURE_INFO[<idx>][<resource>]["KeypadMgr"]
    # ["KeypadLinkageParam"] holds the backlight and the button sound
    # together ({"soundPromptParam": {"buttonSound": …},
    # "LEDPromptParam": {"backlightEnabled": …}}), seen on the HP7 Pro at
    # FEATURE_INFO["1"]["Video"].
    _KEYPAD_DOMAIN = "KeypadMgr"
    _KEYPAD_ACTION = "KeypadLinkageParam"

    @classmethod
    def _find_keypad(cls, info: dict[str, Any]) -> tuple[str, str, dict[str, Any]] | None:
        """(local index, resource, KeypadLinkageParam) of a door station with a keypad."""
        tree = info.get("FEATURE_INFO")
        if not isinstance(tree, dict):
            return None
        for index, resources in tree.items():
            if not isinstance(resources, dict):
                continue
            for resource, domains in resources.items():
                keypad = domains.get(cls._KEYPAD_DOMAIN) if isinstance(domains, dict) else None
                params = keypad.get(cls._KEYPAD_ACTION) if isinstance(keypad, dict) else None
                if isinstance(params, dict):
                    return str(index), str(resource), params
        return None

    @staticmethod
    def _has_code_lockout(info: dict[str, Any]) -> bool:
        """Whether FEATURE_INFO has DoorLockMgr.TryErrLock (wrong-code lock-out)."""
        stack: list[Any] = [info.get("FEATURE_INFO")]
        while stack:
            obj = stack.pop()
            if isinstance(obj, dict):
                manager = obj.get("DoorLockMgr")
                if isinstance(manager, dict) and "TryErrLock" in manager:
                    return True
                stack.extend(obj.values())
        return False

    def set_indicator_light(self, serial: str, enable: bool) -> bool:
        """Toggle the light at the call button (switch type 3)."""
        self.ensure_client()
        if not self._client:
            return False
        try:
            self._client.switch_status(
                serial, self._INDICATOR_LIGHT_SWITCH_TYPE, bool(enable)
            )
            return True
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("EZVIZ HP7: indicator light switch failed: %s", exc)
            return False

    def _set_switch_type(self, serial: str, switch_type: int, enable: bool) -> bool:
        """Write one SWITCH type through the cloud switch_status call."""
        self.ensure_client()
        if not self._client:
            return False
        try:
            self._client.switch_status(serial, switch_type, bool(enable))
            return True
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning(
                "EZVIZ HP7: switch type %s write failed: %s", switch_type, exc
            )
            return False

    def set_ring_sound(self, serial: str, enable: bool) -> bool:
        """Toggle the door station's "Doorbell Ring Sound" (switch type 39)."""
        return self._set_switch_type(serial, self._RING_SOUND_SWITCH_TYPE, enable)

    def set_logo_watermark(self, serial: str, enable: bool) -> bool:
        """Toggle the EZVIZ logo watermark on the video (switch type 702)."""
        return self._set_switch_type(
            serial, self._LOGO_WATERMARK_SWITCH_TYPE, enable
        )

    def set_keypad_backlight(self, serial: str, enable: bool) -> bool:
        """Toggle the HP7 Pro keypad backlight.

        The setting is written back whole (button sound included) with only
        the backlight changed, at the path the last status read found.
        """
        self.ensure_client()
        if not self._client:
            return False
        index, resource, current = self._keypad.get(serial) or ("1", "Video", {})
        params = json.loads(json.dumps(current)) if isinstance(current, dict) else {}
        led = params.get("LEDPromptParam")
        if not isinstance(led, dict):
            led = params["LEDPromptParam"] = {}
        led["backlightEnabled"] = bool(enable)
        try:
            resp = self._client.set_iot_feature(
                serial,
                resource_identifier=resource,
                local_index=index,
                domain_id=self._KEYPAD_DOMAIN,
                action_id=self._KEYPAD_ACTION,
                value={"value": params},
            )
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("EZVIZ HP7: keypad backlight write failed: %s", exc)
            return False
        _LOGGER.debug("EZVIZ HP7: keypad backlight enable=%s -> %s", enable, resp)
        self._keypad[serial] = (index, resource, params)
        return True

    def set_dnd(self, serial: str, enable: bool) -> bool:
        """Toggle Do-Not-Disturb on the device."""
        self.ensure_client()
        if not self._client:
            return False
        try:
            self._client.do_not_disturb(serial, enable=int(bool(enable)))
            return True
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("EZVIZ HP7: do_not_disturb failed: %s", exc)
            return False

    def set_privacy(self, serial: str, enable: bool) -> bool:
        """Toggle privacy (camera blackout) via switch_status."""
        self.ensure_client()
        if not self._client:
            return False
        try:
            self._client.switch_status(
                serial,
                self._PRIVACY_SWITCH_TYPE,
                bool(enable),
            )
            return True
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("EZVIZ HP7: privacy switch_status failed: %s", exc)
            return False

    def set_defence(self, serial: str, enable: bool) -> bool:
        """Arm (enable=True) or disarm (False) motion detection."""
        self.ensure_client()
        if not self._client:
            return False
        try:
            self._client.set_camera_defence(serial, int(bool(enable)))
            return True
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("EZVIZ HP7: set_camera_defence failed: %s", exc)
            return False

    def get_key_list(self, serial: str) -> list[dict[str, Any]] | None:
        """Fetch the list of RFID cards / face / palm keys enrolled on the device.

        Endpoint discovered via app mitmproxy capture (issue #32 follow-up):
            GET /v3/iot-feature/feature/{serial}/global/0/KeyMgr/CardKeyInfo
        Response shape:
            {"data": {"KeyInfo": [
                {"keyID":1,"keyName":"Katia","keyType":3,"authorityType":1,
                 "enabled":1,"startTime":1755043200,"endTime":1755302400}
            ], "totalKeyNum":1}}
        """
        self.ensure_client()
        if not self._client:
            return None
        url = (
            f"https://{self._url}/v3/iot-feature/feature/{serial}"
            f"/global/0/KeyMgr/CardKeyInfo"
        )
        try:
            resp = self._client._session.get(url, timeout=15)
            resp.raise_for_status()
            payload = resp.json()
        except (RequestException, ValueError) as exc:
            _LOGGER.debug("EZVIZ HP7: get_key_list failed: %s", exc)
            return None
        if not isinstance(payload, dict):
            return None
        data = payload.get("data") or {}
        keys = data.get("KeyInfo") or []
        if not isinstance(keys, list):
            return None
        return [k for k in keys if isinstance(k, dict)]

    def get_biometric_key_names(self, serial: str) -> dict[str, list[str]] | None:
        """Names of the face and palm-vein enrolments on the device (HP7 Pro).

        On the HP7 Pro a face or palm unlock is reported as
        ``customerType = <enrolment name>`` (e.g. "Oscar" or
        "Right Palm Vein Oscar"), not as a method string, so the method can
        only be told by matching that name against these lists:
            GET .../global/0/KeyMgr/FaceInfo -> {"data": {"faceInfo": [{"name": ...}]}}
            GET .../global/0/KeyMgr/VeinInfo -> {"data": {"veinInfo": [{"name": ...}]}}
        Returns None when the device has neither (older HP7).
        """
        self.ensure_client()
        if not self._client:
            return None
        names: dict[str, list[str]] = {}
        for category, item, list_key in (
            ("unlock_face", "FaceInfo", "faceInfo"),
            ("unlock_palm", "VeinInfo", "veinInfo"),
        ):
            url = (
                f"https://{self._url}/v3/iot-feature/feature/{serial}"
                f"/global/0/KeyMgr/{item}"
            )
            try:
                resp = self._client._session.get(url, timeout=15)
                resp.raise_for_status()
                rows = ((resp.json() or {}).get("data") or {}).get(list_key)
            except (RequestException, ValueError, AttributeError) as exc:
                _LOGGER.debug("EZVIZ HP7: KeyMgr/%s failed: %s", item, exc)
                continue
            if isinstance(rows, list):
                names[category] = [
                    r["name"] for r in rows
                    if isinstance(r, dict) and isinstance(r.get("name"), str)
                ]
        return names or None

    def get_recent_alarms(self, serial: str, limit: int = 5) -> list[dict[str, Any]] | None:
        """The ``limit`` newest alarm records for ``serial``, newest first.

        An unlock is often followed (or preceded) within seconds by an
        "Intelligent Detection Alarm" of the same person, so the newest record
        alone loses unlocks between two polls.
        """
        self.ensure_client()
        if not self._client:
            return None
        try:
            payload = self._client.get_alarminfo(serial, limit=limit)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("EZVIZ HP7: get_alarminfo failed: %s", exc)
            return None
        for key in ("alarms", "alarmLogs", "alarmList", "alarmInfos"):
            value = payload.get(key)
            if isinstance(value, list):
                return [a for a in value if isinstance(a, dict)]
        return None

    def fetch_unlock_log(
        self, serial: str, categorize: Any = None
    ) -> list[dict[str, Any]] | None:
        """The newest unlocks with their pictures (see ``unlock_log``), or None on error."""
        self.ensure_client()
        if not self._client:
            return None
        from .unlock_log import fetch_unlock_log

        try:
            return fetch_unlock_log(self._client, serial, categorize)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("EZVIZ HP7: unlock log read failed: %s", exc)
            return None

    def get_latest_alarm_detail(self, serial: str) -> dict[str, Any] | None:
        """Fetch the most recent detailed alarm record for ``serial``.

        Used to recover information the basic `last_alarm_type_name` field
        does not carry (e.g. which RFID card unlocked the door, face/palm
        recognition metadata, EZVIZ message id for picture lookup).

        Returns the raw first alarm dict, or None on error / no data.
        """
        self.ensure_client()
        if not self._client:
            return None
        try:
            payload = self._client.get_alarminfo(serial, limit=1)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("EZVIZ HP7: get_alarminfo failed: %s", exc)
            return None

        # Response shape: { "alarms": [ {...} ], "meta": {...}, "page": {...} }
        # (key name observed as "alarms" or "alarmLogs" depending on firmware).
        for key in ("alarms", "alarmLogs", "alarmList", "alarmInfos"):
            value = payload.get(key)
            if isinstance(value, list) and value and isinstance(value[0], dict):
                return value[0]
        return None

    def fetch_camera_key_with_code(self, serial: str, code: str) -> str | None:
        """Fetch the camera encryption key using a 2FA/OTP code (#47).

        EZVIZ guards the key behind rights elevation: calling get_cam_key
        without a code makes the cloud e-mail/SMS a one-time password, and
        the second call must carry it. Devices whose key is *not* simply the
        verification code (so pasting the label code doesn't decrypt) need
        this path.
        """
        self.ensure_client()
        if not self._client:
            return None
        bare = self._bare_serial(serial)
        last: Exception | None = None
        for candidate in (bare, serial):
            try:
                key = self._client.get_cam_key(candidate, smscode=code or None)
            except Exception as exc:  # noqa: BLE001
                last = exc
                _LOGGER.debug(
                    "EZVIZ HP7: keyed fetch failed for %s: %s", candidate, exc
                )
                continue
            if key:
                self.key_needs_otp.discard(bare)
                self._cam_key_cache[bare] = str(key)
                _LOGGER.info("EZVIZ HP7: camera key obtained for %s", candidate)
                return str(key)
        if last is not None:
            raise last
        return None

    def get_camera_encryption_key(self, serial: str) -> str | None:
        """Fetch the camera's encryption key, cached for the session.

        Needed to decrypt the video when Image/Video Encryption is on.
        Firmware from V5.3.6 on ships with encryption enabled and no toggle in
        the app (#47/#50/#51), so decrypting is the path that works without
        asking the user to change a device setting.
        """
        bare = self._bare_serial(serial)
        cached = self._cam_key_cache.get(bare)
        if cached is not None:
            return cached
        if self.offline:
            return None
        self.ensure_client()
        if not self._client:
            return None
        needs_otp = False
        for candidate in (bare, serial):
            try:
                key = self._client.get_cam_key(candidate)
            except EzvizAuthVerificationCode:
                # 20002: the cloud will not hand the key to an un-elevated
                # session, and sending this request is itself what makes
                # EZVIZ e-mail the code. Confirmed on V5.4.0 build 260115
                # (#47): the mail arrives when the live view is opened, not
                # when the integration is added, because this is the call
                # that runs then. Say so loudly — a code with a 30 minute
                # life is useless if the reason it arrived sits at debug.
                needs_otp = True
                _LOGGER.debug(
                    "EZVIZ HP7: key request needs elevation for %s", candidate
                )
                continue
            except Exception as exc:  # noqa: BLE001
                _LOGGER.debug(
                    "EZVIZ HP7: camera key fetch failed for %s: %s", candidate, exc
                )
                continue
            if key:
                self.key_needs_otp.discard(bare)
                self._cam_key_cache[bare] = str(key)
                _LOGGER.info(
                    "EZVIZ HP7: got camera encryption key for %s", candidate
                )
                return str(key)
        if needs_otp:
            self.key_needs_otp.add(bare)
            _LOGGER.warning(
                "EZVIZ HP7: EZVIZ has just e-mailed a 4-digit security code "
                "for %s (subject '[Device Encryption] Security Code') — it "
                "unlocks this device's encrypted video and expires in about "
                "30 minutes. Enter it in Settings -> Repairs, or call the "
                "action ezviz_hp7.fetch_encryption_key with code: "
                "\"<the code>\". Do not use the 6-character code from the "
                "device label here; on this firmware EZVIZ rejects it.",
                bare,
            )
        return None

    def set_video_encryption(
        self, serial: str, enable: bool, verification_code: str
    ) -> bool:
        """Turn the device's Image/Video Encryption on or off.

        Encryption blocks the LAN stream entirely (#33/#39/#41/#47): the
        device keeps emitting a structurally valid container whose payloads
        are scrambled. Some app versions no longer expose the toggle at all
        (#47), and a firmware update can silently re-enable it (#41), so
        offer it here. Needs the device's verification code — normally the
        6 characters printed on the label, but on firmware that hides the
        toggle EZVIZ rejects that and accepts only the short numeric code it
        e-mails to the account (#47). This changes a security setting, so it
        is never done automatically.
        """
        self.ensure_client()
        if not self._client:
            return False
        code = (verification_code or "").strip().upper()
        # The verification code belongs to the physical doorbell, so the bare
        # serial is the one that matches it. Sending the composite
        # MAIN-CAM serial makes EZVIZ answer 1011 "verification code
        # incorrect" even when the code is right (#47). Try bare first, then
        # the serial as given, since which form an endpoint wants has varied
        # (CAS needs bare, the IoT feature writes need the composite).
        candidates = [self._bare_serial(serial)]
        if serial not in candidates:
            candidates.append(serial)
        # EZVIZ only validates the code when DISABLING. Some firmware wants
        # the current encryption password in oldPassword as well as
        # validateCode; the password defaults to the verification code, so
        # send it both ways rather than assuming which field is checked
        # (#47: 1011 with a code confirmed correct in the app).
        payloads: list[dict[str, Any]] = [{}]
        if not enable:
            payloads.append({"old_password": code})
        last_exc: Exception | None = None
        for candidate in candidates:
          for extra in payloads:
            try:
                self._client.set_video_enc(
                    candidate,
                    enable=1 if enable else 0,
                    camera_verification_code=code,
                    **extra,
                )
                _LOGGER.info(
                    "EZVIZ HP7: video encryption set to %s (serial=%s, "
                    "variant=%s)",
                    "ON" if enable else "OFF", candidate,
                    "oldPassword" if extra else "validateCode",
                )
                return True
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                _LOGGER.warning(
                    "EZVIZ HP7: video encryption rejected (serial=%s "
                    "variant=%s): %s",
                    candidate, "oldPassword" if extra else "validateCode", exc,
                )
        _LOGGER.error(
            "EZVIZ HP7: could not change video encryption for %s. If this is "
            "'1011 / verification code incorrect', the label code is not what "
            "EZVIZ wants: on firmware that hides the encryption toggle it "
            "accepts only the short numeric code it e-mails to the account "
            "(#47). It is never your account password, and if the encryption "
            "password was changed in the app it is that password EZVIZ wants.",
            serial,
        )
        if last_exc is not None:
            raise last_exc
        return False

    @staticmethod
    def _read_night_light_state(info: dict[str, Any]) -> bool | None:
        """Read the HPD7 name-plate LED from the IoT FEATURE tree (#34).

        The ``NightLightEnable`` flag lives under FEATURE_INFO but its nesting
        varies by firmware: seen as FEATURE_INFO["1"]["LightCtrl"]["Night…"]
        on one HPD7 and FEATURE_INFO["1"]["Video"]["LightCtrl"]["Night…"] on
        another. Walk the whole tree and return the first value found.
        Returns None when the device doesn't expose it (older HP7 uses SWITCH
        611 instead).
        """
        feat = info.get("FEATURE_INFO")
        result: list[bool] = []

        def _walk(obj: Any) -> None:
            if isinstance(obj, dict):
                for k, v in obj.items():
                    if k == "NightLightEnable" and not isinstance(v, (dict, list)):
                        result.append(bool(v))
                    else:
                        _walk(v)

        _walk(feat)
        return result[0] if result else None

    @staticmethod
    def _read_feature_states(info: dict[str, Any]) -> dict[str, Any]:
        """Extract read-only feature states from FEATURE_INFO (#34).

        These are not cloud-writable on the HPD7, so they're surfaced as
        sensors only. Keys are set only when the device reports them, so
        devices that lack a feature don't get a phantom entity.
        """
        out: dict[str, Any] = {}
        feat = info.get("FEATURE_INFO")
        if not isinstance(feat, dict):
            return out

        def find_first(key: str) -> Any:
            stack: list[Any] = [feat]
            while stack:
                obj = stack.pop()
                if isinstance(obj, dict):
                    for k, v in obj.items():
                        if k == key:
                            return v
                        stack.append(v)
                elif isinstance(obj, list):
                    stack.extend(obj)
            return None

        mute = find_first("MuteEnabled")
        if isinstance(mute, dict) and "enabled" in mute:
            out["mute_on"] = bool(mute["enabled"])

        micv = find_first("MicrophoneVolume")
        if isinstance(micv, (int, float)) and not isinstance(micv, bool):
            out["mic_volume"] = int(micv)

        loi = find_first("LoiteringEnable")
        if isinstance(loi, dict) and "enable" in loi:
            out["loitering_on"] = bool(loi["enable"])

        scfg = find_first("StrangerDetectionCfg")
        if isinstance(scfg, dict):
            lst = scfg.get("faceContrastList")
            if isinstance(lst, list) and lst and isinstance(lst[0], dict):
                fc = lst[0].get("faceContrast")
                if isinstance(fc, dict) and "enable" in fc:
                    out["stranger_detection_on"] = bool(fc["enable"])

        dapp = find_first("DownloadedAPP")
        if isinstance(dapp, dict):
            apps = dapp.get("APP")
            if isinstance(apps, list):
                for a in apps:
                    if isinstance(a, dict) and "human_detect" in str(
                        a.get("APPID", "")
                    ):
                        out["human_detection_on"] = bool(a.get("enabled"))
                        break
        return out

    def set_label_light(self, serial: str, enable: bool) -> bool:
        """Toggle the doorbell name/label LED.

        Two control channels exist depending on model (#24, #34):
          * Older HP7 exposes it as SWITCH type 611 (CHIME_INDICATOR_LIGHT).
          * HPD7 exposes it as the IoT feature LightCtrl / NightLightEnable —
            type 611 is present but inert there.
        We try the IoT feature first when the device reports it, then fall
        back to the switch. The exact IoT write schema is still being
        confirmed on real hardware, so the attempt logs its full outcome.
        """
        self.ensure_client()
        if not self._client:
            return False

        # IoT feature write, schema confirmed on a live HPD7 (CS-HPD7-R105-1K3,
        # fw V5.3.6) via the property-request error the cloud echoes back:
        #   PUT /v3/iot-feature/feature/{serial}/Video/1/LightCtrl/NightLightEnable
        #   body {"value": <bool>}   (Profile.Props type=boolean, access=rw)
        # Two gotchas that cost the earlier attempts:
        #   * the value must be a BARE boolean, not {"enabled": ...} — the
        #     cloud replies "object found, boolean expected" otherwise;
        #   * it only works against the COMPOSITE serial (doorbell-monitor,
        #     with the dash); the bare doorbell serial returns 400. HA is set
        #     up with the composite serial, so `serial` here is already right.
        try:
            resp = self._client.set_iot_feature(
                serial,
                resource_identifier="Video",
                local_index="1",
                domain_id="LightCtrl",
                action_id="NightLightEnable",
                value={"value": bool(enable)},
            )
            _LOGGER.info(
                "EZVIZ HP7: label light IoT OK enable=%s -> %s", enable, resp
            )
            return True
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning(
                "EZVIZ HP7: label light IoT write not accepted (enable=%s): %s "
                "— trying legacy switch 611", enable, exc,
            )

        try:
            self._client.switch_status(
                serial,
                self._LABEL_LIGHT_SWITCH_TYPE,
                bool(enable),
            )
            _LOGGER.info("EZVIZ HP7: label light via SWITCH 611 enable=%s", enable)
            return True
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("EZVIZ HP7: label light switch 611 failed: %s", exc)
            return False

    @staticmethod
    def _coerce_bool(value: Any) -> bool | None:
        """Loose bool coercion for cloud status fields (int/str/bool)."""
        if value is None:
            return None
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return value != 0
        if isinstance(value, str):
            v = value.strip().lower()
            if v in ("1", "true", "on", "yes", "y", "enable", "enabled"):
                return True
            if v in ("0", "false", "off", "no", "n", "disable", "disabled"):
                return False
        return None

    def _read_extra_states(
        self, serial: str, info: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Read DND / privacy / defence / feature state from device infos.

        ``info`` lets the caller pass a device-infos payload it already
        fetched this cycle, so we don't hit the (device-proxied) pagelist
        endpoint twice per poll — cloud polling competes with the doorbell's
        LAN streaming task for its embedded CPU (#44).
        """
        out: dict[str, Any] = {}
        if not self._client:
            return out
        if info is not None:
            return self._parse_extra_states(serial, info)
        try:
            info = self._client.get_device_infos(serial) or {}
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug(
                "EZVIZ HP7: extra states fetch failed for %s: %s", serial, exc
            )
            return out
        return self._parse_extra_states(serial, info)

    def _parse_extra_states(
        self, serial: str, info: dict[str, Any]
    ) -> dict[str, Any]:
        """Extract DND / privacy / defence / feature state from device infos."""
        out: dict[str, Any] = {}

        nodisturb = info.get("NODISTURB") or {}
        if isinstance(nodisturb, dict):
            # HP7 (fw 5.3.6) has no "enable" here, only
            # {"alarmEnable": 0|1, "callingEnable": 0|1}, and the PUT sent by
            # set_dnd flips alarmEnable. Without this fallback dnd_on is never
            # set and the switch drops to unknown once the optimistic window
            # after a toggle runs out.
            enable = nodisturb.get("enable")
            if enable is None:
                enable = nodisturb.get("alarmEnable")
            coerced = self._coerce_bool(enable)
            if coerced is not None:
                out["dnd_on"] = coerced

        # Diagnostic (#34): on HPD7 the name-plate LED is NOT in the SWITCH
        # block (type 611 stays False whether the light is on or off), so it
        # must be an IoT-feature control. Surface any light/lamp/led-ish
        # feature so we can find the right domain/action to toggle it.
        # Once per serial, not once per poll: this blob is multiple KB and
        # was flooding the log every 15 s whenever debug logging was on.
        if (
            _LOGGER.isEnabledFor(logging.DEBUG)
            and serial not in self._feature_logged
        ):
            self._feature_logged.add(serial)
            try:
                import json as _json

                blob = _json.dumps(
                    {k: info.get(k) for k in ("FEATURE", "FEATURE_INFO")},
                    default=str,
                )
                hits = [
                    kw for kw in ("light", "lamp", "led", "plate", "luminance")
                    if kw in blob.lower()
                ]
                _LOGGER.debug(
                    "EZVIZ HP7: device %s FEATURE keyword hits=%s FEATURE_INFO=%s",
                    serial, hits, blob[:4000],
                )
            except Exception:  # noqa: BLE001
                pass

        # `SWITCH` from get_device_infos is the per-serial value of the
        # pagelist SWITCH block. On real devices it's a **list** of
        # {type, enable} entries; older/other shapes wrap it in a dict with
        # "switchStatusInfos". Handle both — previously the whole block was
        # gated on `isinstance(dict)`, so on devices that return a plain list
        # (HPD7, #34) privacy/label_light were never parsed at all and the
        # switches read Unknown.
        switches = info.get("SWITCH")
        sw_list: list[dict[str, Any]] = []
        if isinstance(switches, list):
            sw_list = switches
        elif isinstance(switches, dict):
            if "switchStatusInfos" in switches:
                sw_list = switches.get("switchStatusInfos") or []
            else:
                # dict keyed by switchType → {enable: ...} or bare bool.
                for k, v in switches.items():
                    try:
                        t = int(k)
                    except (TypeError, ValueError):
                        continue
                    enable = v.get("enable") if isinstance(v, dict) else v
                    sw_list.append({"type": t, "enable": enable})
        if sw_list:
            # Diagnostic (#34): HPD7 name-plate LED isn't switch type 611 on
            # some firmware, so the label_light switch reads Unknown and the
            # toggle no-ops. Dump the switch types the device actually exposes
            # so affected users can enable debug logging and report the real
            # type for the label light.
            if (
                _LOGGER.isEnabledFor(logging.DEBUG)
                and serial not in self._switch_logged
            ):
                self._switch_logged.add(serial)
                try:
                    dump = {
                        int(sw.get("type", -1)): sw.get("enable")
                        for sw in sw_list
                        if isinstance(sw, dict)
                    }
                    _LOGGER.debug(
                        "EZVIZ HP7: device %s SWITCH types→enable = %s", serial, dump
                    )
                except Exception:  # noqa: BLE001
                    pass
            for sw in sw_list:
                try:
                    s_type = int(sw.get("type", -1))
                except (TypeError, ValueError):
                    continue
                if s_type == self._PRIVACY_SWITCH_TYPE:
                    coerced = self._coerce_bool(sw.get("enable"))
                    if coerced is not None:
                        out["privacy_on"] = coerced
                elif s_type == self._LABEL_LIGHT_SWITCH_TYPE:
                    coerced = self._coerce_bool(sw.get("enable"))
                    if coerced is not None:
                        out["label_light_on"] = coerced
                elif s_type == self._INDICATOR_LIGHT_SWITCH_TYPE:
                    coerced = self._coerce_bool(sw.get("enable"))
                    if coerced is not None:
                        out["indicator_light_on"] = coerced
                elif s_type == self._RING_SOUND_SWITCH_TYPE:
                    coerced = self._coerce_bool(sw.get("enable"))
                    if coerced is not None:
                        out["ring_sound_on"] = coerced
                elif s_type == self._LOGO_WATERMARK_SWITCH_TYPE:
                    coerced = self._coerce_bool(sw.get("enable"))
                    if coerced is not None:
                        out["logo_watermark_on"] = coerced

        # HPD7 name-plate LED lives in the IoT FEATURE tree, not SWITCH 611
        # (#34): FEATURE_INFO["1"]["LightCtrl"]["NightLightEnable"]. When
        # present it's the authoritative state, so prefer it over the (stuck)
        # switch reading.
        night = self._read_night_light_state(info)
        if night is not None:
            out["label_light_on"] = night

        # Read-only feature states from the IoT FEATURE tree (#34). Unlike the
        # night light, these are not cloud-writable on the HPD7 (the device
        # rejects the writes), so they're surfaced as sensors only, and only
        # when the device actually reports them.
        out.update(self._read_feature_states(info))

        keypad = self._find_keypad(info)
        # The old HP7 (CS-HPD7-R100) reports the same KeypadMgr block as the
        # HP7 Pro (CS-HPD7-R400) although it has no keypad. Only the Pro
        # reports the wrong-code lock-out (DoorLock/DoorLockMgr/TryErrLock),
        # which only a keypad needs, so take that as the sign of one.
        if keypad is not None and not self._has_code_lockout(info):
            keypad = None
        if keypad is not None:
            self._keypad[serial] = keypad
            led = keypad[2].get("LEDPromptParam")
            if isinstance(led, dict):
                coerced = self._coerce_bool(led.get("backlightEnabled"))
                if coerced is not None:
                    out["keypad_backlight_on"] = coerced

        status = info.get("STATUS") or {}
        if isinstance(status, dict):
            global_status = status.get("globalStatus")
            coerced = self._coerce_bool(global_status)
            if coerced is not None:
                out["defence_on"] = coerced
        return out

    def get_status(
        self,
        serial: str,
        monitor_serial: str | list[str] | None = None,
    ) -> dict[str, Any]:
        """Get current device status.

        Args:
            serial: Camera serial number.
            monitor_serial: Optional indoor monitor serial(s). May be a single
                string (legacy single-monitor setup) or a list of strings for
                multi-monitor (e.g. HP7 bifamigliare).

        Returns:
            Dictionary with device status and sensor readings. Extra keys for
            multi-monitor: ``chime_is_on_monitors`` and
            ``chime_volume_monitors`` are dicts keyed by monitor serial.
        """
        self.ensure_client()
        if not self._client:
            return {}

        try:
            camera = EzvizCamera(self._client, serial)
            # Both can be None on some devices (the paired monitor reports
            # WIFI: null since it has no radio of its own — #composite serial),
            # and `.get(key, {})` returns that None instead of the default when
            # the key is present, so guard with `or {}` to avoid
            # "'NoneType' object has no attribute 'get'".
            cam_status = camera.status(refresh=True) or {}
            wifi_info = cam_status.get("WIFI") or {}
            # EzvizCamera already fetched the pagelist for this serial; reuse
            # that payload for the extra states instead of fetching it again
            # (#44 — halves the per-poll cloud calls that compete with the
            # doorbell's LAN streaming task).
            cached_infos = getattr(camera, "_device", None)

            _LOGGER.debug("Device status received for %s", serial)

            status_data = {
                "name": cam_status.get("name"),
                "version": cam_status.get("version"),
                "upgrade_available": cam_status.get("upgrade_available"),
                "status": cam_status.get("status"),
                "wan_ip": cam_status.get("wan_ip"),
                "pir_status": cam_status.get("PIR_Status"),
                "motion": cam_status.get("Motion_Trigger"),
                "seconds_last_trigger": cam_status.get("Seconds_Last_Trigger"),
                "last_alarm_time": cam_status.get("last_alarm_time"),
                "last_alarm_pic": cam_status.get("last_alarm_pic"),
                "alarm_name": cam_status.get("last_alarm_type_name"),
                "ssid": wifi_info.get("ssid"),
                "signal": wifi_info.get("signal"),
                "local_ip": cam_status.get("local_ip") or wifi_info.get("address"),
            }

            # Read chime state of the camera itself (best-effort).
            chime_on = self.get_chime_state(serial)
            if chime_on is not None:
                status_data["chime_is_on"] = chime_on
            chime_vol = self.get_chime_volume(serial)
            if chime_vol is not None:
                status_data["chime_volume"] = chime_vol
            pir_on = self.get_chime_pir_state(serial)
            if pir_on is not None:
                status_data["chime_pir_is_on"] = pir_on
            ring = self.get_chime_ringtone(serial)
            if ring is not None:
                status_data["chime_ringtone"] = ring
            pir_ring = self.get_chime_pir_ringtone(serial)
            if pir_ring is not None:
                status_data["chime_pir_ringtone"] = pir_ring

            # Multi-monitor support: accept str or list and produce per-serial
            # dicts so the entity layer can iterate.
            monitors: list[str] = []
            if isinstance(monitor_serial, str) and monitor_serial.strip():
                monitors = [monitor_serial.strip()]
            elif isinstance(monitor_serial, (list, tuple)):
                monitors = [s.strip() for s in monitor_serial if isinstance(s, str) and s.strip()]
            if monitors:
                monitor_chimes: dict[str, bool] = {}
                monitor_vols: dict[str, int] = {}
                monitor_pir: dict[str, bool] = {}
                monitor_ring: dict[str, int] = {}
                monitor_pir_ring: dict[str, int] = {}
                for ms in monitors:
                    mc = self.get_chime_state(ms)
                    if mc is not None:
                        monitor_chimes[ms] = mc
                    mv = self.get_chime_volume(ms)
                    if mv is not None:
                        monitor_vols[ms] = mv
                    mp = self.get_chime_pir_state(ms)
                    if mp is not None:
                        monitor_pir[ms] = mp
                    mr = self.get_chime_ringtone(ms)
                    if mr is not None:
                        monitor_ring[ms] = mr
                    mpr = self.get_chime_pir_ringtone(ms)
                    if mpr is not None:
                        monitor_pir_ring[ms] = mpr
                if monitor_chimes:
                    status_data["chime_is_on_monitors"] = monitor_chimes
                    if len(monitor_chimes) == 1:
                        status_data["chime_is_on_monitor"] = next(
                            iter(monitor_chimes.values())
                        )
                if monitor_vols:
                    status_data["chime_volume_monitors"] = monitor_vols
                if monitor_pir:
                    status_data["chime_pir_is_on_monitors"] = monitor_pir
                if monitor_ring:
                    status_data["chime_ringtone_monitors"] = monitor_ring
                if monitor_pir_ring:
                    status_data["chime_pir_ringtone_monitors"] = monitor_pir_ring

            # Extra states best-effort (DND / privacy / defence / features),
            # reusing the pagelist EzvizCamera already fetched when possible.
            extra = self._read_extra_states(
                serial,
                info=cached_infos if isinstance(cached_infos, dict) else None,
            )
            status_data.update(extra)

            return status_data

        except (KeyError, AttributeError, ValueError, TypeError, RequestException) as exc:
            _LOGGER.warning("Failed to get device status for %s: %s", serial, exc)
            return {}


def is_auth_required(exc: BaseException) -> bool:
    """Whether only a new login (password, maybe a code) can fix ``exc``.

    EZVIZ wants a verification code, or the session can't be renewed and no
    password is stored to log in again.
    """
    seen: BaseException | None = exc
    while seen is not None:
        if isinstance(seen, EzvizAuthVerificationCode) or "password required" in str(seen):
            return True
        seen = seen.__cause__ or seen.__context__
    return False
