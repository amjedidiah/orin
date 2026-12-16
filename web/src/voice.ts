/** Voice input in the composer: what it can do here and what to say when it can't. */

/** A press shorter than this is a tap: it starts recording, and the next tap stops it. */
export const TAP_MS = 350
/** Anything shorter than this can't hold a word. */
export const MIN_RECORDING_MS = 400
/** The server takes ten minutes at most; stop well before. */
export const MAX_RECORDING_MS = 5 * 60 * 1000

export const VOICE_MESSAGES = {
  denied: "Orin can't hear you: the microphone is blocked. Allow it in your browser's site settings.",
  noMic: 'No microphone was found on this device.',
  noSpeech: "I didn't catch anything. Hold the microphone and speak, then let go.",
  notSetUp: "Voice input isn't set up on this server.",
  failed: "That recording didn't go through. Try again, or type it.",
} as const

export function voiceSupported() {
  return (
    typeof window !== 'undefined' &&
    typeof window.MediaRecorder !== 'undefined' &&
    typeof navigator.mediaDevices?.getUserMedia === 'function'
  )
}

export function micProblem(error: unknown): string {
  const name = error instanceof DOMException ? error.name : ''
  if (name === 'NotAllowedError' || name === 'SecurityError') return VOICE_MESSAGES.denied
  if (name === 'NotFoundError' || name === 'OverconstrainedError') return VOICE_MESSAGES.noMic
  return VOICE_MESSAGES.failed
}
