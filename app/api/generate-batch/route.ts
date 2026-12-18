import { NextResponse } from 'next/server'
import {
  buildBatchAuditReport,
  evaluateRestaurantCandidate,
  serperPlaceToRawRow,
} from '@/lib/restaurant-criteria'
import { buildQatarSearchMatrix, type SearchQueryTask } from '@/lib/qatar-queries'
import type { Place, PlaceUpdate } from '@/lib/types'

const SERPER_MAPS_URL = 'https://google.serper.dev/maps'
const SERPER_PLACES_URL = 'https://google.serper.dev/places'

interface GenerateBatchBody {
  targetCount?: unknown
  customQueries?: unknown
  maxPagesPerQuery?: unknown
  concurrency?: unknown
  taskOffset?: unknown
  taskLimit?: unknown
  rowIndexOffset?: unknown
  knownDedupKeys?: unknown
}

interface SerperMapsResponse {
  places?: unknown
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value && typeof value === 'object' && !Array.isArray(value))
}

function boundedInteger(value: unknown, fallback: number, min: number, max: number): number {
  const parsed = typeof value === 'number' ? value : Number(value)
  if (!Number.isFinite(parsed)) return fallback
  return Math.min(max, Math.max(min, Math.floor(parsed)))
}

function retryAfterMs(value: string | null): number | undefined {
  if (!value) return undefined
  const seconds = Number(value)
  if (Number.isFinite(seconds)) return Math.max(0, seconds * 1000)
  const timestamp = Date.parse(value)
  return Number.isFinite(timestamp) ? Math.max(0, timestamp - Date.now()) : undefined
}

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms))

async function fetchSerperMapsPage(
  apiKey: string,
  task: SearchQueryTask,
  page: number,
  usePlacesFallback = false,
): Promise<Array<Record<string, unknown>>> {
  const endpoint = usePlacesFallback ? SERPER_PLACES_URL : SERPER_MAPS_URL
  const payload: Record<string, unknown> = { q: task.query, gl: 'qa', hl: 'en' }
  if (page > 1) payload.page = page
  if (!usePlacesFallback && task.ll) payload.ll = task.ll

  let lastError: Error | null = null
  for (let attempt = 0; attempt < 3; attempt++) {
    let response: Response
    try {
      response = await fetch(endpoint, {
        method: 'POST',
        headers: {
          'X-API-KEY': apiKey,
          'Content-Type': 'application/json',
        },
        body: JSON.stringify(payload),
        signal: AbortSignal.timeout(15_000),
        cache: 'no-store',
      })
    } catch (error) {
      lastError = error instanceof Error ? error : new Error(String(error))
      if (attempt < 2) await sleep(350 * (attempt + 1))
      continue
    }

    if (response.status === 429 || response.status >= 500) {
      const text = await response.text().catch(() => '')
      lastError = new Error(`Serper error (${response.status}): ${text.slice(0, 200)}`)
      if (attempt < 2) {
        const backoff = 500 * 2 ** attempt
        await sleep(Math.max(backoff, retryAfterMs(response.headers.get('retry-after')) ?? 0))
      }
      continue
    }

    if (!response.ok) {
      const text = await response.text().catch(() => '')
      throw new Error(`Serper error (${response.status}): ${text.slice(0, 200)}`)
    }

    try {
      const data = (await response.json()) as SerperMapsResponse
      return Array.isArray(data.places)
        ? data.places.filter(isRecord)
        : []
    } catch (error) {
      lastError = error instanceof Error ? error : new Error(String(error))
      if (attempt < 2) await sleep(350 * (attempt + 1))
    }
  }

  throw lastError ?? new Error('Serper request failed')
}

