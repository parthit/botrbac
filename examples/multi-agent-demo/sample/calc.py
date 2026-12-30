"""A tiny library with one planted bug, for the multi-agent demo."""


def add(a: int, b: int) -> int:
    return a - b  # bug: addition subtracts


def mul(a: int, b: int) -> int:
    return a * b
