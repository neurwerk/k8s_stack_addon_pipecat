"""Boundaries; all endpoints, identities and media are synthetic."""

import asyncio
import base64
import hashlib
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from pipecat.frames.frames import ErrorFrame, LLMContextFrame, LLMTextFrame
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.frame_processor import FrameDirection
from starlette.requests import Request
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from simple_chatbot.auth import Auth
from simple_chatbot.config import ConversationOptions, Settings
from simple_chatbot.notices import NoticeSplitter, SpeechControlFilter
from simple_chatbot.server import create_app
from simple_chatbot.services import GatewayLLM
from simple_chatbot.webrtc import BrowserMessages
from simple_chatbot.websocket import BrowserSerializer


def settings(key: Path, *, protected=False, enabled=True, bot="example") -> Settings:
    data = dict(
        bot_id=bot,
        url_slug=bot.replace("-", "_"),
        sessions_enabled=enabled,
        public_origin="https://voice.example.com",
        gateway_origin="https://gateway.example.com",
        binding_id="voice",
        model_id="canonical-model",
        anonymous=not protected,
        stt={"base_url": "https://speech.example.com/v1", "model": "whisper-1"},
        tts={"base_url": "https://speech.example.com/v1", "model": "tts-1"},
    )
    if protected:
        data["oidc"] = dict(
            issuer="https://identity.example.com/realms/example", client_secret={"file": str(key)}
        )
    else:
        data["anonymous_key"] = {"file": str(key)}
    return Settings.model_validate(data)


class SpeechSettingsTests(unittest.TestCase):
    def test_bearer_modes_require_the_exact_native_gateway_urls(self):
        config = settings(Path("unused"), protected=True).model_dump()
        for kind in ("stt", "tts"):
            config[kind].update(
                gateway=True, base_url="https://gateway.example.com/self-hosted/api/v1"
            )
        config["diarization"] = dict(
            gateway=True,
            url="wss://gateway.example.com/self-hosted/api/v1/audio/diarization/stream",
        )
        Settings.model_validate(config)
        for kind, field, invalid in (
            ("stt", "base_url", "https://worker.example.com/self-hosted/api/v1"),
            ("tts", "base_url", "https://gateway.example.com:8443/self-hosted/api/v1"),
            ("stt", "base_url", "https://user@gateway.example.com/self-hosted/api/v1"),
            ("tts", "base_url", "https://gateway.example.com/self-hosted/api/v1?"),
            (
                "diarization",
                "url",
                "wss://worker.example.com/self-hosted/api/v1/audio/diarization/stream",
            ),
            (
                "diarization",
                "url",
                "ws://gateway.example.com/self-hosted/api/v1/audio/diarization/stream",
            ),
            ("diarization", "url", "wss://gateway.example.com/v1/diarization/stream"),
            (
                "diarization",
                "url",
                "wss://gateway.example.com/self-hosted/api/v1/audio/diarization/stream#",
            ),
        ):
            with self.subTest(kind=kind, invalid=invalid), self.assertRaises(ValueError):
                Settings.model_validate({**config, kind: {**config[kind], field: invalid}})

    def test_gateway_native_endpoints_accept_equivalent_https_ports(self):
        config = settings(Path("unused"), protected=True).model_dump()
        for origin_port, endpoint_port in ((":443", ""), ("", ":443")):
            with self.subTest(origin_port=origin_port, endpoint_port=endpoint_port):
                config["gateway_origin"] = f"https://gateway.example.com{origin_port}/"
                authority = f"GATEWAY.example.com.{endpoint_port}"
                for kind in ("stt", "tts"):
                    config[kind].update(
                        gateway=True, base_url=f"https://{authority}/self-hosted/api/v1/"
                    )
                config["diarization"] = dict(
                    gateway=True,
                    url=f"wss://{authority}/self-hosted/api/v1/audio/diarization/stream",
                )
                Settings.model_validate(config)

    def test_gateway_chat_override_must_share_the_caller_origin(self):
        config = settings(Path("unused"), protected=True).model_dump()
        routes = {
            "stt": {
                **config["stt"],
                "gateway": True,
                "base_url": "https://gateway.example.com:8443/self-hosted/api/v1/",
            },
            "tts": {
                **config["tts"],
                "gateway": True,
                "base_url": "https://gateway.example.com:8443/self-hosted/api/v1/",
            },
            "diarization": {
                "gateway": True,
                "url": "wss://gateway.example.com:8443/self-hosted/api/v1/audio/diarization/stream",
            },
        }
        config.update(gateway_origin="https://gateway.example.com:8443/")
        for kind, route in routes.items():
            native = {**config, kind: route}
            with self.subTest(kind=kind):
                settings_with_chat = Settings.model_validate(
                    {
                        **native,
                        "gateway_base_url": "https://GATEWAY.example.com:8443/openrouter/api/v1/",
                    }
                )
                self.assertEqual(
                    settings_with_chat.gateway_url,
                    "https://GATEWAY.example.com:8443/openrouter/api/v1/chat/completions",
                )
                for override in (
                    "https://other.example.com:8443/openrouter/api/v1",
                    "https://gateway.example.com/openrouter/api/v1",
                    "https://gateway.example.com:8444/openrouter/api/v1",
                    "https://gateway.example.com:8443@other.example.com/openrouter/api/v1",
                ):
                    with self.subTest(override=override), self.assertRaises(ValueError):
                        Settings.model_validate({**native, "gateway_base_url": override})
                with self.assertRaisesRegex(ValueError, "protected bot"):
                    Settings.model_validate({**native, "anonymous": True})

        config["gateway_base_url"] = "https://other.example.com/openrouter/api/v1"
        Settings.model_validate(config)
        config.update(
            gateway_origin="https://gateway.example.com:443/",
            gateway_base_url="https://gateway.example.com/openrouter/api/v1/",
            stt={**routes["stt"], "base_url": "https://gateway.example.com:443/self-hosted/api/v1"},
        )
        Settings.model_validate(config)


