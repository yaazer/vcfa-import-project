"""Saved vCenter credentials -- through the OS's own secret store, and nothing else.

Opt-in: nothing is saved here unless `auth save` (CLI) or "Save to this machine"
(console, admin only) is used. Windows: the password is protected with DPAPI
(`CryptProtectData`), which ties decryption to the signed-in Windows account --
nobody and nothing can read it back without that account, not even on this same
disk. Linux: the password goes through the desktop/session keyring via the
`secret-tool` CLI (libsecret), the same mechanism most Linux credential managers
use; never shelled out to with the password on argv. Anywhere neither is available,
`save()` refuses outright -- there is no weaker fallback, no custom cipher, and no
key-file-beside-ciphertext scheme.

A small *non-secret* pointer (server + user, never a password) is kept alongside so
a bare `discover` with no flags at all still knows whose saved credential to try;
see `remember_last`/`last_account`.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from shutil import which
from typing import Optional, Tuple

SERVICE = "vcfa-import"
SECRET_TOOL_TIMEOUT = 5  # seconds; a locked keyring must never hang a request


class SecretStoreError(Exception):
    """Saving or reading a saved credential failed, or isn't possible here."""


def available() -> bool:
    """Whether this platform has a secret store this module can use."""
    if sys.platform == "win32":
        return True
    if sys.platform.startswith("linux"):
        return which("secret-tool") is not None
    return False


def _key(server: str, user: str) -> str:
    from .vcenter import normalize_server
    return "{}|{}".format(normalize_server(server), (user or "").strip().lower())


def _config_dir(create: bool = True) -> Path:
    """VCFA_CONFIG_DIR overrides this everywhere (tests, ui_stress.py, web_demo.py,
    demo.py all set it) so nothing here ever touches a real user's saved credentials
    or last-used account. `create=False` on a read path: looking something up must
    never have the side effect of creating the directory."""
    override = os.environ.get("VCFA_CONFIG_DIR")
    if override:
        base = Path(override)
    elif sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or Path.home())
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    d = base / "vcfa-import" if not override else base
    if create:
        d.mkdir(parents=True, exist_ok=True)
    return d


# ----------------------------------------------------------------- Windows (DPAPI)
def _dpapi_store_path(create: bool = True) -> Path:
    return _config_dir(create=create) / "vcenter-auth.json"


