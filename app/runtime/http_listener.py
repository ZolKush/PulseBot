"""Bounded HTTP/1 listener for application endpoints behind a reverse proxy."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable

import h11

from .logging import logger

Response = tuple[int, bytes, bytes]


class HTTPError(Exception):
    def __init__(self, status: int) -> None:
        self.status = status


class HTTPListener:
    def __init__(
        self,
        route: Callable[[h11.Request, bytes], Awaitable[Response]],
        *,
        body_limit: int,
        headers: tuple[tuple[bytes, bytes], ...] = (),
    ) -> None:
        self._handler = route
        self._body_limit = body_limit
        self._headers = headers
        self._listener: asyncio.AbstractServer | None = None
        self._active: set[asyncio.Task] = set()

    async def start(self, host: str, port: int) -> None:
        self._listener = await asyncio.start_server(self._accept, host, port, limit=16384)

    def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._listener is None or len(self._active) >= 64:
            writer.close()
            return
        task = asyncio.create_task(self._serve(reader, writer))
        self._active.add(task)
        task.add_done_callback(self._active.discard)

    async def close(self) -> None:
        listener, self._listener = self._listener, None
        if listener is not None:
            listener.close()
        tasks = tuple(self._active)
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=3)
            for task in pending:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        if listener is not None:
            await listener.wait_closed()

    async def _read(self, reader: asyncio.StreamReader, protocol: h11.Connection) -> tuple[h11.Request, bytes]:
        request = None
        body = bytearray()
        while True:
            event = protocol.next_event()
            if event is h11.NEED_DATA:
                protocol.receive_data(await reader.read(4096))
            elif isinstance(event, h11.Request):
                request = event
                if len(request.target) > 1024:
                    raise HTTPError(414)
            elif isinstance(event, h11.Data):
                if len(body) + len(event.data) > self._body_limit:
                    raise HTTPError(413)
                body.extend(event.data)
            elif isinstance(event, h11.EndOfMessage) and request is not None:
                return request, bytes(body)
            else:
                raise HTTPError(400)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        protocol = h11.Connection(h11.SERVER, max_incomplete_event_size=8192)
        request = None
        try:
            try:
                request, body = await asyncio.wait_for(self._read(reader, protocol), timeout=8)
                status, mime, content = await self._handler(request, body)
            except HTTPError as exc:
                status, mime, content = exc.status, b"application/json", b"{}"
            except (h11.RemoteProtocolError, asyncio.TimeoutError, ConnectionError):
                status, mime, content = 400, b"application/json", b"{}"
            except Exception:
                logger.error("Application HTTP request failed", extra={"action": "http_request_failed"})
                status, mime, content = 503, b"application/json", b"{}"
            headers = [
                (b"content-type", mime),
                (b"content-length", str(len(content)).encode()),
                (b"connection", b"close"),
                (b"cache-control", b"no-store"),
                (b"referrer-policy", b"strict-origin"),
                (b"x-content-type-options", b"nosniff"),
                *self._headers,
            ]
            writer.write(protocol.send(h11.Response(status_code=status, headers=headers)))
            if request is None or request.method != b"HEAD":
                writer.write(protocol.send(h11.Data(data=content)))
            writer.write(protocol.send(h11.EndOfMessage()))
            await asyncio.wait_for(writer.drain(), timeout=2)
        except (h11.ProtocolError, ConnectionError, asyncio.TimeoutError):
            pass
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()
