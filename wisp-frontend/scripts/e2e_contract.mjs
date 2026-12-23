#!/usr/bin/env node
/**
 * Real HTTP E2E contract verifier for @supergraph/use-supergraph against a live
 * Supergraph monolith server.
 *
 * Usage:
 *   node scripts/e2e_contract.mjs --url http://127.0.0.1:8765
 */

import assert from 'node:assert/strict'
import {
  ActionValidationError,
  configureSupergraph,
  fetchEntitySchema,
  fetchWorkflowSchemas,
  mutate,
  query,
  queryOne,
  queryPaginated,
  runAction,
  transact,
} from '../dist/index.mjs'

function parseUrlArg() {
  const idx = process.argv.indexOf('--url')
  if (idx === -1 || !process.argv[idx + 1]) {
    throw new Error('Missing required --url argument')
  }
  return process.argv[idx + 1].replace(/\/$/, '')
}

async function run() {
  const baseUrl = parseUrlArg()
  let activeHeaders = { 'x-role': 'superadmin' }

  configureSupergraph({
    url: baseUrl,
    getAuthHeaders: () => activeHeaders,
  })

  // 1. Custom REST endpoints alongside Supergraph
  const importRes = await fetch(`${baseUrl}/api/catalog/import`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      brand_slug: 'adidas',
      brand_name: 'Adidas',
      country: 'DE',
      products: [
        { sku: 'AD-100', title: 'Ultraboost Light', price_cents: 19000, status: 'published' },
        { sku: 'AD-200', title: 'Samba Classic', price_cents: 11000, status: 'published' },
      ],
    }),
  })
  assert.equal(importRes.status, 200)
  const importJson = await importRes.json()
  assert.equal(importJson.imported, 2)

  const featuredRes = await fetch(`${baseUrl}/api/catalog/featured`)
  assert.equal(featuredRes.status, 200)
  const featured = await featuredRes.json()
  assert.equal(featured.items.length, 2)
  assert.equal(featured.items[0].sku, 'AD-100')

  // 2. Mutations: create, update, transact
  const nike = await mutate('create', 'Brand', {
    slug: 'nike',
    name: 'Nike',
    country: 'US',
    is_active: true,
  })
  assert.ok(nike.id, 'Brand create returned id')

  const pegasus = await mutate('create', 'Product', {
    brand_id: nike.id,
    sku: 'NK-100',
    title: 'Air Zoom Pegasus',
    status: 'published',
    price_cents: 13000,
    is_active: true,
  })
  assert.ok(pegasus.id, 'Product create returned id')

  await mutate('update', 'Product', {
    id: pegasus.id,
    price_cents: 14500,
  })

  const fetchedOne = await queryOne('Product', pegasus.id, {
    fields: ['id', 'sku', 'price_cents'],
  })
  assert.equal(fetchedOne?.price_cents, 14500)

  // Saga transaction creating brand + product atomically
  const txRes = await transact([
    { create: { Brand: { data: { slug: 'puma', name: 'Puma', country: 'DE', is_active: true } } }, as: '$brand' },
    {
      create: {
        Product: {
          data: {
            brand_id: '$brand.id',
            sku: 'PM-100',
            title: 'Velocity Nitro',
            status: 'draft',
            price_cents: 12500,
            is_active: true,
          },
        },
      },
      as: '$product',
    },
  ])
  assert.equal(txRes.results.length, 2)
  assert.ok(txRes.variables.brand?.id)

  // 3. Filters + ordering
  const filtered = await query({
    Product: {
      fields: ['id', 'sku', 'title', 'price_cents'],
      filters: { price_cents__gte: 13000 },
      order: ['-price_cents'],
    },
  })
  assert.equal(filtered.length, 2)
  assert.equal(filtered[0].sku, 'AD-100')
  assert.equal(filtered[1].sku, 'NK-100')

  const icontainsRows = await query({
    Product: {
      fields: ['id', 'sku', 'title'],
      filters: { title__icontains: 'pegasus' },
    },
  })
  assert.equal(icontainsRows.length, 1)
  assert.equal(icontainsRows[0].sku, 'NK-100')

  // 4. Pagination
  const page1 = await queryPaginated({
    Product: {
      fields: ['id', 'sku'],
      order: ['id'],
      limit: 2,
      offset: 0,
    },
  })
  assert.equal(page1.items.length, 2)
  assert.equal(page1.pagination.totalCount, 4)
  assert.equal(page1.pagination.has_next, true)

  const page2 = await queryPaginated({
    Product: {
      fields: ['id', 'sku'],
      order: ['id'],
      limit: 2,
      offset: 2,
    },
  })
  assert.equal(page2.items.length, 2)
  assert.equal(page2.pagination.has_next, false)

  // 5. Expand (same-domain Product -> Brand)
  const expandedProducts = await query({
    Product: {
      fields: ['id', 'sku'],
      filters: { sku__eq: 'NK-100' },
      expand: { brand: ['id', 'slug', 'name'] },
    },
  })
  assert.equal(expandedProducts.length, 1)
  assert.equal(expandedProducts[0].brand?.slug, 'nike')

  // 6. Aggregate + group_by
  const agg = await query({
    Product: {
      group_by: ['brand_id'],
      aggregate: [
        { fn: 'count', as: 'cnt' },
        { fn: 'sum', field: 'price_cents', as: 'sum_price' },
      ],
    },
  })
  assert.equal(agg.length, 3)
  const adidasAgg = agg.find((r) => r.brand_id === importJson.brand_id)
  assert.equal(adidasAgg?.cnt, 2)
  assert.equal(adidasAgg?.sum_price, 30000)

  // 7. Workflows: valid execution + 422 ActionValidationError
  const order10 = await runAction('orders', 'orders.create_order', {
    company_id: 10,
    product_id: pegasus.id,
    qty: 2,
  })
  assert.equal(order10.total_cents, 29000)
  assert.equal(order10.sku, 'NK-100')

  await runAction('orders', 'orders.create_order', {
    company_id: 20,
    product_id: txRes.variables.product.id,
    qty: 1,
  })

  await assert.rejects(
    () => runAction('orders', 'orders.create_order', { company_id: 10, product_id: pegasus.id, qty: 0 }),
    (err) => err instanceof ActionValidationError && err.errors.length > 0,
  )

  // 8. IAM tenant isolation + cross-domain expand (Order -> Product)
  activeHeaders = { 'x-role': 'user', 'x-company-id': '10' }
  const tenantOrders = await query({
    Order: {
      fields: ['id', 'company_id', 'qty', 'total_cents'],
      expand: { product: ['id', 'sku', 'title'] },
    },
  })
  assert.equal(tenantOrders.length, 1)
  assert.equal(tenantOrders[0].company_id, 10)
  assert.equal(tenantOrders[0].product?.sku, 'NK-100')

  await assert.rejects(
    () =>
      mutate('create', 'Order', {
        company_id: 20,
        product_id: pegasus.id,
        qty: 1,
        total_cents: 14500,
      }),
    /компані|denied|forbidden|cross_tenant|Access/i,
  )

  // 9. Introspection endpoints (entity schema + workflow schemas)
  activeHeaders = { 'x-role': 'superadmin' }
  const productSchema = await fetchEntitySchema('Product')
  assert.equal(productSchema.fields.brand_id.foreignKey?.entity, 'Brand')

  const wfSchemas = await fetchWorkflowSchemas()
  assert.ok(wfSchemas.workflows?.orders?.['orders.create_order'])

  // 10. Delete + confirm removed
  await mutate('delete', 'Product', { id: txRes.variables.product.id })
  const deletedProduct = await queryOne('Product', txRes.variables.product.id, { fields: ['id'] })
  assert.equal(deletedProduct, null)

  console.log('E2E_CONTRACT_OK')
}

run().catch((err) => {
  console.error('E2E_CONTRACT_FAILED:', err)
  process.exit(1)
})
