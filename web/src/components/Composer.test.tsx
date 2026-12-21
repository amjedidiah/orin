import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { NotConfigured } from '../api'
import { VOICE_MESSAGES } from '../voice'
import { Composer } from './Composer'

class FakeRecorder {
  static made: FakeRecorder[] = []
  state: RecordingState = 'inactive'
  mimeType = 'audio/webm'
  ondataavailable: ((event: { data: Blob }) => void) | null = null
  onstop: (() => void) | null = null
  sound = new Blob(['synthetic audio'], { type: 'audio/webm' })

  constructor() {
    FakeRecorder.made.push(this)
  }

  start() {
    this.state = 'recording'
  }

  stop() {
    this.state = 'inactive'
    this.ondataavailable?.({ data: this.sound })
    this.onstop?.()
  }
}

let now = 1_000_000
const track = { stop: vi.fn() }
const getUserMedia = vi.fn()

function advance(ms: number) {
  now += ms
}

const MIC = /Talk to Orin/
const keyPress = { detail: 0 }

function setup(onTranscribe = vi.fn(async () => 'remind me to call Ada')) {
  const onSend = vi.fn()
  render(<Composer busy={false} onSend={onSend} onTranscribe={onTranscribe} />)
  return { onSend, onTranscribe }
}

async function speak(ms = 1500) {
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: MIC }), keyPress)
  })
  await screen.findByRole('button', { name: 'Stop recording' })
  advance(ms)
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: 'Stop recording' }), keyPress)
  })
}

describe('voice input', () => {
  beforeEach(() => {
    FakeRecorder.made = []
    getUserMedia.mockReset()
    getUserMedia.mockResolvedValue({ getTracks: () => [track] })
    track.stop.mockReset()
    vi.stubGlobal('MediaRecorder', FakeRecorder)
    Object.defineProperty(navigator, 'mediaDevices', {
      configurable: true,
      value: { getUserMedia },
    })
    vi.spyOn(Date, 'now').mockImplementation(() => now)
  })

  afterEach(() => {
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it('has no microphone without a transcriber', () => {
    render(<Composer busy={false} onSend={vi.fn()} />)

    expect(screen.queryByRole('button', { name: MIC })).toBeNull()
  })

  it('has no microphone where the browser cannot record', () => {
    vi.stubGlobal('MediaRecorder', undefined)
    setup()

    expect(screen.queryByRole('button', { name: MIC })).toBeNull()
  })

  it('puts what was said in the draft without sending it', async () => {
    const { onSend, onTranscribe } = setup()

    await speak()

    await waitFor(() => expect(screen.getByLabelText('Ask Orin')).toHaveValue('remind me to call Ada'))
    expect(onTranscribe).toHaveBeenCalledWith(expect.any(Blob))
    expect(onSend).not.toHaveBeenCalled()
    expect(track.stop).toHaveBeenCalled()
    expect(screen.getByRole('button', { name: 'Put the call through' })).toBeEnabled()
  })

  it('adds to a draft that is already there', async () => {
    setup()
    fireEvent.change(screen.getByLabelText('Ask Orin'), { target: { value: 'Tomorrow:' } })

    await speak()

    await waitFor(() =>
      expect(screen.getByLabelText('Ask Orin')).toHaveValue('Tomorrow: remind me to call Ada'),
    )
  })

  it('records while held and stops on release', async () => {
    const { onTranscribe } = setup()
    const mic = screen.getByRole('button', { name: MIC })

    await act(async () => {
      fireEvent.pointerDown(mic)
    })
    await screen.findByText('Listening…')
    advance(1200)
    await act(async () => {
      fireEvent.pointerUp(mic)
    })

    await waitFor(() => expect(onTranscribe).toHaveBeenCalledTimes(1))
  })

  it('keeps recording after a quick tap until the next one', async () => {
    const { onTranscribe } = setup()
    const mic = screen.getByRole('button', { name: MIC })

    await act(async () => {
      fireEvent.pointerDown(mic)
    })
    advance(100)
    await act(async () => {
      fireEvent.pointerUp(mic)
    })
    expect(FakeRecorder.made[0].state).toBe('recording')

    advance(2000)
    await act(async () => {
      fireEvent.pointerDown(screen.getByRole('button', { name: 'Stop recording' }))
    })

    await waitFor(() => expect(onTranscribe).toHaveBeenCalledTimes(1))
  })

  it('says so when the microphone is blocked', async () => {
    getUserMedia.mockRejectedValue(new DOMException('denied', 'NotAllowedError'))
    const { onTranscribe } = setup()

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: MIC }), keyPress)
    })

    expect(await screen.findByRole('status')).toHaveTextContent(VOICE_MESSAGES.denied)
    expect(onTranscribe).not.toHaveBeenCalled()
  })

  it('says so when there is no microphone', async () => {
    getUserMedia.mockRejectedValue(new DOMException('none', 'NotFoundError'))
    setup()

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: MIC }), keyPress)
    })

    expect(await screen.findByRole('status')).toHaveTextContent(VOICE_MESSAGES.noMic)
  })

  it('says nothing was heard when the transcript is empty', async () => {
    setup(vi.fn(async () => '   '))

    await speak()

    await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent(VOICE_MESSAGES.noSpeech))
    expect(screen.getByLabelText('Ask Orin')).toHaveValue('')
  })

  it('skips a press too short to hold a word', async () => {
    const { onTranscribe } = setup()

    await speak(100)

    await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent(VOICE_MESSAGES.noSpeech))
    expect(onTranscribe).not.toHaveBeenCalled()
  })

  it.each([
    [new Error('HTTP 502'), VOICE_MESSAGES.failed],
    [new NotConfigured(), VOICE_MESSAGES.notSetUp],
  ])('explains a failed transcription (%s)', async (error, message) => {
    setup(vi.fn(async () => Promise.reject(error)))

    await speak()

    await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent(message))
    expect(screen.getByRole('button', { name: MIC })).toBeEnabled()
  })

  it('holds on to the pointer so letting go outside the button still stops', async () => {
    setup()
    const mic = screen.getByRole('button', { name: MIC })
    const capture = vi.fn()
    mic.setPointerCapture = capture

    await act(async () => {
      fireEvent.pointerDown(mic, { pointerId: 7 })
    })

    expect(capture).toHaveBeenCalledWith(7)
  })

  it('drops a recording cut off by the composer going away', async () => {
    const onTranscribe = vi.fn(async () => 'hi')
    const { unmount } = render(
      <Composer busy={false} onSend={vi.fn()} onTranscribe={onTranscribe} />,
    )

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: MIC }), keyPress)
    })
    await screen.findByRole('button', { name: 'Stop recording' })
    advance(1500)
    unmount()
    // Stopping the tracks ends the recording, which fires its stop event.
    FakeRecorder.made[0].stop()
    await act(async () => undefined)

    expect(track.stop).toHaveBeenCalled()
    expect(onTranscribe).not.toHaveBeenCalled()
  })

  it('lets go of a microphone granted after the composer is gone', async () => {
    let grant: (media: { getTracks: () => (typeof track)[] }) => void = () => undefined
    getUserMedia.mockReturnValue(new Promise((resolve) => (grant = resolve)))
    const { unmount } = render(
      <Composer busy={false} onSend={vi.fn()} onTranscribe={vi.fn(async () => 'hi')} />,
    )

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: MIC }), keyPress)
    })
    unmount()
    await act(async () => {
      grant({ getTracks: () => [track] })
    })

    expect(track.stop).toHaveBeenCalled()
    expect(FakeRecorder.made).toEqual([])
  })
})
