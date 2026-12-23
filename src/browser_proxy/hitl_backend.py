"""Universal HITL approval contract and pluggable backends for browser-proxy.

Request/response shapes, canonical JSON HMAC-SHA256 signing and ``locked_fields``
validation match the shared universal HITL contract (``hitl_sdk.contract``). Both
backends expose ``HitlProvider.request_approval(request) -> ApprovalResponse``:

* ``local-web`` (default) wraps the unchanged Edge MV3 extension bridge approval
  (``{"type": "request", "kind": "approval"}`` -> ``approvalResponse``).
* ``external`` talks to the external approval service (``POST /approvals``, poll
  ``GET /approvals/{id}``) and verifies a signed decision before it can execute.

Environment (resolved at call time via ``config.hitl_config``):
    HITL_BACKEND=local-web|external  (default: local-web)
    HITL_URL                         (external service base URL)
    HITL_TOKEN                       (external service bearer token)
    HITL_SIGNING_SECRET              (HMAC-SHA256 response verification)
    HITL_TIMEOUT                     (seconds, default: 20 to match the extension overlay)

Sensitive payload fields (``value``, ``content_base64``, ``password``) are
redacted with a single shared helper for every display context; the actionable
payload sent to the reviewer / extension is never altered by display redaction.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import asdict, dataclass, field
from typing import Any, Protocol, runtime_checkable

from browser_proxy import config
from browser_proxy.bridge import ExtensionBridge

SERVICE_NAME = "browser-proxy"
DEFAULT_TIMEOUT_SEC = float(config.HITL_TIMEOUT_SECONDS_DEFAULT)
APPROVAL_BRIDGE_GRACE_SECONDS = 5.0
"""Extra seconds the daemon-side bridge wait adds on top of the exact HITL timeout it tells
the extension to honor, so the daemon can never give up before the extension's own alarm fires."""

ALLOWED_STATUS = ("approved", "rejected", "adjusted")
ALLOWED_REVIEW_MODES = ("card", "diff", "text")
ALLOWED_RISK_LEVELS = ("low", "medium", "high", "critical")
SENSITIVE_FIELDS: tuple[str, ...] = ("value", "content_base64", "password")
REDACTED_MARKER = "<redacted>"
REQUEST_FIELDS: tuple[str, ...] = (
    "service",
    "action",
    "payload",
    "original_payload",
    "actor",
    "rationale",
    "display_context",
    "locked_fields",
    "review_mode",
    "risk_level",
    "expires_at",
    "created_at",
    "callback_url",
    "request_id",
)
RESPONSE_FIELDS: tuple[str, ...] = (
    "request_id",
    "status",
    "payload",
    "comment",
    "edited",
    "reviewer",
    "signature",
    "nonce",
    "timestamp",
)


class ApprovalError(RuntimeError):
    """Raised when an approval cannot be completed or is invalid (fail-closed)."""

    def __init__(self, message: str, code: str = "APPROVAL_UNAVAILABLE") -> None:
        """Purpose: attach a stable fail-closed approval error code to the message.

        Args:
            message (str): Human-readable diagnostic detail.
            code (str): Stable error code consumed by ``Daemon.dispatch``.

        Returns:
            None: Initializes the runtime error with its ``code`` attribute.

        Examples:
            >>> ApprovalError("unreachable").code
            'APPROVAL_UNAVAILABLE'
            >>> ApprovalError("timed out", code="APPROVAL_TIMEOUT").code
            'APPROVAL_TIMEOUT'
        """
        super().__init__(message)
        self.code = code


class LockedFieldError(ApprovalError):
    """Raised when an edited payload modifies a locked field."""

    def __init__(self, message: str) -> None:
        """Purpose: report a locked-field violation with the canonical message.

        Args:
            message (str): Diagnostic naming the modified field path.

        Returns:
            None: Initializes a fail-closed ``APPROVAL_REJECTED`` error.

        Examples:
            >>> LockedFieldError("locked field modified: to").code
            'APPROVAL_REJECTED'
            >>> str(LockedFieldError("locked field modified: to"))
            'locked field modified: to'
        """
        super().__init__(message, code="APPROVAL_REJECTED")


