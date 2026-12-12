import { isAxiosError } from 'axios'
import { apiClient } from '@/api/client'
import { runOnWorker, workersAvailable } from './backtestWorker'
import type {
  BacktestMessage,
  RunInstrument,
  RunStop,
  ServedBars,
} from './backtestWorkerProtocol'
import { factsFor, type InstrumentFacts } from './instrumentFacts'
import { compileSource, type CompileResult, type EditorDiagnostic } from './openscriptFiles'
import { finerThanChart, languageInterval } from './openscriptIntervals'

export type { RunInstrument, RunStop } from './backtestWorkerProtocol'

/** Maximum bars accepted for each historical series. */
export const MAX_BARS = 100000

/** What the history API answers with, one object per bar. */
interface HistoryRow {
  timestamp: number
  open: number
  high: number
  low: number
  close: number
  volume?: number
  oi?: number
}

/** One bar as the engine reads it. Every field may be absent; a hole is a hole. */
export interface EngineBar {
  time: number | null
  open: number | null
  high: number | null
  low: number | null
  close: number | null
  volume: number | null
  oi: number | null
}

/**
 * The instrument facts the money depends on.
 *
 * Read from the platform rather than assumed, because a tick size and a lot
 * size that were guessed produce a report that is wrong in a way nobody can see:
 * the trades are right, the shape of the curve is right, and every figure in
 * money is out by a factor. `usedFallback` says when that happened so the panel
 * can tell the reader rather than quietly showing them a number.
 */
export interface Contract {
  currency: string
  symbol: string
  exchange: string
  tickSize: number
  lotSize: number
  pointValue: number
  digits: number
  usedFallback: boolean
}

const FALLBACK_TICK = 0.05
const FALLBACK_LOT = 1

export interface BacktestRequest {
  file: string
  source: string
  /**
   * Values for the script's own `input()` declarations, for the run only.
   *
   * Only what a trader changed. An input left alone is absent, so the engine
   * resolves the declaration's own default rather than a copy of it made here.
   */
  inputs?: Readonly<Record<string, unknown>>
  symbol: string
  exchange: string
  interval: string
  startDate: string
  endDate: string
  apiKey: string
  signal?: AbortSignal
  onProgress?: (phase: string) => void
}

type HistoryQuery = Pick<BacktestRequest, 'symbol' | 'exchange' | 'interval' | 'startDate' | 'endDate' | 'apiKey' | 'signal'>

interface CachedHistory {
  bars: EngineBar[]
  expires: number
}

interface BacktestCache {
  history: Map<string, CachedHistory>
  barCount: number
  compiled?: { file: string; source: string; result: CompileResult }
  report?: { key: string; bars: EngineBar[]; served: ServedBars[]; outcome: BacktestOutcome }
}

const MAX_CACHED_BARS = 150_000
const MAX_CACHED_RANGES = 12
const MINUTE = 60_000
let accountCache: { apiKey: string; cache: BacktestCache } | undefined

function cacheFor(apiKey: string): BacktestCache {
  if (accountCache?.apiKey !== apiKey) {
    accountCache = { apiKey, cache: { history: new Map(), barCount: 0 } }
  }
  return accountCache.cache
}

export function clearBacktestCache(): void {
  accountCache = undefined
}

async function historyFor(query: HistoryQuery, cache: BacktestCache) {
  const key = JSON.stringify([query.exchange, query.symbol, query.interval, query.startDate, query.endDate])
  const cached = cache.history.get(key)
  if (cached) {
    cache.history.delete(key)
    if (cached.expires > Date.now()) {
      cache.history.set(key, cached)
      return { bars: cached.bars, count: cached.bars.length }
    }
    cache.barCount -= cached.bars.length
  }

  const { data } = await apiClient.post<{ status: string; data?: HistoryRow[]; message?: string }>(
    '/history',
    {
      apikey: query.apiKey,
      symbol: query.symbol,
      exchange: query.exchange,
      interval: query.interval,
      start_date: query.startDate,
      end_date: query.endDate,
    },
    { signal: query.signal }
  )
  if (data?.status !== 'success') {
    return { problem: data?.message || 'History could not be read for this instrument.' }
  }
  const rows = data.data ?? []
  if (query.signal?.aborted || rows.length === 0 || rows.length > MAX_BARS) {
    return { bars: [], count: rows.length }
  }

  const bars = barsFromHistory(rows)
  const now = Date.now()
  // Recent ranges may contain an incomplete candle or a late settlement correction.
  const recent = Date.parse(query.endDate) >= now - 48 * 60 * MINUTE
  const previous = cache.history.get(key)
  if (previous) cache.barCount -= previous.bars.length
  cache.history.delete(key)
  cache.history.set(key, { bars, expires: now + (recent ? MINUTE : 15 * MINUTE) })
  cache.barCount += bars.length
  for (const [oldKey, entry] of cache.history) {
    if (cache.barCount <= MAX_CACHED_BARS && cache.history.size <= MAX_CACHED_RANGES) break
    cache.history.delete(oldKey)
    cache.barCount -= entry.bars.length
  }
  return { bars, count: bars.length }
}

