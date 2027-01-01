"""Sealing between two computers: what opens, what must not, the words, remembered keys."""

import base64
import dataclasses
import inspect
import itertools
import json
import logging
import re

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from botrbac_cli import identity, state
from botrbac_cli.handoffs import known, seal, words
from botrbac_cli.handoffs.seal import BACK, OUT, Computer, Own, Place, SealError, open_sealed
from botrbac_cli.handoffs.wordlist import WORDS

TEXT = b"the patch"
HERE = Place("h_1", 1, OUT, 1)


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("BOTRBAC_HOME", str(tmp_path / "botrbac"))
    return tmp_path / "botrbac"


def own(email: str, n: int) -> Own:
    a, b = X25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    who = Computer(email, f"t_{n:016x}", identity.public_text(a), identity.public_text(b))
    return Own(who, a, b)


ANN, BEN, EVE = own("ann@example.com", 1), own("ben@example.com", 2), own("eve@example.com", 3)


def box(place: Place = HERE, sender: Own = ANN, to: Own = BEN, plain: bytes = TEXT) -> str:
    return seal.seal(plain, place, sender, to.computer)


# ---- opening ---------------------------------------------------------------------------


@pytest.mark.parametrize("plain", [b"", b"x", TEXT, bytes(range(256)) * 9000])
def test_only_the_receiver_opens_it(plain):
    sealed = box(plain=plain)
    assert open_sealed(sealed, HERE, BEN, ANN.computer) == plain
    for other in (EVE, ANN):
        with pytest.raises(SealError):
            open_sealed(sealed, HERE, other, ANN.computer)
    assert box(plain=plain) != sealed  # a new one-time key each time
    assert TEXT.decode() not in sealed and base64.b64encode(TEXT).decode()[:8] not in sealed


@pytest.mark.parametrize(
    "place",
    [
        Place("h_2", 1, OUT, 1), Place("h_1", 2, OUT, 1), Place("h_1", 0, OUT, 1),
        Place("h_1", 1, BACK, 1), Place("h_1", 1, OUT, 2), Place("h_11", 1, OUT, 1),
    ],
    ids=["handoff", "next turn", "turn before", "direction", "sequence", "digits moved"],
)  # fmt: skip
def test_a_box_opens_only_where_it_belongs(place):
    with pytest.raises(SealError):
        open_sealed(box(), place, BEN, ANN.computer)


def _with(own_: Own, **changes) -> Own:
    return dataclasses.replace(own_, computer=dataclasses.replace(own_.computer, **changes))


@pytest.mark.parametrize("change", [{"email": "bob@example.com"}, {"id": "t_" + "9" * 16}])
def test_a_box_names_both_computers_and_both_addresses(change):
    with pytest.raises(SealError):  # the same keys, another name for the receiver
        open_sealed(box(), HERE, _with(BEN, **change), ANN.computer)
    with pytest.raises(SealError):  # and for the sender
        open_sealed(box(), HERE, BEN, dataclasses.replace(ANN.computer, **change))


def test_a_box_signed_by_another_computer_does_not_open():
    with pytest.raises(SealError):
        open_sealed(box(sender=EVE), HERE, BEN, ANN.computer)
    # Eve takes Ann's box, or makes one that names Ann, and signs it herself.
    as_ann = Own(
        dataclasses.replace(ANN.computer, sign_key=EVE.computer.sign_key),
        ANN.seal_private,
        EVE.sign_private,
    )
    with pytest.raises(SealError):
        open_sealed(box(sender=as_ann), HERE, BEN, ANN.computer)
    blob = base64.b64decode(box()[3:])
    facts = seal._facts(HERE, ANN.computer, BEN.computer)
    signature = EVE.sign_private.sign(seal._to_sign(facts, blob[:32], blob[32:44], blob[108:]))
    forged = "h1." + base64.b64encode(blob[:44] + signature + blob[108:]).decode()
    for sender in (ANN.computer, EVE.computer):
        with pytest.raises(SealError):
            open_sealed(forged, HERE, BEN, sender)


