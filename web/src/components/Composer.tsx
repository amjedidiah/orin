import { ArrowUp, Mic, Square } from 'lucide-react'
import {
  type FormEvent,
  type KeyboardEvent,
  type MouseEvent,
  type PointerEvent,
  useEffect,
  useRef,
  useState,
} from 'react'
import { NotConfigured, NotFound } from '../api'
import {
  MAX_RECORDING_MS,
  MIN_RECORDING_MS,
  TAP_MS,
  VOICE_MESSAGES,
  micProblem,
  voiceSupported,
} from '../voice'

type Props = {
  busy: boolean
  onSend: (message: string) => void
  /** Turns a recording into text. Without it there is no microphone button. */
  onTranscribe?: (audio: Blob) => Promise<string>
}

type Voice = 'idle' | 'starting' | 'recording' | 'transcribing'


export function Composer({ busy, onSend, onTranscribe }: Props) {
  const [draft, setDraft] = useState('')
  const [voice, setVoice] = useState<Voice>('idle')
  const [voiceNote, setVoiceNote] = useState<string | null>(null)
  const formRef = useRef<HTMLFormElement>(null)
  const textRef = useRef<HTMLTextAreaElement>(null)
  const recorder = useRef<MediaRecorder | null>(null)
  const stream = useRef<MediaStream | null>(null)
  const startedAt = useRef(0)
  const pressedAt = useRef(0)
  const stopWanted = useRef(false)
  const mounted = useRef(true)
  const limit = useRef<ReturnType<typeof setTimeout> | null>(null)
  const ready = draft.trim().length > 0 && !busy
  const canTalk = Boolean(onTranscribe) && voiceSupported()

  function release() {
    if (limit.current) clearTimeout(limit.current)
    limit.current = null
    stream.current?.getTracks().forEach((track) => track.stop())
    stream.current = null
    recorder.current = null
  }

  // Let go of the microphone if the composer goes away mid-recording.
  useEffect(() => {
    mounted.current = true
    return () => {
      // A microphone request still waiting sees this and lets go once it's answered.
      mounted.current = false
      if (limit.current) clearTimeout(limit.current)
      stream.current?.getTracks().forEach((track) => track.stop())
    }
  }, [])

  function submit(event?: FormEvent) {
    event?.preventDefault()
    if (!ready) return
    onSend(draft.trim())
    setDraft('')
  }

  function onKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
      event.preventDefault()
      submit()
    }
  }

  async function finish(chunks: Blob[], type: string) {
    const heldFor = Date.now() - startedAt.current
    const audio = new Blob(chunks, { type })
    release()
    // The composer went away mid-recording: drop the audio rather than send it.
    if (!mounted.current) return
    if (audio.size === 0 || heldFor < MIN_RECORDING_MS || !onTranscribe) {
      setVoice('idle')
      setVoiceNote(VOICE_MESSAGES.noSpeech)
      return
    }
    setVoice('transcribing')
    try {
      const text = (await onTranscribe(audio)).trim()
      if (!text) {
        setVoiceNote(VOICE_MESSAGES.noSpeech)
        return
      }
      setDraft((current) => (current.trim() ? `${current.trimEnd()} ${text}` : text))
      setVoiceNote(null)
      textRef.current?.focus()
    } catch (error) {
      setVoiceNote(
        error instanceof NotConfigured || error instanceof NotFound
          ? VOICE_MESSAGES.notSetUp
          : VOICE_MESSAGES.failed,
      )
    } finally {
      setVoice('idle')
    }
  }

  async function start() {
    if (voice !== 'idle') return
    stopWanted.current = false
    setVoiceNote(null)
    setVoice('starting')
    let media: MediaStream
    try {
      media = await navigator.mediaDevices.getUserMedia({ audio: true })
    } catch (error) {
      if (!mounted.current) return
      setVoice('idle')
      setVoiceNote(micProblem(error))
      return
    }
    if (!mounted.current) {
      // The composer went away while the permission prompt was open: don't start recording.
      media.getTracks().forEach((track) => track.stop())
      return
    }
    const chunks: Blob[] = []
    let rec: MediaRecorder
    try {
      rec = new MediaRecorder(media)
    } catch {
      media.getTracks().forEach((track) => track.stop())
      setVoice('idle')
      setVoiceNote(VOICE_MESSAGES.failed)
      return
    }
    stream.current = media
    recorder.current = rec
    rec.ondataavailable = (event) => {
      if (event.data.size > 0) chunks.push(event.data)
    }
    rec.onstop = () => void finish(chunks, rec.mimeType || 'audio/webm')
    startedAt.current = Date.now()
    rec.start()
    setVoice('recording')
    limit.current = setTimeout(stop, MAX_RECORDING_MS)
    // The press ended while the microphone was still opening.
    if (stopWanted.current) stop()
  }

  function stop() {
    const rec = recorder.current
    if (!rec) {
      stopWanted.current = true
      return
    }
    if (rec.state !== 'inactive') rec.stop()
  }

  function onPointerDown(event: PointerEvent<HTMLButtonElement>) {
    if (event.button > 0) return
    // Keep the release with this button, so letting go outside it still stops a hold.
    event.currentTarget.setPointerCapture?.(event.pointerId)
    pressedAt.current = Date.now()
    if (voice === 'recording' || voice === 'starting') stop()
    else void start()
  }

  function onPointerUp() {
    // Held down: let go to stop. A quick tap leaves it running until the next tap.
    if (Date.now() - pressedAt.current >= TAP_MS && voice !== 'idle') stop()
  }

  function onClick(event: MouseEvent<HTMLButtonElement>) {
    // Pointer presses are handled above; this is Enter or Space on the focused button.
    if (event.detail !== 0) return
    if (voice === 'recording' || voice === 'starting') stop()
    else void start()
  }

  const recording = voice === 'recording' || voice === 'starting'
  const micLabel = recording
    ? 'Stop recording'
    : voice === 'transcribing'
      ? 'Transcribing'
      : 'Talk to Orin (hold, or tap to start and stop)'

  return (
    <form
      className={`line-key${canTalk ? ' line-key-voice' : ''}`}
      ref={formRef}
      onSubmit={submit}
    >
      <label className="visually-hidden" htmlFor="ask">
        Ask Orin
      </label>
      <textarea
        id="ask"
        ref={textRef}
        rows={1}
        value={draft}
        placeholder="Ask anything. Orin picks the line."
        onChange={(event) => setDraft(event.target.value)}
        onKeyDown={onKeyDown}
        maxLength={8000}
      />
      {canTalk && (
        <button
          type="button"
          className="mic"
          data-state={voice}
          aria-label={micLabel}
          aria-pressed={recording}
          disabled={voice === 'transcribing'}
          onPointerDown={onPointerDown}
          onPointerUp={onPointerUp}
          onPointerCancel={onPointerUp}
          onClick={onClick}
          onContextMenu={(event) => event.preventDefault()}
        >
          {recording ? (
            <Square aria-hidden="true" size={18} strokeWidth={2.25} />
          ) : (
            <Mic aria-hidden="true" size={20} strokeWidth={2.25} />
          )}
        </button>
      )}
      <button type="submit" className="send" disabled={!ready} aria-label="Put the call through">
        <ArrowUp aria-hidden="true" size={20} strokeWidth={2.25} />
      </button>
      {canTalk && (
        <p className="voice-note" role="status" aria-live="polite">
          {voice === 'recording'
            ? 'Listening…'
            : voice === 'transcribing'
              ? 'Writing down what you said…'
              : voiceNote}
        </p>
      )}
    </form>
  )
}
