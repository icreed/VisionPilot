"""Breached-password check without sending the password anywhere.

K-anonymity shape, like the Have I Been Pwned range API: the password is hashed with SHA-1, the
first five hex characters are the *prefix* and the rest the *suffix*. A ``RangeProvider`` returns
every known suffix for a prefix, and the match happens here. Only a prefix would ever need to
leave the process, and the built-in provider reads an offline list file so nothing does.

``BREACHED_PASSWORD_FILE`` is a text file of SHA-1 hex digests, one per line, optionally followed
by ``:count`` (the HIBP download format). It is indexed into memory on first use, in a worker
thread so the event loop keeps serving, and never twice at once. The full HIBP list needs several
GB of RAM per worker; use a filtered or truncated list if that is too much. Tests inject a
fake provider on ``app.state.breached_password_checker``.

The check fails open: an unreadable list is logged and does not block sign-up. The flag
``feature.breached_password_check`` is off by default.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections import defaultdict
from pathlib import Path
from typing import Protocol

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_settings
from .flags import EvalContext

log = logging.getLogger(__name__)

PREFIX_LEN = 5
MESSAGE = "That password appears in a list of breached passwords. Choose a different one."


class RangeProvider(Protocol):
    async def suffixes(self, prefix: str) -> set[str]: ...


class FileRangeProvider:
    """Offline list indexed by prefix on first use."""

    def __init__(self, path: str) -> None:
        self._path = path
        self._index: dict[str, set[str]] | None = None
        self._lock = asyncio.Lock()

    def _load(self) -> dict[str, set[str]]:
        index: dict[str, set[str]] = defaultdict(set)
        with Path(self._path).open(encoding="ascii", errors="ignore") as handle:
            for line in handle:
                digest = line.strip().split(":", 1)[0].upper()
                if len(digest) == 40:
                    index[digest[:PREFIX_LEN]].add(digest[PREFIX_LEN:])
        return index

    async def suffixes(self, prefix: str) -> set[str]:
        if self._index is None:
            async with self._lock:
                if self._index is None:
                    self._index = await asyncio.to_thread(self._load)
        return self._index.get(prefix, set())


class StaticRangeProvider:
    """In-memory provider for tests: built from plaintext passwords."""

    def __init__(self, passwords: list[str]) -> None:
        self._index: dict[str, set[str]] = defaultdict(set)
        for password in passwords:
            digest = sha1_hex(password)
            self._index[digest[:PREFIX_LEN]].add(digest[PREFIX_LEN:])

    async def suffixes(self, prefix: str) -> set[str]:
        return self._index.get(prefix, set())


def sha1_hex(password: str) -> str:
    # SHA-1 is the list's key format (k-anonymity lookup), not a password storage hash.
    return hashlib.sha1(password.encode("utf-8"), usedforsecurity=False).hexdigest().upper()


async def is_breached(provider: RangeProvider, password: str) -> bool:
    digest = sha1_hex(password)
    return digest[PREFIX_LEN:] in await provider.suffixes(digest[:PREFIX_LEN])


def _provider(request: Request) -> RangeProvider | None:
    state = request.app.state
    provider = getattr(state, "breached_password_checker", None)
    if provider is None:
        path = get_settings().BREACHED_PASSWORD_FILE
        if not path:
            return None
        provider = FileRangeProvider(path)
        state.breached_password_checker = provider
    return provider  # type: ignore[no-any-return]


async def breached_problem(request: Request, session: AsyncSession, password: str) -> str | None:
    """A user-facing message when the password is on the list, else None."""
    if not await request.app.state.flags.is_enabled(
        session, "feature.breached_password_check", EvalContext()
    ):
        return None
    provider = _provider(request)
    if provider is None:
        return None
    try:
        return MESSAGE if await is_breached(provider, password) else None
    except OSError as exc:
        log.error("breached password list unreadable: %s", type(exc).__name__)
        return None
