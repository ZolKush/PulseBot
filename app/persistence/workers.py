"""Wait for workers even if shutdown cancels their caller repeatedly."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import ParamSpec, TypeVar

P = ParamSpec("P")
T = TypeVar("T")


async def run_worker(operation: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> T:
    return await await_completion(asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs)))


async def await_completion(task: asyncio.Future[T]) -> T:
    """Keep shared work alive, then propagate a failure or the caller's cancellation."""
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
        task.result()
        raise
