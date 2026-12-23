"""Universal HITL contract tests: both backends, HMAC tamper, locked fields, fail-closed."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Self

import pytest
from websockets.asyncio.client import connect

from browser_proxy import config, hitl_backend
from browser_proxy.actions import REGISTRY
from browser_proxy.cdp import CdpBrowser
from browser_proxy.daemon import Daemon
from browser_proxy.hitl_backend import (
    DEFAULT_TIMEOUT_SEC,
    REDACTED_MARKER,
    REQUEST_FIELDS,
    RESPONSE_FIELDS,
    SENSITIVE_FIELDS,
    ApprovalError,
    ApprovalRequest,
    ApprovalResponse,
    ExternalBackend,
    HitlProvider,
    LocalWebBackend,
    LockedFieldError,
    build_request,
    canonical_json,
    describe_approval_details,
    provider_from_env,
    redact_payload,
    sign_response,
    validate_edited_payload,
    verify_response,
)
from browser_proxy.models import RpcRequest
from browser_proxy.paths import edge_profile_dir, materialize_edge_profile

SECRET = "test-signing-secret"
TOKEN = "test-bearer-token"


@pytest.fixture(autouse=True)
def clean_hitl_env(monkeypatch) -> None:
    """Isolate every HITL_* and legacy timeout env var from the host."""
    for key in (
        "HITL_BACKEND",
        "HITL_URL",
        "HITL_TOKEN",
        "HITL_SIGNING_SECRET",
        "HITL_TIMEOUT",
        "BROWSER_PROXY_HITL_TIMEOUT_SECONDS",
    ):
        monkeypatch.delenv(key, raising=False)


def _signed_response(request: ApprovalRequest, **overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "request_id": request.request_id,
        "status": "approved",
        "payload": dict(request.original_payload),
        "comment": "looks good",
        "edited": False,
        "reviewer": "reviewer-1",
    }
    fields.update(overrides)
    response = ApprovalResponse(**fields)
    sign_response(response, SECRET)
    return response.to_dict()


class _FakeHitlCore:
    """Local HTTP stand-in for the external approval service."""

    def __init__(
        self,
        script: list[Callable[[dict[str, Any]], dict[str, Any]]] | None = None,
        *,
        secret: str = SECRET,
        token: str = TOKEN,
    ) -> None:
        self.script = list(script or [])
        self.secret = secret
        self.token = token
        self.http_error: int | None = None
        self.posted: list[dict[str, Any]] = []
        self.auth_headers: list[str | None] = []
        self.get_calls = 0
        core = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _json(self, status: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self) -> None:
                core.auth_headers.append(self.headers.get("Authorization"))
                if self.headers.get("Authorization") != f"Bearer {core.token}":
                    self._json(401, {"error": "unauthorized"})
                    return
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                if self.path != "/approvals":
                    self._json(404, {"error": "not found"})
                    return
                core.posted.append(body)
                self._json(201, {"request_id": body["request_id"], "status": "pending"})

            def do_GET(self) -> None:
                core.auth_headers.append(self.headers.get("Authorization"))
                core.get_calls += 1
                if core.http_error is not None:
                    self._json(core.http_error, {"error": "forced failure"})
                    return
                if self.headers.get("Authorization") != f"Bearer {core.token}":
                    self._json(401, {"error": "unauthorized"})
                    return
                if not self.path.startswith("/approvals/"):
                    self._json(404, {"error": "not found"})
                    return
                if core.script:
                    step = core.script.pop(0)
                    self._json(200, step(core.posted[-1] if core.posted else {}))
                else:
                    self._json(200, {"status": "pending"})

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{int(self.server.server_address[1])}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


def _make_request(**overrides: Any) -> ApprovalRequest:
    payload = {
        "profile": "default",
        "name": "session",
        "value": "s3cr3t",
        "target": {"id": 42},
        "meta": {"thread": "t1"},
    }
    data: dict[str, Any] = {
        "service": "browser-proxy",
        "action": "cookie-set",
        "actor": "agent-1",
        "rationale": "Set cookie",
        "payload": payload,
        "locked_fields": ["profile", "target.id", "meta.thread"],
        "review_mode": "card",
        "risk_level": "high",
    }
    data.update(overrides)
    return ApprovalRequest(**data)


def _cookie_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "profile": "default",
        "name": "session",
        "value": "s3cr3t",
        "domain": "example.test",
    }
    payload.update(overrides)
    return payload


# ── Contract shape, signing and shared redaction ──────────────────────────────


def test_canonical_contract_shapes_and_shared_redaction() -> None:
    """Requests carry the canonical 14 fields, responses 9, and display never leaks secrets."""
    payload = _cookie_payload(content_base64="SGVsbG8=", password="hunter2")
    request = build_request("cookie-set", payload, locked_fields=["profile", "name"])
    assert set(request.to_dict()) == set(REQUEST_FIELDS)
    assert len(request.to_dict()) == 14
    assert ApprovalRequest.from_dict(request.to_dict()).to_dict() == request.to_dict()
    assert set(ApprovalResponse(status="approved").to_dict()) == set(RESPONSE_FIELDS)
    assert len(ApprovalResponse(status="approved").to_dict()) == 9
    assert SENSITIVE_FIELDS == ("value", "content_base64", "password")
    assert request.payload == payload
    assert request.original_payload == payload
    assert request.service == "browser-proxy"
    assert request.locked_fields == ["profile", "name"]
    assert request.risk_level == "high"
    assert request.expires_at > request.created_at
    assert REDACTED_MARKER in canonical_json(request.display_context)
    for secret in ("s3cr3t", "SGVsbG8=", "hunter2"):
        assert secret not in canonical_json(request.display_context)
    assert describe_approval_details("cookie-set", payload) == [
        "action: cookie-set",
        'name: "session"',
        "value: <redacted>",
        'domain: "example.test"',
        "content_base64: <redacted>",
        "password: <redacted>",
    ]
    assert redact_payload({"nested": [{"password": "p"}], "safe": 1}) == {
        "nested": [{"password": REDACTED_MARKER}],
        "safe": 1,
    }
    request.validate()


def test_signing_and_locked_field_validation() -> None:
    """HMAC covers the canonical signed subset; locked fields allow dotted paths."""
    response = ApprovalResponse(request_id="req-12345678", status="adjusted", payload={"a": 1})
    sign_response(response, SECRET)
    assert len(response.signature) == 64
    assert verify_response(response, SECRET)
    assert not verify_response(response, "wrong-secret")
    assert not verify_response(
        ApprovalResponse(request_id="req-12345678", status="approved"), SECRET
    )
    response.comment = "tampered"
    assert not verify_response(response, SECRET)
    response = _make_request()
    validate_edited_payload(
        response.original_payload,
        {**response.payload, "value": "edited"},
        ["profile", "target.id", "meta.thread"],
    )
    with pytest.raises(LockedFieldError, match="locked field modified: profile"):
        validate_edited_payload(
            response.original_payload, {**response.payload, "profile": "other"}, ["profile"]
        )
    with pytest.raises(LockedFieldError, match="locked field modified: meta.thread"):
        validate_edited_payload(
            response.original_payload,
            {**response.payload, "meta": {"thread": "t2"}},
            ["meta.thread"],
        )


def test_hitl_config_env_and_provider_selection(monkeypatch) -> None:
    """Defaults preserve local-web and 20 s; HITL_* overrides select external."""
    assert config.hitl_config().backend == "local-web"
    assert config.hitl_config().timeout == DEFAULT_TIMEOUT_SEC == 20.0
    assert isinstance(provider_from_env(), LocalWebBackend)
    assert isinstance(provider_from_env(), HitlProvider)

    monkeypatch.setenv("BROWSER_PROXY_HITL_TIMEOUT_SECONDS", "33")
    assert config.hitl_config().timeout == 33.0
    monkeypatch.setenv("HITL_TIMEOUT", "12.5")
    assert config.hitl_config().timeout == 12.5

    monkeypatch.setenv("HITL_BACKEND", "external")
    monkeypatch.setenv("HITL_URL", "http://approval.example")
    monkeypatch.setenv("HITL_TOKEN", TOKEN)
    monkeypatch.setenv("HITL_SIGNING_SECRET", SECRET)
    provider = provider_from_env()
    assert isinstance(provider, ExternalBackend)
    assert provider.url == "http://approval.example"
    assert provider.timeout == 12.5

    monkeypatch.setenv("HITL_BACKEND", "bogus")
    with pytest.raises(ApprovalError, match="Unknown HITL_BACKEND"):
        provider_from_env()
    monkeypatch.setenv("HITL_BACKEND", "external")
    monkeypatch.setenv("HITL_TIMEOUT", "not-a-number")
    with pytest.raises(ApprovalError, match="Invalid HITL_TIMEOUT"):
        provider_from_env()


# ── ExternalBackend ───────────────────────────────────────────────────────────


def test_external_backend_requires_config() -> None:
    """Missing credentials fail closed before any HTTP call."""
    with pytest.raises(ApprovalError, match="HITL_URL"):
        ExternalBackend("", "", "")
    with pytest.raises(ApprovalError, match="HITL_TOKEN"):
        ExternalBackend("http://approval.example", "", SECRET)
    with pytest.raises(ApprovalError, match="HITL_SIGNING_SECRET"):
        ExternalBackend("http://approval.example", TOKEN, "")


def test_external_backend_post_poll_and_signed_adjustment() -> None:
    """A signed adjusted decision is accepted with its edited payload and comment."""
    req = _make_request()
    edited = {**req.payload, "value": "tightened"}
    with _FakeHitlCore(
        script=[
            lambda _: {"status": "pending"},
            lambda posted: {
                "status": "adjusted",
                "response": _signed_response(
                    ApprovalRequest.from_dict(posted),
                    status="adjusted",
                    payload=edited,
                    comment="tightened value",
                    edited=True,
                ),
            },
        ]
    ) as core:
        backend = ExternalBackend(core.url, TOKEN, SECRET, timeout=2, poll_interval=0.01)
        assert isinstance(backend, HitlProvider)
        result = backend.request_approval(req)

    assert result.status == "adjusted"
    assert result.payload == edited
    assert result.edited is True
    assert result.comment == "tightened value"
    assert verify_response(result, SECRET)
    assert len(core.posted) == 1
    assert set(core.posted[0]) == set(REQUEST_FIELDS)
    assert core.posted[0]["service"] == "browser-proxy"
    assert core.posted[0]["action"] == "cookie-set"
    assert core.posted[0]["locked_fields"] == ["profile", "target.id", "meta.thread"]
    assert core.auth_headers and all(h == f"Bearer {TOKEN}" for h in core.auth_headers)
    assert core.get_calls == 2


def test_external_backend_hmac_tamper_fails_closed() -> None:
    """A modified signed field cannot be accepted under any circumstances."""
    req = _make_request()

    def tamper(field: str) -> Callable[[dict[str, Any]], dict[str, Any]]:
        def script(posted: dict[str, Any]) -> dict[str, Any]:
            return {
                "status": "approved",
                "response": {
                    **_signed_response(ApprovalRequest.from_dict(posted)),
                    field: "tampered",
                },
            }

        return script

    for field in ("comment", "payload", "reviewer", "edited", "nonce"):
        with _FakeHitlCore(script=[tamper(field)]) as core:
            backend = ExternalBackend(core.url, TOKEN, SECRET, timeout=2, poll_interval=0.01)
            with pytest.raises(ApprovalError, match="invalid HITL signature"):
                backend.request_approval(req)


def test_external_backend_locked_fields_fail_closed() -> None:
    """A valid signature still cannot change a locked identity field."""
    req = _make_request()
    with _FakeHitlCore(
        script=[
            lambda posted: {
                "status": "adjusted",
                "response": _signed_response(
                    ApprovalRequest.from_dict(posted),
                    status="adjusted",
                    payload={**req.payload, "profile": "other"},
                    edited=True,
                ),
            }
        ]
    ) as core:
        backend = ExternalBackend(core.url, TOKEN, SECRET, timeout=2, poll_interval=0.01)
        with pytest.raises(LockedFieldError, match="locked field modified: profile"):
            backend.request_approval(req)


def test_external_backend_timeout_and_transport_errors_fail_closed() -> None:
    """Pending-forever, HTTP error and unreachable service all fail closed."""
    req = _make_request()
    with _FakeHitlCore(script=[lambda _: {"status": "pending"}]) as core:
        backend = ExternalBackend(core.url, TOKEN, SECRET, timeout=0.2, poll_interval=0.01)
        with pytest.raises(ApprovalError, match="approval timed out") as exc:
            backend.request_approval(req)
        assert exc.value.code == "APPROVAL_TIMEOUT"

    with _FakeHitlCore() as core:
        core.http_error = 500
        with pytest.raises(ApprovalError, match="hitl-core HTTP 500"):
            ExternalBackend(core.url, TOKEN, SECRET, timeout=2).request_approval(req)

    unreachable = ExternalBackend("http://127.0.0.1:9", TOKEN, SECRET, timeout=0.2)
    with pytest.raises(ApprovalError, match="hitl-core unreachable"):
        unreachable.request_approval(req)


# ── LocalWebBackend (unchanged Edge MV3 extension bridge) ─────────────────────


def test_local_web_backend_preserves_mv3_extension_approval(tmp_path, monkeypatch) -> None:
    """Wire shape, profile routing and timeout stay byte-compatible with the MV3 extension."""
    monkeypatch.setenv("BROWSER_PROXY_PERSISTENT_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("BROWSER_PROXY_EXTENSION_PORT", "0")

    async def run() -> None:
        bridge = hitl_backend.ExtensionBridge()
        bridge.pair("shared-pairing-secret-1234567")
        await bridge.start()
        token = (tmp_path / "state/extension.env").read_text()
        backend = LocalWebBackend(bridge=bridge, timeout=7.0, loop=asyncio.get_running_loop())
        req = build_request("cookie-set", _cookie_payload(), locked_fields=["profile"], timeout=7.0)
        async with connect(f"ws://127.0.0.1:{bridge.port}") as extension:
            await extension.send(
                json.dumps(
                    {
                        "type": "handshake",
                        "token": token,
                        "extension_id": "edge-test",
                        "profile": "default",
                    }
                )
            )
            assert json.loads(await extension.recv())["status"] == "accepted"
            result_task = asyncio.create_task(asyncio.to_thread(backend.request_approval, req))
            bridge_message = json.loads(await extension.recv())
            assert bridge_message == {
                "type": "request",
                "id": bridge_message["id"],
                "kind": "approval",
                "payload": {
                    "action": "cookie-set",
                    "payload": _cookie_payload(),
                    "timeout_seconds": 7.0,
                },
            }
            assert bridge._pending_profile[bridge_message["id"]] == "default"
            await extension.send(
                json.dumps(
                    {
                        "type": "response",
                        "id": bridge_message["id"],
                        "ok": True,
                        "data": {"decision": "approved"},
                    }
                )
            )
            result = await result_task
            assert result.status == "approved"
            assert result.payload == _cookie_payload()
            assert result.comment == ""
            assert result.edited is False
            assert result.reviewer == "local-web"
        await bridge.stop()

    asyncio.run(run())


def test_local_web_backend_rejection_timeout_and_locked_fields(tmp_path, monkeypatch) -> None:
    """Legacy denial, timeout and locked edits all fail closed with real codes."""
    monkeypatch.setenv("BROWSER_PROXY_PERSISTENT_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("BROWSER_PROXY_EXTENSION_PORT", "0")

    async def run() -> None:
        bridge = hitl_backend.ExtensionBridge()
        bridge.pair("shared-pairing-secret-1234567")
        await bridge.start()
        token = (tmp_path / "state/extension.env").read_text()
        backend = LocalWebBackend(bridge=bridge, timeout=0.2, loop=asyncio.get_running_loop())
        req = build_request("cookie-set", _cookie_payload(), locked_fields=["profile"], timeout=0.2)

        async with connect(f"ws://127.0.0.1:{bridge.port}") as extension:
            await extension.send(
                json.dumps(
                    {
                        "type": "handshake",
                        "token": token,
                        "extension_id": "edge-test",
                        "profile": "default",
                    }
                )
            )
            assert json.loads(await extension.recv())["status"] == "accepted"

            denying = asyncio.create_task(asyncio.to_thread(backend.request_approval, req))
            message = json.loads(await extension.recv())
            await extension.send(
                json.dumps(
                    {
                        "type": "response",
                        "id": message["id"],
                        "ok": False,
                        "data": {"decision": "rejected", "message": "Rejected by user"},
                    }
                )
            )
            with pytest.raises(ApprovalError, match="Rejected by user") as exc:
                await denying
            assert exc.value.code == "APPROVAL_REJECTED"

            editing = asyncio.create_task(asyncio.to_thread(backend.request_approval, req))
            message = json.loads(await extension.recv())
            await extension.send(
                json.dumps(
                    {
                        "type": "response",
                        "id": message["id"],
                        "ok": True,
                        "data": {
                            "decision": "approved",
                            "payload": _cookie_payload(profile="other"),
                        },
                    }
                )
            )
            with pytest.raises(LockedFieldError, match="locked field modified: profile"):
                await editing

            with pytest.raises(ApprovalError, match="daemon gave up waiting") as exc:
                await asyncio.to_thread(backend.request_approval, req)
            assert exc.value.code == "APPROVAL_TIMEOUT"
        await bridge.stop()

    asyncio.run(run())


# ── Daemon delegation and policy gates ────────────────────────────────────────


def _daemon_with_profile(tmp_path, monkeypatch) -> Daemon:
    """Build a daemon with one pre-started, Edge-initialized fake profile."""
    monkeypatch.setenv("BROWSER_PROXY_PROFILE_ROOT", str(tmp_path / "profiles"))
    monkeypatch.setenv("BROWSER_PROXY_EDGE_PORT", "9222")
    materialize_edge_profile("default")
    (edge_profile_dir("default") / "Local State").write_text("{}")
    return Daemon()


async def _dispatch_action(daemon: Daemon, action: str, payload: dict[str, Any]) -> Any:
    return await daemon.dispatch(
        RpcRequest(id="1", method="do", params={"action": action, "payload": payload})
    )


async def _dispatch_cookie_set(daemon: Daemon) -> Any:
    return await _dispatch_action(daemon, "cookie-set", _cookie_payload())


def _cookie_result(daemon: Daemon) -> Any:
    return asyncio.run(_dispatch_cookie_set(daemon))


def test_daemon_dispatch_external_backend_approved_and_adjusted(monkeypatch, tmp_path) -> None:
    """Daemon delegates to the selected provider and applies the approved/adjusted payload."""
    cdp_calls: list[tuple[str, dict[str, Any]]] = []

    async def call(self: CdpBrowser, method: str, params: dict[str, Any]) -> dict[str, Any]:
        cdp_calls.append((method, params))
        if method == "Storage.setCookies":
            cookie = params["cookies"][0]
            return {"name": cookie["name"], "domain": cookie["domain"]}
        return {}

    monkeypatch.setattr(CdpBrowser, "call", call)
    daemon = _daemon_with_profile(tmp_path, monkeypatch)
    monkeypatch.setenv("HITL_BACKEND", "external")
    monkeypatch.setenv("HITL_TOKEN", TOKEN)
    monkeypatch.setenv("HITL_SIGNING_SECRET", SECRET)

    with _FakeHitlCore(
        script=[
            lambda posted: {
                "status": "approved",
                "response": _signed_response(ApprovalRequest.from_dict(posted)),
            }
        ]
    ) as core:
        monkeypatch.setenv("HITL_URL", core.url)
        result = _cookie_result(daemon)
    assert result.meta.status == "ok"
    assert result.data["verification"] == {"name": True}
    assert result.meta.comment == "looks good"
    assert result.meta.edited is False
    assert cdp_calls[-1][0] == "Storage.setCookies"
    assert cdp_calls[-1][1]["cookies"][0]["value"] == "s3cr3t"

    edited = _cookie_payload(domain="adjusted.example")
    with _FakeHitlCore(
        script=[
            lambda posted: {
                "status": "adjusted",
                "response": _signed_response(
                    ApprovalRequest.from_dict(posted),
                    status="adjusted",
                    payload=edited,
                    comment="narrowed domain",
                    edited=True,
                ),
            }
        ]
    ) as core:
        monkeypatch.setenv("HITL_URL", core.url)
        result = _cookie_result(daemon)
    assert result.meta.status == "ok", result.data
    assert result.meta.comment == "narrowed domain"
    assert result.meta.edited is True
    assert cdp_calls[-1][1]["cookies"][0]["domain"] == "adjusted.example"


@pytest.mark.parametrize(
    ("cases", "expected_code"),
    [
        ("tamper", "APPROVAL_UNAVAILABLE"),
        ("locked", "APPROVAL_REJECTED"),
        ("timeout", "APPROVAL_TIMEOUT"),
        ("rejected", "APPROVAL_REJECTED"),
    ],
)
def test_daemon_dispatch_external_fail_closed_before_action(
    monkeypatch, tmp_path, cases: str, expected_code: str
) -> None:
    """Every external failure mode blocks the action with the real error code."""
    cdp_calls: list[tuple[str, dict[str, Any]]] = []

    async def call(self: CdpBrowser, method: str, params: dict[str, Any]) -> dict[str, Any]:
        cdp_calls.append((method, params))
        return {}

    monkeypatch.setattr(CdpBrowser, "call", call)
    daemon = _daemon_with_profile(tmp_path, monkeypatch)
    monkeypatch.setenv("HITL_BACKEND", "external")
    monkeypatch.setenv("HITL_TOKEN", TOKEN)
    monkeypatch.setenv("HITL_SIGNING_SECRET", SECRET)
    monkeypatch.setenv("HITL_TIMEOUT", "0.2")

    def build_case(posted: dict[str, Any]) -> dict[str, Any]:
        request = ApprovalRequest.from_dict(posted)
        if cases == "tamper":
            return {
                "status": "approved",
                "response": {**_signed_response(request), "comment": "tampered"},
            }
        if cases == "locked":
            return {
                "status": "adjusted",
                "response": _signed_response(
                    request,
                    status="adjusted",
                    payload={**request.original_payload, "name": "other"},
                    edited=True,
                ),
            }
        if cases == "rejected":
            return {"status": "rejected", "response": _signed_response(request, status="rejected")}
        return {"status": "pending"}

    action = "cookie-remove" if cases == "locked" else "cookie-set"
    payload = (
        {"profile": "default", "name": "session", "domain": "example.test"}
        if cases == "locked"
        else _cookie_payload()
    )
    with _FakeHitlCore(script=[build_case] * (6 if cases == "timeout" else 1)) as core:
        monkeypatch.setenv("HITL_URL", core.url)
        result = asyncio.run(_dispatch_action(daemon, action, payload))
        if cases != "timeout":
            assert len(core.posted) == 1
            assert core.posted[0]["locked_fields"] == (
                ["name", "domain"] if cases == "locked" else []
            )
            assert core.posted[0]["service"] == "browser-proxy"
            assert "s3cr3t" not in canonical_json(core.posted[0]["display_context"])

    assert result.meta.status == "error"
    assert result.data["code"] == expected_code
    assert cdp_calls == []


def test_daemon_dispatch_external_config_errors_fail_closed(monkeypatch, tmp_path) -> None:
    """Bad HITL_BACKEND or missing external credentials never fall back to local approval."""
    daemon = _daemon_with_profile(tmp_path, monkeypatch)
    monkeypatch.setenv("HITL_BACKEND", "external")
    assert _cookie_result(daemon).data["code"] == "APPROVAL_UNAVAILABLE"
    monkeypatch.setenv("HITL_BACKEND", "nonexistent")
    assert _cookie_result(daemon).data["code"] == "APPROVAL_UNAVAILABLE"


def test_daemon_dispatch_local_web_backend_remains_unchanged(tmp_path, monkeypatch) -> None:
    """Default local-web backend still completes mutations via the MV3 extension overlay."""
    cdp_calls: list[tuple[str, dict[str, Any]]] = []

    async def call(self: CdpBrowser, method: str, params: dict[str, Any]) -> dict[str, Any]:
        cdp_calls.append((method, params))
        return {}

    monkeypatch.setattr(CdpBrowser, "call", call)
    monkeypatch.setenv("BROWSER_PROXY_PERSISTENT_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("BROWSER_PROXY_EXTENSION_PORT", "0")
    daemon = _daemon_with_profile(tmp_path, monkeypatch)
    daemon.bridge.pair("shared-pairing-secret-1234567")
    token = (tmp_path / "state/extension.env").read_text()

    async def run() -> None:
        await daemon.bridge.start()
        async with connect(f"ws://127.0.0.1:{daemon.bridge.port}") as extension:
            await extension.send(
                json.dumps(
                    {
                        "type": "handshake",
                        "token": token,
                        "extension_id": "edge-test",
                        "profile": "default",
                    }
                )
            )
            assert json.loads(await extension.recv())["status"] == "accepted"
            dispatch_task = asyncio.create_task(_dispatch_cookie_set(daemon))
            message = json.loads(await extension.recv())
            assert message["kind"] == "approval"
            assert message["payload"]["action"] == "cookie-set"
            await extension.send(
                json.dumps(
                    {
                        "type": "response",
                        "id": message["id"],
                        "ok": False,
                        "data": {"decision": "rejected", "message": "Rejected by user"},
                    }
                )
            )
            denied = await dispatch_task
            assert denied.meta.status == "error"
            assert denied.data["code"] == "APPROVAL_REJECTED"
            assert "Rejected by user" in denied.data["message"]
            assert cdp_calls == []

            dispatch_task = asyncio.create_task(_dispatch_cookie_set(daemon))
            message = json.loads(await extension.recv())
            await extension.send(
                json.dumps(
                    {
                        "type": "response",
                        "id": message["id"],
                        "ok": True,
                        "data": {"decision": "approved"},
                    }
                )
            )
            approved = await dispatch_task
            assert approved.meta.status == "ok"
            assert cdp_calls[-1][0] == "Storage.setCookies"
        await daemon.bridge.stop()

    asyncio.run(run())


def test_policy_approval_remains_the_sole_gate(monkeypatch, tmp_path) -> None:
    """Only policy-gated actions (and non-read-only raw) reach the HITL provider."""
    provider_calls: list[str] = []
    cdp_calls: list[str] = []

    class RecordingProvider:
        def request_approval(self, request: ApprovalRequest) -> ApprovalResponse:
            provider_calls.append(request.action)
            return ApprovalResponse(
                request_id=request.request_id, status="approved", payload=request.payload
            )

    monkeypatch.setattr(hitl_backend, "provider_from_env", lambda **_: RecordingProvider())

    async def call(self: CdpBrowser, method: str, params: dict[str, Any]) -> dict[str, Any]:
        cdp_calls.append(method)
        return {"cookies": [], "targets": []}

    monkeypatch.setattr(CdpBrowser, "call", call)
    daemon = _daemon_with_profile(tmp_path, monkeypatch)

    read_only = asyncio.run(
        daemon.dispatch(
            RpcRequest(
                id="1",
                method="do",
                params={
                    "action": "raw",
                    "payload": {
                        "profile": "default",
                        "protocol": "cdp-browser",
                        "method": "Browser.getVersion",
                    },
                },
            )
        )
    )
    assert read_only.meta.status == "ok"
    assert provider_calls == []
    assert "Browser.getVersion" in cdp_calls

    assert REGISTRY["cookie-set"].policy.approval is True
    assert REGISTRY["bookmark-list"].policy.approval is False
    result = _cookie_result(daemon)
    assert result.meta.status == "ok"
    assert provider_calls == ["cookie-set"]
