/**
 * Supergraph Client
 *
 * Thin typed wrapper over fetch. The query JSON is the API —
 * same format as playground, no transformations.
 *
 * Usage:
 *   configureSupergraph({ url: '/__graph' })
 *
 *   // Query — same JSON as playground
 *   const data = await sg.query<App[]>({
 *     GuestAccessApplication: {
 *       fields: ['id', 'status', 'visitor_name'],
 *       filters: { root_property_id: 1 },
 *       limit: 10,
 *     }
 *   })
 *
 *   // Paginated — returns { items, pagination }
 *   const page = await sg.queryPaginated<App>({
 *     GuestAccessApplication: { ... }
 *   })
 *
 *   // Mutation
 *   await sg.mutate('update', 'GuestAccessApplication', { id: 1, status: 'APPROVED' })
 */

// ============================================================================
// Configuration
// ============================================================================

let _url = '/__graph'
let _getHeaders: (() => Record<string, string>) | null = null

export function configureSupergraph(options: {
  url?: string
  /** @deprecated Use `url` instead */
  graphUrl?: string
  getAuthHeaders?: () => Record<string, string>
}) {
  if (options.url) _url = options.url
  else if (options.graphUrl) _url = options.graphUrl
  if (options.getAuthHeaders) _getHeaders = options.getAuthHeaders
}

export function getSupergraphConfig() {
  return { url: _url, getAuthHeaders: _getHeaders }
}

// ============================================================================
// WebSocket subscriptions (gateway /subscribe federation)
// ============================================================================

/** Derive the ws(s):// URL to the gateway /subscribe endpoint from the HTTP base. */
function deriveWsUrl(): string {
  if (typeof process !== 'undefined' && process.env?.NEXT_PUBLIC_GATEWAY_WS_URL) {
    return process.env.NEXT_PUBLIC_GATEWAY_WS_URL
  }
  if (typeof window !== 'undefined') {
    // If running on local dev ports (Next.js dev server does not proxy WebSockets)
    if (window.location.hostname === 'localhost' || window.location.hostname === '127.0.0.1') {
      const port = window.location.port
      if (port && port !== '8000') {
        return `ws://${window.location.hostname}:8000/subscribe`
      }
    }
  }
  let base = _url
  // Relative base (e.g. "/api") → use the current page origin.
  if (base.startsWith('/')) {
    if (typeof window === 'undefined') return ''
    base = window.location.origin + base
  }
  const ws = base.replace(/^http/, 'ws') // http→ws, https→wss
  return ws.replace(/\/$/, '') + '/subscribe'
}

export interface SubscriptionHandle {
  close: () => void
}

/**
 * Subscribe to a gateway WebSocket entity stream. Calls `onMessage` with each
 * pushed row. Auto-reconnects on drop. Returns a handle with `close()`.
 */
export function subscribe<T = unknown>(
  entity: string,
  filters: Record<string, unknown>,
  onMessage: (row: T) => void,
  fields: string[] = [],
): SubscriptionHandle {
  let ws: WebSocket | null = null
  let closed = false
  let retry: ReturnType<typeof setTimeout> | null = null
  let failures = 0

  const open = () => {
    if (closed) return
    const wsUrl = deriveWsUrl()
    if (!wsUrl) return

    const token = _getHeaders?.()?.Authorization?.replace(/^Bearer\s+/i, '')
    const url = token ? `${wsUrl}?token=${encodeURIComponent(token)}` : wsUrl

    try {
      ws = new WebSocket(url)
    } catch {
      scheduleRetry()
      return
    }

    ws.onopen = () => {
      failures = 0
      ws?.send(JSON.stringify({ type: 'subscribe', payload: { [entity]: { filters, fields } } }))
    }

    ws.onmessage = (e) => {
      try {
        const data = JSON.parse(e.data)
        const row = data?.[entity]
        if (row !== undefined) onMessage(row as T)
      } catch {
        /* ignore malformed frame */
      }
    }

    ws.onclose = () => {
      if (!closed) scheduleRetry()
    }

    ws.onerror = () => {
      try { ws?.close() } catch { /* noop */ }
    }
  }

  const scheduleRetry = () => {
    if (closed || retry) return
    failures += 1
    const delay = Math.min(10000, 1000 * Math.min(failures, 5))
    retry = setTimeout(() => {
      retry = null
      open()
    }, delay)
  }

  open()

  return {
    close: () => {
      closed = true
      if (retry) clearTimeout(retry)
      try { ws?.close() } catch { /* noop */ }
    },
  }
}

