/**
 * THE PANEL'S NOTE HAS A FIELD. trust_panel_note (the one hand-written line the
 * public trust page shows above its numbers) was set through PATCH
 * /api/admin/config alone; the Trust tab now edits it where the panel is.
 *
 * The write is the config PATCH, which takes manage_system, so the field shows
 * to the Owner and to an account holding that permission; an account that opens
 * the tab on view_analytics alone sees the note as text, with no box whose save
 * would answer 403. Every test named "fix" fails on the code before this change;
 * the controls pass on both.
 */
import { render, screen, cleanup, fireEvent, waitFor } from '@testing-library/react'
import { describe, it, expect, vi, afterEach } from 'vitest'
import { TrustTab } from '../admin/TrustTab'

const NOTE = 'Search stack changed 2026-12-12; numbers before it are dated.'

function panel(note: string | null, available = true) {
  if (!available) return { available: false, reason: 'no complete measured runs yet', note }
  return {
    available: true,
    honesty: null,
    correctness: { low: 66.7, high: 66.7, runs: 1, passed: 2, scored: 3 },
    holdout: null,
    gap: null,
    faithfulness: null,
    freshness: null,
    retrieval: null,
    measured_at: '2025-01-02',
    judged_measured_at: '2025-01-02',
    corpus_fingerprint_short: 'abcdef12',
    judged_fingerprint_short: 'abcdef12',
    cross_family_judging: true,
    note,
  }
}

type Call = { url: string; method: string; body: unknown }

// GET /api/admin/trust answers the panel; PATCH /api/admin/config answers
// `patchStatus`. Every call is recorded.
function install(note: string | null, opts: { available?: boolean; patchStatus?: number } = {}) {
  const calls: Call[] = []
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    const method = init?.method || 'GET'
    calls.push({ url, method, body: init?.body ? JSON.parse(String(init.body)) : undefined })
    if (method === 'PATCH') {
      return new Response('{}', { status: opts.patchStatus ?? 200, headers: { 'Content-Type': 'application/json' } })
    }
    return new Response(JSON.stringify(panel(note, opts.available ?? true)),
      { status: 200, headers: { 'Content-Type': 'application/json' } })
  }))
  return calls
}

const OWNER = { role: 'owner' }
const SYSTEM_ADMIN = { role: 'admin', permissions: ['view_analytics', 'manage_system'] }
const VIEWER = { role: 'admin', permissions: ['view_analytics'] }

const field = () => screen.findByRole('textbox', { name: 'Note on the public page' })

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

describe('the trust panel note field', () => {
  it('fix: the Owner gets the field, holding the note the page shows', async () => {
    install(NOTE)
    render(<TrustTab api="" headers={() => ({})} currentUser={OWNER} />)
    expect(((await field()) as HTMLTextAreaElement).value).toBe(NOTE)
  })

  it('fix: an account holding manage_system gets the field', async () => {
    install(NOTE)
    render(<TrustTab api="" headers={() => ({})} currentUser={SYSTEM_ADMIN} />)
    expect(((await field()) as HTMLTextAreaElement).value).toBe(NOTE)
  })

  it('fix: a view_analytics-only account sees the note as text, with no box', async () => {
    install(NOTE)
    render(<TrustTab api="" headers={() => ({})} currentUser={VIEWER} />)
    expect(await screen.findByText(NOTE)).toBeTruthy()
    expect(screen.queryByRole('textbox')).toBeNull()
  })

  it('control: a view_analytics-only account with no note set sees no box', async () => {
    install(null)
    render(<TrustTab api="" headers={() => ({})} currentUser={VIEWER} />)
    await screen.findByText('Answer correctness')
    expect(screen.queryByRole('textbox')).toBeNull()
  })

  it('fix: Save sends the trimmed note to the config PATCH and reloads the panel', async () => {
    const calls = install(null)
    render(<TrustTab api="" headers={() => ({})} currentUser={OWNER} />)
    fireEvent.change(await field(), { target: { value: `  ${NOTE}  ` } })
    fireEvent.click(screen.getByRole('button', { name: 'Save Note' }))
    await screen.findByText('Saved')
    const patch = calls.find(c => c.method === 'PATCH')
    expect(patch?.url).toBe('/api/admin/config')
    expect(patch?.body).toEqual({ trust_panel_note: NOTE })
    await waitFor(() => expect(calls.filter(c => c.url === '/api/admin/trust').length).toBe(2))
  })

  it('fix: emptying the field and saving clears the note', async () => {
    const calls = install(NOTE)
    render(<TrustTab api="" headers={() => ({})} currentUser={OWNER} />)
    fireEvent.change(await field(), { target: { value: '' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save Note' }))
    await screen.findByText('Saved')
    expect(calls.find(c => c.method === 'PATCH')?.body).toEqual({ trust_panel_note: '' })
  })

  it('fix: a refused save says NOT saved and never Saved', async () => {
    install(null, { patchStatus: 403 })
    render(<TrustTab api="" headers={() => ({})} currentUser={OWNER} />)
    fireEvent.change(await field(), { target: { value: NOTE } })
    fireEvent.click(screen.getByRole('button', { name: 'Save Note' }))
    expect(await screen.findByText('NOT saved - server returned 403.')).toBeTruthy()
    expect(screen.queryByText('Saved')).toBeNull()
  })

  it('fix: the box holds no more than the server cap, 280 characters', async () => {
    install(null)
    render(<TrustTab api="" headers={() => ({})} currentUser={OWNER} />)
    expect((await field()).getAttribute('maxlength')).toBe('280')
  })

  it('fix: Save is off until the note differs from what the page shows', async () => {
    install(NOTE)
    render(<TrustTab api="" headers={() => ({})} currentUser={OWNER} />)
    const box = await field()
    const save = screen.getByRole('button', { name: 'Save Note' }) as HTMLButtonElement
    expect(save.disabled).toBe(true)
    fireEvent.change(box, { target: { value: `${NOTE}  ` } })
    expect(save.disabled).toBe(true)
    fireEvent.change(box, { target: { value: 'A different note.' } })
    expect(save.disabled).toBe(false)
  })

  it('fix: the field is there before any run exists', async () => {
    install(null, { available: false })
    render(<TrustTab api="" headers={() => ({})} currentUser={OWNER} />)
    expect(await field()).toBeTruthy()
  })
})
