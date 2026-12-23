"""
EventConfig для автоматической публикации событий из ViewSets.

При изменении данных автоматически публикует события в Redis Pub/Sub.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)


@dataclass
class EventConfig:
    """
    Конфигурация событий для ModelViewSet.

    Usage:
        class CameraViewSet(ModelViewSet):
            model = Camera

            events = EventConfig(
                publish={
                    "create": "camera.created",
                    "update": "camera.updated",
                    "delete": "camera.deleted",
                },
                payload_fields=["id", "mac_address", "model", "settings"]
            )
    """

    # Mapping: operation -> channel name
    publish: dict[str, str] = field(default_factory=dict)

    # Fields to include in event payload
    payload_fields: Optional[list[str]] = None

    # Custom payload builder
    payload_builder: Optional[Callable] = None

    # Whether to publish on batch operations
    publish_batch: bool = False

    def get_channel(self, operation: str) -> Optional[str]:
        """Get channel name for operation"""
        return self.publish.get(operation)

    def should_publish(self, operation: str) -> bool:
        """Check if should publish for operation"""
        return operation in self.publish

    def build_payload(self, instance: Any, operation: str) -> dict:
        """
        Build event payload from a model instance OR a plain dict snapshot.

        Args:
            instance: Model instance, or a plain `dict` snapshot (used for
                delete events, where the row no longer exists by publish
                time — see `InternalRouter._handle_delete`).
            operation: Operation type (create/update/delete)

        Returns:
            Event payload dict
        """
        if self.payload_builder:
            return self.payload_builder(instance, operation)

        # Default payload builder
        payload = {"operation": operation}

        if isinstance(instance, dict):
            # Plain dict snapshot (delete path) — already just field->value.
            if self.payload_fields:
                for field in self.payload_fields:
                    if field in instance:
                        payload[field] = instance[field]
            else:
                payload.update(instance)
            return payload

        if self.payload_fields:
            # Extract specified fields
            for field in self.payload_fields:
                if hasattr(instance, field):
                    value = getattr(instance, field)
                    # Handle nested objects
                    if hasattr(value, "__dict__"):
                        payload[field] = {k: v for k, v in value.__dict__.items() if not k.startswith("_")}
                    else:
                        payload[field] = value
        else:
            # Extract all non-private fields
            if hasattr(instance, "__dict__"):
                payload.update({
                    k: v for k, v in instance.__dict__.items()
                    if not k.startswith("_")
                })

        return payload


async def publish_model_event(
    event_config: EventConfig,
    operation: str,
    instance: Any,
    redis_url: Optional[str] = None
):
    """
    Publish model event to Redis.

    Args:
        event_config: Event configuration
        operation: Operation type (create/update/delete)
        instance: Model instance
        redis_url: Redis URL (optional)
    """
    if not event_config.should_publish(operation):
        return

    channel = event_config.get_channel(operation)
    if not channel:
        return

    # Build payload
    try:
        payload = event_config.build_payload(instance, operation)
    except Exception as e:
        logger.error(f"Failed to build event payload: {e}", exc_info=True)
        return

    # Publish
    try:
        from .pubsub import redis_publish
        count = await redis_publish(channel, payload, redis_url)
        logger.info(f"Published {operation} event to {channel}: {count} subscribers")
    except Exception as e:
        logger.error(f"Failed to publish event to {channel}: {e}", exc_info=True)


def publish_model_event_sync(
    event_config: EventConfig,
    operation: str,
    instance: Any,
    redis_url: Optional[str] = None,
) -> None:
    """Sync twin of `publish_model_event`, for `monolith_backend.mutate_sync`.

    wave-1-nomenclature FIX 2: `mutate_sync` (the sync self-call bridge a
    workflow greenlet uses — see `monolith_backend.py` module docstring on
    why asyncpg can't be shared across event loops there) reimplements
    create/update/rewrite/delete inline and, until this fix, never consulted
    `EventConfig` at all — an entity with `events=` wired would silently
    publish on the gateway's async CRUD path but NOT when the exact same
    mutation runs through a workflow's sync self-call. Same `EventConfig`,
    same `build_payload()` (works identically on a live ORM instance or a
    plain dict snapshot — see its docstring), same wire format
    (`json.dumps(..., ensure_ascii=False, default=str)`, matching
    `RedisPublisher.publish` byte-for-byte so `SignalListener._dispatch`'s
    `json.loads` on the other end can't tell which path produced a message)
    — the only difference is a SYNC redis client (`redis.Redis.from_url`,
    the same construction already used by `shared/outbox/*`'s sync
    publishers) instead of `redis.asyncio`, because this function runs
    inside a sync-greenlet self-call with no running event loop to `await`
    on.

    Best-effort, same as the async path: any failure (bad payload, Redis
    unreachable, ...) is logged and swallowed — the mutation already
    committed and must not be reported as failed because of a downstream
    event-publishing problem.
    """
    if not event_config or not instance:
        return
    if not event_config.should_publish(operation):
        return
    channel = event_config.get_channel(operation)
    if not channel:
        return
    try:
        payload = event_config.build_payload(instance, operation)
    except Exception as e:  # noqa: BLE001
        logger.error(f"Failed to build event payload (sync): {e}", exc_info=True)
        return
    try:
        import json
        import os

        import redis  # sync client — see docstring above for why not redis.asyncio

        url = redis_url or os.getenv("REDIS_URL", "redis://redis:6379")
        client = redis.Redis.from_url(url)
        try:
            message = json.dumps(payload, ensure_ascii=False, default=str)
            count = client.publish(channel, message)
            logger.info(f"Published (sync) {operation} event to {channel}: {count} subscribers")
        finally:
            client.close()
    except Exception as e:  # noqa: BLE001
        logger.error(f"Failed to publish event to {channel} (sync): {e}", exc_info=True)


# Helper for setting up event handlers in services


class EventPublisher:
    """
    Helper class для публикации событий из сервисов.

    Usage:
        # In service
        publisher = EventPublisher("camera")

        # After create
        await publisher.publish_created(camera_instance, ["id", "mac_address"])

        # After update
        await publisher.publish_updated(camera_instance)

        # After delete
        await publisher.publish_deleted(camera_id)
    """

    def __init__(self, entity_name: str, redis_url: Optional[str] = None):
        """
        Initialize event publisher.

        Args:
            entity_name: Entity name (e.g., "camera")
            redis_url: Redis URL (optional)
        """
        self.entity_name = entity_name.lower()
        self.redis_url = redis_url

    async def publish_created(self, instance: Any, fields: Optional[list[str]] = None):
        """Publish created event"""
        await self._publish("created", instance, fields)

    async def publish_updated(self, instance: Any, fields: Optional[list[str]] = None):
        """Publish updated event"""
        await self._publish("updated", instance, fields)

    async def publish_deleted(self, instance_or_id: Any, fields: Optional[list[str]] = None):
        """Publish deleted event"""
        # If just ID passed, create dict
        if isinstance(instance_or_id, (int, str)):
            instance = {"id": instance_or_id}
        else:
            instance = instance_or_id

        await self._publish("deleted", instance, fields)

    async def _publish(self, operation: str, instance: Any, fields: Optional[list[str]] = None):
        """Internal publish method"""
        channel = f"{self.entity_name}.{operation}"

        # Build payload
        if isinstance(instance, dict):
            payload = instance
        else:
            payload = {}
            if fields:
                for field in fields:
                    if hasattr(instance, field):
                        payload[field] = getattr(instance, field)
            else:
                # All fields
                if hasattr(instance, "__dict__"):
                    payload = {k: v for k, v in instance.__dict__.items() if not k.startswith("_")}

        payload["operation"] = operation

        # Publish
        try:
            from .pubsub import redis_publish
            count = await redis_publish(channel, payload, self.redis_url)
            logger.info(f"Published {self.entity_name}.{operation}: {count} subscribers")
        except Exception as e:
            logger.error(f"Failed to publish {channel}: {e}", exc_info=True)