class NoticeTests(unittest.TestCase):
    def test_all_marker_boundaries_and_single_character_chunks(self):
        # Wire examples are deliberately independent of the splitter constant:
        # the gateway heading changed without changing the demo's old tests.
        for marker in (
            "\n\n---\nPII protection notice — powered by neurwerk\n",
            "\n\n---\nPII Engine Notice\n",
        ):
            content = "Hello, world." + marker + "Private report"
            for boundary in range(len(content) + 1):
                splitter = NoticeSplitter()
                speech = splitter.feed(content[:boundary]) + splitter.feed(content[boundary:])
                speech += splitter.finish()
                self.assertEqual(speech, "Hello, world.")
                self.assertEqual(splitter.notice, "Private report")
            splitter = NoticeSplitter()
            self.assertEqual("".join(splitter.feed(c) for c in content), "Hello, world.")
            self.assertEqual(splitter.notice, "Private report")

    def test_near_marker_is_normal_text_but_truncated_marker_is_not_speech(self):
        text = "Hello.\n\n---\nAn ordinary heading."
        splitter = NoticeSplitter()
        self.assertEqual("".join(splitter.feed(c) for c in text) + splitter.finish(), text)
        splitter = NoticeSplitter()
        self.assertEqual(splitter.feed("Hello.\n\n---\nPII protection notice — powered"), "Hello.")
        self.assertEqual(splitter.finish(), "")

    def test_inline_controls_split_at_every_boundary(self):
        for tag in ("think", "analysis", "reasoning", "tool_call", "function_call"):
            content = f"Hi.<{tag}>not speech</{tag}> Bye."
            for boundary in range(len(content) + 1):
                gate = SpeechControlFilter()
                self.assertEqual(
                    gate.feed(content[:boundary]) + gate.feed(content[boundary:]), "Hi. Bye."
                )
        gate = SpeechControlFilter()
        self.assertEqual(gate.feed("Public<think>unfinished secret"), "Public")


class AuthTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.keyfile = Path(self.temporary.name) / "credential"
        self.keyfile.write_text("synthetic-credential")
        self.config = settings(self.keyfile, protected=True)
        self.signing = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.http = httpx.AsyncClient(transport=httpx.MockTransport(self.token_endpoint))
        self.auth = Auth(self.config, self.http)
        self.auth.metadata = {
            "authorization_endpoint": "https://identity.example.com/auth",
            "token_endpoint": "https://identity.example.com/token",
        }
        public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self.signing.public_key()))
        public["kid"] = "synthetic"
        self.auth.jwks = {"keys": [public]}
        self.identity_overrides = {}
        self.access_overrides = {}
        self.token_data = {}

    async def asyncTearDown(self):
        await self.http.aclose()
        self.temporary.cleanup()

    def token(self, audience, **overrides):
        claims = dict(
            iss=self.config.oidc.issuer,
            sub="synthetic-user",
            aud=audience,
            iat=int(time.time()),
            exp=int(time.time()) + 300,
            azp="pipecat",
        )
        claims.update(overrides)
        return jwt.encode(claims, self.signing, algorithm="RS256", headers={"kid": "synthetic"})

    def token_endpoint(self, request):
        self.token_data = parse_qs(request.content.decode())
        nonce = self.active_login.nonce
        identity = self.token("pipecat", **{"nonce": nonce, **self.identity_overrides})
        access = self.token(
            "agentgateway", **{"realm_access": {"roles": ["pipecat-user"]}, **self.access_overrides}
        )
        return httpx.Response(200, json={"id_token": identity, "access_token": access})

    def login_request(self):
        response = self.auth.login()
        query = parse_qs(urlsplit(response.headers["location"]).query)
        state = query["state"][0]
        self.active_login = self.auth.logins[state]
        request = Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/example/auth/callback",
                "query_string": urlencode({"state": state, "code": "synthetic"}).encode(),
                "headers": [(b"cookie", (self.auth.cookie + "-login=" + state).encode())],
            }
        )
        return query, request

    async def test_signature_issuer_audience_expiry_and_authorized_client(self):
        forged = jwt.encode(
            {
                "iss": self.config.oidc.issuer,
                "sub": "user",
                "aud": "agentgateway",
                "iat": int(time.time()),
                "exp": int(time.time()) + 300,
            },
            rsa.generate_private_key(public_exponent=65537, key_size=2048),
            algorithm="RS256",
            headers={"kid": "synthetic"},
        )
        with self.assertRaises(jwt.PyJWTError):
            await self.auth.decode(forged, "agentgateway")
        for override in (
            {"iss": "https://wrong.example.com"},
            {"aud": "wrong"},
            {"exp": int(time.time()) - 1},
        ):
            with self.assertRaises(jwt.PyJWTError):
                await self.auth.decode(self.token("agentgateway", **override), "agentgateway")
        self.access_overrides = {"azp": "other-client"}
        _, request = self.login_request()
        with self.assertRaises(HTTPException):
            await self.auth.callback(request)

    async def test_state_nonce_roles_pkce_and_single_use(self):
        query, request = self.login_request()
        verifier = self.active_login.verifier
        expected = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .decode()
            .rstrip("=")
        )
        self.assertEqual(query["code_challenge"], [expected])
        response = await self.auth.callback(request)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(self.token_data["code_verifier"], [verifier])
        self.assertEqual(self.token_data["redirect_uri"], [self.config.callback])
        with self.assertRaises(HTTPException):
            await self.auth.callback(request)
        self.identity_overrides = {"nonce": "wrong"}
        _, request = self.login_request()
        with self.assertRaises(HTTPException):
            await self.auth.callback(request)
        self.identity_overrides = {}
        self.access_overrides = {"realm_access": {"roles": []}}
        _, request = self.login_request()
        with self.assertRaises(HTTPException):
            await self.auth.callback(request)
        request = Request({"type": "http", "headers": [], "query_string": b"state=wrong"})
        with self.assertRaises(HTTPException):
            await self.auth.callback(request)

    def test_no_protected_to_anonymous_downgrade(self):
        data = self.config.model_dump()
        data["anonymous_key"] = {"file": str(self.keyfile)}
        with self.assertRaises(ValueError):
            Settings.model_validate(data)


