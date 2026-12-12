/**
 * A backtest's equity curve, its drawdown and its trades, one tab at a time.
 *
 * Inline tabs rather than a stack, because the panel is narrow and each of the
 * three wants its full height: an equity curve squeezed into half of a small
 * box beside its drawdown was easy to miss entirely. The tab last chosen is
 * remembered in this browser, so a trader who reads drawdown first gets it
 * first on the next run.
 */

import { type ReactNode, useState } from 'react'
import type { BacktestOutcome } from '@/lib/trading/backtestRun'
import { cn } from '@/lib/utils'
import { momentText, moneyText, signedMoney, signedPercent } from '@/lib/trading/backtestFormat'
import { BacktestChart, type CurveKind, type CurvePoint, seriesFrom } from './BacktestChart'

type Tab = 'equity' | 'drawdown' | 'trades'

const TABS: { id: Tab; label: string }[] = [
  { id: 'equity', label: 'Equity' },
  { id: 'drawdown', label: 'Drawdown' },
  { id: 'trades', label: 'Trades' },
]

const TRADES_PER_PAGE = 25
const TAB_KEY = 'trading.panel.backtest.tab'

function storedTab(): Tab {
  try {
    const value = window.localStorage.getItem(TAB_KEY)
    return value === 'drawdown' || value === 'trades' ? value : 'equity'
  } catch {
    return 'equity'
  }
}

function rememberTab(tab: Tab): void {
  try {
    window.localStorage.setItem(TAB_KEY, tab)
  } catch {
    // Not remembered; the choice still applies now.
  }
}

interface Props {
  outcome: BacktestOutcome
  /** How the panel writes money, so the trades read as the figures above do. */
  money: (value: unknown) => string
}

