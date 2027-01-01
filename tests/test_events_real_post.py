"""Event webhooks over a real connection to a local receiver that checks each signature.
Only the dialling and TLS are stood in for: the address check and the request are the real ones."""

import http.server
import json
import socket
import ssl
import threading

import pytest

from botrbac_server.events.webhooks import SubscribeError
from botrbac_server.wake import WakeSettings
from tests.event_receiver import HOST, PUBLIC, SECRET, signed_with
from tests.test_events_webhooks import World


class Real:
    def __init__(self) -> None:
        self.got: list[tuple[dict, dict]] = []
        self.dialed: list[tuple] = []
        self.names: list[str] = []
        self.redirect = False
        self.answers = [[PUBLIC]]
        self.looked_up = 0

    def lookup(self, _host: str) -> list[str]:
        """Each lookup may answer differently, as a hostile name server can."""
        self.looked_up += 1
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


@pytest.fixture
def real(monkeypatch):
    seen = Real()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            raw = self.rfile.read(int(self.headers["content-length"])).decode()
            headers = {k.lower(): v for k, v in self.headers.items()}
            body = json.loads(raw)
            if not signed_with(SECRET, headers, raw):
                self.send_response(401)
                self.end_headers()
                return
            seen.got.append((headers, body))
            answer = json.dumps({"challenge": body.get("challenge")}).encode()
            self.send_response(302 if seen.redirect else 200)
            if seen.redirect:
                self.send_header("location", "https://169.254.169.254/latest")
            self.send_header("content-length", str(len(answer)))
            self.end_headers()
            self.wfile.write(answer)

        def log_message(self, *_args) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    real_connect = socket.create_connection

    def connect(address, timeout=None, *_args):
        seen.dialed.append(address)
        return real_connect(("127.0.0.1", server.server_port), timeout)

    class PlainContext:
        post_handshake_auth = None

        def set_alpn_protocols(self, _protocols) -> None:
            pass

        def wrap_socket(self, sock, server_hostname=None):
            seen.names.append(server_hostname)
            return sock

    monkeypatch.setattr(socket, "create_connection", connect)
    monkeypatch.setattr(ssl, "_create_default_https_context", PlainContext)
    yield seen
    server.shutdown()
    server.server_close()


@pytest.fixture
def w(real) -> World:
    world = World()
    world.hooks.wake = WakeSettings(allowlist=(HOST,), lookup=real.lookup)
    return world


def test_a_signed_event_arrives_at_the_checked_address(w, real) -> None:
    w.subscribe()
    w.mail("msg_1")
    (_, check), (headers, event) = real.got
    assert check["type"] == "verification" and event["data"]["id"] == "msg_1"
    assert headers["host"] == HOST and set(real.names) == {HOST}
    assert set(real.dialed) == {(PUBLIC, 443)}
    # The parts that say where it goes are not sent.
    assert not {"address", "hostname", "path", "body"} & set(headers)


def test_a_name_that_changes_between_the_check_and_the_connection_leads_nowhere_else(
    w, real
) -> None:
    # The address is looked up for the first check and again for each post. Whatever any
    # of them says, the connection goes to the very address that was checked.
    real.answers = [[PUBLIC], ["169.254.169.254"]]
    with pytest.raises(SubscribeError):
        w.subscribe()
    assert real.looked_up == 2 and real.dialed == []
    real.answers, real.looked_up = [[PUBLIC], [PUBLIC], ["169.254.169.254"]], 0
    w.subscribe()
    assert real.looked_up == 2 and real.dialed == [(PUBLIC, 443)]
    # The next message asks again, and now it is refused before anything is dialled.
    w.mail("msg_1")
    assert real.looked_up == 3 and real.dialed == [(PUBLIC, 443)]
    assert len(real.got) == 1


def test_a_redirect_is_not_followed(w, real) -> None:
    w.subscribe()
    real.redirect = True
    w.mail("msg_1")
    assert real.dialed == [(PUBLIC, 443)] * 2
    assert not w.subs()[0]["working"]