def canonical_json(value: Any) -> str:
    """Purpose: serialize a value deterministically for signing and equality checks.

    Args:
        value (Any): JSON-serializable value.

    Returns:
        str: Compact, key-sorted, UTF-8-preserving JSON.

    Examples:
        >>> canonical_json({"b": 1, "a": 2})
        '{"a":2,"b":1}'
        >>> canonical_json([1, {"y": 2, "x": 3}])
        '[1,{"x":3,"y":2}]'
    """
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _get_path(data: Any, path: str) -> Any:
    """Purpose: resolve a dot-separated field path inside nested mappings.

    Args:
        data (Any): Mapping to inspect.
        path (str): Dot-separated key path.

    Returns:
        Any: Resolved value, or ``None`` when any segment is missing.

    Examples:
        >>> _get_path({"a": {"b": 1}}, "a.b")
        1
        >>> _get_path({"a": 1}, "a.b")
        None
    """
    cur: Any = data
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def redact_payload(
    payload: Any,
    fields: tuple[str, ...] = SENSITIVE_FIELDS,
) -> Any:
    """Purpose: mask sensitive fields in a display copy without touching the real payload.

    Args:
        payload (Any): JSON-serializable payload to copy and mask recursively.
        fields (tuple[str, ...]): Field names masked as ``<redacted>``.

    Returns:
        Any: Deep display copy with every sensitive key replaced by ``<redacted>``.

    Examples:
        >>> redact_payload({"name": "session", "value": "s3cr3t"})
        {'name': 'session', 'value': '<redacted>'}
        >>> redact_payload({"items": [{"password": "p"}]})
        {'items': [{'password': '<redacted>'}]}
    """
    if isinstance(payload, dict):
        return {
            key: (REDACTED_MARKER if str(key).lower() in fields else redact_payload(value, fields))
            for key, value in payload.items()
        }
    if isinstance(payload, list):
        return [redact_payload(item, fields) for item in payload]
    return payload


def describe_approval_details(action: str, payload: dict[str, Any]) -> list[str]:
    """Purpose: build the shared redacted human-readable details of a gated action.

    Args:
        action (str): Public action name being proposed.
        payload (dict[str, Any]): Real action payload (never mutated).

    Returns:
        list[str]: One ``"field: value"`` line per non-routing field, with sensitive
        fields shown as ``<redacted>`` (never silently omitted), matching the Edge
        extension's own ``describeApprovalDetails`` convention.

    Examples:
        >>> describe_approval_details("cookie-set", {"name": "sid", "value": "abc"})
        ['name: "sid"', 'value: <redacted>']
        >>> describe_approval_details("group-create", {"context": ["window 1: 1/1 tabs"]})
        ['context:', '  window 1: 1/1 tabs']
    """
    lines = [f"action: {action}"]
    for key, value in payload.items():
        if key == "profile":
            continue  # routing detail, not part of the proposed action itself
        if str(key).lower() in SENSITIVE_FIELDS:
            lines.append(f"{key}: {REDACTED_MARKER}")
        elif isinstance(value, list) and value and all(isinstance(item, str) for item in value):
            lines.append(f"{key}:")
            lines.extend(f"  {item}" for item in value)
        else:
            lines.append(f"{key}: {json.dumps(value, ensure_ascii=False)}")
    return lines


