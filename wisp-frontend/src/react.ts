/**
 * Optional React entry point for use-supergraph.
 *
 * Deliberately tiny: a fetch-on-mount data hook with NO caching layer.
 * The core client (`./index`) stays framework-agnostic (zero deps, used by
 * the codegen CLI too); React lives only here behind the `/react` export so
 * importing the client never pulls React in.
 *
 * Usage:
 *   import { useQuery } from '@supergraph/use-supergraph/react'
 *   import { query } from '@supergraph/use-supergraph'
 *
 *   const { data, isLoading, error, refetch } = useQuery(
 *     () => query<Row[]>({ Invoice: { fields: ['id'], limit: 10 } }),
 *     [companyId],            // re-runs when these change
 *     { enabled: companyId !== null, initialData: [] },
 *   )
 */

import { useCallback, useEffect, useRef, useState } from 'react'

export interface UseQueryOptions<T> {
  /** When false, the fetcher is not run and isLoading stays false. */
  enabled?: boolean
  /** Value of `data` before the first successful fetch. */
  initialData?: T
}

export interface UseQueryResult<T> {
  data: T | undefined
  isLoading: boolean
  error: Error | null
  /** Imperatively re-run the fetcher (e.g. after a mutation). */
  refetch: () => void
}

/**
 * Run `fetcher` whenever `deps` change (and on mount), tracking
 * loading/error/data. No cache, no dedup, no background refetch — if you
 * need to re-pull after a write, call `refetch()` yourself.
 *
 * Stale responses are dropped: if `deps` change (or the component unmounts)
 * before an in-flight request resolves, its result is ignored.
 */
export function useQuery<T>(
  fetcher: () => Promise<T>,
  deps: ReadonlyArray<unknown> = [],
  options: UseQueryOptions<T> = {},
): UseQueryResult<T> {
  const { enabled = true, initialData } = options

  const [data, setData] = useState<T | undefined>(initialData)
  const [isLoading, setIsLoading] = useState<boolean>(enabled)
  const [error, setError] = useState<Error | null>(null)

  // Bumped by refetch() to force a re-run without changing caller deps.
  const [tick, setTick] = useState(0)
  const refetch = useCallback(() => setTick((t) => t + 1), [])

  // Keep the latest fetcher without making it a dependency (callers usually
  // pass an inline arrow, which would otherwise re-run every render).
  const fetcherRef = useRef(fetcher)
  fetcherRef.current = fetcher

  useEffect(() => {
    if (!enabled) {
      setIsLoading(false)
      return
    }
    let cancelled = false
    setIsLoading(true)
    setError(null)
    fetcherRef.current()
      .then((result) => {
        if (cancelled) return
        setData(result)
        setError(null)
      })
      .catch((e: unknown) => {
        if (cancelled) return
        setError(e instanceof Error ? e : new Error(String(e)))
      })
      .finally(() => {
        if (!cancelled) setIsLoading(false)
      })
    return () => {
      cancelled = true
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [enabled, tick, ...deps])

  return { data, isLoading, error, refetch }
}

import { subscribe, type SubscriptionHandle } from './useSupergraph'

// Re-export config from THIS module's copy of useSupergraph. The package ships
// two bundle entries ('.' and './react'), each with its own useSupergraph
// instance + its own `_url` global. Configuring via the root entry does NOT
// affect the `_url` that subscribe()/useSubscription() (here) read. Callers that
// use the WS hooks must configure through THIS export so the same instance's
// `_url` is set — otherwise the socket falls back to the default `/__graph`.
export {
  configureSupergraph as configureWisp,
  getSupergraphConfig as getWispConfig,
  configureSupergraph,
  getSupergraphConfig,
} from './useSupergraph'

/**
 * Subscribe to a gateway WebSocket entity stream for the lifetime of the
 * component. `onMessage` is called for each pushed row. Re-subscribes when
 * `deps` change. Disabled when `enabled === false`.
 *
 *   useSubscription<ReceiptDrafted>(
 *     "ReceiptDrafted",
 *     { company_id__eq: String(orgId) },
 *     (row) => setModal(row),
 *     [orgId],
 *     { enabled: orgId !== null },
 *   )
 */
export function useSubscription<T = unknown>(
  entity: string,
  filters: Record<string, unknown>,
  onMessage: (row: T) => void,
  deps: ReadonlyArray<unknown> = [],
  options: { enabled?: boolean; fields?: string[] } = {},
): void {
  const { enabled = true, fields } = options
  // Keep the latest callback without re-subscribing on every render.
  const cbRef = useRef(onMessage)
  cbRef.current = onMessage

  useEffect(() => {
    if (!enabled) return
    const handle: SubscriptionHandle = subscribe<T>(
      entity,
      filters,
      (row) => cbRef.current(row),
      fields ?? [],
    )
    return () => handle.close()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [entity, enabled, JSON.stringify(filters), ...deps])
}
