import { isAxiosError } from 'axios'
import { type ReactNode, useId, useState } from 'react'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { EntryStrategyPicker } from './EntryStrategyPicker'
import { showToast } from '@/utils/toast'
import {
  advanced,
  type Config,
  type Kind,
  newStop,
  newTarget,
  type Stop,
  type Strategy,
  type Target,
  type Template,
  templatesApi,
  units,
  useTemplates,
  validate,
} from './model'

export const titles = {
  strategy: 'Custom Strategy Parameters',
  stop: 'Custom Stop Strategy Parameters',
}
export const selectClass = 'h-8 min-w-0 rounded-md border border-input bg-background px-2 text-sm'
const controlClass = 'h-8 min-w-0 text-sm'
const tableClass = 'w-full border-separate border-spacing-x-2 border-spacing-y-1 text-left text-xs'

function Field({ label, children }: { label: string; children: ReactNode }) {
  return (
    <label className="grid min-w-0 gap-1 text-xs font-medium">
      {label}
      {children}
    </label>
  )
}

function Numeric({
  label,
  value,
  change,
  whole = false,
}: {
  label: string
  value: number
  change: (value: number) => void
  whole?: boolean
}) {
  return (
    <Input
      className={controlClass}
      aria-label={label}
      type="number"
      min={0}
      step={whole ? 1 : 0.01}
      value={Number.isNaN(value) ? '' : value}
      onChange={(e) => change(e.target.valueAsNumber)}
    />
  )
}

function Units({ value, change }: { value: string; change: (value: string) => void }) {
  return (
    <Field label="Parameter Type">
      <select className={selectClass} value={value} onChange={(e) => change(e.target.value)}>
        {units.map((name) => (
          <option key={name}>{name}</option>
        ))}
      </select>
    </Field>
  )
}

