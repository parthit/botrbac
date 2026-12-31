"""Red team: an address that answers one byte at a time."""

import socket
import ssl
import threading
import time

from botrbac_server import wake
from tests.event_receiver import PUBLIC


def test_one_post_ends_in_its_time_however_slowly_it_is_answered(monkeypatch) -> None:
    server = socket.create_server(("127.0.0.1", 0))
    port, real = server.getsockname()[1], socket.create_connection
    stop = threading.Event()

    def drip() -> None:
        conn, _ = server.accept()
        with conn:
            for byte in b"HTTP/1.1 200 OK\r\nx-slow: " + b"a" * 60:
                if stop.wait(0.2):
                    return
                try:
                    conn.sendall(bytes([byte]))
                except OSError:
                    return

    threading.Thread(target=drip, daemon=True).start()

    class Plain:
        post_handshake_auth = None

        def set_alpn_protocols(self, _names) -> None:
            pass

        def wrap_socket(self, sock, server_hostname=None):
            return sock

    monkeypatch.setattr(ssl, "_create_default_https_context", Plain)
    monkeypatch.setattr(
        socket, "create_connection", lambda _to, timeout=None: real(("127.0.0.1", port), timeout)
    )
    settings = wake.WakeSettings(lookup=lambda _host: [PUBLIC], timeout=0.5)
    began = time.monotonic()
    try:
        wake.post_to(settings, "https://slow.example.com/x", "{}", {})
    except (OSError, ValueError):
        pass
    finally:
        stop.set()
        server.close()
    took = time.monotonic() - began
    assert took < 2, f"0.5 seconds were allowed and it held its worker for {took:.0f}"
