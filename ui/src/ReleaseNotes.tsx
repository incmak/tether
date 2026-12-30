import { useId, useMemo, useState } from 'react'
import { ExternalLink, PackageCheck, RotateCw, X, ZoomIn } from 'lucide-react'
import { useModal } from './hooks'
import { ImageViewer, type Media } from './ImageViewer'
import { Bone } from './Skeleton'
import {
  formatReleaseDate,
  parseInlineRuns,
  safeReleaseUrl,
  updatesByDate,
  type ReleaseEntry,
  type ReleaseShot,
  type UpdateItem,
} from './releaseNotes'
import './ReleaseNotes.css'

function InlineText({ text }: { text: string }) {
  const runs = useMemo(() => parseInlineRuns(text), [text])
  return <>{runs.map((run, index) => {
    if (run.kind === 'strong') return <strong key={index}>{run.text}</strong>
    if (run.kind === 'code') return <code key={index}>{run.text}</code>
    return <span key={index}>{run.text}</span>
  })}</>
}

function ShotPreview({ shot, onOpen }: { shot: ReleaseShot; onOpen: () => void }) {
  const [failed, setFailed] = useState(false)
  if (failed) {
    return <div className="rn-shot-fallback" role="note">
      <span>{shot.caption || shot.alt}</span>
    </div>
  }
  return <figure className="rn-shot">
    <button type="button" className="rn-shot-btn" onClick={onOpen} aria-label={`Inspect screenshot: ${shot.alt}`}>
      <span className="rn-shot-frame">
        <img src={shot.src} alt={shot.alt} loading="lazy" decoding="async" referrerPolicy="no-referrer"
          onError={() => setFailed(true)} />
        <span className="rn-shot-zoom" aria-hidden="true"><ZoomIn size={14} /><span>Zoom</span></span>
      </span>
    </button>
    {shot.caption && <figcaption>{shot.caption}</figcaption>}
  </figure>
}

export interface UpdateReadyBannerProps {
  release: ReleaseEntry | null
  /** The changes that are new to this page. null: not known. */
  updates: UpdateItem[] | null
  versionLabel?: string
  onDetails: () => void
  onReload: () => void
  onDismiss: () => void
}

/** Floating top bar shown when a newer UI build is ready on the server. */
export function UpdateReadyBanner({ release, updates, versionLabel, onDetails, onReload, onDismiss }: UpdateReadyBannerProps) {
  const version = versionLabel || release?.version
  const subtitle = release?.title || (updates?.length
    ? (updates.length > 1 ? `${updates.length} changes. ` : '') + updates[0].text
    : 'Reload to apply the latest changes.')
  return <div className="update-banner" role="status" aria-live="polite">
    <div className="update-banner-main">
      <span className="update-banner-icon" aria-hidden="true"><PackageCheck size={15} /></span>
      <span className="update-banner-copy">
        <strong className="update-banner-title">
          {version ? `Tether ${version} is ready` : 'A new version of Tether is ready'}
        </strong>
        <span className="update-banner-sub"><InlineText text={subtitle} /></span>
      </span>
      <button type="button" className="icon-button sm update-banner-dismiss update-banner-dismiss-mobile"
        aria-label="Dismiss update notice" onClick={onDismiss}>
        <X size={15} aria-hidden="true" />
      </button>
    </div>
    <div className="update-banner-actions">
      <button type="button" className="secondary sm update-banner-details" aria-haspopup="dialog" onClick={onDetails}>
        Details
      </button>
      <button type="button" className="primary sm update-banner-reload" onClick={onReload}>
        <RotateCw size={14} aria-hidden="true" />
        <span>Reload</span>
      </button>
      <button type="button" className="icon-button sm update-banner-dismiss update-banner-dismiss-desktop"
        aria-label="Dismiss update notice" onClick={onDismiss}>
        <X size={15} aria-hidden="true" />
      </button>
    </div>
  </div>
}

export interface ReleaseNotesDialogProps {
  open: boolean
  release: ReleaseEntry | null
  /** Small updates, shown above the release. */
  updates?: { title: string; items: UpdateItem[] }
  /** Replaces the text for a release without notes. */
  emptyText?: string
  loading?: boolean
  actionLabel?: string
  onAction?: () => void
  onClose: () => void
}