// ============================================================================
// Response normalization (NOT request — we never touch the query JSON)
// ============================================================================

interface GatewayPagination {
  total?: number
  totalCount?: number
  limit: number
  offset: number
  has_next?: boolean
}

function normalizePagination(p: GatewayPagination | null | undefined) {
  if (!p) return null
  return {
    totalCount: p.totalCount ?? p.total ?? 0,
    limit: p.limit,
    offset: p.offset,
    has_next: p.has_next,
  }
}

function extractError(json: any): string {
  if (json?.detail?.errors?.length) return json.detail.errors[0]
  if (json?.detail?.error) return json.detail.error
  if (json?.message) return json.message
  return 'Request failed'
}

// ============================================================================
// Core fetch
// ============================================================================

async function sgFetch(body: unknown): Promise<any> {
  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
    ...(_getHeaders?.() ?? {}),
  }

  const res = await fetch(`${_url}/query`, {
    method: 'POST',
    headers,
    body: JSON.stringify(body),
  })

  if (!res.ok) {
    const err = await res.json().catch(() => ({}))
    throw new Error(extractError(err))
  }

  return res.json()
}

// ============================================================================
// Query — send JSON as-is, get typed result
// ============================================================================

/**
 * Query entities. The body is sent to gateway as-is (same as playground).
 *
 * Returns the items array from the response.
 *
 * Single-entity queries (ADR platform/014) come back as
 * `{"data": {"items": [...], "pagination": {...}}}`. Older gateways (the
 * production one predates ADR-014) answer `filters: {id}` with the legacy
 * bare object `{"data": {...one row...}}` — both forms are accepted; a bare
 * row object (no `items`, has `id`) is returned as a one-element array.
 *
 * A multi-entity request body (more than one top-level entity key) is a
 * separate gateway path that answers under `{"query": {...}}`, not `data` —
 * this client does not build such bodies (every call site queries exactly
 * one entity), so that shape is out of scope here.
 *
 * @example
 * const apps = await query<GuestApp[]>({
 *   GuestAccessApplication: {
 *     fields: ['id', 'status'],
 *     filters: { root_property_id: 1 },
 *     limit: 10,
 *   }
 * })
 */
export async function query<T = unknown>(body: Record<string, unknown>): Promise<T> {
  const json = await sgFetch(body)
  const result = json.data

  if (!result) return [] as unknown as T
  if (Array.isArray(result)) return result as T
  if (Array.isArray(result.items)) return result.items as T
  // Legacy gateway: bare single-row object instead of a list envelope.
  if (typeof result === 'object' && 'id' in result) return [result] as unknown as T

  return [] as unknown as T
}

/**
 * Query with pagination metadata.
 *
 * @example
 * const page = await queryPaginated<GuestApp>({
 *   GuestAccessApplication: {
 *     fields: ['id', 'status'],
 *     filters: { root_property_id: 1 },
 *     limit: 30,
 *     offset: 0,
 *   }
 * })
 * // page.items, page.pagination.totalCount
 */
export async function queryPaginated<T = unknown>(
  body: Record<string, unknown>
): Promise<PaginatedResult<T>> {
  const json = await sgFetch(body)
  const result = json.data

  if (!result) {
    return { items: [], pagination: { totalCount: 0, limit: 0, offset: 0 } }
  }

  return {
    items: Array.isArray(result.items) ? result.items : [],
    pagination: normalizePagination(result.pagination) ?? { totalCount: 0, limit: 0, offset: 0 },
  }
}

