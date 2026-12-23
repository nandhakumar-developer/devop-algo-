import { useState } from 'react'
import { Button } from '@/components/ui/button'
import { showToast } from '@/utils/toast'
import { NameDialog, ParameterEditor, titles } from './Forms'
import {
  type Config,
  type Kind,
  newStop,
  newStrategy,
  type Template,
  templatesApi,
  useTemplates,
} from './model'

export default function ParameterPage({ kind }: { kind: Kind }) {
  const { rows, loading, error } = useTemplates(kind)
  const [initial, setInitial] = useState<Config>(() =>
    kind === 'stop' ? newStop() : newStrategy()
  )
  const [applied, setApplied] = useState(initial)
  const [revision, setRevision] = useState(0)
  const [editing, setEditing] = useState<Template>()
  const [action, setAction] = useState<{ row: Template; mode: 'rename' | 'duplicate' }>()
  function load(value: Config, edit?: Template) {
    setInitial(value)
    setEditing(edit)
    setRevision((number) => number + 1)
  }
  return (
    <main className="mx-auto grid max-w-4xl gap-5 p-4">
      <h1 className="text-xl font-semibold">{titles[kind]}</h1>
      <section className="rounded-md border bg-card p-4">
        <ParameterEditor
          key={revision}
          kind={kind}
          initial={initial}
          editing={editing}
          apply={(value) => {
            setApplied(value)
            load(value, editing)
            showToast.success('Parameters applied to this form')
          }}
          cancel={() => load(applied)}
          saved={(row) => {
            setApplied(row.config)
            if (editing) setEditing(row)
          }}
        />
      </section>
      <section className="grid gap-2">
        <h2 className="text-base font-semibold">
          Saved {kind === 'stop' ? 'Custom Stop Strategy' : 'Custom Strategy'} Templates
        </h2>
        {error && (
          <p role="alert" className="text-destructive">
            {error}
          </p>
        )}
        {loading ? (
          <output>Loading templates…</output>
        ) : (
          <div className="overflow-x-auto rounded-md border">
            <table className="w-full text-left text-xs">
              <thead className="bg-muted">
                <tr>
                  {(kind === 'stop'
                    ? ['Template Name', 'Auto Breakeven', 'Auto Trail', 'Simulated Stop']
                    : ['Template Name', 'Order Quantity', 'Parameter Type', 'Targets']
                  )
                    .concat('Last Modified (IST)', 'Actions')
                    .map((head) => (
                      <th key={head} className="p-2">
                        {head}
                      </th>
                    ))}
                </tr>
              </thead>
              <tbody>
                {rows.map((row) => {
                  const config = row.config
                  const summary =
                    'targets' in config
                      ? [config.quantity, config.units, config.targets.length]
                      : [
                          config.trigger ? `${config.trigger} ${config.units}` : 'Off',
                          config.steps.length ? String(config.steps.length) : 'None',
                          config.enabled ? 'Enabled' : 'Off',
                        ]
                  return (
                    <tr key={row.id} className="border-t">
                      <th scope="row" className="p-2">
                        {row.name}
                      </th>
                      {summary.map((value, index) => (
                        <td key={index} className="p-2">
                          {value}
                        </td>
                      ))}
                      <td className="whitespace-nowrap p-2">
                        {new Date(row.updated_at).toLocaleString('en-IN', {
                          timeZone: 'Asia/Kolkata',
                        })}
                      </td>
                      <td className="p-2">
                        <div className="flex flex-wrap">
                          <Button
                            size="sm"
                            variant="ghost"
                            onClick={() => {
                              setApplied(config)
                              load(config)
                            }}
                          >
                            Load
                          </Button>
                          <Button
                            size="sm"
                            variant="ghost"
                            onClick={() => {
                              setApplied(config)
                              load(config, row)
                            }}
                          >
                            Edit
                          </Button>
                          <Button
                            size="sm"
                            variant="ghost"
                            onClick={() => setAction({ row, mode: 'rename' })}
                          >
                            Rename
                          </Button>
                          <Button
                            size="sm"
                            variant="ghost"
                            onClick={() => setAction({ row, mode: 'duplicate' })}
                          >
                            Duplicate
                          </Button>
                          <Button
                            size="sm"
                            variant="ghost"
                            onClick={async () => {
                              if (!window.confirm(`Delete template “${row.name}”?`)) return
                              try {
                                await templatesApi(`${kind}/${row.id}`, 'DELETE')
                                if (editing?.id === row.id) setEditing(undefined)
                                showToast.success('Template deleted')
                              } catch (cause) {
                                showToast.error(
                                  cause instanceof Error ? cause.message : 'Delete failed'
                                )
                              }
                            }}
                          >
                            Delete
                          </Button>
                        </div>
                      </td>
                    </tr>
                  )
                })}
                {!rows.length && (
                  <tr>
                    <td className="p-3" colSpan={6}>
                      No saved templates.
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
        )}
      </section>
      {action && (
        <NameDialog
          kind={kind}
          existing={action.row}
          mode={action.mode}
          close={() => setAction(undefined)}
          saved={(row) => {
            if (action.mode === 'rename' && editing?.id === row.id) setEditing(row)
            setAction(undefined)
          }}
        />
      )}
    </main>
  )
}