/** Rich release notes popover/dialog with UI screenshots and click-to-zoom lightbox. */
export function ReleaseNotesDialog({
  open,
  release,
  updates,
  emptyText,
  loading = false,
  actionLabel,
  onAction,
  onClose,
}: ReleaseNotesDialogProps) {
  const modal = useModal(open, onClose)
  const titleId = useId()
  const [viewer, setViewer] = useState<Media | null>(null)

  const mediaItems = useMemo<Media[]>(() => {
    if (!release?.highlights?.length) return []
    const items: Media[] = []
    for (const highlight of release.highlights) {
      for (const shot of highlight.screenshots ?? []) {
        items.push({ name: shot.caption || shot.alt, url: shot.src, kind: 'image' })
      }
    }
    return items
  }, [release])

  const externalUrl = safeReleaseUrl(release?.url)
  const formattedDate = formatReleaseDate(release?.date)
  const days = updatesByDate(updates?.items ?? [])
  const showRelease = !!release || !days.length
  const hasContent = Boolean(days.length || release?.summary || release?.highlights?.length || release?.sections?.length)

  return <>
    <dialog {...modal} className="release-notes-dialog" aria-labelledby={titleId}>
      <header className="rn-bar">
        <div className="rn-meta">
          <span className="rn-eyebrow">What’s new</span>
          {release?.version && <span className="rn-version">{release.version}</span>}
          {formattedDate && <span className="rn-date">{formattedDate}</span>}
        </div>
        <button type="button" className="icon-button sm" aria-label="Close release details" autoFocus onClick={onClose}>
          <X size={18} aria-hidden="true" />
        </button>
      </header>

      <div className="rn-body">
        {!!days.length && <div className="rn-updates">
          <h2 id={showRelease ? undefined : titleId} className="rn-title">{updates?.title}</h2>
          <div className="rn-sections">
            {days.map(day => <section key={day.date} className="rn-section">
              <h3>{formatReleaseDate(day.date)}</h3>
              <ul>{day.items.map((item, index) => <li key={index}><InlineText text={item} /></li>)}</ul>
            </section>)}
          </div>
        </div>}

        {showRelease && <div className="rn-intro">
          <h2 id={titleId} className="rn-title">
            {release?.title || (release?.version ? `Tether ${release.version}` : updates?.title ?? 'Release details')}
          </h2>
          {release?.summary && <p className="rn-summary"><InlineText text={release.summary} /></p>}
        </div>}

        {loading && !release && <div className="rn-loading" role="status" aria-label="Loading release details">
          <Bone w="40%" h="14px" />
          <Bone w="100%" h="140px" />
          <Bone w="85%" h="14px" />
          <Bone w="72%" h="14px" />
        </div>}

        {!loading && !hasContent && <div className="rn-empty">
          <p>{emptyText ?? 'Detailed release notes are not bundled for this version yet.'}</p>
          {externalUrl && <p>You can inspect the full history on GitHub.</p>}
        </div>}

        {!!release?.highlights?.length && <div className="rn-highlights">
          {release.highlights.map(highlight => (
            <article key={highlight.id} className="rn-card">
              <div className="rn-card-head">
                {highlight.category && <span className="rn-tag">{highlight.category}</span>}
                <h3>{highlight.title}</h3>
              </div>
              {highlight.description && <p className="rn-card-desc"><InlineText text={highlight.description} /></p>}
              {!!highlight.screenshots?.length && <div className={`rn-shots${highlight.screenshots.length > 1 ? ' multi' : ''}`}>
                {highlight.screenshots.map(shot => (
                  <ShotPreview
                    key={shot.src}
                    shot={shot}
                    onOpen={() => setViewer({ name: shot.caption || shot.alt, url: shot.src, kind: 'image' })}
                  />
                ))}
              </div>}
            </article>
          ))}
        </div>}

        {!!release?.sections?.length && <div className="rn-sections">
          {release.sections.map(section => (
            <section key={section.title} className="rn-section">
              <h4>{section.title}</h4>
              <ul>
                {section.items.map((item, index) => (
                  <li key={index}><InlineText text={item} /></li>
                ))}
              </ul>
            </section>
          ))}
        </div>}
      </div>

      <footer className="rn-foot">
        {externalUrl ? (
          <a className="rn-external" href={externalUrl} target="_blank" rel="noopener noreferrer">
            <span>Full changelog</span>
            <ExternalLink size={14} aria-hidden="true" />
          </a>
        ) : <span />}
        <div className="rn-foot-actions">
          {onAction && actionLabel ? <>
            <button type="button" className="secondary" onClick={onClose}>Later</button>
            <button type="button" className="primary" onClick={onAction}>
              {actionLabel === 'Reload now' && <RotateCw size={14} aria-hidden="true" />}
              <span>{actionLabel}</span>
            </button>
          </> : (
            <button type="button" className="primary" onClick={onClose}>Done</button>
          )}
        </div>
      </footer>
    </dialog>
    <ImageViewer image={viewer} close={() => setViewer(null)} items={mediaItems} onSelect={setViewer} />
  </>
}
