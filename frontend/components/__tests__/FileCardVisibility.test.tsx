import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import FileCard from '../FileCard'

const apiMock = vi.hoisted(() => ({
  grantEmbed: vi.fn(),
  setFileVisibility: vi.fn(),
  createShareLink: vi.fn(),
  renameFile: vi.fn(),
}))

vi.mock('@/lib/api', () => ({ default: apiMock }))

const FILE = {
  id: 'file-1',
  filename: 'first-upload.mp4',
  minio_url: 'https://storage.example/o/abc/file-1/first-upload.mp4',
  torrent_magnet: 'magnet:?xt=urn:btih:deadbeef',
  file_size_mb: 12,
  created_at: '2026-11-01T00:00:00Z',
  views: 0,
  p2p_offload_percent: 0,
  bandwidth_saved_gb: 0,
  active_peers: 0,
  visibility: 'private' as const,
}

/**
 * R-01/C2: the uploader must be told, in words, who can see a file — and
 * creating an embed code must be the thing that makes it viewable.
 *
 * The upload -> embed -> playback journey is exercised end to end in
 * backend/tests/test_visibility.py (a private file's public door is a 404, and
 * the embed grant is what lifts it); this file pins the surface the uploader
 * actually sees, including that it never claims more privacy than the bytes get.
 */
describe('FileCard visibility and embed sharing', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.stubEnv('NEXT_PUBLIC_APP_URL', 'https://cdn.example.com')
  })

  it('shows a new upload as private, in plain words', () => {
    render(<FileCard file={FILE} onDelete={vi.fn()} />)
    expect(screen.getByText('Only you can view')).toBeTruthy()
    expect(screen.queryByText(/unlisted/i)).toBeNull()
  })

  it('treats a file with no visibility field as private', () => {
    const { visibility: _drop, ...legacy } = FILE
    render(<FileCard file={legacy} onDelete={vi.fn()} />)
    expect(screen.getByText('Only you can view')).toBeTruthy()
  })

  it('creating an embed code makes the file unlisted and says who can view it', async () => {
    apiMock.grantEmbed.mockResolvedValue({
      visibility: 'unlisted',
      label: 'Anyone with the link can view',
    })
    const user = userEvent.setup()
    render(<FileCard file={FILE} onDelete={vi.fn()} />)

    await user.click(screen.getByRole('button', { name: 'Embed' }))

    await waitFor(() => expect(apiMock.grantEmbed).toHaveBeenCalledWith('file-1'))
    // Two places carry the new state: the row's badge and the dialog line.
    const stated = await screen.findAllByText('Anyone with the link can view')
    expect(stated.length).toBeGreaterThanOrEqual(1)
    // The embed snippet is only offered alongside the new state.
    expect(screen.getByText((_, el) => el?.tagName === 'CODE')?.textContent).toContain(
      'data-torrent-cdn="file-1"'
    )
  })

  it('never claims the bytes are private', async () => {
    apiMock.grantEmbed.mockResolvedValue({ visibility: 'unlisted' })
    const user = userEvent.setup()
    render(<FileCard file={FILE} onDelete={vi.fn()} />)

    await user.click(screen.getByRole('button', { name: 'Embed' }))

    expect(
      await screen.findByText(/does not make the bytes private/i)
    ).toBeTruthy()
    expect(screen.queryByText(/secure|confidential/i)).toBeNull()
  })

  it('does not re-grant when the file is already shared', async () => {
    const user = userEvent.setup()
    render(
      <FileCard
        file={{ ...FILE, visibility: 'public' }}
        onDelete={vi.fn()}
      />
    )
    expect(screen.getByText('Public — anyone can find and view')).toBeTruthy()
    await user.click(screen.getByRole('button', { name: 'Embed' }))
    expect(apiMock.grantEmbed).not.toHaveBeenCalled()
  })

  it('admits failure instead of showing a code that will not play', async () => {
    apiMock.grantEmbed.mockRejectedValue(new Error('500'))
    const user = userEvent.setup()
    render(<FileCard file={FILE} onDelete={vi.fn()} />)

    await user.click(screen.getByRole('button', { name: 'Embed' }))

    expect(
      await screen.findByText(/will not play for other people yet/i)
    ).toBeTruthy()
  })
})
