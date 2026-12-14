"""EZVIZ channel-99 push: the long link the mobile app gets its calls on.

The legacy MQTT push (``pylocalapi.mqtt``) delivers unlock and detection
alarms but never doorbell calls. The app receives calls over "channel 99", a
long link registered at login with ``pushRegisterJson=[{"channel":99}]`` and
reached through the LBS host the cloud names in ``pushDasDomain``. Verified on
an HP7 Pro (22 Nov 2026): the same link carries calls (``pushType`` 2,
``soundType`` 2701, ``ext.calling_id``), unlocks (``alert_type_code`` 10242,
``ext.customerType`` "Card" / "<name> (F)") and smart detections (10079),
practically at once (``ext.time`` is the door station's clock, a few seconds
behind). Accounts with alarm do-not-disturb on only get the calls.

Channel 99 needs its own login with the Android app profile, so this keeps a
separate HTTP session (and feature code) from the integration's main client;
the main session is untouched. The account password is not stored: the login
runs once in the config / re-authentication flow (``login_session``) and the
link then lives on that session. A refreshed session is refused by the long
link (status 1), so it is kept as is; when EZVIZ drops it, the integration
asks to re-authenticate. Blocking code: run it in an executor.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
from collections.abc import Callable
from typing import Any

import requests

from .longlink._longlink_session import Channel99Session
from .longlink._longlink_worker import PushWorker

_LOGGER = logging.getLogger(__name__)

# Android-app identity (pyEzvizApi's ANDROID_PROFILE): channel-99 registration
# is refused for the web profile the integration's main client uses.
_HEADERS = {
    "clientType": "3",
    "osVersion": "13",
    "clientVersion": "7.4.1.0421",
    "netType": "WIFI",
    "customno": "1000001",
    "ssid": "",
    "clientNo": "google",
    "appId": "ys7",
    "language": "en_GB",
    "lang": "en",
    "User-Agent": "okhttp/3.12.1",
}
_REGISTRATION = {
    "pushRegisterJson": '[{"channel":99}]',
    "pushExtJson": '{"language":"","protoVer":"2"}',
}
_LOGIN = "/v3/users/login/v5"
# App 7.6+: the password digest wrapped with the server's RSA key (#90).
_LOGIN_V6 = "/v3/users/login/v6"
_PUBLIC_KEY = "/v3/users/publickey"
_REDIRECT = 1100
_MFA_CODES = (6002, 6003)
_BAD_CODE = 1012
_SEND_CODE = "/v3/sms/nologin/checkcode"
_TIMEOUT = 25


class Channel99Error(Exception):
    """Login or registration failed; the caller should fall back."""


class Channel99CodeRequired(Channel99Error):
    """EZVIZ sent a verification code for the app-profile login."""


def login_session(
    account: str, password: str, api_host: str, sms_code: str | None = None
) -> dict[str, str]:
    """App-profile login with channel-99 registration; the session to keep.

    Raises ``Channel99CodeRequired`` once EZVIZ has sent a code: call again
    with it. Blocking; run in an executor.
    """
    push = Channel99Push(account, api_host, None, {}, lambda _s: None, lambda _m: None)
    try:
        push._login(password, sms_code)
        return push.session
    finally:
        push.stop()


# Field order of the comma-separated ``ext`` the app decodes (pyEzvizApi
# ``push/notifications.py``, Apache-2.0): type "1" alarms, type "14" calls.
# Live channel-99 pushes carry ext this way, not as a JSON object.
_ALARM_FIELDS = (
    "channel_type", "time", "device_serial", "channel_no", "alert_type_code",
    "default_pic_url", "media_url_alt1", "media_url_alt2", "resource_type",
    "status_flag", "file_id", "is_encrypted", "picChecksum", "is_dev_video",
    "metadata", "msgId", "image", "device_name", "reserved", "sequence_number",
)
_CALL_FIELDS = (
    "channel_type", "time", "device_serial", "channel_no", "calling_type",
    "calling_id", "calling_status", "image", "is_encrypted", "picChecksum",
    "analysis_type", "analysis_result", "reserved", "alarm_name",
    "reserved_alt", "custom_info",
)
_INT_FIELDS = frozenset({
    "channel_type", "channel_no", "alert_type_code", "status_flag",
    "is_encrypted", "is_dev_video", "sequence_number", "calling_type",
    "calling_status", "analysis_type",
})


def _fields(parts: list[str], names: tuple[str, ...]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for index, name in enumerate(names):
        value: Any = parts[index] if index < len(parts) else None
        if value is not None and name in _INT_FIELDS:
            try:
                value = int(value)
            except ValueError:
                pass
        out[name] = value
    return out


def decode_ext(value: str) -> Any:
    """A push's string ``ext``: JSON object, or the app's CSV alarm/call form."""
    if value.lstrip().startswith("{"):
        try:
            return json.loads(value)
        except ValueError:
            return value
    parts = value.split(",")
    if parts[0] == "1":
        out = _fields(parts, _ALARM_FIELDS)
        if len(parts) > 8:
            out["customerType"] = parts[8]
        if len(parts) > 19:
            out["subType"] = out["sequence_number"]
        return out
    if parts[0] == "14":
        out = _fields(parts, _CALL_FIELDS)
        if isinstance(out["time"], str):
            out["time"] = out["time"].replace("+", " ")
        return out
    return {"channel_type": parts[0], "raw_fields": parts[1:]}


def feature_code(account: str) -> str:
    """Per-account terminal id, distinct from the main client's."""
    return hashlib.md5(f"ezviz_hp7:channel99:{account}".encode()).hexdigest()


