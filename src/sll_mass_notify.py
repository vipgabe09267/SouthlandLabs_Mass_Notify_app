from __future__ import annotations

import base64
from contextlib import nullcontext
import ctypes
from ctypes import wintypes
import hashlib
import http.client
import io
import json
import os
import queue
import re
import secrets
import socket
import ssl
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urljoin, urlparse, urlencode, parse_qs
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from tkinter import BooleanVar, Menu, StringVar, Text, Tk, Toplevel, filedialog, messagebox
from tkinter import ttk

from defusedxml import ElementTree as ET
from defusedxml.common import DefusedXmlException

from sll_store import Inbox
from sll_protocol import (validate_payload, validate_id, profile_namespace, timestamp,
                          ordered_reconciliation, is_test, LiveSnapshotBaseline,
                          notification_expiry, wants_beep, desktop_audio)
from sll_diagnostics import write_log, export_diagnostics
from sll_presentation import AlertPresenter
from sll_windowing import fit_window, ScrollableBody, apply_window_icon
from sll_version import VERSION
import sll_legacy as legacy
from sll_theme import (configure_theme, PAGE, SURFACE, RAISED, FIELD,
                       INK, ACCENT, BORDER, SELECTION, WARNING)
import sll_ipc
import sll_updates
import sll_paging as paging
from sll_playback import StreamingPlayback
from sll_audio import inspect_wav, copy_validated_audio, paging_chime_pcm
from sll_speech import NotificationAudio, DEFAULT_VOICE, VOICES, safe_voice
from sll_voices import VoiceDownloads, voice_available
from sll_tray import TrayIcon
from sll_system_events import RecoverySignals
from sll_incidents import IncidentClient, IncidentResponseWindow, response_incident, incident_locale

try:
    from PIL import Image, ImageTk
except ImportError:  # pragma: no cover - build includes Pillow, but keep a fallback.
    Image = None
    ImageTk = None

try:
    import winreg
except ImportError:  # pragma: no cover - this app targets Windows.
    winreg = None

try:
    import winsound
except ImportError:  # pragma: no cover - this app targets Windows.
    winsound = None


APP_DISPLAY_NAME = "Southland Labs Mass Notify"
APP_SHORT_NAME = "SLL_Mass_Notify"
EXE_NAME = "SLL_Mass_Notify.exe"
COMPANY_NAME = "SouthlandLabs"
COMPANY_DISPLAY_NAME = "Southland Labs"
APP_VERSION = VERSION
MAX_ENDPOINTS = 3
DELIVERY_LIVE = "live_sse"
PBX_LIVE_PATH = "/api/sipnotify/desktop/stream"
PBX_RECENT_PATH = "/api/sipnotify/desktop"
PBX_ACK_PATH = "/api/sipnotify/desktop/ack"
# Up to 250 updates of 500 characters, possibly JSON-escaped surrogate pairs.
INCIDENT_RESPONSE_BYTES = 2 * 1024 * 1024
SSE_CONNECT_TIMEOUT_SECONDS = 25
SSE_TEST_TIMEOUT_SECONDS = 12
SSE_READ_TIMEOUT_SECONDS = 60
ANNOUNCEMENT_MAX_AGE_SECONDS = 10 * 60
DELIVERY_PAUSE_SECONDS = 5
SSE_MAX_EVENT_BYTES = 512 * 1024
# The server writes the entire JSON event as a single data line.
SSE_MAX_LINE_BYTES = SSE_MAX_EVENT_BYTES
RECENT_EVENT_ID_LIMIT = 100
RECONNECT_BACKOFF_SECONDS = (1, 2, 5, 10, 20, 30)
FAULT_NOTIFY_SECONDS = 5 * 60
NETWORK_RECOVERY_SECONDS = 90
FAULT_TOAST_VISIBLE_MS = 18000
IMAGE_FETCH_LIMIT_BYTES = 5 * 1024 * 1024
UPDATE_CHECK_SECONDS = 15 * 60
UPDATE_RETRY_WAKE_SECONDS = 5 * 60
AUDIO_DIR_NAME = "audio"
DEFAULT_AUDIO_NAME = "Announcement.wav"
AUTH_BASIC = "basic"
GITHUB_OWNER = "vipgabe09267"
GITHUB_REPO = "SouthlandLabs_Mass_Notify_app"
GITHUB_RELEASES_URL = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/releases?per_page=10"

CONFIG_DIR = legacy.config_directory()
CONFIG_PATH = CONFIG_DIR / "settings.json"
LOG_PATH = CONFIG_DIR / "app.log"
UPDATE_DIR = CONFIG_DIR / "updates"
USER_AUDIO_DIR = CONFIG_DIR / AUDIO_DIR_NAME
RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
SINGLE_INSTANCE_MUTEX = legacy.SINGLE_INSTANCE_MUTEX
_MUTEX_HANDLE = None


XML_KEYS = {
    "xml",
    "yealinkxml",
    "yealinkxmlpayload",
    "yealinkpayload",
    "xmlpayload",
    "exactxmlpayload",
    "exactyealinkxmlpayload",
    "payloadxml",
    "notifyxml",
    "sipnotifyxml",
    "sipnotifypayload",
    "sipnotify",
    "payload",
}
KIND_KEYS = {"kind", "notifykind", "alertkind", "eventkind"}
TITLE_KEYS = {"title", "eventtitle", "headline", "subject", "name"}
EVENT_KEYS = {"event", "eventname", "alerttype", "warningtype"}
SEVERITY_KEYS = {"severity", "level", "alertseverity"}
PRIORITY_KEYS = {"priority", "urgency", "alertpriority"}
PRIORITY_LABEL_KEYS = {"prioritylabel", "priorityname"}
IMAGE_KEYS = {"imageurl", "imageuri", "image", "imgurl", "pictureurl"}
RECIPIENT_KEYS = {"recipients", "recipient", "phones", "extensions", "targets", "devices"}
TIMESTAMP_KEYS = {"timestamp", "timestamps", "sentat", "createdat", "updatedat", "time", "date"}
EVENT_ID_KEYS = {"id", "eventid", "alertid", "notifyid", "notificationid", "messageid"}
DESCRIPTION_KEYS = {"description", "desc", "message", "body", "text"}
BODY_KEYS = {"body", "text", "message", "description", "desc"}
AREA_KEYS = {"area", "areas", "zone", "county", "location"}
EFFECTIVE_KEYS = {"effective", "effectiveat", "starts", "startsat"}
EXPIRES_KEYS = {"expires", "expiresat", "ends", "endsat"}
RECENT_EVENT_KEYS = {"recentevents", "events", "eventlog", "history"}
LATEST_OBJECT_KEYS = {
    "latestsipnotify",
    "latestnotify",
    "latestalert",
    "latestannouncement",
    "announcement",
    "alert",
    "latest",
}


def resource_path(name: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent / "assets"))
    bundled = base / name
    if bundled.exists():
        return bundled
    if getattr(sys, "frozen", False):
        sibling = Path(sys.executable).resolve().parent / name
        if sibling.exists():
            return sibling
    return Path(__file__).resolve().parent / name


def app_command(background: bool = True) -> str:
    arg = " --background" if background else ""
    if getattr(sys, "frozen", False):
        return f'"{Path(sys.executable).resolve()}"{arg}'
    return f'"{Path(sys.executable).resolve()}" "{Path(__file__).resolve()}"{arg}'


def log(message: str) -> None:
    write_log(LOG_PATH, message)


def is_windows() -> bool:
    return os.name == "nt"


def acquire_single_instance() -> bool:
    if not is_windows():
        return True
    global _MUTEX_HANDLE
    try:
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        kernel.CreateMutexW.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.CreateMutexW(None, False, SINGLE_INSTANCE_MUTEX + "_" + sll_ipc.session_scope())
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        if ctypes.get_last_error() == 183:
            kernel.CloseHandle(handle)
            return False
        _MUTEX_HANDLE = handle
        return True
    except Exception as exc:
        log(f"single-instance mutex failed: {exc}")
        return False


def set_startup_enabled(enabled: bool) -> None:
    if winreg is None:
        return
    try:
        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_SET_VALUE
        ) as key:
            machine_startup = (Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / "Microsoft" / "Windows"
                               / "Start Menu" / "Programs" / "Startup" / f"{APP_DISPLAY_NAME}.lnk")
            if enabled and not machine_startup.is_file():
                winreg.SetValueEx(key, legacy.RUN_VALUE_NAME, 0, winreg.REG_SZ, app_command(True))
            else:
                try:
                    winreg.DeleteValue(key, legacy.RUN_VALUE_NAME)
                except FileNotFoundError:
                    pass
    except OSError as exc:
        log(f"startup registry update failed: {exc}")


class DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


class WindowsCredential(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", wintypes.FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.POINTER(wintypes.BYTE)),
        ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


CRED_TYPE_GENERIC = 1
CRED_PERSIST_LOCAL_MACHINE = 2
CREDENTIAL_TARGET_PREFIX = legacy.CREDENTIAL_TARGET_PREFIX


def profile_credential_target(index: int, kind: str) -> str:
    safe_kind = "password" if kind == "password" else "token"
    return f"{CREDENTIAL_TARGET_PREFIX}/pbx-{index + 1}/{safe_kind}"


def _write_windows_credential(target: str, secret: str) -> None:
    blob = secret.encode("utf-16-le")
    buffer = (wintypes.BYTE * len(blob)).from_buffer_copy(blob)
    credential = WindowsCredential()
    credential.Type = CRED_TYPE_GENERIC
    credential.TargetName = target
    credential.CredentialBlobSize = len(blob)
    credential.CredentialBlob = ctypes.cast(buffer, ctypes.POINTER(wintypes.BYTE))
    credential.Persist = CRED_PERSIST_LOCAL_MACHINE
    credential.UserName = APP_SHORT_NAME
    advapi32 = ctypes.WinDLL("Advapi32.dll", use_last_error=True)
    advapi32.CredWriteW.argtypes = [ctypes.POINTER(WindowsCredential), wintypes.DWORD]
    advapi32.CredWriteW.restype = wintypes.BOOL
    if not advapi32.CredWriteW(ctypes.byref(credential), 0):
        raise ctypes.WinError(ctypes.get_last_error())


def _read_windows_credential(target: str) -> str:
    credential_ptr = ctypes.POINTER(WindowsCredential)()
    advapi32 = ctypes.WinDLL("Advapi32.dll", use_last_error=True)
    advapi32.CredReadW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.POINTER(WindowsCredential)),
    ]
    advapi32.CredReadW.restype = wintypes.BOOL
    advapi32.CredFree.argtypes = [ctypes.c_void_p]
    if not advapi32.CredReadW(target, CRED_TYPE_GENERIC, 0, ctypes.byref(credential_ptr)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        credential = credential_ptr.contents
        blob = ctypes.string_at(credential.CredentialBlob, credential.CredentialBlobSize)
        return blob.decode("utf-16-le")
    finally:
        advapi32.CredFree(credential_ptr)


def _delete_windows_credential(target: str) -> None:
    advapi32 = ctypes.WinDLL("Advapi32.dll", use_last_error=True)
    advapi32.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    advapi32.CredDeleteW.restype = wintypes.BOOL
    if not advapi32.CredDeleteW(target, CRED_TYPE_GENERIC, 0):
        error = ctypes.get_last_error()
        if error != 1168:  # ERROR_NOT_FOUND
            raise ctypes.WinError(error)


def _protect_with_dpapi(secret: str) -> str:
    data = secret.encode("utf-8")
    in_buffer = ctypes.create_string_buffer(data)
    in_blob = DataBlob(len(data), ctypes.cast(in_buffer, ctypes.POINTER(ctypes.c_char)))
    out_blob = DataBlob()

    if not ctypes.windll.crypt32.CryptProtectData(
        ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)
    ):
        raise ctypes.WinError()
    try:
        encrypted = ctypes.string_at(out_blob.pbData, out_blob.cbData)
        return "dpapi:" + base64.b64encode(encrypted).decode("ascii")
    finally:
        ctypes.windll.kernel32.LocalFree(out_blob.pbData)


def _unprotect_with_dpapi(value: str) -> str:
    encrypted = base64.b64decode(value.removeprefix("dpapi:"))
    in_buffer = ctypes.create_string_buffer(encrypted)
    in_blob = DataBlob(len(encrypted), ctypes.cast(in_buffer, ctypes.POINTER(ctypes.c_char)))
    out_blob = DataBlob()

    if not ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)
    ):
        raise ctypes.WinError()
    try:
        decrypted = ctypes.string_at(out_blob.pbData, out_blob.cbData)
        return decrypted.decode("utf-8")
    finally:
        ctypes.windll.kernel32.LocalFree(out_blob.pbData)


def protect_secret(secret: str) -> str:
    if not secret:
        return ""
    if is_windows():
        return _protect_with_dpapi(secret)
    return "plain:" + base64.b64encode(secret.encode("utf-8")).decode("ascii")


def unprotect_secret(value: str) -> str:
    if not value:
        return ""
    if value.startswith("cred:") and is_windows():
        target = value.removeprefix("cred:")
        if not target.startswith(CREDENTIAL_TARGET_PREFIX + "/"):
            return ""
        try:
            return _read_windows_credential(target)
        except Exception as exc:
            log(f"Windows Credential Manager read failed: {exc}")
            return ""
    if not value.startswith(("dpapi:", "plain:", "cred:")):
        # Older builds stored some secrets as raw text. Read once so Settings can
        # move a password into Windows Credential Manager on the next save.
        return value
    try:
        if value.startswith("dpapi:") and is_windows():
            return _unprotect_with_dpapi(value)
        if value.startswith("plain:"):
            return base64.b64decode(value.removeprefix("plain:")).decode("utf-8")
    except Exception as exc:
        log(f"secret decrypt failed: {exc}")
    return ""


def blank_endpoint(index: int) -> dict:
    return {
        "name": f"PBX {index + 1}",
        "endpoint": "",
        "enabled": index == 0,
        "auth_mode": AUTH_BASIC,
        "delivery_mode": DELIVERY_LIVE,
        "reconnect_automatically": True,
        "username": "",
        "password": "",
        "credential_revision": 0,
        "last_stream_id": "",
        "last_event_id": "",
        "last_fingerprint": "",
        "recent_event_ids": [],
        "live_polling_until": 0,
        "authenticated_images_enabled": False,
        "live_paging_enabled": False,
        "live_paging_chime": False,
        "desktop_client_id": "",
    }


def normalize_endpoint(value: object, index: int) -> dict:
    endpoint = blank_endpoint(index)
    if isinstance(value, dict):
        configured_url = safe_string(value.get("endpoint") or value.get("url"))
        recent_ids = value.get("recent_event_ids", value.get("recentEventIds", []))
        if not isinstance(recent_ids, list):
            recent_ids = []
        recent_ids = [safe_string(item) for item in recent_ids if safe_string(item)][-RECENT_EVENT_ID_LIMIT:]
        endpoint.update(
            {
                "name": safe_string(value.get("name")) or endpoint["name"],
                "endpoint": configured_url,
                "enabled": bool(value.get("enabled", endpoint["enabled"])),
                "auth_mode": AUTH_BASIC,
                "delivery_mode": DELIVERY_LIVE,
                "reconnect_automatically": bool(value.get("reconnect_automatically", True)),
                "live_paging_enabled": value.get("live_paging_enabled") is True,
                "live_paging_chime": value.get("live_paging_chime") is True,
                "authenticated_images_enabled": value.get("authenticated_images_enabled") is True,
                "desktop_client_id": safe_string(value.get("desktop_client_id", "")),
                "username": safe_string(value.get("username", value.get("user", ""))),
                "password": value.get("password") if isinstance(value.get("password"), str) else "",
                "credential_revision": value.get("credential_revision", 0) if type(value.get("credential_revision", 0)) is int else 0,
                "last_stream_id": safe_string(value.get("last_stream_id", "")),
                "last_event_id": safe_string(value.get("last_event_id", value.get("lastEventId", ""))),
                "last_fingerprint": safe_string(
                    value.get("last_fingerprint", value.get("lastFingerprint", ""))
                ),
                "recent_event_ids": recent_ids,
                "live_polling_until": value.get("live_polling_until", 0)
                    if type(value.get("live_polling_until")) in (int, float)
                    and 0 <= value["live_polling_until"] < 10**11 else 0,
            }
        )
    return endpoint


def normalize_endpoints(config: dict) -> list[dict]:
    endpoints: list[dict] = []
    configured = config.get("endpoints")
    if isinstance(configured, list):
        for index, endpoint in enumerate(configured[:MAX_ENDPOINTS]):
            endpoints.append(normalize_endpoint(endpoint, index))

    if not endpoints and config.get("endpoint"):
        endpoints.append(
            normalize_endpoint(
                {
                    "name": "PBX 1",
                    "endpoint": config.get("endpoint", ""),
                    "enabled": True,
                    "username": config.get("username", ""),
                    "password": config.get("password", ""),
                    "last_event_id": config.get("last_event_id", ""),
                    "last_fingerprint": config.get("last_fingerprint", ""),
                },
                0,
            )
        )

    while len(endpoints) < MAX_ENDPOINTS:
        endpoints.append(blank_endpoint(len(endpoints)))
    return endpoints[:MAX_ENDPOINTS]


def normalize_config(config: dict) -> dict:
    had_endpoint_list = isinstance(config.get("endpoints"), list)
    normalized = default_config()
    if not had_endpoint_list:
        normalized.pop("endpoints", None)
    normalized.update(config)
    normalized["endpoints"] = normalize_endpoints(normalized)
    first = normalized["endpoints"][0]
    normalized["endpoint"] = first.get("endpoint", "")
    normalized["username"] = first.get("username", "")
    normalized["password"] = first.get("password", "")
    normalized["auth_mode"] = AUTH_BASIC
    normalized["last_event_id"] = first.get("last_event_id", "")
    normalized["last_fingerprint"] = first.get("last_fingerprint", "")
    normalized["audio_sound"] = safe_audio_name(safe_string(normalized.get("audio_sound")) or DEFAULT_AUDIO_NAME)
    normalized["announcement_tts_voice"] = safe_voice(normalized.get("announcement_tts_voice"))
    for legacy_key in ("token", "no_token", "poll_seconds"):
        normalized.pop(legacy_key, None)
    return normalized


def endpoint_has_credentials(endpoint: dict) -> bool:
    return bool(safe_string(endpoint.get("username")) and unprotect_secret(endpoint.get("password", "")))


def endpoint_display_name(index: int, endpoint: dict) -> str:
    name = safe_string(endpoint.get("name")) or f"PBX {index + 1}"
    url = safe_string(endpoint.get("endpoint"))
    if url:
        parsed = urlparse(url)
        if parsed.netloc:
            return f"{name} ({parsed.netloc})"
    return name


def endpoint_url_allowed(url: str) -> bool:
    try:
        parsed = urlparse(url)
        return bool(parsed.scheme == "https" and normalize_pbx_address(url))
    except (ValueError, TypeError):
        return False


def normalize_pbx_address(value: object) -> str:
    if isinstance(value, str) and any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("PBX address contains a control character.")
    address = safe_string(value)
    if not address:
        return ""
    if "://" not in address:
        address = "https://" + address
    parsed = urlparse(address)
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or any(char.isspace() or char in "\\%" for char in parsed.hostname or "")
        or (parsed.port is not None and not 1 <= parsed.port <= 65535)
    ):
        raise ValueError("PBX address must be an HTTPS hostname or URL without credentials, query, or fragment.")
    host = parsed.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    default_port = 443
    port = f":{parsed.port}" if parsed.port and parsed.port != default_port else ""
    return f"{parsed.scheme.lower()}://{host}{port}"


def pbx_live_url(endpoint_cfg: dict) -> str:
    origin = normalize_pbx_address(endpoint_cfg.get("endpoint", ""))
    return origin + PBX_LIVE_PATH


def pbx_recent_url(endpoint_cfg: dict, last_event_id: str = "", *, limit: int = 100) -> str:
    """An explicitly empty cursor asks the PBX for a fresh live baseline."""
    origin = normalize_pbx_address(endpoint_cfg.get("endpoint", ""))
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Desktop polling limit must be between 1 and 100")
    return origin + PBX_RECENT_PATH + "?" + urlencode({"limit": limit, "last_event_id": validate_id(last_event_id)})


def audio_search_dirs() -> list[Path]:
    dirs = [
        USER_AUDIO_DIR,
        resource_path(AUDIO_DIR_NAME),
        Path(__file__).resolve().parent / AUDIO_DIR_NAME,
    ]
    if getattr(sys, "frozen", False):
        dirs.insert(1, Path(sys.executable).resolve().parent / AUDIO_DIR_NAME)
    result: list[Path] = []
    seen: set[str] = set()
    for directory in dirs:
        try:
            key = str(directory.resolve()).lower()
        except OSError:
            key = str(directory).lower()
        if key not in seen:
            seen.add(key)
            result.append(directory)
    return result


def safe_audio_name(name: str) -> str:
    candidate = Path(safe_string(name)).name
    if Path(candidate).suffix.lower() != ".wav":
        return DEFAULT_AUDIO_NAME
    return candidate


def list_audio_choices() -> list[str]:
    choices: dict[str, Path] = {}
    for directory in audio_search_dirs():
        if not directory.exists() or not directory.is_dir():
            continue
        for path in directory.glob("*.wav"):
            if path.is_file():
                choices.setdefault(path.name, path)
    names = sorted(choices.keys(), key=str.lower)
    if DEFAULT_AUDIO_NAME in names:
        names.remove(DEFAULT_AUDIO_NAME)
    return [DEFAULT_AUDIO_NAME] + names if DEFAULT_AUDIO_NAME in choices else names


def find_audio_file(name: str) -> Path | None:
    filename = safe_audio_name(name)
    for directory in audio_search_dirs():
        candidate = directory / filename
        if candidate.exists() and candidate.is_file():
            return candidate
    return None


def import_custom_audio(source: Path) -> str:
    source = source.resolve(strict=True)
    if source.suffix.lower() != ".wav":
        raise ValueError("Only WAV audio files are supported.")
    inspect_wav(source)
    USER_AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    destination = USER_AUDIO_DIR / source.name
    if source == destination.resolve():
        return destination.name
    for attempt in range(100):
        candidate = destination if attempt == 0 else destination.with_name(f"{source.stem}-{attempt}{source.suffix}")
        try:
            copy_validated_audio(source, candidate)
            return candidate.name
        except FileExistsError:
            continue
    raise ValueError("Too many imported sounds with this name.")


def active_endpoints(config: dict) -> list[tuple[int, dict]]:
    result: list[tuple[int, dict]] = []
    for index, endpoint in enumerate(normalize_endpoints(config)):
        url = safe_string(endpoint.get("endpoint"))
        if endpoint.get("enabled", True) and url and endpoint_url_allowed(url) and endpoint_has_credentials(endpoint):
            result.append((index, endpoint))
    return result


