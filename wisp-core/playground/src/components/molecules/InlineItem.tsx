import clsx from 'clsx'
import { ChevronIcon } from '@atoms/icons/ChevronIcon'
import { FieldItem } from './FieldItem'
import type { Graph, Field } from '@/types'

export interface InlineItemProps {
  /** Inline name (entity name lowercase, e.g., "property") */
  inlineName: string
  /** Target entity name (e.g., "Property") */
  targetEntity: string
  /** FK field in target entity that points back (e.g., "parent_id") */
  fkField: string
  /** Current entity path */
  path: string
  /** Graph schema */
  graph: Graph
  /** Selected inline fields: { path: { inlineName: ["id", "name"] } } */
  selectedInlines: Record<string, Record<string, string[]>>
  /** Expanded paths for UI state */
  expandedPaths: Record<string, boolean>
  onToggleExpand: (expandPath: string) => void
  onToggleField: (path: string, inlineName: string, field: string) => void
  onSelectAll: (path: string, inlineName: string, fields: string[]) => void
  onClearFields: (path: string, inlineName: string) => void
}

export function InlineItem({
  inlineName,
  targetEntity,
  fkField,
  path,
  graph,
  selectedInlines,
  expandedPaths,
  onToggleExpand,
  onToggleField,
  onSelectAll,
  onClearFields,
}: InlineItemProps) {
  const inlinePath = `${path}.inline.${inlineName}`
  const isExpanded = expandedPaths[inlinePath]
  const targetEntityDef = graph.entities[targetEntity]
  const targetFields: Array<[string, Field]> = targetEntityDef
    ? Object.entries(targetEntityDef.fields || {})
    : []

  const pathInlines = selectedInlines[path] || {}
  const selectedFieldsList = pathInlines[inlineName] || []
  const selectedCount = selectedFieldsList.length

  return (
    <div>
      <div
        className={clsx(
          'flex items-center gap-2 py-1 px-2 hover:bg-gray-800/50 rounded cursor-pointer',
          selectedCount > 0 && 'bg-teal-900/20'
        )}
        onClick={() => onToggleExpand(inlinePath)}
      >
        <ChevronIcon expanded={isExpanded} />
        <span className="text-sm text-teal-400 font-mono flex-1 truncate">{inlineName}</span>
        <span className="text-xs bg-teal-900/50 text-teal-300 px-1.5 rounded">
          1:N
        </span>
        {selectedCount > 0 && (
          <span className="text-xs bg-teal-500 text-white w-5 h-5 rounded-full flex items-center justify-center">
            {selectedCount}
          </span>
        )}
      </div>

      {isExpanded && targetEntityDef && (
        <div className="ml-3 py-1">
          <div className="flex items-center gap-2 mb-1 px-2 text-xs">
            <span className="text-gray-500">{targetEntity}</span>
            <span className="text-gray-600">via</span>
            <span className="text-gray-400 font-mono">{fkField}</span>
            <span className="text-gray-600">·</span>
            <button
              onClick={(e) => {
                e.stopPropagation()
                onSelectAll(path, inlineName, targetFields.map(([n]) => n))
              }}
              className="text-teal-400 hover:text-teal-300"
            >
              all
            </button>
            <span className="text-gray-600">·</span>
            <button
              onClick={(e) => {
                e.stopPropagation()
                onClearFields(path, inlineName)
              }}
              className="text-gray-500 hover:text-gray-300"
            >
              clear
            </button>
          </div>
          {targetFields.map(([fieldName, field]) => (
            <FieldItem
              key={fieldName}
              name={fieldName}
              field={field}
              path={inlinePath}
              selected={selectedFieldsList.includes(fieldName)}
              onToggle={(_, field) => onToggleField(path, inlineName, field)}
            />
          ))}
        </div>
      )}
    </div>
  )
}
