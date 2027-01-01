"""A turn owns its connections. Its sub-agents share them, other turns on the same event loop do not."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any
from weakref import WeakKeyDictionary

import httpx


@dataclass
class _Clients:
    http: httpx.AsyncClient | None = None
    anthropic: dict[tuple[str, str, float], Any] = field(default_factory=dict, repr=False)

    async def close_anthropic(self) -> None:
        clients, self.anthropic = self.anthropic, {}
        for client in clients.values():
            with suppress(Exception):          # one SDK's cleanup must not replace the turn's result or skip another client
                await client.close()

    async def close(self) -> None:
        try:
            await self.close_anthropic()
        finally:
            client, self.http = self.http, None
            if client is not None:
                with suppress(Exception):
                    await client.aclose()


_current: ContextVar[tuple[asyncio.AbstractEventLoop, _Clients] | None] = ContextVar("koda_clients", default=None)
# Model calls made outside an agent turn retain the original loop lifetime.
_standalone: WeakKeyDictionary[asyncio.AbstractEventLoop, _Clients] = WeakKeyDictionary()


def clients() -> _Clients:
    loop = asyncio.get_running_loop()
    if (owned := _current.get()) and owned[0] is loop:
        return owned[1]
    if loop not in _standalone:
        for older in list(_standalone):
            if older.is_closed():
                _standalone.pop(older, None)
        _standalone[loop] = _Clients()
    return _standalone[loop]


async def close_connections() -> None:
    await clients().close()


@asynccontextmanager
async def connections():
    owned = _Clients()
    token = _current.set((asyncio.get_running_loop(), owned))
    try:
        yield
    finally:
        _current.reset(token)
        await owned.close()