/** What a run produced, or the one thing that stopped it. */
export interface BacktestOutcome {
  ok: boolean
  /** The outcome was reused from a completed run with the same data and settings. */
  cached?: boolean
  /** A failure that is not about the script: no bars, no network, too many bars. */
  problem?: string
  /** The script's own diagnostics, when it is the script that is wrong. */
  diagnostics?: EditorDiagnostic[]
  summary?: Record<string, unknown>
  trades?: readonly Record<string, unknown>[]
  equity?: readonly Record<string, unknown>[]
  markers?: readonly Record<string, unknown>[]
  barCount?: number
  /** How long the engine itself took, which is what the ceiling is about. */
  ranMs?: number
  contract?: Contract
  /** What the engine was told about the instrument beside the contract. */
  instrument?: RunInstrument
  /**
   * The diagnostic that stopped the run on a bar, when one did.
   *
   * The figures still describe the run up to that bar, which is a report of
   * part of the range. Without this beside them they read as the whole of it.
   */
  stopped?: RunStop
  /**
   * The compiled program this run was of.
   *
   * Handed back so the panel can show what the script declares and what it
   * takes as inputs without compiling it a second time.
   */
  program?: unknown
}

function refused(problem: string): BacktestOutcome {
  return { ok: false, problem }
}

/** The stated stand-ins, marked as stand-ins. */
function fallbackContract(symbol: string, exchange: string): Contract {
  return {
    currency: 'INR',
    symbol,
    exchange,
    tickSize: FALLBACK_TICK,
    lotSize: FALLBACK_LOT,
    pointValue: 1,
    digits: 2,
    usedFallback: true,
  }
}

/**
 * The instrument's own facts, or sensible stand-ins with that fact recorded.
 *
 * A failure here is not a failure of the run. An instrument the platform has no
 * row for is still one a trader may want to test against, so the run goes ahead
 * on stated defaults and the panel says which.
 *
 * `runBacktest` asks this only when the instrument facts route could not answer
 * at all. Both read the same master contract row, so asking here as well when
 * that route did answer would be the same lookup made twice.
 */
export async function contractFor(
  symbol: string,
  exchange: string,
  apiKey: string,
  signal?: AbortSignal
): Promise<Contract> {
  const fallback = fallbackContract(symbol, exchange)

  try {
    const res = await apiClient.post<{
      status: string
      data?: { lotsize?: number; tick_size?: number }
    }>('/symbol', { apikey: apiKey, symbol, exchange }, { signal })

    if (res.data?.status !== 'success' || !res.data.data) return fallback

    const tick = Number(res.data.data.tick_size)
    const lot = Number(res.data.data.lotsize)
    if (!Number.isFinite(tick) || tick <= 0) return fallback
    if (!Number.isFinite(lot) || lot <= 0) return fallback

    return { ...fallback, tickSize: tick, lotSize: lot, usedFallback: false }
  } catch {
    return fallback
  }
}

/**
 * The contract, from the instrument facts the run has already fetched.
 *
 * The facts route reads the master contract row through the same lookup as
 * `/symbol`, so a fact it left out is one that lookup has no usable value for,
 * and asking `/symbol` again would get the same nothing. A size it did state is
 * kept and only the missing one stands in, with the stand-in recorded.
 */
export function contractFromFacts(
  symbol: string,
  exchange: string,
  facts: InstrumentFacts
): Contract {
  const fallback = fallbackContract(symbol, exchange)
  const tick = facts.tickSize
  const lot = facts.lotSize
  return {
    ...fallback,
    tickSize: tick ?? fallback.tickSize,
    lotSize: lot ?? fallback.lotSize,
    usedFallback: tick === undefined || lot === undefined,
  }
}

