/**
 * The Apply Browser (FR-321..FR-325, FR-263, FR-284, NFR-206, NFR-502, RK-05).
 *
 * Master-detail, because the two questions asked here are different questions.
 * "Which of my five hundred selected jobs still needs something?" is a list,
 * and it has to page and stay fast. "Is this one right, and what exactly would
 * go out?" is five documents, and it needs the whole width.
 *
 * The screen is arranged around one fact that the product owner was explicit
 * about: the pipeline runs all the way to a finished email with the tailored
 * CV attached, and stops there. Three things follow from that, and they are
 * the three decisions worth knowing about in this file.
 *
 * 1. The guard is read from the server before either send control is pressed,
 *    and rendered as a calm banner rather than a warning. It is not this
 *    screen's opinion: `/api/apply/send-status` reports the state of a guard
 *    that lives in the mail layer and refuses at the transport, so no route
 *    through this interface — or around it — can send while it is on.
 *
 * 2. Neither send button is ever disabled. A disabled button teaches nothing;
 *    one that runs the whole path and comes back with "assembled, not sent,
 *    here is who it was addressed to and here is the file on disk" teaches
 *    exactly where you are and what would still be in the way.
 *
 * 3. Approval and dispatch stay two separate acts (FR-324), and the bulk path
 *    goes through a table of exactly who receives what before it will run.
 *
 * The review pane and the confirmation modals are the canonical components in
 * `components/package/`, shared with the Applications screen; this route keeps
 * its own server-faceted, paginated list.
 */

import { useEffect, useMemo, useState } from 'react'
import { Link } from 'react-router-dom'

import { api } from '../api/client'
import { FirstRun, HelpTip, ScreenIntro } from '../components/Help'
import Icon from '../components/Icon'
import WorkflowMap from '../components/WorkflowMap'
import { ErrorBox, JobProgress, Loading, useFetch } from '../components/ui'

import InternshipTerms from './apply/InternshipTerms'
import JobList from './apply/JobList'
import PackageDetail from '../components/package/PackageDetail'
import { BulkApprovalModal, SendAllModal } from '../components/package/Modals'
import { SendGuardBanner, SendNowProvider } from '../components/package/Send'
import applyApi from './apply/api'
import { documentName, isSendable, needsGenerating, photoBlocked } from '../components/package/shared'

const PAGE_SIZE = 50
/** The backend budgets 45 seconds per package when it estimates a batch. */
const SECONDS_PER_PACKAGE = 45
const POLL_MS = 5000

