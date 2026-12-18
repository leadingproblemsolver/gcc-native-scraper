'use client'

import { useEffect, useState } from 'react'
import { ActionButton, inputClass } from './action-button'
import { Callout, StepCard } from './step-card'
import { clearBatchCheckpoint, getAllPlaces, getBatchCheckpoint, saveBatchCheckpoint } from '@/lib/db'
import { toCanonicalJsonPayload, toCsv } from '@/lib/export'
import { normalizeOutscraper, summarizeOutscraperStatuses, type OutscraperMatchCounts, type RawOutscraperRow } from '@/lib/outscraper-normalize'
import { buildBatchAuditReport, buildRestaurantDedupKeys, type BatchAuditReport } from '@/lib/restaurant-criteria'
import type { BatchGenerationCheckpoint, DeliveryCountry, Place, PlaceUpdate } from '@/lib/types'

interface DeliveryPlatformsProps {
  country: DeliveryCountry
  onCountryChange: (country: DeliveryCountry) => void
  onImportTalabat: (places: PlaceUpdate[]) => Promise<void>
}

const DEFAULT_OUTSCRAPER_QUERIES = [
  'restaurants in Doha, Qatar',
  'restaurants in West Bay Doha, Qatar',
  'restaurants in The Pearl Qatar',
  'restaurants in Lusail, Qatar',
  'restaurants in Al Sadd Doha, Qatar',
  'restaurants in Souq Waqif Doha, Qatar',
  'restaurants in Al Wakrah, Qatar',
  'restaurants in Al Rayyan, Qatar',
].join('\n')

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value && typeof value === 'object' && !Array.isArray(value))
}

function isNormalizedPlace(value: unknown): value is PlaceUpdate {
  return isRecord(value) && typeof value.id === 'string' && ('_mask_version' in value || 'name_en' in value)
}

