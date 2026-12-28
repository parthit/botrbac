"""`LinkService`: what an assistant may ask Link to buy, and when it gets the card.

The rules, each checked here on every call, on top of the assistant's own switch, level
and hours (policy.py):

1. A purchase is one shop, one amount, one time. It fits the limits the person set, or
   Link is never asked.
2. Only the person approves it, in Link. Nothing here can, and the assistant is never
   given Link's approval address: it sends the person to Bot RBAC, which opens it.
3. The card goes to the connection that asked, once, while Link says "approved", and only
   when what Link holds is what was asked (amount, currency, shop, no extra allowance).
4. Pausing, stopping a purchase, disconnecting Link or disconnecting the assistant wins
   over a card on its way: that is looked at again after the card arrived and before it
   is handed over.

What is unknown is refused: missing settings read as paused, a record that fails its
signature is not there, an answer that does not add up cancels the purchase. A card number
is never written down, here or in a log.
"""

import hashlib
import json
import logging
import re
import secrets
import time
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, replace
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlsplit

from ..auth import Principal
from ..policy import PayloadToolError
from ..store import KeyValueStore, TokenVault
from ..store.keys import LINK_EPOCH_KEY, LINK_MARKS_KEY, LINK_PURCHASES_KEY, LINK_SETTINGS_KEY
from ..store.page_reads import read_anew
from .client import (
    LinkApi,
    LinkApiError,
    LinkOAuth,
    LinkOAuthError,
    LinkOAuthUnavailableError,
    LinkRateLimitedError,
    LinkRefusedError,
    LinkUnauthorizedError,
    link_page,
    scopes_acceptable,
    time_left,
    valid_request_id,
    within,
)

logger = logging.getLogger(__name__)

DAY = 24 * 3600
# How long purchases stay on the person's page (and in the store).
KEEP_SECONDS = 30 * DAY
REFRESH_LOCK_KEY = "link:refreshing"
REFRESH_LOCK_SECONDS = 30
REFRESH_WAITS = (0.2, 0.4, 0.8, 1.5, 2.5, 3.0)

# The currencies of the countries Link's agent payments cover, and their decimals.
CURRENCIES: dict[str, int] = {
    "usd": 2, "cad": 2, "mxn": 2, "aud": 2, "jpy": 0, "sgd": 2, "eur": 2, "gbp": 2,
}  # fmt: skip
# The most the limits can be set to. Link has its own cap, 500 USD for one purchase, and
# refuses above it. 500 EUR or GBP can be more than that (docs/link.md says so): no exchange
# rate is kept here, and Link documents no cap in another currency.
MOST_EACH = {code: 100_000 if places == 0 else 50_000 for code, places in CURRENCIES.items()}
MOST_COUNT = 10
MAX_SHOPS = 50
SHOP_CHARS = 100
# How often one connection may ask in an hour, answered or not: a loop costs little.
ASKS_PER_HOUR = 30
# About how long opening the page waits for Link: Pause all is on it. Renewing the connection
# is not cut short, because Link's refresh tokens work once.
PAGE_SECONDS = 5.0
WHY_CHARS = 400

ASKING = "asking"  # written down before Link was asked
REFUSED = "refused"  # Link, or this server, turned it down
CREATED = "created"
APPROVED = "approved"
WAITING = frozenset({CREATED, "pending_approval", "requires_action"})
# Over, and no money moved unless its card had been handed over.
ENDED_UNPAID = frozenset({"denied", "expired", "canceled", "failed", REFUSED})
ENDED = ENDED_UNPAID | {"succeeded"}
# Approved, and Link set the card up. It can come right after the approval, before the card
# was read here. Link cancels nothing from here on, and may never say whether it was paid.
ISSUED = "submitted"
KNOWN = WAITING | ENDED | {APPROVED, ISSUED}

