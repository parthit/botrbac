"""The words two people compare, to know that the keys their computers hold are really theirs.

The website hands each computer the other's keys, so it could hand out its own and sit in the
middle. Both computers work out the same words from both computers' addresses, ids and public
keys (the sealing key and the signing key: a swapped one of either changes the words). If the
words on the two screens are the same, nobody is in the middle.

**How many.** A website in the middle shows Ann the words of (Ann, its key 1) and Ben those of
(its key 2, Ben). It may choose both of its keys, so it does not have to hit one given set of
words: it makes many of each and waits for any two that are alike. That takes about the square
root of what the words allow, all of it offline, before anyone compares. With words from this
list of 1024 (10 bits each):

- 6 words are 60 bits: about 2^30 tries on each side. One graphics card does that in days even
  with the slow hash below, and in seconds without it. Too few.
- 12 words are 120 bits: about 2^60 tries on each side, 2^61 in all.

So there are 12. Each try costs one run of scrypt with N = 2^15 and r = 8 (32 MB, a tenth of a
second on a laptop). At 10,000 a second, which is more than one graphics card does, 2^61 runs
are over seven million card-years. The addresses and ids go in as well, so work done against
one pair of people is worth nothing against another.

It holds only for people who compare all twelve, over something the website does not run (in
person, or a call).
"""

import functools
import json

from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from .seal import Computer, SealError
from .wordlist import WORDS

COUNT = 12
BITS = 10  # a word: the list holds 1024
LABEL = b"botrbac handoff words v1"
_BYTES = (COUNT * BITS + 7) // 8


@functools.lru_cache(maxsize=256)
def words(one: Computer, other: Computer) -> tuple[str, ...]:
    """The twelve words for two computers: the same whichever comes first."""
    if one == other or one.id == other.id:
        raise SealError("a computer has no words with itself")
    both = json.dumps(sorted([one.facts(), other.facts()]), separators=(",", ":")).encode()
    number = int.from_bytes(
        Scrypt(salt=LABEL, length=_BYTES, n=2**15, r=8, p=1).derive(both), "big"
    )
    number >>= _BYTES * 8 - COUNT * BITS
    return tuple(WORDS[(number >> (BITS * i)) % len(WORDS)] for i in reversed(range(COUNT)))


def show(chosen: tuple[str, ...], indent: str = "  ") -> str:
    """The words in rows of four, numbered at the start of each row, to read out loud."""
    rows = [chosen[i : i + 4] for i in range(0, len(chosen), 4)]
    return "\n".join(
        f"{indent}{i * 4 + 1:>2}  " + "  ".join(f"{word:<9}" for word in row).rstrip()
        for i, row in enumerate(rows)
    )
