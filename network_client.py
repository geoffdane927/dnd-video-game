from __future__ import annotations

import asyncio
import json
import os
import queue
import threading
import time
from typing import Any

import websockets


class NetworkClient:
    """Small thread-safe bridge between the Pygame UI thread and asyncio WebSockets."""

    def __init__(self, url: str, token: str, name: str = "Dungeon Master"):
        self.url = url
        self.token = token
        self.name = name
        self.incoming: queue.Queue[dict[str, Any]] = queue.Queue()
        self._thread = threading.Thread(target=self._thread_main, daemon=True)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._outgoing: asyncio.Queue[dict[str, Any] | None] | None = None
        self._ws = None
        self._async_stop: asyncio.Event | None = None
        self._stop = threading.Event()
        self.connected = threading.Event()
        self.started = False

    @classmethod
    def from_environment(cls):
        url = os.getenv("DND_SERVER_URL", "").strip()
        token = os.getenv("DND_DM_TOKEN", "").strip()
        if not url or not token:
            return None
        return cls(url, token)

    def start(self):
        if not self.started:
            self.started = True
            self._thread.start()

    def send(self, message: dict[str, Any]):
        if self._loop and self._outgoing and self.connected.is_set():
            self._loop.call_soon_threadsafe(self._outgoing.put_nowait, message)

    def poll(self, limit: int = 200) -> list[dict[str, Any]]:
        messages = []
        for _ in range(limit):
            try:
                messages.append(self.incoming.get_nowait())
            except queue.Empty:
                break
        return messages

    def close(self):
        self._stop.set()
        if self._loop and self._async_stop:
            self._loop.call_soon_threadsafe(self._async_stop.set)
        if self._loop and self._ws:
            asyncio.run_coroutine_threadsafe(self._ws.close(), self._loop)
        if self.started:
            self._thread.join(timeout=2.0)

    async def _wait_retry(self, delay: float) -> bool:
        if self._async_stop is None:
            return self._stop.is_set()
        try:
            await asyncio.wait_for(self._async_stop.wait(), timeout=delay)
        except asyncio.TimeoutError:
            pass
        return self._stop.is_set()

    def _thread_main(self):
        try:
            asyncio.run(self._run())
        except Exception as exc:
            self.connected.clear()
            self.incoming.put({
                "type": "connection_status", "connected": False,
                "message": f"Networking thread stopped: {exc}",
            })

    def _discard_pending_messages(self):
        """Drop commands from an old connection instead of replaying them after reconnect."""
        if self._outgoing is None:
            return
        while True:
            try:
                self._outgoing.get_nowait()
            except asyncio.QueueEmpty:
                break

    async def _run(self):
        self._loop = asyncio.get_running_loop()
        self._outgoing = asyncio.Queue()
        self._async_stop = asyncio.Event()
        delay = 1.0
        while not self._stop.is_set():
            try:
                async with websockets.connect(
                    self.url, open_timeout=8, close_timeout=2,
                    ping_interval=20, ping_timeout=20, max_size=8 * 1024 * 1024
                ) as ws:
                    # A command queued just before a disconnect must never execute
                    # unexpectedly in a later session after the user has reconnected.
                    self._discard_pending_messages()
                    self._ws = ws
                    await ws.send(json.dumps({
                        "type": "hello", "role": "dm",
                        "name": self.name, "token": self.token
                    }))
                    raw = await asyncio.wait_for(ws.recv(), timeout=10)
                    welcome = json.loads(raw)
                    self.incoming.put(welcome)
                    if welcome.get("type") != "welcome":
                        raise RuntimeError(welcome.get("message", "DM authentication failed"))
                    self.connected.set()
                    delay = 1.0

                    async def reader():
                        async for raw_message in ws:
                            try:
                                self.incoming.put(json.loads(raw_message))
                            except json.JSONDecodeError:
                                self.incoming.put({"type": "error", "message": "Server sent invalid JSON"})

                    async def writer():
                        while not self._stop.is_set():
                            message = await self._outgoing.get()
                            if message is None:
                                return
                            await ws.send(json.dumps(message, separators=(",", ":")))

                    read_task = asyncio.create_task(reader())
                    write_task = asyncio.create_task(writer())
                    done, pending = await asyncio.wait(
                        (read_task, write_task), return_when=asyncio.FIRST_COMPLETED
                    )
                    for task in pending:
                        task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                    for task in done:
                        error = task.exception()
                        if error:
                            raise error
                    if not self._stop.is_set():
                        if await self._wait_retry(delay):
                            break
                        delay = min(delay * 2.0, 15.0)
            except Exception as exc:
                self.connected.clear()
                self.incoming.put({"type": "connection_status", "connected": False, "message": str(exc)})
                if await self._wait_retry(delay):
                    break
                delay = min(delay * 2.0, 15.0)
            finally:
                self.connected.clear()
                self._ws = None
        self.incoming.put({"type": "connection_status", "connected": False, "message": "Disconnected"})