def monitoring_idle_status(config: dict, *, connection_test_running: bool = False) -> str:
    """Return an actionable reason when no transport worker can be started."""
    if connection_test_running:
        return "Connection test in progress; monitoring will resume automatically."
    if not bool(config.get("enabled", True)):
        return "Monitoring is disabled in Settings."

    endpoints = normalize_endpoints(config)
    enabled = [(index, endpoint) for index, endpoint in enumerate(endpoints) if endpoint.get("enabled", True)]
    if not enabled:
        return "Monitoring is waiting: enable at least one PBX profile."

    for index, endpoint in enabled:
        name = safe_string(endpoint.get("name")) or f"PBX {index + 1}"
        url = safe_string(endpoint.get("endpoint"))
        if not url:
            return f"Monitoring is waiting: enter the PBX address for {name}."
        if not endpoint_url_allowed(url):
            return f"Monitoring is waiting: correct the PBX address for {name}."
        if not safe_string(endpoint.get("username")):
            return f"Monitoring is waiting: enter the desktop username for {name}."
        if not unprotect_secret(endpoint.get("password", "")):
            return f"Monitoring is waiting: enter the desktop password for {name}."
    return "Starting PBX monitoring..."


def default_config() -> dict:
    return {
        "schema_version": 2,
        "auto_update_enabled": False,
        "update_channel": "stable",
        "update_policy": {"enabled": False},
        "trusted_signers": [],
        "retention_days": 30,
        "audio_sound": DEFAULT_AUDIO_NAME,
        "audio_muted": False,
        "chime_enabled": True,
        "announcement_tts_enabled": True,
        "announcement_tts_voice": DEFAULT_VOICE,
        "endpoint": "",
        "enabled": True,
        "endpoints": [blank_endpoint(index) for index in range(MAX_ENDPOINTS)],
        "last_update_check_ts": 0.0,
        "last_update_commit": "",
        "last_update_error": "",
        "last_update_release_id": "",
        "last_update_release_name": "",
        "last_update_release_tag": "",
        "pending_update_release_id": "",
        "startup_enabled": True,
        "username": "",
        "password": "",
        "last_event_id": "",
        "last_fingerprint": "",
    }


def load_config() -> dict:
    loaded: dict = {}
    try:
        if CONFIG_PATH.exists():
            if CONFIG_PATH.stat().st_size > 1024 * 1024:
                raise ValueError("Saved settings exceed the safety limit")
            with CONFIG_PATH.open("r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if not isinstance(loaded, dict):
                raise ValueError("Saved settings must be a JSON object")
    except (OSError, ValueError) as exc:
        # Refuse to silently replace the only copy with empty defaults.
        raise ValueError(f"Cannot load settings. Restore or repair {CONFIG_PATH.name}: {exc}") from exc
    version = loaded.get("schema_version", 1)
    if type(version) is not int or version not in {1, 2}:
        raise ValueError("Settings use an unsupported schema version; refusing to overwrite them.")
    for key in ("enabled", "startup_enabled", "auto_update_enabled", "announcement_tts_enabled", "audio_muted", "chime_enabled"):
        if key in loaded and type(loaded[key]) is not bool:
            raise ValueError(f"Saved {key} must be true or false.")
    if "endpoints" in loaded:
        if not isinstance(loaded["endpoints"], list) or len(loaded["endpoints"]) > MAX_ENDPOINTS:
            raise ValueError("Saved PBX profiles are invalid.")
        for profile in loaded["endpoints"]:
            if not isinstance(profile, dict):
                raise ValueError("Each PBX profile must be an object.")
            for key in ("enabled", "reconnect_automatically", "authenticated_images_enabled",
                        "live_paging_enabled", "live_paging_chime"):
                if key in profile and type(profile[key]) is not bool:
                    raise ValueError(f"Profile {key} must be true or false.")
    days = loaded.get("retention_days", 30)
    if type(days) is not int or not 1 <= days <= 3650:
        raise ValueError("History retention must be between 1 and 3650 days.")
    loaded["schema_version"] = 2
    machine_path = Path(sys.executable).resolve().parent / "installation-defaults.json"
    if getattr(sys, "frozen", False) and machine_path.is_file():
        try:
            defaults = json.loads(machine_path.read_text(encoding="utf-8"))
            for key in ("startup_enabled", "auto_update_enabled"):
                if isinstance(defaults.get(key), bool):
                    loaded.setdefault(key, defaults[key])
        except (OSError, ValueError, AttributeError):
            log("Machine installation defaults could not be read")
    cfg = normalize_config(loaded)
    changed = False
    for profile in cfg["endpoints"]:
        secret = profile.get("password", "")
        if secret and not secret.startswith(("cred:", "dpapi:")):
            # DPAPI migration changes no existing Credential Manager records; the
            # original file is preserved until the atomic replacement succeeds.
            profile["password"] = protect_secret(unprotect_secret(secret))
            changed = True
    if changed:
        cfg = normalize_config(cfg)
        save_config(cfg)
    return cfg


def save_config(config: dict) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            dir=CONFIG_DIR,
            prefix="settings_",
            suffix=".tmp",
            delete=False,
            encoding="utf-8",
        ) as fh:
            temp_path = Path(fh.name)
            json.dump(config, fh, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
            temp_path = Path(fh.name)
        temp_path.replace(CONFIG_PATH)
    finally:
        if temp_path is not None and temp_path.exists():
            try:
                temp_path.unlink()
            except OSError:
                pass


def notify_existing_instance(show_settings: bool) -> bool:
    return sll_ipc.send(CONFIG_DIR, "SHOW_SETTINGS" if show_settings else "PING", unprotect_secret)


def normalize_key(key: object) -> str:
    return re.sub(r"[^a-z0-9]", "", str(key).lower())


def safe_string(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float, bool)):
        return str(value)
    try:
        return json.dumps(value, ensure_ascii=False)
    except TypeError:
        return str(value)


def parse_release_version(value: object):
    return sll_updates.parse_version(value)


def compare_release_versions(candidate: object, current: object | None = None) -> int | None:
    return sll_updates.compare_versions(candidate, APP_VERSION if current is None else current)


def trusted_github_download_url(value: object) -> bool:
    return sll_updates.trusted_download_url(value, GITHUB_OWNER, GITHUB_REPO)


def lookup(obj: object, keys: set[str]) -> object | None:
    if isinstance(obj, dict):
        for key, value in obj.items():
            if normalize_key(key) in keys and value not in (None, ""):
                return value
    return None


def lookup_preferred(obj: object, keys: tuple[str, ...]) -> object | None:
    if isinstance(obj, dict):
        normalized = {normalize_key(key): value for key, value in obj.items()}
        for key in keys:
            value = normalized.get(normalize_key(key))
            if value not in (None, ""):
                return value
    return None


def lookup_object(obj: object, keys: set[str]) -> object | None:
    if isinstance(obj, dict):
        for key, value in obj.items():
            if normalize_key(key) in keys and isinstance(value, (dict, list)):
                return value
    return None


def first_http_url(text: str) -> str:
    match = re.search(r"https?://[^\s\"'<>]+", text or "", re.IGNORECASE)
    return match.group(0) if match else ""


def extract_xml_text(payload: str) -> str:
    if not payload:
        return ""
    xml_match = re.search(r"(<\?xml[\s\S]+)$", payload.strip(), re.IGNORECASE)
    if xml_match:
        return xml_match.group(1).strip()
    yealink_match = re.search(r"(<Yealink[\s\S]+)$", payload.strip(), re.IGNORECASE)
    if yealink_match:
        return yealink_match.group(1).strip()
    if payload.lstrip().startswith("<"):
        return payload.strip()
    return ""