export default function ApplyBrowserPage() {
  const [query, setQuery] = useState('')
  const [search, setSearch] = useState('')
  // The server's own filter keys, ANDed. Held as an array because that is
  // exactly what the endpoint takes, so nothing has to be translated.
  const [filters, setFilters] = useState([])
  const [offset, setOffset] = useState(0)
  const [selectedId, setSelectedId] = useState(null)
  // Chosen rows are held whole, keyed by id, rather than as a list of ids: the
  // confirmation modal has to name the recipient and the subject of every one
  // of them, and a row chosen on page one is no longer in `rows` by page three.
  const [chosenRows, setChosenRows] = useState({})
  const [busy, setBusy] = useState(null)
  const [actionError, setActionError] = useState(null)
  const [sendResult, setSendResult] = useState(null)
  const [sendError, setSendError] = useState(null)
  const [plan, setPlan] = useState(null)
  const [batch, setBatch] = useState(null)
  const [batchError, setBatchError] = useState(null)
  const [approving, setApproving] = useState(null)
  const [gen, setGen] = useState(null)

  // Typing in a 1,600-row corpus should not issue a request per keystroke.
  useEffect(() => {
    const timer = setTimeout(() => {
      setSearch(query)
      setOffset(0)
    }, 300)
    return () => clearTimeout(timer)
  }, [query])

  const guard = useFetch(() => applyApi.sendStatus(), [])
  const internship = useFetch(() => applyApi.internship(), [])

  const filterKey = filters.join(',')
  const list = useFetch(
    () =>
      applyApi.browse({
        q: search || undefined,
        filters,
        limit: PAGE_SIZE,
        offset,
      }),
    [search, filterKey, offset],
  )

  // Reference data the screen needs but must never block on.
  const statics = useFetch(async () => {
    const [templates, profile] = await Promise.all([
      applyApi.templates().catch(() => null),
      applyApi.profile().catch(() => null),
    ])
    return { templates, profile }
  }, [])

  // Orientation, not data the screen depends on: never block on it.
  const journey = useFetch(() => api.get('/overview/journey').catch(() => null), [])

  const rows = list.data?.rows || []
  const total = list.data?.total ?? 0
  const facets = list.data?.facets || {}

  // Landing on the screen should show something rather than an invitation to
  // click. The first row of the page is as good a default as any.
  useEffect(() => {
    if (!selectedId && rows.length > 0) setSelectedId(rows[0].opportunity_id)
  }, [rows, selectedId])

  const row = rows.find((r) => r.opportunity_id === selectedId) || null

  // Being written, or waiting its turn in the batch started here.
  const rowWriting =
    row?.state === 'generating' ||
    Boolean(gen?.ids.includes(selectedId) && !gen.finished.includes(selectedId))

  // Read again when the writing ends, which is when there is something to show.
  const detail = useFetch(async () => {
    if (!selectedId) return null
    try {
      return await applyApi.detail(selectedId)
    } catch (error) {
      // 404 is the honest answer for "nothing generated yet", and the detail
      // pane has its own empty state for it.
      if (error.status === 404) return null
      throw error
    }
  }, [selectedId, rowWriting])

  const pkg = detail.data?.package || null

  /* --- Generation, watched by its output (NFR-502) ------------------------ */

  // The rows say what is being written, including by a batch started before
  // this screen was opened; the job says when the one started here is over.
  // The open package counts too: a filter may have dropped its row.
  const writing = rows.some((r) => r.state === 'generating') || Boolean(pkg?.generating)

  useEffect(() => {
    if (!gen && !writing) return undefined
    const timer = setInterval(async () => {
      if (gen) {
        try {
          const job = await applyApi.generationJob(gen.jobId)
          if (job.running) {
            const finished = (job.packages || []).map((p) => p.opportunity_id)
            // The job lists its last 50 packages only, so earlier ones are kept here.
            setGen((g) =>
              g?.jobId === gen.jobId
                ? { ...g, done: job.done, finished: [...new Set([...g.finished, ...finished])] }
                : g,
            )
          } else {
            setGen((g) => (g?.jobId === gen.jobId ? null : g))
            if (job.errors > 0)
              setActionError(
                new Error(`${job.errors} of ${job.total} could not be written. ${job.last_error || ''}`),
              )
          }
        } catch (error) {
          // The batch goes on without this screen; stop watching and say why.
          setGen(null)
          setActionError(error)
        }
      }
      list.reload()
      if (pkg?.generating) detail.reload()
    }, POLL_MS)
    return () => clearInterval(timer)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [gen?.jobId, writing, pkg?.generating])

  /* --- Photograph state (FR-106) ------------------------------------------ */

  const photo = useMemo(() => {
    const profile = statics.data?.profile
    if (!profile) return { known: false, included: false, reason: '' }
    if (photoBlocked(profile.do_not_disclose))
      return {
        known: true,
        included: false,
        reason:
          'You marked the photograph “do not disclose”, so it is left out of every generated document.',
      }
    if (!profile.photo_path)
      return {
        known: true,
        included: false,
        reason: 'Your profile has no photograph. Upload a CV that contains one to add it.',
      }
    return {
      known: true,
      included: true,
      reason: 'Taken from your profile. Both templates place it beside the name block.',
    }
  }, [statics.data?.profile])

  /* --- Actions ------------------------------------------------------------ */

  async function run(key, fn) {
    setBusy(key)
    setActionError(null)
    try {
      await fn()
    } catch (error) {
      setActionError(error)
    } finally {
      setBusy(null)
    }
  }

  function startGeneration(ids) {
    return run('gen', async () => {
      const res = await applyApi.generate({ opportunity_ids: ids, selected_only: false })
      setGen({ jobId: res.job_id, ids, expected: res.count ?? ids.length, done: 0, finished: [] })
    })
  }

  function reloadBoth() {
    list.reload()
    detail.reload()
    guard.reload()
  }

  // FR-325: the same send path, with or without the recipient's send window.
  async function sendOne(ignoreWindow = false) {
    setSendResult(null)
    setSendError(null)
    try {
      setSendResult(
        await applyApi.sendOne(selectedId, ignoreWindow ? { ignore_window: true } : {}),
      )
    } catch (error) {
      // A refusal is the answer, not a failure of the screen.
      setSendError(error)
    }
    reloadBoth()
  }

  const detailActions = pkg
    ? {
        onSave: (draft) =>
          run('save', async () => {
            await applyApi.editEmail(selectedId, { subject: draft.subject, body: draft.body })
            reloadBoth()
          }),
        onRegenerate: (payload) =>
          run('regen', async () => {
            await applyApi.regenerate(selectedId, {
              instruction: payload.instructions,
              parts: payload.parts,
              language: payload.language,
            })
            reloadBoth()
          }),
        onTemplate: (template) =>
          run('tpl', async () => {
            await applyApi.retemplate(pkg.id, template)
            reloadBoth()
          }),
        onRecheck: () =>
          run('check', async () => {
            await applyApi.recheck(pkg.id)
            reloadBoth()
          }),
        onRefreshBriefing: () =>
          run('brief', async () => {
            await api.post(`/applications/${pkg.id}/briefing/refresh`)
            reloadBoth()
          }),
        onDelete: () =>
          run('delete', async () => {
            await api.del(`/applications/${pkg.id}`)
            setSelectedId(null)
            reloadBoth()
          }),
        onApprove: () => setApproving([pkg.id]),
        onSend: () => run('send', () => sendOne(false)),
        onDismissSend: () => {
          setSendResult(null)
          setSendError(null)
        },
        onDownload: (kind, extension) =>
          applyApi.download(selectedId, kind, documentName(pkg, kind, extension)),
        previewUrl: (kind) => applyApi.documentUrl(selectedId, kind),
        onReload: reloadBoth,
      }
    : {}

  /* --- Bulk (FR-324) ------------------------------------------------------ */

  const checked = Object.keys(chosenRows)
  const chosen = Object.values(chosenRows)
  const chosenSendable = chosen.filter(isSendable)

  function toggleChosen(row) {
    setChosenRows((current) => {
      const next = { ...current }
      if (next[row.opportunity_id]) delete next[row.opportunity_id]
      else next[row.opportunity_id] = row
      return next
    })
  }

  function openPlan() {
    setBatch(null)
    setBatchError(null)
    setPlan({
      rows: chosenSendable,
      excluded: chosen.filter((r) => !isSendable(r)),
    })
  }

  async function confirmPlan() {
    setBusy('sendall')
    setBatchError(null)
    try {
      const result = await applyApi.sendAll({
        package_ids: plan.rows.map((r) => r.package_id),
        limit: Math.max(1, plan.rows.length),
        // FR-325: the bulk override would be a checkbox in SendAllModal; that
        // component is outside this change, so the window is honoured explicitly.
        ignore_window: false,
      })
      setBatch(result)
      setChosenRows({})
      reloadBoth()
    } catch (error) {
      setBatchError(error)
    } finally {
      setBusy(null)
    }
  }

  /* --- Render -------------------------------------------------------------- */

  const untouched = !list.loading && total === 0 && !search && filters.length === 0

  return (
    <div className="content-wide">
      <WorkflowMap journey={journey.data?.journey || {}} compact current="dispatch" />

      <ScreenIntro pathname="/apply" />

      <SendGuardBanner
        status={guard.data}
        loading={guard.loading}
        error={guard.error}
        onRetry={guard.reload}
      />

      {actionError && <ErrorBox error={actionError} onRetry={() => setActionError(null)} />}
      {list.error && <ErrorBox error={list.error} onRetry={list.reload} />}

      {gen && (
        <div style={{ marginBottom: 14 }}>
          <JobProgress
            job={{
              kind: 'Generating application packages',
              status: 'running',
              progress_done: gen.done,
              progress_total: gen.expected,
              estimated_seconds: Math.max(
                0,
                (gen.expected - gen.done) * SECONDS_PER_PACKAGE,
              ),
            }}
          />
          <p className="small muted" style={{ margin: '6px 0 0' }}>
            Each package is four documents, so this takes a while. It continues on the server if
            you leave the screen; rows fill in as they finish.
          </p>
        </div>
      )}

      {untouched ? (
        <FirstRun
          pathname="/apply"
          title="Nothing is selected to apply for yet"
          action={
            <Link className="btn btn-primary" to="/opportunities">
              Go to the ranked opportunities
            </Link>
          }
        >
          This screen works on the jobs you selected in the ranked list. Select a few there and
          they appear here, ready to have their four documents generated.
        </FirstRun>
      ) : (
        <>
          <InternshipTerms
            saved={internship.data}
            loading={internship.loading}
            onSave={async (terms) => {
              internship.setData(await applyApi.saveInternship(terms))
            }}
          />

          <div className="row row-wrap" style={{ marginBottom: 12, gap: 8 }}>
            <button
              className="btn"
              disabled={busy === 'gen' || Boolean(gen) || !rows.some(needsGenerating)}
              onClick={() =>
                startGeneration(rows.filter(needsGenerating).map((r) => r.opportunity_id))
              }
              title="Write the documents for every job on this page that lacks some of the four"
            >
              <Icon name="sparkle" /> Generate what is missing on this page
            </button>

            <button
              className="btn"
              disabled={busy === 'contacts'}
              onClick={() =>
                run('contacts', async () => {
                  await applyApi.discoverContacts({
                    opportunity_ids: rows
                      .filter((r) => !r.contact_email)
                      .map((r) => r.opportunity_id),
                    selected_only: false,
                  })
                })
              }
              title="Find who to write to at the companies on this page"
            >
              <Icon name="search" /> Find contacts for this page
            </button>

            <div className="spacer" />

            <button
              className="btn btn-phase"
              disabled={chosen.length === 0}
              onClick={openPlan}
              title={
                chosen.length === 0
                  ? 'Choose jobs on the left first'
                  : 'Show exactly who would receive what'
              }
            >
              <Icon name="send" /> Send all with attachment
              {chosen.length > 0 ? ` (${chosen.length})` : ''}
            </button>
            <HelpTip term="bulk_approval_summary" />
          </div>

          <div className="apl-layout">
            {list.loading && rows.length === 0 ? (
              <div className="card apl-side">
                <Loading rows={8} />
              </div>
            ) : (
              <JobList
                rows={rows}
                total={total}
                facets={facets}
                loading={list.loading}
                query={query}
                onQuery={setQuery}
                filters={filters}
                onFilters={(next) => {
                  setFilters(next)
                  setOffset(0)
                }}
                selectedId={selectedId}
                onSelect={(id) => {
                  setSelectedId(id)
                  setSendResult(null)
                  setSendError(null)
                }}
                checked={checked}
                onToggle={toggleChosen}
                onCheckAll={(sendable) =>
                  setChosenRows((current) => ({
                    ...current,
                    ...Object.fromEntries(sendable.map((r) => [r.opportunity_id, r])),
                  }))
                }
                onClearChecked={() => setChosenRows({})}
                limit={PAGE_SIZE}
                offset={offset}
                onPage={setOffset}
              />
            )}

            <SendNowProvider onSendNow={() => sendOne(true)}>
              <PackageDetail
                pkg={pkg}
                row={row}
                loading={detail.loading}
                error={detail.error}
                templates={statics.data?.templates}
                photo={photo}
                busy={busy}
                generating={rowWriting}
                advisories={detail.data?.advisories}
                sendResult={sendResult}
                sendError={sendError}
                onGenerate={() => startGeneration([selectedId])}
                onReload={() => {
                  detail.reload()
                  list.reload()
                }}
                {...detailActions}
              />
            </SendNowProvider>
          </div>
        </>
      )}

      {approving && (
        <BulkApprovalModal
          packageIds={approving}
          onClose={() => {
            setApproving(null)
            reloadBoth()
          }}
          onApproved={() => {
            setApproving(null)
            reloadBoth()
          }}
        />
      )}

      {plan && (
        <SendAllModal
          rows={plan.rows}
          excluded={plan.excluded}
          guard={guard.data}
          busy={busy === 'sendall'}
          result={batch}
          error={batchError}
          onClose={() => {
            setPlan(null)
            setBatch(null)
            setBatchError(null)
          }}
          onConfirm={confirmPlan}
        />
      )}
    </div>
  )
}
