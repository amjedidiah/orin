import { X } from 'lucide-react'
import { type RefObject, useEffect, useRef } from 'react'
import { CVSection } from './CVSection'
import { OpeningsSection } from './OpeningsSection'

type Props = {
  onClose: () => void
  /** The session ended while the panel was open. */
  onLocked: () => void
  /** Where focus goes back to once the panel closes: the button that opened it. */
  returnFocus?: RefObject<HTMLElement | null>
}

/** The job search: the master CV it works from, and the openings and drafts it found. */
export function ApplicationsPanel({ onClose, onLocked, returnFocus }: Props) {
  const dialogRef = useRef<HTMLDialogElement>(null)
  const headingRef = useRef<HTMLHeadingElement>(null)

  // A native modal keeps focus inside and the board inert; focus returns to the opener.
  useEffect(() => {
    const dialog = dialogRef.current
    const opener = returnFocus?.current
    dialog?.showModal()
    headingRef.current?.focus()
    return () => {
      if (dialog?.open) dialog.close()
      opener?.focus()
    }
  }, [returnFocus])

  return (
    <dialog
      ref={dialogRef}
      className="memory-panel"
      aria-labelledby="applications-title"
      onCancel={(event) => {
        // Escape: let the board unmount the panel rather than closing the dialog by itself.
        event.preventDefault()
        onClose()
      }}
    >
      <header className="memory-header">
        <h2 id="applications-title" ref={headingRef} tabIndex={-1}>
          Applications
        </h2>
        <button
          type="button"
          className="icon-button"
          aria-label="Close applications"
          onClick={onClose}
        >
          <X aria-hidden="true" size={18} />
        </button>
      </header>
      <p className="memory-note">
        Orin works from the CV you accept here, scores the openings on your job boards and drafts
        applications for the best. It drafts; you review and send everything yourself.
      </p>
      <CVSection onLocked={onLocked} />
      <OpeningsSection onLocked={onLocked} />
    </dialog>
  )
}