def _dpapi_protect(data: bytes) -> bytes:
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    buf = ctypes.create_string_buffer(data, len(data))
    inblob = DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    outblob = DATA_BLOB()
    if not ctypes.windll.crypt32.CryptProtectData(   # type: ignore[attr-defined]
            ctypes.byref(inblob), "vcfa-import vCenter credential", None, None, None, 0, ctypes.byref(outblob)):
        raise SecretStoreError("Windows DPAPI refused to protect the credential")
    try:
        return ctypes.string_at(outblob.pbData, outblob.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(outblob.pbData)   # type: ignore[attr-defined]


def _dpapi_unprotect(data: bytes) -> bytes:
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    buf = ctypes.create_string_buffer(data, len(data))
    inblob = DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    outblob = DATA_BLOB()
    if not ctypes.windll.crypt32.CryptUnprotectData(   # type: ignore[attr-defined]
            ctypes.byref(inblob), None, None, None, None, 0, ctypes.byref(outblob)):
        raise SecretStoreError("Windows DPAPI could not unprotect the credential "
                               "(a different Windows account, or it was tampered with)")
    try:
        return ctypes.string_at(outblob.pbData, outblob.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(outblob.pbData)   # type: ignore[attr-defined]


def _win_save(server: str, user: str, password: str) -> None:
    path = _dpapi_store_path()
    store = json.loads(path.read_text("utf-8")) if path.exists() else {}
    store[_key(server, user)] = {"server": server, "user": user,
                                 "blob": _dpapi_protect(password.encode("utf-8")).hex()}
    path.write_text(json.dumps(store), encoding="utf-8")


def _win_load(server: str, user: str) -> Optional[str]:
    path = _dpapi_store_path(create=False)
    if not path.exists():
        return None
    entry = (json.loads(path.read_text("utf-8")) or {}).get(_key(server, user))
    if not entry:
        return None
    try:
        return _dpapi_unprotect(bytes.fromhex(entry["blob"])).decode("utf-8")
    except SecretStoreError:
        return None


def _win_has(server: str, user: str) -> bool:
    """Whether an entry exists, without unprotecting it (no DPAPI decrypt)."""
    path = _dpapi_store_path(create=False)
    if not path.exists():
        return False
    return _key(server, user) in (json.loads(path.read_text("utf-8")) or {})


def _win_forget(server: str, user: str) -> bool:
    path = _dpapi_store_path(create=False)
    if not path.exists():
        return False
    store = json.loads(path.read_text("utf-8")) or {}
    if _key(server, user) not in store:
        return False
    del store[_key(server, user)]
    path.write_text(json.dumps(store), encoding="utf-8")
    return True


# ------------------------------------------------------------ Linux (secret-tool)
# Every call below has a timeout: a locked desktop keyring can pop an unlock dialog
# and block indefinitely, and info() calls load()/has_saved() on every page load --
# that must never be able to hang a request.
def _linux_save(server: str, user: str, password: str) -> None:
    tool = which("secret-tool")
    if not tool:
        raise SecretStoreError("secret-tool is not on PATH (install libsecret-tools / gnome-keyring)")
    try:
        proc = subprocess.run(
            [tool, "store", "--label", "vcfa-import vCenter credential",
             "service", SERVICE, "account", _key(server, user)],
            input=password.encode("utf-8"), capture_output=True, timeout=SECRET_TOOL_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise SecretStoreError("secret-tool did not respond (a locked keyring needs unlocking first)") from None
    if proc.returncode != 0:
        raise SecretStoreError("secret-tool store failed: {}".format(
            proc.stderr.decode("utf-8", "replace").strip() or proc.returncode))


def _linux_load(server: str, user: str) -> Optional[str]:
    tool = which("secret-tool")
    if not tool:
        return None
    try:
        proc = subprocess.run([tool, "lookup", "service", SERVICE, "account", _key(server, user)],
                              capture_output=True, timeout=SECRET_TOOL_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0 or not proc.stdout:
        return None
    return proc.stdout.decode("utf-8")


def _linux_forget(server: str, user: str) -> bool:
    tool = which("secret-tool")
    if not tool:
        return False
    try:
        proc = subprocess.run([tool, "clear", "service", SERVICE, "account", _key(server, user)],
                              capture_output=True, timeout=SECRET_TOOL_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


# --------------------------------------------------------------------- public API
def save(server: str, user: str, password: str) -> None:
    """Save a credential through the OS secret store. Raises SecretStoreError if this
    platform has none -- never falls back to a weaker mechanism."""
    if sys.platform == "win32":
        _win_save(server, user, password)
    elif sys.platform.startswith("linux"):
        _linux_save(server, user, password)
    else:
        raise SecretStoreError(
            "saved credentials are not supported on this platform (no DPAPI, no secret-tool); "
            "set VCFA_VC_PASSWORD instead")
    remember_last(server, user)


def load(server: str, user: str) -> Optional[str]:
    """The saved password for (server, user), or None if nothing is saved (or this
    platform has no secret store) -- never raises, so callers can always fall through
    to the next credential source."""
    if not server or not user:
        return None
    if sys.platform == "win32":
        return _win_load(server, user)
    if sys.platform.startswith("linux"):
        return _linux_load(server, user)
    return None


def has_saved(server: str, user: str) -> bool:
    """Whether a credential is saved for (server, user), without decrypting it --
    for a page that only needs to say "a credential is saved" (`info()`), so the
    actual password is never pulled into the web process just to render that.
    On Windows this really does avoid a DPAPI unprotect; secret-tool has no
    existence-only query, so this costs the same as `load()` there (the timeout
    still applies)."""
    if not server or not user:
        return False
    if sys.platform == "win32":
        return _win_has(server, user)
    if sys.platform.startswith("linux"):
        return bool(_linux_load(server, user))
    return False


def forget(server: str, user: str) -> bool:
    """Remove a saved credential. True if one was removed."""
    removed = False
    if sys.platform == "win32":
        removed = _win_forget(server, user)
    elif sys.platform.startswith("linux"):
        removed = _linux_forget(server, user)
    last = last_account()
    if last and _key(*last) == _key(server, user):
        _last_account_path(create=False).unlink(missing_ok=True)
    return removed


# ------------------------------------------------------- last-used account pointer
# Not a secret -- only which account to try, never the password -- so it is plain
# JSON on disk, keyed by nothing (one per workstation user, matching how a bare
# `discover`/auth lookup has no server/user to disambiguate by yet).
def _last_account_path(create: bool = True) -> Path:
    return _config_dir(create=create) / "last-account.json"


def remember_last(server: str, user: str) -> None:
    _last_account_path().write_text(json.dumps({"server": server, "user": user}), encoding="utf-8")


def last_account() -> Optional[Tuple[str, str]]:
    path = _last_account_path(create=False)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text("utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    server, user = data.get("server"), data.get("user")
    return (server, user) if server and user else None