/**
 * Query a single item by ID.
 *
 * @example
 * const app = await queryOne<GuestApp>('GuestAccessApplication', 42, {
 *   fields: ['id', 'status', 'visitor_name'],
 * })
 */
export async function queryOne<T = unknown>(
  entity: string,
  id: number,
  config?: Record<string, unknown>,
): Promise<T | null> {
  const body = { [entity]: { ...config, filters: { id }, limit: 1 } }
  // `query()` normalises both the list envelope (ADR platform/014) and the
  // legacy bare-object form to an array, so pick the first row (or null).
  const result = await query<unknown[]>(body)
  return (result[0] as T) ?? null
}

// ============================================================================
// Mutations
// ============================================================================

/**
 * Execute a mutation (create, update, delete).
 *
 * @example
 * await mutate('update', 'GuestAccessApplication', { id: 1, status: 'APPROVED' })
 * await mutate('create', 'Company', { name: 'New Corp' })
 * await mutate('delete', 'Company', { id: 1 })
 */
export async function mutate<T = unknown>(
  operation: 'create' | 'update' | 'delete',
  entity: string,
  // Accept any object shape. Generated hooks pass typed input interfaces
  // (e.g. `AbsenceBalanceCreateInput`); TS interfaces lack an index signature
  // and so are not assignable to `Record<string, unknown>`, so widen here.
  data: object,
): Promise<T> {
  let payload: Record<string, unknown>

  if (operation === 'create') {
    payload = { [operation]: { [entity]: { data } } }
  } else {
    const { id, ...rest } = data as Record<string, unknown>
    payload = { [operation]: { [entity]: { id, data: rest } } }
  }

  const json = await sgFetch(payload)
  return json.mutations?.[0]?.data ?? json.data ?? json
}

// ============================================================================
// Transactions (saga)
// ============================================================================

/**
 * One step of a `transact()` call. Exactly one operation key is set —
 * mirrors the gateway wire format (`request_parser.TransactionStep`).
 *
 * `data`/`filters`/`id`/`response` are matched 1:1 against the entity
 * inside the operation key, e.g.
 * `{ update: { Item: { id: "$item.id", data: {...} } } }`.
 */
export interface TransactionStepEntity {
  data?: Record<string, unknown>
  filters?: Record<string, unknown>
  id?: unknown
  response?: string[]
}

export interface TransactionStep {
  create?: Record<string, TransactionStepEntity>
  update?: Record<string, TransactionStepEntity>
  delete?: Record<string, TransactionStepEntity>
  get_or_create?: Record<string, TransactionStepEntity>
  query?: Record<string, TransactionStepEntity>
  /** Bind the step result to a variable, e.g. "$item" — later steps can
   * reference "$item.id" inside their data/filters. */
  as?: string
  /** If true, a failed step doesn't trigger rollback/stop. */
  optional?: boolean
}

/** Strategy when a non-optional step fails. Defaults to "rollback" server-side. */
export type TransactionOnError = 'rollback' | 'stop' | 'continue'

export interface TransactionOptions {
  onError?: TransactionOnError
}

/**
 * Result of a single step, echoing the gateway's `MutationResult`.
 */
export interface TransactionStepResult<T = unknown> {
  entity: string
  operation: 'create' | 'update' | 'rewrite' | 'delete' | 'get_or_create'
  success: boolean
  data?: T | T[] | null
  error?: string | null
  count: number
}

/** Successful `transact()` return value. */
export interface TransactionResult<T = unknown> {
  results: TransactionStepResult<T>[]
  variables: Record<string, unknown>
}

/**
 * Thrown when the transaction's `success` flag is false (a non-optional
 * step failed under `on_error: "rollback"` or `"stop"`). Mirrors how
 * `mutate()`/`sgFetch()` surface gateway errors — same "throw with the
 * server's error text" contract, just for the saga envelope.
 */
