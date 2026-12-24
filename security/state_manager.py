import asyncio
from contextlib import asynccontextmanager
import time
from weakref import WeakValueDictionary
from typing import Any, Awaitable, Callable, Iterable, Optional


class StateManager:
    RESTORE_RESULT_TTL = 60

    def __init__(self, task_queue=None):
        self.task_queue = task_queue
        self._locks = WeakValueDictionary()
        self._restored_objects = {}

    @asynccontextmanager
    async def lock_objects(self, guild_id: int, objects: Iterable[tuple[str, Any]]):
        loop = asyncio.get_running_loop()
        object_keys = sorted(
            {(str(object_type), str(object_id)) for object_type, object_id in objects}
        )
        locks = [
            self._get_lock(loop, guild_id, object_type, object_id)
            for object_type, object_id in object_keys
        ]
        acquired = []
        try:
            for lock in locks:
                await lock.acquire()
                acquired.append(lock)
            yield
        finally:
            for lock in reversed(acquired):
                lock.release()

    async def restore_object(
        self,
        guild,
        object_type: str,
        object_id: int,
        operation: Callable[[], Awaitable[Optional[Any]]],
    ):
        async with self.lock_objects(guild.id, [(object_type, object_id)]):
            restored = self.get_restored_object(guild, object_type, object_id)
            if restored is not None:
                return restored

            restored = await operation()
            if restored is not None:
                self.remember_restored_object(guild.id, object_type, object_id, restored)
            return restored

    def get_restored_object(self, guild, object_type: str, object_id: int):
        key = (guild.id, str(object_type), str(object_id))
        value = self._restored_objects.get(key)
        if value is None:
            return None

        created_at, restored = value
        if time.monotonic() - created_at > self.RESTORE_RESULT_TTL:
            self._restored_objects.pop(key, None)
            return None

        return restored

    def remember_restored_object(
        self,
        guild_id: int,
        object_type: str,
        object_id: int,
        restored: Any,
    ):
        self._prune_restored_objects()
        key = (guild_id, str(object_type), str(object_id))
        self._restored_objects[key] = (time.monotonic(), restored)

    def invalidate_restored_object(
        self,
        guild_id: int,
        object_type: str,
        object_id: int,
    ):
        object_id = str(object_id)
        stale_keys = [
            key
            for key, (_, restored) in self._restored_objects.items()
            if key[0] == guild_id
            and key[1] == str(object_type)
            and (key[2] == object_id or str(getattr(restored, "id", None)) == object_id)
        ]
        for key in stale_keys:
            self._restored_objects.pop(key, None)

    async def restore_deleted_object(
        self,
        guild,
        object_type: str,
        object_id: int,
        backup_manager,
        restore_operation: Callable[[], Awaitable[Optional[Any]]],
        after_restore: Optional[Callable[[], Awaitable[None]]] = None,
    ):
        if await backup_manager.auto_restore_if_needed(guild):
            return

        async def restore():
            restored = await restore_operation()
            if restored is not None and after_restore is not None:
                await after_restore()

        if self.task_queue:
            await self.task_queue.enqueue_recovery(
                guild.id,
                (f"{object_type}-shadow", object_id),
                restore,
                priority=self.task_queue.SHADOW_PRIORITY,
            )
            return

        await restore()

    def _get_lock(self, loop, guild_id: int, object_type: str, object_id: str):
        key = (id(loop), guild_id, object_type, object_id)
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    def _prune_restored_objects(self):
        now = time.monotonic()
        expired = [
            key
            for key, (created_at, _) in self._restored_objects.items()
            if now - created_at > self.RESTORE_RESULT_TTL
        ]
        for key in expired:
            self._restored_objects.pop(key, None)
