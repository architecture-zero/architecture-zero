/**
 * THE OPERATOR'S NOTE (2026-12-12). The panel's one hand-written line - first
 * used for an instance's dated note that its search stack changed - shows under
 * the intro when the payload carries one, as plain text, and not at all when
 * it does not. The first case fails on the page before this change (it drew no
 * note); the second is the control (true before and after).
 */
import { render, screen, cleanup } from '@testing-library/react'
import { describe, it, expect, vi, afterEach } from 'vitest'
import TrustPanel from '../TrustPanel'

const NOTE = 'Dec 12, 2026: this instance moved to a new search stack (Postgres with pgvector and a new embedder). Measured against the Oct 23 run, answer quality did not change.'

const PANEL = {
  available: true,
  honesty: { pct: 100, n: 4, measured_at: '2026-12-12' },
  correctness: { low: 73.5, high: 75.5, runs: 2, passed: 37, scored: 49 },
  measured_at: '2026-12-12',
  corpus_fingerprint_short: 'abcdef12',
  cross_family_judging: true,
}

function install(body: object) {
  vi.stubGlobal('fetch', vi.fn(async () =>
    new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } })))
}

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

describe('the public panel shows the operator\'s note', () => {
  it('draws the note when the payload carries one', async () => {
    install({ ...PANEL, note: NOTE })
    render(<TrustPanel />)
    const el = await screen.findByTestId('trust-note')
    expect(el).toHaveTextContent(NOTE)
  })

  it('control: no note, no line', async () => {
    install({ ...PANEL, note: null })
    render(<TrustPanel />)
    await screen.findByText('Honesty under pressure')
    expect(screen.queryByTestId('trust-note')).toBeNull()
  })

  it('a note is text, never markup', async () => {
    install({ ...PANEL, note: '<b>bold</b>' })
    render(<TrustPanel />)
    const el = await screen.findByTestId('trust-note')
    expect(el.textContent).toBe('<b>bold</b>')
    expect(el.querySelector('b')).toBeNull()
  })
})