def strip_namespace(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


@dataclass
class PhonePayload:
    screen_type: str = ""
    title: str = ""
    text: str = ""
    prompt: str = ""
    image_url: str = ""
    softkeys: list[str] = field(default_factory=list)


def parse_yealink_payload(xml_text: str) -> PhonePayload:
    phone = PhonePayload()
    xml_body = extract_xml_text(xml_text)
    if not xml_body:
        return phone
    try:
        root = ET.fromstring(xml_body.encode("utf-8"))
    except (ET.ParseError, DefusedXmlException) as exc:
        log(f"yealink xml parse failed: {exc}")
        return phone

    phone.screen_type = strip_namespace(root.tag)
    all_text_parts: list[str] = []
    for elem in root.iter():
        tag = normalize_key(strip_namespace(elem.tag))
        value = (elem.text or "").strip()
        if not value:
            continue
        if tag == "title" and not phone.title:
            phone.title = value
        elif tag in {"text", "message", "body"}:
            all_text_parts.append(value)
        elif tag == "prompt" and not phone.prompt:
            phone.prompt = value
        elif tag in {"image", "imageurl", "url"} and not phone.image_url:
            url = first_http_url(value) or value
            if url.lower().startswith(("http://", "https://")):
                phone.image_url = url
        elif tag in {"label", "softkey", "softkeylabel"}:
            phone.softkeys.append(value)

    if not all_text_parts:
        for elem in root.iter():
            value = (elem.text or "").strip()
            tag = normalize_key(strip_namespace(elem.tag))
            if value and tag not in {"title", "prompt", "label"}:
                all_text_parts.append(value)
    phone.text = "\n".join(dict.fromkeys(all_text_parts))
    if not phone.image_url:
        phone.image_url = first_http_url(xml_body)
    return phone


@dataclass
class AlertData:
    raw: object
    raw_text: str
    source_endpoint: str
    kind: str
    event: str
    title: str
    severity: str
    priority: str
    priority_label: str
    image_url: str
    xml_payload: str
    recipients: str
    timestamp: str
    area: str
    effective: str
    expires: str
    body: str
    description: str
    recent_events: str
    event_id: str
    fingerprint: str
    announcement_style: str = "standard"
    background_color: str = ""
    header_color: str = ""
    accent_color: str = ""
    text_color: str = ""
    test_only: bool = False
    incident_id: str = ""
    revision: int = 0
    action: str = "notify"
    language: str = "en"
    display_mode: str = ""
    stream_id: str = ""
    display_timeout_seconds: int | None = None
    display_expires_at: str = ""
    created_at: str = ""
    delivery_expires_at: str = ""
    response_incident_id: str = ""
    incident_kind: str = ""
    incident_sequence: int = 0
    incident_locale: str = ""
    sender: str = ""
    source_name: str = ""
    source_namespace: str = ""
    instructions: str = ""
    message_type: str = ""
    beep: bool = True
    desktop_audio: dict | None = None
    image_authentication: str = ""


def safe_hex_color(value: object) -> str:
    color = safe_string(value)
    return color.lower() if re.fullmatch(r"#[0-9a-fA-F]{6}", color) else ""


def bounded_text(value: object, limit: int) -> str:
    text = safe_string(value)
    return text[:limit]


def format_recent_events(value: object) -> str:
    if not value:
        return ""
    if isinstance(value, list):
        lines = []
        for item in value[:10]:
            if isinstance(item, dict):
                title = safe_string(lookup(item, TITLE_KEYS)) or safe_string(item.get("title", ""))
                sev = safe_string(lookup(item, SEVERITY_KEYS))
                stamp = safe_string(lookup(item, TIMESTAMP_KEYS))
                parts = [part for part in (stamp, sev, title) if part]
                lines.append(" | ".join(parts) if parts else safe_string(item))
            else:
                lines.append(safe_string(item))
        return "\n".join(lines)
    return safe_string(value)


def extract_alert(data: object, raw_text: str) -> AlertData:
    source = lookup_object(data, LATEST_OBJECT_KEYS) or data
    if isinstance(source, list) and source:
        source = source[0]

    xml_value = lookup(source, XML_KEYS)
    xml_payload = safe_string(xml_value)
    if not xml_payload and raw_text.lstrip().startswith("<"):
        xml_payload = raw_text

    phone = parse_yealink_payload(xml_payload)
    kind = bounded_text(lookup(source, KIND_KEYS), 40)
    event = bounded_text(lookup(source, EVENT_KEYS), 160)
    title = bounded_text(lookup_preferred(source, ("title",)), 160) or event or bounded_text(phone.title, 160)
    severity = bounded_text(lookup(source, SEVERITY_KEYS), 80)
    priority = bounded_text(lookup(source, PRIORITY_KEYS), 40)
    priority_label = bounded_text(lookup(source, PRIORITY_LABEL_KEYS), 80)
    image_url = safe_string(lookup(source, IMAGE_KEYS)) or phone.image_url
    recipients = bounded_text(lookup(source, RECIPIENT_KEYS), 1000)
    timestamp = bounded_text(lookup(source, TIMESTAMP_KEYS), 100)
    area = bounded_text(lookup(source, AREA_KEYS), 500)
    effective = bounded_text(lookup(source, EFFECTIVE_KEYS), 100)
    expires = bounded_text(lookup(source, EXPIRES_KEYS), 100)
    # The PBX contract intentionally prefers message over compatibility aliases.
    body = bounded_text(lookup_preferred(source, ("message", "body", "text", "description", "desc")), 131072)
    description = bounded_text(lookup_preferred(source, ("description", "message", "body", "text", "desc")), 131072)
    event_id = safe_string(lookup(source, EVENT_ID_KEYS))
    recent_events = format_recent_events(lookup(data, RECENT_EVENT_KEYS))

    presentation = source.get("presentation") if isinstance(source, dict) else None
    if not isinstance(presentation, dict):
        presentation = {}
    announcement_style = bounded_text(
        presentation.get("style") or (source.get("announcement_style") if isinstance(source, dict) else ""), 40
    ) or "standard"
    background_color = safe_hex_color(
        presentation.get("background_color") or (source.get("background_color") if isinstance(source, dict) else "")
    )
    header_color = safe_hex_color(
        presentation.get("header_color") or (source.get("header_color") if isinstance(source, dict) else "")
    )
    accent_color = safe_hex_color(
        presentation.get("accent_color") or (source.get("accent_color") if isinstance(source, dict) else "")
    )
    text_color = safe_hex_color(
        presentation.get("text_color") or (source.get("text_color") if isinstance(source, dict) else "")
    )

    if not kind:
        normalized_title_event = normalize_key(f"{title} {event}")
        kind = "announcement" if "announcement" in normalized_title_event else "alert"
    if not body:
        body = description or bounded_text(phone.text, 131072)
    if not description:
        description = body
    if not title and phone.text:
        title = phone.text.splitlines()[0][:80]
    if not title:
        title = "Southland Labs Mass Notify"

    test_only = is_test(source)
    response_id = response_incident(source)
    # Server incident operations are independent announcements. Their sequence
    # must never drive the legacy revision/cancellation mechanism.
    incident = source["incident"] if response_id else {}
    if incident:
        severity = incident["severity"]

    fingerprint_source = "|".join(
        [
            event_id,
            kind,
            timestamp,
            event,
            title,
            severity,
            priority,
            priority_label,
            image_url,
            area,
            effective,
            expires,
            body,
            description,
            xml_payload,
            raw_text[:4000],
        ]
    )
    fingerprint = hashlib.sha256(fingerprint_source.encode("utf-8", errors="ignore")).hexdigest()

    directive = desktop_audio(source["desktop_audio"]) if isinstance(source, dict) and "desktop_audio" in source else None
    return AlertData(
        raw=data,
        raw_text=raw_text,
        source_endpoint="",
        kind=kind,
        event=event,
        title=title,
        severity=severity,
        priority=priority,
        priority_label=priority_label,
        image_url=image_url,
        xml_payload=xml_payload,
        recipients=recipients,
        timestamp=timestamp,
        area=area,
        effective=effective,
        expires=expires,
        body=body,
        description=description,
        recent_events=recent_events,
        event_id=event_id,
        fingerprint=fingerprint,
        announcement_style=announcement_style,
        background_color=background_color,
        header_color=header_color,
        accent_color=accent_color,
        text_color=text_color,
        test_only=test_only,
        incident_id=safe_string(source.get("incident_id", "")) if isinstance(source, dict) else "",
        revision=source.get("revision", 0) if isinstance(source, dict) else 0,
        action=source.get("action", "notify") if isinstance(source, dict) else "notify",
        language=safe_string(source.get("language", "en")) if isinstance(source, dict) else "en",
        display_mode=safe_string(presentation.get("mode", "")),
        display_timeout_seconds=source.get("display_timeout_seconds") if isinstance(source, dict) else None,
        display_expires_at=safe_string(source.get("display_expires_at", "")) if isinstance(source, dict) else "",
        created_at=safe_string(source.get("created_at", "")) if isinstance(source, dict) else "",
        response_incident_id=response_id,
        incident_kind=incident.get("kind", ""),
        incident_sequence=incident.get("sequence", 0),
        incident_locale=incident_locale(incident.get("language_variant")),
        sender=bounded_text(source.get("sender", ""), 80) if isinstance(source, dict) else "",
        instructions=bounded_text(source.get("instructions", ""), 131072) if isinstance(source, dict) else "",
        message_type=bounded_text(source.get("message_type", ""), 80) if isinstance(source, dict) else "",
        desktop_audio=directive,
        beep=directive["tone"] if directive else wants_beep(source.get("beep", True)) if isinstance(source, dict) else True,
        image_authentication=safe_string(source.get("image_authentication", "")) if isinstance(source, dict) else "",
    )


class ApiError(Exception):
    pass


class UnauthorizedError(ApiError):
    pass


class TlsRequiredError(ApiError):
    pass


class RateLimitedError(ApiError):
    def __init__(self, message: str, retry_after: float = 60):
        super().__init__(message)
        self.retry_after = min(86400.0, max(1.0, retry_after))


class StreamCapacityError(RateLimitedError):
    """Only the SSE worker pool is full; normal desktop polling is permitted."""


class ServiceUnavailableError(RateLimitedError):
    pass


class ReceiptRejectedError(ApiError):
    """An exact event was rejected permanently; preserve it for review."""


def retry_after_seconds(value: object, *, now: float | None = None, default: float = 60) -> float:
    try:
        delay = float(value)
        if not (0 <= delay < float("inf")):
            raise ValueError("Invalid retry delay")
    except (ValueError, TypeError):
        try:
            delay = parsedate_to_datetime(str(value)).timestamp() - (time.time() if now is None else now)
        except (ValueError, TypeError, OverflowError):
            delay = default
    return min(86400.0, max(1.0, delay))


class StreamProtocolError(ApiError):
    pass


class ResponseTooLargeError(ApiError):
    pass


def request_origin(url: str) -> tuple[str, str, int | None]:
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port
    if port is None:
        port = 443 if scheme == "https" else 80 if scheme == "http" else None
    return scheme, host, port


class HttpSchemeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new_scheme = urlparse(newurl).scheme.lower()
        if new_scheme not in {"http", "https"}:
            raise urllib.error.HTTPError(req.full_url, code, "Redirected to a non-HTTP URL", headers, fp)
        if urlparse(req.full_url).scheme.lower() == "https" and urlparse(newurl).scheme.lower() != "https":
            raise urllib.error.HTTPError(
                req.full_url,
                code,
                "Endpoint attempted an HTTPS downgrade; request blocked",
                headers,
                fp,
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class SameOriginRedirectHandler(HttpSchemeRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            destination = urlparse(newurl)
            allowed = (destination.username is None and destination.password is None
                       and request_origin(req.full_url) == request_origin(newurl))
        except ValueError:
            allowed = False
        if not allowed:
            raise urllib.error.HTTPError(
                req.full_url,
                code,
                "Endpoint redirected to a different origin; request blocked to protect credentials",
                headers,
                fp,
            )
        if req.has_header("Authorization") and urlparse(req.full_url).path == paging.PAGE_PATH:
            raise urllib.error.HTTPError(req.full_url, code, "Live audio redirects are blocked", headers, fp)
        if req.has_header("Authorization") and urlparse(req.full_url).path == "/api/sipnotify/desktop/media":
            raise urllib.error.HTTPError(req.full_url, code,
                "Authenticated desktop media redirects are blocked", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def response_socket(response):
    """Keep the actual socket alive while a watchdog may need to interrupt its read."""
    for candidate in (
        getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None),
        getattr(getattr(response, "fp", None), "_sock", None),
    ):
        if candidate is not None:
            return candidate
    return None


def shutdown_socket(sock) -> None:
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except (OSError, AttributeError):
            pass


class SocketDeadline:
    """Absolute read deadline; incoming partial bytes cannot extend it.

    Renewals update one deadline without creating a thread per SSE line. The one
    active timer either interrupts the socket or reschedules for the renewed time.
    Cancellation and expiry serialize so a canceled timer cannot shut down a socket.
    """
    def __init__(self, sock, seconds: float, *, deadline=None, message="Response deadline exceeded"):
        self.sock = sock
        self.message = message
        self.deadline = time.monotonic() + seconds if deadline is None else deadline
        self.lock = threading.Lock()
        self.cancelled = False
        self.expired = False
        self.timer = None
        if sock is not None:
            self._schedule(seconds)

    def _schedule(self, seconds: float) -> None:
        self.timer = threading.Timer(max(0.001, seconds), self._expire)
        self.timer.daemon = True
        self.timer.name = "PBXResponseDeadline"
        self.timer.start()

    def _expire(self) -> None:
        with self.lock:
            if self.cancelled:
                return
            remaining = self.deadline - time.monotonic()
            if remaining > 0:
                self._schedule(remaining)
                return
            self.expired = True
            shutdown_socket(self.sock)

    def renew(self, deadline: float) -> None:
        with self.lock:
            if not self.cancelled and not self.expired:
                self.deadline = deadline

    def cancel(self) -> None:
        with self.lock:
            self.cancelled = True
            if self.timer is not None:
                self.timer.cancel()
            self.sock = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.cancel()
        if self.expired:
            raise TimeoutError(self.message) from exc


class InterruptibleTLSReader(io.RawIOBase):
    """Bound an idle Windows SSL read without losing partial HTTP/SSE frames.

    Winsock shutdown alone can leave SSL_read waiting for the full heartbeat
    timeout. Retry short reads below BufferedReader, where no parsed bytes or
    HTTP chunk boundaries can be lost. Keep the original socket file alive.
    """
    def __init__(self, sock, source):
        super().__init__()
        self._sock = sock
        self.source = source

    def readable(self):
        return True

    def readinto(self, buffer):
        sock = self._sock
        timeout = sock.gettimeout()
        if not timeout or timeout <= .15:
            return sock.read(len(buffer), buffer)
        deadline = time.monotonic() + timeout
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("HTTPS read timed out.")
                sock.settimeout(min(.15, remaining))
                try:
                    # SSLSocket.read always requires a live TLS session.
                    return sock.read(len(buffer), buffer)
                except TimeoutError:
                    continue
        finally:
            sock.settimeout(timeout)

    def close(self):
        try:
            self.source.close()
        finally:
            super().close()


class InterruptibleHTTPSResponse(http.client.HTTPResponse):
    def __init__(self, sock, *args, **kwargs):
        super().__init__(sock, *args, **kwargs)
        if isinstance(sock, ssl.SSLSocket):
            self.fp = io.BufferedReader(InterruptibleTLSReader(sock, self.fp))


class DeadlineHTTPSConnection(http.client.HTTPSConnection):
    response_class = InterruptibleHTTPSResponse

    def getresponse(self):
        seconds = self.timeout if isinstance(self.timeout, (float, int)) else SSE_CONNECT_TIMEOUT_SECONDS
        response = None
        try:
            with SocketDeadline(self.sock, seconds, message="HTTPS response headers exceeded their deadline"):
                response = super().getresponse()
            return response
        except BaseException:
            if response is not None:
                response.close()
            self.close()
            raise


class DeadlineHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, request):
        # The inherited handler creates the standard verified TLS context.
        return self.do_open(DeadlineHTTPSConnection, request, context=self._context)


def build_http_opener(*, same_origin: bool = False):
    handlers: list[object] = [SameOriginRedirectHandler() if same_origin else HttpSchemeRedirectHandler(),
                             DeadlineHTTPSHandler()]
    return urllib.request.build_opener(*handlers)


def open_http_request(
    request: urllib.request.Request,
    timeout: int,
    *,
    same_origin: bool = False,
):
    opener = build_http_opener(same_origin=same_origin)
    return opener.open(request, timeout=timeout)


def raise_http_status(exc: urllib.error.HTTPError, *, stream_request: bool = False) -> None:
    stream_capacity = False
    try:
        if stream_request and exc.code == 429:
            # The PBX distinguishes streaming-worker capacity from normal API
            # throttling. Inspect only this bounded body on the SSE endpoint;
            # other routes must continue to honor their Retry-After delay.
            try:
                error_socket = response_socket(exc) or response_socket(getattr(exc, "fp", None))
                with SocketDeadline(error_socket, 2, message="Stream error response exceeded its deadline"):
                    body = exc.read(4097)
                if len(body) <= 4096:
                    details = json.loads(body.decode("utf-8"))
                    stream_capacity = (isinstance(details, dict) and details.get("ok") is False
                                       and details.get("error") == "stream_capacity_reached")
            except (OSError, ValueError, TypeError, RecursionError):
                pass  # Ambiguous failures retain the normal rate-limit delay.
    finally:
        exc.close()
    if exc.code == 401:
        raise UnauthorizedError("Authentication failed. Review the desktop username and password.") from exc
    if exc.code == 426:
        raise TlsRequiredError("HTTPS is required by the PBX.") from exc
    if exc.code == 429:
        delay = retry_after_seconds(exc.headers.get("Retry-After"))
        if stream_capacity:
            raise StreamCapacityError("PBX streaming capacity is full; using live polling.", delay) from exc
        raise RateLimitedError("PBX request limit reached; waiting before retrying.", delay) from exc
    if exc.code == 503:
        raise ServiceUnavailableError("The PBX desktop notification service is unavailable.",
                                      retry_after_seconds(exc.headers.get("Retry-After"), default=15)) from exc
    raise ApiError(f"HTTP {exc.code}: {exc.reason}") from exc


def endpoint_auth_headers(endpoint_cfg: dict) -> dict[str, str]:
    username = safe_string(endpoint_cfg.get("username"))
    password = unprotect_secret(endpoint_cfg.get("password", ""))
    if not username or not password:
        return {}
    if ":" in username or any(ord(char) < 32 or ord(char) == 127 for char in username):
        raise ApiError("Desktop username contains an unsupported character.")
    raw = f"{username}:{password}".encode("utf-8")
    headers = {"Authorization": "Basic " + base64.b64encode(raw).decode("ascii")}
    # Only an in-memory transport can grant capability. Never trust a saved flag alone.
    listener = endpoint_cfg.get("_live_listener")
    if listener and listener.paging_is_current() and listener.paging_namespace == profile_namespace(endpoint_cfg):
        headers["X-SLS-Live-Paging"] = "1"
    return headers


def fetch_page_chunk(endpoint_cfg, session, offset):
    key = session.page.page_id
    paging.validate_request(key, offset)
    url = normalize_pbx_address(endpoint_cfg["endpoint"]) + paging.PAGE_PATH
    headers = {**endpoint_auth_headers(endpoint_cfg), **desktop_client_headers(),
               "Accept": "application/json", "Cache-Control": "no-store",
               "User-Agent": f"{APP_SHORT_NAME}/{APP_VERSION}"}
    if "X-SLS-Live-Paging" not in headers or not session.current():
        raise paging.PageUnavailable()
    request = urllib.request.Request(url + "?" + urlencode({"page_id": key, "offset": offset}),
                                     headers=headers)

    class PageConnection(DeadlineHTTPSConnection):
        def connect(self):
            super().connect()
            sock = self.sock
            session.attach(lambda: shutdown_socket(sock))
            if not session.current():
                self.close()
                raise paging.PageUnavailable()

    class PageHandler(DeadlineHTTPSHandler):
        def https_open(self, req):
            return self.do_open(PageConnection, req, context=self._context)

    opener = urllib.request.build_opener(SameOriginRedirectHandler(), PageHandler())
    try:
        with opener.open(request, timeout=5) as response:
            if response.status != 200 or response.geturl() != request.full_url:
                raise paging.PageUnavailable()
            sock = response_socket(response)
            with SocketDeadline(sock, 5):
                raw = response.read(paging.MAX_RESPONSE + 1)
            if len(raw) > paging.MAX_RESPONSE:
                raise paging.PageUnavailable()
            return json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            if exc.code in (401, 403):
                raise paging.PageDenied() from None
            if exc.code in (429, 503):
                raise paging.PageBackoff(retry_after_seconds(exc.headers.get("Retry-After"),
                                          default=60 if exc.code == 429 else 15)) from None
            if exc.code < 500:
                raise paging.PageUnavailable() from None
            raise ApiError("Live page temporarily unavailable.") from None
        finally:
            exc.close()
    finally:
        session.attach(None)


def send_receipt_ack(endpoint_cfg: dict, event_id: str) -> None:
    event_id = validate_id(event_id, optional=False)
    url = normalize_pbx_address(endpoint_cfg.get("endpoint", "")) + PBX_ACK_PATH
    request = urllib.request.Request(url, data=json.dumps({"event_id": event_id}, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json",
                 "User-Agent": f"{APP_SHORT_NAME}/{APP_VERSION}", **endpoint_auth_headers(endpoint_cfg),
                 **desktop_client_headers()}, method="POST")
    try:
        with open_http_request(request, timeout=10, same_origin=True) as response:
            with SocketDeadline(response_socket(response), 10):
                body = response.read(16 * 1024 + 1)
    except urllib.error.HTTPError as exc:
        if exc.code in {400, 403, 404, 410, 422}:
            status = exc.code
            exc.close()
            raise ReceiptRejectedError(f"PBX rejected the event receipt (HTTP {status}); administrator review required.") from exc
        raise_http_status(exc)
    if len(body) > 16 * 1024:
        raise StreamProtocolError("Receipt response exceeds the size limit")
    data = json.loads(body.decode("utf-8"))
    if not isinstance(data, dict) or data.get("ok") is not True or data.get("event_id") != event_id:
        raise StreamProtocolError("PBX did not confirm the notification receipt")


def desktop_client_headers() -> dict[str, str]:
    """Report the version bundled with this app and its desktop wire contracts."""
    return {
        "X-SLS-Client-Version": APP_VERSION,
        "X-SLS-Payload-Schema": "1",
        "X-SLS-SSE-Protocol": "2",
    }


def alert_expiry(alert: AlertData) -> float | None:
    return notification_expiry(asdict(alert))


def fetch_endpoint(
    endpoint: str,
    auth_headers: dict[str, str] | None = None,
    *, include_server_time: bool = False, response_headers: dict | None = None,
):
    headers = {
        "Accept": "application/json",
        "Cache-Control": "no-cache",
        "User-Agent": f"{APP_SHORT_NAME}/{APP_VERSION}",
    }
    headers.update(auth_headers or {})
    if any(key.lower() == "authorization" and value for key, value in headers.items()):
        headers.update(desktop_client_headers())
    request = urllib.request.Request(endpoint, headers=headers, method="GET")
    opener = build_http_opener(same_origin=True)
    try:
        with opener.open(request, timeout=10) as response:
            content_type = response.headers.get("Content-Type", "")
            server_date = response.headers.get("Date", "")
            if response_headers is not None:
                etag = response.headers.get("ETag", "")
                if re.fullmatch(r'"sls-feed-v1-[0-9a-f]{64}"', etag):
                    response_headers["ETag"] = etag
            with SocketDeadline(response_socket(response), 10):
                raw_bytes = response.read(1024 * 1024 + 1)
    except urllib.error.HTTPError as exc:
        raise_http_status(exc)
    except urllib.error.URLError as exc:
        raise ApiError(str(exc.reason)) from exc
    except TimeoutError as exc:
        raise ApiError("Request timed out") from exc

    if len(raw_bytes) > 1024 * 1024:
        raise ResponseTooLargeError("PBX response exceeded the safety limit")
    raw_text = raw_bytes.decode("utf-8", errors="replace")
    if "json" not in content_type.lower() and not raw_text.lstrip().startswith(("{", "[")):
        raise ApiError("PBX reconciliation response was not JSON")
    try:
        data = json.loads(raw_text)
        if include_server_time:
            # Use the PBX's clock, not the workstation's potentially skewed clock.
            try:
                server_time = parsedate_to_datetime(server_date).timestamp()
            except (ValueError, TypeError, OverflowError) as exc:
                raise StreamProtocolError("Live polling requires a valid HTTP Date header.") from exc
            return data, raw_text, server_time
        return data, raw_text
    except json.JSONDecodeError as exc:
        raise ApiError("PBX returned invalid JSON") from exc


@dataclass
class SseEvent:
    name: str
    data: str
    event_id: str
    retry_ms: int | None = None
    explicit_id: bool = False


def iter_sse_events(response, *, on_activity=None, stop_event: threading.Event | None = None,
                    emit_heartbeats: bool = False):
    event_name = ""
    event_id = ""
    data_lines: list[str] = []
    retry_ms: int | None = None
    event_bytes = 0
    explicit_id = False

    def dispatch():
        nonlocal event_name, data_lines, retry_ms, event_bytes, explicit_id
        if not data_lines:
            # A block with only SSE control fields does not make those fields
            # explicit on the next data event. Keep event_id as the inherited
            # stream cursor, but reset the per-event metadata.
            event_name = ""
            event_bytes = 0
            explicit_id = False
            return None
        event = SseEvent(event_name or "message", "\n".join(data_lines),
                         "" if event_name == "live_paging" else event_id, retry_ms,
                         explicit_id and event_name != "live_paging")
        event_name = ""
        data_lines = []
        retry_ms = None
        event_bytes = 0
        explicit_id = False
        return event

    while stop_event is None or not stop_event.is_set():
        raw_line = response.readline(SSE_MAX_LINE_BYTES + 1)
        if not raw_line:
            pending = dispatch()
            if pending is not None:
                yield pending
            return
        if len(raw_line) > SSE_MAX_LINE_BYTES:
            raise StreamProtocolError("SSE line exceeded the client safety limit.")
        if on_activity is not None and raw_line.endswith(b"\n"):
            on_activity()
        line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
        if not line:
            pending = dispatch()
            if pending is not None:
                yield pending
            continue
        if line.startswith(":"):
            if emit_heartbeats and line[1:].strip():
                yield SseEvent("_heartbeat", "", event_id)
            continue
        field, separator, value = line.partition(":")
        if separator and value.startswith(" "):
            value = value[1:]
        if field == "event":
            event_name = value
        elif field == "data":
            event_bytes += len(raw_line)
            if event_bytes > SSE_MAX_EVENT_BYTES:
                raise StreamProtocolError("SSE event exceeded the client safety limit.")
            data_lines.append(value)
        elif field == "id" and "\x00" not in value:
            event_id = validate_id(value)
            explicit_id = True
        elif field == "retry" and value.isascii() and value.isdecimal():
            # SSE permits ASCII decimal digits. Bound conversion before int()
            # so a legal-sized line cannot exceed Python's integer digit limit.
            digits = value.lstrip("0") or "0"
            retry_ms = 60_000 if len(digits) > 5 else min(int(digits), 60_000)


def set_stream_read_timeout(response, timeout: int) -> None:
    """Apply a read timeout after HTTP headers arrive without lengthening authentication."""
    sock = response_socket(response)
    if sock is not None and hasattr(sock, "settimeout"):
        sock.settimeout(timeout)


def open_sse_response(
    endpoint_cfg: dict,
    *,
    timeout: int = SSE_CONNECT_TIMEOUT_SECONDS,
    read_timeout: int = SSE_READ_TIMEOUT_SECONDS,
    last_event_id: str = "",
):
    if not endpoint_has_credentials(endpoint_cfg):
        raise ApiError("Desktop username and password are required.")
    url = pbx_live_url(endpoint_cfg)
    if urlparse(url).scheme.lower() != "https":
        raise TlsRequiredError("Live authenticated handshake requires HTTPS.")
    headers = {
        "Accept": "text/event-stream",
        "Cache-Control": "no-cache",
        "User-Agent": f"{APP_SHORT_NAME}/{APP_VERSION}",
        **endpoint_auth_headers(endpoint_cfg),
        **desktop_client_headers(),
    }
    # Only a planned, healthy stream renewal may continue its current cursor.
    # Startup, sleep and genuine disconnection always start at the live edge.
    if last_event_id:
        # HTTP writes header strings as Latin-1; preserve the server's opaque
        # UTF-8 identifier bytes instead of rewriting or rejecting Unicode IDs.
        headers["Last-Event-ID"] = validate_id(last_event_id, optional=False).encode("utf-8").decode("latin-1")
    request = urllib.request.Request(url, headers=headers, method="GET")
    opener = build_http_opener(same_origin=True)
    try:
        response = opener.open(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        raise_http_status(exc, stream_request=True)
    except urllib.error.URLError as exc:
        raise ApiError(str(exc.reason)) from exc
    except TimeoutError as exc:
        raise ApiError("Live handshake timed out.") from exc
    content_type = response.headers.get("Content-Type", "").lower()
    if "text/event-stream" not in content_type:
        response.close()
        raise StreamProtocolError("PBX did not return an event-stream response.")
    set_stream_read_timeout(response, min(read_timeout, SSE_TEST_TIMEOUT_SECONDS))
    return response


def ensure_api_ok(data: object) -> None:
    if isinstance(data, dict) and data.get("ok") is False:
        message = safe_string(data.get("error") or data.get("message") or "API returned ok=false")
        raise ApiError(message)


def resolve_image_url(image_url: str, endpoint: str) -> str:
    image_url = safe_string(image_url)
    if not image_url:
        return ""

    parsed = urlparse(image_url)
    base = urlparse(endpoint)
    if parsed.scheme and parsed.netloc:
        return image_url
    if not base.scheme or not base.netloc:
        return image_url

    if image_url.startswith("//"):
        return f"{base.scheme}:{image_url}"
    if parsed.scheme and not parsed.netloc and parsed.path.startswith("/"):
        suffix = parsed.path
        if parsed.query:
            suffix += f"?{parsed.query}"
        if parsed.fragment:
            suffix += f"#{parsed.fragment}"
        return f"{base.scheme}://{base.netloc}{suffix}"
    if image_url.startswith("/"):
        return f"{base.scheme}://{base.netloc}{image_url}"
    return urljoin(endpoint, image_url)


def normalize_alert_urls(alert: AlertData, endpoint: str) -> None:
    alert.source_endpoint = endpoint
    if not alert.image_url:
        return
    try:
        image_url = resolve_image_url(alert.image_url, endpoint)
        parsed = urlparse(image_url)
        if (parsed.scheme == "https" and parsed.username is None and parsed.password is None
                and request_origin(image_url) == request_origin(endpoint)):
            alert.image_url = image_url
            return
    except ValueError:
        pass  # An unusable optional image must never block the written alert.
    alert.image_url = ""


def fetch_image_bytes(
    image_url: str,
    *,
    source_endpoint: str = "",
    endpoint_cfg: dict | None = None,
    event_id: str = "",
    image_authentication: str = "",
) -> bytes:
    parsed = urlparse(image_url)
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ApiError("Alert image URL must be HTTPS without embedded credentials")
    if source_endpoint and request_origin(image_url) != request_origin(source_endpoint):
        raise ApiError("Cross-origin alert media was blocked")
    headers = {
        "Accept": "image/png,image/gif,image/*,*/*",
        "User-Agent": f"{APP_SHORT_NAME}/{APP_VERSION}",
    }
    if image_authentication:
        if (image_authentication != "desktop_basic" or endpoint_cfg is None
                or endpoint_cfg.get("authenticated_images_enabled") is not True):
            raise ApiError("Authenticated alert images require the Labs option for this PBX.")
        if (request_origin(image_url) != request_origin(endpoint_cfg.get("endpoint", ""))
                or parsed.path != "/api/sipnotify/desktop/media" or parsed.fragment
                or parse_qs(parsed.query, keep_blank_values=True) != {"event_id": [validate_id(event_id, optional=False)]}):
            raise ApiError("Authenticated alert image does not match this PBX and exact event.")
        headers.update(endpoint_auth_headers(endpoint_cfg))
        if "Authorization" not in headers:
            raise ApiError("Desktop credentials are unavailable for this image.")
        headers.update(desktop_client_headers())
    request = urllib.request.Request(
        image_url,
        headers=headers,
        method="GET",
    )
    with open_http_request(
        request,
        timeout=8,
        same_origin=True,
    ) as response:
        with SocketDeadline(response_socket(response), 12):
            data = response.read(IMAGE_FETCH_LIMIT_BYTES + 1)
    if len(data) > IMAGE_FETCH_LIMIT_BYTES:
        raise ApiError("Image response was too large")
    return data


def fetch_latest_github_release(channel: str = "stable") -> dict | None:
    request = urllib.request.Request(GITHUB_RELEASES_URL, headers={
        "Accept": "application/vnd.github+json", "User-Agent": f"{APP_SHORT_NAME}/{APP_VERSION}",
        "X-GitHub-Api-Version": "2022-11-28"}, method="GET")
    with open_http_request(request, timeout=12, same_origin=True) as response:
        with SocketDeadline(response_socket(response), 12):
            raw_bytes = response.read(1024 * 512 + 1)
    if len(raw_bytes) > 1024 * 512:
        raise ApiError("Release metadata exceeds the size limit")
    return sll_updates.select_release(json.loads(raw_bytes.decode("utf-8")), APP_VERSION,
        channel=channel, owner=GITHUB_OWNER, repo=GITHUB_REPO)


def download_update_installer(release: dict) -> Path:
    return sll_updates.download_release(release, UPDATE_DIR, owner=GITHUB_OWNER,
        repo=GITHUB_REPO, user_agent=f"{APP_SHORT_NAME}/{APP_VERSION}")


def launch_update_installer(installer_path: Path, install_dir: Path | None = None) -> None:
    sll_updates.launch_update_installer(installer_path, install_dir)


def play_alert_sound(audio_name: str = DEFAULT_AUDIO_NAME) -> float:
    if winsound is None:
        raise RuntimeError("Windows sound output is unavailable")
    sound_path = find_audio_file(audio_name) or find_audio_file(DEFAULT_AUDIO_NAME)
    if sound_path is None:
        raise FileNotFoundError("No notification sound is available")
    info = inspect_wav(sound_path)
    winsound.PlaySound(str(sound_path), winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
    return info.seconds


class RawTextWindow:
    def __init__(self, root: Tk, title: str, content: str) -> None:
        self.window = Toplevel(root)
        self.window.title(title)
        self.window.geometry("780x520")
        icon = resource_path("favicon.ico")
        if icon.exists():
            try:
                self.window.iconbitmap(str(icon))
            except Exception:
                pass

        frame = ttk.Frame(self.window, padding=10)
        frame.pack(fill="both", expand=True)
        self.window.configure(bg=PAGE)
        text = Text(
            frame,
            wrap="word",
            font=("Consolas", 10),
            bg=FIELD,
            fg=INK,
            insertbackground=INK,
            insertwidth=2,
            cursor="xterm",
            selectbackground=SELECTION,
            selectforeground=INK,
            relief="flat",
            padx=10,
            pady=10,
            highlightthickness=1,
            highlightbackground=BORDER,
            highlightcolor=ACCENT,
        )
        scroll = ttk.Scrollbar(frame, orient="vertical", command=text.yview)
        text.configure(yscrollcommand=scroll.set)
        text.insert("1.0", content)
        text.configure(state="disabled")
        text.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        fit_window(self.window, (780, 520))


class FaultToast:
    WIDTH = 420
    HEIGHT = 150

    def __init__(self, app: "MassNotifyApp", message: str) -> None:
        import tkinter as tk

        self.app = app
        self.window = Toplevel(app.root)
        self.window.overrideredirect(True)
        self.window.configure(bg=SURFACE)
        try:
            self.window.attributes("-topmost", True)
        except Exception:
            pass

        self.window.withdraw()
        tk.Frame(self.window, bg=WARNING, width=5).pack(side="left", fill="y")
        body = tk.Frame(self.window, bg=SURFACE, padx=16, pady=12)
        body.pack(fill="both", expand=True)
        tk.Label(body, text="Southland Labs Mass Notify", bg=SURFACE, fg=INK,
                 font=("Segoe UI", 11, "bold"), anchor="w").pack(fill="x")
        self.message_label = tk.Label(body, text=message[:220] + ("…" if len(message) > 220 else ""),
                 bg=SURFACE, fg=INK, font=("Segoe UI", 10), justify="left", anchor="w")
        self.message_label.pack(fill="x", pady=(6, 10))
        footer = tk.Frame(body, bg=SURFACE)
        footer.pack(fill="x")
        for label, command in (("Settings", self._open_settings), ("Dismiss", self.hide)):
            tk.Button(footer, text=label, command=command, bg=RAISED, fg=INK,
                      activebackground=BORDER, activeforeground=INK, relief="flat",
                      padx=10, pady=4, font=("Segoe UI", 9)).pack(side="right", padx=(6, 0))
        self.window.bind("<Button-3>", lambda _event: self.hide())
        self._place()
        self.window.deiconify()
        self.window.after(FAULT_TOAST_VISIBLE_MS, self.hide)

    def _place(self) -> None:
        width, _height = fit_window(self.window, (self.WIDTH, self.HEIGHT), minimum=(280, 120), position="bottom_right")
        self.message_label.configure(wraplength=max(100, width-45))
        self.window.update_idletasks()
        fit_window(self.window, (width, max(self.HEIGHT, self.window.winfo_reqheight())),
                   minimum=(280, 120), position="bottom_right")

    def _open_settings(self, _event=None) -> None:
        self.hide()
        self.app.show_settings()

    def hide(self) -> None:
        if self.window.winfo_exists():
            self.window.destroy()


class LivePageWindow:
    """Transient, keyboard accessible and separate from the durable alert presenter."""
    def __init__(self, app, session):
        self.app = app
        self.session = session
        window = self.window = Toplevel(app.root)
        window.withdraw()
        window.title("Live page")
        window.configure(background=SURFACE)
        window.attributes("-topmost", True)
        frame = ttk.Frame(window, padding=(16, 12), style="Panel.TFrame")
        frame.pack(fill="both", expand=True)
        self.state = ttk.Label(frame, style="BadgeOn.TLabel")
        self.state.pack(anchor="w")
        self.stop_button = ttk.Button(frame, text="Stop this page", style="Accent.TButton",
                                      command=self.stop)
        self.stop_button.pack(side="bottom", anchor="e", pady=(12, 0))
        body = ttk.Frame(frame, style="Panel.TFrame")
        body.pack(fill="both", expand=True, pady=(8, 0))
        self.text = Text(body, wrap="word", height=5, width=42, takefocus=True, padx=8, pady=6,
                         font=("Segoe UI", 10), relief="flat", borderwidth=0)
        scroll = ttk.Scrollbar(body, orient="vertical", command=self.text.yview)
        self.text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.text.pack(side="left", fill="both", expand=True)
        self.text.tag_configure("group", font=("Segoe UI Semibold", 12), spacing3=4)
        self.text.tag_configure("pbx", foreground=ACCENT, spacing3=4)
        self.text.insert("end", session.page.title + "\n", "group")
        self.text.insert("end", endpoint_display_name(session.owner.index, session.owner.endpoint_cfg) + "\n", "pbx")
        self.text.insert("end", session.page.message)
        self.text.configure(state="disabled")
        self.text.bind("<Tab>", lambda event: (self.stop_button.focus_set(), "break")[1])
        self.stop_button.bind("<Return>", self.stop)
        window.bind("<Escape>", self.stop)
        window.protocol("WM_DELETE_WINDOW", self.stop)
        self.refresh()
        fit_window(window, minimum=(280, 180), position="top_right")
        window.deiconify()
        self.stop_button.focus_set()

    def refresh(self):
        status = self.session.error or ("Opening chime" if self.session.chime else
                                        "Playing" if self.session.playing else "Connecting")
        layout = (status, max(240, self.window.winfo_width() - 38))
        if getattr(self, "_layout", None) != layout:
            self.state.configure(text="LIVE PAGE   •   " + status, wraplength=layout[1])
            self._layout = layout

    def stop(self, _event=None):
        self.app.paging.stop(self.session)
        self.close()
        return "break"

    def close(self):
        if self.window.winfo_exists():
            self.window.destroy()
        if self.app.paging_window is self:
            self.app.paging_window = None


class SettingsWindow:
    def __init__(self, app: "MassNotifyApp") -> None:
        self.app = app
        self.window = Toplevel(app.root)
        self.window.title("Southland Labs Mass Notify — Settings")
        self._set_initial_geometry()
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        icon = resource_path("favicon.ico")
        if icon.exists():
            try:
                self.window.iconbitmap(str(icon))
            except Exception:
                pass

        self._configure_style()
        cfg = normalize_config(app.get_config())
        self.enabled_var = BooleanVar(value=bool(cfg.get("enabled", True)))
        self.startup_var = BooleanVar(value=bool(cfg.get("startup_enabled", True)))
        self.auto_update_var = BooleanVar(value=bool(cfg.get("auto_update_enabled", False)))
        self.audio_var = StringVar(value=safe_audio_name(safe_string(cfg.get("audio_sound")) or DEFAULT_AUDIO_NAME))
        self.muted_var = BooleanVar(value=cfg.get("audio_muted", False))
        self.chime_var = BooleanVar(value=cfg.get("chime_enabled", True))
        self.tts_var = BooleanVar(value=cfg.get("announcement_tts_enabled", True))
        self.tts_voice_var = StringVar(value=VOICES[safe_voice(cfg.get("announcement_tts_voice"))])
        self.tts_status_var = StringVar(value="")
        self.voice_download_var = StringVar(value="")
        self._voice_poll_id = None
        self.audio_combo: ttk.Combobox | None = None
        self.endpoint_forms: list[dict] = []
        self.endpoint_panels: list[ttk.Frame] = []
        self.endpoint_buttons: list[ttk.Button] = []
        self.selected_endpoint_index = 0
        self.logo_image = None
        self.monitor_badge: ttk.Label | None = None
        self.test_button: ttk.Button | None = None
        self.connection_test_status = StringVar(value="Save changes before testing a new or edited connection.")

        self._build(cfg)
        self.poll_voice_download()
        self.window.update_idletasks()
        self._center()
        self.window.lift()
        self.window.focus_force()

    def _set_initial_geometry(self) -> None:
        fit_window(self.window, (1140, 840), minimum=(600, 400))

    def _configure_style(self) -> None:
        configure_theme(self.window)

    def _build(self, cfg: dict) -> None:
        self.window.rowconfigure(1, weight=1)
        self.window.columnconfigure(0, weight=1)

        header = ttk.Frame(self.window, padding=(22, 13), style="Header.TFrame")
        header.grid(row=0, column=0, sticky="ew")
        header.columnconfigure(1, weight=1)
        try:
            if Image is not None and ImageTk is not None:
                with Image.open(resource_path("icon.png")) as source:
                    logo = source.convert("RGBA")
                    logo.thumbnail((48, 48))
                self.logo_image = ImageTk.PhotoImage(logo, master=self.window)
                ttk.Label(header, image=self.logo_image, style="Logo.TLabel").grid(
                    row=0, column=0, sticky="w", padx=(0, 14))
        except (OSError, ValueError):
            pass
        title_block = ttk.Frame(header, style="Header.TFrame")
        title_block.grid(row=0, column=1, sticky="ew", padx=(0, 14))
        product_title = ttk.Label(title_block, text="Southland Labs Mass Notify",
                                  style="Header.TLabel", wraplength=440)
        product_title.pack(anchor="w", fill="x")
        header_hint = ttk.Label(
            title_block,
            text="PBX connections and notification preferences",
            style="HeaderHint.TLabel",
            wraplength=440,
        )
        header_hint.pack(anchor="w", fill="x", pady=(3, 0))
        header_meta = ttk.Frame(header, style="Header.TFrame")
        header_meta.grid(row=0, column=2, sticky="ne")
        ttk.Label(header_meta, text=f"Version {APP_VERSION}", style="Version.TLabel").pack(anchor="e", pady=(0, 7))
        enabled = bool(self.enabled_var.get())
        self.monitor_badge = ttk.Label(
            header_meta,
            text="Monitoring enabled" if enabled else "Monitoring disabled",
            style="BadgeOn.TLabel" if enabled else "BadgeOff.TLabel",
        )
        self.monitor_badge.pack(anchor="e")
        def wrap_header(event):
            # Grid reserves the actual metadata/artwork widths first. Both text
            # lines wrap to the space left at this monitor's font scaling.
            width = max(1, event.width)
            product_title.configure(wraplength=width)
            header_hint.configure(wraplength=width)
        title_block.bind("<Configure>", wrap_header)

        content = ttk.Frame(self.window, style="Surface.TFrame")
        content.grid(row=1, column=0, sticky="nsew", padx=16, pady=(14, 10))

        def make_scroll_area(parent: ttk.Frame) -> ScrollableBody:
            parent.rowconfigure(0, weight=1)
            parent.columnconfigure(0, weight=1)
            body = ScrollableBody(parent, style="Surface.TFrame")
            body.grid(row=0, column=0, sticky="nsew")
            return body

        content.rowconfigure(0, weight=1)
        content.columnconfigure(0, weight=1)
        self.tabs = ttk.Notebook(content)
        self.tabs.grid(row=0, column=0, sticky="nsew")
        self.connection_tab = ttk.Frame(self.tabs, padding=(0, 8, 0, 0))
        sound_tab = ttk.Frame(self.tabs, padding=(0, 8, 0, 0))
        app_tab = ttk.Frame(self.tabs, padding=(0, 8, 0, 0))
        self.tabs.add(self.connection_tab, text="PBX connections")
        self.tabs.add(sound_tab, text="Sound and speech")
        self.tabs.add(app_tab, text="App preferences")
        self.tabs.enable_traversal()
        self.tabs.bind("<<NotebookTabChanged>>", lambda _event: self.mask_password(self.selected_endpoint_index))

        general = ttk.Frame(make_scroll_area(app_tab).content, padding=16, style="Card.TFrame")
        general.pack(fill="x")
        ttk.Checkbutton(general, text="Enable background monitoring", variable=self.enabled_var, style="Card.TCheckbutton").grid(
            row=0, column=0, sticky="w"
        )
        ttk.Checkbutton(general, text="Run at Windows startup", variable=self.startup_var, style="Card.TCheckbutton").grid(
            row=1, column=0, sticky="w"
        )
        ttk.Checkbutton(
            general,
            text="Download updates for administrator review",
            variable=self.auto_update_var,
            style="Card.TCheckbutton",
        ).grid(row=2, column=0, sticky="w")

        audio = ttk.Frame(make_scroll_area(sound_tab).content, padding=16, style="Card.TFrame")
        audio.pack(fill="x")
        ttk.Checkbutton(audio, text="Mute all audio, including live pages", variable=self.muted_var, command=self.change_mute,
                        style="Card.TCheckbutton").grid(row=0, column=0, columnspan=4, sticky="w")
        ttk.Separator(audio).grid(row=1, column=0, columnspan=4, sticky="ew", pady=12)
        ttk.Checkbutton(audio, text="Play notification chimes", variable=self.chime_var,
                        style="Card.TCheckbutton").grid(row=2, column=0, columnspan=4, sticky="w", pady=(0, 6))
        self.audio_combo = ttk.Combobox(audio, textvariable=self.audio_var, values=list_audio_choices(), state="readonly", width=24)
        self.audio_combo.grid(row=3, column=0, columnspan=4, sticky="ew")
        audio_actions = ttk.Frame(audio, style="Panel.TFrame")
        audio_actions.grid(row=4, column=0, columnspan=4, sticky="w", pady=(11, 0))
        ttk.Button(audio_actions, text="Play sound", command=self.play_selected_audio).pack(side="left", padx=(0, 8))
        ttk.Button(audio_actions, text="Import WAV", command=self.import_audio).pack(side="left")
        ttk.Separator(audio).grid(row=5, column=0, columnspan=4, sticky="ew", pady=(16, 0))
        ttk.Checkbutton(audio, text="Read announcements and alerts aloud (Piper)", variable=self.tts_var,
                        style="Card.TCheckbutton").grid(row=6, column=0, columnspan=4, sticky="w", pady=(14, 6))
        voice_combo = ttk.Combobox(audio, textvariable=self.tts_voice_var, values=list(VOICES.values()),
                                  state="readonly", width=24)
        voice_combo.grid(row=7, column=0, columnspan=4, sticky="ew")
        voice_combo.bind("<<ComboboxSelected>>", lambda _event: self.refresh_voice_controls())
        ttk.Label(audio, text="Senders can request a chime, spoken text, both or neither. Piper reads text locally and uses a matching installed voice for incident languages. Enable live callers separately under PBX connections.",
                  style="Hint.TLabel", wraplength=400).grid(row=9, column=0, columnspan=4, sticky="w", pady=(6, 0))
        voice_actions = ttk.Frame(audio, style="Panel.TFrame")
        voice_actions.grid(row=8, column=0, columnspan=4, sticky="w", pady=(8, 0))
        self.voice_test_button = ttk.Button(voice_actions, text="Test voice", command=self.test_selected_voice)
        self.voice_test_button.pack(side="left", padx=(0, 8))
        self.voice_download_button = ttk.Button(voice_actions, text="Download voice", command=self.download_selected_voice)
        self.voice_download_button.pack(side="left", padx=(0, 8))
        self.voice_cancel_button = ttk.Button(voice_actions, text="Cancel", command=self.app.voice_downloads.cancel)
        self.voice_cancel_button.pack(side="left")
        ttk.Label(audio, textvariable=self.tts_status_var, style="Hint.TLabel", wraplength=400).grid(
            row=10, column=0, columnspan=4, sticky="w", pady=(6, 0))
        ttk.Label(audio, textvariable=self.voice_download_var, style="Hint.TLabel", wraplength=400).grid(
            row=11, column=0, columnspan=4, sticky="w", pady=(6, 0))
        audio.columnconfigure(0, weight=1)
        self.refresh_audio_choices()

        self.connection_scroll = make_scroll_area(self.connection_tab)
        endpoints_frame = ttk.Frame(self.connection_scroll.content, padding=16, style="Card.TFrame")
        endpoints_frame.pack(fill="both", expand=True)
        ttk.Label(
            endpoints_frame,
            text="Use the HTTPS address and desktop credentials from your PBX administrator.",
            style="Hint.TLabel",
            wraplength=435,
        ).pack(anchor="w", pady=(0, 12))

        selector = ttk.Frame(endpoints_frame, style="Panel.TFrame")
        selector.pack(fill="x", pady=(0, 12))
        panel_host = ttk.Frame(endpoints_frame, style="Inset.TFrame", padding=18)
        panel_host.pack(fill="both", expand=True)
        panel_host.columnconfigure(0, weight=1)
        for index, endpoint in enumerate(normalize_endpoints(cfg)):
            button = ttk.Button(
                selector,
                text=f"PBX {index + 1}",
                style="EndpointSelected.TButton" if index == 0 else "Endpoint.TButton",
                command=lambda idx=index: self.show_endpoint(idx),
            )
            button.pack(side="left", padx=(0, 8))
            self.endpoint_buttons.append(button)
            group = ttk.Frame(panel_host, style="Inset.TFrame")
            group.grid(row=0, column=0, sticky="nsew")
            self.endpoint_panels.append(group)
            self._build_endpoint_tab(group, index, endpoint)
            if index != 0:
                group.grid_remove()

        test_feedback = ttk.Label(endpoints_frame, textvariable=self.connection_test_status,
                                  style="Hint.TLabel", wraplength=435)
        test_feedback.pack(before=selector, anchor="w", fill="x", pady=(0, 8))

        footer = ttk.Frame(self.window, padding=(16, 10), style="StatusBar.TFrame")
        footer.grid(row=2, column=0, sticky="ew")
        footer.columnconfigure(0, weight=1)
        self.status_label = ttk.Label(
            footer,
            text=self.app.status_text,
            style="Status.TLabel",
            wraplength=500,
        )
        self.status_label.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 6))

        actions = ttk.Frame(footer, style="StatusBar.TFrame")
        actions.grid(row=1, column=0, columnspan=2, sticky="w")
        self.test_button = ttk.Button(actions, text="Test saved connection", command=self.test_now)
        action_buttons = [ttk.Button(actions, text="Save changes", style="Accent.TButton", command=self.save),
            self.test_button,
            ttk.Button(actions, text="Close", command=self.close),
            ttk.Button(actions, text="Exit app", command=self.quit_app)]
        tools_row = ttk.Frame(footer, style="StatusBar.TFrame")
        tools_row.grid(row=2, column=0, columnspan=2, sticky="w", pady=(8, 0))
        tools = (
            ("History", self.app.show_history), ("Health", self.app.show_health),
            ("Export diagnostics", self.app.export_support_bundle),
            ("Local preview", self.app.preview_notification), ("Reconnect", self.app.reconnect_now))
        tool_buttons = [ttk.Button(tools_row, text=label, command=command) for label, command in tools]
        more = self.more_button = ttk.Menubutton(actions, text="More", takefocus=True, style="Tools.TMenubutton")
        menu = Menu(more, tearoff=False)
        for label, command in tools:
            menu.add_command(label=label, command=command)
        menu.add_separator()
        menu.add_command(label="Close settings", command=self.close)
        menu.add_command(label="Exit app", command=self.quit_app)
        more.configure(menu=menu)

        def reflow(event):
            # At high DPI, wrapping the footer onto five rows can completely
            # hide the connection tab, including its scrollbars.
            width = max(160, event.width - 32)
            self.status_label.configure(wraplength=width)
            compact = any(sum(b.winfo_reqwidth() + 8 for b in row) > width
                          for row in (action_buttons, tool_buttons))
            if compact:
                tools_row.grid_remove()
                for button in action_buttons[2:]:
                    button.grid_remove()
                more.grid(row=0, column=2, padx=(0, 8))
            else:
                more.grid_remove()
                tools_row.grid()
                for button in action_buttons[2:]:
                    button.grid()
        footer.bind("<Configure>", reflow)
        for buttons in (action_buttons, tool_buttons):
            for index, button in enumerate(buttons):
                button.grid(row=0, column=index, padx=(0, 8))


    def _build_endpoint_tab(self, parent: ttk.Frame, index: int, endpoint: dict) -> None:
        address = endpoint["endpoint"]
        try:
            origin = normalize_pbx_address(address)
        except ValueError:
            origin = ""
        form = {
            "name": StringVar(value=safe_string(endpoint.get("name")) or f"PBX {index + 1}"),
            "endpoint": StringVar(value=address),
            "username": StringVar(value=safe_string(endpoint.get("username"))),
            "password": StringVar(value=unprotect_secret(endpoint["password"]) if origin else ""),
            "enabled": BooleanVar(value=bool(endpoint.get("enabled", index == 0))),
            "reconnect_automatically": BooleanVar(value=bool(endpoint.get("reconnect_automatically", True))),
            "authenticated_images_enabled": BooleanVar(value=endpoint.get("authenticated_images_enabled") is True),
            "live_paging_enabled": BooleanVar(value=endpoint.get("live_paging_enabled") is True),
            "live_paging_chime": BooleanVar(value=endpoint.get("live_paging_chime") is True),
            "show_password": BooleanVar(value=False),
            "password_origin": origin,
        }
        self.endpoint_forms.append(form)

        ttk.Label(
            parent,
            text=f"PBX {index + 1}",
            style="Field.TLabel",
            font=("Segoe UI Semibold", 11),
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 10))
        ttk.Checkbutton(parent, text="Enabled", variable=form["enabled"], style="Inset.TCheckbutton").grid(
            row=0, column=3, sticky="e"
        )

        ttk.Label(parent, text="Name", style="Field.TLabel").grid(row=1, column=0, sticky="w")
        ttk.Label(parent, text="PBX address", style="Field.TLabel").grid(
            row=1, column=1, columnspan=3, sticky="w"
        )
        ttk.Entry(parent, textvariable=form["name"], width=12).grid(
            row=2, column=0, sticky="ew", pady=(4, 0), padx=(0, 10)
        )
        form["address_entry"] = ttk.Entry(parent, textvariable=form["endpoint"], width=16)
        form["address_entry"].grid(row=2, column=1, columnspan=3, sticky="ew", pady=(4, 0))

        username_label = ttk.Label(parent, text="Username", style="Field.TLabel")
        username_label.grid(row=3, column=0, sticky="w", pady=(14, 0))
        username_entry = ttk.Entry(parent, textvariable=form["username"], width=12)
        username_entry.grid(row=4, column=0, sticky="ew", pady=(4, 0), padx=(0, 10))
        form["username_entry"] = username_entry
        password_label = ttk.Label(parent, text="Password", style="Field.TLabel")
        password_label.grid(row=3, column=1, sticky="w", pady=(14, 0))
        password_entry = ttk.Entry(parent, textvariable=form["password"], width=16, show="*")
        password_entry.grid(row=4, column=1, columnspan=3, sticky="ew", pady=(4, 0))
        form["password_entry"] = password_entry

        options = ttk.Frame(parent, style="Inset.TFrame")
        options.grid(row=5, column=0, columnspan=4, sticky="ew", pady=(12, 0))
        ttk.Checkbutton(
            options,
            text="Reconnect automatically",
            variable=form["reconnect_automatically"],
            style="Inset.TCheckbutton",
        ).pack(side="left")
        ttk.Checkbutton(
            options,
            text="Show password",
            variable=form["show_password"],
            style="Inset.TCheckbutton",
            command=lambda idx=index: self.toggle_password(idx),
        ).pack(side="right")

        warning_label = ttk.Label(parent, text="", style="InsetHint.TLabel", wraplength=400)
        warning_label.grid(row=6, column=0, columnspan=4, sticky="w", pady=(10, 0))
        ttk.Checkbutton(parent, text="Labs: authenticated images",
                        variable=form["authenticated_images_enabled"], style="Inset.TCheckbutton").grid(
                            row=7, column=0, columnspan=4, sticky="w", pady=(10, 0))
        form["paging_toggle"] = ttk.Checkbutton(parent, text="Listen to live pages",
            variable=form["live_paging_enabled"], style="Inset.TCheckbutton",
            command=lambda: self.change_listener(index))
        form["paging_toggle"].grid(row=8, column=0, columnspan=4, sticky="w", pady=(10, 0))
        ttk.Label(parent, text="Receive audio from this PBX without using your microphone.",
                  style="InsetHint.TLabel", wraplength=390).grid(
                      row=9, column=0, columnspan=4, sticky="w", pady=(3, 0))
        form["paging_chime_toggle"] = ttk.Checkbutton(parent, text="Add announcement chime",
            variable=form["live_paging_chime"], style="Inset.TCheckbutton")
        form["paging_chime_toggle"].grid(row=10, column=0, columnspan=4, sticky="w", padx=(20, 0), pady=(8, 0))
        hint = ttk.Label(parent, style="InsetHint.TLabel", wraplength=370)
        hint.grid(row=11, column=0, columnspan=4, sticky="w", padx=(20, 0), pady=(3, 0))

        def update_chime_control(*_):
            allowed = form["live_paging_enabled"].get() and self.chime_var.get()
            form["paging_chime_toggle"].state(["!disabled" if allowed else "disabled"])
            hint.configure(text=("Leave off if the PBX plays a tone. Adding a chime can delay speech by 3.2 seconds."
                                 if self.chime_var.get() else
                                 "Enable Play notification chimes under Sound and speech to use this option."))
        form["live_paging_enabled"].trace_add("write", update_chime_control)
        self.chime_var.trace_add("write", update_chime_control)
        update_chime_control()
        form["paging_state"] = ttk.Label(parent, style="InsetHint.TLabel", wraplength=390)
        form["paging_state"].grid(row=12, column=0, columnspan=4, sticky="w", pady=(4, 0))
        form["warning_label"] = warning_label
        parent.columnconfigure(0, weight=1)
        parent.columnconfigure(1, weight=1)
        parent.columnconfigure(2, weight=0)
        parent.columnconfigure(3, weight=0)
        form["endpoint"].trace_add("write", lambda *_args, idx=index: self.update_endpoint_warning(idx))
        form["password"].trace_add("write", lambda *_args, idx=index: self.update_endpoint_warning(idx))
        form["username"].trace_add("write", lambda *_: form["live_paging_enabled"].set(False))
        form["username"].trace_add("write", lambda *_: form["live_paging_chime"].set(False))
        self.update_endpoint_warning(index)

    def show_endpoint(self, index: int) -> None:
        if not 0 <= index < len(self.endpoint_panels):
            return
        if index != self.selected_endpoint_index:
            self.mask_password(self.selected_endpoint_index)
        self.selected_endpoint_index = index
        for panel_index, panel in enumerate(self.endpoint_panels):
            if panel_index == index:
                panel.grid()
            else:
                panel.grid_remove()
        for button_index, button in enumerate(self.endpoint_buttons):
            button.configure(style="EndpointSelected.TButton" if button_index == index else "Endpoint.TButton")

    def _center(self) -> None:
        fit_window(self.window, (1140, 840), minimum=(600, 400))

    def refresh_audio_choices(self) -> None:
        choices = list_audio_choices()
        selected = safe_audio_name(self.audio_var.get() or DEFAULT_AUDIO_NAME)
        if selected not in choices and choices:
            selected = choices[0]
        if self.audio_combo is not None:
            self.audio_combo.configure(values=choices)
        self.audio_var.set(selected)

    def change_mute(self):
        try:
            self.app.set_audio_muted(self.muted_var.get())
        except OSError:
            self.muted_var.set(self.app.get_config()["audio_muted"])
            messagebox.showerror("Sound", "Could not save the mute setting.", parent=self.window)

    def change_listener(self, index):
        form = self.endpoint_forms[index]
        if not form["live_paging_enabled"].get():
            try:
                self.app.disable_listener(index)
            except OSError:
                form["live_paging_enabled"].set(True)
                messagebox.showerror("Live paging", "Could not save the listener setting.", parent=self.window)

    def test_selected_voice(self) -> None:
        voice = next((key for key, label in VOICES.items() if label == self.tts_voice_var.get()), DEFAULT_VOICE)
        if not voice_available(voice):
            self.tts_status_var.set("Download this voice before testing it.")
            return
        if getattr(self, "muted_var", None) and (self.muted_var.get() or self.app.get_config().get("audio_muted")):
            self.tts_status_var.set("Turn off mute before testing audio.")
            return
        self.app.test_announcement_voice(voice)

    def selected_voice(self):
        return next((key for key, label in VOICES.items() if label == self.tts_voice_var.get()), DEFAULT_VOICE)

    def download_selected_voice(self):
        voice = self.selected_voice()
        if voice != DEFAULT_VOICE:
            self.app.voice_downloads.start(voice)
        self.refresh_voice_controls()

    def refresh_voice_controls(self):
        voice = self.selected_voice()
        installed = voice_available(voice)
        status = self.app.voice_downloads.status()
        busy = status["state"] in {"downloading", "cancelling"}
        self.voice_test_button.configure(state="normal" if installed else "disabled")
        self.voice_download_button.configure(
            text="Included" if voice == DEFAULT_VOICE else ("Repair download" if installed else "Download voice"),
            state="disabled" if busy or voice == DEFAULT_VOICE else "normal")
        self.voice_cancel_button.configure(state="normal" if busy else "disabled")
        if status["state"] == "cancelling":
            message = "Cancelling voice download…"
        elif busy:
            percent = min(100, int(100 * status["bytes"] / max(1, status["total"])))
            message = f"Downloading {VOICES[status['voice']]}: {percent}%"
        elif status["voice"] == voice and status["state"] in {"failed", "cancelled"}:
            message = ("Download failed. Check your connection and retry." if status["state"] == "failed"
                       else "Download cancelled. You can retry at any time.")
        else:
            message = ("Included; works offline." if voice == DEFAULT_VOICE else
                       "Installed; works offline." if installed else
                       "Download required (about 60 MiB). Announcements use Lessac low until this voice is installed.")
        self.voice_download_var.set(message)

    def poll_voice_download(self):
        if self.window.winfo_exists():
            self.refresh_voice_controls()
            self._voice_poll_id = self.window.after(500, self.poll_voice_download)

    def play_selected_audio(self) -> None:
        name = safe_audio_name(self.audio_var.get() or DEFAULT_AUDIO_NAME)
        if not find_audio_file(name):
            messagebox.showerror("Alert Audio", f"Audio file was not found:\n\n{name}")
            return
        try:
            if self.muted_var.get() or self.app.get_config().get("audio_muted"):
                self.status_label.configure(text="Turn off mute before testing audio.")
                return
            self.app.notification_audio.submit("sound-test-" + secrets.token_hex(8),
                {"preview_sound": name}, 3, time.time() + 30, speech_enabled=False)
            self.status_label.configure(text=f"Sound preview queued for {name}.")
        except Exception as exc:
            messagebox.showerror("Alert Audio", f"Sound could not play: {exc}")

    def import_audio(self) -> None:
        selected = filedialog.askopenfilename(
            title="Import alert audio",
            filetypes=(("WAV audio", "*.wav"), ("All files", "*.*")),
        )
        if not selected:
            return
        try:
            audio_name = import_custom_audio(Path(selected))
            self.audio_var.set(audio_name)
            self.refresh_audio_choices()
            self.status_label.configure(text=f"Imported audio: {audio_name}")
        except Exception as exc:
            messagebox.showerror("Import Audio", f"Could not import audio:\n\n{exc}")

    def update_endpoint_warning(self, index: int) -> None:
        form = self.endpoint_forms[index]
        label = form["warning_label"]
        try:
            origin = normalize_pbx_address(form["endpoint"].get())
        except ValueError as exc:
            label.configure(text=safe_string(exc), style="RedWarning.TLabel")
            return
        previous = form["password_origin"]
        if form["password"].get() and previous and previous != origin:
            form["password"].set("")
            if "live_paging_enabled" in form:
                form["live_paging_enabled"].set(False)
            if "live_paging_chime" in form:
                form["live_paging_chime"].set(False)
            self.mask_password(index)
        form["password_origin"] = origin if form["password"].get() else ""
        hint = "Enter the PBX hostname or HTTPS address."
        if origin:
            hint = ("HTTPS with certificate validation." if form["password"].get() else
                    "Enter the desktop password for this PBX. Changing the address clears the password.")
        label.configure(text=hint, style="InsetHint.TLabel")

    def toggle_password(self, index: int) -> None:
        form = self.endpoint_forms[index]
        entry = form.get("password_entry")
        if entry is not None:
            entry.configure(show="" if form["show_password"].get() else "*")

    def mask_password(self, index: int) -> None:
        self.endpoint_forms[index]["show_password"].set(False)
        self.toggle_password(index)

    def show_profile_error(self, index: int, field: str, title: str, message: str) -> None:
        self.tabs.select(self.connection_tab)
        self.show_endpoint(index)
        messagebox.showerror(title, f"PBX {index + 1}. {message}", parent=self.window)
        self.endpoint_forms[index][field].focus_set()

    def collect_settings(self) -> list[dict] | None:
        endpoints: list[dict] = []
        active_count = 0
        for index, form in enumerate(self.endpoint_forms):
            name = form["name"].get().strip() or f"PBX {index + 1}"
            raw_url = form["endpoint"].get()
            try:
                url = normalize_pbx_address(raw_url) if raw_url else ""
            except ValueError as exc:
                self.show_profile_error(index, "address_entry", "PBX address", str(exc))
                return None
            raw_username = form["username"].get()
            username = raw_username.strip()
            password = form["password"].get()
            endpoint_enabled = bool(form["enabled"].get())

            if ":" in username or any(ord(char) < 32 or ord(char) == 127 for char in raw_username):
                self.show_profile_error(index, "username_entry", "Desktop username",
                                        "The username cannot contain colons or control characters.")
                return None
            if endpoint_enabled and url:
                if not username or not password:
                    self.show_profile_error(index, "username_entry" if not username else "password_entry",
                                            "Desktop credentials", "Enter both a desktop username and password.")
                    return None
                active_count += 1

            endpoints.append(
                {
                    "name": name,
                    "endpoint": url,
                    "enabled": endpoint_enabled,
                    "auth_mode": AUTH_BASIC,
                    "delivery_mode": DELIVERY_LIVE,
                    "reconnect_automatically": bool(form["reconnect_automatically"].get()),
                    "live_paging_enabled": bool(form["live_paging_enabled"].get()) if "live_paging_enabled" in form else False,
                    "live_paging_chime": bool(form["live_paging_chime"].get()) if "live_paging_chime" in form else False,
                    "authenticated_images_enabled": (bool(form["authenticated_images_enabled"].get())
                                                       if "authenticated_images_enabled" in form else False),
                    "username": username,
                    "password": password if url else "",
                    "credential_revision": int(self.app.get_endpoint_state(index, "credential_revision") or 0),
                    "last_event_id": self.app.get_endpoint_state(index, "last_event_id"),
                    "last_fingerprint": self.app.get_endpoint_state(index, "last_fingerprint"),
                    "recent_event_ids": normalize_endpoint(
                        normalize_endpoints(self.app.get_config())[index], index
                    ).get("recent_event_ids", []),
                }
            )

        if self.enabled_var.get() and active_count == 0:
            self.show_profile_error(self.selected_endpoint_index, "address_entry", "No active PBX",
                                    "Configure and enable a PBX, or turn off monitoring in App preferences.")
            return None
        return endpoints

    def save(self) -> bool:
        collected = self.collect_settings()
        if collected is None:
            return False
        endpoints = collected
        try:
            self.app.update_settings(
                endpoints=endpoints,
                enabled=self.enabled_var.get(),
                startup_enabled=self.startup_var.get(),
                auto_update_enabled=self.auto_update_var.get(),
                audio_sound=safe_audio_name(self.audio_var.get() or DEFAULT_AUDIO_NAME),
                audio_muted=self.muted_var.get(), chime_enabled=self.chime_var.get(),
                announcement_tts_enabled=self.tts_var.get(),
                announcement_tts_voice=next((k for k, v in VOICES.items() if v == self.tts_voice_var.get()), DEFAULT_VOICE),
            )
        except Exception as exc:
            messagebox.showerror("Save settings", f"Could not save settings.\n\n{exc}", parent=self.window)
            return False
        if self.monitor_badge is not None:
            enabled = bool(self.enabled_var.get())
            self.monitor_badge.configure(
                text="Monitoring enabled" if enabled else "Monitoring disabled",
                style="BadgeOn.TLabel" if enabled else "BadgeOff.TLabel",
            )
        self.connection_test_status.set("Settings saved. Test the saved connection to verify PBX access.")
        self.status_label.configure(text="Settings saved.")
        return True

    def test_now(self) -> None:
        self.tabs.select(self.connection_tab)
        self.connection_scroll.canvas.yview_moveto(0)
        if self.test_button is not None:
            self.test_button.configure(state="disabled")
        self.connection_test_status.set("Checking saved PBX connections…")
        self.app.test_now(self.finish_connection_test)

    def finish_connection_test(self, message: str) -> None:
        if not self.window.winfo_exists():
            return
        self.connection_test_status.set(message)
        if self.test_button is not None:
            self.test_button.configure(state="normal")

    def close(self) -> None:
        self.mask_password(self.selected_endpoint_index)
        if self.app.tray is not None and not self.app.tray.available:
            self.window.iconify()
            return
        if self._voice_poll_id is not None:
            self.window.after_cancel(self._voice_poll_id)
            self._voice_poll_id = None
        self.window.destroy()
        self.app.settings_window = None

    def quit_app(self) -> None:
        self.app.shutdown()


def endpoint_worker_signature(endpoint_cfg: dict) -> str:
    keys = (
        "endpoint",
        "enabled",
        "username",
        "password",
        "credential_revision",
        "reconnect_automatically",
        "authenticated_images_enabled",
        "live_paging_enabled",
    )
    selected = {key: endpoint_cfg.get(key) for key in keys}
    return json.dumps(selected, sort_keys=True, separators=(",", ":"))


def notification_routed_to_client(payload: object, endpoint_cfg: dict) -> bool:
    if not isinstance(payload, dict):
        return False
    if payload.get("desktop_all") is True:
        return True
    username = safe_string(endpoint_cfg.get("username"))
    recipients = payload.get("desktop_recipients")
    if isinstance(recipients, str):
        recipients = [recipients]
    if isinstance(recipients, list):
        return username in {safe_string(item) for item in recipients}
    return False


def reconciliation_records(data: object, last_event_id: str) -> list[dict]:
    return ordered_reconciliation(data, last_event_id)


def desktop_transport_preference(data: dict) -> str | None:
    """Only the documented capability object chooses a future transport."""
    capabilities = data.get("transport_capabilities")
    if capabilities is None:
        return None
    if not isinstance(capabilities, dict):
        raise StreamProtocolError("Invalid desktop transport capabilities")
    # Unknown additive capabilities remain harmless to schema-1 JSON polling.
    if (capabilities.get("preferred") == "sse" and capabilities.get("sse_available") is True
            and type(capabilities.get("sse_protocol", 2)) is int and capabilities.get("sse_protocol", 2) == 2
            and type(capabilities.get("payload_schema", 1)) is int and capabilities.get("payload_schema", 1) == 1):
        return "sse"
    return "json_poll"


class EndpointTransportWorker:
    def __init__(self, app: "MassNotifyApp", index: int, endpoint_cfg: dict) -> None:
        self.app = app
        self.index = index
        self.endpoint_cfg = normalize_endpoint(endpoint_cfg, index)
        self.signature = endpoint_worker_signature(self.endpoint_cfg)
        self.paging_namespace = profile_namespace(self.endpoint_cfg)
        self.paging_capable = bool(self.endpoint_cfg["live_paging_enabled"]
                                   and getattr(app, "paging_available", False)
                                   and self.paging_namespace not in getattr(app, "paging_denials", set()))
        self.paging_status = "Waiting for the PBX to report live paging."
        self.paging_continuous = False
        self.presence_due = time.monotonic() + 30
        if self.paging_capable:
            self.endpoint_cfg["_live_listener"] = self
        self.stop_event = threading.Event()
        self.response_lock = threading.Lock()
        self.response = None
        self.last_activity = 0.0
        self.last_stream_signal = 0.0
        self.stream_ready = threading.Event()
        self.session_id = ""
        self.client_id = ""
        self.preferred_transport = None
        self.poll_interval_seconds = 5.0
        self.server_retry_seconds = 1.0
        self.authenticated_event = threading.Event()
        self.auth_lock = threading.RLock()
        self.auth_generation = 0
        self.revoked_event = threading.Event()
        self.receipt_thread: threading.Thread | None = None
        self.thread = threading.Thread(
            target=self.run,
            name=f"PBXTransport-{index + 1}",
            daemon=True,
        )

    def start(self) -> None:
        self.receipt_thread = threading.Thread(
            target=self._run_receipts,
            name=f"PBXReceipts-{self.index + 1}",
            daemon=True,
        )
        self.receipt_thread.start()
        self.thread.start()
        if self.paging_capable:
            threading.Thread(target=self._refresh_presence, name=f"PagePresence-{self.index+1}", daemon=True).start()

    def _refresh_presence(self):
        # Stream heartbeats are inbound only. Refresh the PBX's 45-second
        # presence lease without holding up receipts or touching a feed cursor.
        while not self.stop_event.wait(1):
            if not self.paging_is_current():
                return
            if time.monotonic() < self.presence_due:
                continue
            generation = self._authenticated_generation()
            if generation is None:
                continue
            self.presence_due = time.monotonic() + 30
            try:
                data, _ = fetch_endpoint(pbx_recent_url(self.endpoint_cfg, limit=1),
                                         endpoint_auth_headers(self.endpoint_cfg))
                ensure_api_ok(data)
                identity = data.get("client", {}).get("client_id")
                if (identity and identity != self.endpoint_cfg.get("desktop_client_id")
                        and self._generation_is_current(generation)):
                    self.stop()
                    self.app.wakeup_event.set()
                    return
            except UnauthorizedError:
                self._invalidate_auth(revoked=True, generation=generation)
            except RateLimitedError as exc:
                self.presence_due = time.monotonic() + exc.retry_after
            except Exception:
                self.paging_status = "Listener presence could not be refreshed. Retrying."

    def paging_is_current(self):
        return (self.paging_capable and not self.revoked_event.is_set() and self._is_current()
                and not self.app.stop_event.is_set() and self.app.paging_available
                and self.paging_namespace not in self.app.paging_denials
                and time.monotonic() >= self.app.paging.output_retry
                and not self.app.config.get("audio_muted", False)
                and self.paging_namespace == profile_namespace(self.app.config["endpoints"][self.index]))

    def page_chunk(self, session, offset):
        return fetch_page_chunk(self.endpoint_cfg, session, offset)

    def paging_denied(self):
        # A listener permission failure must not disable ordinary delivery.
        if self.paging_is_current():
            self.app.paging_denials.add(self.paging_namespace)
            self._drop_paging()
            self.app.wakeup_event.set()

    def _drop_paging(self):
        self.paging_continuous = False
        if self.paging_capable:
            self.app.paging.disconnect(self)

    def _paging_snapshot(self, value, *, server_time=None):
        if not self.paging_is_current():
            return
        try:
            if value is not None:
                self.app.paging.snapshot(self, value, continuous=self.paging_continuous,
                    server_time=server_time if server_time is not None else time.time() + getattr(self, "server_clock_skew", 0))
            self.paging_continuous = True
        except Exception:
            # An output or thread failure cannot interrupt a notification cursor.
            self._drop_paging()
            self.paging_status = "Live paging could not start. Check the audio device."

    def stop(self) -> None:
        self.stop_event.set()
        self._drop_paging()
        self._invalidate_auth()
        self.authenticated_event.set()
        with self.response_lock:
            response = self.response
            self.response = None
        shutdown_socket(response_socket(response))

    def _invalidate_auth(self, *, revoked: bool = False, generation: int | None = None) -> None:
        with self.auth_lock:
            if generation is not None and generation != self.auth_generation:
                return
            if revoked:
                self.revoked_event.set()
            self.auth_generation += 1
            self.authenticated_event.clear()
            self.last_stream_signal = 0.0
            self.stream_ready.clear()
        if revoked:
            self._drop_paging()
            with self.response_lock:
                response = self.response
            shutdown_socket(response_socket(response))

    def _authenticated_generation(self) -> int | None:
        with self.auth_lock:
            if (self.revoked_event.is_set() or not self.authenticated_event.is_set()
                    or not self._is_current()):
                return None
            return self.auth_generation

    def _generation_is_current(self, generation: int) -> bool:
        return generation == self._authenticated_generation()

    def _track_response(self, response) -> None:
        with self.response_lock:
            self.response = response

    def _release_response(self, response) -> None:
        with self.response_lock:
            if self.response is response:
                self.response = None
        try:
            response.close()
        except Exception:
            pass

    def _status(self, state: str, detail: str) -> None:
        if not self._is_current():
            return
        self.app.set_transport_status(self.index, state, detail)

    def _is_current(self) -> bool:
        if self.stop_event.is_set():
            return False
        signals = getattr(self.app, "system_signals", None)
        if signals is not None and signals.blocked:
            return False
        if hasattr(self.app, "config"):
            with self.app.config_lock:
                profiles = self.app.config["endpoints"]
                if (not self.app.config.get("enabled", True) or not 0 <= self.index < len(profiles)
                        or not profiles[self.index].get("enabled", True)
                        or endpoint_worker_signature(profiles[self.index]) != self.signature):
                    return False
        if hasattr(self.app, "workers"):
            with self.app.worker_lock:
                return self.app.workers.get(self.index) is self
        return True

    def _fault(self, message: str, *, recoverable: bool = False) -> None:
        if not self._is_current():
            return
        key = f"endpoint-{self.index}"
        if self.app.record_fault(key, message, recoverable=recoverable):
            log(message)

    def _bind_desktop_identity(self, identifier: object) -> bool:
        """A replaced PBX enrollment must not inherit another client's receipts."""
        identifier = validate_id(identifier)
        if not identifier or identifier == self.endpoint_cfg.get("desktop_client_id", ""):
            return False
        with self.auth_lock, getattr(self.app, "config_lock", nullcontext()):
            if not self._is_current():
                return False
            if hasattr(self.app, "bind_desktop_identity"):
                self.app.bind_desktop_identity(self.index, self.signature, identifier)
            self._invalidate_auth()
            self._drop_paging()
            if hasattr(self.app, "notification_audio") and self.endpoint_cfg["desktop_client_id"]:
                self.app.notification_audio.cancel_namespace(self.paging_namespace)
            self.endpoint_cfg["desktop_client_id"] = identifier
            self.paging_namespace = profile_namespace(self.endpoint_cfg)
            self.preferred_transport = None
            self.endpoint_cfg["last_stream_id"] = ""
            self.endpoint_cfg["last_event_id"] = ""
            self.endpoint_cfg["live_polling_until"] = 0
            return True

    def run(self) -> None:
        self._run_live_polling(negotiate_transport=True)

    def _run_live(self, *, initial_cursor: str = "") -> None:
        name = endpoint_display_name(self.index, self.endpoint_cfg)
        backoff_index = 0
        continuation_cursor = initial_cursor
        while self._is_current():
            if self.revoked_event.is_set():
                self._status("AUTH_FAILED", f"{name}: credentials require review before reconnecting")
                self.stop_event.wait()
                return
            self.authenticated_event.clear()
            authenticated_this_attempt = False
            self.authenticated_this_attempt = False
            self._status("CONNECTING", f"{name}: opening authenticated live stream")
            try:
                attempt_cursor, continuation_cursor = continuation_cursor, ""
                if not attempt_cursor:
                    self.app.inbox.expire_active(profile_namespace(self.endpoint_cfg), include_displayed=False)
                response = (open_sse_response(self.endpoint_cfg, last_event_id=attempt_cursor)
                            if attempt_cursor else open_sse_response(self.endpoint_cfg))
                self._track_response(response)
                try:
                    authenticated_this_attempt, reconnect_requested = self._consume_stream(response)
                finally:
                    self.authenticated_event.clear()
                    self._release_response(response)
                if self.stop_event.is_set():
                    return
                if not authenticated_this_attempt:
                    raise StreamProtocolError("The stream ended before the authenticated handshake.")
                backoff_index = 0
                # A cursor reset is a fresh baseline, never a continuation.
                if reconnect_requested and not getattr(self, "cursor_reset_requested", False):
                    continuation_cursor = self.endpoint_cfg.get("last_stream_id", "")
                if not reconnect_requested and not bool(self.endpoint_cfg.get("reconnect_automatically", True)):
                    self._status("DISCONNECTED", f"{name}: live stream closed; automatic reconnect is off")
                    self.stop_event.wait()
                    return
                delay = secrets.SystemRandom().uniform(0.1, 0.8) if reconnect_requested else self.server_retry_seconds
                self._status("RECONNECTING", f"{name}: renewing live stream")
                if self.stop_event.wait(delay):
                    return

                continue
            except UnauthorizedError as exc:
                self._invalidate_auth(revoked=True)
                if self.stop_event.is_set():
                    return
                message = f"{name}: {exc}"
                self._status("AUTH_FAILED", message)
                self._fault(message)
                self.stop_event.wait()
                return
            except TlsRequiredError as exc:
                self._drop_paging()
                if self.stop_event.is_set():
                    return
                message = f"{name}: {exc}"
                self._status("TLS_REQUIRED", message)
                self._fault(message)
                self.stop_event.wait()
                return
            except StreamCapacityError as exc:
                if not self._is_current():
                    return
                # Retry-After applies to opening another SSE stream, not to
                # the separate authenticated polling endpoint. This worker
                # stays in polling and discards its initial retained snapshot.
                log(f"{name}: PBX streaming capacity is full; switching immediately to live polling.")
                self.sse_retry_after = exc.retry_after
                self._run_live_polling()
                return
            except RateLimitedError as exc:
                self._drop_paging()
                if self.stop_event.is_set():
                    return
                message = f"{name}: {exc}"
                self._status("RATE_LIMITED", message)
                self._fault(message, recoverable=True)
                if self.stop_event.wait(exc.retry_after):
                    return
                self._run_live_polling()
                return
            except Exception as exc:
                self._drop_paging()
                if self.stop_event.is_set():
                    return
                if self.revoked_event.is_set():
                    self._status("AUTH_FAILED", f"{name}: credentials require review before reconnecting")
                    self.stop_event.wait()
                    return
                if self.authenticated_this_attempt:
                    backoff_index = 0
                reconnect = bool(self.endpoint_cfg.get("reconnect_automatically", True))
                message = (f"{name}: connection interrupted. Reconnecting automatically." if reconnect else
                           f"{name}: connection interrupted. Select Reconnect to resume.")
                self._fault(message, recoverable=True)
                if not reconnect:
                    self._status("DISCONNECTED", message)
                    self.stop_event.wait()
                    return
                if self.authenticated_this_attempt:
                    self._run_live_polling()
                    return
                delay = RECONNECT_BACKOFF_SECONDS[min(backoff_index, len(RECONNECT_BACKOFF_SECONDS) - 1)]
                backoff_index = min(backoff_index + 1, len(RECONNECT_BACKOFF_SECONDS) - 1)
                delay = min(30.0, delay + secrets.SystemRandom().uniform(0.0, max(0.25, delay * 0.2)))
                self._status("RECONNECTING", f"{message}; retrying in {delay:.1f}s")
                if self.stop_event.wait(delay):
                    return

    def _run_live_polling(self, *, negotiate_transport: bool = False) -> None:
        """Drain cursor pages while connected; discard every fresh baseline."""
        baseline = LiveSnapshotBaseline()
        cursor = ""
        validator = ""
        seen_cursors = set()
        last_poll = None
        poll_interval = 5.0
        page_limit = 100
        name = endpoint_display_name(self.index, self.endpoint_cfg)
        if not negotiate_transport and hasattr(self.app, "remember_polling_fallback"):
            self.app.remember_polling_fallback(self.index, self.signature,
                retry_after=getattr(self, "sse_retry_after", 86400))
        self._drop_paging()
        self._invalidate_auth()
        self.app.inbox.expire_active(profile_namespace(self.endpoint_cfg), include_displayed=False)
        self._status("CONNECTING", f"{name}: establishing live polling")
        while self._is_current():
            delay = poll_interval
            generation = self.auth_generation
            try:
                if self.revoked_event.is_set():
                    raise UnauthorizedError("Desktop credentials require review before reconnecting.")
                if last_poll is not None and time.monotonic() - last_poll > max(15, 3 * poll_interval):
                    self._drop_paging()
                    cursor = ""
                    baseline.reset()
                    seen_cursors.clear()
                try:
                    headers = endpoint_auth_headers(self.endpoint_cfg)
                    # A validator represents only the previous complete page
                    # for this worker. Never send it on baselines or reconnect.
                    if cursor and validator:
                        headers["If-None-Match"] = validator
                    received_headers = {}
                    validator = ""
                    data, _raw, server_time = fetch_endpoint(pbx_recent_url(self.endpoint_cfg, cursor, limit=page_limit),
                        headers, include_server_time=True, response_headers=received_headers)
                except ResponseTooLargeError:
                    if page_limit == 1:
                        raise
                    page_limit = max(1, page_limit // 4)
                    # A bounded authenticated HTTP 200 is connection activity.
                    # Retry this opaque cursor without turning it into a baseline.
                    if generation == self.auth_generation:
                        last_poll = time.monotonic()
                    continue
                ensure_api_ok(data)
                records = ordered_reconciliation(data)
                with self.auth_lock, getattr(self.app, "config_lock", nullcontext()):
                    if not self._is_current():
                        return
                    if generation != self.auth_generation:
                        continue
                    client_identity = data.get("client", {})
                    if isinstance(client_identity, dict):
                        # First-time binding also establishes a fresh baseline.
                        if self._bind_desktop_identity(client_identity.get("client_id")):
                            cursor = ""
                            baseline.reset()
                            generation = self.auth_generation
                    preference = desktop_transport_preference(data)
                    if preference is not None:
                        self.preferred_transport = preference
                    interval = data.get("poll_interval_seconds", poll_interval)
                    if type(interval) not in (int, float) or not 1 <= interval <= 300:
                        raise StreamProtocolError("Invalid desktop polling interval")
                    poll_interval = delay = float(interval)
                    self.poll_interval_seconds = poll_interval
                next_cursor = None
                has_more = False
                if "last_event_id" in data:
                    next_cursor = validate_id(data["last_event_id"], optional=False)
                    for flag in ("has_more", "cursor_gap", "cursor_reset", "unchanged"):
                        if flag in data and type(data[flag]) is not bool:
                            raise StreamProtocolError("Invalid polling cursor metadata")
                    has_more = data.get("has_more", False)
                    reset = data.get("cursor_gap", False) or data.get("cursor_reset", False)
                    fresh = records if cursor and not reset else []
                    if has_more and (not cursor or reset or next_cursor == cursor or next_cursor in seen_cursors):
                        raise StreamProtocolError("PBX polling pagination did not advance")
                    if data.get("unchanged") is True and (records or has_more or next_cursor != cursor):
                        raise StreamProtocolError("PBX unchanged response contains conflicting cursor metadata")
                else:
                    if data.get("has_more"):
                        raise StreamProtocolError("PBX pagination omitted its cursor")
                    fresh = baseline.observe(records, server_time, time.time())
                with self.auth_lock, getattr(self.app, "config_lock", nullcontext()):
                    if generation != self.auth_generation:
                        continue
                    if self.revoked_event.is_set():
                        raise UnauthorizedError("Desktop credentials were revoked or changed.")
                    if not self._is_current():
                        return
                    self.authenticated_event.set()
                    self.last_activity = self.last_stream_signal = time.monotonic()
                    self.stream_ready.set()
                    generation = self.auth_generation
                self.app.clear_fault(f"endpoint-{self.index}")
                self.server_clock_skew = server_time - time.time()
                self.presence_due = time.monotonic() + 30
                if next_cursor is not None and reset:
                    self._drop_paging()
                self._paging_snapshot(data.get("live_paging"), server_time=server_time)
                if self.paging_capable:
                    # Keep listener presence recent even for a long server polling interval.
                    delay = min(delay, 30.0)
                self._status("POLLING", f"{name}: Connected (polling; {poll_interval:g} seconds)")
                for payload in fresh:
                    self._accept_payload(payload, json.dumps(payload), delivery_source="live polling",
                                         auth_generation=generation)
                with self.auth_lock, getattr(self.app, "config_lock", nullcontext()):
                    if not self._generation_is_current(generation):
                        continue
                    if next_cursor is not None:
                        cursor = next_cursor
                        if not has_more and not reset:
                            validator = received_headers.get("ETag", "")
                    last_poll = time.monotonic()
                if has_more:
                    seen_cursors.add(cursor)
                    if len(seen_cursors) > 1000:
                        raise StreamProtocolError("PBX polling exceeded the pagination safety limit")
                    continue  # Drain this burst before the next five-second wait.
                seen_cursors.clear()
                sse_cooldown = 0 < self.endpoint_cfg.get("live_polling_until", 0) - time.time() <= 86400
                if negotiate_transport and self.preferred_transport != "json_poll" and not sse_cooldown:
                    if not self._is_current():
                        return
                    if cursor:
                        self._run_live(initial_cursor=cursor)
                    else:
                        self._run_live()  # Compatibility with an older latest-only PBX.
                    return
            except (UnauthorizedError, TlsRequiredError) as exc:
                if not self._is_current() or generation != self.auth_generation:
                    return
                self._invalidate_auth(revoked=True, generation=generation)
                self._fault(str(exc))
                self._status("AUTH_FAILED" if isinstance(exc, UnauthorizedError) else "TLS_REQUIRED", f"{name}: {exc}")
                self.stop_event.wait()
                return
            except Exception as exc:
                self._drop_paging()
                baseline.reset()
                cursor = ""
                validator = ""
                last_poll = None
                seen_cursors.clear()
                if generation != self.auth_generation:
                    continue
                self._invalidate_auth(generation=generation)
                if not self._is_current():
                    return
                self.app.inbox.expire_active(profile_namespace(self.endpoint_cfg), include_displayed=False)
                if not self.endpoint_cfg.get("reconnect_automatically", True):
                    message = f"{name}: polling interrupted. Select Reconnect to resume."
                    self._fault(message)
                    self._status("DISCONNECTED", message)
                    self.stop_event.wait()
                    return
                self._fault(f"{name}: live polling interrupted; reconnecting automatically.", recoverable=True)
                self._status("RECONNECTING", f"{name}: live polling interrupted; missed messages will be skipped")
                delay = exc.retry_after if isinstance(exc, RateLimitedError) else 15.0
            if self.stop_event.wait(delay):
                return

    def _run_receipts(self) -> None:
        """Send saved device receipts; never fetch historical notifications."""
        while not self.stop_event.is_set():
            if not self.authenticated_event.wait(1):
                continue
            if self.stop_event.is_set():
                return
            generation = self._authenticated_generation()
            if generation is None:
                if not self._is_current():
                    return
                self.stop_event.wait(1)
                continue
            delay = 2.0
            try:
                if not self._generation_is_current(generation):
                    continue
                namespace = profile_namespace(self.endpoint_cfg)
                for receipt in self.app.inbox.pending_receipts(namespace, limit=16):
                    try:
                        if not self._generation_is_current(generation):
                            break
                        send_receipt_ack(self.endpoint_cfg, receipt["event_id"])
                        with self.auth_lock, getattr(self.app, "config_lock", nullcontext()):
                            if not self._generation_is_current(generation):
                                break
                            self.app.inbox.receipt_sent(receipt["receipt_id"])
                            self.app.clear_fault(f"receipt-{self.index}")
                    except Exception as exc:
                        with self.auth_lock, getattr(self.app, "config_lock", nullcontext()):
                            if not self._generation_is_current(generation):
                                break
                            if isinstance(exc, ReceiptRejectedError):
                                self.app.inbox.receipt_rejected(receipt["receipt_id"], str(exc))
                                self.app.record_fault(f"receipt-rejected-{self.index}",
                                    "The PBX rejected a saved event receipt. Administrator review is required.")
                                continue
                            self.app.inbox.receipt_failed(receipt["receipt_id"], str(exc),
                                retry_after=exc.retry_after if isinstance(exc, RateLimitedError) else 0)
                        raise
            except UnauthorizedError as exc:
                if not self._generation_is_current(generation):
                    continue
                self._invalidate_auth(revoked=True, generation=generation)
                self._fault(str(exc))
                self._status("AUTH_FAILED", str(exc))
                self.stop_event.wait()
                return
            except Exception as exc:
                if self.stop_event.is_set():
                    return
                if not self._generation_is_current(generation):
                    continue
                if self.app.record_fault(f"receipt-{self.index}", "PBX receipt synchronization failed; saved receipts will retry.", recoverable=True):
                    log(f"PBX {self.index + 1} receipt synchronization failed: {exc}")
                delay = exc.retry_after if isinstance(exc, RateLimitedError) else 15.0
            if self.stop_event.wait(delay):
                return

    def _consume_stream(self, response) -> tuple[bool, bool]:
        self._invalidate_auth()
        with self.auth_lock:
            if self.revoked_event.is_set():
                raise UnauthorizedError("Desktop credentials require review before reconnecting.")
            generation = self.auth_generation
        planned = False
        try:
            authenticated, reconnect = self._consume_authenticated_stream(response, generation)
            planned = authenticated and reconnect and not self.cursor_reset_requested
            return authenticated, reconnect
        finally:
            if not planned:
                self._drop_paging()
            self._invalidate_auth()

    def _consume_authenticated_stream(self, response, generation: int) -> tuple[bool, bool]:
        deadline = time.monotonic() + SSE_TEST_TIMEOUT_SECONDS
        watchdog = SocketDeadline(response_socket(response), SSE_TEST_TIMEOUT_SECONDS,
                                  deadline=deadline, message="PBX stream activity exceeded its deadline")

        def activity() -> None:
            self.last_activity = time.monotonic()
            if self.last_activity > deadline:
                raise StreamProtocolError("PBX authenticated handshake exceeded its deadline")

        try:
            with watchdog:
                return self._read_authenticated_stream(response, generation, activity, watchdog)
        except TimeoutError as exc:
            raise StreamProtocolError("PBX stream authentication or heartbeat exceeded its deadline") from exc

    def _read_authenticated_stream(self, response, generation: int, activity, watchdog) -> tuple[bool, bool]:
        authenticated = False
        reconnect_requested = False
        self.cursor_reset_requested = False
        last_wall_activity = time.time()

        def complete_activity() -> None:
            nonlocal last_wall_activity
            now = time.time()
            if authenticated and now - last_wall_activity >= SSE_READ_TIMEOUT_SECONDS:
                raise StreamProtocolError("Live stream was interrupted; buffered notifications discarded")
            last_wall_activity = now
            # Track complete lines for sleep detection. Only dispatched heartbeat
            # or notification events renew the authenticated stream deadline.
            if authenticated:
                self.last_activity = time.monotonic()
            else:
                activity()

        for event in iter_sse_events(response, on_activity=complete_activity, stop_event=self.stop_event,
                                     emit_heartbeats=True):
            if watchdog.expired:
                raise StreamProtocolError("PBX stream activity exceeded its deadline")
            if self.revoked_event.is_set():
                raise UnauthorizedError("Desktop credentials were revoked or changed.")
            if event.retry_ms is not None:
                self.server_retry_seconds = max(0.1, event.retry_ms / 1000.0)
            if event.name == "authenticated":
                if authenticated:
                    raise StreamProtocolError("PBX sent a duplicate authenticated event.")
                try:
                    payload = json.loads(event.data)
                except json.JSONDecodeError as exc:
                    raise StreamProtocolError("PBX sent an invalid authenticated event.") from exc
                if (
                    not isinstance(payload, dict)
                    or payload.get("ok") is not True
                    or safe_string(payload.get("transport")) != "live_sse"
                    or payload.get("protocol_version", 2) != 2
                ):
                    raise StreamProtocolError("PBX rejected the live authentication handshake.")
                with self.auth_lock:
                    if (self.revoked_event.is_set() or generation != self.auth_generation
                            or not self._is_current()):
                        raise UnauthorizedError("Desktop authentication is no longer active.")
                    self._bind_desktop_identity(payload.get("client_id"))
                    generation = self.auth_generation
                    if event.explicit_id and event.event_id and hasattr(self.app, "inbox"):
                        self.app.inbox.advance_cursor(profile_namespace(self.endpoint_cfg), event.event_id, force=True)
                        self.endpoint_cfg["last_stream_id"] = self.app.inbox.cursor(profile_namespace(self.endpoint_cfg))
                    authenticated = True
                    self.authenticated_this_attempt = True
                    self.authenticated_event.set()
                set_stream_read_timeout(response, SSE_READ_TIMEOUT_SECONDS)
                watchdog.renew(self.last_activity + SSE_READ_TIMEOUT_SECONDS)
                self.session_id = bounded_text(payload.get("session_id"), 160)
                self.client_id = bounded_text(payload.get("client_id"), 160)
                self.app.clear_fault(f"endpoint-{self.index}")
                log(f"{endpoint_display_name(self.index, self.endpoint_cfg)} live handshake authenticated")
                self._status("CONNECTING", f"{endpoint_display_name(self.index, self.endpoint_cfg)}: authenticated; waiting for stream activity")
                continue
            if event.name == "_heartbeat" and not authenticated:
                continue
            if not authenticated:
                raise StreamProtocolError(f"PBX sent '{event.name}' before authentication completed.")
            if event.name in {"_heartbeat", "notification", "live_paging"}:
                first_signal = not self.stream_ready.is_set()
                self.last_stream_signal = time.monotonic()
                watchdog.renew(self.last_stream_signal + SSE_READ_TIMEOUT_SECONDS)
                self.stream_ready.set()
                if first_signal:
                    self._status("AUTHENTICATED", f"{endpoint_display_name(self.index, self.endpoint_cfg)}: connected with live stream activity")
            if event.name == "live_paging":
                # An inherited SSE ID belongs to a notification, never a page.
                if self.paging_capable:
                    try:
                        snapshot = json.loads(event.data)
                    except (ValueError, RecursionError):
                        snapshot = {}
                    self._paging_snapshot(snapshot if isinstance(snapshot, dict) else {})
                continue
            if event.name == "notification":
                try:
                    payload = json.loads(event.data)
                except (ValueError, RecursionError):
                    self._quarantine_payload(event.data, event.event_id if event.explicit_id else "", "PBX sent invalid notification JSON.", auth_generation=generation)
                    continue
                self._accept_payload(payload, event.data, event.event_id if event.explicit_id else "", delivery_source="live stream", auth_generation=generation)
            elif event.name == "reconnect":
                reconnect_requested = True
                break
            elif event.name == "cursor_reset":
                # A live-only connection never asks for replay. Do not consume
                # retained events if a server unexpectedly enters recovery mode.
                reconnect_requested = True
                self.cursor_reset_requested = True
                break
            elif event.name == "revoked":
                self._invalidate_auth(revoked=True)
                raise UnauthorizedError("Desktop credentials were revoked or changed. Save updated credentials to reconnect.")
        return authenticated, reconnect_requested

    def _accept_payload(
        self,
        payload: object,
        raw_text: str,
        stream_event_id: str = "",
        *,
        delivery_source: str = "live stream",
        auth_generation: int | None = None,
    ) -> bool:
        # Serialize resume queue retirement with the current-worker check and
        # receipt transaction, so an old socket cannot refill the cleared queue.
        with self.auth_lock, getattr(self.app, "config_lock", nullcontext()):
            if (self.revoked_event.is_set() or not self._is_current()
                    or (auth_generation is not None and not self._generation_is_current(auth_generation))):
                return False
            return self._accept_current_payload(payload, raw_text, stream_event_id, delivery_source=delivery_source)

    def _accept_current_payload(self, payload: object, raw_text: str, stream_event_id: str,
                                *, delivery_source: str) -> bool:
        if self.revoked_event.is_set() or not self._is_current():
            return False
        try:
            validate_payload(payload)
        except (ValueError, TypeError) as exc:
            self._quarantine_payload(payload, stream_event_id, str(exc))
            return False
        if not notification_routed_to_client(payload, self.endpoint_cfg):
            event_id = safe_string(lookup(payload, EVENT_ID_KEYS)) if isinstance(payload, dict) else ""
            log(
                f"{endpoint_display_name(self.index, self.endpoint_cfg)} ignored {delivery_source} notification"
                f"{f' {event_id}' if event_id else ''} outside its desktop route"
            )
            return False
        alert = extract_alert(payload, raw_text)
        try:
            alert.event_id = validate_id(payload.get("id") or payload.get("event_id") or stream_event_id, optional=False)
        except ValueError:
            self._quarantine_payload(payload, stream_event_id, "Notification omitted its published event ID.")
            return False
        if stream_event_id and stream_event_id != alert.event_id:
            self._quarantine_payload(payload, stream_event_id, "SSE ID does not match its notification ID.")
            return False
        alert.stream_id = validate_id(stream_event_id)
        normalize_alert_urls(alert, safe_string(self.endpoint_cfg.get("endpoint")))
        accepted = self.app.accept_alert(self.index, alert, self.signature)
        if accepted:
            log(
                f"{endpoint_display_name(self.index, self.endpoint_cfg)} accepted {delivery_source} "
                f"{alert.kind or 'notification'}{f' {alert.event_id}' if alert.event_id else ''}"
            )
        if alert.stream_id and hasattr(self.app, "inbox"):
            self.endpoint_cfg["last_stream_id"] = self.app.inbox.cursor(profile_namespace(self.endpoint_cfg))
        if accepted and alert.event_id:
            # The same worker reconnects after the PBX's bounded stream closes, so keep its
            # request snapshot current as well as the persisted profile state.
            self.endpoint_cfg["last_event_id"] = alert.event_id
        return accepted

    def _quarantine_payload(self, payload: object, stream_id: str, error: str,
                            *, auth_generation: int | None = None) -> None:
        with self.auth_lock:
            if (self.revoked_event.is_set() or not self._is_current()
                    or (auth_generation is not None and not self._generation_is_current(auth_generation))):
                return
            if not hasattr(self.app, "reject_payload"):
                raise StreamProtocolError(error)
            self.app.reject_payload(self.index, payload, stream_id, error, self.signature)
            self.endpoint_cfg["last_stream_id"] = self.app.inbox.cursor(profile_namespace(self.endpoint_cfg))


class ControlQueue(queue.Queue):
    """Control notifications are bounded; actual alert contents live in SQLite."""
    def __init__(self) -> None:
        super().__init__(maxsize=128)

    def put(self, item, block=True, timeout=None):
        with self.not_full:
            if self._qsize() >= self.maxsize:
                # Remove an obsolete status update, never an alert receipt.
                for index, queued in enumerate(self.queue):
                    if queued[0] == "status":
                        del self.queue[index]
                        break
                else:
                    if item[0] == "status":
                        return
                    self.queue.popleft()
            self._put(item)
            self.unfinished_tasks += 1
            self.not_empty.notify()


class MassNotifyApp:
    def __init__(self, root: Tk, show_settings_on_start: bool) -> None:
        self.root = root
        self.root.withdraw()
        self.root.title(APP_DISPLAY_NAME)
        configure_theme(self.root)
        apply_window_icon(self.root)
        icon = resource_path("favicon.ico")

        self.config_lock = threading.RLock()
        self.config = load_config()
        if getattr(sys, "frozen", False):
            # Retire or repoint the prior per-user startup entry after the
            # installed executable has been renamed; other users do this on
            # their own first launch, without elevated profile modification.
            set_startup_enabled(bool(self.config.get("startup_enabled", True)))
        self.inbox = Inbox(CONFIG_DIR / "notifications.sqlite3")
        self.inbox.expire_active()
        self.inbox.prune(retention_days=int(self.config.get("retention_days", 30)))
        self._last_delivery_tick = time.time()
        self._network_recovery_until = time.monotonic() + NETWORK_RECOVERY_SECONDS
        self.fault_toast = None
        self._scheduled_records: set[str] = set()
        self.stop_event = threading.Event()
        self.wakeup_event = threading.Event()
        self.system_signals = RecoverySignals()
        self.connection_test_event = threading.Event()
        self.worker_lock = threading.RLock()
        self.workers: dict[int, EndpointTransportWorker] = {}
        self.faults_lock = threading.RLock()
        self.ui_queue: queue.Queue[tuple[str, object]] = ControlQueue()
        self.settings_window: SettingsWindow | None = None
        self.incident_windows: dict[tuple[str, str], IncidentResponseWindow] = {}
        self.status_text = "Waiting for PBX connection."
        self.transport_statuses: dict[int, tuple[str, str]] = {}
        self.faults: dict[str, dict] = {}
        self.notification_audio = NotificationAudio(
            tone=self.play_notification_sound,
            stop=lambda: winsound.PlaySound(None, 0) if winsound else None,
            on_error=lambda message: self.record_fault("speech", message),
            on_success=lambda: self.clear_fault("speech"),
            on_activity=self.speech_activity,
            enabled=self.config.get("announcement_tts_enabled", True),
            muted=self.config["audio_muted"], chime_enabled=self.config["chime_enabled"],
            voice=self.config.get("announcement_tts_voice", DEFAULT_VOICE))
        self.paging = paging.LivePaging(self.notification_audio, opening_chime=self.live_page_chime)
        self.paging_available = False
        self.paging_denials = set()
        self.paging_window = None
        self.voice_downloads = VoiceDownloads()
        self.presenter = AlertPresenter(root,
            on_displayed=self.alert_displayed, on_acknowledged=self.alert_acknowledged,
            on_failed=self.alert_failed,
            audio_handler=self.notification_audio.submit,
            cancel_audio=self.notification_audio.cancel,
            image_loader=self.load_alert_image,
            on_incident_response=self.show_incident_response,
            history_loader=self.inbox.history_page,
            can_display=self.can_display_record,
            on_discarded=self._scheduled_records.discard)
        self.tray = TrayIcon(
            on_open=lambda: self.ui_queue.put(("settings", None)),
            on_history=lambda: self.ui_queue.put(("history", None)),
            on_diagnostics=lambda: self.ui_queue.put(("health", None)),
            on_exit=lambda: self.ui_queue.put(("shutdown", None)),
            on_system_event=self.system_signals.signal, icon_path=icon if icon.exists() else None)
        if not self.tray.start():
            self.record_fault("tray", f"Notification tray icon is unavailable: {self.tray.error}")
            show_settings_on_start = True

        self.command_thread = threading.Thread(target=self.command_server, name="CommandServer", daemon=True)
        self.command_thread.start()

        self.monitor_thread = threading.Thread(target=self.monitor_loop, name="PBXMonitor", daemon=True)
        self.monitor_thread.start()

        self.update_thread = threading.Thread(target=self.update_loop, name="AutoUpdater", daemon=True)
        self.update_thread.start()

        self.root.after(200, self.process_ui_queue)

        if show_settings_on_start or not self.is_configured():
            self.root.after(250, self.show_settings)

    def can_display_record(self, record_id: str) -> bool:
        self.check_delivery_resume()
        if record_id.startswith("preview-"):
            return True
        record = self.inbox.record(record_id)
        cfg = self.get_config()
        return bool(record and cfg.get("enabled", True)
                    and record["state"] in {"pending", "displayed"}
                    and (record["expires"] is None or record["expires"] > time.time())
                    and record["namespace"] in {profile_namespace(p) for _, p in active_endpoints(cfg)})

    def load_alert_image(self, alert: AlertData) -> bytes:
        # Never select credentials by hostname: two accounts may share an origin.
        profile = None
        if alert.image_authentication:
            with self.config_lock:
                profiles = [p for _, p in active_endpoints(self.config)
                            if alert.source_namespace and profile_namespace(p) == alert.source_namespace]
                if not self.config.get("enabled", True) or len(profiles) != 1:
                    raise ApiError("The alert's desktop profile is no longer active.")
                profile = dict(profiles[0])
        return fetch_image_bytes(alert.image_url, source_endpoint=alert.source_endpoint,
            endpoint_cfg=self._listening_profile(profile) if profile else None,
            event_id=alert.event_id, image_authentication=alert.image_authentication)

    def _listening_profile(self, profile):
        # Keep the capability consistent on media, incident and connection checks.
        result = dict(profile)
        with self.worker_lock:
            for worker in self.workers.values():
                if (getattr(worker, "paging_capable", False) and worker.signature == endpoint_worker_signature(profile)
                        and worker.paging_namespace == profile_namespace(profile)):
                    result["_live_listener"] = worker
                    break
        return result

    def live_page_chime(self, index: int) -> bytes:
        # Read the saved option on the first chunk without restarting the SSE
        # stream or reusing a stale preference from the transport worker.
        cfg = self.config
        profile = cfg["endpoints"][index]
        if (cfg.get("audio_muted") or not cfg.get("chime_enabled", True)
                or not profile["live_paging_enabled"] or not profile["live_paging_chime"]):
            return b""
        try:
            pcm = paging_chime_pcm(resource_path(AUDIO_DIR_NAME) / DEFAULT_AUDIO_NAME)
        except (OSError, ValueError):
            self.record_fault("paging-chime", "Opening chime unavailable. Live caller audio will still play.")
            return b""
        self.clear_fault("paging-chime")
        return pcm

    def play_notification_sound(self, _alert) -> float:
        if not wants_beep(getattr(_alert, "beep", True)):
            return 0.0
        try:
            # The audio queue lock is held here. Enrollment changes take the
            # config lock before cancelling old audio, so never acquire it here.
            # Settings publish a replacement dict for these three preferences.
            cfg = self.config
            preview = _alert.get("preview_sound") if isinstance(_alert, dict) else None
            if cfg.get("audio_muted") or (not preview and not cfg.get("chime_enabled", True)):
                return 0.0
            duration = play_alert_sound(preview or cfg.get("audio_sound", DEFAULT_AUDIO_NAME))
            self.clear_fault("audio")
            return duration
        except Exception as exc:
            self.record_fault("audio", f"Notification sound could not play: {exc}")
            log(f"Notification sound failed: {exc}")
            return 0.0

    def speech_activity(self, stage: str, voice: str, elapsed: float) -> None:
        log(f"Notification audio {stage}; voice={voice}; elapsed={elapsed:.2f}s")
        self.ui_queue.put(("speech_status", stage))

    def alert_displayed(self, record_id: str) -> None:
        if not record_id.startswith("preview-"):
            self.inbox.mark(record_id, "displayed")

    def alert_acknowledged(self, record_id: str, response: str) -> None:
        if not record_id.startswith("preview-"):
            if response in {"acknowledged", "safe", "need_help", "evacuated"}:
                # Only the separate participant dialog submits a human response.
                self.inbox.mark(record_id, "acknowledged")
            else:
                self.inbox.mark(record_id, response if response in Inbox.TERMINAL else "dismissed")
        self._scheduled_records.discard(record_id)

    def alert_failed(self, record_id: str, error: str) -> None:
        if not record_id.startswith("preview-"):
            self.inbox.failed(record_id, safe_string(error))
        self._scheduled_records.discard(record_id)
        self.record_fault("presentation", "A notification could not be displayed; it will be retried.")
        log(f"Notification rendering failed: {error}")

    def pump_inbox(self) -> None:
        try:
            self.check_delivery_resume()
            cfg = self.get_config()
            if not cfg.get("enabled", True):
                return
            namespaces = {profile_namespace(profile) for _, profile in active_endpoints(cfg)}
            for record in self.inbox.pending(limit=16, excluding=self._scheduled_records, namespaces=namespaces):
                record_id = record["record_id"]
                if record_id in self._scheduled_records or record["namespace"] not in namespaces:
                    continue
                alert = AlertData(**record["payload"])
                expires, effective = alert_expiry(alert), timestamp(alert.effective)
                if expires is not None and expires <= time.time():
                    self.inbox.mark(record_id, "expired")
                    continue
                if effective is not None and effective > time.time():
                    self.inbox.defer(record_id, effective)
                    continue
                alert.incident_id = f"{record['namespace']}:{alert.incident_id}" if alert.incident_id else ""
                if alert.action in {"cancel", "all_clear"}:
                    self.presenter.cancel(alert.incident_id)
                    if alert.action == "cancel":
                        self.inbox.mark(record_id, "cancelled")
                        continue
                    alert.kind = "announcement"
                    alert.priority = "notice"
                self._scheduled_records.add(record_id)
                try:
                    submitted = self.presenter.submit(record_id, alert)
                except Exception as exc:
                    self.alert_failed(record_id, str(exc))
                    continue
                if not submitted:
                    self._scheduled_records.discard(record_id)
                    break
            self.clear_fault("storage")
        except Exception as exc:
            self.record_fault("storage", f"Local notification storage needs attention: {exc}")

    def check_delivery_resume(self) -> None:
        """Tk-thread guard: retire the queue and sockets after sleep/UI suspension.

        This also runs before presentation callbacks, which may precede the first
        inbox pump after Windows resumes. Workers refuse delivery during the gap.
        """
        now = time.time()
        signals = getattr(self, "system_signals", None)
        generation, system_event, suspended = signals.snapshot() if signals else (0, "", False)
        with self.config_lock:
            previous = getattr(self, "_last_delivery_tick", now)
            if not system_event and 0 <= now - previous < DELIVERY_PAUSE_SECONDS:
                self._last_delivery_tick = now
                return
            self.inbox.expire_active(include_displayed=system_event != "network")
            with self.worker_lock:
                # A network or power change cannot reauthorize rejected
                # credentials. Those workers stay fenced until settings change.
                workers = [worker for worker in self.workers.values() if not worker.revoked_event.is_set()]
                for worker in workers:
                    self.workers.pop(worker.index, None)
                    self.transport_statuses.pop(worker.index, None)
            self._last_delivery_tick = now
            if signals:
                signals.complete(generation)
        self.begin_network_recovery()
        for worker in workers:
            worker.stop_event.set()
            if hasattr(self, "paging"):
                self.paging.disconnect(worker)
        if workers:
            def retire():
                for worker in workers:
                    worker.stop()
            threading.Thread(target=retire, name="RetireConnections", daemon=True).start()
        self.wakeup_event.set()

    def begin_network_recovery(self) -> None:
        """Allow Windows to restore the NIC without aging transient faults in sleep."""
        with self.faults_lock:
            self._network_recovery_until = time.monotonic() + NETWORK_RECOVERY_SECONDS
            for key in list(self.faults):
                if self.faults[key].get("recoverable"):
                    del self.faults[key]
        self.ui_queue.put(("status", "Reconnecting after wake; waiting for the network."))

    def evaluate_faults(self) -> None:
        now = time.monotonic()
        with self.faults_lock:
            for key, fault in self.faults.items():
                if not fault.get("notified") and now - fault["started_at"] >= FAULT_NOTIFY_SECONDS:
                    fault["notified"] = True
                    self.ui_queue.put(("fault", (key, fault["token"])))

    def show_history(self) -> None:
        self.presenter.show_history()

    def show_incident_response(self, record_id: str) -> None:
        record = self.inbox.record(record_id)
        if record is None:
            return
        identifier = record["payload"].get("response_incident_id", "")
        key = (record["namespace"], identifier)
        windows = getattr(self, "incident_windows", None)
        if windows is None:
            self.incident_windows = windows = {}
        existing = windows.get(key)
        if existing is not None and existing.window.winfo_exists():
            existing.window.deiconify()
            existing.window.lift()
            return
        for old_key, window in list(windows.items()):
            if not window.window.winfo_exists():
                del windows[old_key]
        cfg = self.get_config()
        profile = next((profile for _, profile in active_endpoints(cfg)
                        if profile_namespace(profile) == record["namespace"]), None)
        if not cfg.get("enabled", True) or profile is None:
            messagebox.showinfo("Incident response", "Enable the original PBX profile to respond to this incident.")
            return
        signature = endpoint_worker_signature(profile)

        def current_profile():
            current = self.get_config()
            if (self.stop_event.is_set() or not current.get("enabled", True)
                    or not any(endpoint_worker_signature(item) == signature
                               and profile_namespace(item) == record["namespace"]
                               for _, item in active_endpoints(current))):
                raise UnauthorizedError("The PBX profile changed. Close this response window and reopen it.")
            signals = getattr(self, "system_signals", None)
            if signals is not None and signals.blocked:
                raise ApiError("Windows is restoring the connection. Retry when the network returns.")

        def request(method, path, body):
            current_profile()
            headers = {"Accept": "application/json", "Content-Type": "application/json",
                       "User-Agent": f"{APP_SHORT_NAME}/{APP_VERSION}",
                       **endpoint_auth_headers(self._listening_profile(profile)), **desktop_client_headers()}
            req = urllib.request.Request(normalize_pbx_address(profile["endpoint"]) + path,
                data=json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None,
                headers=headers, method=method)
            try:
                with open_http_request(req, timeout=10, same_origin=True) as response:
                    with SocketDeadline(response_socket(response), 10):
                        raw = response.read(INCIDENT_RESPONSE_BYTES + 1)
            except urllib.error.HTTPError as exc:
                if exc.code in (400, 403) and method == "GET":
                    exc.close()
                    raise ApiError("The PBX did not confirm a participant assignment for this desktop.") from exc
                raise_http_status(exc)
            if len(raw) > INCIDENT_RESPONSE_BYTES:
                raise StreamProtocolError("Incident response exceeds the safety limit")
            current_profile()
            return json.loads(raw.decode("utf-8"))

        client = IncidentClient(request, self.inbox, record["namespace"], profile["username"], identifier,
                                protect=_protect_with_dpapi, unprotect=_unprotect_with_dpapi,
                                preflight=current_profile, expected_test=record["payload"].get("test_only"))
        windows[key] = IncidentResponseWindow(self.root, client)

    def listener_status(self, index, cfg):
        profile = cfg["endpoints"][index]
        if not profile["live_paging_enabled"]:
            return "Live paging is off."
        if not cfg.get("enabled") or not profile["enabled"]:
            return "Monitoring is off."
        if cfg.get("audio_muted"):
            return "Muted. Live paging is unavailable."
        if profile_namespace(profile) in self.paging_denials:
            return "Paging permission denied. Check enrollment, then select Reconnect."
        if not self.paging_available:
            return "Playback unavailable. Check your Windows output device."
        with self.worker_lock:
            worker = self.workers.get(index)
            if not worker or not worker.authenticated_event.is_set():
                return "Waiting for an authenticated PBX connection."
            current = self.paging.active
            if current and current.owner is worker:
                return current.error or ("Playing a live page." if current.playing else "Connecting to a page.")
            return worker.paging_status

    def refresh_paging(self):
        session = self.paging.active
        if self.paging_window and self.paging_window.session is not session:
            self.paging_window.close()
        if session and not session.cancelled.is_set():
            if not self.paging_window:
                self.paging_window = LivePageWindow(self, session)
            self.paging_window.refresh()
        elif self.paging_window:
            self.paging_window.close()
        settings = self.settings_window
        if (settings and settings.window.winfo_exists()
                and time.monotonic() >= getattr(self, "_next_listener_status", 0)):
            self._next_listener_status = time.monotonic() + .5
            cfg = self.get_config()
            for index, form in enumerate(settings.endpoint_forms):
                state = self.listener_status(index, cfg)
                if any(form[key].get() != cfg["endpoints"][index][key]
                       for key in ("live_paging_enabled", "live_paging_chime")):
                    state = "Save to apply this change."
                if form["paging_state"].cget("text") != state:
                    form["paging_state"].configure(text=state)

    def show_health(self) -> None:
        with self.worker_lock:
            lines = [f"PBX {index + 1}: {state}\n{detail}" for index, (state, detail) in self.transport_statuses.items()]
            for index, worker in self.workers.items():
                skew = getattr(worker, "server_clock_skew", None)
                if skew is not None:
                    lines.append(f"PBX {index + 1}: server HTTP Date differs from this computer by {skew:+.0f} seconds."
                                 + (" Check both clocks; absolute expiry can be affected." if abs(skew) >= 120 else ""))
        with self.faults_lock:
            lines.extend(str(fault["message"]) for fault in self.faults.values())
        counts = self.inbox.statistics()
        lines.insert(0, f"{APP_DISPLAY_NAME} {APP_VERSION}\n{self.status_text}")
        lines.append("Inbox\n" + "\n".join(
            f"{key.replace('_', ' ').capitalize()}: {value}" for key, value in sorted(counts.items())))
        for rejected in self.inbox.quarantined():
            lines.append(f"Rejected notification {rejected['event_id']}: {rejected['error']}")
        lines.append("Delivery receipts retry automatically. Dismiss and read actions stay on this device. "
                     "To retry an incident response, open History and select Unconfirmed only.")
        cfg = self.get_config()
        if hasattr(self, "paging"):
            for index, profile in enumerate(cfg["endpoints"]):
                if profile["endpoint"]:
                    lines.append(f"PBX {index+1} live paging — " + self.listener_status(index, cfg))
        if cfg.get("downloaded_update_tag"):
            lines.append(f"Update {cfg['downloaded_update_tag']} downloaded for administrator review: {cfg.get('downloaded_update_path', '')}")
        if cfg.get("last_update_error"):
            lines.append(f"Update check: {cfg['last_update_error']}")
        RawTextWindow(self.root, "Notification health", "\n\n".join(lines) or "No profiles configured.")

    def export_support_bundle(self) -> None:
        filename = filedialog.asksaveasfilename(title="Save diagnostics", defaultextension=".json", filetypes=[("Diagnostics", "*.json")])
        if filename:
            try:
                export_diagnostics(Path(filename), version=APP_VERSION, statuses=dict(self.transport_statuses),
                    counts=self.inbox.statistics(), update_error=self.get_config().get("last_update_error", ""))
            except OSError as exc:
                messagebox.showerror("Diagnostics", str(exc))

    def reconnect_now(self) -> None:
        if hasattr(self, "paging_denials"):
            self.paging_denials.clear()
        with self.worker_lock:
            workers = list(self.workers.values())
            self.workers.clear()
        for worker in workers:
            worker.stop()
        self.wakeup_event.set()

    def preview_notification(self) -> None:
        self.present_alert(extract_alert({"kind": "announcement", "title": "Local notification preview",
            "body": "This is a local display and sound test. No notification was sent to the PBX or other devices.",
            "priority": "notice", "is_test": True, "test_only": True}, ""))

    def test_announcement_voice(self, voice: str) -> None:
        self.notification_audio.submit("voice-test-" + secrets.token_hex(8),
            {"kind": "announcement", "title": "Voice test",
             "body": "This is a test of your selected announcement voice.", "raw": {"is_test": True}},
            3, time.time() + 30, voice=safe_voice(voice), speech_enabled=True, tone_enabled=False)

    def is_configured(self) -> bool:
        with self.config_lock:
            return bool(active_endpoints(self.config))

    def get_config(self) -> dict:
        with self.config_lock:
            return normalize_config(dict(self.config))

    def get_endpoint_state(self, index: int, key: str) -> str:
        with self.config_lock:
            endpoints = normalize_endpoints(self.config)
            if not 0 <= index < len(endpoints):
                return ""
            endpoint = endpoints[index]
            if key == "last_stream_id" and hasattr(self, "inbox"):
                return self.inbox.cursor(profile_namespace(endpoint))
            return safe_string(endpoint.get(key, ""))

    def _retire_audio_workers(self, indices):
        with self.worker_lock:
            retiring = [self.workers.pop(index) for index in indices if index in self.workers]
            for worker in retiring:
                self.transport_statuses.pop(worker.index, None)
        for worker in retiring:
            worker.stop()
        self.wakeup_event.set()

    def set_audio_muted(self, muted):
        with self.config_lock:
            updated = normalize_config(dict(self.config, audio_muted=bool(muted)))
            save_config(updated)
            self.config = updated
        self.notification_audio.configure(updated["announcement_tts_enabled"], updated["announcement_tts_voice"],
                                          muted=muted, chime_enabled=updated["chime_enabled"])
        if muted:
            self.paging_available = False
        self._retire_audio_workers([i for i, p in enumerate(updated["endpoints"]) if p["live_paging_enabled"]])

    def disable_listener(self, index):
        # Disabling takes effect immediately. Enabling requires saving the profile.
        with self.config_lock:
            updated = normalize_config(self.config)
            if not updated["endpoints"][index]["live_paging_enabled"]:
                return
            updated["endpoints"][index]["live_paging_enabled"] = False
            save_config(updated)
            self.config = updated
        self._retire_audio_workers([index])

    def update_settings(self, *, endpoints: list[dict], enabled: bool,
                        startup_enabled: bool, auto_update_enabled: bool, audio_sound: str,
                        audio_muted: bool | None = None, chime_enabled: bool | None = None,
                        announcement_tts_enabled: bool | None = None,
                        announcement_tts_voice: str | None = None) -> None:
        staged_targets = []
        retired_targets = []
        with self.config_lock:
            previous = normalize_endpoints(self.config)
            new_profiles = normalize_endpoints({"endpoints": endpoints})
            try:
                for index, candidate in enumerate(new_profiles):
                    old = previous[index]
                    secret = candidate.get("password", "")
                    # Settings collects exact plaintext; stored credential references are never reused as passwords.
                    if secret == unprotect_secret(old.get("password", "")):
                        candidate["password"] = old.get("password", "")
                        candidate["credential_revision"] = old.get("credential_revision", 0)
                    else:
                        candidate["credential_revision"] = int(old.get("credential_revision", 0)) + 1
                        if secret and is_windows():
                            target = profile_credential_target(index, "password") + "/" + secrets.token_hex(12)
                            try:
                                _write_windows_credential(target, secret)
                                staged_targets.append(target)
                                candidate["password"] = "cred:" + target
                            except OSError:
                                candidate["password"] = protect_secret(secret)
                        else:
                            candidate["password"] = protect_secret(secret)
                        old_secret = old.get("password", "")
                        if old_secret.startswith("cred:"):
                            retired_targets.append(old_secret[5:])
                    # The Settings form edits an account, not the server-issued
                    # enrollment binding. Retain that binding for an unchanged
                    # origin/username even when the form does not carry it.
                    try:
                        old_origin = normalize_pbx_address(old["endpoint"])
                    except ValueError:
                        old_origin = old["endpoint"]  # An outdated address can still be replaced.
                    if (old_origin, old["username"]) != (normalize_pbx_address(candidate["endpoint"]), candidate["username"]):
                        candidate["desktop_client_id"] = ""
                        candidate["live_polling_until"] = 0
                        for key in ("last_event_id", "last_stream_id", "last_fingerprint"):
                            candidate[key] = ""
                        candidate["recent_event_ids"] = []
                    else:
                        # Preserve state accepted while Settings was open.
                        for key in ("last_event_id", "last_stream_id", "last_fingerprint", "recent_event_ids", "live_polling_until"):
                            candidate[key] = old.get(key, [] if key == "recent_event_ids" else "")
                        candidate["desktop_client_id"] = old.get("desktop_client_id", "")
                updated = normalize_config(dict(self.config, endpoints=new_profiles, enabled=bool(enabled),
                    startup_enabled=bool(startup_enabled), auto_update_enabled=bool(auto_update_enabled),
                    audio_sound=safe_audio_name(audio_sound or DEFAULT_AUDIO_NAME),
                    audio_muted=self.config.get("audio_muted", False) if audio_muted is None else bool(audio_muted),
                    chime_enabled=self.config.get("chime_enabled", True) if chime_enabled is None else bool(chime_enabled),
                    announcement_tts_enabled=(self.config.get("announcement_tts_enabled", True)
                                              if announcement_tts_enabled is None else bool(announcement_tts_enabled)),
                    announcement_tts_voice=safe_voice(announcement_tts_voice or self.config.get("announcement_tts_voice"))))
                save_config(updated)
                self.config = updated
            except Exception:
                for target in staged_targets:
                    try:
                        _delete_windows_credential(target)
                    except OSError:
                        log("Could not remove an unused staged credential")
                raise
        if hasattr(self, "paging"):
            for old, candidate in zip(previous, new_profiles):
                if (not candidate["enabled"] or profile_namespace(old) != profile_namespace(candidate)
                        or old["credential_revision"] != candidate["credential_revision"]):
                    self.notification_audio.cancel_namespace(profile_namespace(old))
            # Fence old audio and streams before the replacement baseline poll.
            with self.worker_lock:
                stale = [w for i, w in self.workers.items() if
                         not enabled or w.signature != endpoint_worker_signature(new_profiles[i])
                         or (w.paging_capable and updated["audio_muted"])]
                for worker in stale:
                    self.workers.pop(worker.index, None)
                    self.transport_statuses.pop(worker.index, None)
            for worker in stale:
                worker.stop()
            for worker in stale:
                self.paging_denials.discard(worker.paging_namespace)
            if updated["audio_muted"]:
                self.paging_available = False
        for target in retired_targets:
            try:
                _delete_windows_credential(target)
            except OSError:
                log("Could not remove a retired credential")
        set_startup_enabled(startup_enabled)
        if hasattr(self, "notification_audio"):
            self.notification_audio.configure(updated["announcement_tts_enabled"], updated["announcement_tts_voice"],
                                              muted=updated["audio_muted"], chime_enabled=updated["chime_enabled"])
            if not updated["announcement_tts_enabled"]:
                self.clear_fault("speech")
            if not enabled:
                self.notification_audio.cancel()
        self.wakeup_event.set()

    def command_server(self) -> None:
        def command(value):
            self.ui_queue.put(("shutdown" if value == "SHUTDOWN" else "settings", None))
        try:
            sll_ipc.serve(CONFIG_DIR, self.stop_event, command, protect_secret)
        except Exception as exc:
            self.record_fault("ipc", f"Local control unavailable: {exc}")

    def record_fault(self, key: str, message: str, *, recoverable: bool = False) -> bool:
        with self.faults_lock:
            if recoverable and time.monotonic() < getattr(self, "_network_recovery_until", 0):
                return False
            is_new = key not in self.faults
            fault = self.faults.setdefault(key, {"started_at": time.monotonic(), "notified": False,
                                               "token": secrets.token_hex(8)})
            if fault.get("recoverable") and not recoverable:
                # An authentication/configuration failure is a new fault, even if
                # a connection interruption previously occupied the same key.
                fault.update(started_at=time.monotonic(), notified=False, token=secrets.token_hex(8))
                is_new = True
            fault["recoverable"] = recoverable
            fault["message"] = message
        if is_new:
            self.ui_queue.put(("status", self.status_text))
        return is_new

    def clear_fault(self, key: str | None = None) -> None:
        with self.faults_lock:
            changed = bool(self.faults) if key is None else key in self.faults
            if key is None:
                self.faults.clear()
            else:
                self.faults.pop(key, None)
        if changed:
            self.ui_queue.put(("status", self.status_text))

    def set_transport_status(self, index: int, state: str, detail: str) -> None:
        with self.worker_lock:
            self.transport_statuses[index] = (state, detail)
            states = [value[0] for value in self.transport_statuses.values()]
            live_count = sum(state in {"AUTHENTICATED", "POLLING"} for state in states)
            if live_count == len(states) and live_count:
                self.status_text = f"Connected: {live_count}/{len(states)} PBX profiles."
                if "POLLING" in states:
                    self.status_text += " Live polling active."
            elif live_count:
                self.status_text = f"Degraded: {live_count}/{len(states)} PBX profiles connected. {detail}"
            else:
                self.status_text = detail
        self.ui_queue.put(("status", self.status_text))

    def accept_alert(self, index: int, alert: AlertData, worker_signature: str = "") -> bool:
        with self.config_lock:
            now = time.time()
            signals = getattr(self, "system_signals", None)
            if signals is not None and signals.blocked:
                return False
            gap = now - getattr(self, "_last_delivery_tick", now)
            if gap < 0 or gap >= DELIVERY_PAUSE_SECONDS:
                return False  # The UI must discard the suspended session first.
            if not self.config.get("enabled", True) or self.stop_event.is_set():
                return False
            endpoints = self.config["endpoints"]
            if not 0 <= index < len(endpoints):
                return False
            endpoint = endpoints[index]
            if not endpoint.get("enabled", True):
                return False
            if worker_signature and endpoint_worker_signature(endpoint) != worker_signature:
                return False
            namespace = profile_namespace(endpoint)
            alert.source_name = safe_string(endpoint.get("name")) or f"PBX {index + 1}"
            alert.source_namespace = namespace
            event_id = validate_id(alert.event_id or alert.fingerprint, optional=False)
            if alert.kind.lower() == "announcement":
                # Freeze the earliest original deadline at first receipt. Legacy
                # messages without publication time use this receipt only once.
                deadline = notification_expiry(asdict(alert), received_at=now)
                alert.delivery_expires_at = datetime.fromtimestamp(
                    deadline, timezone.utc).isoformat()
            expires = alert_expiry(alert)
            effective = timestamp(alert.effective)
            state = "expired" if expires is not None and (expires <= now or (
                effective is not None and expires <= effective)) else "pending"
            # Receipt and transport cursor advance together in one durable transaction.
            saved_alert = asdict(alert)
            saved_alert.update(raw={}, raw_text="", xml_payload="", recent_events="")
            if alert.test_only:
                saved_alert["raw"] = {"is_test": True}
            elif isinstance(alert.raw, dict):
                saved_alert["raw"] = {key: alert.raw[key] for key in ("is_test", "test", "test_only", "status") if key in alert.raw}
            record_id, created = self.inbox.receive(namespace, event_id, saved_alert,
                revision=alert.revision, incident_id=alert.incident_id,
                stream_id=alert.stream_id, state=state, receipt_event_id=event_id)
            if alert.action in {"cancel", "all_clear"} and alert.incident_id:
                self.inbox.cancel_incident(namespace, alert.incident_id, except_record=record_id)
            endpoint["last_event_id"] = event_id
            endpoint["last_stream_id"] = self.inbox.cursor(namespace)
        self.clear_fault("storage")
        return created

    def reject_payload(self, index: int, payload: object, stream_id: str, error: str, worker_signature: str) -> None:
        with self.config_lock:
            endpoint = self.config["endpoints"][index]
            if (not self.config.get("enabled", True) or not endpoint.get("enabled", True)
                    or self.stop_event.is_set() or endpoint_worker_signature(endpoint) != worker_signature):
                return
            event_id = stream_id or (payload.get("id", "") if isinstance(payload, dict) else "")
            try:
                event_id = validate_id(event_id, optional=False)
            except ValueError:
                try:
                    serialized = json.dumps(payload, ensure_ascii=True)
                except (ValueError, RecursionError):
                    serialized = error
                event_id = "invalid-" + hashlib.sha256(serialized.encode("utf-8")).hexdigest()
            self.inbox.quarantine(profile_namespace(endpoint), event_id, payload, error, stream_id=stream_id)
        self.record_fault(f"protocol-{index}", "A PBX notification could not be interpreted. It was retained for review; open Health for details.")

    def bind_desktop_identity(self, index: int, signature: str, identifier: str) -> None:
        with self.config_lock:
            profile = self.config["endpoints"][index]
            if endpoint_worker_signature(profile) != signature:
                raise StreamProtocolError("The desktop profile changed during authentication.")
            staged = normalize_config(self.config)
            staged["endpoints"][index].update(desktop_client_id=identifier, last_stream_id="", last_event_id="", live_polling_until=0)
            save_config(staged)
            self.inbox.expire_active(profile_namespace(profile), include_displayed=False)
            self.config = staged

    def remember_polling_fallback(self, index: int, signature: str, *, retry_after: float = 86400) -> None:
        with self.config_lock:
            endpoint = self.config["endpoints"][index]
            if endpoint_worker_signature(endpoint) != signature:
                return
            staged = normalize_config(self.config)
            staged["endpoints"][index]["live_polling_until"] = time.time() + min(86400, max(1, retry_after))
            try:
                save_config(staged)
            except OSError as exc:
                log(f"Could not remember live polling preference: {exc}")
                return
            self.config = staged
        log(f"PBX {index + 1}: using live polling; retained records form a discard baseline.")

    def monitor_loop(self) -> None:
        next_device_check = 0.0
        next_maintenance = time.monotonic() + 3600
        while not self.stop_event.is_set():
            try:
                with self.config_lock:
                    cfg = normalize_config(dict(self.config))
                desired = dict(active_endpoints(cfg)) if cfg.get("enabled", True) else {}
                wants_pages = not cfg.get("audio_muted") and any(p["live_paging_enabled"] for p in desired.values())
                now = time.monotonic()
                if not wants_pages or now < self.paging.output_retry:
                    self.paging_available = False
                    next_device_check = 0.0
                elif now >= next_device_check:
                    self.paging_available = StreamingPlayback.available()
                    next_device_check = now + 3
                retiring = []
                with self.worker_lock:
                    for index, worker in list(self.workers.items()):
                        candidate = desired.get(index)
                        changed = candidate is None or worker.signature != endpoint_worker_signature(candidate)
                        capable = bool(candidate and candidate["live_paging_enabled"] and self.paging_available
                                       and profile_namespace(candidate) not in self.paging_denials)
                        if changed or worker.paging_capable != capable or not worker.thread.is_alive():
                            retiring.append(worker)
                            self.workers.pop(index, None)
                            self.transport_statuses.pop(index, None)
                    for index, endpoint_cfg in desired.items():
                        signals = getattr(self, "system_signals", None)
                        if index not in self.workers and not (signals is not None and signals.blocked):
                            endpoint_cfg["last_stream_id"] = self.inbox.cursor(profile_namespace(endpoint_cfg))
                            worker = EndpointTransportWorker(self, index, endpoint_cfg)
                            self.workers[index] = worker
                            worker.start()
                for worker in retiring:
                    worker.stop()
                if not desired:
                    self.status_text = monitoring_idle_status(cfg)
                    self.ui_queue.put(("status", self.status_text))
                self.evaluate_faults()
                if time.monotonic() >= next_maintenance:
                    self.inbox.prune(retention_days=cfg.get("retention_days", 30))
                    next_maintenance = time.monotonic() + 3600
                self.clear_fault("monitor")
            except Exception as exc:
                self.record_fault("monitor", f"Monitoring needs attention: {exc}")
                log(f"Monitor recovered from error: {exc}")
            self.wakeup_event.wait(1)
            self.wakeup_event.clear()

    def update_loop(self) -> None:
        if self.stop_event.wait(10):
            return
        while not self.stop_event.is_set():
            try:
                self.check_for_updates_if_due()
            except Exception as exc:
                log(f"auto update loop failed: {exc}")
            if self.stop_event.wait(UPDATE_RETRY_WAKE_SECONDS):
                break

    def record_current_release(self, release: dict) -> None:
        with self.config_lock:
            self.config["last_update_release_id"] = safe_string(release.get("id"))
            self.config["last_update_release_name"] = (
                safe_string(release.get("name")) or safe_string(release.get("tag_name"))
            )
            self.config["last_update_release_tag"] = safe_string(release.get("tag_name"))
            self.config["pending_update_release_id"] = ""
            self.config["last_update_error"] = ""
            self.config = normalize_config(self.config)
            save_config(self.config)

    def check_for_updates_if_due(self) -> None:
        cfg = self.get_config()
        if not cfg.get("auto_update_enabled", False) or self.presenter.has_active_critical:
            return
        now = time.time()
        if now - float(cfg.get("last_update_check_ts", 0) or 0) < UPDATE_CHECK_SECONDS:
            return
        result = {"last_update_check_ts": now, "last_update_error": ""}
        try:
            release = fetch_latest_github_release(cfg.get("update_channel", "stable"))
            if release:
                archive = sll_updates.cached_release(release, UPDATE_DIR)
                needs_download = archive is None
                if needs_download:
                    result.update(downloaded_update_release_id="", downloaded_update_path="", downloaded_update_tag="")
                    archive = download_update_installer(release)
                sll_updates.cleanup_downloads(UPDATE_DIR, keep=(archive,))
                result.update(downloaded_update_release_id=release["id"],
                    downloaded_update_path=str(archive), downloaded_update_tag=release["tag_name"])
                if needs_download or release["id"] != cfg.get("downloaded_update_release_id"):
                    self.ui_queue.put(("update_ready", release["tag_name"]))
            else:
                result.update(downloaded_update_release_id="", downloaded_update_path="", downloaded_update_tag="")
                sll_updates.cleanup_downloads(UPDATE_DIR)
        except Exception as exc:
            result["last_update_error"] = safe_string(exc)
            log(f"Update download check failed: {exc}")
        with self.config_lock:
            staged = {**self.config, **result}
            save_config(staged)
            self.config = staged

    def process_ui_queue(self) -> None:
        try:
            self._process_ui_queue()
            self.clear_fault("ui-dispatch")
        except Exception as exc:
            self.record_fault("ui-dispatch", "The notification display needs attention; retrying automatically.")
            log(f"UI dispatch recovered from error: {type(exc).__name__}")
        finally:
            if not self.stop_event.is_set():
                self.root.after(100, self.process_ui_queue)

    def _process_ui_queue(self) -> None:
        self.check_delivery_resume()
        if hasattr(self, "paging"):
            try:
                self.refresh_paging()
            except Exception:
                self.paging.stop(self.paging.active)
                self.record_fault("paging-ui", "Live page controls are unavailable. Playback stopped.")
        toast = getattr(self, "fault_toast", None)
        if toast is not None:
            with self.faults_lock:
                fault = self.faults.get(toast.fault_key)
                if fault is None or fault["token"] != toast.fault_token:
                    toast.hide()
                    self.fault_toast = None
        deadline = time.monotonic() + 0.015
        for _ in range(32):
            if time.monotonic() > deadline:
                break
            try:
                kind, value = self.ui_queue.get_nowait()
            except queue.Empty:
                break
            try:
                if kind == "fault":
                    key, token = value
                    with self.faults_lock:
                        fault = self.faults.get(key)
                        if fault is None or fault["token"] != token:
                            continue  # Resolved/replaced while queued, including wake.
                        message = fault["message"]
                    if getattr(self, "fault_toast", None) is not None:
                        self.fault_toast.hide()
                    self.fault_toast = FaultToast(self, message)
                    self.fault_toast.fault_key, self.fault_toast.fault_token = key, token
                elif kind == "speech_status":
                    if self.settings_window is not None and self.settings_window.window.winfo_exists():
                        messages = {"preparing": "Preparing speech…", "playing": "Reading aloud…",
                                    "finished": "Speech finished.", "cancelled": "Speech stopped."}
                        self.settings_window.tts_status_var.set(messages.get(value,
                            "Speech unavailable. See Health for details."))
                elif kind == "settings":
                    self.show_settings()
                elif kind == "history":
                    self.show_history()
                elif kind == "health":
                    self.show_health()
                elif kind == "update_ready":
                    self.status_text = f"Update {value} downloaded. Open Health for administrator deployment details."
                    if self.settings_window is not None and self.settings_window.window.winfo_exists():
                        self.settings_window.status_label.configure(text=self.status_text)
                elif kind == "shutdown":
                    self.shutdown()
                    return
                elif kind == "status":
                    with self.worker_lock:
                        states = [item[0] for item in self.transport_statuses.values()]
                    live = sum(state in {"AUTHENTICATED", "POLLING"} for state in states)
                    with self.faults_lock:
                        has_faults = bool(self.faults)
                    self.tray.update("healthy" if live and live == len(states) and not has_faults else "degraded" if live else "offline", safe_string(value))
                    if self.settings_window is not None and self.settings_window.window.winfo_exists():
                        self.settings_window.status_label.configure(text=safe_string(value))
                elif kind == "test_result" and isinstance(value, tuple) and len(value) == 2:
                    callback, message = value
                    callback(message)
            except Exception as exc:
                log(f"UI dispatch failed: {exc}")
        if not self.stop_event.is_set():
            self.pump_inbox()

    def present_alert(self, alert: AlertData) -> None:
        # Compatibility for explicit previews only. Network delivery uses pump_inbox.
        self.presenter.submit("preview-" + secrets.token_hex(8), alert)

    def show_settings(self) -> None:
        if self.settings_window is not None and self.settings_window.window.winfo_exists():
            self.settings_window.window.deiconify()
            self.settings_window.window.lift()
            self.settings_window.window.focus_force()
            return
        self.settings_window = SettingsWindow(self)

    def transport_is_authenticated(self, index: int, endpoint_cfg: dict) -> bool:
        """Use the live worker as the connection test when it is already healthy."""
        with self.worker_lock:
            worker = self.workers.get(index)
            status = self.transport_statuses.get(index)
            if (worker is None or not worker.thread.is_alive() or status is None
                    or status[0] not in {"AUTHENTICATED", "POLLING"}
                    or worker.signature != endpoint_worker_signature(endpoint_cfg)):
                return False
            now = time.monotonic()
            if status[0] == "POLLING":
                freshness = max(45, worker.poll_interval_seconds + 10)
            else:
                freshness = 45
            return (worker.last_stream_signal > 0 and now - worker.last_stream_signal < freshness
                    and now - worker.last_activity < max(freshness, SSE_READ_TIMEOUT_SECONDS))

    def test_now(self, callback) -> None:
        if self.connection_test_event.is_set():
            self.ui_queue.put(("test_result", (callback, "A connection test is already running.")))
            return
        self.connection_test_event.set()

        def worker() -> None:
            failures: list[str] = []
            successes = 0
            message = "Connection test ended unexpectedly."
            try:
                with self.config_lock:
                    cfg = normalize_config(dict(self.config))
                endpoints = active_endpoints(cfg)
                if not endpoints:
                    message = "No active endpoints are configured."
                    return

                for index, endpoint_cfg in endpoints:
                    try:
                        if self.transport_is_authenticated(index, endpoint_cfg):
                            successes += 1
                            continue
                        with self.worker_lock:
                            existing = self.workers.get(index)
                        if existing is not None and existing.signature == endpoint_worker_signature(endpoint_cfg):
                            # Never consume another server stream slot just to
                            # test the same running monitor.
                            existing.stream_ready.wait(20)
                            if self.transport_is_authenticated(index, endpoint_cfg):
                                successes += 1
                                continue
                            raise StreamProtocolError("The monitor has no recent heartbeat or notification. Check Health and the PBX streaming/proxy configuration.")
                        endpoint_cfg = self._listening_profile(endpoint_cfg)
                        data, _raw, _server_time = fetch_endpoint(pbx_recent_url(endpoint_cfg, limit=1),
                            endpoint_auth_headers(endpoint_cfg), include_server_time=True)
                        ensure_api_ok(data)
                        ordered_reconciliation(data)
                        if desktop_transport_preference(data) == "json_poll":
                            successes += 1
                            continue
                        try:
                            response = open_sse_response(
                                endpoint_cfg,
                                timeout=SSE_TEST_TIMEOUT_SECONDS,
                                read_timeout=SSE_TEST_TIMEOUT_SECONDS,
                            )
                        except StreamCapacityError:
                            # Older PBXs may omit negotiation capabilities but
                            # explicitly permit the authenticated polling fallback.
                            successes += 1
                            continue
                        set_stream_read_timeout(response, 25)
                        watchdog = SocketDeadline(response_socket(response), 25)
                        try:
                            handshake_ok = False
                            stream_ok = False
                            deadline = watchdog.deadline

                            def enforce_test_deadline() -> None:
                                if time.monotonic() > deadline:
                                    raise ApiError("Authenticated handshake test timed out.")

                            for event in iter_sse_events(response, on_activity=enforce_test_deadline, emit_heartbeats=True):
                                if handshake_ok and event.name in {"_heartbeat", "notification", "live_paging"}:
                                    stream_ok = True
                                    break
                                if event.name == "_heartbeat" and not handshake_ok:
                                    continue
                                if event.name != "authenticated" or handshake_ok:
                                    raise StreamProtocolError(
                                        f"PBX sent '{event.name}' before the authenticated handshake."
                                    )
                                payload = json.loads(event.data)
                                handshake_ok = (
                                    isinstance(payload, dict)
                                    and payload.get("ok") is True
                                    and safe_string(payload.get("transport")) == DELIVERY_LIVE
                                    and payload.get("protocol_version", 2) == 2
                                )
                                if not handshake_ok:
                                    break
                            if watchdog.expired:
                                raise ApiError("Authenticated handshake test exceeded its deadline.")
                            if not handshake_ok:
                                raise StreamProtocolError("Authenticated handshake was not received.")
                            if not stream_ok:
                                raise StreamProtocolError("Authentication succeeded, but no heartbeat or notification arrived. Check the PBX streaming/proxy configuration.")
                        finally:
                            watchdog.cancel()
                            shutdown_socket(response_socket(response))
                            response.close()
                        successes += 1
                    except Exception as exc:
                        failures.append(f"{endpoint_display_name(index, endpoint_cfg)}: {exc}")

                if failures:
                    message = f"Test completed: {successes}/{len(endpoints)} OK. " + " | ".join(failures[:2])
                else:
                    message = (
                        f"Connection verified: {successes}/{len(endpoints)} authenticated with live delivery checks. "
                        "Use Local preview to test display and sound; this test does not send an announcement."
                    )
            except Exception as exc:
                message = f"Connection test failed: {safe_string(exc)}"
                failures.append(message)
            finally:
                self.connection_test_event.clear()
                if failures:
                    log(message)
                self.ui_queue.put(("test_result", (callback, message)))

        threading.Thread(target=worker, name="EndpointTest", daemon=True).start()

    def shutdown(self) -> None:
        if self.stop_event.is_set():
            return
        self.stop_event.set()
        self.wakeup_event.set()
        if hasattr(self, "paging"):
            self.paging.close()
            if self.paging_window:
                self.paging_window.close()
        self.presenter.shutdown()
        self.notification_audio.close()
        self.voice_downloads.cancel()
        with self.worker_lock:
            workers = list(self.workers.values())
            self.workers.clear()
        # Socket shutdown and auth locks can themselves wait on a transport
        # thread. Keep both stop and join off Tk, with a UI-enforced deadline.
        shutdown_deadline = time.monotonic() + 3
        def finish():
            try:
                for worker in workers:
                    worker.stop()
                for worker in workers:
                    worker.thread.join(max(0, shutdown_deadline - time.monotonic()))
                if hasattr(self, "paging") and self.paging.thread:
                    self.paging.thread.join(max(0, shutdown_deadline - time.monotonic()))
            finally:
                self._shutdown_ready.set()
        self._shutdown_ready = threading.Event()
        threading.Thread(target=finish, name="Shutdown", daemon=True).start()
        def poll():
            if self._shutdown_ready.is_set() or time.monotonic() >= shutdown_deadline:
                if hasattr(self, "tray") and self.tray is not None:
                    self.tray.stop()
                self.root.destroy()
            else:
                self.root.after(50, poll)
        self.root.after(50, poll)


def main() -> None:
    if len(sys.argv) == 4 and sys.argv[1] == "--speech-worker":
        from sll_speech_worker import run_worker
        try:
            run_worker(Path(sys.argv[2]), int(sys.argv[3]))
        except Exception:
            raise SystemExit(1) from None
        return
    if len(sys.argv) == 3 and sys.argv[1] == "--check-announcement-audio":
        from sll_speech_probe import check
        try:
            report = check(sys.modules[__name__])
            Path(sys.argv[2]).write_text(json.dumps(report), encoding="utf-8")
        except Exception:
            raise SystemExit(1) from None
        return
    if len(sys.argv) == 4 and sys.argv[1] == "--synthesize-announcement":
        from sll_speech import synthesize_file
        try:
            synthesize_file(Path(sys.argv[2]), Path(sys.argv[3]))
        except Exception:
            raise SystemExit(1) from None
        return
    if "--check-presentation" in sys.argv:
        from sll_presentation_probe import check_presentation
        try:
            check_presentation(SettingsWindow._configure_style)
            from sll_paging_probe import check_paging
            check_paging(sys.modules[__name__])
        except Exception:
            raise SystemExit(1) from None
        return
    if "--uninstall" in sys.argv:
        messagebox.showinfo(APP_DISPLAY_NAME, "Use Windows Installed Apps to uninstall this managed installation.")
        return
    background = "--background" in sys.argv
    try:
        config = load_config()
    except Exception as exc:
        messagebox.showerror("Settings need attention", str(exc))
        return
    if background and not config.get("startup_enabled", True):
        return
    if not acquire_single_instance():
        for _ in range(10):
            if notify_existing_instance(show_settings=not background):
                break
            time.sleep(0.15)
        return

    root = Tk()
    try:
        app = MassNotifyApp(root, show_settings_on_start=not background)
    except Exception as exc:
        root.withdraw()
        messagebox.showerror("Unable to start notification monitoring", str(exc), parent=root)
        root.destroy()
        return
    root.protocol("WM_DELETE_WINDOW", app.shutdown)
    root.mainloop()


if __name__ == "__main__":
    main()