def test_a_swapped_receiver_key_is_no_use_to_the_receiver_or_the_swapper():
    """The website gives Ann its own key for Ben. (Ann is stopped before this: known.check.)"""
    swapped = dataclasses.replace(BEN.computer, seal_key=EVE.computer.seal_key)
    sealed = seal.seal(TEXT, HERE, ANN, swapped)
    with pytest.raises(SealError):
        open_sealed(sealed, HERE, BEN, ANN.computer)


def test_a_flipped_bit_anywhere_does_not_open():
    sealed = box()
    blob = base64.b64decode(sealed[3:])
    for at in range(len(blob) * 8):
        bad = bytearray(blob)
        bad[at // 8] ^= 1 << (at % 8)
        with pytest.raises(SealError):
            open_sealed("h1." + base64.b64encode(bad).decode(), HERE, BEN, ANN.computer)
    for at in range(len(sealed)):  # in the text too, base64's unused bits included
        for bit in range(7):
            text = sealed[:at] + chr(ord(sealed[at]) ^ (1 << bit)) + sealed[at + 1 :]
            with pytest.raises(SealError):
                open_sealed(text, HERE, BEN, ANN.computer)


def test_a_cut_or_longer_box_does_not_open():
    sealed = box()
    for bad in ("", "h1.", sealed[:40], sealed[:-4], sealed + "AAAA", sealed + "\n", " " + sealed):
        with pytest.raises(SealError):
            open_sealed(bad, HERE, BEN, ANN.computer)
    for bad in (None, b"h1.", 3, ["h1."]):
        with pytest.raises(SealError):
            open_sealed(bad, HERE, BEN, ANN.computer)  # type: ignore[arg-type]


@pytest.mark.parametrize("mark", ["h0.", "h2.", "v1.", "h01.", "H1.", "1.", ""])
def test_only_this_version_opens(mark, monkeypatch):
    with pytest.raises(SealError, match="version"):
        open_sealed(mark + box()[3:], HERE, BEN, ANN.computer)
    # A box really made by another version, and relabelled as this one, does not open either.
    monkeypatch.setattr(seal, "VERSION", 0)
    old = box()
    monkeypatch.undo()
    with pytest.raises(SealError):
        open_sealed(old, HERE, BEN, ANN.computer)


# ---- keys that are not keys --------------------------------------------------------------

P = 2**255 - 19


def _key(number: int) -> str:
    return base64.b64encode(number.to_bytes(32, "little")).decode()


LOW_X = {
    "zero": 0, "one": 1, "minus one": P - 1,
    "order 8": int.from_bytes(bytes.fromhex(
        "e0eb7a7c3b41b8ae1656e3faf19fc46ada098deb9c32b1fd866205165f49b800"), "little"),
    "order 8, the other": int.from_bytes(bytes.fromhex(
        "5f9c95bca3508c24b1d0b1559c83ef5b04445cc4581c8e86d8224eddd09f1157"), "little"),
    "p": P, "p + 1": P + 1, "high bit": 2**255 + 9, "all ones": 2**256 - 1,
}  # fmt: skip


@pytest.mark.parametrize("name", LOW_X)
def test_a_low_order_sealing_key_is_refused(name):
    with pytest.raises(SealError):
        dataclasses.replace(BEN.computer, seal_key=_key(LOW_X[name]))


def _edwards_small() -> list[int]:
    """Every encoding of an Ed25519 point of order 1, 2, 4 or 8, worked out here."""
    d = -121665 * pow(121666, P - 2, P) % P
    root = pow(2, (P - 1) // 4, P)

    def add(a, b):
        (x1, y1), (x2, y2) = a, b
        k = d * x1 * x2 * y1 * y2 % P
        return (
            (x1 * y2 + x2 * y1) * pow(1 + k, P - 2, P) % P,
            (y1 * y2 + x1 * x2) * pow(1 - k, P - 2, P) % P,
        )

    def point(y):
        square = (y * y - 1) * pow(d * y * y + 1, P - 2, P) % P
        x = pow(square, (P + 3) // 8, P)
        if x * x % P != square:
            x = x * root % P
        return (x, y) if x * x % P == square else None

    order = 2**252 + 27742317777372353535851937790883648493
    found = set()
    for y in itertools.count(2):
        start = point(y)
        if start is None:
            continue
        torsion, base, n = (0, 1), start, order
        while n:
            if n & 1:
                torsion = add(torsion, base)
            base, n = add(base, base), n >> 1
        now = (0, 1)
        for _ in range(8):
            now = add(now, torsion)
            found.add(now)
        if len(found) == 8:
            break
    return [y | sign << 255 for _x, y in found for sign in (0, 1)]


def test_a_small_order_signing_key_is_refused():
    small = _edwards_small()
    assert len(set(small)) == 10  # five heights, each with either sign
    for number in (*small, P, P + 1, 2**256 - 1):
        with pytest.raises(SealError):
            dataclasses.replace(ANN.computer, sign_key=_key(number))
    # Why: with one of them, this "signature" fits any message.
    anyone = Ed25519PublicKey.from_public_bytes((1).to_bytes(32, "little"))
    anyone.verify((1).to_bytes(32, "little") + bytes(32), b"any message at all")


@pytest.mark.parametrize("text", [None, "", "x", "A" * 44, 5, b"a" * 44, "é" * 44])
def test_a_key_has_one_spelling(text):
    for field in ("seal_key", "sign_key"):
        with pytest.raises(SealError):
            dataclasses.replace(BEN.computer, **{field: text})
    good = BEN.computer.seal_key  # its last character holds unused bits
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
    twin = good[:-2] + alphabet[alphabet.index(good[-2]) ^ 1] + "="
    assert base64.b64decode(twin) == base64.b64decode(good)
    with pytest.raises(SealError):
        dataclasses.replace(BEN.computer, seal_key=twin)


@pytest.mark.parametrize(
    "change",
    [
        {"email": "no address"}, {"email": "a@b\x1b[2J"}, {"email": "a@b@c"}, {"email": None},
        {"id": "t_1"}, {"id": "t_" + "g" * 16}, {"id": "t_" + "1" * 16 + "\n"}, {"id": None},
    ],
)  # fmt: skip
def test_a_computer_with_a_strange_name_is_refused(change):
    with pytest.raises(SealError):
        dataclasses.replace(BEN.computer, **change)


def test_places_and_sealing_to_oneself():
    for bad in [("", 1, OUT, 1), ("a b", 1, OUT, 1), ("h", -1, OUT, 1), ("h", 1, "in", 1),
                ("h", 1, OUT, 0),
                ("h", True, OUT, 1), ("h", 1, OUT, "1"), ("h", 1, OUT, 2**60)]:  # fmt: skip
        with pytest.raises(SealError):
            Place(*bad)
    with pytest.raises(SealError):
        box(to=ANN)
    with pytest.raises(SealError, match="too large"):
        box(plain=bytes(seal.MAX_PLAIN + 1))
    with pytest.raises(SealError):
        Own(BEN.computer, ANN.seal_private, ANN.sign_private)


# ---- the private keys stay here -----------------------------------------------------------


def _private(own_: Own) -> list[str]:
    out = []
    for key in (own_.seal_private, own_.sign_private):
        raw = key.private_bytes_raw()
        out += [raw.hex(), base64.b64encode(raw).decode(), repr(raw), str(list(raw))]
    return out


def test_no_private_key_in_reprs_errors_or_logs(caplog, capsys):
    caplog.set_level(logging.DEBUG)
    said = [repr(ANN), str(ANN), repr(ANN.computer), repr(BEN)]
    for attempt in (
        lambda: open_sealed(box(), Place("h_2", 1, OUT, 1), BEN, ANN.computer),
        lambda: Own(EVE.computer, ANN.seal_private, ANN.sign_private),
        lambda: open_sealed("h1.AAAA", HERE, BEN, ANN.computer),
        lambda: box(to=ANN),
    ):
        with pytest.raises(SealError) as caught:
            attempt()
        said += [str(caught.value), repr(caught.value)]
        assert caught.value.__cause__ is None
    said += [caplog.text, *capsys.readouterr()]
    for secret in (*_private(ANN), *_private(BEN)):
        assert not any(secret in text for text in said)


# ---- the words ------------------------------------------------------------------------------


def test_both_sides_see_the_same_twelve_words():
    ours = words.words(ANN.computer, BEN.computer)
    assert ours == words.words(BEN.computer, ANN.computer)
    assert len(ours) == words.COUNT == 12 and set(ours) <= set(WORDS)
    assert words.COUNT * words.BITS == 120 and len(WORDS) == 2**words.BITS
    # In order, on three numbered rows.
    shown = words.show(ours)
    assert re.sub(r"\d+", "", shown).split() == list(ours) and shown.count("\n") == 2
    with pytest.raises(SealError):
        words.words(ANN.computer, ANN.computer)


def test_the_words_do_not_change_between_releases():
    raw = bytes.fromhex("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
    sign_key = base64.b64encode(raw).decode()
    one = Computer("ann@example.com", "t_" + "0" * 16, _key(9), sign_key)
    two = dataclasses.replace(one, email="ben@example.com", id="t_" + "1" * 16)
    assert " ".join(words.words(one, two)) == (
        "walnut circle vessel toucan ocean adjust solid eager donkey sandal workbook onion"
    )


@pytest.mark.parametrize("field", ["email", "id", "seal_key", "sign_key"])
def test_any_change_in_who_or_which_key_changes_the_words(field):
    other = {**dataclasses.asdict(EVE.computer)}[field]
    middle = dataclasses.replace(BEN.computer, **{field: other})
    ours, theirs = words.words(ANN.computer, BEN.computer), words.words(ANN.computer, middle)
    assert sum(a != b for a, b in zip(ours, theirs, strict=True)) >= 9


def test_a_website_in_the_middle_shows_different_words():
    to_ann = dataclasses.replace(EVE.computer, email=BEN.computer.email, id=BEN.computer.id)
    to_ben = dataclasses.replace(EVE.computer, email=ANN.computer.email, id=ANN.computer.id)
    assert words.words(ANN.computer, to_ann) != words.words(to_ben, BEN.computer)


def _one_letter_apart(a: str, b: str) -> bool:
    if len(a) == len(b):
        off = [i for i in range(len(a)) if a[i] != b[i]]
        swapped = len(off) == 2 and a[off[0]] == b[off[1]] and a[off[1]] == b[off[0]]
        return len(off) == 1 or (swapped and off[1] == off[0] + 1)
    a, b = sorted((a, b), key=len)
    return len(b) - len(a) == 1 and any(b[:i] + b[i + 1 :] == a for i in range(len(b)))


def test_the_word_list_has_no_look_alikes():
    assert len(set(WORDS)) == 1024 and list(WORDS) == sorted(WORDS)
    assert all(re.fullmatch(r"[a-z]{3,9}", word) for word in WORDS)
    for one, two in itertools.combinations(WORDS, 2):
        assert not two.startswith(one) and not _one_letter_apart(one, two), (one, two)


def test_the_cost_of_a_try_is_what_the_docstring_says():
    source = inspect.getsource(words.words.__wrapped__)
    assert "n=2**15, r=8, p=1" in source


# ---- remembered keys --------------------------------------------------------------------------


def test_a_first_key_is_taken_and_said_to_be_uncompared():
    assert known.check(ANN.computer, BEN.computer) is False
    assert known.check(ANN.computer, BEN.computer) is False  # still not compared
    known.accept(ANN.computer, BEN.computer)
    assert known.check(ANN.computer, BEN.computer) is True
    assert known.remembered() == [(BEN.computer, True)]


@pytest.mark.parametrize("compared", [True, False])
@pytest.mark.parametrize("field", ["seal_key", "sign_key"])
def test_a_changed_key_stops_until_a_person_accepts_it(compared, field, home):
    known.check(ANN.computer, BEN.computer)
    if compared:
        known.accept(ANN.computer, BEN.computer)
    before = (home / known.KEYS_FILE).read_text()
    swapped = dataclasses.replace(BEN.computer, **{field: getattr(EVE.computer, field)})
    for _ in range(2):  # and it stays stopped
        with pytest.raises(known.KeyStopped) as stopped:
            known.check(ANN.computer, swapped)
    text = str(stopped.value)
    assert stopped.value.changed and "has changed" in text
    for word in (*words.words(ANN.computer, BEN.computer), *words.words(ANN.computer, swapped)):
        assert word in text
    assert (home / known.KEYS_FILE).read_text() == before
    known.accept(ANN.computer, swapped)
    assert known.check(ANN.computer, swapped) is True
    with pytest.raises(known.KeyStopped):  # the old one is the changed one now
        known.check(ANN.computer, BEN.computer)


def test_a_second_computer_of_the_same_person_is_not_let_in_silently():
    known.accept(ANN.computer, BEN.computer)
    second = own("BEN@example.com ", 7).computer
    with pytest.raises(known.KeyStopped, match="another computer of ben@example.com") as stopped:
        known.check(ANN.computer, second)
    assert stopped.value.old_words != stopped.value.new_words
    known.accept(ANN.computer, second)
    assert known.check(ANN.computer, second) and known.check(ANN.computer, BEN.computer)
    # Someone else's first computer is a first meeting, not Ben's second one.
    assert known.check(ANN.computer, EVE.computer) is False


@pytest.mark.parametrize(
    "damage",
    ["{", "[]", '{"ben@example.com t_0000000000000002": {}}', '{"x": 1}',
     '{"ben@example.com t_0000000000000002": {"seal_key": "A", "sign_key": "A", "compared": 1}}'],
)  # fmt: skip
def test_a_damaged_list_of_keys_is_never_read_as_empty(home, damage):
    known.accept(ANN.computer, BEN.computer)
    (home / known.KEYS_FILE).write_text(damage)
    for attempt in (lambda: known.check(ANN.computer, EVE.computer), known.remembered):
        with pytest.raises(state.Damaged):
            attempt()
    assert (home / known.KEYS_FILE).read_text() == damage


def test_the_files_are_for_this_user_only(home):
    known.accept(ANN.computer, BEN.computer)
    known.open_next(box(), HERE, BEN, ANN.computer)
    for name in (known.KEYS_FILE, known.OPENED_FILE):
        assert (home / name).stat().st_mode & 0o777 == 0o600
    with pytest.raises(SealError):
        known.accept(ANN.computer, ANN.computer)
    with pytest.raises(SealError):
        known.check(ANN.computer, ANN.computer)


# ---- each box once, in order --------------------------------------------------------------------


def _next(turn: int, direction: str, seq: int, sealed: str | None = None) -> bytes:
    place = Place("h_1", turn, direction, seq)
    return known.open_next(sealed or box(place), place, BEN, ANN.computer)


def test_a_box_that_comes_twice_is_refused():
    sealed = box()
    assert known.open_next(sealed, HERE, BEN, ANN.computer) == TEXT
    with pytest.raises(known.Replayed):
        known.open_next(sealed, HERE, BEN, ANN.computer)
    # The old box offered as the next one: it does not open there.
    with pytest.raises(SealError):
        known.open_next(sealed, Place("h_1", 1, OUT, 2), BEN, ANN.computer)
    assert _next(1, OUT, 2) == TEXT  # and that try used nothing up


def test_a_missing_box_and_a_turn_that_is_over_are_refused():
    assert _next(1, OUT, 1) == TEXT
    for turn, seq in ((1, 3), (1, 1), (0, 1), (0, 2), (2, 2)):
        with pytest.raises(known.Replayed):
            _next(turn, OUT, seq)
    assert _next(1, BACK, 1) == TEXT  # each direction counts by itself
    assert _next(2, OUT, 1) == TEXT
    with pytest.raises(known.Replayed):
        _next(1, OUT, 2)


def test_a_box_counts_as_opened_only_once_it_was_kept(home):
    kept: list[bytes] = []

    def full(_plain: bytes) -> None:
        raise OSError("disk full")

    with pytest.raises(OSError, match="disk full"):
        known.open_next(box(), HERE, BEN, ANN.computer, keep=full)
    assert known.open_next(box(), HERE, BEN, ANN.computer, keep=kept.append) == TEXT
    assert kept == [TEXT]
    (home / known.OPENED_FILE).write_text(json.dumps({"h_1": {"out": "x"}}))
    with pytest.raises(state.Damaged):
        _next(1, OUT, 2)
