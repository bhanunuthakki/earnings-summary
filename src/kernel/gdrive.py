"""Minimal Google OAuth2 and Drive v3 REST client over the standard library and ``cryptography``.

Replaces ``google-api-python-client``, ``google-auth`` and ``google-auth-oauthlib`` for the
six Drive v3 operations and three credential shapes (saved OAuth token, desktop PKCE consent,
and service-account RS256 JWT) used by ``dcf_sheets`` and ``offsite``.

Credentials, tokens, authorization codes and provider error bodies are never printed, logged
or placed in exception messages; failures carry only an HTTP status or exception class name.
"""

from __future__ import annotations

import base64
import datetime as dt
import gzip
import hashlib
import http.client
import json
import operator
import os
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from collections.abc import Callable, Mapping, Sequence
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import IO, Any, BinaryIO, Protocol, cast, overload

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URI = "https://oauth2.googleapis.com/token"
DRIVE_API = "https://www.googleapis.com/drive/v3"
DRIVE_UPLOAD_API = "https://www.googleapis.com/upload/drive/v3"
SCOPES = ["https://www.googleapis.com/auth/drive.file"]
CHUNK_SIZE = 4 * 1024 * 1024  # 4 MiB (multiple of 256 KiB per Drive resumable spec)
_JWT_GRANT = "urn:ietf:params:oauth:grant-type:jwt-bearer"
_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
send = operator.methodcaller("execute")


def secret(name: str, env: str) -> Path:
    """A credential file's path (legacy resolution order); the file is never read here."""
    if os.environ.get(env, "").strip():
        return Path(os.environ[env].strip()).expanduser()
    root = os.environ.get("EARNINGS_SUMMARY_SECRETS_DIR", "").strip()
    appdata = os.environ.get("APPDATA", "").strip()
    base = (
        Path(root).expanduser()
        if root
        else (Path(appdata) / "earnings-summary" / "secrets")
        if appdata
        else Path.home() / ".config/earnings-summary/secrets"
    )
    return base / name


def drive() -> Client:
    """A Drive v3 client from the service-account key or saved OAuth token."""
    path = secret("gsheets_credentials.json", "DCF_GSHEETS_CREDENTIALS")
    if not path.is_file():
        raise DriveError(f"no Google credentials at {path} (then run kernel auth-drive)")
    try:
        kind = json.loads(path.read_text("utf-8")).get("type")
    except (OSError, ValueError, AttributeError) as error:
        raise DriveError(f"unreadable credential file {path}") from error
    try:
        creds: TokenSource
        if kind == "service_account":
            creds = ServiceAccountCredentials.from_service_account_file(path, SCOPES)
        else:
            token = (
                path
                if kind == "authorized_user"
                else secret("gsheets_token.json", "DCF_GSHEETS_TOKEN")
            )
            if not token.is_file():
                raise DriveError(f"no OAuth token at {token}; run kernel auth-drive once")
            user_creds = UserCredentials.from_authorized_user_file(token, SCOPES)
            if not user_creds.valid and user_creds.refresh_token:
                user_creds.refresh()
            creds = user_creds
    except DriveError:
        raise
    except Exception as error:
        raise DriveError(f"Google sign-in failed ({type(error).__name__})") from error
    return Client(creds)


def _consent(client_secrets: Path) -> Any:
    return consent_local_server(client_secrets, SCOPES)