/**
 * The chart's interval as the engine spells it, or nothing it could read.
 *
 * The two spell a day differently. This platform's intervals, and the chart's,
 * write a day, a week and a month as a bare `D`, `W` and `M`, while the engine
 * reads `stdlib.md` 15.2's count and unit, `1D`, `1W`, `1M`, and has no
 * spelling for a bare letter. Minutes and hours are already written the
 * engine's way. Seconds are not: `host-interface.md` 4.1 takes an interval in
 * 15.2's grammar, which has no unit finer than a minute and against which the
 * engine checks every `req.timeframe` read, so a seconds chart states no
 * interval rather than one outside it, and its interval facts are absent
 * rather than half read.
 *
 * The spelling itself is `languageInterval`'s, the same one the settings
 * dialog stores an interval input in, so a chart and a setting can never
 * disagree about what `D` means.
 */
export function engineInterval(interval: string): string | undefined {
  return languageInterval(interval) ?? undefined
}

/**
 * What the engine is told about the instrument beside the contract.
 *
 * **The interval comes from the chart and the rest from the platform.** The
 * zone and the session are the market calendar's, which an admin can edit, and
 * none of them is written here: an exchange the calendar does not hold states
 * no session, which the engine reads as absent, and that is the honest answer.
 *
 * **The regular session, never today's.** A backtest is history, and the
 * engine holds one window for the whole run, so a special day's window would
 * put every other day of the range outside the session.
 *
 * **A session never goes without its zone.** A session is wall clock, and the
 * engine refuses one with no zone to read it in at load (OS6012), which would
 * stop the whole run over a fact meant to be optional.
 */
export function runInstrumentFrom(
  interval: string,
  facts: InstrumentFacts | undefined
): RunInstrument {
  const code = engineInterval(interval)
  const zone = facts?.timezone
  const session = zone ? facts?.session : undefined
  return {
    ...(code === undefined ? {} : { interval: code }),
    ...(zone ? { timezone: zone } : {}),
    // Copied as plain data, because this crosses to a worker and the helper's
    // own records are frozen.
    ...(session === undefined
      ? {}
      : {
          session: {
            start: session.start,
            end: session.end,
            ...(session.days === undefined ? {} : { days: [...session.days] }),
          },
        }),
    ...(facts?.instrumentType === undefined ? {} : { instrumentType: facts.instrumentType }),
    ...(facts?.hasVolume === undefined ? {} : { hasVolume: facts.hasVolume }),
    ...(facts?.hasOpenInterest === undefined ? {} : { hasOpenInterest: facts.hasOpenInterest }),
  }
}

/**
 * History, as the engine reads it.
 *
 * The one conversion that matters is the clock. This platform's history API
 * counts seconds and the engine counts milliseconds, so a run handed the
 * platform's own numbers would place every bar in January 1970 and report a
 * window that excluded all of them.
 */
export function barsFromHistory(rows: readonly HistoryRow[]): EngineBar[] {
  return rows.map((row) => ({
    time: Number.isFinite(row.timestamp) ? row.timestamp * 1000 : null,
    open: Number.isFinite(row.open) ? row.open : null,
    high: Number.isFinite(row.high) ? row.high : null,
    low: Number.isFinite(row.low) ? row.low : null,
    close: Number.isFinite(row.close) ? row.close : null,
    volume: Number.isFinite(row.volume) ? (row.volume as number) : null,
    oi: Number.isFinite(row.oi) ? (row.oi as number) : null,
  }))
}

/**
 * One backtest, from a saved script and a date range.
 *
 * The order is deliberate: compile first, because a script that does not
 * compile should say so before a trader waits for history, and because the
 * program is what the run is of. Then the bars, then the instrument, then the
 * engine.
 *
 * **The instrument is one lookup.** The facts route answers the contract, the
 * zone, the session and the rest together, and it is asked while the history
 * is being fetched, since neither waits on the other. `/symbol` is asked only
 * when that route could not answer at all, so that the money is still priced
 * on the stored tick and lot size when the session facts are what is missing.
 */
