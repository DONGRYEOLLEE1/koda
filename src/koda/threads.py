"""Work beside the event loop that must not keep koda from ending."""
from __future__ import annotations

import asyncio
import threading
from contextvars import copy_context


async def in_thread(fn, *args):
    """Runs fn in a daemon thread. A question to a person can stay open for ever, and a worker of asyncio's pool would keep koda from exiting."""
    loop = asyncio.get_running_loop()
    future = loop.create_future()

    def settle(value, error):
        if not future.done():
            future.set_exception(error) if error else future.set_result(value)

    def work():
        value, error = None, None
        try:
            value = fn(*args)
        except BaseException as e:  # noqa: BLE001
            error = e
        try:
            loop.call_soon_threadsafe(settle, value, error)
        except RuntimeError:
            pass        # the turn is over and its loop is closed

    threading.Thread(target=copy_context().run, args=(work,), daemon=True, name="koda-approval").start()
    return await future
