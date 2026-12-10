"""Email to the person when an assistant files an access request.

Without this a request reaches its owner only if the assistant shows them the approval
link. An assistant that runs with nobody watching (a routine, a woken session) has no one
to show it to, and the request waits until it expires.

On when SMTP_HOST and NOTIFY_FROM are set. Each person can turn it off on Settings.

What the email holds, and why so little:

- The link to the request on this site (APP_BASE_URL), and the name of the app that asked.
- Never the assistant's own words (description, reason) and never a file name. Both can be
  written by whoever steers the assistant or by a document it read, and an email from this
  site is a place people trust a link. The person reads them on the request page, signed in.
- The app's name only when it is plain text: a name holding anything a mail program could
  turn into a link is replaced by "An assistant".

Sending never fails the tool call: a refused or slow mail server is logged and the request
stays, with its link in the tool's answer as before. Each person gets at most HOURLY_LIMIT
emails an hour, so an assistant filing many requests cannot flood their inbox; the requests
past that are on the Requests page all the same.

The email is sent inside the tool call (there is no worker to hand it to), so a new request
takes as long as the mail server does to accept one message, bounded by SEND_TIMEOUT per
step.
"""

import logging
import re
import smtplib
import ssl
from collections.abc import Callable
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from .access import AccessRequest
from .store import KeyValueStore

logger = logging.getLogger(__name__)

# Per person: "off" when they turned the emails off. Missing means on.
PREFERENCE_KEY = "notify:requests"
# Per person: emails sent in the current hour (a fixed window).
COUNT_KEY = "notify:requests:sent"
HOURLY_LIMIT = 6
SEND_TIMEOUT = 4.0
IMPLICIT_TLS_PORT = 465

_PLAIN_NAME = re.compile(r"[\w][\w ,'()&+-]{0,59}")

Sender = Callable[[EmailMessage], None]


@dataclass(frozen=True)
class MailSettings:
    host: str
    port: int
    username: str | None
    password: str | None
    sender: str


def send_smtp(mail: MailSettings, message: EmailMessage) -> None:
    """Hand one message to the mail server, always over TLS: implicit on port 465,
    STARTTLS on any other. A server that offers neither is not used, so the password and
    the approval link never cross the network in the clear."""
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    client: smtplib.SMTP
    if mail.port == IMPLICIT_TLS_PORT:
        client = smtplib.SMTP_SSL(mail.host, mail.port, timeout=SEND_TIMEOUT, context=context)
    else:
        client = smtplib.SMTP(mail.host, mail.port, timeout=SEND_TIMEOUT)
    with client:
        if mail.port != IMPLICIT_TLS_PORT:
            client.starttls(context=context)
        if mail.username and mail.password:
            client.login(mail.username, mail.password)
        client.send_message(message)


def plain_name(value: str | None) -> str | None:
    """`value` when it is safe to print in an email as it stands, else None: letters,
    digits, spaces and a little punctuation, at most 60 characters. No dot, slash, colon
    or @, so nothing in it can become a link or an address."""
    value = (value or "").strip()
    return value if _PLAIN_NAME.fullmatch(value) else None


class RequestNotifier:
    """Emails one person (the account `recipient` names) about their new access requests.
    `store` is that person's own store, like the requests themselves."""

    def __init__(
        self,
        store: KeyValueStore,
        send: Sender,
        *,
        sender: str,
        app_base_url: str,
        recipient: Callable[[], str | None],
        hourly_limit: int = HOURLY_LIMIT,
    ):
        self.store = store
        self.send = send
        self.sender = sender
        self.app_base_url = app_base_url.rstrip("/")
        self.recipient = recipient
        self.hourly_limit = hourly_limit

    def enabled(self) -> bool:
        return self.store.get(PREFERENCE_KEY) != "off"

    def set_enabled(self, on: bool) -> None:
        if on:
            self.store.delete(PREFERENCE_KEY)
        else:
            self.store.set(PREFERENCE_KEY, "off")

    def message(self, req: AccessRequest, to: str) -> EmailMessage:
        app = plain_name(req.token_name) or "An assistant"
        where = "OneDrive" if req.is_onedrive else "Google Drive"
        base = self.app_base_url
        msg = EmailMessage()
        msg["From"] = self.sender
        msg["To"] = to
        msg["Subject"] = "Bot RBAC: an assistant is asking for access"
        msg["Date"] = formatdate(localtime=False)
        msg["Message-ID"] = make_msgid(domain=self.sender.rpartition("@")[2] or None)
        msg["Auto-Submitted"] = "auto-generated"
        msg.set_content(
            f"{app} asked to use something in your {where} that is not on your Allowed "
            "list.\n\n"
            "See what it asked for, then approve or deny it:\n"
            f"{base}/requests/{req.id}\n\n"
            "Nothing is shared unless you approve. The request expires in 7 days.\n"
            f"Everything waiting for you: {base}/requests\n\n"
            "-- \n"
            f"Sent because access request emails are on for {to}.\n"
            f"Turn them off: {base}/settings#notifications\n"
        )
        return msg

    def request_created(self, req: AccessRequest) -> bool:
        """Email the person about `req`. True when a message was handed to the mail
        server. Never raises: the request is already saved and the assistant has its
        link either way."""
        try:
            to = self.recipient()
            if not to or not self.enabled():
                return False
            if self.store.incr(COUNT_KEY, 3600) > self.hourly_limit:
                logger.info("access request email skipped: hourly limit reached")
                return False
            self.send(self.message(req, to))
        except Exception as exc:
            # The class only: a mail server's answer can repeat the address or the login.
            logger.warning("access request email not sent: %s", type(exc).__name__)
            return False
        return True
