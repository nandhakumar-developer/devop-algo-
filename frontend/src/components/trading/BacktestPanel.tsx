import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { type PriceableItem, useLivePrice } from '@/hooks/useLivePrice'
import { cn } from '@/lib/utils'
import {
  type BacktestOutcome,
  MAX_BARS,
  type RunStop,
  runBacktest,
} from '@/lib/trading/backtestRun'
import {
  declaredOf,
  inputsOf,
  settingsFromForm,
} from '@/lib/trading/backtestInputs'
import { chartMarkersFrom } from '@/lib/trading/backtestMarkers'
import {
  markToPrice,
  openCountOf,
  openPositionOf,
  type ReportTrade,
} from '@/lib/trading/openPosition'
import { quantityNote, quantityOf, unitsFor } from '@/lib/trading/strategyQuantity'
import { backtestLookbackDays } from '@/lib/trading/intervals'
import {
  compileSource,
  kindOf,
  listScripts,
  readScript,
  type StoredScript,
} from '@/lib/trading/openscriptFiles'
import { BacktestResultTabs } from './BacktestResultTabs'
import { StrategyInputs } from './StrategyInputs'
import { PANEL_HEADER, PanelShell } from './panelShell'

/** The three chart facts a run is of. */
export interface RunTarget {
  symbol: string
  exchange: string
  interval: string
}

interface Props {
  apiKey: string
  /**
   * The chart this run is of, read fresh rather than held.
   *
   * A function and not three props, because the instrument, the exchange and
   * the interval are the chart's and change under this panel without it
   * re-rendering. Read at the moment Run is pressed, a backtest is always of
   * what the trader is looking at; held as props, it is of whatever the page
   * last happened to pass down.
   */
  getChartContext(): { symbol: string; exchange: string; interval: string } | null
  /**
   * Put this run's fills on the price, or clear them with an empty list.
   *
   * Answers false when there is no price series to mark, which a pane still
   * loading its history reaches, so the panel can say the chart was not marked
   * rather than leaving a reader to wonder where the arrows are.
   */
  onMarkChart?(
    markers: readonly unknown[],
    owner?: { file: string; onCleared: () => void }
  ): boolean
  /**
   * A strategy another panel wants run, or null.
   *
   * The editor's apply button hands one over rather than refusing: applying a
   * strategy to a chart means testing it over that chart's history and marking
   * what it did, which is the only thing "apply" can honestly mean for a script
   * that trades. Cleared through `onRan` so the same file can be sent twice.
   */
  /**
   * Bumped by the page when what `getChartContext` would answer has changed.
   *
   * The chart is not a value this can depend on, so this stands in for one.
   */
  chartRevision?: number
  runFile?: string | null
  onRan?(): void
}

export const DEFAULT_DAYS = 180
const RUN_TIMEOUT_MS = 120_000

function isoDaysAgo(days: number): string {
  const at = new Date()
  at.setDate(at.getDate() - days)
  return at.toISOString().slice(0, 10)
}

function today(): string {
  return new Date().toISOString().slice(0, 10)
}

/** Whether runs mark their trades on the chart, per browser. */
const MARKS_KEY = 'trading.panel.backtest.marks'

function money(value: unknown, digits = 2): string {
  const n = Number(value)
  if (!Number.isFinite(n)) return '-'
  return n.toLocaleString(undefined, { minimumFractionDigits: digits, maximumFractionDigits: digits })
}

function percent(value: unknown): string {
  const n = Number(value)
  if (!Number.isFinite(n)) return '-'
  return `${(n * 100).toFixed(2)}%`
}

/** A figure that is absent rather than zero is shown as absent, never as 0. */
function orDash(value: unknown, render: (v: unknown) => string): string {
  return value === null || value === undefined ? '-' : render(value)
}

/**
 * A bar's time as the chart would label it: in the instrument's own zone.
 *
 * The zone is the one the run read its clock in. Without one, or with one this
 * browser cannot read, it is this browser's own clock, which is still a time a
 * trader can find on the chart.
 */
function barClock(time: number, zone: string | undefined): string {
  const shape: Intl.DateTimeFormatOptions = {
    day: '2-digit',
    month: 'short',
    year: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
    hourCycle: 'h23',
  }
  try {
    return new Intl.DateTimeFormat(undefined, { ...shape, timeZone: zone }).format(time)
  } catch {
    return new Intl.DateTimeFormat(undefined, shape).format(time)
  }
}

