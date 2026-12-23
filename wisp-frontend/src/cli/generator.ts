#!/usr/bin/env node
/**
 * CLI tool to download TypeScript types from Supergraph backend
 * and generate React Query hooks
 *
 * Usage:
 *   npx use-supergraph generate --url http://localhost:8000/__graph.ts --output ./src/generated
 */

import fs from 'fs'
import path from 'path'

// CLI entry point
async function main() {
  const args = process.argv.slice(2)

  if (args.length === 0 || args.includes('--help') || args.includes('-h')) {
    console.log(`
use-supergraph generate - Download TypeScript types and generate React Query hooks

Usage:
  npx use-supergraph generate [options]

Options:
  --url <url>       Backend URL for TypeScript types (e.g., http://localhost:8000/__graph.ts)
  --output <path>   Output directory (default: ./src/generated)
  --filename <name> Output filename (default: supergraph.ts)
  -h, --help        Show this help message

Examples:
  npx use-supergraph generate --url http://localhost:8000/__graph.ts
  npx use-supergraph generate --url http://localhost:8000/__graph.ts --output ./src/types
`)
    process.exit(0)
  }

  const command = args[0]
  if (command !== 'generate') {
    console.error(`Unknown command: ${command}`)
    console.error('Use --help for usage information')
    process.exit(1)
  }

  let url: string | undefined
  let output = './src/generated'
  let filename = 'supergraph.ts'

  for (let i = 1; i < args.length; i++) {
    if (args[i] === '--url' && args[i + 1]) {
      url = args[++i]
    } else if (args[i] === '--output' && args[i + 1]) {
      output = args[++i]
    } else if (args[i] === '--filename' && args[i + 1]) {
      filename = args[++i]
    }
  }

  if (!url) {
    console.error('Error: --url is required')
    console.error('Example: npx use-supergraph generate --url http://localhost:8000/__graph.ts')
    process.exit(1)
  }

  try {
    console.log(`Fetching TypeScript types from ${url}...`)

    const response = await fetch(url)
    if (!response.ok) {
      throw new Error(`HTTP ${response.status}: ${response.statusText}`)
    }

    const typescript = await response.text()

    // Validate response looks like TypeScript
    if (!typescript.includes('export') && !typescript.includes('interface')) {
      console.error('Warning: Response does not look like TypeScript code')
      console.error('Make sure the URL ends with /__graph.ts')
    }

    // Transform the file - replace createTypedHooks with generated hooks
    const transformed = transformToHooks(typescript)

    // Count entities
    const entityMatches = transformed.match(/export const (\w+)Hooks = \{/g)
    const entityCount = entityMatches ? entityMatches.length : 0
    console.log(`Generated hooks for ${entityCount} entities`)

    // Ensure output directory exists
    const outputDir = path.resolve(process.cwd(), output)
    if (!fs.existsSync(outputDir)) {
      fs.mkdirSync(outputDir, { recursive: true })
    }

    // Write types file
    const outputFile = path.join(outputDir, filename)
    fs.writeFileSync(outputFile, transformed)

    console.log(`Types and hooks written to: ${outputFile}`)
    console.log('Done!')
  } catch (error) {
    console.error('Error:', (error as Error).message)
    process.exit(1)
  }
}

/**
 * Transform the backend-generated TypeScript to include React Query hooks
 */
function transformToHooks(source: string): string {
  // Extract all entity names from createTypedHooks calls
  const entityPattern = /export const (\w+)Hooks = createTypedHooks<[\s\S]*?>\('(\w+)'\)/g
  const entities: Array<{ varName: string; entityName: string }> = []

  let match
  while ((match = entityPattern.exec(source)) !== null) {
    entities.push({ varName: match[1], entityName: match[2] })
  }

  if (entities.length === 0) {
    console.log('No createTypedHooks calls found, returning original file')
    return source
  }

  // Replace the import statement
  let result = source.replace(
    /import \{ createTypedHooks \} from '@supergraph\/use-supergraph'\n/,
    `'use client'\n\nimport { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'\nimport { executeQuery, executeQueryOne, executeQueryPaginated, executeMutation } from '@supergraph/use-supergraph'\n`
  )

  // Remove UseSupergraphOptions and UseMutationOptions from the import if they exist
  result = result.replace(
    /import type \{[\s\S]*?\} from '@supergraph\/use-supergraph'/,
    (match) => {
      // Keep only filter types
      return `import type {
  StringFilter,
  NumberFilter,
  BooleanFilter,
  DateFilter,
  EnumFilter,
  JsonFilter,
  OrderingConfig,
  PaginatedResult,
} from '@supergraph/use-supergraph'`
    }
  )

  // Replace each createTypedHooks call with generated hooks
  for (const { varName, entityName } of entities) {
    const hookPattern = new RegExp(
      `export const ${varName}Hooks = createTypedHooks<[\\s\\S]*?>\\('${entityName}'\\)`,
      'g'
    )

    const generatedHooks = generateHooksForEntity(varName, entityName)
    result = result.replace(hookPattern, generatedHooks)
  }

  return result
}

/**
 * Generate React Query hooks for a specific entity
 */
function generateHooksForEntity(varName: string, entityName: string): string {
  return `export const ${varName}Hooks = {
  /**
   * Query multiple ${entityName} items
   */
  useMany(
    config: ${varName}QueryConfig,
    options?: { enabled?: boolean; staleTime?: number; gcTime?: number; refetchOnWindowFocus?: boolean }
  ) {
    return useQuery({
      queryKey: ['supergraph', '${entityName}', 'many', config],
      queryFn: () => executeQuery<${varName}>('${entityName}', config as Record<string, unknown>),
      enabled: options?.enabled ?? true,
      staleTime: options?.staleTime,
      gcTime: options?.gcTime,
      refetchOnWindowFocus: options?.refetchOnWindowFocus,
    })
  },

  /**
   * Query multiple ${entityName} items with pagination
   */
  useManyPaginated(
    config: ${varName}QueryConfig,
    options?: { enabled?: boolean; staleTime?: number; gcTime?: number; refetchOnWindowFocus?: boolean }
  ) {
    return useQuery({
      queryKey: ['supergraph', '${entityName}', 'paginated', config],
      queryFn: () => executeQueryPaginated<${varName}>('${entityName}', config as Record<string, unknown>),
      enabled: options?.enabled ?? true,
      staleTime: options?.staleTime,
      gcTime: options?.gcTime,
      refetchOnWindowFocus: options?.refetchOnWindowFocus,
    })
  },

  /**
   * Query a single ${entityName} by ID
   */
  useOne(
    id: number | null | undefined,
    config?: Omit<${varName}QueryConfig, 'filters' | 'limit'>,
    options?: { enabled?: boolean; staleTime?: number; gcTime?: number; refetchOnWindowFocus?: boolean }
  ) {
    return useQuery({
      queryKey: ['supergraph', '${entityName}', 'one', id, config],
      queryFn: () => executeQueryOne<${varName}>('${entityName}', id!, config as Record<string, unknown>),
      enabled: (options?.enabled ?? true) && id != null && id > 0,
      staleTime: options?.staleTime,
      gcTime: options?.gcTime,
      refetchOnWindowFocus: options?.refetchOnWindowFocus,
    })
  },

  /**
   * Create a new ${entityName}
   */
  useCreate(options?: { onSuccess?: (data: ${varName}) => void; onError?: (error: Error) => void }) {
    const queryClient = useQueryClient()
    return useMutation({
      mutationFn: (data: ${varName}CreateInput) => executeMutation<${varName}>('create', '${entityName}', data),
      onSuccess: (data) => {
        queryClient.invalidateQueries({ queryKey: ['supergraph', '${entityName}'] })
        options?.onSuccess?.(data)
      },
      onError: options?.onError,
    })
  },

  /**
   * Update a ${entityName}
   */
  useUpdate(options?: { onSuccess?: (data: ${varName}) => void; onError?: (error: Error) => void }) {
    const queryClient = useQueryClient()
    return useMutation({
      mutationFn: (data: ${varName}UpdateInput) => executeMutation<${varName}>('update', '${entityName}', data),
      onSuccess: (data) => {
        queryClient.invalidateQueries({ queryKey: ['supergraph', '${entityName}'] })
        options?.onSuccess?.(data)
      },
      onError: options?.onError,
    })
  },

  /**
   * Delete a ${entityName}
   */
  useDelete(options?: { onSuccess?: (data: ${varName}) => void; onError?: (error: Error) => void }) {
    const queryClient = useQueryClient()
    return useMutation({
      mutationFn: (id: number) => executeMutation<${varName}>('delete', '${entityName}', { id }),
      onSuccess: (data) => {
        queryClient.invalidateQueries({ queryKey: ['supergraph', '${entityName}'] })
        options?.onSuccess?.(data)
      },
      onError: options?.onError,
    })
  },
}`
}

main()
