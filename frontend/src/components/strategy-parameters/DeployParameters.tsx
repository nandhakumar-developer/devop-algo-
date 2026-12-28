import { useEffect, useState } from 'react'
import type { RunSettings } from '@/api/openscriptRunner'
import { webClient } from '@/api/client'
import { useThemeStore } from '@/stores/themeStore'
import { InstrumentPicker } from '@/components/trading/InstrumentPicker'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { declaredOf, inputsOf, settingsFromForm } from '@/lib/trading/backtestInputs'
import { factsFor } from '@/lib/trading/instrumentFacts'
import { compileSource, kindOf, readScript } from '@/lib/trading/openscriptFiles'
import { quantityOf } from '@/lib/trading/strategyQuantity'
import {
  advanced,
  type Strategy,
  type Target,
  type Template,
  templatesApi,
  useTemplates,
  validate,
} from './model'

function stopName(target: Target, stops: Template[]) {
  if (target.selection === 'none') return 'None'
  if (target.selection === 'default') return 'Deploy default (unassigned)'
  if (target.selection === 'custom') return 'Custom'
  return stops.find((stop) => stop.id === target.selection)?.name ?? 'Saved stop snapshot'
}

function Preview({
  config,
  stops,
  complete,
}: {
  config: Strategy
  stops: Template[]
  complete?: boolean
}) {
  return (
    <div className="grid gap-1 text-xs">
      <p>
        <strong>Entry Strategy</strong> {config.entryStrategy ?? 'Unlinked'}
      </p>
      <p>
        <strong>Order Quantity</strong> {config.quantity} units · <strong>TIF</strong> {config.tif}{' '}
        · {config.units}
      </p>
      <p>
        <strong>Targets</strong> {config.targets.length}
      </p>
      <ol className="grid gap-1">
        {config.targets.map((target, index) => (
          <li key={index} className="rounded border p-1.5">
            <p>
              <strong>Target {index + 1}</strong> · {target.quantity} units
            </p>
            <p>
              Stop Loss {target.loss} · Profit {target.profit}
            </p>
            <p>Stop Strategy {stopName(target, stops)}</p>
            <p>
              Auto Breakeven {target.stop?.trigger ? 'On' : 'Off'} · Auto Trail{' '}
              {target.stop?.steps.length || 'None'}
              {target.stop?.steps.length ? ' step(s)' : ''}
            </p>
            {complete && target.stop && (
              <div className="mt-1 grid gap-1">
                <p>
                  Stop units {target.stop.units} · Profit Trigger {target.stop.trigger} · Plus{' '}
                  {target.stop.plus}
                </p>
                {target.stop.steps.map((step, index) => (
                  <p key={index}>
                    Step {index + 1} · Stop Loss {step.loss} · Profit Trigger {step.trigger} ·
                    Frequency {step.frequency}
                  </p>
                ))}
                <p>
                  Simulated Stop {target.stop.enabled ? 'On' : 'Off'} · Volume Trigger{' '}
                  {target.stop.volume}
                </p>
              </div>
            )}
          </li>
        ))}
      </ol>
      {complete && (
        <section className="mt-2">
          <h4 className="font-semibold">More</h4>
          {Object.entries(advanced).map(([key, label]) => (
            <p key={key}>
              {label} {config.more[key as keyof typeof advanced] ? 'On' : 'Off'}
            </p>
          ))}
          <p>Chase Limit {config.more.chaseLimit}</p>
          <p>Shadow Strategy {config.more.shadow}</p>
        </section>
      )}
    </div>
  )
}

