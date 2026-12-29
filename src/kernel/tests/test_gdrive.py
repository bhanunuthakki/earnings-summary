"""Hermetic loopback tests for ``kernel.gdrive`` (OAuth2 + Drive v3 REST)."""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import http.client
import io
import json
import threading
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, cast

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from kernel import dcf_sheets, gdrive
from kernel.tests.conftest import serve_http


def _b64url_decode(segment: str) -> bytes:
    pad = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(segment + pad)


def _ephemeral_rsa_pem() -> tuple[rsa.RSAPrivateKey, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")
    return key, pem


_FAKE_SECRET = "dummy-client-value"  # pragma: allowlist secret


def test_user_credentials_refresh_round_trip_and_secret_free_errors(tmp_path: Path) -> None:
    received: list[dict[str, list[str]]] = []
    fail_next = [False]

    class TokenHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8")
            received.append(urllib.parse.parse_qs(raw))
            if fail_next[0]:
                body = b'{"error": "invalid_grant", "detail": "synthetic-secret-echo"}'
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            body = json.dumps({"access_token": "dummy-fresh-token", "expires_in": 3600}).encode(
                "utf-8"
            )
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    with serve_http(TokenHandler) as base:
        token_file = tmp_path / "gsheets_token.json"
        token_file.write_text(
            json.dumps(
                {
                    "token": "synthetic-expired-token",
                    "refresh_token": "synthetic-refresh-token",
                    "token_uri": f"{base}/token",
                    "client_id": "test-client-id",
                    "client_secret": _FAKE_SECRET,
                    "scopes": dcf_sheets.SCOPES,
                    "expiry": "2020-01-01T00:00:00Z",
                }
            ),
            encoding="utf-8",
        )
        creds = gdrive.UserCredentials.from_authorized_user_file(token_file, dcf_sheets.SCOPES)
        assert not creds.valid
        assert creds.access_token() == "dummy-fresh-token"
        assert creds.valid
        assert received[-1]["grant_type"] == ["refresh_token"]
        assert received[-1]["refresh_token"] == ["synthetic-refresh-token"]
        assert received[-1]["client_secret"] == [_FAKE_SECRET]

        serialized = cast(dict[str, Any], json.loads(creds.to_json()))
        assert serialized["token"] == "dummy-fresh-token"
        assert serialized["refresh_token"] == "synthetic-refresh-token"
        assert str(serialized["expiry"]).endswith("Z")

        reloaded = gdrive.UserCredentials.from_authorized_user_info(serialized, dcf_sheets.SCOPES)
        assert reloaded.valid and reloaded.access_token() == "dummy-fresh-token"

        fail_next[0] = True
        with pytest.raises(gdrive.DriveError) as exc_info:
            creds.access_token(force_refresh=True)
        assert exc_info.value.status == 400
        assert "synthetic-secret-echo" not in str(exc_info.value)
        assert _FAKE_SECRET not in str(exc_info.value)


def test_service_account_jwt_signature_and_dcf_sheets_drive_loading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rsa_key, pem = _ephemeral_rsa_pem()
    seen_assertions: list[str] = []

    class TokenHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            form = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8"))
            assert form["grant_type"] == ["urn:ietf:params:oauth:grant-type:jwt-bearer"]
            seen_assertions.append(form["assertion"][0])
            body = json.dumps({"access_token": "dummy-sa-token", "expires_in": 3600}).encode(
                "utf-8"
            )
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    with serve_http(TokenHandler) as base:
        sa_path = tmp_path / "sa.json"
        sa_path.write_text(
            json.dumps(
                {
                    "type": "service_account",
                    "client_email": "test-sa@example.iam.gserviceaccount.com",
                    "private_key": pem,
                    "private_key_id": "test-kid-1",
                    "token_uri": f"{base}/token",
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("DCF_GSHEETS_CREDENTIALS", str(sa_path))
        client = dcf_sheets.drive()
        assert isinstance(client, gdrive.Client)
        creds = cast(gdrive.ServiceAccountCredentials, client.creds)
        assert creds.access_token() == "dummy-sa-token"
        assert len(seen_assertions) == 1

        header_b64, claims_b64, sig_b64 = seen_assertions[0].split(".")
        header = json.loads(_b64url_decode(header_b64))
        claims = json.loads(_b64url_decode(claims_b64))
        assert header == {"alg": "RS256", "typ": "JWT", "kid": "test-kid-1"}
        assert claims["iss"] == "test-sa@example.iam.gserviceaccount.com"
        assert claims["scope"] == " ".join(dcf_sheets.SCOPES)
        assert claims["aud"] == f"{base}/token"
        assert claims["exp"] - claims["iat"] == 3600
        rsa_key.public_key().verify(
            _b64url_decode(sig_b64),
            f"{header_b64}.{claims_b64}".encode("ascii"),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )

        # Also verify authorized_user file loading through dcf_sheets.drive()
        future = (dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)).replace(tzinfo=None).isoformat(
            timespec="seconds"
        ) + "Z"
        user_path = tmp_path / "user.json"
        user_path.write_text(
            json.dumps(
                {
                    "type": "authorized_user",
                    "token": "synthetic-cached-token",
                    "refresh_token": "synthetic-refresh-token",
                    "token_uri": f"{base}/token",
                    "client_id": "test-client-id",
                    "client_secret": _FAKE_SECRET,
                    "expiry": future,
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("DCF_GSHEETS_CREDENTIALS", str(user_path))
        user_client = dcf_sheets.drive()
        assert isinstance(user_client, gdrive.Client)


def test_consent_local_server_pkce_and_state_verification(tmp_path: Path) -> None:
    token_calls: list[dict[str, list[str]]] = []

    class TokenHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            form = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8"))
            token_calls.append(form)
            body = json.dumps(
                {
                    "access_token": "dummy-consent-access",
                    "refresh_token": "synthetic-consent-refresh",
                    "expires_in": 3600,
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    with serve_http(TokenHandler) as base:
        secrets_path = tmp_path / "client.json"
        secrets_path.write_text(
            json.dumps(
                {
                    "installed": {
                        "client_id": "test-desktop-id",
                        "client_secret": _FAKE_SECRET,
                        "auth_uri": "https://accounts.google.com/o/oauth2/v2/auth",
                        "token_uri": f"{base}/token",
                    }
                }
            ),
            encoding="utf-8",
        )
        seen_query: dict[str, list[str]] = {}

        def fake_browser(auth_url: str) -> bool:
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(auth_url).query)
            seen_query.update(query)
            callback = (
                f"{query['redirect_uri'][0]}?code=synthetic-auth-code&state={query['state'][0]}"
            )
            threading.Thread(
                target=lambda: urllib.request.urlopen(callback, timeout=5).read(), daemon=True
            ).start()
            return True

        creds = gdrive.consent_local_server(
            secrets_path, dcf_sheets.SCOPES, open_browser=fake_browser, timeout_s=5.0
        )
        assert creds.token == "dummy-consent-access"
        assert creds.refresh_token == "synthetic-consent-refresh"
        assert seen_query["code_challenge_method"] == ["S256"]
        assert seen_query["access_type"] == ["offline"]
        assert seen_query["prompt"] == ["consent"]
        verifier = token_calls[-1]["code_verifier"][0]
        expected_challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
            .rstrip(b"=")
            .decode("ascii")
        )
        assert expected_challenge == seen_query["code_challenge"][0]

        # State mismatch must be rejected before any token exchange
        def bad_state_browser(auth_url: str) -> bool:
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(auth_url).query)
            callback = f"{query['redirect_uri'][0]}?code=synthetic-auth-code&state=wrong-state"
            threading.Thread(
                target=lambda: urllib.request.urlopen(callback, timeout=5).read(), daemon=True
            ).start()
            return True

        with pytest.raises(gdrive.DriveError, match="state or code mismatch"):
            gdrive.consent_local_server(
                secrets_path, dcf_sheets.SCOPES, open_browser=bad_state_browser, timeout_s=5.0
            )


def test_drive_v3_rest_operations_multipart_export_401_and_resumable_retry(
    tmp_path: Path,
) -> None:
    calls: list[tuple[str, str]] = []
    refreshes = [0]
    resumable_buf = bytearray()
    resumable_total = [0]
    fail_chunk_once = [True]
    require_refresh_once = [True]

    class _StaticCreds:
        def access_token(self, *, force_refresh: bool = False) -> str:
            if force_refresh:
                refreshes[0] += 1
            return f"synthetic-bearer-{refreshes[0]}"

    def make_handler(port: int) -> type[BaseHTTPRequestHandler]:
        origin = f"http://127.0.0.1:{port}"

        class DriveHandler(BaseHTTPRequestHandler):
            def _send_json(
                self, code: int, obj: dict[str, Any], extra: dict[str, str] | None = None
            ) -> None:
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                for k, v in (extra or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(raw)

            def _check_auth(self) -> bool:
                auth = self.headers.get("Authorization", "")
                if require_refresh_once[0] and auth == "Bearer synthetic-bearer-0":
                    require_refresh_once[0] = False
                    self._send_json(401, {"error": "expired"})
                    return False
                assert auth == "Bearer synthetic-bearer-1", auth
                return True

            def do_GET(self) -> None:
                calls.append(("GET", self.path))
                if self.path == "/download-xlsx":
                    data = b"PK-exported-sheet"
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if not self._check_auth():
                    return
                parsed = urllib.parse.urlsplit(self.path)
                params = urllib.parse.parse_qs(parsed.query)
                if parsed.path == "/drive/v3/files/f1":
                    self._send_json(200, {"modifiedTime": "2026-11-01T00:05:00.000Z"})
                elif parsed.path == "/drive/v3/files":
                    if "pageToken" not in params:
                        self._send_json(200, {"files": [{"id": "a"}], "nextPageToken": "p2"})
                    else:
                        assert params["pageToken"] == ["p2"]
                        self._send_json(200, {"files": [{"id": "b"}]})
                elif parsed.path == "/drive/v3/files/f1/export":
                    self.send_response(302)
                    self.send_header("Location", f"{origin}/download-xlsx")
                    self.end_headers()

            def do_POST(self) -> None:
                calls.append(("POST", self.path))
                if not self._check_auth():
                    return
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                parsed = urllib.parse.urlsplit(self.path)
                params = urllib.parse.parse_qs(parsed.query)
                if parsed.path == "/drive/v3/files":
                    meta = json.loads(body)
                    self._send_json(200, {"id": "folder-1", "name": meta["name"]})
                elif parsed.path == "/drive/v3/files/f1/permissions":
                    assert params["sendNotificationEmail"] == ["false"]
                    self._send_json(200, {"id": "perm-1"})
                elif parsed.path == "/upload/drive/v3/files" and params.get("uploadType") == [
                    "multipart"
                ]:
                    assert "multipart/related" in self.headers.get("Content-Type", "")
                    assert b"PK-sheet-v1" in body
                    self._send_json(200, {"id": "f1", "modifiedTime": "2026-11-01T00:01:00.000Z"})
                elif parsed.path == "/upload/drive/v3/files" and params.get("uploadType") == [
                    "resumable"
                ]:
                    resumable_total[0] = int(self.headers["X-Upload-Content-Length"])
                    resumable_buf.clear()
                    self.send_response(200)
                    self.send_header("Location", f"{origin}/resumable/session-1")
                    self.send_header("Content-Length", "0")
                    self.end_headers()

            def do_PATCH(self) -> None:
                calls.append(("PATCH", self.path))
                if not self._check_auth():
                    return
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                parsed = urllib.parse.urlsplit(self.path)
                if parsed.path == "/drive/v3/files/f1":
                    assert json.loads(body) == {"trashed": True}
                    self._send_json(200, {"id": "f1", "trashed": True})
                elif parsed.path == "/upload/drive/v3/files/f1":
                    assert b"PK-sheet-v2" in body
                    self._send_json(200, {"id": "f1", "modifiedTime": "2026-11-01T00:02:00.000Z"})

            def do_PUT(self) -> None:
                calls.append(("PUT", self.path))
                if not self._check_auth():
                    return
                length = int(self.headers.get("Content-Length", "0"))
                chunk = self.rfile.read(length)
                content_range = self.headers["Content-Range"]
                if content_range.startswith("bytes */"):
                    self.send_response(308)
                    if resumable_buf:
                        self.send_header("Range", f"bytes=0-{len(resumable_buf) - 1}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                span = content_range.removeprefix("bytes ").split("/", 1)[0]
                start = int(span.split("-", 1)[0])
                if start > 0 and fail_chunk_once[0]:
                    fail_chunk_once[0] = False
                    self._send_json(503, {"error": "transient"})
                    return
                assert start == len(resumable_buf)
                resumable_buf.extend(chunk)
                if len(resumable_buf) < resumable_total[0]:
                    self.send_response(308)
                    self.send_header("Range", f"bytes=0-{len(resumable_buf) - 1}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self._send_json(
                    200,
                    {
                        "id": "blob-1",
                        "size": str(len(resumable_buf)),
                        "md5Checksum": hashlib.md5(resumable_buf).hexdigest(),
                    },
                )

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        return DriveHandler

    sleeps: list[float] = []
    with serve_http(make_handler) as base:
        client = gdrive.Client(
            _StaticCreds(),
            base_url=f"{base}/drive/v3",
            upload_url=f"{base}/upload/drive/v3",
            sleep=sleeps.append,
        )
        # First call hits 401 -> refreshes once -> succeeds
        meta = client.files().get(fileId="f1", fields="modifiedTime").execute()
        assert meta == {"modifiedTime": "2026-11-01T00:05:00.000Z"}
        assert refreshes == [1]

        page1 = (
            client.files().list(q="'root' in parents", fields="nextPageToken,files(id)").execute()
        )
        page2 = (
            client.files()
            .list(
                q="'root' in parents",
                fields="nextPageToken,files(id)",
                pageToken=page1["nextPageToken"],
            )
            .execute()
        )
        assert page1["files"] == [{"id": "a"}] and page2["files"] == [{"id": "b"}]

        folder = client.files().create(body={"name": "backups"}, fields="id").execute()
        assert folder["id"] == "folder-1"

        created = (
            client.files()
            .create(
                body={"name": "ACME DCF"},
                media_body=gdrive.MemoryUpload(b"PK-sheet-v1", mimetype=dcf_sheets.XLSX),
                fields="id,modifiedTime",
            )
            .execute()
        )
        assert created["id"] == "f1"

        updated = (
            client.files()
            .update(
                fileId="f1",
                media_body=gdrive.MemoryUpload(b"PK-sheet-v2", mimetype=dcf_sheets.XLSX),
                fields="id,modifiedTime",
            )
            .execute()
        )
        assert updated["modifiedTime"] == "2026-11-01T00:02:00.000Z"

        perm = (
            client.permissions()
            .create(
                fileId="f1",
                body={"type": "user", "role": "writer", "emailAddress": "owner@example.com"},
                sendNotificationEmail=False,
                fields="id",
            )
            .execute()
        )
        assert perm == {"id": "perm-1"}

        exported = client.files().export(fileId="f1", mimeType=dcf_sheets.XLSX).execute()
        assert exported == b"PK-exported-sheet"

        trashed = client.files().update(fileId="f1", body={"trashed": True}).execute()
        assert trashed["trashed"] is True

        # Multi-chunk resumable upload with 308 Range + 503 retry recovery
        blob = tmp_path / "big.gz.enc"
        payload = (b"0123456789abcdef" * (32 * 1024)) + b"tail"  # 512 KiB + 4 bytes
        blob.write_bytes(payload)
        upload = gdrive.FileUpload(blob, mimetype="application/octet-stream", chunksize=256 * 1024)
        req = client.files().create(
            body={"name": blob.name, "parents": ["folder-1"]},
            media_body=upload,
            fields="id,size,md5Checksum",
        )
        done = None
        chunks = 0
        try:
            while done is None:
                _, done = req.next_chunk(num_retries=3)
                chunks += 1
        finally:
            upload.stream().close()
        assert upload.stream().closed
        assert chunks == 3
        assert sleeps == [0.5]
        assert bytes(resumable_buf) == payload
        assert done["size"] == str(len(payload))
        assert done["md5Checksum"] == hashlib.md5(payload).hexdigest()


def test_the_bearer_token_never_follows_a_redirect_to_another_host(tmp_path: Path) -> None:
    class _StaticCreds:
        def access_token(self, *, force_refresh: bool = False) -> str:
            return "synthetic-bearer"

    seen: list[tuple[str, str | None]] = []
    elsewhere: list[str] = []

    class Other(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            elsewhere.append(self.path)
            self.send_response(200)
            self.end_headers()

        def do_PUT(self) -> None:
            self.do_GET()

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    with serve_http(Other) as other:

        class Drive(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                seen.append((self.path, self.headers.get("Authorization")))
                name = self.path.split("?")[0].rsplit("/", 1)[1]
                target = {"away": f"{other}/files/x", "near": "/files/here"}.get(name)
                self.send_response(302 if target else 200)
                if target:
                    self.send_header("Location", target)
                body = b"" if target else b'{"id": "here"}'
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                self.send_response(200)
                self.send_header("Location", f"{other}/upload/session")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        with serve_http(Drive) as base:
            client = gdrive.Client(_StaticCreds(), base_url=base, upload_url=base)
            with pytest.raises(gdrive.DriveError, match="another host") as refused:
                client.files().get(fileId="away").execute()
            assert refused.value.status == 302 and "bearer" not in str(refused.value)
            assert client.files().get(fileId="near").execute() == {"id": "here"}
            assert seen[-1] == ("/files/here", "Bearer synthetic-bearer")
            blob = tmp_path / "b.enc"
            blob.write_bytes(b"data")
            upload = gdrive.FileUpload(blob, mimetype="application/octet-stream")
            try:  # the session address of a resumable upload is the server's word too
                with pytest.raises(gdrive.DriveError, match="another host"):
                    client.files().create(body={}, media_body=upload).execute()
            finally:
                upload.stream().close()
    assert elsewhere == []


def test_a_drive_redirect_keeps_scheme_host_and_port() -> None:
    opener: Any = gdrive.default_opener()
    (guard,) = [h for h in opener.handlers if isinstance(h, urllib.request.HTTPRedirectHandler)]
    asked = urllib.request.Request(
        f"{gdrive.DRIVE_API}/files/x", headers={"Authorization": "Bearer synthetic"}
    )

    def follow(url: str) -> urllib.request.Request | None:
        return guard.redirect_request(asked, io.BytesIO(), 302, "", http.client.HTTPMessage(), url)

    for url in ("https://www.googleapis.com/other", "https://www.googleapis.com:443/other"):
        assert follow(url) is not None
    for url in (
        "http://www.googleapis.com/other",
        "https://www.googleapis.com:8443/other",
        "https://www.googleapis.com.evil.example/other",
        "https://evil.example/other",
    ):
        with pytest.raises(gdrive.DriveError, match="another host"):
            follow(url)


def test_a_malformed_drive_address_is_a_drive_error() -> None:
    opener: Any = gdrive.default_opener()
    (guard,) = [h for h in opener.handlers if isinstance(h, urllib.request.HTTPRedirectHandler)]
    asked = urllib.request.Request(f"{gdrive.DRIVE_API}/files/x")
    for url in (
        "https://www.googleapis.com:99999/x",
        "https://www.googleapis.com:port/x",
        "https://[::1/x",
    ):
        with pytest.raises(gdrive.DriveError, match="malformed address"):
            guard.redirect_request(asked, io.BytesIO(), 302, "", http.client.HTTPMessage(), url)
        with pytest.raises(gdrive.DriveError, match="malformed address"):
            gdrive._allowed_endpoint(url)  # pyright: ignore[reportPrivateUsage]
