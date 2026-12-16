"""A minimal vSphere VI/JSON client (vim25 over JSON, vCenter 8.0U1+), standard library only.

The REST API (`vcenter.py`) cannot start a cross-vCenter vMotion: it has no ServiceLocator
and cannot re-back a NIC. VI/JSON speaks the vim25 object model as plain JSON over HTTPS:

    GET  /sdk/vim25/<release>/<Type>/<moId>/<property>        read one property
    POST /sdk/vim25/<release>/<Type>/<moId>/<Method>  {args}  call a method

Only the handful of calls cross-vCenter vMotion needs are wrapped here. Everything about
the wire format is ASSUMED from VMware's published VI/JSON documentation and has NOT been
observed on a real vCenter yet -- see CLAUDE.md "Cross-vCenter facts to confirm":
  - the release segment (RELEASE) is accepted by an 8.0U1+ and a VCF 9 vCenter
  - Login answers the session id in the `vmware-api-session-id` response header
  - a property GET returns the bare value; a moref is
    {"_typeName": "ManagedObjectReference", "type": ..., "value": ...}
  - a fault is a non-2xx answer whose body is the fault object ({"_typeName": "InvalidLogin", ...})

Passwords: the Login body and any ServiceLocator credential travel only in request bodies,
which are never logged or put into an error message (`redact` exists for anything that
might echo one back).
"""

from __future__ import annotations

import hashlib
import json
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, Optional

from .vcenter import VCenterAuthError, VCenterError

RELEASE = "8.0.1.0"
SESSION_HEADER = "vmware-api-session-id"

# Faults that mean "that object is not there" -- the same as a REST 404.
ABSENT_FAULTS = ("ManagedObjectNotFound",)
AUTH_FAULTS = ("InvalidLogin", "NotAuthenticated", "NoPermission")


class VimFault(VCenterError):
    """A vim25 fault, with its type name (`fault`) kept for callers that branch on it."""

    def __init__(self, fault: str, message: str = "", status: Optional[int] = None,
                 body: Optional[Dict[str, Any]] = None) -> None:
        super().__init__("{}{}".format(fault, ": " + message if message else ""), status=status)
        self.fault = fault
        self.body = body or {}


class VimAuthFault(VimFault, VCenterAuthError):
    pass


def moref(kind: str, value: str) -> Dict[str, str]:
    return {"_typeName": "ManagedObjectReference", "type": kind, "value": value}


def moref_value(ref: Any) -> Optional[str]:
    """The id of a moref, whatever its spelling ({"value": ...} or a bare string); None if absent."""
    if isinstance(ref, dict):
        val = ref.get("value")
        return str(val) if val else None
    if isinstance(ref, str) and ref:
        return ref
    return None


_SECRET_RE = re.compile(r'("(?:password|passwd|secret)"\s*:\s*)"(?:[^"\\]|\\.)*"', re.IGNORECASE)


def redact(text: str) -> str:
    """Blank every JSON "password": "..." value in a piece of text bound for a log or an error."""
    return _SECRET_RE.sub(r'\1"***"', text or "")


def _fault_message(body: Dict[str, Any]) -> str:
    msgs = body.get("faultMessage") or []
    parts = []
    for m in msgs if isinstance(msgs, list) else []:
        if isinstance(m, dict) and m.get("message"):
            parts.append(str(m["message"]))
    for key in ("msg", "message", "localizedMessage"):
        if body.get(key):
            parts.append(str(body[key]))
    return "; ".join(parts)


def cert_thumbprints(server: str, timeout: int = 15) -> Dict[str, str]:
    """SHA-1 and SHA-256 thumbprints (colon-separated upper-case hex) of a server's TLS
    certificate, read without verifying it -- that is the point: the operator compares and
    pins it. Plain-HTTP servers (the fakes) have no certificate: {}."""
    raw = (server or "").strip().rstrip("/")
    if raw.lower().startswith("http://"):
        return {}
    host = raw.split("://", 1)[-1].split("/", 1)[0]
    port = 443
    if host.count(":") == 1:
        host, _, p = host.partition(":")
        port = int(p)
    pem = ssl.get_server_certificate((host, port), timeout=timeout)
    der = ssl.PEM_cert_to_DER_cert(pem)

    def fmt(digest: bytes) -> str:
        return ":".join("{:02X}".format(b) for b in digest)
    return {"sha1": fmt(hashlib.sha1(der).digest()), "sha256": fmt(hashlib.sha256(der).digest())}


