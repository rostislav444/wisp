/**
 * Filter & ordering vocabulary for generated Supergraph query types.
 *
 * The gateway's TypeScript emitter (`/__graph.ts`) and the codegen CLI both
 * reference these names as imports from `@supergraph/use-supergraph`, e.g.
 *
 *   import type { StringFilter, NumberFilter, EnumFilter, OrderingConfig }
 *     from '@supergraph/use-supergraph'
 *
 *   interface AccountFilters {
 *     code?: StringFilter
 *     id?: NumberFilter
 *     status?: EnumFilter<'OPEN' | 'CLOSED'>
 *   }
 *   interface AccountQueryConfig {
 *     ordering?: OrderingConfig<AccountFields>[]
 *   }
 *
 * They must therefore be exported from this package's root. A filter value is
 * either a bare value (equality) or an object of supergraph operator keys
 * (`__in`, `__gt`, `__lt`, `__gte`, `__lte`, `__ne`, …). Operators are kept
 * permissive on purpose — the gateway is the source of truth for which ones a
 * given column supports; these types exist to make the generated config
 * objects compile and give callers reasonable autocomplete.
 */

/** Comparison operators shared by ordered scalar filters. */
interface RangeOperators<T> {
  __gt?: T
  __gte?: T
  __lt?: T
  __lte?: T
  __ne?: T
  __in?: T[]
  __nin?: T[]
}

/** Filter for string columns. */
export type StringFilter =
  | string
  | (RangeOperators<string> & {
      __like?: string
      __ilike?: string
      __contains?: string
      __startswith?: string
      __endswith?: string
      __isnull?: boolean
    })

/** Filter for numeric columns (int / float / decimal-as-number). */
export type NumberFilter =
  | number
  | (RangeOperators<number> & { __isnull?: boolean })

/** Filter for boolean columns. */
export type BooleanFilter = boolean | { __ne?: boolean; __isnull?: boolean }

/** Filter for date / datetime columns (ISO-8601 strings). */
export type DateFilter =
  | string
  | (RangeOperators<string> & { __isnull?: boolean })

/** Filter for enum columns, parameterised by the allowed union. */
export type EnumFilter<T extends string = string> =
  | T
  | { __ne?: T; __in?: T[]; __nin?: T[]; __isnull?: boolean }

/** Filter for JSON columns — equality only, plus null check. */
export type JsonFilter =
  | unknown
  | { __isnull?: boolean }

/**
 * One ordering clause. Two equivalent shapes are accepted, matching real
 * call sites across the apps:
 *   - Django-style string: `"name"` (asc) or `"-name"` (desc)
 *   - explicit object: `{ field: "name", direction: "asc" }`
 *
 * Used by generated `<Entity>QueryConfig.order` (canon) and its legacy
 * sibling `.ordering` (@deprecated — kept because the codegen used to emit
 * only `ordering?`, and ~63 live call sites still write that key; the
 * backend request parser accepts both, `order` wins if both are present).
 * Write `order` in new code.
 */
export type OrderingConfig<TField extends string = string> =
  | TField
  | `-${TField}`
  | { field: TField; direction?: 'asc' | 'desc' }