export async function runBacktest(request: BacktestRequest): Promise<BacktestOutcome> {
  if (!workersAvailable()) return refused('Backtesting requires Web Worker support in your browser.')
  if (request.signal?.aborted) return refused('Backtest stopped.')
  request.onProgress?.('Compiling strategy…')
  const cache = cacheFor(request.apiKey)
  const prior = cache.compiled
  const compiled = prior?.file === request.file && prior.source === request.source
    ? prior.result
    : await compileSource(request.file, request.source)
  if (request.signal?.aborted) return refused('Backtest stopped.')
  if (compiled.problem) return refused(compiled.problem)
  if (!compiled.ok || !compiled.program) {
    return { ok: false, diagnostics: compiled.diagnostics }
  }
  if (compiled.kind !== 'strategy') {
    return refused(
      'This script is a study. Only a strategy places orders, so only a strategy has a backtest.'
    )
  }

  cache.compiled = { file: request.file, source: request.source, result: compiled }
  const factsPending = factsFor(request.symbol, request.exchange)

  request.onProgress?.('Loading chart history…')
  let bars: EngineBar[]
  try {
    const history = await historyFor(request, cache)
    if (request.signal?.aborted) return refused('Backtest stopped.')
    if (history.problem) return refused(history.problem)
    if (!history.bars || history.count === 0) {
      return refused('No bars came back for that instrument over that range.')
    }
    if (history.count > MAX_BARS) {
      return refused(
        `That range is ${history.count.toLocaleString()} bars and this runs up to ` +
          `${MAX_BARS.toLocaleString()}. Shorten the range or use a larger interval.`
      )
    }
    bars = history.bars
  } catch (error) {
    if (request.signal?.aborted) return refused('Backtest stopped.')
    const detail = isAxiosError<{ message?: string }>(error) ? error.response?.data?.message : undefined
    return refused(detail || 'Chart history could not be loaded. Check the broker connection and try again.')
  }

  const facts = await factsPending
  if (request.signal?.aborted) return refused('Backtest stopped.')
  const contract = facts
    ? contractFromFacts(request.symbol, request.exchange, facts)
    : await contractFor(request.symbol, request.exchange, request.apiKey, request.signal)
  const instrument = runInstrumentFrom(request.interval, facts)

  let program: unknown
  try {
    program = JSON.parse(compiled.program)
  } catch {
    return refused('The compiled strategy could not be read back.')
  }

  const priced = {
    currency: contract.currency,
    symbol: contract.symbol,
    exchange: contract.exchange,
    tickSize: contract.tickSize,
    lotSize: contract.lotSize,
    pointValue: contract.pointValue,
    digits: contract.digits,
  }
  const inputs = (request.inputs ?? {}) as Record<string, unknown>

  if (request.signal?.aborted) return refused('Backtest stopped.')
  request.onProgress?.('Preparing strategy data…')
  const series = await servedFor(program, inputs, instrument, request, cache)
  if (typeof series === 'string') return refused(series)

  if (request.signal?.aborted) return refused('Backtest stopped.')
  const { served, complete } = series
  const reportKey = JSON.stringify([request.file, request.source, Object.entries(inputs).sort(), contract, instrument])
  const previous = cache.report
  if (
    complete && previous?.key === reportKey && previous.bars === bars &&
    previous.served.length === served.length &&
    served.every((entry, index) => {
      const old = previous.served[index]
      return entry.bars === old.bars && entry.instrument === old.instrument &&
        entry.exchange === old.exchange && entry.interval === old.interval
    })
  ) {
    return { ...previous.outcome, cached: true }
  }
  request.onProgress?.('Running strategy…')
  const message: BacktestMessage = {
    program, bars, contract: priced, inputs, instrument, ...(served.length > 0 ? { served } : {}),
  }
  let folded
  try {
    folded = await runOnWorker(message, request.signal)
  } catch (error) {
    if (request.signal?.aborted) return refused('Backtest stopped.')
    const reason = error instanceof Error ? error.message : 'Unknown worker error'
    return refused(`Backtest worker failed: ${reason}. Try a shorter date range or reload the chart.`)
  }

  if (request.signal?.aborted) return refused('Backtest stopped.')

  // A run can be refused before its first bar: a cost model stated twice, a
  // quantity in a unit a backtest cannot size, a schedule it cannot evaluate.
  // That is a diagnostic about the run rather than about the script's text, so
  // it is reported as a problem with its code, not as a line to underline.
  if (!folded.ok) {
    return refused(folded.code ? `${folded.code}: ${folded.message}` : folded.message)
  }

  const outcome: BacktestOutcome = {
    ok: true,
    summary: folded.report.summary,
    trades: folded.report.trades as Record<string, unknown>[],
    equity: folded.report.equity as Record<string, unknown>[],
    markers: folded.report.markers as Record<string, unknown>[],
    barCount: bars.length,
    ranMs: folded.ranMs,
    contract,
    instrument,
    ...(folded.stopped ? { stopped: folded.stopped } : {}),
    program,
  }
  if (
    complete && !outcome.stopped &&
    served.reduce((count, entry) => count + entry.bars.length, bars.length) <= MAX_CACHED_BARS
  ) {
    cache.report = { key: reportKey, bars, served, outcome }
  }
  return outcome
}