def authorize(consent: Callable[[Path], Any] = _consent) -> Path:
    """First OAuth consent: browser sign-in with OAuth client file, saving the token mode 0600."""
    path = secret("gsheets_credentials.json", "DCF_GSHEETS_CREDENTIALS")
    if not path.is_file():
        raise DriveError(f"no Google OAuth client file at {path}")
    try:
        loaded: object = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError) as error:
        raise DriveError(f"unreadable credential file {path}") from error
    kind = cast(dict[str, Any], loaded).get("type") if isinstance(loaded, dict) else None
    if kind == "service_account":
        raise DriveError("the credential is a service account: no consent is needed")
    if kind == "authorized_user":
        raise DriveError(f"{path} already holds a saved token: no consent is needed")
    try:
        creds = consent(path)
    except Exception as error:
        raise DriveError(f"Google consent failed ({type(error).__name__})") from error
    token = secret("gsheets_token.json", "DCF_GSHEETS_TOKEN")
    token.parent.mkdir(parents=True, exist_ok=True)
    handle = os.open(token, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(handle, "w", encoding="utf-8") as out:
        out.write(str(creds.to_json()))
    token.chmod(0o600)
    return token


class DriveError(RuntimeError):
    """A Google OAuth2 or Drive v3 failure; text never contains secrets or payloads."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class MemoryUpload:
    """In-memory non-resumable media body (never holds a file handle open on Windows)."""

    def __init__(self, data: bytes, *, mimetype: str) -> None:
        self.data = data
        self.mimetype = mimetype
        self.resumable = False

    def getbytes(self, begin: int, length: int) -> bytes:
        return self.data[begin : begin + length]

    def size(self) -> int:
        return len(self.data)


class FileUpload:
    """Streaming resumable file upload body; callers close ``stream()`` in a ``finally``."""

    def __init__(self, path: Path, *, mimetype: str, chunksize: int = CHUNK_SIZE) -> None:
        self._size = path.stat().st_size
        self._handle: BinaryIO = path.open("rb")
        self.mimetype = mimetype
        self.chunksize = chunksize
        self.resumable = True

    def stream(self) -> BinaryIO:
        return self._handle

    def size(self) -> int:
        return self._size


class TokenSource(Protocol):
    def access_token(self, *, force_refresh: bool = False) -> str: ...


class _GuardedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only to the same scheme and host: urllib sends every header again, the
    bearer token too. Google's ``308 Resume Incomplete`` stays an HTTPError."""

    def http_error_308(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: http.client.HTTPMessage,
    ) -> IO[bytes]:
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: http.client.HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        if _origin(newurl) != _origin(req.full_url):
            fp.close()
            raise DriveError("refused a redirect to another host", status=code)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _origin(url: str) -> tuple[str, str]:
    parsed = urllib.parse.urlsplit(url)
    return parsed.scheme, parsed.netloc


def default_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_GuardedRedirectHandler())


def _allowed_endpoint(url: str) -> None:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme == "https" and parsed.hostname:
        return
    if parsed.scheme == "http" and parsed.hostname == "127.0.0.1":
        return
    raise DriveError("insecure endpoint")


def _read_body(response: Any) -> bytes:
    raw = cast(bytes, response.read())
    encoding = str(response.headers.get("Content-Encoding", "")).lower()
    return gzip.decompress(raw) if "gzip" in encoding and raw else raw


def _parse_json_object(raw: bytes, label: str) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        loaded: object = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as err:
        raise DriveError(f"{label} invalid JSON") from err
    if not isinstance(loaded, dict):
        raise DriveError(f"{label} unexpected payload")
    return cast(dict[str, Any], loaded)


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _parse_expiry(raw: object) -> dt.datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed.replace(tzinfo=dt.UTC) if parsed.tzinfo is None else parsed.astimezone(dt.UTC)


