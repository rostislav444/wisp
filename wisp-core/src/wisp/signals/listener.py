"""
Redis signal listener — subscribes to channels and dispatches to @on_event handlers.

Started automatically by create_service_app() if any @on_event handlers are registered.
Each handler gets its own DB session and transaction.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager
import logging
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)


@contextmanager
def _signal_operation(operation_uuid, channel: str):
    """Восстановить операцию из тела события.

    🔑 Мягкий импорт: `supergraph` — фреймворк и не обязан зависеть от
       прикладного `shared.operations`. Журнал не подключён — работаем как
       раньше.
    """
    if not operation_uuid:
        yield None
        return
    try:
        from shared.operations.context import open_operation, operation_scope
    except Exception:  # noqa: BLE001
        yield None
        return
    try:
        ctx = open_operation(kind=f"signal.{channel}", title=channel,
                             source="signal", operation_uuid=operation_uuid)
    except (ValueError, TypeError):
        logger.warning("signal '%s': битый _operation_id=%r — журнал пропущен",
                       channel, operation_uuid)
        yield None
        return
    with operation_scope(ctx) as scope:
        yield scope


class SignalListener:
    """
    Listens to Redis pub/sub channels and dispatches events to registered handlers.

    Each handler invocation gets a fresh DB session.
    Errors in one handler don't affect others.
    """

    def __init__(
        self,
        redis_url: Optional[str] = None,
        get_session: Optional[Callable] = None,
    ):
        self.redis_url = redis_url or "redis://redis:6379"
        self.get_session = get_session
        self._task: Optional[asyncio.Task] = None
        self._pubsub = None
        self._running = False

    async def start(self, channels: list[str], handlers_fn: Callable):
        """
        Start listening on channels.

        Args:
            channels: List of Redis channel names to subscribe to.
            handlers_fn: Function that returns handlers for a channel (get_handlers).
        """
        if not channels:
            logger.info("No signal handlers registered, skipping listener start")
            return

        self._handlers_fn = handlers_fn
        self._running = True

        try:
            import redis.asyncio as aioredis
            self._redis = aioredis.from_url(self.redis_url, decode_responses=True)
            self._pubsub = self._redis.pubsub()
            await self._pubsub.subscribe(*channels)
            self._task = asyncio.create_task(self._listen())
            logger.info(f"Signal listener started on {len(channels)} channels: {channels}")
        except Exception as e:
            logger.error(f"Failed to start signal listener: {e}")
            self._running = False

    async def stop(self):
        """Stop the listener and clean up."""
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        if self._pubsub:
            await self._pubsub.unsubscribe()
            await self._pubsub.close()
        logger.info("Signal listener stopped")

    async def _listen(self):
        """Main listen loop — reads messages and dispatches to handlers."""
        while self._running:
            try:
                message = await self._pubsub.get_message(
                    ignore_subscribe_messages=True,
                    timeout=1.0,
                )
                if message and message["type"] == "message":
                    channel = message["channel"]
                    raw_data = message["data"]
                    await self._dispatch(channel, raw_data)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Signal listener error: {e}")
                await asyncio.sleep(1)

    async def _dispatch(self, channel: str, raw_data: str):
        """Parse event data and call all handlers for the channel."""
        try:
            data = json.loads(raw_data) if isinstance(raw_data, str) else raw_data
        except json.JSONDecodeError:
            logger.error(f"Invalid JSON from channel '{channel}': {raw_data[:100]}")
            return

        # 🔑 ЖУРНАЛ ОПЕРАЦИЙ (ADR platform/009). Обработчик сигнала исполняется
        #    в ОТДЕЛЬНОЙ задаче слушателя — contextvar действия пользователя сюда
        #    не переживает. Идентификатор приезжает явно, полем `_operation_id`
        #    в теле события (кладёт `shared/outbox/emit.py`), и восстанавливается
        #    здесь: иначе проводка, порождённая событием, ложится в журнал
        #    отдельной цепочкой и вместе с исходным действием не откатывается.
        op_uuid = data.get("_operation_id") if isinstance(data, dict) else None
        if op_uuid is None and isinstance(data, dict):
            op_uuid = (data.get("payload") or {}).get("_operation_id") \
                if isinstance(data.get("payload"), dict) else None

        handlers = self._handlers_fn(channel)
        for handler in handlers:
            try:
                if self.get_session:
                    async for session in self.get_session():
                        try:
                            with _signal_operation(op_uuid, channel):
                                await handler(data, session)
                            await session.commit()
                            logger.debug(
                                f"Signal handler {handler.__qualname__} "
                                f"completed for '{channel}'"
                            )
                        except Exception as e:
                            await session.rollback()
                            logger.exception(
                                f"Signal handler {handler.__qualname__} "
                                f"failed for '{channel}': {e}"
                            )
                        break  # async generator yields once
                else:
                    # No session — call handler without it
                    with _signal_operation(op_uuid, channel):
                        await handler(data)
            except Exception as e:
                logger.exception(
                    f"Signal dispatch error for {handler.__qualname__}: {e}"
                )


__all__ = ["SignalListener"]