export class TransactionError extends Error {
  constructor(
    message: string,
    public readonly results: TransactionStepResult[],
    public readonly variables: Record<string, unknown>,
    public readonly rolledBack: boolean,
  ) {
    super(message)
    this.name = 'TransactionError'
  }
}

/**
 * Execute a multi-step transaction (saga) in one round-trip.
 *
 * POSTs `{"transaction": {"steps": [...], "on_error": ...}}` to the same
 * `/query` endpoint as `query()`/`mutate()`. Steps run in order; a step's
 * result can be aliased with `as: "$var"` and referenced by later steps
 * via `"$var.field"` inside their `data`/`filters`. On failure (server
 * `success: false`) throws `TransactionError` with the server's message —
 * same pattern `mutate()` uses for plain mutation errors. On success
 * returns `{ results, variables }`.
 *
 * @example
 * // Create an Item and its WarehouseItem shadow atomically — the
 * // canonical A2/D pattern (upsert canon + projection, or an orphan-free
 * // create pair): rollback removes the Item if the WarehouseItem create fails.
 * const { variables } = await transact([
 *   { create: { Item: { data: { name: 'Борошно', company_id: '24' } } }, as: '$item' },
 *   { create: { WarehouseItem: { data: {
 *       name: 'Борошно',
 *       catalogue_item_id: '$item.id',
 *       company_id: 24,
 *       base_uom_id: 7,
 *       tracking_type: 'batch',
 *     } } } },
 * ], { onError: 'rollback' })
 * // variables.item.id -> created Item's id
 */
export async function transact<T = unknown>(
  steps: TransactionStep[],
  options: TransactionOptions = {},
): Promise<TransactionResult<T>> {
  const json = await sgFetch({
    transaction: {
      steps,
      on_error: options.onError ?? 'rollback',
    },
  })

  const tx = json.transaction
  if (!tx) {
    throw new TransactionError('Transaction response missing "transaction" envelope', [], {}, false)
  }

  if (!tx.success) {
    throw new TransactionError(
      tx.error ?? 'Transaction failed',
      tx.results ?? [],
      tx.variables ?? {},
      Boolean(tx.rolled_back),
    )
  }

  return {
    results: tx.results ?? [],
    variables: tx.variables ?? {},
  }
}

// ============================================================================
// Schema
// ============================================================================

/**
 * Fetch entity schema (for auto-generating forms).
 */
export async function fetchEntitySchema(entity: string): Promise<EntitySchema> {
  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
    ...(_getHeaders?.() ?? {}),
  }

  const res = await fetch(`${_url}/__graph/entity/${entity}`, { method: 'GET', headers })

  if (!res.ok) {
    const err = await res.json().catch(() => ({}))
    throw new Error(extractError(err))
  }

  return res.json()
}

// ============================================================================
// Actions (workflow proxy)
// ============================================================================

/**
 * Structured output of a workflow execution, as returned by the
 * gateway `POST /actions/{service}/{name}` endpoint. Matches the
 * supergraph `WorkflowResult` shape.
 *
 * Shape contract:
 * - success=true  → data is the workflow's output (matches its
 *                   `output_schema` when declared server-side)
 * - success=false → error/error_kind/error_details describe why.
 *                   error_kind values:
 *                     - 'refused'           — business rule said no (deadline
 *                       already closed, link expired, required fields empty).
 *                       An EXPECTED answer, not a bug: show `error` to the user
 *                       verbatim. HTTP stays 200.
 *                     - 'exception'         — the workflow CRASHED. This is a
 *                       bug; HTTP is 5xx so monitoring can see it. Do not show
 *                       the raw message to end users.
 *                     - 'validation_input'  — input failed Pydantic validation
 *                     - 'validation_output' — output failed validation post-commit
 *
 * Note: input-validation failures actually come back as HTTP 422 and
 * are thrown as `ActionValidationError` by `runAction()`.
 *
 * ⚠️ Do NOT treat every `success=false` as a server fault: a 'refused' result
 * is the domain answering, and rendering it as «щось зламалось» teaches users
 * to distrust correct messages.
 */