/** Minutes this platform's history serves an intraday interval at. */
const HISTORY_MINUTES = new Set([1, 2, 3, 5, 10, 15, 20, 30, 60, 120, 180, 240])

/**
 * The platform interval to fetch a requested series at, from the engine's
 * spelling of it, or null where it has none.
 *
 * A minute count history has no code for is fetched at one minute, which
 * divides every count, and the engine folds the finer bars: a host may answer a
 * read with bars at any interval that divides the one asked for
 * (`host-interface.md` 5.2). A day, week or month count above one is fetched
 * at one of its unit, for the same reason.
 */
export function historyInterval(interval: string): string | null {
  const found = /^([0-9]+)(m|h|D|W|M)?$/.exec(interval.trim())
  if (found === null) return null
  const count = Number(found[1])
  const unit = found[2] ?? 'm'
  if (!Number.isInteger(count) || count < 1) return null
  if (unit === 'm' || unit === 'h') {
    const minutes = count * (unit === 'h' ? 60 : 1)
    if (!HISTORY_MINUTES.has(minutes)) return '1m'
    return minutes % 60 === 0 ? `${minutes / 60}h` : `${minutes}m`
  }
  return unit
}

/** A read as the engine asks a host about it, in the fields this needs. */
interface AskedRead {
  read: string
  instrument: string | null
  exchange: string | null
  timeframe: string
  interval: string
}

/**
 * The bars a strategy's reads need beyond the chart's own, fetched before the
 * run, or the sentence that stops it.
 *
 * **The engine says which.** Whether a read folds from the chart's bars or
 * needs a finer base is the engine's rule (openalgo-script 0.9.0, `stdlib.md`
 * 15.2) and depends on the chart's interval and the script's settings, so it is
 * asked rather than worked out here: the strategy is loaded, and nothing more,
 * with a provider that records every read and answers none. A load asks the
 * host about every read before any bar runs, so no bar of the backtest runs on
 * this thread. A read of the chart's own instrument whose `interval` is its
 * `timeframe` folds from the chart's bars and needs nothing.
 *
 * A series that cannot be fetched is left out rather than stopping the run: its
 * read is absent with the engine's own reason, as on a chart.
 */
async function servedFor(
  program: unknown,
  inputs: Record<string, unknown>,
  instrument: RunInstrument,
  request: BacktestRequest,
  cache: BacktestCache
): Promise<{ served: ServedBars[]; complete: boolean } | string> {
  const asked: AskedRead[] = []
  try {
    const engine = await import('openalgo-script')
    engine.load(program, {
      settings: inputs,
      host: {
        instrument,
        requestBars: ((query: AskedRead) => {
          asked.push(query)
          return { pending: true }
        }) as unknown as NonNullable<
          NonNullable<Parameters<typeof engine.load>[1]>['host']
        >['requestBars'],
      },
    })
  } catch {
    return { served: [], complete: false }
  }

  const wanted = new Map<string, AskedRead & { instrument: string }>()
  for (const query of asked) {
    if (query.instrument === null) continue
    // The engine folds the run's own bars unless the interval it asks at is
    // finer than the run's; the spelling cannot tell, because a finer read that
    // is its own base asks at its own timeframe.
    if (query.read === 'timeframe' && !finerThanChart(query.interval, instrument.interval ?? null))
      continue
    wanted.set(`${query.instrument}|${query.exchange ?? ''}|${query.interval}`, {
      ...query,
      instrument: query.instrument,
    })
  }

  const served: ServedBars[] = []
  let complete = true
  for (const query of wanted.values()) {
    if (request.signal?.aborted) return 'Backtest stopped.'
    const code = historyInterval(query.interval)
    if (code === null) continue
    try {
      const history = await historyFor({
        ...request,
        symbol: query.instrument,
        exchange: query.exchange ?? request.exchange,
        interval: code,
      }, cache)
      if (history.count !== undefined && history.count > MAX_BARS) {
        return (
          `The ${code} bars of ${query.instrument} a read in this strategy needs come to ` +
          `${history.count.toLocaleString()} over that range, and a run takes up to ` +
          `${MAX_BARS.toLocaleString()}. Shorten the range.`
        )
      }
      if (!history.bars?.length) {
        complete = false
        continue
      }
      served.push({
        instrument: query.instrument,
        exchange: query.exchange,
        interval: query.interval,
        bars: history.bars,
      })
    } catch {
      if (request.signal?.aborted) return 'Backtest stopped.'
      complete = false
    }
  }
  return { served, complete }
}
