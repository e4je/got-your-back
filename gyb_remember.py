"""Protected Windows desktop credentials for operator and personal login.

The operator's OAuth refresh token is the one credential that can mint
signJwt requests, so it is never written in plaintext.  On Windows the
whole record (refresh token + operator email + service-account binding)
is encrypted with DPAPI (CryptProtectData, current-user scope) through
ctypes -- no pywin32 dependency -- and stored as an opaque blob in the
config folder.  Copying the file to another Windows account or machine
makes it undecryptable. Desktop login storage fails closed if DPAPI is
unavailable. The personal account envelope exposes only the client ID.
"""

from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
from pathlib import Path

LOGIN_FILENAME = "operator-login.bin"
_ENTROPY = b"GYB operator login v1"
_CRYPTPROTECT_UI_FORBIDDEN = 0x1


# Shared with the core. Only the authorization page initiates browser login.
CLOUD_SCOPE = 'https://www.googleapis.com/auth/cloud-platform'
OPERATOR_CLIENT_ID = '297408095146-fug707qsjv4ikron0hugpevbrjhkmsk7.apps.googleusercontent.com'
OPERATOR_CLIENT_SECRET = 'qM3dP8f_4qedwzWQE1VR4zzU'
OPERATOR_SCOPES = (CLOUD_SCOPE, "openid")


def operator_credentials(record: dict):
    """Build unrefreshed credentials for a previously checked operator binding."""
    from google.oauth2.credentials import Credentials

    # No scopes on refresh: google-auth would put them in the refresh
    # POST, and Google rejects (invalid_scope) any scope the saved
    # token was not originally granted -- older logins predate the
    # openid addition.  Omitting scope keeps the granted set.
    return Credentials(
        token=None, refresh_token=record["refresh_token"],
        token_uri="https://oauth2.googleapis.com/token",
        client_id=OPERATOR_CLIENT_ID, client_secret=OPERATOR_CLIENT_SECRET,
        scopes=None)


def project_of(service_account: str) -> str:
    """Project id embedded in a service-account email, or ''."""
    _, _, domain = (service_account or "").strip().lower().partition("@")
    suffix = ".iam.gserviceaccount.com"
    return domain[: -len(suffix)] if domain.endswith(suffix) else ""


def supported() -> bool:
    return sys.platform.startswith("win")


# ------------------------------------------------------------------ DPAPI

def _dpapi(data: bytes, protect: bool) -> bytes:
    import ctypes
    from ctypes import wintypes

    class DataBlob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD),
                    ("pbData", ctypes.POINTER(ctypes.c_char))]

    def blob(raw: bytes) -> DataBlob:
        buffer = ctypes.create_string_buffer(raw, len(raw))
        return DataBlob(len(raw), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    source = blob(data)
    entropy = blob(_ENTROPY)
    result = DataBlob()
    func = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    ok = func(ctypes.byref(source), None, ctypes.byref(entropy), None, None,
              _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(result))
    if not ok:
        raise OSError("DPAPI operation failed")
    try:
        return ctypes.string_at(result.pbData, result.cbData)
    finally:
        kernel32.LocalFree(result.pbData)


def _protect(data: bytes) -> bytes:
    return _dpapi(data, True)


def _unprotect(data: bytes) -> bytes:
    return _dpapi(data, False)


# ------------------------------------------------------------------ store

def login_path(config_dir) -> Path:
    return Path(config_dir) / LOGIN_FILENAME


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".gyb-credential-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def save_personal(path, data: dict) -> bool:
    """Only the public client ID is needed by the GUI when switching clients."""
    if not supported():
        return False
    try:
        blob = _protect(json.dumps(data).encode("utf-8"))
        envelope = {"client_id": data["client_id"], "dpapi": base64.b64encode(blob).decode("ascii")}
        _atomic_write(Path(path), json.dumps(envelope).encode("utf-8"))
        return True
    except Exception:
        return False


def read_personal(envelope: dict) -> dict:
    record = json.loads(_unprotect(base64.b64decode(envelope["dpapi"], validate=True)))
    if record["client_id"] != envelope["client_id"]:
        raise ValueError("OAuth client mismatch")
    return record


def save_login(config_dir, *, refresh_token: str, operator_email: str,
               service_account: str, protector=None) -> bool:
    """Encrypt and atomically store the login.  False when unavailable."""
    if not refresh_token or not service_account:
        return False
    if protector is None:
        if not supported():
            return False
        protector = _protect
    record = {
        "v": 1,
        "refresh_token": refresh_token,
        "operator_email": (operator_email or "").strip().lower(),
        "service_account": service_account.strip().lower(),
        "project": project_of(service_account),
    }
    try:
        blob = protector(json.dumps(record).encode("utf-8"))
        _atomic_write(login_path(config_dir), blob)
    except Exception:
        return False
    return True


def load_login(config_dir, unprotector=None) -> dict | None:
    """Decrypt the stored login, or None for absent/corrupt/foreign data."""
    if unprotector is None:
        if not supported():
            return None
        unprotector = _unprotect
    try:
        blob = login_path(config_dir).read_bytes()
        record = json.loads(unprotector(blob).decode("utf-8"))
    except Exception:
        return None
    if not isinstance(record, dict) or not record.get("refresh_token") \
            or not record.get("service_account"):
        return None
    return record


def clear_login(config_dir) -> bool:
    """Delete the stored login; True when a file was removed."""
    try:
        login_path(config_dir).unlink()
        return True
    except OSError:
        return False


def binding_matches(record: dict, service_account: str) -> bool:
    """A remembered login is only for the service account it was saved with."""
    wanted = (service_account or "").strip().lower()
    return bool(wanted) and record.get("service_account") == wanted \
        and record.get("project", "") == project_of(wanted)


def login_status(config_dir, unprotector=None) -> dict | None:
    """Display metadata (never the token) for the auth page, or None."""
    record = load_login(config_dir, unprotector)
    if record is None:
        return None
    return {
        "operator_email": record.get("operator_email", ""),
        "service_account": record.get("service_account", ""),
        "project": record.get("project", ""),
    }