export interface WorkflowResult<T = unknown> {
  success: boolean
  data?: T
  error?: string | null
  error_kind?:
    | 'refused'
    | 'validation_input'
    | 'validation_output'
    | 'exception'
    | null
  error_details?: unknown
  events_emitted: string[]
}

/**
 * Pydantic error-item shape (one per failed field). Returned by the
 * backend inside HTTP 422 for input-validation failures.
 */
export interface WorkflowValidationErrorItem {
  type: string
  loc: (string | number)[]
  msg: string
  input?: unknown
  ctx?: Record<string, unknown>
  url?: string
}

/** Thrown when the gateway rejects input with HTTP 422. */
export class ActionValidationError extends Error {
  constructor(
    public readonly service: string,
    public readonly workflow: string,
    public readonly errors: WorkflowValidationErrorItem[],
    public readonly raw: unknown,
  ) {
    super(`Action ${service}.${workflow}: input validation failed`)
    this.name = 'ActionValidationError'
  }
}

/** Thrown when the gateway returns any other non-2xx status. */
export class ActionError extends Error {
  constructor(
    public readonly service: string,
    public readonly workflow: string,
    public readonly status: number,
    public readonly detail: unknown,
  ) {
    super(`Action ${service}.${workflow}: request failed with status ${status}`)
    this.name = 'ActionError'
  }
}

/** Thrown when execute() raised or output validation failed post-commit. */
export class ActionExecutionError extends Error {
  constructor(
    public readonly service: string,
    public readonly workflow: string,
    public readonly kind: NonNullable<WorkflowResult['error_kind']>,
    public readonly detail: unknown,
    message: string,
  ) {
    super(`Action ${service}.${workflow}: ${message}`)
    this.name = 'ActionExecutionError'
  }
}

/**
 * Invoke a workflow (service action) through the gateway.
 *
 * Target: `POST {baseUrl}/actions/{service}/{workflowName}`.
 *
 * @example
 * const result = await runAction<CloseResult>(
 *   'accounting',
 *   'fiscal_period.close',
 *   { company_id: '31', year: 2026, month: 3, closed_by: 'alice' }
 * )
 *
 * Errors are surfaced as typed exceptions:
 * - ActionValidationError — HTTP 422 from Pydantic input validation;
 *   `.errors` is the field-by-field error list.
 * - ActionExecutionError  — execute() raised (error_kind='exception')
 *   or output validation failed post-commit ('validation_output').
 * - ActionError           — any other non-2xx status code.
 *
 * Success returns the workflow's data payload directly (already
 * unwrapped from WorkflowResult). Use `runActionRaw()` if you need
 * access to `events_emitted` or the full WorkflowResult envelope.
 */
export async function runAction<TOutput = unknown>(
  service: string,
  workflowName: string,
  input: Record<string, unknown> = {},
): Promise<TOutput> {
  const result = await runActionRaw<TOutput>(service, workflowName, input)
  if (!result.success) {
    throw new ActionExecutionError(
      service,
      workflowName,
      result.error_kind ?? 'exception',
      result.error_details ?? null,
      result.error ?? 'workflow execution failed',
    )
  }
  return result.data as TOutput
}

/**
 * Same as `runAction()` but returns the full WorkflowResult envelope
 * on success — useful when the caller wants inspect events_emitted
 * or surface success=false paths differently.
 *
 * Validation (422) and non-2xx (other) still throw.
 */
