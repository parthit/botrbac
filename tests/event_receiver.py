"""A made-up receiver of event webhooks for tests: it checks each signature as the Standard
Webhooks scheme says, answers the check, and keeps what it was sent."""

import base64
import hashlib
import hmac
import json
from collections.abc import Callable
from typing import Any

from botrbac_server.wake import WakeSettings

SECRET = "whsec_" + base64.b64encode(b"s" * 32).decode()
NEW_SECRET = "whsec_" + base64.b64encode(b"n" * 32).decode()
HOST = "hooks.example.com"
URL = f"https://{HOST}/agent/one"
PUBLIC = "93.184.216.34"


def signed_with(secret: str, headers: dict[str, str], body: str) -> bool:
    key = base64.b64decode(secret.removeprefix("whsec_"))
    signed = f"{headers['webhook-id']}.{headers['webhook-timestamp']}.{body}".encode()
    good = "v1," + base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
    return good in headers["webhook-signature"].split(" ")


class Receiver:
    def __init__(self) -> None:
        self.secret = SECRET
        self.status = 200
        self.fail: Exception | None = None
        self.echo = True
        self.got: list[dict[str, Any]] = []  # events, in order
        self.sent: list[dict[str, str]] = []  # every request
        self.checks = 0
        self.address = PUBLIC
        self.before: Callable[[], None] | None = None

    def settings(self, *allowlist: str) -> WakeSettings:
        return WakeSettings(
            allowlist=allowlist or (HOST,),
            lookup=lambda _host: [self.address],
            answerer=self.answer,
        )

    def answer(self, request: dict[str, str]) -> tuple[int, bytes]:
        self.sent.append(request)
        if self.before is not None:
            self.before()
        if self.fail is not None:
            raise self.fail
        body = json.loads(request["body"])
        assert signed_with(self.secret, request, request["body"]), "the signature is wrong"
        assert request["address"] == self.address
        if body.get("type") == "verification":
            self.checks += 1
            said = body["challenge"] if self.echo else "something else"
            return 200, json.dumps({"challenge": said}).encode()
        if 200 <= self.status < 300:
            self.got.append(body)
        return self.status, b"thanks"

    def ids(self) -> list[str]:
        return [body["data"]["id"] for body in self.got if "data" in body]
