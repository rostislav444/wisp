// Wisp primary API — clean JSON approach
export {
  configureSupergraph as configureWisp,
  getSupergraphConfig as getWispConfig,
  configureSupergraph,
  getSupergraphConfig,
  subscribe,
  query,
  queryPaginated,
  queryOne,
  mutate,
  transact,
  TransactionError,
  fetchEntitySchema,
  runAction,
  runActionRaw,
  enqueueAction,
  fetchActionJob,
  fetchWorkflowSchemas,
  ActionValidationError,
  ActionError,
  ActionExecutionError,
} from './useSupergraph'

// Legacy aliases (backward compat with admin)
export {
  executeQuery,
  executeQueryPaginated,
  executeQueryOne,
  executeMutation,
} from './useSupergraph'

// Types
export type { SubscriptionHandle } from './useSupergraph'

export type {
  PaginatedResult,
  ForeignKeySchema,
  EntityFieldSchema,
  EntityRelationSchema,
  EntitySchema,
  WorkflowResult,
  WorkflowValidationErrorItem,
  WorkflowJobRow,
  TransactionStep,
  TransactionStepEntity,
  TransactionOnError,
  TransactionOptions,
  TransactionStepResult,
  TransactionResult,
} from './useSupergraph'

// Filter & ordering vocabulary referenced by generated query types
// (gateway `/__graph.ts` emitter + codegen CLI import these from here).
export type {
  StringFilter,
  NumberFilter,
  BooleanFilter,
  DateFilter,
  EnumFilter,
  JsonFilter,
  OrderingConfig,
} from './filters'