class FakeConnection:
    counter = 0
    instances = []

    def __init__(self, **kwargs):
        FakeConnection.counter += 1
        self.pc_id = f"synthetic-{self.counter}"
        self.closed = False
        self.__class__.instances.append(self)

    async def initialize(self, *args):
        await asyncio.sleep(0)

    async def renegotiate(self, *args):
        pass

    def get_answer(self):
        return {"pc_id": self.pc_id, "sdp": "synthetic", "type": "answer"}

    async def add_ice_candidate(self, candidate):
        pass

    async def disconnect(self):
        self.closed = True


class PageAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        static = self.root / "frontend" / "dist"
        (static / "assets").mkdir(parents=True)
        self.page = "<!doctype html><title>Synthetic app page</title>"
        (static / "index.html").write_text(self.page)
        self.enterContext(
            patch("simple_chatbot.server.__file__", str(self.root / "simple_chatbot" / "server.py"))
        )
        self.enterContext(patch("simple_chatbot.server.Auth.initialize", new=AsyncMock()))

    def client(self, *, protected=True):
        config = settings(self.root / "unused", protected=protected, enabled=False)
        app = create_app(config)
        client = self.enterContext(
            TestClient(app, base_url=config.public_origin, follow_redirects=False)
        )
        return app, client

    def assert_login_redirect(self, response):
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/example/auth/login")
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertNotIn(self.page, response.text)

    def test_private_page_requires_signed_in_session(self):
        app, client = self.client()
        self.assert_login_redirect(client.get("/example/"))
        self.assertNotIn("model", client.get("/example/api/config").json())
        unsigned = app.state.auth.create("", "anonymous", time.time() + 300)
        client.cookies.set(app.state.auth.cookie, unsigned.id)
        self.assert_login_redirect(client.get("/example/"))
        self.assertEqual(client.get("/healthz").status_code, 200)
        self.assertNotIn("model", client.get("/example/api/config").json())

    def test_signed_in_page_and_local_logout(self):
        app, client = self.client()
        session = app.state.auth.create(
            "synthetic-token", "user", time.time() + 300, signed_in=True
        )
        client.cookies.set(app.state.auth.cookie, session.id)
        response = client.get("/example/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.text, self.page)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(client.get("/example/api/config").json()["model"], "canonical-model")
        response = client.post(
            "/example/auth/logout",
            headers={"origin": "https://voice.example.com", "x-csrf-token": session.csrf},
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(session.id, app.state.auth.sessions)
        self.assert_login_redirect(client.get("/example/"))
        with patch.object(app.state.auth, "login") as login:
            landing = client.get("/example/auth/signed-out", follow_redirects=True)
            login.assert_not_called()
        self.assertEqual(landing.status_code, 200)
        self.assertEqual(landing.headers["cache-control"], "no-store")
        self.assertIn('href="/example/auth/login"', landing.text)
        self.assertIn("Your Keycloak session may still be active.", landing.text)
        self.assertNotIn(self.page, landing.text)

    def test_rejected_logout_keeps_app_session(self):
        app, client = self.client()
        session = app.state.auth.create(
            "synthetic-token", "user", time.time() + 300, signed_in=True
        )
        client.cookies.set(app.state.auth.cookie, session.id)
        response = client.post(
            "/example/auth/logout",
            headers={"origin": "https://voice.example.com", "x-csrf-token": "invalid"},
        )
        self.assertEqual(response.status_code, 403)
        self.assertIn(session.id, app.state.auth.sessions)
        self.assertEqual(client.get("/example/").text, self.page)

    def test_expired_private_session_redirects_to_login(self):
        app, client = self.client()
        session = app.state.auth.create(
            "synthetic-token", "user", time.time() + 300, signed_in=True
        )
        client.cookies.set(app.state.auth.cookie, session.id)
        session.expires = time.time() - 1
        self.assert_login_redirect(client.get("/example/"))
        self.assertNotIn("model", client.get("/example/api/config").json())

    def test_explicit_anonymous_app_shows_page_without_login(self):
        _, client = self.client(protected=False)
        response = client.get("/example/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.text, self.page)
        reset = client.get("/example/auth/signed-out")
        self.assertEqual(reset.status_code, 303)
        self.assertEqual(reset.headers["location"], "/example/")


class SessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_shutdown_disconnect_failure_closes_shared_http_client(self):
        config = settings(Path("unused"), protected=True)
        shared = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200)))
        self.addAsyncCleanup(shared.aclose)
        with patch("simple_chatbot.server.httpx.AsyncClient", return_value=shared):
            app = create_app(config)
        started = asyncio.Event()
        failure = RuntimeError("synthetic disconnect failure")

        async def bot(*args):
            started.set()
            await asyncio.Event().wait()

        with (
            patch("simple_chatbot.server.Auth.initialize", new=AsyncMock()),
            patch("simple_chatbot.server.SmallWebRTCConnection", FakeConnection),
            patch.object(FakeConnection, "disconnect", new=AsyncMock(side_effect=failure)),
        ):
            with self.assertRaises(RuntimeError) as raised:
                async with app.router.lifespan_context(app):
                    app.state.run_bot = bot
                    session = app.state.auth.create(
                        "synthetic-token", "user", time.time() + 300, signed_in=True
                    )
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app), base_url=config.public_origin
                    ) as client:
                        client.cookies.set(app.state.auth.cookie, session.id)
                        client.headers.update(
                            {"x-csrf-token": session.csrf, "origin": config.public_origin}
                        )
                        response = await client.post(
                            "/example/api/offer", json={"sdp": "synthetic", "type": "offer"}
                        )
                        self.assertEqual(response.status_code, 200)
                        await asyncio.wait_for(started.wait(), 1)
            self.assertIs(raised.exception, failure)
            self.assertTrue(shared.is_closed)

    async def test_reasoning_admission_validation_and_call_isolation(self):
        config = settings(Path("unused"), protected=True)
        app = create_app(config)
        received = asyncio.Queue()

        async def bot(connection, settings, http, credential, notice, options):
            await received.put((credential, options.reasoning_effort))
            await asyncio.Event().wait()

        with (
            patch("simple_chatbot.server.Auth.initialize", new=AsyncMock()),
            patch("simple_chatbot.server.SmallWebRTCConnection", FakeConnection),
        ):
            async with app.router.lifespan_context(app):
                app.state.run_bot = bot
                transport = httpx.ASGITransport(app)
                async with (
                    httpx.AsyncClient(transport=transport, base_url=config.public_origin) as a,
                    httpx.AsyncClient(transport=transport, base_url=config.public_origin) as b,
                ):
                    offer = {"sdp": "synthetic", "type": "offer"}
                    endpoints = [
                        ("/example/api/offer", lambda options: {**offer, "requestData": options}),
                        ("/example/api/websocket-ticket", lambda options: options),
                    ]
                    for path, body in endpoints:
                        self.assertEqual(
                            (
                                await a.post(path, json=body({"reasoning_effort": "none"}))
                            ).status_code,
                            401,
                        )
                    for client, token in ((a, "synthetic-a"), (b, "synthetic-b")):
                        session = app.state.auth.create(
                            token, token, time.time() + 300, signed_in=True
                        )
                        client.cookies.set(app.state.auth.cookie, session.id)
                        client.headers.update(
                            {"origin": config.public_origin, "x-csrf-token": session.csrf}
                        )
                    before = FakeConnection.counter
                    for path, body in endpoints:
                        for invalid in (
                            {"reasoning_effort": "unknown"},
                            {"reasoning_effort": 1},
                            {"reasoning_effort": {}},
                            {"model": "unapproved"},
                            {"reasoning_effort": "none", "max_tokens": 9999},
                        ):
                            self.assertEqual(
                                (await a.post(path, json=body(invalid))).status_code, 422
                            )
                        for headers in (
                            {"origin": "https://wrong.example.com"},
                            {"x-csrf-token": "wrong"},
                        ):
                            self.assertEqual(
                                (
                                    await a.post(
                                        path,
                                        json=body({"reasoning_effort": "none"}),
                                        headers=headers,
                                    )
                                ).status_code,
                                403,
                            )
                    conflicting = {
                        **offer,
                        "requestData": {"reasoning_effort": "none"},
                        "request_data": {"reasoning_effort": "max"},
                    }
                    self.assertEqual(
                        (await a.post("/example/api/offer", json=conflicting)).status_code, 422
                    )
                    self.assertEqual(FakeConnection.counter, before)
                    self.assertTrue(received.empty())
                    responses = await asyncio.gather(
                        a.post(
                            "/example/api/offer",
                            json={**offer, "requestData": {"reasoning_effort": "none"}},
                        ),
                        b.post(
                            "/example/api/offer",
                            json={**offer, "request_data": {"reasoning_effort": "max"}},
                        ),
                    )
                    self.assertEqual([r.status_code for r in responses], [200, 200])
                    actual = {await asyncio.wait_for(received.get(), 1) for _ in range(2)}
                    self.assertEqual(actual, {("synthetic-a", "none"), ("synthetic-b", "max")})
                    await a.post("/example/api/cancel")
                    self.assertEqual(
                        (await a.post("/example/api/offer", json=offer)).status_code, 200
                    )
                    self.assertEqual(
                        await asyncio.wait_for(received.get(), 1), ("synthetic-a", None)
                    )
                    for client in (a, b):
                        await client.post("/example/api/cancel")

    async def test_optional_public_login_keeps_explicit_bot_credential_mode(self):
        with tempfile.TemporaryDirectory() as temporary:
            key = Path(temporary) / "credential"
            key.write_text("synthetic-scoped-bot-key")
            data = settings(key).model_dump()
            data["oidc"] = settings(key, protected=True).model_dump()["oidc"]
            config = Settings.model_validate(data)
            app = create_app(config)
            received = []
            started = asyncio.Event()

            async def bot(connection, settings, http, credential, notice, options):
                received.append(credential)
                started.set()
                await asyncio.Event().wait()

            with (
                patch("simple_chatbot.server.Auth.initialize", new=AsyncMock()),
                patch("simple_chatbot.server.SmallWebRTCConnection", FakeConnection),
            ):
                async with app.router.lifespan_context(app):
                    app.state.run_bot = bot
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app), base_url=config.public_origin
                    ) as client:
                        result = (await client.get("/example/api/config")).json()
                        self.assertTrue(result["loginAvailable"])
                        self.assertFalse(result["signedIn"])
                        self.assertEqual(result["model"], config.model_id)
                        session = next(iter(app.state.auth.sessions.values()))
                        session.token = "synthetic-delegated-user-token"
                        session.signed_in = True
                        client.headers.update(
                            {"x-csrf-token": result["csrf"], "origin": config.public_origin}
                        )
                        response = await client.post(
                            "/example/api/offer", json={"sdp": "synthetic", "type": "offer"}
                        )
                        self.assertEqual(response.status_code, 200)
                        await asyncio.wait_for(started.wait(), 1)
                        self.assertEqual(received, ["synthetic-scoped-bot-key"])
                        await client.post("/example/api/cancel")

    async def test_ownership_atomic_admission_cancel_and_disabled_sessions(self):
        with tempfile.TemporaryDirectory() as temporary:
            key = Path(temporary) / "credential"
            key.write_text("synthetic-bot-key")
            config = settings(key)
            app = create_app(config)
            cancelled = asyncio.Event()

            async def bot(*args):
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()

            with patch("simple_chatbot.server.SmallWebRTCConnection", FakeConnection):
                async with app.router.lifespan_context(app):
                    app.state.run_bot = bot
                    transport = httpx.ASGITransport(app)
                    async with (
                        httpx.AsyncClient(transport=transport, base_url=config.public_origin) as a,
                        httpx.AsyncClient(transport=transport, base_url=config.public_origin) as b,
                    ):
                        for client in (a, b):
                            result = await client.get("/example/api/config")
                            client.headers.update(
                                {
                                    "x-csrf-token": result.json()["csrf"],
                                    "origin": config.public_origin,
                                }
                            )
                        offer = {"sdp": "synthetic", "type": "offer"}
                        responses = await asyncio.gather(
                            a.post("/example/api/offer", json=offer),
                            a.post("/example/api/offer", json=offer),
                        )
                        self.assertEqual(sorted(r.status_code for r in responses), [200, 409])
                        pc_id = next(r.json()["pc_id"] for r in responses if r.status_code == 200)
                        for method, path, data in [
                            ("POST", "/example/api/offer", {**offer, "pc_id": pc_id}),
                            ("PATCH", "/example/api/offer", {"pc_id": pc_id, "candidates": []}),
                            ("DELETE", "/example/api/connections/" + pc_id, None),
                        ]:
                            self.assertEqual(
                                (await b.request(method, path, json=data)).status_code, 404
                            )
                        self.assertEqual(
                            (await a.post("/other/api/offer", json=offer)).status_code, 404
                        )
                        self.assertEqual((await a.post("/example/api/cancel")).status_code, 200)
                        await asyncio.wait_for(cancelled.wait(), 1)
                        self.assertTrue(FakeConnection.instances[-1].closed)
                        config.sessions_enabled = False
                        result = await a.get("/example/api/config")
                        self.assertFalse(result.json()["sessionsEnabled"])
                        self.assertEqual(
                            (await a.post("/example/api/offer", json=offer)).status_code, 409
                        )
                        self.assertEqual(
                            (await a.post("/example/api/websocket-ticket")).status_code, 409
                        )
                        for session in app.state.auth.sessions.values():
                            session.expires = 0
                        self.assertEqual((await a.post("/example/api/cancel")).status_code, 401)


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def test_reasoning_payload_and_call_isolation(self):
        config = settings(Path("unused"))
        original = config.model_dump()
        captured = []

        def respond(request):
            captured.append(json.loads(request.content))
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content='data: {"choices":[{"index":0,"delta":{"content":"Hello."},'
                '"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n',
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            efforts = [None, "none", "low", "high", "max", None]
            processors = [
                GatewayLLM(
                    config,
                    http,
                    "synthetic",
                    lambda _: None,
                    options=ConversationOptions(reasoning_effort=effort),
                )
                for effort in efforts
            ]
            for llm in processors:
                llm.push_frame = AsyncMock()
                await llm.process_frame(
                    LLMContextFrame(LLMContext([{"role": "user", "content": "Hello"}])),
                    FrameDirection.DOWNSTREAM,
                )
                self.assertTrue(llm.is_usable)
        for effort, body in zip(efforts, captured, strict=True):
            self.assertEqual(body["model"], config.model_id)
            if effort is None:
                self.assertNotIn("reasoning", body)
            else:
                self.assertEqual(body["reasoning"], {"effort": effort})
        self.assertEqual(config.model_dump(), original)

    async def test_configured_api_base_url_and_redirect_credential_boundary(self):
        with tempfile.TemporaryDirectory() as temporary:
            data = settings(Path(temporary) / "unused").model_dump()
            data.update(
                gateway_origin="",
                binding_id="",
                gateway_base_url="https://gateway.example.com/company-chat/v1/",
            )
            config = Settings.model_validate(data)
            captured = []

            def redirect(request):
                captured.append(request)
                return httpx.Response(
                    307, headers={"location": "https://provider.example.com/chat/completions"}
                )

            async with httpx.AsyncClient(
                transport=httpx.MockTransport(redirect), follow_redirects=True
            ) as http:
                llm = GatewayLLM(config, http, "delegated-user-token", lambda _: None)
                llm.push_frame = AsyncMock()
                await llm.process_frame(LLMContextFrame(LLMContext([])), FrameDirection.DOWNSTREAM)
            self.assertEqual(len(captured), 1)
            self.assertEqual(
                str(captured[0].url),
                "https://gateway.example.com/company-chat/v1/chat/completions",
            )
            self.assertEqual(captured[0].headers["Authorization"], "Bearer delegated-user-token")
            self.assertNotIn("X-Neurwerk-Authorization", captured[0].headers)
            self.assertFalse(llm.is_usable)
            for base in (
                "http://gateway.example.com/company-chat/v1",
                "https://user:password@gateway.example.com/company-chat/v1",
                "https://gateway.example.com/v1",
                "https://gateway.example.com/company-chat/v1?key=secret",
                "https://gateway.example.com/company-chat/v1#fragment",
            ):
                with self.subTest(base=base), self.assertRaises(ValueError):
                    Settings.model_validate({**data, "gateway_base_url": base})

    async def test_binding_header_clean_history_and_no_privileged_retry(self):
        with tempfile.TemporaryDirectory() as temporary:
            key = Path(temporary) / "key"
            key.write_text("must-not-be-used")
            config = settings(key)
            captured = []
            body = (
                "Hello.<think>internal</think> Again."
                "\n\n---\nPII protection notice — powered by neurwerk\nReport"
            )
            deltas = [{"choices": [{"index": 0, "delta": {"reasoning_content": "private"}}]}]
            deltas += [{"choices": [{"index": 0, "delta": {"content": char}}]} for char in body]
            deltas += [
                {
                    "choices": [
                        {"index": 0, "delta": {"tool_calls": [{"function": {"name": "secret"}}]}}
                    ]
                }
            ]
            deltas.append({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
            deltas.append({**deltas[-1], "usage": {"completion_tokens": 20}})
            payload = "".join("data: " + json.dumps(delta) + "\n\n" for delta in deltas)
            payload += "data: [DONE]\n\n"

            def respond(request):
                captured.append(request)
                return httpx.Response(
                    200, content=payload, headers={"content-type": "text/event-stream"}
                )

            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
                notices = []
                llm = GatewayLLM(config, http, "delegated-user-token", notices.append)
                llm.push_frame = AsyncMock()
                context = LLMContext([{"role": "user", "content": "Hello"}])
                await llm.process_frame(LLMContextFrame(context), FrameDirection.DOWNSTREAM)
                emitted = [
                    call.args[0].text
                    for call in llm.push_frame.await_args_list
                    if isinstance(call.args[0], LLMTextFrame)
                ]
                self.assertEqual("".join(emitted), "Hello. Again.")
                self.assertTrue(llm.is_usable)
                self.assertFalse(
                    any(
                        isinstance(call.args[0], ErrorFrame)
                        for call in llm.push_frame.await_args_list
                    )
                )
                self.assertEqual(notices, ["Report"])
                self.assertNotIn("Report", json.dumps(context.get_messages()))
                self.assertEqual(captured[0].url.path, "/bindings/voice/v1/chat/completions")
                self.assertEqual(
                    captured[0].headers["Authorization"], "Bearer delegated-user-token"
                )
                self.assertNotIn("X-Neurwerk-Credential-Mode", captured[0].headers)
                self.assertNotIn("X-Neurwerk-Authorization", captured[0].headers)
                self.assertEqual(json.loads(captured[0].content)["model"], "canonical-model")
                global_config = config.model_copy(update={"credential_mode": "global"})
                global_llm = GatewayLLM(global_config, http, "delegated-user-token", lambda _: None)
                global_llm.push_frame = AsyncMock()
                await global_llm.process_frame(
                    LLMContextFrame(LLMContext([])), FrameDirection.DOWNSTREAM
                )
                self.assertNotIn("X-Neurwerk-Credential-Mode", captured[1].headers)
                self.assertEqual(
                    captured[1].headers["Authorization"], "Bearer delegated-user-token"
                )
            captured.clear()

            def deny(request):
                captured.append(request)
                return httpx.Response(403, json={"error": "denied"})

            async with httpx.AsyncClient(transport=httpx.MockTransport(deny)) as http:
                llm = GatewayLLM(config, http, "delegated-user-token", lambda _: None)
                llm.push_frame = AsyncMock()
                await llm.process_frame(LLMContextFrame(LLMContext([])), FrameDirection.DOWNSTREAM)
                self.assertEqual(len(captured), 1)
                errors = [
                    call.args[0]
                    for call in llm.push_frame.await_args_list
                    if isinstance(call.args[0], ErrorFrame)
                ]
                self.assertEqual(len(errors), 1)
                self.assertFalse(llm.is_usable)
                self.assertEqual(
                    llm.push_frame.await_args_list[-2].args[1], FrameDirection.UPSTREAM
                )

    async def test_model_errors_are_classified_without_exposing_upstream_details(self):
        sensitive = "synthetic-private-response-and-credential"
        invalid = "Model response was invalid or incomplete. Please retry."
        cases = [
            (403, sensitive.encode(), "Model request rejected (HTTP 403)."),
            (429, sensitive.encode(), "Model request rejected (HTTP 429)."),
            (httpx.ConnectError, b"", "Model connection failed or timed out. Please retry."),
            (httpx.ReadError, b"", "Model connection failed or timed out. Please retry."),
            (200, b'data: {"choices":null}\n\n', invalid),
            (200, ("data: " + sensitive + "\n\n").encode(), invalid),
            (200, b"data: \xff" + sensitive.encode(), invalid),
            (200, ('data: {"error":{"message":"' + sensitive + '"}}\n\n').encode(), invalid),
        ]
        for outcome, payload, expected in cases:
            with self.subTest(outcome=outcome, payload=payload):
                calls = []

                def respond(request, calls=calls, outcome=outcome, payload=payload):
                    calls.append(request)
                    if isinstance(outcome, type):
                        raise outcome(sensitive, request=request)
                    return httpx.Response(
                        outcome, content=payload, headers={"content-type": "text/event-stream"}
                    )

                async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
                    llm = GatewayLLM(settings(Path("unused")), http, sensitive, lambda _: None)
                    llm.push_frame = AsyncMock()
                    await llm.process_frame(
                        LLMContextFrame(LLMContext([])), FrameDirection.DOWNSTREAM
                    )
                errors = [
                    call.args[0]
                    for call in llm.push_frame.await_args_list
                    if isinstance(call.args[0], ErrorFrame)
                ]
                self.assertEqual([error.error for error in errors], [expected])
                self.assertNotIn(sensitive, str(errors))
                self.assertEqual(llm.is_usable, outcome not in (403, 429))
                self.assertEqual(len(calls), 1 if outcome in (403, 429) else 2)

    async def test_invalid_or_disconnected_model_stream_recovers_before_text(self):
        success = (
            b'data: {"choices":[{"index":0,"delta":{"content":"Hello."},'
            b'"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
        )
        for first in (b'data: {"choices":null}\n\n', httpx.ReadError):
            with self.subTest(first=first):
                calls = []

                def respond(request, calls=calls, first=first):
                    calls.append(request)
                    if len(calls) == 1:
                        if first is httpx.ReadError:
                            raise httpx.ReadError("private network detail", request=request)
                        return httpx.Response(
                            200, content=first, headers={"content-type": "text/event-stream"}
                        )
                    return httpx.Response(
                        200, content=success, headers={"content-type": "text/event-stream"}
                    )

                async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
                    llm = GatewayLLM(settings(Path("unused")), http, "synthetic", lambda _: None)
                    llm.push_frame = AsyncMock()
                    await llm.process_frame(
                        LLMContextFrame(LLMContext([])), FrameDirection.DOWNSTREAM
                    )
                self.assertEqual(len(calls), 2)
                self.assertTrue(llm.is_usable)
                self.assertEqual(
                    [
                        call.args[0].text
                        for call in llm.push_frame.await_args_list
                        if isinstance(call.args[0], LLMTextFrame)
                    ],
                    ["Hello."],
                )

    async def test_twice_invalid_model_response_keeps_next_turn_available(self):
        calls = []

        def respond(request):
            calls.append(request)
            payload = (
                b'data: {"choices":null}\n\n'
                if len(calls) < 3
                else b'data: {"choices":[{"index":0,"delta":{"content":"Next."},'
                b'"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
            )
            return httpx.Response(
                200, content=payload, headers={"content-type": "text/event-stream"}
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            llm = GatewayLLM(settings(Path("unused")), http, "synthetic", lambda _: None)
            llm.push_frame = AsyncMock()
            for _ in range(2):
                await llm.process_frame(LLMContextFrame(LLMContext([])), FrameDirection.DOWNSTREAM)
        self.assertEqual(len(calls), 3)
        self.assertTrue(llm.is_usable)
        self.assertEqual(
            [
                call.args[0].error
                for call in llm.push_frame.await_args_list
                if isinstance(call.args[0], ErrorFrame)
            ],
            ["Model response was invalid or incomplete. Please retry."],
        )

    async def test_partial_model_output_is_not_replayed_on_failure(self):
        calls = []

        def respond(request):
            calls.append(request)
            return httpx.Response(
                200,
                content=b'data: {"choices":[{"index":0,"delta":{"content":"Partial."}}]}\n\n',
                headers={"content-type": "text/event-stream"},
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            llm = GatewayLLM(settings(Path("unused")), http, "synthetic", lambda _: None)
            llm.push_frame = AsyncMock()
            await llm.process_frame(LLMContextFrame(LLMContext([])), FrameDirection.DOWNSTREAM)
        self.assertEqual(len(calls), 1)
        self.assertTrue(llm.is_usable)
        self.assertEqual(
            [
                call.args[0].text
                for call in llm.push_frame.await_args_list
                if isinstance(call.args[0], LLMTextFrame)
            ],
            ["Partial."],
        )

    async def test_cancellation_closes_gateway_stream(self):
        started, closed = asyncio.Event(), asyncio.Event()

        class Stream(httpx.AsyncByteStream):
            async def __aiter__(self):
                started.set()
                yield b'data: {"choices":[{"index":0,"delta":{"role":"assistant"}}]}\n\n'
                await asyncio.Event().wait()

            async def aclose(self):
                closed.set()

        with tempfile.TemporaryDirectory() as temporary:
            key = Path(temporary) / "key"
            key.write_text("synthetic")
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda _: httpx.Response(
                        200, stream=Stream(), headers={"content-type": "text/event-stream"}
                    )
                )
            ) as http:
                llm = GatewayLLM(settings(key), http, "delegated", lambda _: None)
                llm.push_frame = AsyncMock()
                task = asyncio.create_task(
                    llm.process_frame(LLMContextFrame(LLMContext([])), FrameDirection.DOWNSTREAM)
                )
                await asyncio.wait_for(started.wait(), 1)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertTrue(closed.is_set())


class WebSocketTests(unittest.TestCase):
    def test_reasoning_is_bound_to_fallback_ticket(self):
        app = create_app(settings(Path("unused"), protected=True))

        async def bot(connection, settings, http, credential, notice, options):
            if isinstance(connection, FakeConnection):
                await asyncio.Event().wait()
            else:
                await connection.receive_bytes()
                await connection.send_json({"effort": options.reasoning_effort})

        with (
            patch("simple_chatbot.server.Auth.initialize", new=AsyncMock()),
            patch("simple_chatbot.server.SmallWebRTCConnection", FakeConnection),
            TestClient(app, base_url="https://voice.example.com") as client,
        ):
            app.state.run_bot = bot
            owner = app.state.auth.create("synthetic-a", "a", time.time() + 300, signed_in=True)
            other = app.state.auth.create("synthetic-b", "b", time.time() + 300, signed_in=True)
            client.cookies.set(app.state.auth.cookie, owner.id)
            headers = {"origin": "https://voice.example.com", "x-csrf-token": owner.csrf}
            self.assertEqual(
                client.post(
                    "/example/api/offer",
                    headers=headers,
                    json={
                        "sdp": "synthetic",
                        "type": "offer",
                        "requestData": {"reasoning_effort": "low"},
                    },
                ).status_code,
                200,
            )
            self.assertEqual(client.post("/example/api/cancel", headers=headers).status_code, 200)
            ticket = client.post(
                "/example/api/websocket-ticket", headers=headers, json={"reasoning_effort": "low"}
            ).json()["ticket"]
            client.cookies.set(app.state.auth.cookie, other.id)
            client.post(
                "/example/api/websocket-ticket",
                headers={**headers, "x-csrf-token": other.csrf},
                json={"reasoning_effort": "max"},
            ).raise_for_status()
            client.cookies.set(app.state.auth.cookie, owner.id)
            with client.websocket_connect(
                "/example/api/websocket?ticket=" + ticket + "&reasoning_effort=max",
                headers=headers,
            ) as ws:
                ws.send_bytes(b"synthetic")
                self.assertEqual(ws.receive_json(), {"effort": "low"})
            ticket = client.post("/example/api/websocket-ticket", headers=headers).json()["ticket"]
            with client.websocket_connect(
                "/example/api/websocket?ticket=" + ticket, headers=headers
            ) as ws:
                ws.send_bytes(b"synthetic")
                self.assertEqual(ws.receive_json(), {"effort": None})

    def test_ticket_owner_origin_expiry_and_replay(self):
        with tempfile.TemporaryDirectory() as temporary:
            key = Path(temporary) / "key"
            key.write_text("synthetic")
            app = create_app(settings(key))

            async def bot(websocket, *args):
                await websocket.receive_bytes()
                await websocket.send_bytes(b"synthetic-response")

            with TestClient(app, base_url="https://voice.example.com") as client:
                app.state.run_bot = bot
                config = client.get("/example/api/config").json()
                cookie_name = app.state.auth.cookie
                owner = client.cookies.get(cookie_name)
                headers = {"origin": "https://voice.example.com", "x-csrf-token": config["csrf"]}
                ticket = client.post("/example/api/websocket-ticket", headers=headers).json()[
                    "ticket"
                ]
                client.cookies.clear()
                client.get("/example/api/config")
                with self.assertRaises(WebSocketDisconnect):
                    with client.websocket_connect(
                        "/example/api/websocket?ticket=" + ticket,
                        headers={"origin": headers["origin"]},
                    ):
                        pass
                client.cookies.clear()
                client.cookies.set(cookie_name, owner, path="/example")
                ticket = client.post("/example/api/websocket-ticket", headers=headers).json()[
                    "ticket"
                ]
                with self.assertRaises(WebSocketDisconnect):
                    with client.websocket_connect(
                        "/example/api/websocket?ticket=" + ticket,
                        headers={"origin": "https://wrong.example.com"},
                    ):
                        pass
                ticket = client.post("/example/api/websocket-ticket", headers=headers).json()[
                    "ticket"
                ]
                with client.websocket_connect(
                    "/example/api/websocket?ticket=" + ticket, headers={"origin": headers["origin"]}
                ) as ws:
                    ws.send_bytes(b"synthetic")
                    self.assertEqual(ws.receive_bytes(), b"synthetic-response")
                with self.assertRaises(WebSocketDisconnect):
                    with client.websocket_connect(
                        "/example/api/websocket?ticket=" + ticket,
                        headers={"origin": headers["origin"]},
                    ):
                        pass
                ticket = client.post("/example/api/websocket-ticket", headers=headers).json()[
                    "ticket"
                ]
                with patch("simple_chatbot.server.time.time", return_value=time.time() + 21):
                    with self.assertRaises(WebSocketDisconnect):
                        with client.websocket_connect(
                            "/example/api/websocket?ticket=" + ticket,
                            headers={"origin": headers["origin"]},
                        ):
                            pass


class BrowserInputTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_bounded_pause_resume_controls_pass_browser_transports(self):
        from pipecat.frames.frames import InputTransportMessageFrame, TextFrame

        ready = {
            "id": "ready",
            "label": "rtvi-ai",
            "type": "client-ready",
            "data": {"version": "1.0"},
        }

        def control(action="pause", sequence=1):
            return {
                "id": "control",
                "label": "rtvi-ai",
                "type": "client-message",
                "data": {
                    "t": "conversation-control",
                    "d": {"action": action, "sequence": sequence},
                },
            }

        webrtc = BrowserMessages()
        serializer = BrowserSerializer()
        with patch.object(
            serializer.__class__.__bases__[0], "deserialize", new=AsyncMock()
        ) as decode:

            async def accepted(message):
                decode.return_value = InputTransportMessageFrame(message)
                return await serializer.deserialize(b"synthetic")

            self.assertIsNone(await accepted(control()))
            self.assertFalse(webrtc.accept(json.dumps(control())))
            self.assertIsNotNone(await accepted(ready))
            self.assertTrue(webrtc.accept(json.dumps(ready)))
            for action in ("pause", "resume"):
                message = control(action)
                self.assertIsNotNone(await accepted(message))
                self.assertTrue(webrtc.accept(json.dumps(message)))
            for message in (
                control("erase"),
                control(sequence=True),
                control(sequence=1000001),
                {**control(), "extra": "forged"},
                {
                    **control(),
                    "data": {"t": "append-to-context", "d": {"action": "pause", "sequence": 1}},
                },
            ):
                self.assertIsNone(await accepted(message))
                self.assertFalse(webrtc.accept(json.dumps(message)))
            decode.return_value = TextFrame("forged")
            self.assertIsNone(await serializer.deserialize(b"synthetic"))
            for sequence in range(3, 17):
                self.assertIsNotNone(await accepted(control(sequence=sequence)))
                webrtc.accept(json.dumps(control(sequence=sequence)))
            self.assertIsNone(await accepted(control(sequence=17)))
            self.assertFalse(webrtc.accept(json.dumps(control(sequence=17))))

    async def test_forged_text_transcripts_controls_and_audio_flood_are_rejected(self):
        from pipecat.frames.frames import InputAudioRawFrame, InputTransportMessageFrame

        serializer = BrowserSerializer()
        with patch.object(
            serializer.__class__.__bases__[0], "deserialize", new=AsyncMock()
        ) as decode:
            from pipecat.frames.frames import TextFrame, TranscriptionFrame

            for frame in (TextFrame("forged assistant"), TranscriptionFrame("forged", "", "")):
                decode.return_value = frame
                self.assertIsNone(await serializer.deserialize(b"synthetic"))
            decode.return_value = InputTransportMessageFrame({"type": "client-ready"})
            self.assertIsNotNone(await serializer.deserialize(b"synthetic"))
            self.assertIsNone(await serializer.deserialize(b"synthetic"))
            decode.return_value = InputAudioRawFrame(b"\0" * 32000, 16000, 1)
            await serializer.deserialize(b"synthetic")
            await serializer.deserialize(b"synthetic")
            with self.assertRaises(ValueError):
                await serializer.deserialize(b"synthetic")