/** Where a stopped run stopped: the bar, counted as a trader counts, and its time. */
export function stoppedAt(
  stop: RunStop,
  barCount: number | undefined,
  zone: string | undefined
): string {
  if (stop.barIndex === null) return 'This run stopped part way through'
  const bar = (stop.barIndex + 1).toLocaleString()
  const of = barCount ? ` of ${barCount.toLocaleString()}` : ''
  const when = stop.barTime === null ? '' : `, ${barClock(stop.barTime, zone)}`
  return `This run stopped on bar ${bar}${of}${when}`
}

function Figure({
  label,
  value,
  tone = 'plain',
}: {
  label: string
  value: string
  tone?: 'plain' | 'good' | 'bad'
}) {
  return (
    <div className="flex flex-col gap-0.5 rounded border border-border px-2 py-1.5">
      <span className="text-[10px] uppercase leading-none tracking-wide text-muted-foreground">
        {label}
      </span>
      <span
        className={cn(
          'font-mono text-[13px] leading-none tabular-nums',
          tone === 'good' && 'text-emerald-500',
          tone === 'bad' && 'text-destructive'
        )}
      >
        {value}
      </span>
    </div>
  )
}

export function BacktestPanel({
  apiKey,
  getChartContext,
  onMarkChart,
  chartRevision = 0,
  runFile = null,
  onRan,
}: Props) {
  const [marked, setMarked] = useState<number | null>(null)
  // Whether a run marks its trades on the chart. Remembered in this browser:
  // a trader reading the report alone turns it off once, not once per run.
  const [showMarks, setShowMarks] = useState<boolean>(() => {
    try {
      return window.localStorage.getItem(MARKS_KEY) !== 'off'
    } catch {
      return true
    }
  })
  // Closing the panel takes its marks off the chart: they are this panel's
  // report, and with the panel gone nothing on screen would explain them.
  const markChart = useRef(onMarkChart)
  markChart.current = onMarkChart
  useEffect(() => () => void markChart.current?.([]), [])

  const clearMarks = () => {
    onMarkChart?.([])
    setMarked(0)
  }

  /** Off clears the marks now; on puts this run's marks back without running again. */
  const toggleMarks = (on: boolean) => {
    setShowMarks(on)
    try {
      window.localStorage.setItem(MARKS_KEY, on ? 'on' : 'off')
    } catch {
      // Not remembered; the choice still applies now.
    }
    if (!onMarkChart) return
    if (!on) {
      clearMarks()
      return
    }
    if (outcome?.ok && file) {
      const marks = chartMarkersFrom(outcome.markers ?? [])
      setMarked(onMarkChart(marks, { file, onCleared: () => setMarked(0) }) ? marks.length : null)
    }
  }
  /** What the trader typed into an input box, by key. Only what they changed. */
  const [edited, setEdited] = useState<Record<string, string>>({})
  /**
   * Whether the settings section is open.
   *
   * It opens itself for a script that declares inputs, because a collapsed
   * section is indistinguishable from a strategy that has no parameters, and a
   * trader looking for the ones they wrote finds neither them nor a reason.
   * `controlsAreTheirs` records a trader closing it by hand, after which it
   * stays as they left it.
   */
  const [showControls, setShowControls] = useState(false)
  const [controlsAreTheirs, setControlsAreTheirs] = useState(false)
  // Only for the header. The run reads its own, fresh, at the moment it starts.
  const [target, setTarget] = useState<RunTarget | null>(null)
  const [scripts, setScripts] = useState<StoredScript[]>([])
  const [file, setFile] = useState<string>('')
  const [from, setFrom] = useState(() => isoDaysAgo(DEFAULT_DAYS))
  const [to, setTo] = useState(() => today())
  /**
   * Whether the trader has set the dates themselves.
   *
   * Once they have, the range stops following the interval. Somebody who typed
   * a range meant it, and rewriting it underneath them on the next timeframe
   * change would be this panel overruling a decision they made on purpose.
   */
  const [datesAreTheirs, setDatesAreTheirs] = useState(false)
  const [phase, setPhase] = useState('')
  const [notice, setNotice] = useState('')
  const [runDates, setRunDates] = useState({ from: '', to: '' })
  const running = phase !== ''
  const [outcome, setOutcome] = useState<BacktestOutcome | null>(null)
  const inflight = useRef<AbortController | null>(null)
  const targetKey = useRef('')

  const cancelRun = useCallback(() => {
    const controller = inflight.current
    inflight.current = null
    controller?.abort()
    setPhase('')
  }, [])

  // Only strategies, which means reading each script to ask what it declares
  // itself to be. The list is small and this happens once per panel open.
  useEffect(() => {
    let live = true
    const controller = new AbortController()

    void (async () => {
      try {
        const found = await listScripts(controller.signal)
        const strategies: StoredScript[] = []
        for (const one of found) {
          const source = await readScript(one.file, controller.signal)
          if ((await kindOf(source)) === 'strategy') strategies.push(one)
        }
        if (!live) return
        setScripts(strategies)
        setFile((held) => held || (strategies[0]?.file ?? ''))
      } catch {
        if (live) setScripts([])
      }
    })()

    return () => {
      live = false
      controller.abort()
    }
  }, [])

  // The terminal signals changes to the focused chart through chartRevision.
  // biome-ignore lint/correctness/useExhaustiveDependencies: chartRevision is the terminal's change signal
  useEffect(() => {
    const chart = getChartContext()
    const key = chart ? JSON.stringify([chart.exchange, chart.symbol, chart.interval]) : ''
    if (targetKey.current === key) return
    targetKey.current = key
    cancelRun()
    setOutcome(null)
    setNotice('')
    markChart.current?.([])
    setMarked(0)
    setTarget(chart && { symbol: chart.symbol, exchange: chart.exchange, interval: chart.interval })
  }, [getChartContext, chartRevision, cancelRun])

  useEffect(() => () => inflight.current?.abort(), [])

  const interval = target?.interval ?? ''
  useEffect(() => {
    if (!interval || datesAreTheirs) return
    setFrom(isoDaysAgo(backtestLookbackDays(interval)))
    setTo(today())
  }, [interval, datesAreTheirs])

  const [chosen, setChosen] = useState<unknown>(null)

  useEffect(() => {
    if (!file) {
      setChosen(null)
      return
    }
    let live = true
    const controller = new AbortController()
    setChosen(null)
    void (async () => {
      try {
        const source = await readScript(file, controller.signal)
        const built = await compileSource(file, source)
        if (!live) return
        setChosen(built.ok && built.program !== undefined ? JSON.parse(built.program) : null)
      } catch {
        // A script that will not compile has no controls to offer, which the
        // run itself reports properly when it is pressed.
        if (live) setChosen(null)
      }
    })()
    return () => {
      live = false
      controller.abort()
    }
  }, [file])

  const declarations = useMemo(() => inputsOf(chosen), [chosen])

  useEffect(() => {
    if (controlsAreTheirs) return
    setShowControls(declarations.length > 0)
  }, [declarations, controlsAreTheirs])

  const declared = useMemo(() => declaredOf(chosen), [chosen])

  // Where the order size comes from, which the language decides and this only
  // reports. See `strategyQuantity.ts`: what the script states, runs.
  const quantity = useMemo(() => quantityOf(chosen), [chosen])
  const sending = useMemo(() => unitsFor(quantity, edited), [quantity, edited])

  // -- the position the strategy is still in --------------------------------
  //
  // A strategy applied to the chart draws and does not trade, so the question
  // in front of a trader watching one is where it would have them right now.
  // The run already answers it: the trade it never closed. What is added here
  // is the price, which the report cannot know because it ended at the last
  // bar and the instrument has gone on trading since.
  const trades = outcome?.trades as readonly ReportTrade[] | undefined
  const holding = useMemo(() => openPositionOf(trades), [trades])
  const alsoOpen = useMemo(() => Math.max(0, openCountOf(trades) - 1), [trades])

  // The platform's own live price and not a second feed. It already holds the
  // socket, decides when a tick has gone stale, falls back to quotes when the
  // socket is not there and stops work while the tab is hidden. All that is
  // wanted from it is the last price of the instrument this position is in.
  const watching = useMemo<PriceableItem[]>(
    () => (holding && target && runDates.to === today() && !outcome?.stopped
      ? [{ symbol: target.symbol, exchange: target.exchange }] : []),
    [holding, outcome?.stopped, runDates.to, target]
  )
  const { data: quoted, isLive } = useLivePrice(watching, { enabled: watching.length > 0 })
  const livePrice = quoted[0]?.ltp ?? null

  // Valued only against a price that actually arrived. Falling back to the
  // entry would show a profit of exactly zero, which reads as a position that
  // has not moved rather than as one nobody has priced.
  const valued = useMemo(
    () =>
      holding === null || livePrice === null
        ? null
        : markToPrice(holding, livePrice, outcome?.contract?.pointValue ?? 1),
    [holding, livePrice, outcome?.contract?.pointValue]
  )

  const validDates = Boolean(from && to && from <= to)
  const runNamed = useCallback(
    async (which: string) => {
      const chart = getChartContext()
      if (!which || !chart || !validDates) return

      cancelRun()
      const controller = new AbortController()
      inflight.current = controller
      setPhase('Reading strategy…')
      setNotice('')
      setOutcome(null)
      setRunDates({ from, to })
      markChart.current?.([])
      setMarked(0)

      const timer = window.setTimeout(() => {
        if (inflight.current !== controller) return
        cancelRun()
        setOutcome({
          ok: false,
          problem: 'Backtest timed out. Try a shorter date range or a larger chart interval.',
        })
      }, RUN_TIMEOUT_MS)
      controller.signal.addEventListener('abort', () => window.clearTimeout(timer), { once: true })

      try {
        const source = await readScript(which, controller.signal)
        if (controller.signal.aborted) return
        const result = await runBacktest({
          file: which,
          source,
          symbol: chart.symbol,
          exchange: chart.exchange,
          interval: chart.interval,
          startDate: from,
          endDate: to,
          apiKey,
          inputs: which === file ? settingsFromForm(declarations, edited) : {},
          signal: controller.signal,
          onProgress: (step) => {
            if (!controller.signal.aborted) setPhase(step)
          },
        })
        if (controller.signal.aborted) return

        const current = getChartContext()
        if (current?.symbol !== chart.symbol || current.exchange !== chart.exchange ||
          current.interval !== chart.interval) return

        setOutcome(result)
        if (showMarks && markChart.current && result.ok) {
          const marks = chartMarkersFrom(result.markers ?? [])
          const owner = { file: which, onCleared: () => setMarked(0) }
          setMarked(markChart.current(marks, owner) ? marks.length : null)
        }
      } catch (error) {
        if (!controller.signal.aborted) {
          setOutcome({
            ok: false,
            problem: error instanceof Error ? error.message : 'The backtest could not finish.',
          })
        }
      } finally {
        window.clearTimeout(timer)
        if (inflight.current === controller) {
          inflight.current = null
          setPhase('')
        }
      }
    },
    [apiKey, cancelRun, declarations, edited, file, from, getChartContext, showMarks, to, validDates]
  )

  // The OpenScript editor's Apply action is also an explicit run request.
  // biome-ignore lint/correctness/useExhaustiveDependencies: only the editor request and chart readiness trigger a run
  useEffect(() => {
    if (!runFile || !target) return
    if (runFile !== file) setEdited({})
    setFile(runFile)
    void runNamed(runFile)
    onRan?.()
  }, [runFile, target])

  const summary = outcome?.summary
  const ready = Boolean(apiKey && file && target && validDates) && !running

  return (
    <PanelShell
      id="trading-backtest-panel"
      label="Backtest"
      storageKey="trading.panel.backtest.width"
      defaultWidth={480}
      minWidth={320}
    >
      <div className={PANEL_HEADER}>
        <span className="text-sm font-semibold">Strategy Backtest</span>
      </div>

      <div className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto p-3">
        <div className="flex min-w-0 items-center justify-between gap-2 rounded-lg border border-border bg-muted/30 px-3 py-2">
          <div className="min-w-0">
            <p className="text-xs text-muted-foreground">Focused chart</p>
            <p className="truncate font-mono text-sm font-semibold">{target?.symbol ?? 'No chart'}</p>
          </div>
          {target && <span className="shrink-0 rounded bg-background px-2 py-1 font-mono text-xs">{target.exchange} / {target.interval}</span>}
        </div>

        <form className="flex flex-col gap-3" onSubmit={(event) => {
          event.preventDefault()
          if (ready && !inflight.current) void runNamed(file)
        }}>
          <fieldset disabled={running} className="flex min-w-0 flex-col gap-3 disabled:opacity-60">
            <label className="flex flex-col gap-1 text-xs font-medium">
              Strategy
              <select
                className="h-9 rounded-md border border-border bg-background px-2 text-sm"
                value={file}
                onChange={(event) => {
                  setFile(event.target.value)
                  setEdited({})
                  setOutcome(null)
                  setNotice('')
                  clearMarks()
                }}
                disabled={scripts.length === 0}
              >
                {scripts.length === 0 && <option value="">No OpenScript strategies saved</option>}
                {scripts.map((one) => (
                  <option key={one.file} value={one.file}>{one.file}</option>
                ))}
              </select>
            </label>
            <div className="grid grid-cols-2 gap-2">
              <label className="flex min-w-0 flex-col gap-1 text-xs font-medium">
                From
                <input
                  type="date"
                  className="h-9 min-w-0 rounded-md border border-border bg-background px-2 text-sm"
                  value={from}
                  max={to || undefined}
                  required
                  onChange={(event) => {
                    setDatesAreTheirs(true)
                    setFrom(event.target.value)
                  }}
                />
              </label>
              <label className="flex min-w-0 flex-col gap-1 text-xs font-medium">
                To
                <input
                  type="date"
                  className="h-9 min-w-0 rounded-md border border-border bg-background px-2 text-sm"
                  value={to}
                  min={from || undefined}
                  required
                  onChange={(event) => {
                    setDatesAreTheirs(true)
                    setTo(event.target.value)
                  }}
                />
              </label>
            </div>
          </fieldset>
          {running ? (
            <button
              type="button"
              className="h-9 rounded-md border border-destructive/50 bg-destructive/10 text-sm font-semibold text-destructive hover:bg-destructive/20"
              onClick={(event) => {
                // React can turn this button back into a submit button during the click.
                event.preventDefault()
                cancelRun()
                setNotice('Backtest stopped.')
              }}
            >
              Stop backtest
            </button>
          ) : (
            <button
              type="submit"
              className="h-9 rounded-md bg-primary text-sm font-semibold text-primary-foreground hover:bg-primary/90 disabled:opacity-50"
              disabled={!ready}
            >
              Run backtest
            </button>
          )}
          <div role="status" className="text-xs text-muted-foreground empty:hidden">
            {phase || notice || (outcome?.ok && !outcome.stopped
              ? outcome.cached ? 'Backtest complete. Used cached results.' : 'Backtest complete.'
              : '')}
          </div>
          {!validDates && <p className="text-xs text-destructive">Select a valid start and end date.</p>}
        </form>

        {onMarkChart && (
          <div className="flex items-center gap-2 text-[11px]">
            <label className="flex cursor-pointer items-center gap-1.5 text-muted-foreground">
              <input
                type="checkbox"
                className="h-3.5 w-3.5 accent-primary"
                checked={showMarks}
                disabled={running}
                onChange={(event) => toggleMarks(event.target.checked)}
              />
              Show trades on chart
            </label>
            {marked !== null && marked > 0 && (
              <button
                type="button"
                className="ml-auto rounded border border-border px-2 py-0.5 hover:bg-accent"
                onClick={clearMarks}
              >
                Clear marks ({marked})
              </button>
            )}
          </div>
        )}

        {/* The results first: what a run found is what a trader opened the
            panel to see, so it sits under the button, above the settings. */}
        {summary && (
          <>
            <div className="border-t border-border pt-3">
              <h3 className="text-sm font-semibold">Trade overview</h3>
              <p className="mt-1 text-xs text-muted-foreground">{runDates.from} to {runDates.to}</p>
            </div>
            <div className="grid grid-cols-2 gap-2">
              <Figure
                label="Net profit"
                value={money(summary.netProfit)}
                tone={Number(summary.netProfit) >= 0 ? 'good' : 'bad'}
              />
              <Figure label="Return" value={percent(summary.returnPercent)} />
              <Figure label="Trades" value={String(summary.tradeCount ?? '-')} />
              <Figure label="Win rate" value={orDash(summary.winRate, percent)} />
              <Figure label="Profit factor" value={orDash(summary.profitFactor, (v) => money(v))} />
              <Figure label="Expectancy" value={money(summary.expectancy)} />
              <Figure label="Max drawdown" value={money(summary.maxDrawdown)} tone="bad" />
              {/* Shown only when the engine reports it. The run-up is a newer
                  figure than the pinned engine computes, so on that engine this
                  tile was a dash on every run: an empty box beside real numbers
                  reads as data that failed to arrive rather than as a figure
                  this version does not have. Rendering it conditionally means it
                  appears on its own the day the engine supplies it. */}
              {summary.maxRunUp !== undefined && summary.maxRunUp !== null && (
                <Figure label="Max run-up" value={money(summary.maxRunUp)} tone="good" />
              )}
            </div>

            {outcome && <BacktestResultTabs outcome={outcome} money={money} />}

            <p className="text-[10px] text-muted-foreground">
              {marked !== null && marked > 0
                ? `${marked} fills marked on the chart. `
                : marked === null && onMarkChart
                  ? 'The chart has no price series to mark yet. '
                  : ''}
              {outcome?.barCount?.toLocaleString()} bars, {Math.round(outcome?.ranMs ?? 0)}ms
              {outcome?.contract?.usedFallback
                ? '. This instrument has no stored tick or lot size, so the run used a tick of ' +
                  `${outcome.contract.tickSize} and a lot of ${outcome.contract.lotSize}. Every figure in money rests on those.`
                : `. Tick ${outcome?.contract?.tickSize}, lot ${outcome?.contract?.lotSize}.`}
              {/* Said because the absence is otherwise invisible: a session
                  strategy with no hours to read never trades, and its report
                  looks like a strategy that found nothing to do. */}
              {outcome?.instrument && !outcome.instrument.session
                ? ' No trading hours were available for this instrument, so everything the script reads from its session was empty in this run.'
                : ''}
            </p>

            {Number(summary.openTradeCount) > 0 && (
              <p className="text-[10px] text-muted-foreground">
                {String(summary.openTradeCount)} trade(s) were still open at the last bar. Their
                charges are counted and their profit is not, because it has not been realised.
              </p>
            )}

          </>
        )}


        {file !== '' && (declarations.length > 0 || declared) && (
          <div className="rounded border border-border">
            <button
              type="button"
              className="flex h-7 w-full items-center px-2 text-[10px] uppercase tracking-wide text-muted-foreground hover:bg-accent/50"
              onClick={() => {
                setControlsAreTheirs(true)
                setShowControls((open) => !open)
              }}
              aria-expanded={showControls}
            >
              Settings
              <span className="ml-auto">{showControls ? 'hide' : 'show'}</span>
            </button>

            {showControls && (
              <div className="flex flex-col gap-2 border-t border-border p-2">
                {declarations.length === 0 ? (
                  <p className="text-[10px] leading-relaxed text-muted-foreground">
                    This script declares no settings, so there is nothing to change here. Its
                    numbers are written into it: to make one adjustable, give it a name with
                    input(), as in length = input(9, "Fast length", min = 1).
                  </p>
                ) : (
                  <StrategyInputs
                    declarations={declarations}
                    edited={edited}
                    onChange={(key, value) => setEdited((held) => ({ ...held, [key]: value }))}
                    note="A box left empty uses the script's own default. Run again to apply a change. These are for testing on this chart only and never reach a strategy that is running live: set those under Strategies."
                  />
                )}

                {declared && (
                  <div className="flex flex-col gap-1">
                    <span className="text-[10px] uppercase tracking-wide text-muted-foreground">
                      Declared by the script
                    </span>
                    <dl className="grid grid-cols-2 gap-x-2 gap-y-0.5 font-mono text-[10px] text-muted-foreground">
                      <dt>Capital</dt>
                      <dd className="text-right">
                        {declared.capital.toLocaleString()} {declared.currency}
                      </dd>
                      <dt>Order size</dt>
                      <dd className="text-right">
                        {sending === null ? `${declared.qty} ${declared.qtyType}` : `${sending} ${declared.qtyType}`}
                        {quantity.kind === 'input' && ' (yours)'}
                      </dd>
                      <dt>Pyramiding</dt>
                      <dd className="text-right">{declared.pyramiding}</dd>
                      <dt>Commission</dt>
                      <dd className="text-right">
                        {declared.commission} {declared.commissionType}
                      </dd>
                      <dt>Slippage</dt>
                      <dd className="text-right">{declared.slippage} ticks</dd>
                      <dt>Fills on</dt>
                      <dd className="text-right">{declared.fillOn}</dd>
                    </dl>
                    <p className="text-[10px] leading-relaxed text-muted-foreground">
                      These are the script's own, set in its `strategy()` line, and are shown
                      rather than offered: a commission supplied here beside a declared one
                      describes the same money twice and is refused before the first bar. Edit
                      the script to change them.
                    </p>
                  </div>
                )}
              </div>
            )}
          </div>
        )}

        {!target && (
          <p className="text-[11px] text-muted-foreground">
            Open a chart first. A run is of the instrument and interval on the chart beside it.
          </p>
        )}

        {outcome?.problem && (
          <p className="rounded border border-destructive/40 px-2 py-1.5 text-[11px] text-destructive">
            {outcome.problem}
          </p>
        )}

        {outcome?.diagnostics && outcome.diagnostics.length > 0 && (
          <div className="flex flex-col gap-1 rounded border border-destructive/40 p-2">
            <span className="text-[11px] font-medium text-destructive">
              This script does not compile
            </span>
            {outcome.diagnostics.slice(0, 5).map((d) => (
              <span key={`${d.code}-${d.line}-${d.column}`} className="font-mono text-[10px] text-muted-foreground">
                {d.line}:{d.column} {d.code} {d.message}
              </span>
            ))}
          </div>
        )}

        {/* A run the script stopped part way. It is not a refusal: the run
            happened up to that bar and the figures below are of that part, so
            without this the report reads as the whole range and a strategy that
            failed on its first order reads as one that never traded. */}
        {outcome?.stopped && (
          <div className="flex flex-col gap-1 rounded border border-destructive/40 p-2">
            <span className="text-[11px] font-medium text-destructive">
              {stoppedAt(outcome.stopped, outcome.barCount, outcome.instrument?.timezone)}
            </span>
            {outcome.stopped.title && (
              <span className="text-[11px] leading-relaxed">
                {outcome.stopped.title}.{outcome.stopped.fix ? ` ${outcome.stopped.fix}` : ''}
              </span>
            )}
            <span className="font-mono text-[10px] text-muted-foreground">
              {outcome.stopped.line}:{outcome.stopped.column} {outcome.stopped.code}
            </span>
            <span className="text-[10px] leading-relaxed text-muted-foreground">
              The figures are of the run up to that bar. Correct the script and run it again
              to test the whole range.
            </span>
          </div>
        )}

        {quantity.kind !== 'unknown' && (
          <p className="rounded border border-border px-2 py-1.5 text-[10px] leading-relaxed text-muted-foreground">
            <span className="font-medium text-foreground">
              Order size {sending === null ? '' : sending}
            </span>
            {' - '}
            {quantityNote(quantity)}
          </p>
        )}

        {holding && (
          <div className="flex flex-col gap-1 rounded border border-border p-2">
            <div className="flex items-baseline gap-1.5">
              <span className="text-[10px] uppercase tracking-wide text-muted-foreground">
                Open at end of backtest
              </span>
              <span
                className={cn(
                  'ml-auto text-[9px] uppercase tracking-wide',
                  isLive && livePrice !== null ? 'text-emerald-500' : 'text-muted-foreground'
                )}
              >
                {livePrice === null ? 'No price yet' : isLive ? 'Live' : 'Last known'}
              </span>
            </div>

            <div className="flex items-baseline gap-2 font-mono text-[12px] tabular-nums">
              <span className={holding.side === 'short' ? 'text-destructive' : 'text-emerald-500'}>
                {holding.side === 'short' ? 'Short' : 'Long'} {holding.units}
              </span>
              <span className="text-muted-foreground">at {holding.entryPrice.toFixed(2)}</span>
              {valued && (
                <span
                  className={cn(
                    'ml-auto',
                    valued.profit >= 0 ? 'text-emerald-500' : 'text-destructive'
                  )}
                >
                  {money(valued.profit)}
                  {valued.profitPercent !== null && ` (${percent(valued.profitPercent)})`}
                </span>
              )}
            </div>

            <p className="text-[10px] leading-relaxed text-muted-foreground">
              {valued
                ? `Marked at ${valued.price.toFixed(2)}. `
                : 'No price has arrived for this instrument yet, so it is not valued. '}
              {alsoOpen > 0 && `${alsoOpen} more open ${alsoOpen === 1 ? 'trade' : 'trades'}. `}
              This strategy is on the chart, which draws and does not trade. Nothing is held at
              your broker because of it. Add it under Strategies to trade it.
            </p>
          </div>
        )}

        <p className="mt-auto text-[10px] leading-relaxed text-muted-foreground">
          A run covers up to {MAX_BARS.toLocaleString()} bars and happens here in the browser, on
          the same engine the platform runs a strategy with. Nothing is sent to a broker.
        </p>
      </div>
    </PanelShell>
  )
}