class Channel99Push:
    """One account's channel-99 link; ``on_message`` gets each push as a dict.

    ``session`` is the one ``login_session`` returned. ``state``/``save_state``
    ({"user_id", "keys"}) persist the device keys the LBS allocates on the
    first connect, so a restart reuses them instead of allocating new ones.
    ``save_state`` is called from the worker thread.
    """

    def __init__(
        self,
        account: str,
        api_host: str,
        session: dict[str, Any] | None,
        state: dict[str, Any],
        save_state: Callable[[dict[str, Any]], None],
        on_message: Callable[[dict[str, Any]], None],
    ) -> None:
        self._account = account
        self._session = session if isinstance(session, dict) else {}
        self._base = f"https://{self._session.get('api_host') or api_host}"
        self._stored = state
        self._save_state = save_state
        self._on_message = on_message
        self._feature_code = feature_code(account)
        self._http = requests.Session()
        self._http.headers.update({**_HEADERS, "featureCode": self._feature_code})
        self._session_id: str | None = None
        self._user_id: str | None = None
        self._endpoint: tuple[str, int] | None = None
        self._worker: PushWorker | None = None

    # -- lifecycle ---------------------------------------------------------
    @property
    def session(self) -> dict[str, str]:
        """What ``Channel99Push`` needs to resume this login without the password."""
        return {
            "session_id": str(self._session_id),
            "user_id": str(self._user_id),
            "api_host": self._base.removeprefix("https://"),
        }

    def start(self) -> None:
        """Resume the stored session, register channel 99, start the worker."""
        if not self._session.get("session_id") or not self._session.get("user_id"):
            raise Channel99Error("no channel-99 session, re-authentication needed")
        self._session_id = str(self._session["session_id"])
        self._user_id = str(self._session["user_id"])
        self._http.headers["sessionId"] = self._session_id
        self._register()
        serial = f"MOBILE:ys7:{self._user_id}:{self._feature_code}".encode("ascii")
        if self._stored.get("user_id") != self._user_id:
            # Keys belong to another account's terminal (or none yet).
            self._stored.clear()
            self._stored.update(user_id=self._user_id, keys={})
        keys = self._stored.setdefault("keys", {})
        endpoint = self._endpoint
        self._worker = PushWorker(
            lambda: Channel99Session(
                endpoint,
                serial,
                lambda: self._session_id,
                keys,
                self._save,
                self._receive,
            )
        )
        self._worker.start()

    def stop(self) -> None:
        if self._worker is not None:
            worker, self._worker = self._worker, None
            worker.stop()
        self._http.close()

    @property
    def failed(self) -> bool:
        """True once the worker hit an error it won't retry (needs fallback)."""
        return self._worker is not None and self._worker.failure is not None

    def diagnostics(self) -> dict[str, Any]:
        return self._worker.diagnostics() if self._worker else {"state": "idle"}

    # -- HTTP --------------------------------------------------------------
    def _login_password(self, password: str) -> tuple[str, str]:
        """login/v6 with the RSA-wrapped digest, login/v5 if no key is served.

        Passwords set with app 7.6 or later are refused by login/v5 (1226).
        """
        from .pylocalapi.client import EzvizClient

        digest = hashlib.md5(password.encode("utf-8")).hexdigest()
        try:
            key = self._request("GET", _PUBLIC_KEY).get("publicKey")
            if isinstance(key, str) and key:
                return _LOGIN_V6, EzvizClient._encrypt_login_password(key, digest)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("EZVIZ channel-99: no login public key (%s)", exc)
        return _LOGIN, digest

    def _login(self, password: str, sms_code: str | None = None) -> None:
        endpoint, digest = self._login_password(password)
        data = {
            "account": self._account,
            "password": digest,
            "featureCode": self._feature_code,
            "msgType": "3" if sms_code else "0",
            "bizType": "TERMINAL_BIND" if sms_code else "",
            "cuName": base64.b64encode(b"Hassio").decode(),
            **_REGISTRATION,
        }
        if sms_code:
            data["smsCode"] = sms_code
        j = self._request("POST", endpoint, data=data)
        code = (j.get("meta") or {}).get("code")
        if code == _REDIRECT and isinstance(j.get("loginArea"), dict):
            self._base = f"https://{j['loginArea']['apiDomain']}"
            endpoint, data["password"] = self._login_password(password)
            j = self._request("POST", endpoint, data=data)
            code = (j.get("meta") or {}).get("code")
        if code in _MFA_CODES and not sms_code:
            self._request(
                "POST", _SEND_CODE,
                data={"from": self._account, "bizType": "TERMINAL_BIND"},
            )
            raise Channel99CodeRequired("EZVIZ sent a verification code")
        if code in (*_MFA_CODES, _BAD_CODE):
            raise Channel99Error("wrong or expired verification code")
        if "loginSession" not in j or "loginUser" not in j:
            raise Channel99Error(f"login failed (code {code})")
        self._session_id = str(j["loginSession"]["sessionId"])
        self._user_id = str(j["loginUser"]["userId"])
        self._http.headers["sessionId"] = self._session_id
        self._register()

    def _register(self) -> None:
        """Look up the channel-99 host and register this terminal on it."""
        info = self._request("GET", "/v3/configurations/system/info")
        info = info.get("systemConfigInfo") or {}
        if not info.get("pushDasDomain"):
            raise Channel99Error("cloud did not name a channel-99 host")
        self._endpoint = (str(info["pushDasDomain"]), int(info.get("pushDasPort") or 8666))
        reg = self._request("PUT", "/v3/push/token", params=_REGISTRATION)
        if (reg.get("meta") or {}).get("code") != 200:
            raise Channel99Error(
                f"channel-99 registration rejected (code {(reg.get('meta') or {}).get('code')})"
            )

    def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        r = self._http.request(method, f"{self._base}{path}", timeout=_TIMEOUT, **kwargs)
        try:
            payload = r.json()
        except ValueError as exc:
            raise Channel99Error(f"{method} {path}: non-JSON reply ({r.status_code})") from exc
        return payload if isinstance(payload, dict) else {}

    # -- worker callbacks (worker thread) ---------------------------------
    def _save(self, snapshot: dict[str, Any]) -> None:
        """Persist before returning: the handshake relies on it."""
        self._save_state({"user_id": self._user_id, "keys": dict(snapshot)})

    def _receive(self, payload: bytes) -> None:
        try:
            message = json.loads(payload)
        except ValueError:
            _LOGGER.debug("EZVIZ channel-99: undecodable push %r", payload[:200])
            return
        if not isinstance(message, dict):
            return
        ext = message.get("ext")
        if isinstance(ext, str):
            message["ext"] = decode_ext(ext)
        ext = message.get("ext")
        _LOGGER.debug(
            "EZVIZ channel-99 push received: pushType %s, soundType %s, serial %s",
            message.get("pushType"), message.get("soundType"),
            ext.get("device_serial") if isinstance(ext, dict) else None,
        )
        try:
            self._on_message(message)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("EZVIZ channel-99 message handler failed")
