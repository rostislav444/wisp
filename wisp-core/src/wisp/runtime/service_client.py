"""
HTTP client for calling backend services.

Makes POST /internal/query calls to services with normalized filters.
"""

from __future__ import annotations


from typing import Any, List, Optional

import httpx

from ..core.errors import ServiceError
from ..core.query_types import (
    AggregateSpec,
    InternalQueryRequest,
    InternalQueryResponse,
    NormalizedFilter,
    NormalizedOrder,
)


class ServiceClient:
    """
    HTTP client for internal service queries.

    All services expose a unified /internal/query endpoint.
    Entity name is passed in the request body.

    Usage:
        client = ServiceClient()
        response = await client.fetch(
            service_url="http://person:8002",
            entity="Person",
            filters=[NormalizedFilter(field="id", op="in", value=[1,2,3])],
            fields=["id", "first_name"],
        )
    """

    def __init__(self, timeout: float = 30.0):
        """
        Initialize service client.

        Args:
            timeout: HTTP request timeout in seconds
        """
        self.timeout = timeout
        self._client: httpx.AsyncClient | None = None
        # monolith: per-service ASGI-клієнти (кожен прив'язаний до app сервіса)
        self._asgi_clients: dict[str, httpx.AsyncClient] = {}

    async def _get_client(self, service_url: str | None = None) -> httpx.AsyncClient:
        """Get or create async HTTP client.

        distributed: один спільний httpx-клієнт по мережі.
        monolith: клієнт з ASGITransport на app сервіса (виклик in-process, без
        сокета). Прив'язка per-service, бо кожен сервіс — окремий ASGI-застосунок.
        """
        from ..service import monolith

        if monolith.is_monolith() and service_url is not None:
            name = monolith.service_name_from_url(service_url)
            app = monolith.get_app(name)
            if app is None:
                raise ServiceError(
                    service=service_url,
                    status_code=502,
                    message=f"monolith: service '{name}' is not registered",
                )
            client = self._asgi_clients.get(name)
            current_app = getattr(getattr(client, "_transport", None), "app", None)
            if client is None or current_app is not app:
                transport = httpx.ASGITransport(app=app)
                client = httpx.AsyncClient(
                    transport=transport,
                    base_url=f"http://{name}",
                    timeout=self.timeout,
                )
                self._asgi_clients[name] = client
            return client

        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.timeout)
        return self._client

    async def close(self):
        """Close the HTTP client(s)."""
        if self._client:
            await self._client.aclose()
            self._client = None
        for client in self._asgi_clients.values():
            await client.aclose()
        self._asgi_clients.clear()

    async def fetch(
        self,
        service_url: str,
        entity: str,
        filters: list[NormalizedFilter],
        fields: list[str],
        order: Optional[List[NormalizedOrder]] = None,
        limit: Optional[int] = None,
        offset: int = 0,
        aggregate: Optional[List[AggregateSpec]] = None,
        group_by: Optional[List[str]] = None,
        include_inactive: bool = False,
    ) -> InternalQueryResponse:
        """
        Fetch data from a service via /internal/query endpoint.

        Args:
            service_url: Base URL of the service (e.g., "http://person:8002")
            entity: Entity name (e.g., "Person", "PropertyType")
            filters: List of normalized filters
            fields: List of fields to return
            order: Optional ordering
            limit: Optional limit for pagination
            offset: Offset for pagination
            aggregate: Optional aggregate specs; when set, the service returns
                aggregate rows in `items` instead of model rows.
            group_by: Optional group-by columns paired with `aggregate`.
            include_inactive: ADR platform/015 — when False (the default) the
                service adds `is_active IS NOT FALSE` for models that have the
                column, so only live rows come back.

        Returns:
            InternalQueryResponse with items and pagination info

        Raises:
            ServiceError: If the service returns an error
        """
        request = InternalQueryRequest(
            entity=entity,
            filters=filters,
            fields=fields,
            order=order or [],
            limit=limit,
            offset=offset,
            aggregate=aggregate or [],
            group_by=group_by or [],
            include_inactive=include_inactive,
        )

        # monolith: пряме ORM-виконання до спільної БД (без HTTP/ASGI/hook).
        from ..service import monolith

        if monolith.is_monolith():
            from ..service import monolith_backend

            return await monolith_backend.query(request)

        client = await self._get_client(service_url)

        # Use unified endpoint at /internal/query (services use entity in request body)
        url = f"{service_url.rstrip('/')}/internal/query"

        try:
            response = await client.post(
                url,
                json=request.model_dump(),
            )

            if response.status_code != 200:
                raise ServiceError(
                    service=service_url,
                    status_code=response.status_code,
                    message=response.text,
                )

            data = response.json()
            return InternalQueryResponse(
                items=data.get("items", []),
                total=data.get("total", 0),
                limit=data.get("limit"),
                offset=data.get("offset", 0),
            )

        except httpx.RequestError as e:
            raise ServiceError(
                service=service_url,
                status_code=0,
                message=str(e),
            )

    async def run_workflow(
        self,
        service_url: str,
        workflow_name: str,
        input: dict[str, Any] | None = None,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Execute a workflow on a downstream service.

        Used by the gateway `POST /actions/{service}/{name}` proxy to
        forward action-style calls to the service that owns the
        workflow. Returns `(status_code, json_body)` so the gateway can
        relay validation errors (422) without having to reinterpret the
        service's WorkflowResult shape.

        Args:
            service_url: Base URL of the service (e.g.
                "http://accounting:8008").
            workflow_name: Name of the workflow to execute.
            input: Request body forwarded as-is. `None` becomes `{}`.
            headers: Optional forwarded headers (auth, correlation id).
            params: Optional query params forwarded as-is (e.g.
                `{"async": "true", "initiated_by": "user:42"}` for
                fire-and-forget async workflow execution).

        Returns:
            Tuple (status_code, body). `body` is the decoded JSON
            response or `{"detail": <text>}` if the response is not
            JSON.

        Raises:
            ServiceError: Network-level failure (DNS, connect, timeout).
        """
        client = await self._get_client(service_url)
        url = f"{service_url.rstrip('/')}/workflows/{workflow_name}"
        try:
            response = await client.post(
                url,
                json=input or {},
                headers=headers or {},
                params=params or {},
            )
            try:
                body = response.json()
            except Exception:
                body = {"detail": response.text}
            return response.status_code, body
        except httpx.RequestError as e:
            raise ServiceError(
                service=service_url,
                status_code=0,
                message=str(e),
            )

    async def fetch_workflow_job(
        self,
        service_url: str,
        job_id: int,
        *,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Fetch an async workflow job by id from a downstream service.

        Used by the gateway `GET /workflow/{service}/jobs/{id}` proxy —
        the client-side counterpart of `run_workflow()`'s `?async=true`
        path (`enqueueAction()`/`fetchActionJob()` in
        `use-supergraph`). Same transport as `run_workflow`: in
        monolith mode `_get_client` binds an ASGITransport client to
        the service's own app (in-process, no socket); in distributed
        mode it's a plain network GET.

        Returns `(status_code, json_body)` so the gateway can relay
        404 (job not found) / other error shapes without reinterpreting
        them.

        Raises:
            ServiceError: Network-level failure (DNS, connect, timeout).
        """
        client = await self._get_client(service_url)
        url = f"{service_url.rstrip('/')}/workflows/jobs/{job_id}"
        try:
            response = await client.get(url, headers=headers or {})
            try:
                body = response.json()
            except Exception:
                body = {"detail": response.text}
            return response.status_code, body
        except httpx.RequestError as e:
            raise ServiceError(
                service=service_url,
                status_code=0,
                message=str(e),
            )

    async def fetch_workflows_schema(
        self,
        service_url: str,
    ) -> dict[str, Any]:
        """Fetch `/workflows/__schema` from a service.

        Used during gateway boot to aggregate workflow schemas across
        the supergraph for frontend code-generation. Returns `{}` if
        the service doesn't expose workflows (older services) or the
        endpoint is unreachable.
        """
        client = await self._get_client(service_url)
        url = f"{service_url.rstrip('/')}/workflows/__schema"
        try:
            response = await client.get(url)
            if response.status_code != 200:
                return {}
            payload = response.json()
            return payload.get("workflows", {}) if isinstance(payload, dict) else {}
        except httpx.RequestError:
            return {}

    async def fetch_by_ids(
        self,
        service_url: str,
        entity: str,
        ids: list[Any],
        id_field: str,
        fields: list[str],
        include_inactive: bool = False,
    ) -> InternalQueryResponse:
        """
        Convenience method to fetch by a list of IDs.

        Args:
            service_url: Base URL of the service
            entity: Entity name (e.g., "Person")
            ids: List of IDs to fetch
            id_field: Field name to filter on (usually "id")
            fields: List of fields to return

        Returns:
            InternalQueryResponse with items
        """
        if not ids:
            return InternalQueryResponse(items=[], total=0, limit=None, offset=0)

        filters = [NormalizedFilter(field=id_field, op="in", value=ids)]
        return await self.fetch(
            service_url=service_url,
            entity=entity,
            filters=filters,
            fields=fields,
            limit=None,  # No limit when fetching by IDs
            offset=0,
            include_inactive=include_inactive,  # ADR platform/015
        )