export function StopFields({ value, change }: { value: Stop; change: (value: Stop) => void }) {
  const radio = useId()
  return (
    <div className="grid gap-2">
      <Units value={value.units} change={(units) => change({ ...value, units })} />
      <details open className="rounded-md border px-3 py-2">
        <summary className="cursor-pointer text-sm font-medium">
          Auto Breakeven · {value.units}
        </summary>
        <div className="mt-2 grid grid-cols-2 gap-3">
          <Field label="Profit Trigger">
            <Numeric
              label="Breakeven Profit Trigger"
              value={value.trigger}
              change={(trigger) => change({ ...value, trigger })}
            />
          </Field>
          <Field label="Plus">
            <Numeric
              label="Breakeven Plus"
              value={value.plus}
              change={(plus) => change({ ...value, plus })}
            />
          </Field>
        </div>
      </details>
      <details open className="rounded-md border px-3 py-2">
        <summary className="cursor-pointer text-sm font-medium">Auto Trail · {value.units}</summary>
        <div className="mt-2 flex flex-wrap gap-x-5 gap-y-2">
          {['None', '1 Step', '2 Steps', '3 Steps'].map((name, count) => (
            <label key={name} className="flex items-center gap-1.5 text-xs">
              <input
                type="radio"
                name={radio}
                checked={value.steps.length === count}
                onChange={() =>
                  change({
                    ...value,
                    steps: Array.from(
                      { length: count },
                      (_, index) => value.steps[index] ?? { loss: 0, trigger: 0, frequency: 0 }
                    ),
                  })
                }
              />
              {name}
            </label>
          ))}
        </div>
        {value.steps.length > 0 && (
          <div className="mt-2 overflow-x-auto">
            <table className={tableClass}>
              <thead>
                <tr>
                  {['Step', 'Stop Loss', 'Profit Trigger', 'Frequency'].map((head) => (
                    <th key={head}>{head}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {value.steps.map((row, index) => (
                  <tr key={index}>
                    <th scope="row">Step {index + 1}</th>
                    {(['loss', 'trigger', 'frequency'] as const).map((key, column) => (
                      <td key={key}>
                        <Numeric
                          label={`${['Stop Loss', 'Profit Trigger', 'Frequency'][column]} for step ${index + 1}`}
                          value={row[key]}
                          change={(amount) =>
                            change({
                              ...value,
                              steps: value.steps.map((item, i) =>
                                i === index ? { ...item, [key]: amount } : item
                              ),
                            })
                          }
                        />
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </details>
      <details open className="rounded-md border px-3 py-2">
        <summary className="cursor-pointer text-sm font-medium">Simulated Stop</summary>
        <div className="mt-2 flex items-end gap-4">
          <Field label="Volume Trigger">
            <Numeric
              label="Volume Trigger"
              value={value.volume}
              whole
              change={(volume) => change({ ...value, volume })}
            />
          </Field>
          <label className="flex h-8 items-center gap-2 text-xs">
            <input
              type="checkbox"
              checked={value.enabled}
              onChange={(e) => change({ ...value, enabled: e.target.checked })}
            />{' '}
            Enabled
          </label>
        </div>
        {value.enabled && (
          <p className="mt-1 text-xs text-muted-foreground">
            Saved for configuration. The existing runner has no volume-triggered stop.
          </p>
        )}
      </details>
    </div>
  )
}

export function StrategyFields({
  value,
  change,
}: {
  value: Strategy
  change: (value: Strategy) => void
}) {
  const { rows, error } = useTemplates('stop')
  const [selected, setSelected] = useState(0)
  const [editing, setEditing] = useState<number>()
  const rowGroup = useId()
  const patch = (index: number, next: Partial<Target>) =>
    change({
      ...value,
      targets: value.targets.map((row, i) => (i === index ? { ...row, ...next } : row)),
    })
  return (
    <div className="grid gap-3">
      <EntryStrategyPicker
        value={value.entryStrategy}
        change={(entryStrategy) => change({ ...value, entryStrategy })}
      />
      <div className="grid grid-cols-2 gap-3">
        <Field label="Order Quantity">
          <Numeric
            label="Order Quantity"
            whole
            value={value.quantity}
            change={(quantity) => change({ ...value, quantity })}
          />
        </Field>
        <Field label="TIF">
          <select
            className={selectClass}
            value={value.tif}
            onChange={(e) => change({ ...value, tif: e.target.value })}
          >
            <option>DAY</option>
          </select>
        </Field>
        <Units value={value.units} change={(units) => change({ ...value, units })} />
      </div>
      {error && (
        <p role="alert" className="text-xs text-destructive">
          {error}
        </p>
      )}
      <div className="overflow-x-auto">
        <table className={`${tableClass} min-w-[490px]`}>
          <thead>
            <tr>
              {[
                'Target',
                'Quantity',
                `Stop Loss · ${value.units}`,
                `Profit · ${value.units}`,
                'Stop Strategy',
              ].map((head) => (
                <th key={head}>{head}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {value.targets.map((row, index) => (
              <tr key={index}>
                <th scope="row" className="whitespace-nowrap">
                  <label className="flex items-center gap-1">
                    <input
                      type="radio"
                      name={rowGroup}
                      checked={Math.min(selected, value.targets.length - 1) === index}
                      onChange={() => setSelected(index)}
                    />
                    Target {index + 1}
                  </label>
                </th>
                {(['quantity', 'loss', 'profit'] as const).map((key) => (
                  <td key={key}>
                    <Numeric
                      label={`Target ${index + 1} ${key}`}
                      value={row[key]}
                      whole={key === 'quantity'}
                      change={(amount) => patch(index, { [key]: amount })}
                    />
                  </td>
                ))}
                <td>
                  <div className="flex gap-1">
                    <select
                      className={`${selectClass} w-full`}
                      aria-label={`Stop Strategy for Target ${index + 1}`}
                      value={row.selection}
                      onChange={(e) => {
                        const selection = e.target.value
                        if (selection === 'custom') {
                          setEditing(index)
                          return
                        }
                        const template = rows.find((item) => item.id === selection)
                        patch(index, {
                          selection,
                          stop: template ? (template.config as Stop) : null,
                        })
                      }}
                    >
                      <option value="none">None</option>
                      <option value="custom">Custom</option>
                      <option value="default">Use Deploy default</option>
                      {rows.map((item) => (
                        <option key={item.id} value={item.id}>
                          {item.name}
                        </option>
                      ))}
                      {!['none', 'custom', 'default'].includes(row.selection) &&
                        !rows.some((item) => item.id === row.selection) && (
                          <option value={row.selection}>Saved stop snapshot</option>
                        )}
                    </select>
                    {row.stop && (
                      <Button size="sm" variant="outline" onClick={() => setEditing(index)}>
                        Edit
                      </Button>
                    )}
                  </div>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <div className="flex justify-end gap-2">
        <Button
          size="sm"
          variant="outline"
          disabled={value.targets.length >= 30}
          onClick={() => {
            setSelected(value.targets.length)
            change({ ...value, targets: [...value.targets, newTarget()] })
          }}
        >
          Add
        </Button>
        <Button
          size="sm"
          variant="outline"
          disabled={value.targets.length === 1}
          onClick={() => {
            const index = Math.min(selected, value.targets.length - 1)
            change({ ...value, targets: value.targets.filter((_, i) => i !== index) })
            setSelected(Math.max(0, index - 1))
          }}
        >
          Remove
        </Button>
      </div>
      <details className="rounded-md border px-3 py-2">
        <summary className="cursor-pointer text-sm font-medium">More</summary>
        <div className="mt-2 grid gap-2 sm:grid-cols-3">
          {(Object.entries(advanced) as [keyof typeof advanced, string][]).map(([key, label]) => (
            <label className="flex items-center gap-2 text-xs" key={key}>
              <input
                type="checkbox"
                checked={value.more[key]}
                onChange={(e) =>
                  change({ ...value, more: { ...value.more, [key]: e.target.checked } })
                }
              />
              {label}
            </label>
          ))}
          <Field label="Chase Limit">
            <Numeric
              label="Chase Limit"
              value={value.more.chaseLimit}
              change={(chaseLimit) => change({ ...value, more: { ...value.more, chaseLimit } })}
            />
          </Field>
          <Field label="Shadow Strategy">
            <select className={selectClass} value="none" disabled>
              <option value="none">None</option>
            </select>
          </Field>
        </div>
        <p className="mt-2 text-xs text-muted-foreground">
          These settings can be saved. The existing Deploy runner has no matching controls.
        </p>
      </details>
      {editing !== undefined && (
        <ParameterModal
          kind="stop"
          initial={value.targets[editing].stop ?? newStop(value.units)}
          close={() => setEditing(undefined)}
          apply={(config, id) => {
            patch(editing, { selection: id ?? 'custom', stop: config as Stop })
            setEditing(undefined)
          }}
        />
      )}
    </div>
  )
}

export function NameDialog({
  kind,
  config,
  existing,
  mode,
  close,
  saved,
}: {
  kind: Kind
  config?: Config
  existing?: Template
  mode?: 'rename' | 'duplicate' | 'edit'
  close: () => void
  saved: (template: Template) => void
}) {
  const [name, setName] = useState(mode === 'duplicate' ? '' : (existing?.name ?? ''))
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [collision, setCollision] = useState<Template>()
  async function save() {
    setBusy(true)
    setError('')
    try {
      const path = [kind, existing?.id, mode === 'duplicate' ? 'duplicate' : undefined]
        .filter(Boolean)
        .join('/')
      const template = await templatesApi<Template>(
        path,
        existing && mode !== 'duplicate' ? 'PATCH' : 'POST',
        {
          name,
          config,
          overwrite_id: collision?.id,
          overwrite_version: collision?.version,
        }
      )
      showToast.success('Strategy template saved')
      saved(template)
    } catch (cause) {
      if (
        !existing &&
        isAxiosError(cause) &&
        cause.response?.status === 409 &&
        cause.response.data.data
      )
        setCollision(cause.response.data.data)
      setError(cause instanceof Error ? cause.message : 'Template save failed')
    } finally {
      setBusy(false)
    }
  }
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open && !busy) close()
      }}
    >
      <DialogContent className="sm:max-w-sm">
        <DialogHeader>
          <DialogTitle>
            {mode === 'rename' ? 'Rename' : mode === 'duplicate' ? 'Duplicate' : 'Save'}{' '}
            {kind === 'stop' ? 'Stop Strategy Template' : 'Strategy Template'}
          </DialogTitle>
          <DialogDescription className="sr-only">
            Choose the name shown in template selectors.
          </DialogDescription>
        </DialogHeader>
        <form
          className="grid gap-3"
          onSubmit={(e) => {
            e.preventDefault()
            void save()
          }}
        >
          <Field label="Template Name">
            <Input
              required
              maxLength={64}
              value={name}
              onChange={(e) => {
                setName(e.target.value)
                setCollision(undefined)
                setError('')
              }}
            />
          </Field>
          {error && (
            <p role="alert" className="text-sm text-destructive">
              {error}
            </p>
          )}
          {collision && (
            <p className="text-sm">Replace “{collision.name}” with this configuration?</p>
          )}
          <DialogFooter>
            <Button type="button" variant="outline" disabled={busy} onClick={close}>
              Cancel
            </Button>
            <Button disabled={busy || !name.trim()}>
              {collision ? 'Confirm overwrite' : 'Save'}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}

export function ParameterEditor({
  kind,
  initial,
  apply,
  cancel,
  saved,
  editing,
}: {
  kind: Kind
  initial: Config
  apply: (value: Config) => void
  cancel: () => void
  saved?: (template: Template) => void
  editing?: Template
}) {
  const [value, setValue] = useState(initial)
  const [name, setName] = useState(false)
  const [error, setError] = useState('')
  function check(callback: () => void) {
    const message = validate(value)
    setError(message)
    if (!message) callback()
  }
  return (
    <div className="grid gap-3">
      {kind === 'strategy' ? (
        <StrategyFields value={value as Strategy} change={setValue} />
      ) : (
        <StopFields value={value as Stop} change={setValue} />
      )}
      {error && (
        <p role="alert" className="text-sm text-destructive">
          {error}
        </p>
      )}
      <div className="flex flex-wrap justify-end gap-2">
        <Button size="sm" variant="outline" onClick={() => check(() => setName(true))}>
          Save as Template
        </Button>
        <Button size="sm" onClick={() => check(() => apply(value))}>
          OK
        </Button>
        <Button size="sm" variant="outline" onClick={cancel}>
          Cancel
        </Button>
      </div>
      {name && (
        <NameDialog
          kind={kind}
          config={value}
          existing={editing}
          mode={editing ? 'edit' : undefined}
          close={() => setName(false)}
          saved={(template) => {
            setName(false)
            setValue(template.config)
            saved?.(template)
          }}
        />
      )}
    </div>
  )
}

export function ParameterModal({
  kind,
  initial,
  close,
  apply,
}: {
  kind: Kind
  initial: Config
  close: () => void
  apply: (value: Config, id?: string) => void
}) {
  const [saved, setSaved] = useState<Template>()
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open) close()
      }}
    >
      <DialogContent className="max-h-[90vh] overflow-y-auto sm:max-w-3xl">
        <DialogHeader>
          <DialogTitle>{titles[kind]}</DialogTitle>
          <DialogDescription className="sr-only">Edit template parameters</DialogDescription>
        </DialogHeader>
        <ParameterEditor
          kind={kind}
          initial={initial}
          apply={(value) => {
            const id =
              saved && JSON.stringify(value) === JSON.stringify(saved.config) ? saved.id : undefined
            apply(value, id)
          }}
          cancel={close}
          saved={setSaved}
        />
      </DialogContent>
    </Dialog>
  )
}