_AMOUNT = re.compile(r"[0-9]{1,7}(\.[0-9]{1,2})?")
_HOST = re.compile(r"(?=.{4,253}\Z)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
_PURCHASE_ID = re.compile(r"buy_[A-Za-z0-9_-]{20,40}")
_DIGITS = re.compile(r"[0-9]{12,19}")
_CVC = re.compile(r"[0-9]{3,4}")
# A web address in a shop's name ("Amazon.com"): it has to be the shop's own.
_ADDRESS = re.compile(r"(?:[a-z0-9-]+\.)+[a-z]{2,}", re.IGNORECASE)
# What could end the quotes around an assistant's words, or pass for them.
_QUOTES = re.compile('["“”„‟«»‹›＂″〝〞()（）]')
# Beside the marks of single purchases: every purchase is paused. Each pause adds one of its
# own ("all:pause:<random>"), so a resume ends only the pauses it saw.
PAUSE_MARK = "all:pause"

NEXT_STEP = {
    "pending_approval": "Your human has to approve this in Link. Show them approve_at, wait, "
    "then call link_check_purchase.",
    "requires_action": "Link needs something more from your human. Show them approve_at, wait, "
    "then call link_check_purchase.",
    APPROVED: "Approved. When you are at the shop's checkout, call link_get_card. It works once.",
    "denied": "Your human said no. Do not ask again unless they tell you to.",
    "succeeded": "Paid. There is nothing more to do.",
    "submitted": "The card was set up at Link. Check with the shop whether the order went through.",
}


class LinkSettingsError(Exception):
    """Limits that could not be saved. The message is written for the owner."""


def _refusal(code: str, message: str, **more: Any) -> PayloadToolError:
    return PayloadToolError({"error": code, "message": message, **more})


def _invalid(message: str) -> PayloadToolError:
    return _refusal("invalid_input", message)


def money(amount: int, currency: str) -> str:
    """24.99 USD"""
    places = CURRENCIES.get(currency, 2)
    return f"{Decimal(amount).scaleb(-places):.{places}f} {currency.upper()}"


def parse_amount(raw: object, currency: str) -> int | None:
    """An amount as people write it ("24.99") in the currency's smallest unit."""
    if not isinstance(raw, str) or _AMOUNT.fullmatch(raw.strip()) is None:
        return None
    try:
        units = Decimal(raw.strip()).scaleb(CURRENCIES[currency])
    except (InvalidOperation, KeyError):
        return None
    return int(units) if units == units.to_integral_value() and units > 0 else None


def clean_text(raw: object, most: int) -> str:
    """One line of what an assistant or Link wrote, without control or direction marks."""
    if not isinstance(raw, str):
        return ""
    kept = "".join(
        " " if ch.isspace() else ch
        for ch in raw[: most * 4]
        if ch.isspace() or not unicodedata.category(ch).startswith("C")
    )
    return " ".join(kept.split())[:most].strip()


def shop_host(raw: object) -> str | None:
    """The host of a shop's https address, or None. No IP address, port, user name, or name
    written with letters that can pass for others."""
    if not isinstance(raw, str) or len(raw) > 2000 or not raw.isascii():
        return None
    text = raw.strip()
    if any(ord(ch) <= 32 for ch in text) or "\\" in text:
        return None
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or port is not None or "@" in parts.netloc:
        return None
    return host if _good_host(host) else None


def _good_host(host: str) -> bool:
    return _HOST.fullmatch(host) is not None and not any(
        label.startswith("xn--") for label in host.split(".")
    )


def _bare(host: str) -> str:
    return host.removeprefix("www.")


@dataclass(frozen=True)
class LinkSettings:
    """The limits the person set. `paused` is also what missing settings read as."""

    currency: str = "usd"
    most_each: int = 5_000
    most_day: int = 10_000
    count_day: int = 3
    shops: tuple[str, ...] = ()
    paused: bool = False

    def allows_shop(self, host: str) -> bool:
        """The shop itself or a part of it (www., checkout.); any shop when none is named."""
        return not self.shops or any(host == s or host.endswith(f".{s}") for s in self.shops)

    def amount_text(self, value: int) -> str:
        return money(value, self.currency).split(" ")[0]

    @classmethod
    def from_json(cls, raw: str | None) -> "LinkSettings":
        try:
            data = json.loads(raw or "")
            out = cls(
                currency=data["currency"],
                most_each=data["most_each"],
                most_day=data["most_day"],
                count_day=data["count_day"],
                shops=tuple(data["shops"]),
                paused=data["paused"],
            )
            numbers = (out.most_each, out.most_day, out.count_day)
            if out.currency not in CURRENCIES or not all(type(n) is int for n in numbers):
                raise ValueError
            if type(out.paused) is not bool or not all(isinstance(s, str) for s in out.shops):
                raise ValueError
            return out
        except (ValueError, KeyError, TypeError):
            return cls(paused=True)


def settings_from_form(form: dict[str, str], paused: bool) -> LinkSettings:
    currency = (form.get("currency") or "").strip().lower()
    if currency not in CURRENCIES:
        raise LinkSettingsError("Choose a currency.")
    each = parse_amount(form.get("most_each"), currency)
    day = parse_amount(form.get("most_day"), currency)
    if each is None or day is None:
        raise LinkSettingsError("Give each amount as a number, such as 50.")
    if each > MOST_EACH[currency]:
        most = money(MOST_EACH[currency], currency)
        raise LinkSettingsError(f"One purchase can be at most {most}.")
    if day < each:
        raise LinkSettingsError("The amount in 24 hours can’t be less than one purchase.")
    if day > MOST_EACH[currency] * MOST_COUNT:
        raise LinkSettingsError("The amount in 24 hours is too high.")
    count = (form.get("count_day") or "").strip()
    if not re.fullmatch(r"[0-9]{1,2}", count) or not 1 <= int(count) <= MOST_COUNT:
        raise LinkSettingsError(f"Purchases in 24 hours must be 1 to {MOST_COUNT}.")
    shops: list[str] = []
    for word in re.split(r"[\s,]+", form.get("shops") or ""):
        if not word:
            continue
        host = shop_host(word if "://" in word else f"https://{word}")
        if host is None:
            raise LinkSettingsError(f"“{word[:60]}” isn’t a shop’s address, such as example.com.")
        if _bare(host) not in shops:
            shops.append(_bare(host))
    if len(shops) > MAX_SHOPS:
        raise LinkSettingsError(f"At most {MAX_SHOPS} shops.")
    return LinkSettings(currency, each, day, int(count), tuple(shops), paused)


@dataclass(frozen=True)
class Purchase:
    id: str
    grant: str  # the connection that asked, and the only one that gets the card
    app: str
    shop: str
    host: str
    amount: int
    currency: str
    why: str
    test: bool
    account: str  # which Link connection it was made with (a random id)
    created: int
    state: str = ASKING
    request: str = ""  # Link's id for it
    page: str = ""  # Link's page for the person, sealed
    note: str = ""  # what Link says the person has to do
    # Link would not take "no allowance above the price", so each answer has to say so.
    unsaid: bool = False

    @property
    def total(self) -> str:
        return money(self.amount, self.currency)

    @property
    def over(self) -> bool:
        return self.state in ENDED

    @classmethod
    def from_json(cls, key: str, raw: str) -> "Purchase | None":
        try:
            out = cls(**json.loads(raw))
        except (ValueError, TypeError):
            return None
        strings = (out.grant, out.host, out.currency, out.account, out.state, out.request)
        good = (
            out.id == key
            and type(out.amount) is int
            and out.amount > 0
            and type(out.created) is int
            and type(out.test) is bool
            and type(out.unsaid) is bool
            and all(isinstance(s, str) for s in strings)
        )
        return out if good else None


class _NoCardError(Exception):
    """Link answered, and there was no card in it."""


class LinkService:
    def __init__(
        self,
        vault: Callable[[], TokenVault],
        store: KeyValueStore,
        oauth: LinkOAuth,
        api_factory: Callable[[str], LinkApi],
        *,
        base_url: str | None,
        live: bool = False,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.vault = vault
        self.store = store
        self.oauth = oauth
        self.api_factory = api_factory
        self.base_url = (base_url or "").rstrip("/")
        self.live = live
        self.clock = clock
        self.sleep = sleep
        # Whether a connection may still use Link, asked again once a card has arrived
        # (server.py). Nobody may until it is set.
        self.may_still: Callable[[str], bool] = lambda _grant: False

    # ---- the person's settings ----------------------------------------------------

    def settings(self) -> LinkSettings:
        found = LinkSettings.from_json(self.store.get(LINK_SETTINGS_KEY))
        # A pause is written twice, so limits saved at the same moment can't undo it.
        return replace(found, paused=True) if self._pauses() else found

    def _pauses(self) -> list[str]:
        return [mark for mark in self.marks() if mark.startswith(PAUSE_MARK)]

    def limits_kept(self) -> bool:
        """Whether there are limits that can be read."""
        try:
            data = json.loads(self.store.get(LINK_SETTINGS_KEY) or "")
            return LinkSettings.from_json(json.dumps({**data, "paused": False})).paused is False
        except (ValueError, TypeError):
            return False

    def pause(self, paused: bool) -> bool:
        """Pause every purchase, or let them go on. False: there are no limits to go on
        with, so it stays paused until the person saves some."""
        if paused:
            mark = f"{PAUSE_MARK}:{secrets.token_hex(8)}"
            self.store.hset(LINK_MARKS_KEY, mark, str(int(self.clock())))
            if self.limits_kept():
                self.save_settings(replace(self.settings(), paused=True))
            return True
        seen = self._pauses()
        if not self.limits_kept():
            return False
        self.save_settings(replace(self.settings(), paused=False))
        for mark in seen:
            self.store.hdel(LINK_MARKS_KEY, mark)
        return True

    def save_settings(self, settings: LinkSettings) -> None:
        self.store.set(LINK_SETTINGS_KEY, json.dumps(asdict(settings), separators=(",", ":")))

    def first_settings(self) -> None:
        """The limits a new connection starts with, where the person set none before. Where
        something was bought before, there were some: they were lost, and it stays paused."""
        if self.store.get(LINK_SETTINGS_KEY) is None and not self.purchases():
            self.save_settings(LinkSettings())

    def _unpaused(self) -> LinkSettings:
        settings = self.settings()
        if settings.paused:
            raise _refusal("link_paused", "Your human paused purchases in Bot RBAC, under Link.")
        return settings

    # ---- the connection -----------------------------------------------------------

    def _not_connected(self) -> PayloadToolError:
        return _refusal(
            "link_not_connected",
            "Link is not connected. Your human connects it in Bot RBAC under Connections.",
        )

    def _reconnect(self) -> PayloadToolError:
        return _refusal(
            "link_reconnect",
            "Link needs to be connected again. Your human disconnects it and connects it again in "
            "Bot RBAC under Connections.",
        )

    def _unavailable(self, **more: Any) -> PayloadToolError:
        return _refusal(
            "link_unavailable",
            "Link isn’t answering right now. Try the same call again in a minute.",
            retryable=True,
            **more,
        )

    def _connection(self) -> dict[str, str]:
        record = self.vault().link()
        if not record or not record.get("cid"):
            raise self._not_connected()
        return record

    def _fresh(self, stale: str | None = None) -> str:
        """An access token. `stale` is one Link just refused."""
        record = self._connection()
        if record["t"] != stale and float(record.get("exp") or 0) > self.clock():
            return record["t"]
        old = record["t"]
        # Link's refresh tokens work once: two refreshes at a time would end the
        # connection, so one call refreshes and the others wait for what it stored.
        mine = secrets.token_hex(8)
        for wait in (0.0, *REFRESH_WAITS):
            if wait:
                left = time_left()
                if left is not None and wait > left:
                    raise self._unavailable()
                self.sleep(wait)
            if self.store.set_if_absent(REFRESH_LOCK_KEY, mine, ex=REFRESH_LOCK_SECONDS):
                break
            if (now := self._connection())["t"] != old:
                return now["t"]
        else:
            raise self._unavailable()
        try:
            return self._refresh(old)
        finally:
            if self.store.get(REFRESH_LOCK_KEY) == mine:
                self.store.delete(REFRESH_LOCK_KEY)

    def _refresh(self, old: str) -> str:
        vault = self.vault()
        # Read before the record: a disconnect from here on changes it (TokenVault).
        epoch = vault.connection_epoch(LINK_EPOCH_KEY)
        record = self._connection()
        if record["t"] != old:
            return record["t"]
        try:
            tokens = self.oauth.refresh(record.get("r") or "")
        except LinkOAuthUnavailableError:
            raise self._unavailable() from None
        except LinkOAuthError:
            raise self._reconnect() from None
        if tokens.extra or (tokens.scopes and not scopes_acceptable(tokens.scopes)):
            vault.clear_link()
            self.oauth.revoke(tokens.refresh_token)
            raise self._reconnect()
        kept = vault.set_link(
            tokens.access_token,
            tokens.refresh_token,
            record.get("email", ""),
            tokens.expires_at,
            record["cid"],
            epoch=epoch,
        )
        if not kept:
            self.oauth.revoke(tokens.refresh_token)
            raise self._not_connected()
        return tokens.access_token

    def _with[T](self, token: str, fn: Callable[[LinkApi], T]) -> T:
        api = self.api_factory(token)
        try:
            return fn(api)
        finally:
            close = getattr(api, "close", None)
            if callable(close):
                close()

    def _call[T](self, fn: Callable[[LinkApi], T]) -> T:
        # A page being built must not renew the connection from what it read earlier.
        with read_anew():
            return self._call_anew(fn)

    def _call_anew[T](self, fn: Callable[[LinkApi], T]) -> T:
        token = self._fresh()
        try:
            return self._with(token, fn)
        except LinkUnauthorizedError:
            pass
        try:
            return self._with(self._fresh(stale=token), fn)
        except LinkUnauthorizedError:
            raise self._reconnect() from None

    # ---- records ------------------------------------------------------------------

    def purchases(self) -> list[Purchase]:
        """Newest first. A record that fails its signature, or is not one, is not there."""
        rows = self.store.hgetall(LINK_PURCHASES_KEY).items()
        found = [p for key, raw in rows if (p := Purchase.from_json(key, raw)) is not None]
        return sorted(found, key=lambda p: (p.created, p.id), reverse=True)

    def _save(self, purchase: Purchase) -> Purchase:
        self.store.hset(
            LINK_PURCHASES_KEY, purchase.id, json.dumps(asdict(purchase), separators=(",", ":"))
        )
        return purchase

    # Two facts that must never be lost to another call saving the same purchase: they are
    # written once, apart from it. `card`: its card was handed over (or was about to be).
    # `stop`: the person, the assistant or this server ended it.
    def marks(self) -> dict[str, str]:
        return self.store.hgetall(LINK_MARKS_KEY)

    def _mark(self, purchase_id: str, what: str) -> None:
        self.store.hset(LINK_MARKS_KEY, f"{purchase_id}:{what}", str(int(self.clock())))

    @staticmethod
    def _card_at(purchase: Purchase, marks: dict[str, str]) -> int | None:
        raw = marks.get(f"{purchase.id}:card")
        if raw is None:
            return None
        return int(raw) if raw.isdigit() else purchase.created

    def _prune(self, purchases: Iterable[Purchase]) -> None:
        for old in purchases:
            if self.clock() - old.created > KEEP_SECONDS:
                self.store.hdel(LINK_PURCHASES_KEY, old.id)
                for what in ("card", "stop"):
                    self.store.hdel(LINK_MARKS_KEY, f"{old.id}:{what}")

    def _own(self, purchase_id: object, who: Principal) -> Purchase:
        raw = None
        if isinstance(purchase_id, str) and _PURCHASE_ID.fullmatch(purchase_id):
            raw = self.store.hget(LINK_PURCHASES_KEY, purchase_id)
        found = Purchase.from_json(str(purchase_id), raw) if raw else None
        # Another assistant's purchase reads exactly like one that does not exist.
        if found is None or not who.grant_id or found.grant != who.grant_id:
            raise _refusal("link_purchase_not_found", "You have no purchase with that id.")
        return found

    # ---- limits -------------------------------------------------------------------

    def _used(
        self, purchases: Iterable[Purchase], marks: dict[str, str], currency: str
    ) -> tuple[int, int, str]:
        """(how many, how much, another currency money went out in or "") for the last 24
        hours. A purchase counts from when it was asked or its card handed over, whichever
        is later; one that ended without its card leaving counts as asked but spends
        nothing. Amounts in two currencies can't be added up, so the caller lets nothing
        more be spent while there is another one."""
        count = total = 0
        other = ""
        for p in purchases:
            card = self._card_at(p, marks)
            if self.clock() - max(p.created, card or 0) >= DAY:
                continue
            count += 1
            if card is None and p.state in ENDED_UNPAID:
                continue
            if p.currency == currency:
                total += p.amount
            else:
                other = p.currency
        return count, total, other

    def held_by(self) -> str:
        """The other currency that new purchases wait for, or "" when they don't."""
        return self._used(self.purchases(), self.marks(), self.settings().currency)[2]

    def _fits(self, settings: LinkSettings, host: str, amount: int, currency: str) -> None:
        if currency != settings.currency:
            raise _refusal(
                "link_over_limit",
                f"Your human allows purchases in {settings.currency.upper()} only.",
            )
        if amount > settings.most_each:
            raise _refusal(
                "link_over_limit",
                f"Your human allows at most {money(settings.most_each, currency)} for one "
                "purchase. Do not split it: tell them what it costs.",
            )
        if not settings.allows_shop(host):
            raise _refusal(
                "link_shop_not_allowed", f"{host} is not one of the shops your human allows."
            )

    # ---- asking -------------------------------------------------------------------

    @staticmethod
    def _caller(who: Principal | None) -> Principal:
        """A connected app acting for itself. Never an API token or a file list, and not one
        connection many agents share, where one could collect another's card."""
        if who is None or not who.grant_id or who.agent_role is not None or who.workload:
            raise _refusal("permission_denied", "This connection can't make purchases.")
        return who

    def ask(
        self, who: Principal | None, shop: str, url: str, amount: str, currency: str, why: str
    ) -> dict[str, Any]:
        caller = self._caller(who)
        settings = self._unpaused()
        conn = self._connection()
        name = clean_text(shop, SHOP_CHARS)
        host = shop_host(url)
        code = currency.strip().lower() if isinstance(currency, str) else ""
        reason = clean_text(why, WHY_CHARS)
        if len(name) < 2:
            raise _invalid("shop_name must be the shop's name.")
        if host is None:
            raise _invalid("shop_url must be the shop's own https address.")
        for other in _ADDRESS.findall(name):
            if host != other.lower() and not f".{host}".endswith(f".{_bare(other.lower())}"):
                raise _invalid("shop_name must not name another address than shop_url's.")
        if code not in CURRENCIES:
            raise _invalid(f"currency must be one of {', '.join(CURRENCIES)}.")
        units = parse_amount(amount, code)
        if units is None:
            raise _invalid('amount must be the full price as text, such as "24.99".')
        if len(reason) < 15:
            raise _invalid("what must say what you are buying and why, in a sentence.")
        self._fits(settings, host, units, code)

        digest = hashlib.sha256((caller.grant_id or "").encode()).hexdigest()[:32]
        if self.store.incr(f"rl:linkask:{digest}", 3600) > ASKS_PER_HOUR:
            raise _refusal(
                "link_rate_limited",
                "You asked too often in the last hour. Stop asking, and tell your human.",
                retryable=False,
            )

        now = int(self.clock())
        before = self.purchases()
        self._prune(before)
        new = Purchase(
            id=f"buy_{secrets.token_urlsafe(18)}",
            grant=caller.grant_id or "",
            app=clean_text(caller.client_name or caller.token_name, 60) or "An assistant",
            shop=name,
            host=host,
            amount=units,
            currency=code,
            why=reason,
            test=not self.live,
            account=conn["cid"],
            created=now,
        )
        marks = self.marks()
        if (same := self._same_open(new, before, marks)) is not None:
            return self._answer(self._advance(same))
        # Written down first, then counted: of two calls at once, the later count sees both,
        # so together they never pass a limit.
        self._save(new)
        try:
            everything = self.purchases()
            if all(p.id != new.id for p in everything):
                raise self._unavailable()
            twin = self._same_open(new, everything, marks)
            if twin is not None:
                raise _refusal(
                    "link_unavailable",
                    "The same purchase is being asked for right now. Try again in a minute.",
                    retryable=True,
                )
            count, total, other = self._used(everything, self.marks(), code)
            if count > settings.count_day:
                raise _refusal(
                    "link_daily_limit",
                    f"Your human allows {settings.count_day} purchases in 24 hours, and they "
                    "are used up.",
                )
            if other:
                raise _refusal(
                    "link_daily_limit",
                    f"Your human changed the currency, and purchases in {other.upper()} still "
                    f"count. Buying in {code.upper()} starts 24 hours after the last of them.",
                )
            if total > settings.most_day:
                left = max(settings.most_day - (total - units), 0)
                raise _refusal(
                    "link_daily_limit",
                    f"Your human allows {money(settings.most_day, code)} in 24 hours; "
                    f"{money(left, code)} is left.",
                )
        except BaseException:
            self.store.hdel(LINK_PURCHASES_KEY, new.id)
            raise
        return self._answer(self._advance(new))

    def _same_open(
        self, new: Purchase, purchases: Iterable[Purchase], marks: dict[str, str]
    ) -> Purchase | None:
        """A purchase like `new` that is still open: asking twice must not buy twice."""

        def what(p: Purchase) -> tuple[Any, ...]:
            return (p.grant, p.host, p.amount, p.currency, p.shop.lower(), p.test, p.account)

        for p in purchases:
            if (
                p.id != new.id
                and what(p) == what(new)
                and not p.over
                and self.clock() - p.created < DAY
                and f"{p.id}:card" not in marks
                and f"{p.id}:stop" not in marks
            ):
                return p
        return None

    def _context(self, p: Purchase) -> str:
        """What Link shows the person beside the amount: what this server checked first, then
        the words others chose, quoted, with nothing in them that could end the quote."""
        app, shop, why = (_QUOTES.sub("'", text) for text in (p.app, p.shop, p.why))
        return (
            f"Bot RBAC asks for a one-time card to pay {p.total} once at {p.host}. Approve only "
            f"if you asked for it. The assistant is “{app}”. It calls the shop “{shop}” and "
            f"gave this reason: “{why}”."
        )

    def _advance(self, p: Purchase) -> Purchase:
        """Take a purchase as far as it can go without the person: ask Link for it, ask Link
        to ask them, or read where it stands. Each step can be repeated safely."""
        if p.over:
            return p
        if p.state in (ASKING, CREATED):
            self._unpaused()
            if p.account != self._connection()["cid"]:
                raise _refusal("link_ended", "Link was connected again since. Ask again.")
            if p.test is self.live:
                # LINK_LIVE changed since: never a real request where only tests are allowed.
                raise _refusal("link_ended", "This purchase no longer stands. Ask again.")
            if self.clock() - p.created >= DAY:
                return self._save(replace(p, state="expired"))
        try:
            if p.state == ASKING:
                p = self._create(p)
            if p.state == CREATED:
                if f"{p.id}:stop" in self.marks():
                    return p
                answer = self._call(lambda api: api.ask_approval(p.request))
                page = link_page(answer.get("approval_link") or answer.get("approval_url"))
                return self._save(replace(p, state="pending_approval", page=self._sealed(p, page)))
            return self._read(p)
        except LinkRateLimitedError:
            raise _refusal(
                "link_rate_limited",
                "Link is limiting purchases, or one like this was just made. Do not make a new "
                "one: tell your human.",
                retryable=False,
                purchase_id=p.id,
            ) from None
        except LinkRefusedError as exc:
            if exc.status == 409 and p.request:
                # It moved on meanwhile (approved, denied or ended in Link).
                try:
                    return self._read(p)
                except LinkApiError:
                    raise self._unavailable(purchase_id=p.id) from None
            raise _refusal(
                "link_refused",
                "Link refused this. Do not repeat it: tell your human.",
                purchase_id=p.id,
                **({"link_code": exc.code} if exc.code else {}),
            ) from None
        except LinkApiError:
            raise self._unavailable(purchase_id=p.id) from None

    def _read(self, p: Purchase) -> Purchase:
        return self._settle(p, self._call(lambda api: api.request(p.request)))

    def _create(self, p: Purchase) -> Purchase:
        body: dict[str, Any] = {
            "merchant_name": p.shop,
            "merchant_url": f"https://{p.host}/",
            "context": self._context(p),
            "amount": p.amount,
            "currency": p.currency,
            "credential_type": "card",
            # Link otherwise adds an allowance above the price by itself.
            "buffer_amount": 0,
            # The person is asked only after the answer below was checked.
            "request_approval": False,
            "idempotency_key": hashlib.sha256(p.id.encode()).hexdigest(),
            # Link's default is 7 days.
            "expires_at": p.created + DAY,
        }
        if p.test:
            body["test"] = True
        try:
            try:
                data = self._call(lambda api: api.create(body))
            except LinkRefusedError as exc:
                if exc.status != 400 or not exc.about_buffer:
                    raise
                # An account Link has not given that setting to. The answer still has to
                # say there is no allowance (_differs).
                plain = {k: v for k, v in body.items() if k != "buffer_amount"}
                plain["idempotency_key"] = hashlib.sha256(f"{p.id} plain".encode()).hexdigest()
                # Saved first: every answer from here on has to say it, not only this one.
                p = self._save(replace(p, unsaid=True))
                data = self._call(lambda api: api.create(plain))
        except LinkUnauthorizedError:
            raise
        except LinkRefusedError:
            self._save(replace(p, state=REFUSED))
            raise
        request_id = valid_request_id(data.get("id"))
        if request_id is None:
            raise LinkApiError(200, "bad_response")
        # Its id first, so that whatever happens next can be cancelled.
        p = self._save(replace(p, request=request_id, state=CREATED))
        if data.get("status") in (APPROVED, ISSUED, "succeeded"):
            # Nobody was asked yet, so nobody approved it.
            self.stop(p)
            raise _refusal(
                "link_mismatch",
                "Link approved this without asking your human, so it was cancelled. Tell them.",
                purchase_id=p.id,
            )
        return self._settle(p, data)

    @staticmethod
    def _differs(p: Purchase, data: dict[str, Any]) -> str | None:
        """What Link holds that is not what was asked for, or None."""
        amount = data.get("amount")
        if type(amount) is not int or amount != p.amount:
            return "amount"
        if str(data.get("currency") or "").lower() != p.currency:
            return "currency"
        buffer = data.get("buffer_amount")
        if buffer is None and p.unsaid:
            return "unsaid"
        if buffer is not None and (type(buffer) is not int or buffer != 0):
            return "buffer"
        if data.get("recurring"):
            return "recurring"
        if data.get("credential_type") not in (None, "card"):
            return "credential"
        address = data.get("merchant_url")
        if address is not None:
            host = shop_host(address)
            if host is None or _bare(host) != _bare(p.host):
                return "shop"
        if data.get("id") != p.request:
            return "id"
        # Said by Link only sometimes: a test request must not hold a real card.
        if p.test and data.get("test") is False:
            return "live"
        return None

    def _settle(self, p: Purchase, data: dict[str, Any]) -> Purchase:
        """Take over where Link says the purchase stands, once it is the one asked for."""
        wrong = self._differs(p, data)
        if wrong is not None:
            logger.warning("Link holds a different purchase than was asked for (%s)", wrong)
            self.stop(p)
            if wrong == "unsaid":
                raise _refusal(
                    "link_no_buffer_setting",
                    "Link didn’t say that the card pays the price and nothing on top, so the "
                    "purchase was cancelled. It will happen each time: tell your human that "
                    "Link has to turn on buffer_amount (docs/link.md).",
                    purchase_id=p.id,
                )
            raise _refusal(
                "link_mismatch",
                "Link’s record of this purchase is not what was asked for, so it was cancelled. "
                "Tell your human.",
                purchase_id=p.id,
            )
        status = data.get("status")
        if not isinstance(status, str) or status not in KNOWN:
            raise LinkApiError(200, "unknown_status")
        details = data.get("status_details")
        about = details.get(status) if isinstance(details, dict) else None
        action = about.get("next_action") if isinstance(about, dict) else None
        action = action if isinstance(action, dict) else {}
        page = link_page(action.get("action_url")) or link_page(data.get("approval_url"))
        changed = replace(
            p,
            state=status,
            page=self._sealed(p, page) if page else p.page,
            note=clean_text(action.get("display_message"), 200),
        )
        return p if changed == p else self._save(changed)

    # ---- what the assistant sees ---------------------------------------------------

    def _answer(self, p: Purchase, marks: dict[str, str] | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {
            "purchase_id": p.id,
            "status": p.state,
            "shop": p.shop,
            "shop_url": f"https://{p.host}/",
            "amount": p.total,
        }
        if p.test:
            out["test"] = True
        marks = self.marks() if marks is None else marks
        if f"{p.id}:stop" in marks:
            if p.state == ISSUED and f"{p.id}:card" in marks:
                out["next"] = "This purchase was stopped, but Link can't take its card back. "
                out["next"] += "Do not use the card."
                return out
            out["status"] = "canceled" if not p.over else p.state
            out["next"] = "This purchase was stopped. Do not ask again unless your human does."
            return out
        if f"{p.id}:card" in marks:
            out["card_given"] = True
            if p.state == APPROVED:
                out["next"] = "Its card was already handed over."
                return out
        if p.state in WAITING and self.base_url:
            # Not Link's own address: whoever has that may be able to approve with it.
            out["approve_at"] = f"{self.base_url}/link"
        ready = p.state == ISSUED and "card_given" not in out
        out["next"] = NEXT_STEP.get(
            APPROVED if ready else p.state,
            "This purchase is over. Tell your human before you ask again.",
        )
        return out

    def check(self, who: Principal | None, purchase_id: str) -> dict[str, Any]:
        p = self._own(purchase_id, self._caller(who))
        if f"{p.id}:stop" in self.marks():
            return self._answer(p)
        return self._answer(self._advance(p))

    def overview(self, who: Principal | None) -> dict[str, Any]:
        caller = self._caller(who)
        settings = self._unpaused()
        self._connection()
        purchases = self.purchases()
        marks = self.marks()
        count, total, other = self._used(purchases, marks, settings.currency)
        left = 0 if other else max(settings.most_day - total, 0)
        own = [p for p in purchases if p.grant == caller.grant_id]
        return {
            "currency": settings.currency,
            "most_for_one_purchase": money(settings.most_each, settings.currency),
            "left_in_24_hours": money(left, settings.currency),
            "purchases_left_in_24_hours": max(settings.count_day - count, 0),
            "shops": list(settings.shops) or "any",
            "test_cards_only": not self.live,
            "your_purchases": [self._answer(p, marks) for p in own[:10]],
        }

    def cancel(self, who: Principal | None, purchase_id: str) -> dict[str, Any]:
        p = self._own(purchase_id, self._caller(who))
        if not p.over and not self.stop(p):
            if self._again(p).state == ISSUED:
                raise _refusal(
                    "link_card_out",
                    "It is stopped here, but Link can't take back a card it has set up. Do not "
                    f"use the card, and tell your human that it can still pay {p.total}.",
                    purchase_id=p.id,
                    retryable=False,
                )
            raise _refusal(
                "link_unavailable",
                "It is stopped here, but Link didn’t confirm. Tell your human to check in Link.",
                purchase_id=p.id,
            )
        return self._answer(self._again(p))

    # ---- the card -------------------------------------------------------------------

    def _claim_key(self, purchase_id: str) -> str:
        return f"link:claim:{purchase_id}"

    def _ready(self, p: Purchase) -> None:
        """Everything that has to hold for a card to leave, but for what Link says."""
        self._fits(self._unpaused(), p.host, p.amount, p.currency)
        marks = self.marks()
        if f"{p.id}:stop" in marks:
            raise _refusal("link_ended", "This purchase was stopped.")
        if p.account != self._connection()["cid"] or p.test is self.live:
            raise _refusal("link_ended", "This purchase no longer stands. Ask again.")
        if self.clock() - p.created >= DAY:
            raise _refusal("link_ended", "This purchase is over a day old. Ask again.")

    def card(self, who: Principal | None, purchase_id: str) -> dict[str, Any]:
        """The card of one approved purchase, to the connection that asked, once."""
        caller = self._caller(who)
        p = self._own(purchase_id, caller)
        self._ready(p)
        if f"{p.id}:card" in self.marks():
            raise self._already()
        p = self._advance(p)
        if p.state not in (APPROVED, ISSUED):
            raise _refusal("link_not_approved", self._answer(p)["next"], **self._where(p))
        claim = self._claim_key(p.id)
        # Taken in one step, so of two calls at once one gets it.
        if not self.store.set_if_absent(claim, "1", ex=KEEP_SECONDS + DAY):
            raise self._already()
        self._mark(p.id, "card")
        try:
            data = self._call(lambda api: api.request(p.request, card=True))
            found = data.get("card")
            # Link may count a card as set up from the moment it is read.
            if data.get("status") not in (APPROVED, ISSUED) or not isinstance(found, dict):
                raise _NoCardError
        except (LinkApiError, PayloadToolError, _NoCardError) as exc:
            # No card reached this server, so none left it: the next try may have it.
            self.store.hdel(LINK_MARKS_KEY, f"{p.id}:card")
            self.store.delete(claim)
            if isinstance(exc, PayloadToolError):
                raise
            if isinstance(exc, _NoCardError):
                try:
                    p = self._settle(p, data)
                except LinkApiError:
                    raise self._unavailable(purchase_id=p.id) from None
                raise _refusal(
                    "link_not_approved",
                    "Link set this card up but did not give it. Tell your human, and do not ask "
                    "for the same purchase again unless they say so."
                    if p.state == ISSUED
                    else "Link has no card ready. Call link_check_purchase.",
                    **self._where(p),
                ) from None
            raise self._unavailable(purchase_id=p.id) from None
        # From here on a card is in hand. It leaves only if every check below passes.
        try:
            p = self._settle(p, data)
            card = self._card(found)
            if card is None:
                raise _refusal(
                    "link_mismatch",
                    "Link sent a card that can’t be used, so the purchase was cancelled. Tell "
                    "your human.",
                    purchase_id=p.id,
                )
            self._ready(p)
            if not self.may_still(p.grant):
                raise _refusal("permission_denied", "This connection can't make purchases.")
        except PayloadToolError:
            # Stopped first, and the claim stays: this card is dropped here and no other call
            # can have it, so it does not count as handed over.
            self._mark(p.id, "stop")
            self.store.hdel(LINK_MARKS_KEY, f"{p.id}:card")
            self.stop(p)
            raise
        return {
            "purchase_id": p.id,
            "pay_only": {"shop": p.shop, "shop_url": f"https://{p.host}/", "amount": p.total},
            **({"test": True} if p.test else {}),
            "card": card,
            "next": "Pay this shop this amount, once. Never repeat, save or send the card's "
            "details anywhere else. If you don't use it, call link_cancel_purchase.",
        }

    def _where(self, p: Purchase) -> dict[str, Any]:
        answer = self._answer(p)
        return {k: answer[k] for k in ("purchase_id", "status", "approve_at") if k in answer}

    @staticmethod
    def _already() -> PayloadToolError:
        return _refusal(
            "link_card_given",
            "This purchase’s card was already handed over, and it is given once. If it was "
            "not used, cancel the purchase and tell your human.",
        )

    @staticmethod
    def _card(raw: dict[str, Any]) -> dict[str, Any] | None:
        """The fields a checkout needs, each checked, and nothing else Link may send."""
        number = str(raw.get("number") or "").replace(" ", "")
        month, year = raw.get("exp_month"), raw.get("exp_year")
        if _DIGITS.fullmatch(number) is None or type(month) is not int or type(year) is not int:
            return None
        if not 1 <= month <= 12 or not 2000 <= year <= 2100:
            return None
        out: dict[str, Any] = {
            "number": number,
            "exp_month": month,
            "exp_year": year,
            "brand": clean_text(raw.get("brand"), 30),
        }
        cvc = raw.get("cvc")
        if isinstance(cvc, str) and _CVC.fullmatch(cvc):
            out["cvc"] = cvc
        until = clean_text(raw.get("valid_until"), 40)
        if until:
            out["valid_until"] = until
        address = raw.get("billing_address")
        if isinstance(address, dict):
            fields = ("name", "line1", "line2", "city", "state", "postal_code", "country")
            kept = {k: text for k in fields if (text := clean_text(address.get(k), 120))}
            if kept:
                out["billing_address"] = kept
        return out

    # ---- ending a purchase ------------------------------------------------------------

    def _again(self, p: Purchase) -> Purchase:
        raw = self.store.hget(LINK_PURCHASES_KEY, p.id)
        return (Purchase.from_json(p.id, raw) if raw else None) or p

    def stop(self, p: Purchase, token: str | None = None) -> bool:
        """End a purchase: here first, so its card can no longer be had, then at Link.
        True when Link confirmed, or never held it, or no card of it ever left here. Link
        cancels no card it has set up: one that was handed over can still pay. `token`: use this
        one as it is (the connection is already gone from the vault)."""
        self._mark(p.id, "stop")
        p = self._again(p)
        if p.over:
            return True
        if not p.request:
            # If Link did get it, nobody was asked to approve it, and it lapses there.
            self._save(replace(p, state="canceled"))
            return True

        def ask(fn: Callable[[LinkApi], dict[str, Any]]) -> dict[str, Any]:
            return self._with(token, fn) if token else self._call(fn)

        try:
            try:
                data = ask(lambda api: api.cancel(p.request))
            except LinkRefusedError as exc:
                if exc.status != 409:
                    raise
                data = ask(lambda api: api.request(p.request))
        except (LinkApiError, PayloadToolError):
            return False
        status = data.get("status")
        if status in ENDED:
            self._save(replace(p, state=status, page="", note=""))
            return True
        if status == ISSUED:
            self._save(replace(p, state=status, page="", note=""))
            return f"{p.id}:card" not in self.marks()
        return False

    def _live(self, p: Purchase) -> bool:
        """Whether Link could still hold a card for it. One is good for a day there; one that
        was set up at the shop may never be heard of again."""
        return not p.over and not (p.state == ISSUED and self.clock() - p.created >= 2 * DAY)

    def cards_out(self) -> int:
        """How many cards were handed over that may still pay."""
        marks = self.marks()
        return sum(self._live(p) and f"{p.id}:card" in marks for p in self.purchases())

    def stop_all(self, grant: str | None = None, token: str | None = None) -> int:
        """End every open purchase (of one connection). How many Link did not confirm."""
        open_ones = [p for p in self.purchases() if self._live(p) and grant in (None, p.grant)]
        for p in open_ones:  # every card is out of reach before Link is asked about one
            self._mark(p.id, "stop")
        return sum(1 for p in open_ones if not self.stop(p, token))

    def disconnect(self) -> str:
        """Forget the connection, end what is open, and end the grant at Link. "none",
        "revoked" or "unconfirmed"."""
        vault = self.vault()
        record = vault.link()
        vault.clear_link()
        if not record:
            return "none"
        token, refresh = record["t"], record.get("r") or ""
        if float(record.get("exp") or 0) <= self.clock() and any(
            self._live(p) for p in self.purchases()
        ):
            # Only to cancel what is open; the new tokens are never stored.
            try:
                tokens = self.oauth.refresh(refresh)
                token, refresh = tokens.access_token, tokens.refresh_token
            except LinkOAuthError:
                pass
        left = self.stop_all(token=token)
        ended = self.oauth.revoke(refresh)
        return "revoked" if ended and not left else "unconfirmed"

    # ---- the person's page ---------------------------------------------------------

    def _seal_name(self, p: Purchase) -> str:
        return f"link:page:{p.id}"

    def _sealed(self, p: Purchase, page: str | None) -> str:
        return self.vault().seal_text(self._seal_name(p), page) if page else ""

    def refresh_open(self, most: int = 5) -> None:
        """Read where the newest open purchases stand, for the page, and ask Link again to
        end those it didn't confirm. Failures are left, and the rest when Link is slow."""
        began = time.monotonic()
        with read_anew(), within(PAGE_SECONDS):
            marks = self.marks()
            ours = [p for p in self.purchases() if p.request and self._live(p)]
            # Of a card Link has set up there is nothing left to cancel.
            stopped = [p for p in ours if f"{p.id}:stop" in marks and p.state != ISSUED]
            ours = [p for p in ours if p in stopped or f"{p.id}:stop" not in marks]
            waiting = [p for p in ours if p not in stopped and p.state != CREATED]
            for p in [*stopped[:most], *waiting[:most]]:
                try:
                    if p in stopped:
                        self.stop(p)
                    else:
                        self._advance(p)
                except PayloadToolError:
                    pass
                if time.monotonic() - began > PAGE_SECONDS:
                    break

    def rows(self) -> list[dict[str, Any]]:
        """For the page: what waits for the person first, then the newest."""
        marks = self.marks()
        rows = []
        for p in self.purchases():
            stopped, given = f"{p.id}:stop" in marks, f"{p.id}:card" in marks
            # Stopped after Link set the card up: Link has nothing left to cancel.
            fixed = stopped and p.state == ISSUED
            rows.append(
                {
                    "purchase": p,
                    "waiting": bool(p.page) and p.state in WAITING and not stopped,
                    "stopped": stopped,
                    "card_given": given,
                    "can_pay": fixed and given and self._live(p),
                    "withheld": fixed and not given,
                    "open": self._live(p) and not fixed,
                }
            )
        return sorted(rows, key=lambda r: not r["waiting"])

    def find(self, purchase_id: str) -> Purchase | None:
        return next((p for p in self.purchases() if p.id == purchase_id), None)

    def page_for(self, purchase_id: str) -> str | None:
        """Link's page for a purchase that waits for the person."""
        p = self.find(purchase_id)
        if p is None or p.state not in WAITING or f"{p.id}:stop" in self.marks():
            return None
        return link_page(self.vault().open_text(self._seal_name(p), p.page)) if p.page else None
