import asyncio
import itertools
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Hashable


logger = logging.getLogger(__name__)


@dataclass(order=True)
class _QueuedOperation:
    priority: int
    sequence: int
    lane: str = field(compare=False)
    guild_id: int = field(compare=False)
    key: Hashable = field(compare=False)
    operation: Callable[[], Awaitable[Any]] = field(compare=False)
    future: asyncio.Future = field(compare=False)
    cancelled: bool = field(default=False, compare=False)


class DiscordTaskQueue:
    SECURITY_PRIORITY = 0
    BACKUP_PRIORITY = 10
    SHADOW_PRIORITY = 20

    def __init__(
        self,
        recovery_request_interval: float = 0.15,
        recovery_quiet_period: float = 1.0,
    ):
        self.recovery_request_interval = recovery_request_interval
        self.recovery_quiet_period = recovery_quiet_period
        self.security_queue = asyncio.PriorityQueue()
        self.recovery_queue = asyncio.PriorityQueue()
        self._pending: dict[tuple[str, int, Hashable], _QueuedOperation] = {}
        self._last_recovery_enqueue: dict[int, float] = {}
        self._sequence = itertools.count()
        self._workers = []
        self._started = False
        self._closed = False
        self._last_recovery_request = 0.0

    async def start(self):
        if self._started:
            return
        self._closed = False
        self._started = True
        self._workers = [
            asyncio.create_task(self._run_worker("security"), name="discord-security-queue"),
            asyncio.create_task(self._run_worker("recovery"), name="discord-recovery-queue"),
        ]

    async def close(self):
        if self._closed:
            return
        self._closed = True
        for worker in self._workers:
            worker.cancel()
        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()
        self._started = False
        for queue in (self.security_queue, self.recovery_queue):
            while not queue.empty():
                item = queue.get_nowait()
                item.cancelled = True
                if not item.future.done():
                    item.future.cancel()
                queue.task_done()
        self._pending.clear()

    async def enqueue_security(
        self,
        guild_id: int,
        key: Hashable,
        operation: Callable[[], Awaitable[Any]],
    ) -> asyncio.Future:
        return await self._enqueue(
            "security",
            self.SECURITY_PRIORITY,
            guild_id,
            key,
            operation,
        )

    async def enqueue_recovery(
        self,
        guild_id: int,
        key: Hashable,
        operation: Callable[[], Awaitable[Any]],
        priority: int = SHADOW_PRIORITY,
    ) -> asyncio.Future:
        self._last_recovery_enqueue[guild_id] = time.monotonic()
        return await self._enqueue("recovery", priority, guild_id, key, operation)

    async def cancel_pending_recovery(self, guild_id: int, lower_priority_than: int):
        for item in self._pending.values():
            if (
                item.lane == "recovery"
                and item.guild_id == guild_id
                and item.priority > lower_priority_than
            ):
                item.cancelled = True
                if not item.future.done():
                    item.future.cancel()

    async def before_recovery_request(self, guild_id: int):
        await self._wait_for_recovery_quiet(guild_id)
        await self.security_queue.join()
        elapsed = time.monotonic() - self._last_recovery_request
        delay = self.recovery_request_interval - elapsed
        if delay > 0:
            await asyncio.sleep(delay)
        await self.security_queue.join()
        self._last_recovery_request = time.monotonic()

    async def _enqueue(
        self,
        lane: str,
        priority: int,
        guild_id: int,
        key: Hashable,
        operation: Callable[[], Awaitable[Any]],
    ) -> asyncio.Future:
        if self._closed:
            raise RuntimeError("Очередь Discord API уже остановлена.")
        if not self._started:
            raise RuntimeError("Очередь Discord API ещё не запущена.")

        pending_key = (lane, guild_id, key)
        existing = self._pending.get(pending_key)
        if existing and not existing.cancelled and not existing.future.cancelled():
            return existing.future

        future = asyncio.get_running_loop().create_future()
        future.add_done_callback(self._consume_future_exception)
        item = _QueuedOperation(
            priority=priority,
            sequence=next(self._sequence),
            lane=lane,
            guild_id=guild_id,
            key=key,
            operation=operation,
            future=future,
        )
        self._pending[pending_key] = item
        queue = self.security_queue if lane == "security" else self.recovery_queue
        await queue.put(item)
        return future

    async def _run_worker(self, lane: str):
        queue = self.security_queue if lane == "security" else self.recovery_queue
        while True:
            item = await queue.get()
            try:
                if item.cancelled or item.future.cancelled():
                    continue
                if lane == "recovery":
                    await self._wait_for_recovery_quiet(item.guild_id)
                    if item.cancelled or item.future.cancelled():
                        continue
                    await self.security_queue.join()
                    if item.cancelled or item.future.cancelled():
                        continue
                result = await item.operation()
                if not item.future.done():
                    item.future.set_result(result)
            except asyncio.CancelledError:
                if not item.future.done():
                    item.future.cancel()
                raise
            except Exception as error:
                logger.exception(
                    "Очередь %s: операция %r на сервере %s завершилась ошибкой.",
                    lane,
                    item.key,
                    item.guild_id,
                )
                if not item.future.done():
                    item.future.set_exception(error)
            finally:
                pending_key = (lane, item.guild_id, item.key)
                if self._pending.get(pending_key) is item:
                    self._pending.pop(pending_key, None)
                queue.task_done()

            if lane == "recovery":
                await asyncio.sleep(self.recovery_request_interval)

    async def _wait_for_recovery_quiet(self, guild_id: int):
        while True:
            last_enqueued = self._last_recovery_enqueue.get(guild_id)
            if last_enqueued is None:
                return
            remaining = self.recovery_quiet_period - (time.monotonic() - last_enqueued)
            if remaining <= 0:
                return
            await asyncio.sleep(remaining)

    @staticmethod
    def _consume_future_exception(future: asyncio.Future):
        if not future.cancelled():
            future.exception()