export async function runActionRaw<TOutput = unknown>(
  service: string,
  workflowName: string,
  input: Record<string, unknown> = {},
): Promise<WorkflowResult<TOutput>> {
  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
    ...(_getHeaders?.() ?? {}),
  }

  const res = await fetch(
    `${_url}/actions/${encodeURIComponent(service)}/${encodeURIComponent(workflowName)}`,
    {
      method: 'POST',
      headers,
      body: JSON.stringify(input ?? {}),
    },
  )

  if (res.status === 422) {
    const body = await res.json().catch(() => ({}))
    // Gateway proxies the service body wrapped in `detail: {...}`;
    // direct-to-service 422 has `detail: {workflow, error, errors}`.
    const detail = (body as any)?.detail ?? body
    const errors =
      (detail?.errors as WorkflowValidationErrorItem[] | undefined) ??
      (detail?.detail?.errors as WorkflowValidationErrorItem[] | undefined) ??
      []
    throw new ActionValidationError(service, workflowName, errors, body)
  }

  if (!res.ok) {
    const body = await res.json().catch(() => ({}))
    // A crashed workflow now answers 5xx, but the body is still the normal
    // WorkflowResult envelope (the server returns it deliberately so that
    // cross-service callers keep working). Surface it as the SAME
    // ActionExecutionError callers already handle — otherwise the useful
    // message would be replaced by a bare "status 500".
    // The gateway now forwards the body verbatim; older builds wrapped it in
    // `detail`. Accept both so a mixed deploy can't turn a readable domain
    // message into a bare "status 500".
    const raw = body as { detail?: unknown }
    const envelope = (
      raw && typeof raw === 'object' && raw.detail && typeof raw.detail === 'object'
        ? raw.detail
        : body
    ) as WorkflowResult<TOutput>
    if (envelope && typeof envelope === 'object' && envelope.success === false) {
      throw new ActionExecutionError(
        service,
        workflowName,
        envelope.error_kind ?? 'exception',
        envelope.error_details ?? null,
        envelope.error ?? 'workflow execution failed',
      )
    }
    throw new ActionError(service, workflowName, res.status, body)
  }

  return (await res.json()) as WorkflowResult<TOutput>
}

/**
 * A row from a service's `workflow_jobs` table (supergraph
 * AsyncWorkflowRunner). Returned by `enqueueAction()` and
 * `fetchActionJob()`.
 */
export interface WorkflowJobRow<TResult = unknown> {
  id: number
  workflow_name: string
  status: 'PENDING' | 'RUNNING' | 'COMPLETED' | 'FAILED'
  input_payload: Record<string, unknown> | null
  result: TResult | null
  /** WS-2 живий прогрес (`Workflow.report_progress()`). null поки workflow ще не звітував. */
  progress_done: number | null
  progress_total: number | null
  progress_note: string | null
  error: string | null
  error_kind: string | null
  error_details: unknown
  created_at: string | null
  started_at: string | null
  completed_at: string | null
  updated_at: string | null
  created_by: string | null
}

/**
 * Enqueue a workflow for fire-and-forget async execution.
 *
 * Hits `POST /actions/{service}/{name}?async=true` — the supergraph
 * gateway forwards the `async` flag to the owning service, which
 * inserts a `WorkflowJob` row (status=PENDING) and returns it
 * immediately (HTTP 202). The service's background AsyncWorkflowRunner
 * picks it up and runs it; poll `fetchActionJob()` until status is
 * COMPLETED/FAILED.
 *
 * Input validation still runs synchronously before enqueue, so a bad
 * input throws `ActionValidationError` just like `runAction()` — no
 * orphaned PENDING row is created.
 *
 * Requires the target service to be configured with a
 * `workflow_jobs_model` (else the gateway relays a 400).
 */