def _post_token(
    token_uri: str,
    form: Mapping[str, str],
    *,
    opener: urllib.request.OpenerDirector | None = None,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    _allowed_endpoint(token_uri)
    payload = urllib.parse.urlencode(form).encode("utf-8")
    req = urllib.request.Request(
        token_uri,
        data=payload,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
        method="POST",
    )
    active = opener or default_opener()
    try:
        with active.open(req, timeout=timeout_s) as response:
            raw = _read_body(response)
    except urllib.error.HTTPError as err:
        code = err.code
        err.close()
        raise DriveError(f"token HTTP {code}", status=code) from None
    except (urllib.error.URLError, OSError, TimeoutError) as err:
        raise DriveError(f"token {type(err).__name__}") from None
    parsed = _parse_json_object(raw, "token")
    token = parsed.get("access_token")
    if not isinstance(token, str) or not token:
        raise DriveError("token missing access_token")
    return parsed


def _expires_in(payload: Mapping[str, Any]) -> int:
    raw = payload.get("expires_in", 3600)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return 3600
    return max(60, int(raw))


class UserCredentials:
    """Authorized-user OAuth2 credentials compatible with ``google-auth`` token JSON."""

    def __init__(
        self,
        *,
        token: str | None,
        refresh_token: str | None,
        token_uri: str,
        client_id: str,
        client_secret: str,
        scopes: Sequence[str],
        expiry: dt.datetime | None = None,
        opener: urllib.request.OpenerDirector | None = None,
    ) -> None:
        self.token = token
        self.refresh_token = refresh_token
        self.token_uri = token_uri
        self.client_id = client_id
        self.client_secret = client_secret
        self.scopes = list(scopes)
        self.expiry = expiry
        self._opener = opener

    @classmethod
    def from_authorized_user_info(
        cls,
        info: Mapping[str, Any],
        scopes: Sequence[str],
        *,
        opener: urllib.request.OpenerDirector | None = None,
    ) -> UserCredentials:
        refresh_token = info.get("refresh_token")
        client_id = info.get("client_id")
        client_secret = info.get("client_secret")
        if not all(isinstance(v, str) and v for v in (refresh_token, client_id, client_secret)):
            raise ValueError("missing OAuth token fields")
        raw_token = info.get("token") or info.get("access_token")
        token = raw_token if isinstance(raw_token, str) and raw_token else None
        raw_uri = info.get("token_uri")
        token_uri = raw_uri if isinstance(raw_uri, str) and raw_uri else TOKEN_URI
        return cls(
            token=token,
            refresh_token=str(refresh_token),
            token_uri=token_uri,
            client_id=str(client_id),
            client_secret=str(client_secret),
            scopes=scopes,
            expiry=_parse_expiry(info.get("expiry")),
            opener=opener,
        )

    @classmethod
    def from_authorized_user_file(
        cls,
        path: Path,
        scopes: Sequence[str],
        *,
        opener: urllib.request.OpenerDirector | None = None,
    ) -> UserCredentials:
        loaded: object = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError("authorized user file must be a JSON object")
        return cls.from_authorized_user_info(cast(dict[str, Any], loaded), scopes, opener=opener)

    @property
    def valid(self) -> bool:
        return (
            bool(self.token)
            and self.expiry is not None
            and self.expiry > dt.datetime.now(dt.UTC) + dt.timedelta(seconds=60)
        )

    def refresh(self) -> None:
        if not self.refresh_token:
            raise DriveError("missing refresh_token")
        resp = _post_token(
            self.token_uri,
            {
                "grant_type": "refresh_token",
                "refresh_token": self.refresh_token,
                "client_id": self.client_id,
                "client_secret": self.client_secret,
            },
            opener=self._opener,
        )
        self.token = str(resp["access_token"])
        self.expiry = dt.datetime.now(dt.UTC) + dt.timedelta(seconds=_expires_in(resp))
        rotated = resp.get("refresh_token")
        if isinstance(rotated, str) and rotated:
            self.refresh_token = rotated

    def access_token(self, *, force_refresh: bool = False) -> str:
        if force_refresh or not self.valid:
            self.refresh()
        if not self.token:
            raise DriveError("missing access_token")
        return self.token

    def to_json(self) -> str:
        payload: dict[str, Any] = {
            "token": self.token,
            "refresh_token": self.refresh_token,
            "token_uri": self.token_uri,
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "scopes": list(self.scopes),
        }
        if self.expiry is not None:
            payload["expiry"] = (
                self.expiry.astimezone(dt.UTC).replace(tzinfo=None).isoformat(timespec="seconds")
                + "Z"
            )
        return json.dumps({k: v for k, v in payload.items() if v is not None})


class ServiceAccountCredentials:
    """Google service-account RS256 JWT assertion credentials."""

    def __init__(
        self,
        *,
        client_email: str,
        private_key: rsa.RSAPrivateKey,
        token_uri: str,
        scopes: Sequence[str],
        private_key_id: str | None = None,
        opener: urllib.request.OpenerDirector | None = None,
    ) -> None:
        self.client_email = client_email
        self._key = private_key
        self.token_uri = token_uri
        self.scopes = list(scopes)
        self.private_key_id = private_key_id
        self._opener = opener
        self._token: str | None = None
        self._expiry: dt.datetime | None = None

    @classmethod
    def from_service_account_info(
        cls,
        info: Mapping[str, Any],
        scopes: Sequence[str],
        *,
        opener: urllib.request.OpenerDirector | None = None,
    ) -> ServiceAccountCredentials:
        email = info.get("client_email")
        pem = info.get("private_key")
        if not isinstance(email, str) or not email or not isinstance(pem, str) or not pem:
            raise ValueError("missing service account fields")
        loaded = serialization.load_pem_private_key(pem.encode("utf-8"), password=None)
        if not isinstance(loaded, rsa.RSAPrivateKey):
            raise ValueError("service account key is not RSA")
        raw_uri = info.get("token_uri")
        token_uri = raw_uri if isinstance(raw_uri, str) and raw_uri else TOKEN_URI
        raw_kid = info.get("private_key_id")
        kid = raw_kid if isinstance(raw_kid, str) and raw_kid else None
        return cls(
            client_email=email,
            private_key=loaded,
            token_uri=token_uri,
            scopes=scopes,
            private_key_id=kid,
            opener=opener,
        )

    @classmethod
    def from_service_account_file(
        cls,
        path: Path,
        scopes: Sequence[str],
        *,
        opener: urllib.request.OpenerDirector | None = None,
    ) -> ServiceAccountCredentials:
        loaded: object = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError("service account file must be a JSON object")
        return cls.from_service_account_info(cast(dict[str, Any], loaded), scopes, opener=opener)

    def _assertion(self, now: int) -> str:
        header: dict[str, str] = {"alg": "RS256", "typ": "JWT"}
        if self.private_key_id:
            header["kid"] = self.private_key_id
        claims: dict[str, object] = {
            "iss": self.client_email,
            "scope": " ".join(self.scopes),
            "aud": self.token_uri,
            "iat": now,
            "exp": now + 3600,
        }
        signing_input = (
            _b64url(json.dumps(header, separators=(",", ":")).encode("utf-8"))
            + "."
            + _b64url(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
        )
        signature = self._key.sign(
            signing_input.encode("ascii"), padding.PKCS1v15(), hashes.SHA256()
        )
        return f"{signing_input}.{_b64url(signature)}"

    def access_token(self, *, force_refresh: bool = False) -> str:
        now = dt.datetime.now(dt.UTC)
        if (
            not force_refresh
            and self._token
            and self._expiry is not None
            and self._expiry > now + dt.timedelta(seconds=60)
        ):
            return self._token
        resp = _post_token(
            self.token_uri,
            {"grant_type": _JWT_GRANT, "assertion": self._assertion(int(time.time()))},
            opener=self._opener,
        )
        self._token = str(resp["access_token"])
        self._expiry = dt.datetime.now(dt.UTC) + dt.timedelta(seconds=_expires_in(resp))
        return self._token


def consent_local_server(
    client_secrets: Path,
    scopes: Sequence[str],
    *,
    open_browser: Callable[[str], Any] = webbrowser.open,
    opener: urllib.request.OpenerDirector | None = None,
    timeout_s: float = 300.0,
) -> UserCredentials:
    """Run one-time desktop OAuth2 PKCE consent on a loopback port and return credentials."""
    loaded: object = json.loads(client_secrets.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError("OAuth client file must be a JSON object")
    root = cast(dict[str, Any], loaded)
    raw_cfg = root.get("installed") or root.get("web")
    if not isinstance(raw_cfg, dict):
        raise ValueError("OAuth client file missing installed/web config")
    cfg = cast(dict[str, Any], raw_cfg)
    client_id = cfg.get("client_id")
    client_secret = cfg.get("client_secret")
    if not isinstance(client_id, str) or not client_id:
        raise ValueError("OAuth client file missing client_id")
    if not isinstance(client_secret, str) or not client_secret:
        raise ValueError("OAuth client file missing client_secret")
    raw_auth = cfg.get("auth_uri")
    auth_uri = raw_auth if isinstance(raw_auth, str) and raw_auth else AUTH_URI
    raw_token = cfg.get("token_uri")
    token_uri = raw_token if isinstance(raw_token, str) and raw_token else TOKEN_URI
    _allowed_endpoint(auth_uri)
    _allowed_endpoint(token_uri)

    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    received: dict[str, str] = {}

    class _CallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            params = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            for key in ("code", "state", "error"):
                values = params.get(key)
                if values:
                    received[key] = values[0]
            body = b"Authentication complete. You may close this tab."
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return  # never log OAuth callback URLs containing the auth code

    server = HTTPServer(("127.0.0.1", 0), _CallbackHandler)
    server.timeout = timeout_s
    try:
        port = server.server_address[1]
        redirect_uri = f"http://127.0.0.1:{port}/"
        query = urllib.parse.urlencode(
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "scope": " ".join(scopes),
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "access_type": "offline",
                "prompt": "consent",
            }
        )
        open_browser(f"{auth_uri}?{query}")
        server.handle_request()
    finally:
        server.server_close()

    if "error" in received:
        raise DriveError("OAuth consent rejected")
    if not received.get("code") or not secrets.compare_digest(received.get("state", ""), state):
        raise DriveError("OAuth callback state or code mismatch")

    resp = _post_token(
        token_uri,
        {
            "grant_type": "authorization_code",
            "code": received["code"],
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
        },
        opener=opener,
    )
    refresh_token = resp.get("refresh_token")
    if not isinstance(refresh_token, str) or not refresh_token:
        raise DriveError("OAuth token response missing refresh_token")
    return UserCredentials(
        token=str(resp["access_token"]),
        refresh_token=refresh_token,
        token_uri=token_uri,
        client_id=client_id,
        client_secret=client_secret,
        scopes=scopes,
        expiry=dt.datetime.now(dt.UTC) + dt.timedelta(seconds=_expires_in(resp)),
        opener=opener,
    )


def _multipart_related(metadata: Mapping[str, Any], media: MemoryUpload) -> tuple[bytes, str]:
    meta_bytes = json.dumps(dict(metadata), separators=(",", ":")).encode("utf-8")
    boundary = secrets.token_hex(16)
    while boundary.encode("ascii") in media.data or boundary.encode("ascii") in meta_bytes:
        boundary = secrets.token_hex(16)
    b = boundary.encode("ascii")
    payload = b"".join(
        (
            b"--",
            b,
            b"\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n",
            meta_bytes,
            b"\r\n--",
            b,
            b"\r\nContent-Type: ",
            media.mimetype.encode("ascii"),
            b"\r\n\r\n",
            media.data,
            b"\r\n--",
            b,
            b"--\r\n",
        )
    )
    return payload, f'multipart/related; boundary="{boundary}"'


class _Request:
    def __init__(self, fn: Callable[[], Any]) -> None:
        self._fn = fn

    def execute(self) -> Any:
        return self._fn()


class _ResumableRequest:
    """Google Drive v3 resumable upload request (``next_chunk`` and ``execute``)."""

    def __init__(
        self,
        client: Client,
        *,
        body: Mapping[str, Any],
        media_body: FileUpload,
        fields: str,
    ) -> None:
        self._client = client
        self._body = dict(body)
        self._media = media_body
        self._fields = fields
        self._session_uri: str | None = None
        self._offset = 0
        self._done: dict[str, Any] | None = None

    def _initiate(self) -> str:
        params: dict[str, str] = {"uploadType": "resumable"}
        if self._fields:
            params["fields"] = self._fields
        url = f"{self._client.upload_url}/files?{urllib.parse.urlencode(params)}"
        meta = json.dumps(self._body, separators=(",", ":")).encode("utf-8")
        headers = {
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": self._media.mimetype,
            "X-Upload-Content-Length": str(self._media.size()),
            "Accept": "application/json",
        }
        status, resp_headers, _raw = self._client.send_raw(
            "POST", url, body=meta, headers=headers, accept_statuses=(200,)
        )
        location = resp_headers.get("location")
        if status != 200 or not location:
            raise DriveError(f"Drive resumable init HTTP {status}", status=status)
        session_uri = urllib.parse.urljoin(url, location)
        if _origin(session_uri) != _origin(url):  # each chunk carries the bearer token there
            raise DriveError("refused an upload address on another host", status=status)
        return session_uri

    def _query_offset(self, session_uri: str, total: int) -> dict[str, Any] | None:
        status, resp_headers, raw = self._client.send_raw(
            "PUT",
            session_uri,
            body=b"",
            headers={
                "Content-Length": "0",
                "Content-Range": f"bytes */{total}",
                "Accept": "application/json",
            },
            accept_statuses=(200, 201, 308),
        )
        if status in (200, 201):
            return _parse_json_object(raw, "Drive resumable")
        range_header = resp_headers.get("range")
        self._offset = _next_offset(range_header, 0)
        self._media.stream().seek(self._offset)
        return None

    def next_chunk(self, num_retries: int = 0) -> tuple[None, dict[str, Any] | None]:
        if self._done is not None:
            return None, self._done
        total = self._media.size()
        if self._session_uri is None:
            self._session_uri = self._initiate()
        stream = self._media.stream()
        attempt = 0
        while True:
            stream.seek(self._offset)
            chunk = stream.read(self._media.chunksize) if total > 0 else b""
            content_range = (
                f"bytes */{total}"
                if total == 0
                else f"bytes {self._offset}-{self._offset + len(chunk) - 1}/{total}"
            )
            try:
                status, resp_headers, raw = self._client.send_raw(
                    "PUT",
                    self._session_uri,
                    body=chunk,
                    headers={
                        "Content-Length": str(len(chunk)),
                        "Content-Range": content_range,
                        "Accept": "application/json",
                    },
                    accept_statuses=(200, 201, 308),
                )
            except DriveError as err:
                retryable = err.status is None or err.status in _RETRY_STATUSES
                if not retryable or attempt >= num_retries:
                    raise
                self._client.sleep(min(0.5 * (2**attempt), 8.0))
                attempt += 1
                finished = self._query_offset(self._session_uri, total)
                if finished is not None:
                    self._done = finished
                    return None, self._done
                continue
            if status in (200, 201):
                self._offset = total
                self._done = _parse_json_object(raw, "Drive resumable")
                return None, self._done
            self._offset = _next_offset(resp_headers.get("range"), self._offset + len(chunk))
            stream.seek(self._offset)
            return None, None

    def execute(self, num_retries: int = 0) -> dict[str, Any]:
        done: dict[str, Any] | None = None
        while done is None:
            _, done = self.next_chunk(num_retries=num_retries)
        return done


def _next_offset(range_header: str | None, fallback: int) -> int:
    if not range_header or "-" not in range_header:
        return fallback
    try:
        return int(range_header.rsplit("-", 1)[1].strip()) + 1
    except ValueError:
        return fallback


class _FilesResource:
    def __init__(self, client: Client) -> None:
        self._client = client

    def get(self, *, fileId: str, fields: str = "") -> _Request:  # noqa: N803
        quoted = urllib.parse.quote(fileId, safe="")
        query = f"?{urllib.parse.urlencode({'fields': fields})}" if fields else ""
        url = f"{self._client.base_url}/files/{quoted}{query}"
        return _Request(lambda: self._client.request_json("GET", url))

    def list(
        self,
        *,
        q: str = "",
        spaces: str = "drive",
        fields: str = "",
        pageSize: int = 1000,  # noqa: N803
        pageToken: str | None = None,  # noqa: N803
    ) -> _Request:
        params: dict[str, str] = {"spaces": spaces, "pageSize": str(pageSize)}
        if q:
            params["q"] = q
        if fields:
            params["fields"] = fields
        if pageToken:
            params["pageToken"] = pageToken
        url = f"{self._client.base_url}/files?{urllib.parse.urlencode(params)}"
        return _Request(lambda: self._client.request_json("GET", url))

    def export(self, *, fileId: str, mimeType: str) -> _Request:  # noqa: N803
        quoted = urllib.parse.quote(fileId, safe="")
        query = urllib.parse.urlencode({"mimeType": mimeType})
        url = f"{self._client.base_url}/files/{quoted}/export?{query}"
        return _Request(lambda: self._client.request_bytes("GET", url))

    @overload
    def create(
        self,
        *,
        body: Mapping[str, Any] | None = None,
        fields: str = "",
        media_body: FileUpload,
    ) -> _ResumableRequest: ...

    @overload
    def create(
        self,
        *,
        body: Mapping[str, Any] | None = None,
        fields: str = "",
        media_body: MemoryUpload | None = None,
    ) -> _Request: ...

    def create(
        self,
        *,
        body: Mapping[str, Any] | None = None,
        fields: str = "",
        media_body: Any = None,
    ) -> _Request | _ResumableRequest:
        meta = dict(body or {})
        if media_body is None:
            query = f"?{urllib.parse.urlencode({'fields': fields})}" if fields else ""
            url = f"{self._client.base_url}/files{query}"
            return _Request(lambda: self._client.request_json("POST", url, json_body=meta))
        if getattr(media_body, "resumable", False):
            return _ResumableRequest(
                self._client,
                body=meta,
                media_body=cast(FileUpload, media_body),
                fields=fields,
            )
        upload = cast(MemoryUpload, media_body)
        params: dict[str, str] = {"uploadType": "multipart"}
        if fields:
            params["fields"] = fields
        url = f"{self._client.upload_url}/files?{urllib.parse.urlencode(params)}"

        def _send() -> dict[str, Any]:
            payload, content_type = _multipart_related(meta, upload)
            return self._client.request_json(
                "POST", url, raw_body=payload, content_type=content_type
            )

        return _Request(_send)

    def update(
        self,
        *,
        fileId: str,  # noqa: N803
        body: Mapping[str, Any] | None = None,
        fields: str = "",
        media_body: Any = None,
    ) -> _Request:
        quoted = urllib.parse.quote(fileId, safe="")
        meta = dict(body or {})
        if media_body is None:
            query = f"?{urllib.parse.urlencode({'fields': fields})}" if fields else ""
            url = f"{self._client.base_url}/files/{quoted}{query}"
            return _Request(lambda: self._client.request_json("PATCH", url, json_body=meta))
        upload = cast(MemoryUpload, media_body)
        params: dict[str, str] = {"uploadType": "multipart"}
        if fields:
            params["fields"] = fields
        url = f"{self._client.upload_url}/files/{quoted}?{urllib.parse.urlencode(params)}"

        def _send() -> dict[str, Any]:
            payload, content_type = _multipart_related(meta, upload)
            return self._client.request_json(
                "PATCH", url, raw_body=payload, content_type=content_type
            )

        return _Request(_send)


class _PermissionsResource:
    def __init__(self, client: Client) -> None:
        self._client = client

    def create(
        self,
        *,
        fileId: str,  # noqa: N803
        body: Mapping[str, Any],
        sendNotificationEmail: bool = False,  # noqa: N803
        fields: str = "id",
    ) -> _Request:
        quoted = urllib.parse.quote(fileId, safe="")
        params = {
            "sendNotificationEmail": "true" if sendNotificationEmail else "false",
            "fields": fields,
        }
        url = f"{self._client.base_url}/files/{quoted}/permissions?{urllib.parse.urlencode(params)}"
        payload = dict(body)
        return _Request(lambda: self._client.request_json("POST", url, json_body=payload))


class Client:
    """Minimal Google Drive v3 client compatible with ``dcf_sheets`` and ``offsite``."""

    def __init__(
        self,
        creds: TokenSource,
        *,
        base_url: str = DRIVE_API,
        upload_url: str = DRIVE_UPLOAD_API,
        opener: urllib.request.OpenerDirector | None = None,
        sleep: Callable[[float], None] = time.sleep,
        timeout_s: float = 120.0,
    ) -> None:
        _allowed_endpoint(base_url)
        _allowed_endpoint(upload_url)
        self.creds = creds
        self.base_url = base_url.rstrip("/")
        self.upload_url = upload_url.rstrip("/")
        self._opener = opener or default_opener()
        self.sleep = sleep
        self._timeout_s = timeout_s

    def files(self) -> _FilesResource:
        return _FilesResource(self)

    def permissions(self) -> _PermissionsResource:
        return _PermissionsResource(self)

    def send_raw(
        self,
        method: str,
        url: str,
        *,
        body: bytes | None = None,
        headers: Mapping[str, str] | None = None,
        accept_statuses: tuple[int, ...] = (200, 201),
    ) -> tuple[int, Mapping[str, str], bytes]:
        _allowed_endpoint(url)
        for attempt in range(2):
            token = self.creds.access_token(force_refresh=attempt == 1)
            req_headers = {"Authorization": f"Bearer {token}", **(dict(headers) if headers else {})}
            req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
            try:
                with self._opener.open(req, timeout=self._timeout_s) as response:
                    status = int(response.status)
                    resp_headers = {str(k).lower(): str(v) for k, v in response.headers.items()}
                    raw = _read_body(response)
            except urllib.error.HTTPError as err:
                status = int(err.code)
                resp_headers = {str(k).lower(): str(v) for k, v in err.headers.items()}
                try:
                    raw = _read_body(err) if status in accept_statuses else b""
                finally:
                    err.close()
                if status == 401 and attempt == 0:
                    continue
                if status in accept_statuses:
                    return status, resp_headers, raw
                raise DriveError(f"Drive {method} HTTP {status}", status=status) from None
            except (urllib.error.URLError, OSError, TimeoutError) as err:
                raise DriveError(f"Drive {method} {type(err).__name__}") from None
            if status in accept_statuses:
                return status, resp_headers, raw
            raise DriveError(f"Drive {method} HTTP {status}", status=status)
        raise DriveError(f"Drive {method} HTTP 401", status=401)

    def request_json(
        self,
        method: str,
        url: str,
        *,
        json_body: Mapping[str, Any] | None = None,
        raw_body: bytes | None = None,
        content_type: str | None = None,
    ) -> dict[str, Any]:
        headers: dict[str, str] = {"Accept": "application/json"}
        body = raw_body
        if json_body is not None:
            body = json.dumps(dict(json_body), separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        elif content_type is not None:
            headers["Content-Type"] = content_type
        _status, _headers, raw = self.send_raw(method, url, body=body, headers=headers)
        return _parse_json_object(raw, f"Drive {method}")

    def request_bytes(self, method: str, url: str) -> bytes:
        _status, _headers, raw = self.send_raw(method, url)
        return raw
