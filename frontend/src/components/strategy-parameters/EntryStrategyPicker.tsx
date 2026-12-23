import { useEffect, useState } from 'react'
import { kindOf, listScripts, readScript } from '@/lib/trading/openscriptFiles'

export function EntryStrategyPicker({
  value,
  change,
}: {
  value: string | undefined
  change: (file: string | undefined) => void
}) {
  const [files, setFiles] = useState<string[]>([])
  const [state, setState] = useState<'loading' | 'loaded' | 'error'>('loading')
  useEffect(() => {
    const controller = new AbortController()
    void (async () => {
      try {
        const scripts = await listScripts(controller.signal)
        const kinds = await Promise.allSettled(
          scripts.map(async ({ file }) =>
            (await kindOf(await readScript(file, controller.signal))) === 'strategy' ? file : null
          )
        )
        if (controller.signal.aborted) return
        setFiles(
          kinds.flatMap((item) => (item.status === 'fulfilled' && item.value ? [item.value] : []))
        )
        setState(kinds.some((item) => item.status === 'rejected') ? 'error' : 'loaded')
      } catch {
        if (!controller.signal.aborted) setState('error')
      }
    })()
    return () => controller.abort()
  }, [])
  return (
    <label className="grid gap-1 text-xs font-medium">
      Entry Strategy
      <select
        className="h-8 min-w-0 rounded-md border border-input bg-background px-2 text-sm"
        value={value ?? ''}
        onChange={(event) => change(event.target.value || undefined)}
      >
        <option value="">
          {state === 'loading' ? 'Loading strategies…' : 'Choose an entry strategy'}
        </option>
        {value && !files.includes(value) && <option value={value}>{value} (linked)</option>}
        {files.map((file) => (
          <option key={file} value={file}>
            {file}
          </option>
        ))}
      </select>
      {state === 'error' && (
        <span role="alert" className="text-destructive">
          Some entry strategies could not be loaded.
        </span>
      )}
    </label>
  )
}