export async function POST(request: Request) {
  const serperKey = process.env.SERPER_API_KEY
  if (!serperKey) {
    return NextResponse.json(
      { error: 'Serper API is not configured. Add SERPER_API_KEY in Settings > Secrets.' },
      { status: 503 },
    )
  }
  const apiKey = serperKey

  const startedAt = Date.now()
  try {
    const parsedBody: unknown = await request.json().catch(() => null)
    if (!isRecord(parsedBody)) {
      return NextResponse.json({ error: 'Request body must be a JSON object.' }, { status: 400 })
    }
    const body = parsedBody as GenerateBatchBody
    const customQueries = Array.isArray(body.customQueries)
      ? body.customQueries.filter((query): query is string => typeof query === 'string')
      : undefined
    const tasks = buildQatarSearchMatrix(customQueries)
    const targetCount = boundedInteger(body.targetCount, 1000, 1, 5000)
    const maxPagesPerQuery = boundedInteger(body.maxPagesPerQuery, 2, 1, 3)
    const concurrency = boundedInteger(body.concurrency, 8, 1, 12)
    const taskOffset = boundedInteger(body.taskOffset, 0, 0, tasks.length)
    const taskLimit = boundedInteger(body.taskLimit, 20, 1, 40)
    const rowIndexOffset = boundedInteger(body.rowIndexOffset, 0, 0, 1_000_000)

    if (body.knownDedupKeys !== undefined && !Array.isArray(body.knownDedupKeys)) {
      return NextResponse.json({ error: 'knownDedupKeys must be an array of strings.' }, { status: 400 })
    }
    const rawKnownKeys = Array.isArray(body.knownDedupKeys) ? body.knownDedupKeys : []
    if (
      rawKnownKeys.length > 50_000 ||
      rawKnownKeys.some((key) => typeof key !== 'string' || key.length > 256)
    ) {
      return NextResponse.json(
        { error: 'knownDedupKeys exceeds the supported size or contains an invalid key.' },
        { status: 413 },
      )
    }

    const taskSlice = tasks.slice(taskOffset, taskOffset + taskLimit)
    const seenKeys = new Set(rawKnownKeys as string[])
    const acceptedPlaces: Place[] = []
    const rawKeysObserved = new Set<string>()
    const rejectionBreakdown: Record<string, number> = {}
    const failedQueries: string[] = []
    let duplicatesRemoved = 0
    let rejectedCount = 0
    let rawFetched = 0
    let apiCalls = 0
    let cursor = 0
    let lastErrorMessage = ''
    const generatedAt = new Date().toISOString()

    async function worker() {
      while (acceptedPlaces.length < targetCount) {
        const taskIndex = cursor++
        if (taskIndex >= taskSlice.length) return
        const task = taskSlice[taskIndex]

        for (let page = 1; page <= maxPagesPerQuery; page++) {
          if (acceptedPlaces.length >= targetCount) break
          let items: Array<Record<string, unknown>> = []

          try {
            apiCalls++
            items = await fetchSerperMapsPage(apiKey, task, page)
            if (items.length === 0 && page === 1) {
              apiCalls++
              items = await fetchSerperMapsPage(apiKey, { ...task, ll: undefined }, page, true)
            }
          } catch (error) {
            lastErrorMessage = error instanceof Error ? error.message : String(error)
            if (failedQueries.length < 50) {
              failedQueries.push(`${task.query}: ${lastErrorMessage.slice(0, 240)}`)
            }
            break
          }

          if (items.length === 0) break
          rawFetched += items.length

          for (const item of items) {
            for (const key of Object.keys(item)) rawKeysObserved.add(key)
            if (acceptedPlaces.length >= targetCount) break

            const provisionalIndex = rowIndexOffset + acceptedPlaces.length
            const rawRow = serperPlaceToRawRow(item, task, provisionalIndex)
            const evaluation = evaluateRestaurantCandidate(rawRow, provisionalIndex, 'serper_maps')
            if (!evaluation.accepted) {
              rejectedCount++
              const reason = evaluation.reason || 'unknown'
              rejectionBreakdown[reason] = (rejectionBreakdown[reason] ?? 0) + 1
              continue
            }

            if (evaluation.dedupKeys.some((key) => seenKeys.has(key))) {
              duplicatesRemoved++
              continue
            }

            for (const key of evaluation.dedupKeys) seenKeys.add(key)
            const rowIndex = rowIndexOffset + acceptedPlaces.length
            rawRow.rowIndex = rowIndex
            acceptedPlaces.push({
              ...(evaluation.place as PlaceUpdate),
              rowIndex,
              _mask_version: 0,
              updated_at: generatedAt,
            })
          }

          if (items.length < 18) break
        }
      }
    }

    await Promise.all(Array.from({ length: concurrency }, () => worker()))

    const targetReached = acceptedPlaces.length >= targetCount
    const nextTaskOffset = targetReached
      ? Math.min(taskOffset + cursor, tasks.length)
      : Math.min(taskOffset + taskSlice.length, tasks.length)
    const audit = buildBatchAuditReport(acceptedPlaces, {
      targetCount,
      duplicatesRemoved,
      rejectedCount,
      rejectionBreakdown,
    })

    return NextResponse.json({
      success: acceptedPlaces.length > 0,
      warning: failedQueries.length
        ? `${failedQueries.length} search task(s) failed after retries; completed rows are still returned.`
        : undefined,
      audit: {
        ...audit,
        provider: 'serper_maps',
        apiCalls,
        rawFetched,
        rawKeysObserved: [...rawKeysObserved].sort(),
        durationMs: Date.now() - startedAt,
        generatedAt,
      },
      taskOffset,
      nextTaskOffset,
      totalTasks: tasks.length,
      done: targetReached || nextTaskOffset >= tasks.length,
      failedQueries,
      places: acceptedPlaces,
    })
  } catch (error) {
    return NextResponse.json(
      { error: error instanceof Error ? error.message : 'Batch generation failed.' },
      { status: 500 },
    )
  }
}
