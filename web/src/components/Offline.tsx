import { WifiOff } from 'lucide-react'

type Props = {
  /** What the browser reports; false means the device itself has no connection. */
  online: boolean
  busy: boolean
  onRetry: () => void
}

export function Offline({ online, busy, onRetry }: Props) {
  return (
    <section className="operator-key" aria-labelledby="offline-title">
      <WifiOff aria-hidden="true" size={28} className="operator-key-icon" />
      <h1 id="offline-title" className="operator-key-title">
        {online ? "Orin isn't answering" : "You're offline"}
      </h1>
      <p className="operator-key-copy">
        {online
          ? "The board can't reach Orin's server. Check that it's running, then try again."
          : 'Orin needs a connection to put calls through. It will try again when you reconnect.'}
      </p>
      <button type="button" className="plug-in" disabled={busy} onClick={onRetry}>
        {busy ? 'Trying…' : 'Try again'}
      </button>
    </section>
  )
}