export function BacktestResultTabs({ outcome, money }: Props) {
  const [tab, setTab] = useState<Tab>(storedTab)
  const [tradePage, setTradePage] = useState(0)
  const points = (outcome.equity ?? []) as readonly CurvePoint[]
  const trades = outcome.trades ?? []
  const currency = outcome.contract?.currency ?? 'INR'
  const timeZone = outcome.instrument?.timezone ?? 'Asia/Kolkata'

  const choose = (next: Tab) => {
    setTab(next)
    rememberTab(next)
  }

  let body: ReactNode
  if (tab === 'trades') {
    body =
      trades.length === 0 ? (
        <Empty>This run took no trades.</Empty>
      ) : (
        <div className="overflow-hidden rounded-lg border border-border">
          <div className="max-h-80 overflow-auto">
            <table aria-label="Backtest trades" className="w-full text-xs">
              <thead className="sticky top-0 bg-muted text-muted-foreground">
                <tr>
                  <th scope="col" className="px-2 py-2 text-left font-medium">Trade</th>
                  <th scope="col" className="px-2 py-2 text-right font-medium">Entry</th>
                  <th scope="col" className="px-2 py-2 text-right font-medium">Exit</th>
                  <th scope="col" className="px-2 py-2 text-right font-medium">Net P&amp;L</th>
                </tr>
              </thead>
              <tbody className="tabular-nums">
                {trades.slice(tradePage * TRADES_PER_PAGE, (tradePage + 1) * TRADES_PER_PAGE).map((trade) => (
                  <tr key={String(trade.index)} className="border-t border-border align-top even:bg-muted/20">
                    <td className="px-2 py-2">
                      <span className="capitalize">{String(trade.side)}</span>
                      {typeof trade.units === 'number' && (
                        <span className="block text-[10px] text-muted-foreground">{trade.units} units</span>
                      )}
                    </td>
                    <td className="px-2 py-2 text-right">
                      {money(trade.entryPrice)}
                      {typeof trade.openedAt === 'number' && Number.isFinite(trade.openedAt) && (
                        <span className="block text-[10px] text-muted-foreground">{momentText(trade.openedAt / 1000, timeZone)}</span>
                      )}
                    </td>
                    <td className="px-2 py-2 text-right">
                      {trade.isOpen ? 'open' : money(trade.exitPrice)}
                      {typeof trade.closedAt === 'number' && Number.isFinite(trade.closedAt) && (
                        <span className="block text-[10px] text-muted-foreground">{momentText(trade.closedAt / 1000, timeZone)}</span>
                      )}
                    </td>
                    <td className={cn(
                      'whitespace-nowrap px-2 py-2 text-right font-medium',
                      Number(trade.netProfit) >= 0 ? 'text-emerald-500' : 'text-destructive'
                    )}>
                      {money(trade.netProfit)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {trades.length > TRADES_PER_PAGE && (
            <div className="flex items-center justify-between gap-2 border-t border-border p-2 text-xs">
              <button type="button" className="rounded px-2 py-1 hover:bg-muted disabled:opacity-40"
                disabled={tradePage === 0} onClick={() => setTradePage((page) => page - 1)}>
                Previous
              </button>
              <span className="tabular-nums text-muted-foreground">
                {tradePage * TRADES_PER_PAGE + 1}-{Math.min((tradePage + 1) * TRADES_PER_PAGE, trades.length)} of {trades.length}
              </span>
              <button type="button" className="rounded px-2 py-1 hover:bg-muted disabled:opacity-40"
                disabled={(tradePage + 1) * TRADES_PER_PAGE >= trades.length}
                onClick={() => setTradePage((page) => page + 1)}>
                Next
              </button>
            </div>
          )}
        </div>
      )
  } else if (seriesFrom(points)[tab].length < 2) {
    body = (
      <Empty>
        {tab === 'equity'
          ? 'This run has too few bars to draw an equity curve.'
          : 'This run has too few bars to draw its drawdown.'}
      </Empty>
    )
  } else {
    // Keyed by tab, so switching builds the chart afresh for the series shown.
    body = (
      <div className="flex flex-col gap-1">
        <p className="text-[11px] tabular-nums text-muted-foreground">
          {headline(points, tab, currency, timeZone)}
        </p>
        <BacktestChart
          key={tab}
          points={points}
          show={tab}
          currency={currency}
          timeZone={timeZone}
        />
      </div>
    )
  }

  return (
    <div className="flex flex-col gap-1.5">
      <div role="tablist" aria-label="Backtest results" className="flex gap-1">
        {TABS.map(({ id, label }) => (
          <button
            key={id}
            type="button"
            role="tab"
            aria-selected={tab === id}
            onClick={() => choose(id)}
            className={cn(
              'h-6 rounded px-2 text-[11px] transition-colors',
              tab === id
                ? 'bg-accent font-medium text-foreground'
                : 'text-muted-foreground hover:bg-accent/50 hover:text-foreground'
            )}
          >
            {label}
            {id === 'trades' && trades.length > 0 ? ` (${trades.length})` : ''}
          </button>
        ))}
      </div>
      <div role="tabpanel" aria-label={TABS.find((t) => t.id === tab)?.label}>
        {body}
      </div>
    </div>
  )
}

function Empty({ children }: { children: ReactNode }) {
  return (
    <p className="flex h-24 items-center justify-center rounded border border-dashed border-border px-3 text-center text-[11px] text-muted-foreground">
      {children}
    </p>
  )
}

/**
 * One line over a curve, in words: where equity ended and how far it moved,
 * or how deep the worst drawdown went and when.
 */
export function headline(
  points: readonly CurvePoint[],
  show: CurveKind,
  currency: string,
  timeZone: string
): ReactNode {
  const series = seriesFrom(points)
  if (show === 'equity') {
    const first = series.equity[0]
    const last = series.equity[series.equity.length - 1]
    if (!first || !last) return null
    const change = last.value - first.value
    const pct = first.value !== 0 ? (change / first.value) * 100 : 0
    return (
      <>
        <span className="font-medium text-foreground">Equity {moneyText(last.value, currency)}</span>
        <span className={change >= 0 ? 'text-emerald-500' : 'text-destructive'}>
          {` ${signedMoney(change, currency)} (${signedPercent(pct)})`}
        </span>
        {` from ${moneyText(first.value, currency)} at the start`}
      </>
    )
  }
  let deepest: { time: number; value: number } | null = null
  for (const point of series.drawdown) if (!deepest || point.value < deepest.value) deepest = point
  if (!deepest || deepest.value >= 0) return 'No drawdown: equity never fell below an earlier high.'
  const at = deepest.time
  const pct = series.drawdownPercent.find((point) => point.time === at)?.value
  return (
    <>
      <span className="font-medium text-foreground">Deepest drawdown </span>
      <span className="text-destructive">
        {moneyText(deepest.value, currency)}
        {pct !== undefined ? ` (${signedPercent(pct)})` : ''}
      </span>
      {` on ${momentText(at, timeZone)}`}
    </>
  )
}