export async function enqueueAction<TResult = unknown>(
  service: string,
  workflowName: string,
  input: Record<string, unknown> = {},
  options: { initiatedBy?: string } = {},
): Promise<WorkflowJobRow<TResult>> {
  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
    ...(_getHeaders?.() ?? {}),
  }

  const qs = new URLSearchParams({ async: 'true' })
  if (options.initiatedBy) qs.set('initiated_by', options.initiatedBy)

  const res = await fetch(
    `${_url}/actions/${encodeURIComponent(service)}/${encodeURIComponent(
      workflowName,
    )}?${qs.toString()}`,
    {
      method: 'POST',
      headers,
      body: JSON.stringify(input ?? {}),
    },
  )

  if (res.status === 422) {
    const body = await res.json().catch(() => ({}))
    const detail = (body as any)?.detail ?? body
    const errors =
      (detail?.errors as WorkflowValidationErrorItem[] | undefined) ??
      (detail?.detail?.errors as WorkflowValidationErrorItem[] | undefined) ??
      []
    throw new ActionValidationError(service, workflowName, errors, body)
  }

  if (!res.ok) {
    const body = await res.json().catch(() => ({}))
    throw new ActionError(service, workflowName, res.status, body)
  }

  return (await res.json()) as WorkflowJobRow<TResult>
}

/**
 * Fetch an async workflow job by id (poll for status/result).
 *
 * Hits `GET /workflow/{service}/jobs/{id}` on the gateway.
 */
export async function fetchActionJob<TResult = unknown>(
  service: string,
  jobId: number,
): Promise<WorkflowJobRow<TResult>> {
  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
    ...(_getHeaders?.() ?? {}),
  }
  const res = await fetch(
    `${_url}/workflow/${encodeURIComponent(service)}/jobs/${jobId}`,
    { method: 'GET', headers },
  )
  if (!res.ok) {
    const body = await res.json().catch(() => ({}))
    throw new ActionError(service, `jobs/${jobId}`, res.status, body)
  }
  return (await res.json()) as WorkflowJobRow<TResult>
}

/**
 * Fetch the aggregated workflow schemas across all services from the
 * gateway. Shape mirrors `/__graph/workflows`:
 *
 *   { workflows: { [service]: { [workflowName]: schemaDef } } }
 *
 * Useful for discovery UIs and for TypeScript code generation.
 */
export async function fetchWorkflowSchemas(): Promise<{
  workflows: Record<string, Record<string, unknown>>
}> {
  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
    ...(_getHeaders?.() ?? {}),
  }
  const res = await fetch(`${_url}/__graph/workflows`, { method: 'GET', headers })
  if (!res.ok) {
    const err = await res.json().catch(() => ({}))
    throw new Error(extractError(err))
  }
  return res.json()
}

// ============================================================================
// Legacy aliases — same clean JSON, just different call signature
// ============================================================================

/** @deprecated Use `query` instead */
export const executeQuery = async <T>(entity: string, config: Record<string, unknown>): Promise<T[]> =>
  query<T[]>({ [entity]: config })

/** @deprecated Use `queryPaginated` instead */
export const executeQueryPaginated = async <T>(entity: string, config: Record<string, unknown>): Promise<PaginatedResult<T>> =>
  queryPaginated<T>({ [entity]: config })

/** @deprecated Use `queryOne` instead */
export const executeQueryOne = async <T>(entity: string, id: number, config?: Record<string, unknown>): Promise<T | null> =>
  queryOne<T>(entity, id, config)

/** @deprecated Use `mutate` instead */
export const executeMutation = mutate

// ============================================================================
// Types
// ============================================================================

export interface PaginatedResult<T> {
  items: T[]
  pagination: {
    totalCount: number
    limit: number
    offset: number
    has_next?: boolean
  }
}

export interface ForeignKeySchema {
  entity: string
  relationName: string
  labelField: string
}

export interface EntityFieldSchema {
  name: string
  type: string
  required: boolean
  formType: 'string' | 'integer' | 'float' | 'boolean' | 'date' | 'textarea' | 'email' | 'phone' | 'select'
  sortable: boolean
  filters: string[]
  foreignKey?: ForeignKeySchema
}

export interface EntityRelationSchema {
  target: string
  cardinality: 'one' | 'many'
  refField: string | null
}

export interface EntitySchema {
  name: string
  keys: string[]
  fields: Record<string, EntityFieldSchema>
  relations: Record<string, EntityRelationSchema>
  selectableRelations: string[]
}