@dataclass
class ApprovalRequest:
    """Canonical universal HITL approval request (14 fields)."""

    service: str = SERVICE_NAME
    action: str = ""
    payload: dict[str, Any] = field(default_factory=dict)
    original_payload: dict[str, Any] = field(default_factory=dict)
    actor: str = ""
    rationale: str = ""
    display_context: dict[str, Any] = field(default_factory=dict)
    locked_fields: list[str] = field(default_factory=list)
    review_mode: str = "card"
    risk_level: str = "medium"
    expires_at: float = 0.0
    created_at: float = 0.0
    callback_url: str | None = None
    request_id: str = ""

    def __post_init__(self) -> None:
        """Purpose: fill canonical defaults and validate enum fields.

        Args:
            None: Uses the dataclass fields supplied by the caller.

        Returns:
            None: Populates timestamps, ``request_id`` and ``original_payload``.

        Raises:
            ApprovalError: When ``review_mode`` or ``risk_level`` is invalid.

        Examples:
            >>> req = ApprovalRequest(action="raw")
            >>> len(req.request_id) >= 8 and req.original_payload == {}
            True
        """
        now = time.time()
        if not self.created_at:
            self.created_at = now
        if not self.expires_at:
            self.expires_at = now + DEFAULT_TIMEOUT_SEC
        if not self.request_id:
            self.request_id = uuid.uuid4().hex
        if not self.original_payload:
            self.original_payload = json.loads(canonical_json(self.payload))
        if self.review_mode not in ALLOWED_REVIEW_MODES:
            raise ApprovalError(f"invalid review_mode: {self.review_mode}")
        if self.risk_level not in ALLOWED_RISK_LEVELS:
            raise ApprovalError(f"invalid risk_level: {self.risk_level}")

    def to_dict(self) -> dict[str, Any]:
        """Purpose: serialize the request as the canonical 14-field envelope.

        Args:
            None: Uses this request's fields.

        Returns:
            dict[str, Any]: JSON-ready request dictionary.

        Examples:
            >>> set(ApprovalRequest(action="raw").to_dict()) == set(REQUEST_FIELDS)
            True
            >>> ApprovalRequest(action="raw").to_dict()["service"]
            'browser-proxy'
        """
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ApprovalRequest:
        """Purpose: rebuild a request from the canonical envelope.

        Args:
            data (dict[str, Any]): Wire dictionary with canonical request fields.

        Returns:
            ApprovalRequest: Rehydrated request ignoring unknown keys.

        Examples:
            >>> ApprovalRequest.from_dict({"action": "raw", "unknown": 1}).action
            'raw'
            >>> len(ApprovalRequest.from_dict({}).to_dict())
            14
        """
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})

    def validate(self) -> None:
        """Purpose: reject malformed or expired requests before submission.

        Args:
            None: Inspects this request's identity and expiry.

        Returns:
            None: Succeeds when the request is complete and unexpired.

        Raises:
            ApprovalError: When ``request_id``, ``service``/``action`` or expiry is invalid.

        Examples:
            >>> ApprovalRequest(action="raw").validate()
            >>> ApprovalRequest(action="raw", expires_at=1.0).validate()
            Traceback (most recent call last):
            ...
            browser_proxy.hitl_backend.ApprovalError: request expired
        """
        if not self.request_id or len(self.request_id) < 8:
            raise ApprovalError("invalid request_id")
        if not self.service or not self.action:
            raise ApprovalError("service and action are required")
        if self.expires_at <= time.time():
            raise ApprovalError("request expired")


@dataclass
class ApprovalResponse:
    """Canonical universal HITL approval response (9 fields)."""

    request_id: str = ""
    status: str = "rejected"
    payload: dict[str, Any] = field(default_factory=dict)
    comment: str = ""
    edited: bool = False
    reviewer: str = ""
    signature: str = ""
    nonce: str = ""
    timestamp: float = 0.0

    def __post_init__(self) -> None:
        """Purpose: validate the decision status and fill nonce/timestamp defaults.

        Args:
            None: Uses the dataclass fields supplied by the caller.

        Returns:
            None: Populates ``timestamp`` and ``nonce`` when absent.

        Raises:
            ApprovalError: When ``status`` is not an allowed decision.

        Examples:
            >>> resp = ApprovalResponse(status="approved")
            >>> len(resp.nonce) >= 8 and resp.timestamp > 0
            True
        """
        if self.status not in ALLOWED_STATUS:
            raise ApprovalError(f"invalid status: {self.status}")
        if not self.timestamp:
            self.timestamp = time.time()
        if not self.nonce:
            self.nonce = uuid.uuid4().hex

    def to_dict(self) -> dict[str, Any]:
        """Purpose: serialize the response as the canonical 9-field envelope.

        Args:
            None: Uses this response's fields.

        Returns:
            dict[str, Any]: JSON-ready response dictionary.

        Examples:
            >>> set(ApprovalResponse(status="approved").to_dict()) == set(RESPONSE_FIELDS)
            True
            >>> ApprovalResponse(status="approved").to_dict()["status"]
            'approved'
        """
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ApprovalResponse:
        """Purpose: rebuild a response from the canonical envelope.

        Args:
            data (dict[str, Any]): Wire dictionary with canonical response fields.

        Returns:
            ApprovalResponse: Rehydrated response ignoring unknown keys.

        Examples:
            >>> ApprovalResponse.from_dict({"status": "approved"}).status
            'approved'
            >>> len(ApprovalResponse.from_dict({}).to_dict())
            9
        """
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})


