import { useState } from 'react'

import { secondaryButtonClass } from './AuthCard'

interface RecoveryCodesProps {
  codes: string[]
  onDone: () => void
}

/** One-time display of recovery codes: copy or download, then confirm they are saved. */
export function RecoveryCodes({ codes, onDone }: RecoveryCodesProps): JSX.Element {
  const [saved, setSaved] = useState(false)
  const [copied, setCopied] = useState(false)
  const text = codes.join('\n')

  function download(): void {
    const url = URL.createObjectURL(new Blob([`${text}\n`], { type: 'text/plain' }))
    const link = document.createElement('a')
    link.href = url
    link.download = 'building-intelligence-recovery-codes.txt'
    link.click()
    URL.revokeObjectURL(url)
  }

  return (
    <section className="space-y-3" aria-labelledby="recovery-codes-title">
      <h3 id="recovery-codes-title" className="text-sm font-semibold text-ink">
        Save your recovery codes
      </h3>
      <p className="text-sm text-slate-600">
        Each code signs you in once if you lose your authenticator. They are shown only now: store them somewhere
        safe, such as a password manager.
      </p>
      <ul aria-label="Recovery codes" className="grid grid-cols-2 gap-2 rounded-xl bg-slate-50 p-3 font-mono text-sm">
        {codes.map((code) => (
          <li key={code}>{code}</li>
        ))}
      </ul>
      <div className="flex flex-wrap gap-2">
        <button
          type="button"
          className={secondaryButtonClass}
          onClick={() => {
            void navigator.clipboard?.writeText(text).then(() => setCopied(true))
          }}
        >
          {copied ? 'Copied' : 'Copy'}
        </button>
        <button type="button" className={secondaryButtonClass} onClick={download}>
          Download
        </button>
      </div>
      <label className="flex items-center gap-2 text-sm text-ink">
        <input type="checkbox" checked={saved} onChange={(event) => setSaved(event.target.checked)} />
        I have saved these codes
      </label>
      <button
        type="button"
        className="rounded-xl bg-accent px-4 py-2 text-sm font-semibold text-white disabled:opacity-60"
        disabled={!saved}
        onClick={onDone}
      >
        Done
      </button>
    </section>
  )
}