def norm_thumbprint(value: Optional[str]) -> str:
    """Compare thumbprints however they were typed: case, colons and spaces do not matter."""
    return re.sub(r"[^0-9A-F]", "", (value or "").upper())


class VimClient:
    """One VI/JSON session with one vCenter. Thread-safe for concurrent reads."""

    def __init__(self, server: str, user: str, password: str, insecure: bool = False,
                 timeout: int = 60, log: Optional[Callable[[str], None]] = None,
                 release: str = RELEASE) -> None:
        raw = (server or "").strip().rstrip("/")
        self.scheme = "http" if raw.lower().startswith("http://") else "https"
        self.server = raw.split("://", 1)[-1]
        self.release = release
        self._user = user
        self._password = password
        self.timeout = timeout
        self._log = log or (lambda _m: None)
        self._session: Optional[str] = None
        self._lock = threading.Lock()
        self.content: Dict[str, Any] = {}
        self._ctx = ssl.create_default_context()
        if insecure:
            self._ctx.check_hostname = False
            self._ctx.verify_mode = ssl.CERT_NONE

    # ------------------------------------------------------------------ session
    @property
    def url(self) -> str:
        """The vCenter's base URL, as a ServiceLocator wants it."""
        return "{}://{}".format(self.scheme, self.server)

    @property
    def about(self) -> Dict[str, Any]:
        return self.content.get("about") or {}

    @property
    def instance_uuid(self) -> str:
        return str(self.about.get("instanceUuid") or "")

    def _svc(self, key: str) -> str:
        val = moref_value(self.content.get(key))
        if not val:
            raise VCenterError("vCenter {} did not report a {} in its service content".format(self.server, key))
        return val

    def __enter__(self) -> "VimClient":
        self.connect()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def connect(self) -> None:
        if self.scheme == "http":
            self._log("warning: VI/JSON over plain HTTP -- credentials are not encrypted in transit")
        content = self._call("GET", "ServiceInstance/ServiceInstance/content")
        if not isinstance(content, dict):
            raise VCenterError("{} answered no VI/JSON service content (VI/JSON needs vCenter 8.0U1 or "
                               "later)".format(self.server))
        self.content = content
        _body, headers = self._call("POST", "SessionManager/{}/Login".format(self._svc("sessionManager")),
                                    {"userName": self._user, "password": self._password}, with_headers=True)
        token = headers.get(SESSION_HEADER)
        if not token:
            raise VCenterError("{} accepted the login but returned no {} header".format(self.server, SESSION_HEADER))
        self._session = token
        self._log("connected to {} over VI/JSON ({} {})".format(
            self.server, self.about.get("fullName") or self.about.get("version") or "vCenter",
            self.about.get("build") or ""))

    def close(self) -> None:
        if not self._session:
            return
        try:
            self._call("POST", "SessionManager/{}/Logout".format(self._svc("sessionManager")))
        except VCenterError:
            pass
        finally:
            self._session = None
            self._password = ""

    # ---------------------------------------------------------------- transport
    def _call(self, method: str, path: str, body: Any = None, with_headers: bool = False) -> Any:
        url = "{}://{}/sdk/vim25/{}/{}".format(self.scheme, self.server, self.release, path)
        hdrs = {"Accept": "application/json", "Content-Type": "application/json"}
        if self._session:
            hdrs[SESSION_HEADER] = self._session
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, method=method, headers=hdrs, data=data)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=self._ctx) as resp:
                text = resp.read().decode("utf-8", "replace")
                headers = {k.lower(): v for k, v in resp.headers.items()}
        except urllib.error.HTTPError as exc:
            text = ""
            try:
                text = exc.read().decode("utf-8", "replace")
            except Exception:  # noqa: BLE001 - diagnostics only
                pass
            raise self._fault(method, path, exc.code, text) from exc
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", exc)
            hint = "  (self-signed certificate? re-run with --insecure)" \
                if isinstance(reason, ssl.SSLCertVerificationError) else ""
            raise VCenterError("cannot reach {}: {}{}".format(self.server, reason, hint)) from exc
        value: Any = None
        if text.strip():
            try:
                value = json.loads(text)
            except json.JSONDecodeError as exc:
                raise VCenterError("{} returned non-JSON: {}".format(path, redact(text[:200]))) from exc
        return (value, headers) if with_headers else value

    def _fault(self, method: str, path: str, status: int, text: str) -> VCenterError:
        body: Dict[str, Any] = {}
        try:
            parsed = json.loads(text) if text.strip() else {}
            body = parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            pass
        fault = str(body.get("_typeName") or "")
        # never echo a request body; the answer is redacted in case a server echoes one
        where = "{} {}".format(method, path)
        if fault:
            cls = VimAuthFault if fault in AUTH_FAULTS or status in (401, 403) else VimFault
            return cls(fault, redact(_fault_message(body)), status=status, body=body)
        if status in (401, 403):
            return VCenterAuthError("vCenter rejected the request ({}): {}".format(status, redact(text[:300])),
                                    status=status)
        return VCenterError("{} -> HTTP {}: {}".format(where, status, redact(text[:300])), status=status)

    # ------------------------------------------------------------------ helpers
    def get(self, kind: str, moid: str, prop: str) -> Any:
        """One property of one managed object; None when the object is gone."""
        try:
            return self._call("GET", "{}/{}/{}".format(kind, urllib.parse.quote(moid, safe=""), prop))
        except VimFault as exc:
            if exc.fault in ABSENT_FAULTS:
                return None
            raise

    def invoke(self, kind: str, moid: str, method: str, args: Optional[Dict[str, Any]] = None) -> Any:
        return self._call("POST", "{}/{}/{}".format(kind, urllib.parse.quote(moid, safe=""), method),
                          args if args is not None else {})

    def find_vm_by_instance_uuid(self, uuid: str) -> Optional[str]:
        """The VM moref with this instance UUID, or None when this vCenter has none.
        A failed call raises: "could not ask" is never "not here"."""
        if not uuid:
            return None
        ref = self.invoke("SearchIndex", self._svc("searchIndex"), "FindByUuid",
                          {"uuid": uuid, "vmSearch": True, "instanceUuid": True})
        return moref_value(ref)

    def task_info(self, task: str) -> Optional[Dict[str, Any]]:
        """A task's info, or None once vCenter no longer knows it (tasks age out)."""
        info = self.get("Task", task, "info")
        return info if isinstance(info, dict) else None

    def cancel_task(self, task: str) -> None:
        self.invoke("Task", task, "CancelTask")

    def wait_task(self, task: str, poll: float = 5.0, timeout: Optional[float] = None,
                  on_progress: Optional[Callable[[Dict[str, Any]], None]] = None,
                  sleep: Callable[[float], None] = time.sleep) -> Dict[str, Any]:
        """Poll a task until it is success or error. `timeout` only stops waiting -- the task keeps
        running in vCenter, and the caller gets the last info it saw (state still "running")."""
        started = time.monotonic()
        info: Dict[str, Any] = {}
        while True:
            got = self.task_info(task)
            if got is None:
                raise VimFault("ManagedObjectNotFound", "task {} is no longer known to {}".format(task, self.server))
            info = got
            if on_progress:
                on_progress(info)
            if str(info.get("state")) in ("success", "error"):
                return info
            if timeout is not None and time.monotonic() - started >= timeout:
                return info
            sleep(poll)


def task_error(info: Dict[str, Any]) -> str:
    """A readable reason from a failed task's info."""
    err = info.get("error") or {}
    if not isinstance(err, dict):
        return str(err)
    fault = err.get("fault") or {}
    name = fault.get("_typeName") if isinstance(fault, dict) else ""
    msg = err.get("localizedMessage") or (_fault_message(fault) if isinstance(fault, dict) else "")
    return redact(" ".join(x for x in (name and "{}:".format(name), msg) if x) or "task failed")