def signing_payload(response: ApprovalResponse) -> dict[str, Any]:
    """Purpose: return the exact response subset covered by the HMAC-SHA256 signature.

    Args:
        response (ApprovalResponse): Signed or to-be-signed decision.

    Returns:
        dict[str, Any]: The 8 canonical signed fields (``signature`` excluded).

    Examples:
        >>> set(signing_payload(ApprovalResponse(status="approved"))) == {
        ...     "request_id", "status", "payload", "comment", "edited",
        ...     "reviewer", "nonce", "timestamp"
        ... }
        True
        >>> "signature" in signing_payload(ApprovalResponse(status="approved"))
        False
    """
    return {
        "request_id": response.request_id,
        "status": response.status,
        "payload": response.payload,
        "comment": response.comment,
        "edited": response.edited,
        "reviewer": response.reviewer,
        "nonce": response.nonce,
        "timestamp": response.timestamp,
    }


def sign_response(response: ApprovalResponse, secret: str) -> str:
    """Purpose: compute and attach the HMAC-SHA256 signature of a response.

    Args:
        response (ApprovalResponse): Decision to sign in place.
        secret (str): Shared signing secret.

    Returns:
        str: Hex-encoded HMAC-SHA256 digest, also stored on ``response.signature``.

    Raises:
        ApprovalError: When ``secret`` is empty.

    Examples:
        >>> resp = ApprovalResponse(request_id="req-12345678", status="approved")
        >>> len(sign_response(resp, "test-secret")) == 64
        True
        >>> resp.signature == sign_response(resp, "test-secret")
        True
    """
    if not secret:
        raise ApprovalError("HITL_SIGNING_SECRET is required")
    digest = hmac.new(
        secret.encode("utf-8"),
        canonical_json(signing_payload(response)).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    response.signature = digest
    return digest


def verify_response(response: ApprovalResponse, secret: str) -> bool:
    """Purpose: constant-time verification of a signed response.

    Args:
        response (ApprovalResponse): Decision received from the approval service.
        secret (str): Shared signing secret.

    Returns:
        bool: ``True`` only for a non-empty secret and matching HMAC-SHA256 digest.

    Examples:
        >>> resp = ApprovalResponse(request_id="req-12345678", status="approved")
        >>> len(sign_response(resp, "test-secret")) == 64
        True
        >>> verify_response(resp, "test-secret")
        True
        >>> verify_response(resp, "wrong-secret")
        False
    """
    if not secret or not response.signature:
        return False
    supplied = response.signature.removeprefix("sha256=")
    expected = hmac.new(
        secret.encode("utf-8"),
        canonical_json(signing_payload(response)).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, supplied.lower())


def validate_edited_payload(
    original: dict[str, Any],
    edited: Any,
    locked_fields: list[str] | tuple[str, ...],
) -> None:
    """Purpose: reject any reviewer edit that changes a locked field (dot paths allowed).

    Args:
        original (dict[str, Any]): Proposed payload before review.
        edited (Any): Payload returned by the reviewer.
        locked_fields (list[str] | tuple[str, ...]): Field paths that must not change.

    Returns:
        None: Succeeds when every locked field is unchanged.

    Raises:
        LockedFieldError: When any locked field's canonical value differs.

    Examples:
        >>> validate_edited_payload({"to": "a@example.org"}, {"to": "a@example.org"}, ["to"])
        >>> validate_edited_payload({"to": "a@example.org"}, {"to": "b@example.org"}, ["to"])
        Traceback (most recent call last):
        ...
        browser_proxy.hitl_backend.LockedFieldError: locked field modified: to
    """
    for path in locked_fields:
        before = _get_path(original, path)
        after = _get_path(edited, path)
        if canonical_json(before) != canonical_json(after):
            raise LockedFieldError(f"locked field modified: {path}")


@runtime_checkable
class HitlProvider(Protocol):
    """Backend interface for blocking human approval."""

    def request_approval(self, request: ApprovalRequest) -> ApprovalResponse:
        """Purpose: obtain one signed human decision for a canonical request.

        Args:
            request (ApprovalRequest): Canonical 14-field approval request.

        Returns:
            ApprovalResponse: Canonical 9-field decision.

        Examples:
            >>> isinstance(LocalWebBackend(), HitlProvider)
            True
            >>> isinstance(ExternalBackend("http://x", "t", "s"), HitlProvider)
            True
        """
        ...


class ExternalBackend:
    """Talks to the external approval service: POST /approvals, poll GET /approvals/{id}."""

    def __init__(
        self,
        url: str,
        token: str,
        secret: str,
        timeout: float = DEFAULT_TIMEOUT_SEC,
        poll_interval: float = 0.2,
    ) -> None:
        """Purpose: validate external backend credentials and polling configuration.

        Args:
            url (str): Base URL of the external approval service.
            token (str): Bearer token for the service.
            secret (str): HMAC-SHA256 signing secret for decision verification.
            timeout (float): Overall wait in seconds.
            poll_interval (float): Seconds between decision polls.

        Returns:
            None: Creates a configured fail-closed backend.

        Raises:
            ApprovalError: When URL, token or signing secret is missing.

        Examples:
            >>> isinstance(ExternalBackend("http://127.0.0.1:9", "t", "s"), HitlProvider)
            True
            >>> ExternalBackend("", "", "")
            Traceback (most recent call last):
            ...
            browser_proxy.hitl_backend.ApprovalError: HITL_URL, HITL_TOKEN and HITL_SIGNING_SECRET are required
        """
        if not url or not token or not secret:
            raise ApprovalError(
                "HITL_URL, HITL_TOKEN and HITL_SIGNING_SECRET are required for external backend"
            )
        self.url = url.rstrip("/")
        self.token = token
        self.secret = secret
        self.timeout = float(timeout)
        self.poll_interval = float(poll_interval)

    def _request(
        self, method: str, path: str, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Purpose: send one authenticated canonical-JSON request to the service.

        Args:
            method (str): HTTP method (``POST`` or ``GET``).
            path (str): Path relative to ``self.url``.
            body (dict[str, Any] | None): JSON body, or ``None`` for bodyless requests.

        Returns:
            dict[str, Any]: Parsed JSON object from the service.

        Raises:
            ApprovalError: On HTTP errors, malformed JSON, or unreachable service.

        Examples:
            >>> backend = ExternalBackend("http://127.0.0.1:9", "t", "s", timeout=0.1)
            >>> backend._request("GET", "/approvals/x")  # doctest: +IGNORE_EXCEPTION_DETAIL
            Traceback (most recent call last):
            ...
            browser_proxy.hitl_backend.ApprovalError: hitl-core unreachable: /approvals/x: ...
        """
        data = canonical_json(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            self.url + path,
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=min(5.0, max(0.05, self.timeout))) as resp:
                parsed = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise ApprovalError(f"hitl-core HTTP {exc.code}: {path}") from exc
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            raise ApprovalError(f"hitl-core unreachable: {path}: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ApprovalError(f"hitl-core returned a non-object body: {path}")
        return parsed

    def request_approval(self, request: ApprovalRequest) -> ApprovalResponse:
        """Purpose: submit the request and poll until a signed decision arrives or timeout.

        Args:
            request (ApprovalRequest): Canonical 14-field approval request.

        Returns:
            ApprovalResponse: Verified decision with locked fields intact.

        Raises:
            ApprovalError: On transport failure, invalid signature, timeout or locked edit.

        Examples:
            >>> backend = ExternalBackend("http://127.0.0.1:9", "t", "s", timeout=0.1)
            >>> backend.request_approval(ApprovalRequest(action="raw"))  # doctest: +IGNORE_EXCEPTION_DETAIL
            Traceback (most recent call last):
            ...
            browser_proxy.hitl_backend.ApprovalError: hitl-core unreachable: ...
        """
        request.validate()
        self._request("POST", "/approvals", request.to_dict())
        deadline = min(time.time() + self.timeout, request.expires_at)
        while time.time() < deadline:
            data = self._request("GET", f"/approvals/{request.request_id}")
            nested = data.get("response")
            raw: dict[str, Any] = nested if isinstance(nested, dict) else data
            status = raw.get("status", data.get("status"))
            if status in ALLOWED_STATUS and raw.get("request_id") in (
                None,
                request.request_id,
            ):
                fields = dict(raw)
                fields["request_id"] = request.request_id
                response = ApprovalResponse.from_dict(fields)
                if not verify_response(response, self.secret):
                    raise ApprovalError("invalid HITL signature", code="APPROVAL_UNAVAILABLE")
                validate_edited_payload(
                    request.original_payload, response.payload, request.locked_fields
                )
                return response
            time.sleep(min(self.poll_interval, max(0.0, deadline - time.time())))
        raise ApprovalError("approval timed out", code="APPROVAL_TIMEOUT")


class LocalWebBackend:
    """Wraps the unchanged Edge MV3 extension bridge approval for backward compatibility."""

    def __init__(
        self,
        bridge: ExtensionBridge | None = None,
        *,
        timeout: float = DEFAULT_TIMEOUT_SEC,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        """Purpose: bind the legacy extension bridge and the daemon event loop.

        Args:
            bridge (ExtensionBridge | None): Daemon's bridge; a fresh one if omitted.
            timeout (float): Exact seconds told to the extension for its overlay expiry.
            loop (asyncio.AbstractEventLoop | None): Event loop owning the bridge connection.

        Returns:
            None: Creates a synchronous provider compatible with ``HitlProvider``.

        Examples:
            >>> isinstance(LocalWebBackend(timeout=1), HitlProvider)
            True
            >>> LocalWebBackend(timeout=1).timeout
            1
        """
        self.bridge = bridge if bridge is not None else ExtensionBridge()
        self.timeout = float(timeout)
        self._loop = loop

    async def _await_extension(self, request: ApprovalRequest) -> dict[str, Any]:
        """Purpose: dispatch the unchanged typed ``approval`` bridge request for one profile.

        Args:
            request (ApprovalRequest): Canonical approval request carrying the real payload.

        Returns:
            dict[str, Any]: Typed bridge reply with ``ok`` and object-valued ``data``.

        Raises:
            RuntimeError: The bridge's real ``EXTENSION_UNAVAILABLE``/``EXTENSION_REJECTED``
                reason, propagated unchanged.
            TimeoutError: ``EXTENSION_TIMEOUT`` when no reply arrives in time.

        Examples:
            >>> asyncio.iscoroutinefunction(LocalWebBackend._await_extension)
            True
            >>> callable(LocalWebBackend._await_extension)
            True
        """
        profile = str(request.payload.get("profile", "default"))
        return await self.bridge.request(
            "approval",
            {"action": request.action, "payload": request.payload, "timeout_seconds": self.timeout},
            profile,
            timeout_seconds=self.timeout + APPROVAL_BRIDGE_GRACE_SECONDS,
        )

    def request_approval(self, request: ApprovalRequest) -> ApprovalResponse:
        """Purpose: run one legacy extension approval and convert its reply to the contract.

        Args:
            request (ApprovalRequest): Canonical approval request.

        Returns:
            ApprovalResponse: Canonical decision derived from the extension reply.

        Raises:
            ApprovalError: On timeout, explicit denial, or locked-field violation.
            RuntimeError: Unchanged bridge transport errors (``EXTENSION_UNAVAILABLE``, ...).

        Examples:
            >>> isinstance(LocalWebBackend(timeout=1), HitlProvider)
            True
            >>> callable(LocalWebBackend.request_approval)
            True
        """
        request.validate()
        try:
            if self._loop is not None:
                future = asyncio.run_coroutine_threadsafe(
                    self._await_extension(request), self._loop
                )
                reply = future.result(timeout=self.timeout + APPROVAL_BRIDGE_GRACE_SECONDS)
            else:
                reply = asyncio.run(
                    asyncio.wait_for(
                        self._await_extension(request),
                        timeout=self.timeout + APPROVAL_BRIDGE_GRACE_SECONDS,
                    )
                )
        except (TimeoutError, FutureTimeout) as exc:
            raise ApprovalError(
                "daemon gave up waiting for the extension's reply", code="APPROVAL_TIMEOUT"
            ) from exc
        if not reply.get("ok"):
            data = reply.get("data", {})
            message = str(data.get("message", "")) if isinstance(data, dict) else ""
            decision = str(data.get("decision", "")) if isinstance(data, dict) else ""
            code = {"rejected": "APPROVAL_REJECTED", "timeout": "APPROVAL_TIMEOUT"}.get(
                decision, "APPROVAL_UNAVAILABLE"
            )
            raise ApprovalError(message, code=code)
        data = reply.get("data", {})
        if not isinstance(data, dict) or data.get("decision") != "approved":
            raise ApprovalError("", code="APPROVAL_REJECTED")
        edited = data.get("payload", request.payload)
        if not isinstance(edited, dict):
            raise ApprovalError("", code="APPROVAL_REJECTED")
        response = ApprovalResponse(
            request_id=request.request_id,
            status="approved",
            payload=edited,
            comment=str(data.get("comment", "")),
            edited=canonical_json(edited) != canonical_json(request.original_payload),
            reviewer="local-web",
        )
        validate_edited_payload(request.original_payload, response.payload, request.locked_fields)
        return response


def build_request(
    action: str,
    payload: dict[str, Any],
    *,
    locked_fields: list[str] | tuple[str, ...] = (),
    actor: str = "",
    rationale: str = "",
    review_mode: str = "card",
    risk_level: str = "high",
    display_context: dict[str, Any] | None = None,
    timeout: float = DEFAULT_TIMEOUT_SEC,
) -> ApprovalRequest:
    """Purpose: build a canonical 14-field approval request for one gated browser action.

    Args:
        action (str): Public action name requiring approval.
        payload (dict[str, Any]): Complete single action object proposed for approval.
        locked_fields (list[str] | tuple[str, ...]): Field paths the reviewer may not change.
        actor (str): Requester identity.
        rationale (str): Human-readable reason for the review.
        review_mode (str): One of ``card``, ``diff`` or ``text``.
        risk_level (str): One of ``low``, ``medium``, ``high`` or ``critical``.
        display_context (dict[str, Any] | None): Extra non-secret review context.
        timeout (float): Approval expiry in seconds.

    Returns:
        ApprovalRequest: Canonical request with shared sensitive-field redaction in
        ``display_context`` and an untouched actionable ``payload``.

    Examples:
        >>> req = build_request("cookie-set", {"name": "sid", "value": "s3cr3t"})
        >>> req.service, req.action, req.risk_level
        ('browser-proxy', 'cookie-set', 'high')
        >>> "s3cr3t" in canonical_json(req.display_context)
        False
    """
    now = time.time()
    context: dict[str, Any] = {
        "details": describe_approval_details(action, payload),
        "redacted_payload": redact_payload(payload),
    }
    if display_context:
        context.update(display_context)
    return ApprovalRequest(
        service=SERVICE_NAME,
        action=action,
        payload=payload,
        original_payload=json.loads(canonical_json(payload)),
        actor=actor,
        rationale=rationale or f"Execute {action}",
        display_context=context,
        locked_fields=list(locked_fields),
        review_mode=review_mode,
        risk_level=risk_level,
        expires_at=now + max(0.0, float(timeout)),
        created_at=now,
        callback_url=None,
    )


def provider_from_env(
    *,
    bridge: ExtensionBridge | None = None,
    loop: asyncio.AbstractEventLoop | None = None,
) -> HitlProvider:
    """Purpose: select the HITL backend from ``HITL_BACKEND`` and its companion env vars.

    Args:
        bridge (ExtensionBridge | None): Daemon bridge forwarded to ``local-web``.
        loop (asyncio.AbstractEventLoop | None): Event loop owning that bridge.

    Returns:
        HitlProvider: ``ExternalBackend`` for ``HITL_BACKEND=external``, otherwise
        ``LocalWebBackend`` (the default, preserving the MV3 extension approval).

    Raises:
        ApprovalError: When ``HITL_BACKEND`` or ``HITL_TIMEOUT`` is invalid, or when
            the external backend is missing required credentials.

    Examples:
        >>> isinstance(provider_from_env(), LocalWebBackend)
        True
        >>> callable(provider_from_env)
        True
    """
    try:
        cfg = config.hitl_config()
    except ValueError as exc:
        raise ApprovalError(str(exc)) from exc
    if cfg.backend == "external":
        return ExternalBackend(
            url=cfg.url,
            token=cfg.token,
            secret=cfg.signing_secret,
            timeout=cfg.timeout,
        )
    return LocalWebBackend(bridge=bridge, timeout=cfg.timeout, loop=loop)


__all__ = [
    "ALLOWED_REVIEW_MODES",
    "ALLOWED_RISK_LEVELS",
    "ALLOWED_STATUS",
    "APPROVAL_BRIDGE_GRACE_SECONDS",
    "DEFAULT_TIMEOUT_SEC",
    "REDACTED_MARKER",
    "REQUEST_FIELDS",
    "RESPONSE_FIELDS",
    "SENSITIVE_FIELDS",
    "SERVICE_NAME",
    "ApprovalError",
    "ApprovalRequest",
    "ApprovalResponse",
    "ExternalBackend",
    "HitlProvider",
    "LocalWebBackend",
    "LockedFieldError",
    "build_request",
    "canonical_json",
    "describe_approval_details",
    "provider_from_env",
    "redact_payload",
    "sign_response",
    "signing_payload",
    "validate_edited_payload",
    "verify_response",
]
