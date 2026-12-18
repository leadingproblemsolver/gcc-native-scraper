import { afterEach, describe, expect, it, vi } from 'vitest'
import { POST } from './route'

const restaurant = {
  placeId: 'ChIJ_test_restaurant',
  title: 'Blue Lantern Restaurant',
  address: 'West Bay Doha, Qatar',
  latitude: 25.32,
  longitude: 51.53,
  category: 'Restaurant',
  phoneNumber: '+974 4412 3456',
  rating: 4.6,
  ratingCount: 120,
  openingHours: ['Monday: 9:00 AM–10:00 PM'],
}

function makeRequest(body: Record<string, unknown>) {
  return new Request('http://localhost/api/generate-batch', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
}

afterEach(() => {
  vi.unstubAllGlobals()
  vi.unstubAllEnvs()
})

describe('POST /api/generate-batch', () => {
  it('returns a canonical row and the next query cursor for one bounded chunk', async () => {
    vi.stubEnv('SERPER_API_KEY', 'test-key')
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ places: [restaurant] }), { status: 200 })))

    const response = await POST(makeRequest({
      targetCount: 10,
      taskOffset: 0,
      taskLimit: 1,
      maxPagesPerQuery: 1,
      concurrency: 1,
    }))
    const result = await response.json()

    expect(response.status).toBe(200)
    expect(result.places).toHaveLength(1)
    expect(result.places[0]).toMatchObject({
      id: 'ChIJ_test_restaurant',
      restaurantName: 'Blue Lantern Restaurant',
      rowIndex: 0,
      phone: '+974 4412 3456',
    })
    expect(result.nextTaskOffset).toBe(1)
    expect(result.done).toBe(false)
    expect(result.audit.coverage.withPriceLevel).toBe(0)
  })

  it('filters rows already checkpointed in earlier chunks', async () => {
    vi.stubEnv('SERPER_API_KEY', 'test-key')
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ places: [restaurant] }), { status: 200 })))

    const response = await POST(makeRequest({
      targetCount: 10,
      taskOffset: 0,
      taskLimit: 1,
      maxPagesPerQuery: 1,
      concurrency: 1,
      knownDedupKeys: ['id:ChIJ_test_restaurant'],
    }))
    const result = await response.json()

    expect(response.status).toBe(200)
    expect(result.places).toHaveLength(0)
    expect(result.audit.duplicatesRemoved).toBe(1)
    expect(result.nextTaskOffset).toBe(1)
  })

  it('fails closed when the provider key is not configured', async () => {
    vi.stubEnv('SERPER_API_KEY', '')

    const response = await POST(makeRequest({ targetCount: 1 }))
    const result = await response.json()

    expect(response.status).toBe(503)
    expect(result.error).toContain('SERPER_API_KEY')
  })
})