export function templateInputs(
  config: Strategy,
  program: unknown,
  managed = false
): NonNullable<RunSettings['inputs']> {
  const error = validate(config)
  if (error) throw new Error(error)
  if (config.tif !== 'DAY') throw new Error('This deployment supports DAY validity.')
  if (config.targets.length !== 1 && !managed)
    throw new Error(
      'Multiple targets are blocked. The runner can reconcile reported fills, but it has no per-target allocation or exit coordination with the entry script. Sandbox fills each individual order in full.'
    )
  const target = config.targets[0]
  if (!managed && (target.selection !== 'none' || target.stop))
    throw new Error(
      'Assigned stop strategies are blocked. This runner does not reconcile independent breakeven, trailing or simulated-stop orders.'
    )
  if (
    Object.entries(config.more).some(([key, value]) =>
      key === 'shadow' ? value !== 'none' : Boolean(value)
    )
  )
    throw new Error('The selected More settings are unavailable through this runner.')
  const risk = Boolean(target.loss || target.profit)
  if (risk && (!target.loss || !target.profit))
    throw new Error(
      'Enter both a positive stop loss and a positive profit target for single-target template exits.'
    )
  const modes: Record<string, number> = { Points: 0, Ticks: 1, Percentage: 2 }
  const mode = modes[config.units]
  if (risk && !managed && mode === undefined)
    throw new Error(
      'Single-target template exits support Points, Ticks and Percentage. INR conversion requires a verified contract multiplier.'
    )
  if (risk && config.units === 'Percentage' && target.loss >= 100)
    throw new Error('The stop-loss percentage must be below 100.')
  const quantity = quantityOf(program)
  if (declaredOf(program)?.qtyType !== 'units')
    throw new Error('The linked strategy must size orders in units to use this template.')
  if (quantity.kind === 'unknown')
    throw new Error('The linked strategy has no readable order quantity.')
  const declarations = inputsOf(program)
  const requested: Record<string, number | boolean> = {}
  if (quantity.kind === 'stated') {
    if (quantity.units !== config.quantity) {
      throw new Error(
        `The linked strategy uses a fixed quantity of ${quantity.units}, but this template uses ${config.quantity}. Edit the template quantity or link an existing strategy with a quantity input.`
      )
    }
  } else {
    requested[quantity.key] = config.quantity
  }
  if (managed) {
    if (
      config.entryStrategy !== 'buysell_template.oscript' ||
      quantity.kind !== 'input' ||
      quantity.key !== 'tradeQty'
    )
      throw new Error(
        'Managed targets require the current buysell_template.oscript quantity and exit inputs.'
      )
    if (
      config.targets.some(
        (row) => !row.loss || !row.profit || row.selection === 'default' || row.stop?.enabled
      )
    )
      throw new Error(
        'Each managed target needs a stop loss and profit target. Select a saved stop strategy or None. Volume simulation is unavailable.'
      )
    Object.assign(requested, { externalManaged: true, templateRisk: false })
  } else if (risk) {
    if (config.entryStrategy !== 'buysell_template.oscript')
      throw new Error(
        'Link buysell_template.oscript to apply the single-target stop and profit inputs.'
      )
    Object.assign(requested, {
      templateRisk: true,
      templateUnits: mode,
      templateLoss: target.loss,
      templateProfit: target.profit,
    })
  }
  const inputs = settingsFromForm(
    declarations,
    Object.fromEntries(Object.entries(requested).map(([key, value]) => [key, String(value)]))
  )
  if (quantity.kind === 'input' && inputs[quantity.key] !== config.quantity) {
    throw new Error(
      'The template quantity is outside the linked script’s allowed input values. Edit the template or change the linked strategy.'
    )
  }
  if (Object.entries(requested).some(([key, value]) => inputs[key] !== value)) {
    throw new Error('The linked program does not accept the requested template exit inputs.')
  }
  return inputs
}

type Chart = Pick<RunSettings, 'symbol' | 'exchange' | 'interval'>
type Checked = {
  id: string
  version: number
  inputs?: NonNullable<RunSettings['inputs']>
  error?: string
  quantity?: ReturnType<typeof quantityOf>
  managed?: boolean
}