export function DeliveryPlatforms({ onImportTalabat }: DeliveryPlatformsProps) {
  const [importing, setImporting] = useState(false)
  const [importMessage, setImportMessage] = useState('')
  const [importCounts, setImportCounts] = useState<OutscraperMatchCounts | null>(null)
  const [queriesText, setQueriesText] = useState(DEFAULT_OUTSCRAPER_QUERIES)
  const [batchLimit, setBatchLimit] = useState<number>(1000)
  const [runningOutscraper, setRunningOutscraper] = useState(false)
  const [runningSerperBatch, setRunningSerperBatch] = useState(false)
  const [outscraperError, setOutscraperError] = useState('')
  const [serperAudit, setSerperAudit] = useState<BatchAuditReport | null>(null)
  const [serperPlaces, setSerperPlaces] = useState<PlaceUpdate[]>([])
  const [serperProgress, setSerperProgress] = useState<{ complete: number; total: number } | null>(null)
  const [serperCheckpoint, setSerperCheckpoint] = useState<BatchGenerationCheckpoint | null>(null)

  useEffect(() => {
    let active = true
    void getBatchCheckpoint().then((checkpoint) => {
      if (!active) return
      setSerperCheckpoint(checkpoint ?? null)
      if (checkpoint) {
        setSerperProgress({ complete: checkpoint.generatedIds.length, total: checkpoint.targetCount })
      }
    }).catch(() => undefined)

    const handlePlacesCleared = () => {
      setSerperCheckpoint(null)
      setSerperPlaces([])
      setSerperAudit(null)
      setSerperProgress(null)
    }
    window.addEventListener('krave:places-cleared', handlePlacesCleared)
    return () => {
      active = false
      window.removeEventListener('krave:places-cleared', handlePlacesCleared)
    }
  }, [])

  async function syncFromImportRoute(useFixtures = false) {
    setImportMessage('')
    setOutscraperError('')
    setImporting(true)
    try {
      const response = await fetch(useFixtures ? '/api/import?fixtures=1' : '/api/import', {
        headers: { accept: 'application/json' },
      })
      const result = (await response.json()) as {
        error?: string
        fileExists?: boolean
        sourceFile?: string
        places?: PlaceUpdate[]
        counts?: OutscraperMatchCounts
      }
      if (!response.ok) {
        throw new Error(result.error || `Import failed (${response.status}).`)
      }
      if (!result.fileExists) {
        setImportMessage('No raw_outscraper.jsonl file found yet. Generate a restaurant batch or upload a JSONL/JSON file.')
        setImportCounts(null)
        return
      }
      const places = result.places ?? []
      if (!places.length) {
        setImportMessage(`${result.sourceFile ?? 'raw_outscraper.jsonl'} is empty.`)
        setImportCounts(result.counts ?? null)
        return
      }
      await onImportTalabat(places)
      setImportCounts(result.counts ?? summarizeOutscraperStatuses(places))
      setImportMessage(
        `Synced ${places.length.toLocaleString()} rows from ${result.sourceFile ?? 'raw_outscraper.jsonl'} into browser storage in file order.`,
      )
    } catch (cause) {
      setImportMessage(cause instanceof Error ? cause.message : 'Could not sync raw_outscraper.jsonl.')
    } finally {
      setImporting(false)
    }
  }

  async function importFile(file?: File) {
    setImportMessage('')
    setOutscraperError('')
    if (!file) return
    setImporting(true)
    try {
      const text = await file.text()
      const trimmed = text.trim()
      let places: PlaceUpdate[] = []

      if (!trimmed) {
        throw new Error('The selected file is empty.')
      }

      if (trimmed.startsWith('{') && trimmed.includes('\n')) {
        const response = await fetch('/api/import', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ jsonl: trimmed }),
        })
        const result = (await response.json()) as {
          error?: string
          places?: PlaceUpdate[]
          counts?: OutscraperMatchCounts
        }
        if (!response.ok) throw new Error(result.error || 'Failed to parse JSONL file.')
        places = result.places ?? []
        setImportCounts(result.counts ?? summarizeOutscraperStatuses(places))
      } else {
        const parsed: unknown = JSON.parse(trimmed)
        if (isRecord(parsed) && Array.isArray(parsed.places)) {
          places = parsed.places.filter(isNormalizedPlace)
        } else if (Array.isArray(parsed)) {
          const rows = parsed.filter(isRecord) as RawOutscraperRow[]
          const seen = new Set<string>()
          for (let i = 0; i < rows.length; i++) {
            const raw = rows[i]
            const item = isNormalizedPlace(raw) && !('place_id' in raw) && !('full_address' in raw)
              ? ({ ...raw, rowIndex: typeof raw.rowIndex === 'number' ? raw.rowIndex : i } as PlaceUpdate)
              : normalizeOutscraper(raw, i).place
            if (seen.has(item.id)) continue
            seen.add(item.id)
            places.push(item)
          }
        } else if (isRecord(parsed)) {
          places = [normalizeOutscraper(parsed, 0).place]
        }
        setImportCounts(summarizeOutscraperStatuses(places))
      }

      if (!places.length) {
        throw new Error('No valid restaurant records were found in this file.')
      }

      await onImportTalabat(places)
      setImportMessage(`Imported ${places.length.toLocaleString()} unique restaurants into this browser.`)
    } catch (cause) {
      setImportMessage(cause instanceof Error ? cause.message : 'Could not read this file.')
    } finally {
      setImporting(false)
    }
  }

  async function runSerperReliableBatch(resume?: BatchGenerationCheckpoint) {
    setOutscraperError('')
    setImportMessage('')
    setRunningSerperBatch(true)
    setSerperProgress({ complete: 0, total: resume?.targetCount ?? batchLimit })

    let generated: PlaceUpdate[] = []
    let checkpoint: BatchGenerationCheckpoint = resume ?? {
      id: 'serper',
      targetCount: batchLimit,
      nextTaskOffset: 0,
      totalTasks: 0,
      generatedIds: [],
      stats: {
        duplicatesRemoved: 0,
        rejectedCount: 0,
        rejectionBreakdown: {},
        rawFetched: 0,
        apiCalls: 0,
        rawKeysObserved: [],
        failedQueries: [],
      },
      updatedAt: new Date().toISOString(),
    }
    let stats: BatchGenerationCheckpoint['stats'] = {
      ...checkpoint.stats,
      rejectionBreakdown: { ...checkpoint.stats.rejectionBreakdown },
      rawKeysObserved: [...checkpoint.stats.rawKeysObserved],
      failedQueries: [...checkpoint.stats.failedQueries],
    }
    let failureMessage = ''
    let completed = false

    try {
      const savedPlaces = await getAllPlaces()
      const savedById = new Map(savedPlaces.map((place) => [place.id, place]))
      if (resume) {
        generated = checkpoint.generatedIds
          .map((id) => savedById.get(id))
          .filter((place): place is Place => Boolean(place))
      }
      const seenKeys = new Set(savedPlaces.flatMap((place) => buildRestaurantDedupKeys(place)))
      checkpoint = {
        ...checkpoint,
        generatedIds: generated.map((place) => place.id),
        updatedAt: new Date().toISOString(),
      }
      await saveBatchCheckpoint(checkpoint)
      setSerperCheckpoint(checkpoint)
      setSerperPlaces(generated)

      let taskOffset = checkpoint.nextTaskOffset
      let totalTasks = checkpoint.totalTasks
      while (generated.length < checkpoint.targetCount && (totalTasks === 0 || taskOffset < totalTasks)) {
        const previousOffset = taskOffset
        const response = await fetch('/api/generate-batch', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            targetCount: checkpoint.targetCount - generated.length,
            maxPagesPerQuery: 2,
            concurrency: 8,
            taskOffset,
            taskLimit: 20,
            rowIndexOffset: generated.length,
            knownDedupKeys: [...seenKeys],
          }),
        })
        const result = (await response.json()) as {
          error?: string
          warning?: string
          audit?: BatchAuditReport & { apiCalls?: number; rawFetched?: number; rawKeysObserved?: string[] }
          places?: PlaceUpdate[]
          nextTaskOffset?: number
          totalTasks?: number
          done?: boolean
          failedQueries?: string[]
        }
        if (!response.ok) {
          throw new Error(result.error || `Serper batch failed (${response.status}).`)
        }

        let clientDuplicates = 0
        const accepted: PlaceUpdate[] = []
        for (const candidate of result.places ?? []) {
          const dedupKeys = buildRestaurantDedupKeys(candidate)
          if (dedupKeys.some((key) => seenKeys.has(key))) {
            clientDuplicates++
            continue
          }
          dedupKeys.forEach((key) => seenKeys.add(key))
          accepted.push({ ...candidate, rowIndex: generated.length + accepted.length })
        }

        if (accepted.length) await onImportTalabat(accepted)
        generated = [...generated, ...accepted]

        const rejectionBreakdown = { ...stats.rejectionBreakdown }
        for (const [reason, count] of Object.entries(result.audit?.rejectionBreakdown ?? {})) {
          rejectionBreakdown[reason] = (rejectionBreakdown[reason] ?? 0) + count
        }
        const rawKeysObserved = new Set([
          ...stats.rawKeysObserved,
          ...(result.audit?.rawKeysObserved ?? []),
        ])
        stats = {
          duplicatesRemoved: stats.duplicatesRemoved + (result.audit?.duplicatesRemoved ?? 0) + clientDuplicates,
          rejectedCount: stats.rejectedCount + (result.audit?.rejectedCount ?? 0),
          rejectionBreakdown,
          rawFetched: stats.rawFetched + (result.audit?.rawFetched ?? 0),
          apiCalls: stats.apiCalls + (result.audit?.apiCalls ?? 0),
          rawKeysObserved: [...rawKeysObserved].sort(),
          failedQueries: [...new Set([...stats.failedQueries, ...(result.failedQueries ?? [])])].slice(-100),
        }

        taskOffset = result.nextTaskOffset ?? taskOffset + 20
        totalTasks = result.totalTasks ?? totalTasks
        checkpoint = {
          ...checkpoint,
          nextTaskOffset: taskOffset,
          totalTasks,
          generatedIds: generated.map((place) => place.id),
          stats,
          updatedAt: new Date().toISOString(),
        }
        await saveBatchCheckpoint(checkpoint)
        setSerperCheckpoint(checkpoint)
        setSerperPlaces(generated)
        setSerperProgress({ complete: generated.length, total: checkpoint.targetCount })

        if (
          result.done ||
          generated.length >= checkpoint.targetCount ||
          (totalTasks > 0 && taskOffset >= totalTasks)
        ) {
          completed = true
          break
        }
        if (taskOffset <= previousOffset) {
          throw new Error('Generation stopped because the query cursor did not advance. The saved checkpoint is safe to resume.')
        }
      }

      completed = completed || generated.length >= checkpoint.targetCount || (totalTasks > 0 && taskOffset >= totalTasks)
    } catch (cause) {
      failureMessage = cause instanceof Error ? cause.message : 'Restaurant generation paused unexpectedly.'
    } finally {
      setSerperPlaces(generated)
      setSerperProgress({ complete: generated.length, total: checkpoint.targetCount })
      setSerperAudit(buildBatchAuditReport(generated as Place[], {
        targetCount: checkpoint.targetCount,
        duplicatesRemoved: stats.duplicatesRemoved,
        rejectedCount: stats.rejectedCount,
        rejectionBreakdown: stats.rejectionBreakdown,
      }))
      setImportCounts(summarizeOutscraperStatuses(generated))

      if (completed) {
        await clearBatchCheckpoint()
        setSerperCheckpoint(null)
      } else {
        setSerperCheckpoint(checkpoint)
      }

      const status = generated.length >= checkpoint.targetCount
        ? `Generated ${generated.length.toLocaleString()} unique qualifying restaurants.`
        : `Generated ${generated.length.toLocaleString()} of ${checkpoint.targetCount.toLocaleString()} requested restaurants; completed query results are saved.`
      const taskWarning = stats.failedQueries.length
        ? ` ${stats.failedQueries.length} search tasks reported provider errors.`
        : ''
      setImportMessage(`${status} ${stats.duplicatesRemoved.toLocaleString()} duplicates removed; ${stats.rejectedCount.toLocaleString()} non-qualifying rows filtered.${taskWarning}${failureMessage ? ` Resume is available: ${failureMessage}` : ''}`)
      setOutscraperError(failureMessage)
      setRunningSerperBatch(false)
    }
  }

  function downloadSerperOutput(format: 'json' | 'csv') {
    if (!serperPlaces.length) return
    const canonicalPlaces = serperPlaces as Place[]
    const content = format === 'json'
      ? JSON.stringify(toCanonicalJsonPayload(canonicalPlaces), null, 2)
      : `\uFEFF${toCsv(canonicalPlaces)}`
    const blob = new Blob([content], {
      type: format === 'json' ? 'application/json;charset=utf-8' : 'text/csv;charset=utf-8',
    })
    const url = URL.createObjectURL(blob)
    const anchor = document.createElement('a')
    anchor.href = url
    anchor.download = `qatar-restaurants-${serperPlaces.length}.${format}`
    document.body.appendChild(anchor)
    anchor.click()
    anchor.remove()
    window.setTimeout(() => URL.revokeObjectURL(url), 1000)
  }

  function startNewSerperBatch() {
    if (serperCheckpoint && !window.confirm('Start a new batch? Previously generated restaurants stay saved, but this resume cursor will be replaced.')) {
      return
    }
    void runSerperReliableBatch()
  }

  async function runOutscraperBatch(mode: 'canary' | 'batch') {
    setOutscraperError('')
    setImportMessage('')
    const queries = queriesText
      .split('\n')
      .map((line) => line.trim())
      .filter(Boolean)

    if (!queries.length) {
      setOutscraperError('Enter at least one Qatar restaurant search query.')
      return
    }

    setRunningOutscraper(true)
    try {
      const limit = mode === 'canary' ? 20 : batchLimit
      const response = await fetch('/api/outscraper', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          queries,
          limit: Math.min(limit, 1000),
          chunkSize: 250,
          mode,
          appendToJsonl: true,
        }),
      })
      const result = (await response.json()) as {
        error?: string
        places?: PlaceUpdate[]
        counts?: OutscraperMatchCounts
      }
      if (!response.ok) {
        throw new Error(result.error || `Outscraper request failed (${response.status}).`)
      }
      const places = result.places ?? []
      if (places.length) {
        await onImportTalabat(places)
      }
      setImportCounts(result.counts ?? summarizeOutscraperStatuses(places))
      setImportMessage(
        `Outscraper ${mode} complete: ${places.length.toLocaleString()} fresh unique restaurants appended to raw_outscraper.jsonl and saved to IndexedDB.`,
      )
    } catch (cause) {
      setOutscraperError(cause instanceof Error ? cause.message : 'Outscraper batch failed.')
    } finally {
      setRunningOutscraper(false)
    }
  }

  const busy = importing || runningOutscraper || runningSerperBatch

  return (
    <StepCard title="Qatar Restaurant Batch Generator & Pipeline">
      <Callout tone="sky">
        Generate up to <strong>5,000 unique Qatar restaurants</strong> in bounded Serper batches. Each completed batch is checkpointed to this browser&apos;s IndexedDB; exports use the canonical restaurant fields, leaving unavailable values null rather than guessing.
      </Callout>

      <div className="flex flex-col gap-3 rounded-lg border border-emerald-500/30 bg-emerald-950/20 p-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h3 className="text-base font-semibold text-slate-100">Checkpointed Qatar Restaurant Generator</h3>
            <p className="mt-1 text-xs leading-5 text-slate-300">
              Sweeps Qatar districts and food categories in 20-query chunks with multi-key deduplication, Qatar bounds checks, and resumable local checkpoints.
            </p>
          </div>
          <div className="flex items-center gap-2">
            <label htmlFor="serper-batch-limit" className="text-xs text-slate-300">Target count</label>
            <select
              id="serper-batch-limit"
              value={batchLimit}
              onChange={(e) => setBatchLimit(Number(e.target.value))}
              disabled={busy}
              className={`${inputClass} w-auto py-1.5 text-xs`}
            >
              <option value={250}>250</option>
              <option value={500}>500</option>
              <option value={1000}>1,000</option>
              <option value={2000}>2,000</option>
              <option value={5000}>5,000</option>
            </select>
          </div>
        </div>

        <div className="flex flex-wrap gap-2">
          <ActionButton
            tone="success"
            onClick={startNewSerperBatch}
            disabled={busy}
          >
            {runningSerperBatch ? `Generating ${batchLimit.toLocaleString()}…` : `Generate ${batchLimit.toLocaleString()} Restaurants (Serper)`}
          </ActionButton>
          {serperPlaces.length > 0 && (
            <>
              <ActionButton onClick={() => downloadSerperOutput('json')} disabled={busy}>Download JSON</ActionButton>
              <ActionButton onClick={() => downloadSerperOutput('csv')} disabled={busy}>Download CSV</ActionButton>
            </>
          )}
        </div>

        {serperProgress && (
          <div className="flex flex-col gap-2">
            <div
              className="h-2.5 overflow-hidden rounded-full bg-slate-800"
              role="progressbar"
              aria-label="Restaurant generation progress"
              aria-valuenow={Math.min(100, Math.round((serperProgress.complete / Math.max(serperProgress.total, 1)) * 100))}
              aria-valuemin={0}
              aria-valuemax={100}
            >
              <div
                className="h-full bg-emerald-400 transition-[width] duration-300"
                style={{ width: `${Math.min(100, (serperProgress.complete / Math.max(serperProgress.total, 1)) * 100)}%` }}
              />
            </div>
            <p className="text-xs text-slate-400" aria-live="polite">
              {runningSerperBatch ? 'Saved so far' : 'Latest batch'}: {serperProgress.complete.toLocaleString()} / {serperProgress.total.toLocaleString()} restaurants
            </p>
          </div>
        )}

        {serperCheckpoint && !runningSerperBatch && (
          <div className="flex flex-col gap-2 rounded-md border border-amber-400/30 bg-amber-400/10 p-3 text-sm text-amber-100">
            <p>
              An interrupted batch is saved at query {serperCheckpoint.nextTaskOffset.toLocaleString()} of {serperCheckpoint.totalTasks.toLocaleString()}. {serperCheckpoint.generatedIds.length.toLocaleString()} restaurants are already stored.
            </p>
            <div className="flex flex-wrap gap-2">
              <ActionButton tone="success" onClick={() => void runSerperReliableBatch(serperCheckpoint)}>
                Resume saved batch
              </ActionButton>
              <ActionButton onClick={() => void clearBatchCheckpoint().then(() => setSerperCheckpoint(null))}>
                Discard resume point
              </ActionButton>
            </div>
          </div>
        )}

        {serperAudit && (
          <div className="grid grid-cols-2 gap-2 text-xs sm:grid-cols-4 lg:grid-cols-6" data-testid="serper-audit-summary">
            <div className="rounded-md border border-slate-700 bg-slate-950 px-2.5 py-2">
              <div className="text-slate-400">Unique Generated</div>
              <div className="font-mono text-sm font-semibold text-emerald-300">{serperAudit.generatedCount.toLocaleString()} / {serperAudit.targetCount.toLocaleString()}</div>
            </div>
            <div className="rounded-md border border-slate-700 bg-slate-950 px-2.5 py-2">
              <div className="text-slate-400">Qatar Bounds</div>
              <div className="font-mono text-sm font-semibold text-slate-100">{serperAudit.coverage.withQatarBounds.toLocaleString()}</div>
            </div>
            <div className="rounded-md border border-slate-700 bg-slate-950 px-2.5 py-2">
              <div className="text-slate-400">With Phone</div>
              <div className="font-mono text-sm font-semibold text-slate-100">{serperAudit.coverage.withPhone.toLocaleString()}</div>
            </div>
            <div className="rounded-md border border-slate-700 bg-slate-950 px-2.5 py-2">
              <div className="text-slate-400">With Rating</div>
              <div className="font-mono text-sm font-semibold text-slate-100">{serperAudit.coverage.withRating.toLocaleString()}</div>
            </div>
            <div className="rounded-md border border-slate-700 bg-slate-950 px-2.5 py-2">
              <div className="text-slate-400">With Hours</div>
              <div className="font-mono text-sm font-semibold text-slate-100">{serperAudit.coverage.withHours.toLocaleString()}</div>
            </div>
            <div className="rounded-md border border-slate-700 bg-slate-950 px-2.5 py-2">
              <div className="text-slate-400">With Price Tier</div>
              <div className="font-mono text-sm font-semibold text-slate-100">{serperAudit.coverage.withPriceLevel.toLocaleString()}</div>
            </div>
            <div className="rounded-md border border-slate-700 bg-slate-950 px-2.5 py-2">
              <div className="text-slate-400">Average Completeness</div>
              <div className="font-mono text-sm font-semibold text-slate-100">{serperAudit.coverage.avgCompletenessPct}%</div>
            </div>
            <div className="rounded-md border border-slate-700 bg-slate-950 px-2.5 py-2">
              <div className="text-slate-400">Dups / Rejected</div>
              <div className="font-mono text-sm font-semibold text-amber-300">{serperAudit.duplicatesRemoved} / {serperAudit.rejectedCount}</div>
            </div>
          </div>
        )}
      </div>

      <div className="grid gap-4 lg:grid-cols-2">
        <div className="flex flex-col gap-3 rounded-lg border border-slate-700/60 bg-slate-950/60 p-4">
          <div>
            <h3 className="text-base font-semibold text-slate-100">Import Outscraper JSONL / Canonical JSON</h3>
            <p className="mt-1 text-xs leading-5 text-slate-400">
              Reads <code>raw_outscraper.jsonl</code> line-by-line via <code>/api/import</code>, classifies <code>scrape_status</code>, and persists rows into IndexedDB in file order.
            </p>
          </div>

          <div className="flex flex-wrap gap-2">
            <ActionButton
              tone="primary"
              onClick={() => void syncFromImportRoute(false)}
              disabled={busy}
            >
              {importing ? 'Importing…' : 'Sync raw_outscraper.jsonl'}
            </ActionButton>
            <ActionButton
              onClick={() => void syncFromImportRoute(true)}
              disabled={busy}
            >
              Load 6-Row QA Fixture
            </ActionButton>
          </div>

          <div className="flex flex-col gap-2">
            <label htmlFor="talabat-json" className="text-xs font-medium text-slate-300">
              Upload Outscraper (.jsonl / .json) or Talabat area JSON
            </label>
            <input
              id="talabat-json"
              type="file"
              accept="application/json,.json,.jsonl"
              disabled={busy}
              onChange={(event) => {
                void importFile(event.target.files?.[0])
                event.currentTarget.value = ''
              }}
              className="min-h-11 w-full rounded-md border border-slate-700 bg-slate-900 px-3 py-2 text-sm text-slate-200 file:mr-3 file:min-h-8 file:rounded file:border-0 file:bg-slate-800 file:px-3 file:text-xs file:text-slate-100"
            />
          </div>
        </div>

        <div className="flex flex-col gap-3 rounded-lg border border-slate-700/60 bg-slate-950/60 p-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h3 className="text-base font-semibold text-slate-100">Google Outscraper Batch (Optional)</h3>
              <p className="mt-1 text-xs leading-5 text-slate-400">
                Requires <code>OUTSCRAPER_API_KEY</code>. Chunked requests append raw rows; this route is capped at 1,000 rows per run.
              </p>
            </div>
          </div>

          <div className="flex flex-col gap-1.5">
            <label htmlFor="outscraper-queries" className="text-xs font-medium text-slate-300">
              Qatar search queries (one per line)
            </label>
            <textarea
              id="outscraper-queries"
              rows={3}
              value={queriesText}
              onChange={(e) => setQueriesText(e.target.value)}
              disabled={busy}
              className={`${inputClass} resize-y font-mono text-xs`}
            />
          </div>

          <div className="flex flex-wrap gap-2">
            <ActionButton
              tone="warn"
              onClick={() => void runOutscraperBatch('canary')}
              disabled={busy}
            >
              {runningOutscraper ? 'Running…' : 'Run 20-Row Canary'}
            </ActionButton>
            <ActionButton
              onClick={() => void runOutscraperBatch('batch')}
              disabled={busy}
            >
              {runningOutscraper ? 'Running…' : `Outscraper ${Math.min(batchLimit, 1000).toLocaleString()}`}
            </ActionButton>
          </div>
        </div>
      </div>

      {outscraperError && (
        <p className="rounded-md border border-red-500/40 bg-red-500/10 px-3 py-2 text-sm text-red-200" role="alert">
          {outscraperError}
        </p>
      )}
      {importMessage && (
        <p className="text-sm text-slate-300" role="status" aria-live="polite">
          {importMessage}
        </p>
      )}
      {importCounts && (
        <div className="flex flex-wrap gap-2 text-xs text-slate-300" data-testid="import-match-counts">
          <span className="rounded-md border border-slate-700 bg-slate-950 px-2.5 py-1">Total: {importCounts.total}</span>
          <span className="rounded-md border border-green-500/40 bg-green-500/10 px-2.5 py-1 text-green-300">matched_talabat: {importCounts.matched_talabat}</span>
          <span className="rounded-md border border-slate-600 bg-slate-800 px-2.5 py-1 text-slate-200">matched_no_talabat: {importCounts.matched_no_talabat}</span>
          <span className="rounded-md border border-amber-500/40 bg-amber-500/10 px-2.5 py-1 text-amber-300">partial: {importCounts.partial}</span>
          <span className="rounded-md border border-slate-700 bg-slate-900 px-2.5 py-1 text-slate-400">no_match: {importCounts.no_match}</span>
          <span className="rounded-md border border-red-500/40 bg-red-500/10 px-2.5 py-1 text-red-300">failed: {importCounts.failed}</span>
        </div>
      )}
    </StepCard>
  )
}
