"""The local API for n8n: which texts wait, and what became of them. Loopback only, Bearer token everywhere.

The guards match `agent-runner serve`: the `Host` must name the listen address (DNS rebinding), a request with
an `Origin` comes from a browser and is refused, the token is compared in constant time, unknown fields are
refused, and an error never repeats what the request said.
"""

from collections.abc import Mapping
from datetime import datetime, timezone
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import sys
from typing import Any
from urllib.parse import urlsplit

from . import __version__
from .service import Service
from .store import Item, UnknownItem, WrongState

MAX_BODY_BYTES = 16 * 1024
MAX_PENDING = 10
MAX_NOTES = 20
ITEM_ID = re.compile(r"^tg-[0-9]{1,20}-[0-9]{1,20}$")
RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
ERROR_CODE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.payload = {"error": code, "message": message}


def _bad(message: str) -> ApiError:
    return ApiError(400, "invalid_request", message)


class _Handler(BaseHTTPRequestHandler):
    server_version = "voice-inbox"
    sys_version = ""
    timeout = 30
    service: Service
    token: bytes
    expected_host: str

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def _dispatch(self, method: str) -> None:
        try:
            status, payload = 200, self._route(method)
        except ApiError as error:
            status, payload = error.status, error.payload
        except UnknownItem:
            status, payload = 404, {"error": "unknown_item", "message": "no such item"}
        except WrongState:
            status, payload = 409, {"error": "wrong_state", "message": "the item is in another state or run"}
        except Exception as error:
            print(f"voice-inbox: api: internal error: {type(error).__name__}", file=sys.stderr, flush=True)
            status, payload = 500, {"error": "internal_error", "message": "internal error; see the service log"}
        self._send(status, payload)

    def _route(self, method: str) -> dict[str, Any]:
        hosts = self.headers.get_all("Host") or []
        if len(hosts) != 1 or hosts[0].strip().lower() != self.expected_host:
            raise ApiError(421, "misdirected_request", "the Host header does not match the server address")
        if self.headers.get_all("Origin"):
            raise ApiError(403, "forbidden_origin", "browser requests are not accepted")
        values = self.headers.get_all("Authorization") or []
        scheme, _, given = (values[0] if len(values) == 1 else "").partition(" ")
        if scheme != "Bearer" or not hmac.compare_digest(given.strip().encode("utf-8", "replace"), self.token):
            raise ApiError(401, "unauthorized", "missing or wrong token")

        url = urlsplit(self.path)
        if url.query:
            raise _bad("this request takes no parameters")
        if url.path in ("/health", "/pending"):
            if method != "GET":
                raise ApiError(405, "method_not_allowed", "use GET")
            if url.path == "/health":
                return {"status": "ok", "version": __version__, **self.service.health()}
            items = self.service.store.pending(self.service.now(), MAX_PENDING)
            return {"items": [_public(item) for item in items]}

        parts = url.path.split("/")
        if len(parts) != 4 or parts[1] != "items" or parts[3] not in ("sent", "done", "failed"):
            raise ApiError(404, "not_found", "no such resource")
        if method != "POST":
            raise ApiError(405, "method_not_allowed", "use POST")
        item_id, step = parts[2], parts[3]
        if not ITEM_ID.match(item_id):
            raise UnknownItem
        body = self._body()
        run_id = body.pop("run_id", None)
        if not isinstance(run_id, str) or not RUN_ID.match(run_id):
            raise _bad("run_id must be the id of a run")
        if step == "sent":
            _no_more(body)
            self.service.store.sent(item_id, run_id)
            state = "sent"
        elif step == "done":
            status, notes = _result(body)
            self.service.done(item_id, run_id, status, notes)
            state = "done"
        else:
            code = body.pop("code", None)
            if not isinstance(code, str) or not ERROR_CODE.match(code):
                raise _bad("code must be an error code of the runner")
            _no_more(body)
            state = self.service.run_failed(item_id, run_id, code)
        return {"id": item_id, "state": state}

    def _body(self) -> dict[str, Any]:
        length = self.headers.get("Content-Length", "")
        if self.headers.get("Transfer-Encoding") or not length.isascii() or not length.isdigit():
            self.close_connection = True
            raise _bad("a JSON body with a Content-Length is required")
        if int(length) > MAX_BODY_BYTES:
            self.close_connection = True
            raise _bad(f"the body is larger than {MAX_BODY_BYTES // 1024} KiB")
        data = self.rfile.read(int(length))
        if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
            raise _bad("Content-Type must be application/json")
        try:
            body = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise _bad("the body is not valid UTF-8 JSON") from None
        if not isinstance(body, dict):
            raise _bad("the body must be a JSON object")
        return body

    def _send(self, status: int, payload: Mapping[str, Any]) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8", "replace")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def log_request(self, code: Any = "-", size: Any = "-") -> None:
        """Only refused requests: n8n asks every few minutes, and a line for each would hide the rest."""
        if str(code) != "200":
            self.log_message("%s %s", getattr(self, "command", "-"), code)

    def log_message(self, format: str, *args: Any) -> None:
        line = (format % args).translate({code: "?" for code in range(32)})[:200]
        print(f"voice-inbox: api: {line}", file=sys.stderr, flush=True)


def _public(item: Item) -> dict[str, Any]:
    received = datetime.fromtimestamp(item.received_at, timezone.utc)
    return {"id": item.id, "state": item.state, "text": item.text, "source": item.source,
            "received_at": received.isoformat(timespec="seconds"), "run_id": item.run_id if item.state == "sent" else None}


def _no_more(body: Mapping[str, Any]) -> None:
    if body:
        raise _bad("the body has unknown fields")


def _result(body: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    """`status` of the run and `notes`: `[{"path": "01_ideas/….md", "projects": ["…"]}]`, projects optional."""
    status, notes = body.pop("status", None), body.pop("notes", None)
    _no_more(body)
    if status not in ("succeeded", "partial"):
        raise _bad("status must be succeeded or partial")
    if not isinstance(notes, list) or not 1 <= len(notes) <= MAX_NOTES:
        raise _bad(f"notes must be a list of 1 to {MAX_NOTES} notes")
    for note in notes:
        if not isinstance(note, dict) or not {"path"} <= set(note) <= {"path", "projects"}:
            raise _bad("each note needs a path and may have projects")
        projects = note.get("projects", [])
        if not _line(note["path"], 500) or not isinstance(projects, list) or len(projects) > 5:
            raise _bad("a note path must be one line, with at most 5 projects")
        if not all(_line(project, 100) for project in projects):
            raise _bad("a project must be one short line")
    return status, notes


def _line(value: Any, limit: int) -> bool:
    return isinstance(value, str) and 0 < len(value) <= limit and value.isprintable()


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_server(service: Service, *, host: str, port: int, token: str) -> ThreadingHTTPServer:
    handler = type("Handler", (_Handler,), {"service": service, "token": token.encode("ascii")})
    server = _Server((host, port), handler)
    handler.expected_host = f"{host}:{server.server_address[1]}"  # port 0 (tests) binds a free port
    return server