export function DeployParameters({
  strategies,
  chart,
  deploy,
}: {
  strategies: string[]
  chart: Chart | null
  deploy: (draft: RunSettings) => Promise<unknown>
}) {
  const templates = useTemplates('strategy')
  const stops = useTemplates('stop')
  const [selected, setSelected] = useState('')
  const row = templates.rows.find((template) => template.id === selected)
  const config = row?.config as Strategy | undefined
  const file = config?.entryStrategy
  const mode = useThemeStore((state) => state.appMode)
  const [supportsTargets, setSupportsTargets] = useState<boolean | null>(null)
  const [association, setAssociation] = useState('')
  const [relink, setRelink] = useState(false)
  const [review, setReview] = useState(false)
  const [checked, setChecked] = useState<Checked>()
  const [busy, setBusy] = useState(false)
  const [result, setResult] = useState<{ message: string; error?: boolean }>()
  const chartIsIndex = chart?.exchange.toUpperCase().endsWith('_INDEX')
  const [instrument, setInstrument] = useState(() => ({
    symbol: chartIsIndex ? '' : (chart?.symbol ?? ''),
    exchange: chartIsIndex ? '' : (chart?.exchange ?? ''),
    interval: chart?.interval ?? '',
    product: 'MIS',
  }))
  const compatibility =
    checked && row && checked.id === row.id && checked.version === row.version ? checked : undefined
  const needsTargets = Boolean(
    config &&
      (config.targets.length !== 1 ||
        config.targets.some((target) => target.selection !== 'none' || target.stop))
  )

  useEffect(() => {
    const controller = new AbortController()
    setSupportsTargets(null)
    void webClient
      .request<{ available: boolean }>({
        method: 'GET',
        url: '/openscript/runner/template-capability',
        signal: controller.signal,
      })
      .then(({ data }) => {
        if (!controller.signal.aborted) setSupportsTargets(data.available === true)
      })
      .catch(() => {
        if (!controller.signal.aborted) setSupportsTargets(false)
      })
    return () => controller.abort()
  }, [mode])

  useEffect(() => {
    if (!row || !config || !file) return
    if (needsTargets && supportsTargets === null) return
    const controller = new AbortController()
    void (async () => {
      try {
        const source = await readScript(file, controller.signal)
        if ((await kindOf(source)) !== 'strategy')
          throw new Error(
            'The linked file is no longer an entry strategy. Change the linked strategy.'
          )
        const built = await compileSource(file, source)
        if (!built.ok || built.program === undefined)
          throw new Error(
            'The linked entry strategy could not compile. Fix it in the script editor or choose another strategy.'
          )
        const program = JSON.parse(built.program)
        const quantity = quantityOf(program)
        try {
          const managed = needsTargets && supportsTargets === true && mode !== 'live'
          if (needsTargets && !managed)
            throw new Error('Managed targets require the Sandbox runner and Analyzer mode.')
          const inputs = templateInputs(config, program, managed)
          if (!controller.signal.aborted)
            setChecked({ id: row.id, version: row.version, inputs, quantity, managed })
        } catch (cause) {
          if (!controller.signal.aborted)
            setChecked({
              id: row.id,
              version: row.version,
              quantity,
              error: cause instanceof Error ? cause.message : String(cause),
            })
        }
      } catch (cause) {
        if (!controller.signal.aborted)
          setChecked({
            id: row.id,
            version: row.version,
            error: cause instanceof Error ? cause.message : String(cause),
          })
      }
    })()
    return () => controller.abort()
  }, [row, config, file, needsTargets, supportsTargets, mode])

  async function associate() {
    if (!row || !config || !strategies.includes(association)) return
    setBusy(true)
    setResult(undefined)
    try {
      await templatesApi<Template>(`strategy/${row.id}`, 'PATCH', {
        version: row.version,
        config: { ...config, entryStrategy: association },
      })
      setRelink(false)
      setAssociation('')
    } catch (cause) {
      setResult({ message: cause instanceof Error ? cause.message : String(cause), error: true })
    } finally {
      setBusy(false)
    }
  }

  async function submit() {
    if (
      !config ||
      !file ||
      !row ||
      !compatibility?.inputs ||
      busy ||
      (needsTargets && (mode === 'live' || !supportsTargets))
    )
      return
    setBusy(true)
    setResult(undefined)
    try {
      const { symbol, exchange } = instrument
      const label = `${exchange}:${symbol}`
      const facts = await factsFor(symbol, exchange)
      if (exchange.toUpperCase().endsWith('_INDEX') || facts?.instrumentType === 'index') {
        throw new Error(`${label} is an index. Select a tradable instrument for deployment.`)
      }
      const lotSize = facts?.lotSize
      if (!lotSize || config.quantity % lotSize !== 0) {
        throw new Error(
          lotSize
            ? `Template quantity must be a multiple of the instrument lot size (${lotSize}).`
            : 'Instrument lot size could not be verified.'
        )
      }
      if (
        (compatibility.managed || (compatibility.inputs.templateRisk && config.units === 'Ticks')) &&
        !facts?.tickSize
      ) {
        throw new Error(
          `No valid tick size is recorded for ${label}. Select another instrument or refresh the master contracts.`
        )
      }
      if (compatibility.managed) {
        const index = config.targets.findIndex((target) => target.quantity % lotSize !== 0)
        if (index !== -1) {
          throw new Error(
            `Target ${index + 1} uses ${config.targets[index].quantity} units. For ${label}, every target must use a multiple of ${lotSize} units. Edit the template quantities or select another instrument.`
          )
        }
      }
      await deploy({
        file,
        ...instrument,
        inputs: compatibility.inputs,
        ...(compatibility.managed ? { templateId: row.id, templateVersion: row.version } : {}),
      })
      setResult({ message: 'Deployment saved. Start it from the existing deployment list.' })
    } catch (cause) {
      setResult({ message: cause instanceof Error ? cause.message : String(cause), error: true })
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="max-h-[55vh] overflow-y-auto border-b border-border bg-muted/40 p-2">
      <fieldset disabled={busy} className="grid gap-2">
        <label className="grid gap-1 text-xs font-medium">
          Custom Strategy Template
          <select
            className="h-7 rounded border border-border bg-background px-1.5 text-[11px]"
            value={selected}
            onChange={(event) => {
              setSelected(event.target.value)
              setAssociation('')
              setRelink(false)
              setResult(undefined)
              setChecked(undefined)
            }}
          >
            <option value="">
              {templates.loading ? 'Loading templates…' : 'Select a saved template'}
            </option>
            {templates.rows.map((template) => (
              <option key={template.id} value={template.id}>
                {template.name}
              </option>
            ))}
          </select>
        </label>
        {templates.error && (
          <p role="alert" className="text-xs text-destructive">
            {templates.error}
          </p>
        )}
        {config && (
          <>
            <div className="flex flex-wrap items-center gap-2 text-xs">
              <span>
                <strong>Linked Entry Strategy</strong> {file ?? 'Unlinked'}
              </span>
              {file && (
                <Button
                  size="sm"
                  variant="ghost"
                  onClick={() => {
                    setAssociation(file)
                    setRelink(!relink)
                  }}
                >
                  Change Entry Strategy
                </Button>
              )}
            </div>
            <p className="text-xs text-muted-foreground">
              Entry strategy quantity{' '}
              {(compatibility?.quantity?.kind === 'unknown'
                ? undefined
                : compatibility?.quantity?.units) ?? '—'}
              {compatibility?.quantity?.kind === 'input' ? ' (script default)' : ''}
              {' · '}Selected template quantity {config.quantity}
            </p>
            {(!file || relink) && (
              <div className="flex flex-wrap items-end gap-2">
                <label className="grid gap-1 text-xs">
                  Entry Strategy
                  <select
                    className="h-7 rounded border border-border bg-background px-1.5"
                    value={association}
                    onChange={(event) => setAssociation(event.target.value)}
                  >
                    <option value="">Choose a strategy</option>
                    {strategies.map((script) => (
                      <option key={script} value={script}>
                        {script}
                      </option>
                    ))}
                  </select>
                </label>
                <Button
                  size="sm"
                  disabled={!strategies.includes(association)}
                  onClick={() => void associate()}
                >
                  Save Link
                </Button>
              </div>
            )}
            {file && !compatibility && (
              <output className="text-xs">Checking linked strategy…</output>
            )}
            {compatibility?.error && (
              <p role="alert" className="text-xs text-destructive">
                {compatibility.error}
              </p>
            )}
            {chartIsIndex && !instrument.symbol && (
              <p className="text-xs text-muted-foreground">
                Select a tradable instrument. The current chart shows an index.
              </p>
            )}
            <InstrumentPicker
              {...instrument}
              onChange={(next) => {
                setInstrument((current) => ({ ...current, ...next }))
                setResult(undefined)
              }}
            />
            <Preview config={config} stops={stops.rows} />
            <Button
              size="sm"
              className="justify-self-start"
              variant="outline"
              onClick={() => setReview(true)}
            >
              Review Parameters
            </Button>
          </>
        )}
        {result && (
          <p
            role={result.error ? 'alert' : 'status'}
            className={result.error ? 'text-xs text-destructive' : 'text-xs'}
          >
            {result.message}
          </p>
        )}
        <Button
          size="sm"
          disabled={
            !compatibility?.inputs ||
            (needsTargets && (mode === 'live' || !supportsTargets)) ||
            !instrument.symbol.trim() ||
            !instrument.exchange.trim() ||
            !instrument.interval.trim()
          }
          onClick={() => void submit()}
        >
          Deploy
        </Button>
      </fieldset>
      {review && config && (
        <Dialog open onOpenChange={setReview}>
          <DialogContent className="max-h-[85vh] overflow-y-auto">
            <DialogHeader>
              <DialogTitle>Review Parameters</DialogTitle>
              <DialogDescription>{row?.name}</DialogDescription>
            </DialogHeader>
            <Preview config={config} stops={stops.rows} complete />
          </DialogContent>
        </Dialog>
      )}
    </div>
  )
}
