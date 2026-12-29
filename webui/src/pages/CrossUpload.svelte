<script lang="ts">
  import { apiGet, apiPost } from '../lib/api'
  import FolderPicker from '../lib/FolderPicker.svelte'
  import JobActivity from '../lib/JobActivity.svelte'
  import JobStatus from '../lib/JobStatus.svelte'
  import QuestionPanel from '../lib/QuestionPanel.svelte'
  import { FINISHED, jobStore, type Job } from '../lib/jobs.svelte'

  interface Options {
    trackers: string[]
    conversion_kinds: string[]
    max_releases: number
  }

  interface Uploaded {
    tracker: string
    format: string
    url: string
  }

  interface CrossUploadResult {
    source: string
    target: string
    inputs: string[]
    uploads: Uploaded[]
    // On a done job only.
    seedbox_failed?: boolean
    seedbox_failures?: {seedbox: string, step: string, item: string}[]
  }

  let options = $state<Options>({ trackers: [], conversion_kinds: [], max_releases: 5 })

  let inputs = $state('')
  let source = $state('')
  let target = $state('')
  let path = $state('')
  // Whether the picker has checked the folder and a job may start on it.
  let usable = $state(false)
  let groupId = $state('')
  // None ticked at each visit, as salmon cross-upload makes none without --conversions.
  let conversions = $state<string[]>([])
  let dryRun = $state(false)
  let assumeDefaults = $state(false)
  let showHelp = $state(false)

  let error = $state('')
  // Kept apart from `error`, which opening or closing the form clears: without the trackers nothing can start.
  let loadError = $state('')
  let starting = $state(false)
  let jobId = $state<string | null>(null)
  let showLog = $state(false)
  // Whether the form is open beside a live job.
  let formOpen = $state(false)
  // Whether Show picked a finished job (an unknown outcome) with the form closed: it stays closed while others run.
  let keepClosed = $state(false)
  // The album fields as last submitted: they stay in the form, and are not something newly typed.
  let submitted = ''
  // Whether a job was picked with Show since the last start was sent: the pick stays shown.
  let picked = false

  // The job started or picked here, else the newest cross-upload: back on the page, that is the one shown.
  const job = $derived(
    (jobId ? jobStore.get(jobId) : undefined) ?? jobStore.jobs.find((j) => j.kind === 'cross_upload'),
  )
  const live = $derived(job !== undefined && !FINISHED.includes(job.status))
  // Also for a job that stopped part way: what it uploaded before is up.
  const result = $derived(job ? (job.result as CrossUploadResult | null) : null)
  const given = $derived(inputs.split(/[\s,]+/).filter(Boolean))
  const liveJobs = $derived(jobStore.jobs.filter((j) => j.kind === 'cross_upload' && !FINISHED.includes(j.status)))
  // An unknown outcome stays listed, after the live ones: it may have reached the tracker, and the user has to look.
  const unknown = $derived(jobStore.jobs.filter((j) => j.kind === 'cross_upload' && j.status === 'unknown_outcome'))
  const others = $derived([...liveJobs, ...unknown].filter((j) => j.id !== job?.id))
  // The form opens and closes beside a live job; with none, it is always there.
  const closable = $derived(live || (keepClosed && liveJobs.length > 0))
  const formShown = $derived(!closable || formOpen)

  // Once shown, a job stays: one started elsewhere must not take its place, least of all while its question is being
  // answered. Only a job gone from the list is replaced; one just started here may not be in it yet.
  // Before the page is drawn: a form being typed in stays as it is, focus included, when the first job comes from
  // elsewhere.
  let seenId: string | null = null
  $effect.pre(() => {
    if (!job) return
    if (job.id === jobId) seenId = jobId
    else if (jobId === null || jobId === seenId) {
      if (unsubmitted()) formOpen = true
      jobId = job.id
    }
  })

  // Once nothing runs the form is back, and a job started elsewhere later must not close it again.
  $effect.pre(() => {
    if (keepClosed && !liveJobs.length) keepClosed = false
  })

  $effect(loadOptions)

  function loadOptions() {
    apiGet<Options>('/cross-upload/options')
      .then((answer) => {
        options = answer
        loadError = ''
        if (!source && answer.trackers.length) source = answer.trackers[0]
        if (!target && answer.trackers.length > 1) target = answer.trackers[1]
      })
      .catch((e) => {
        // Not when openForm asked again meanwhile and got them.
        if (!options.trackers.length) loadError = `Could not load the trackers: ${e}`
      })
  }

  function toggleConversion(kind: string) {
    conversions = options.conversion_kinds.filter((k) => (k === kind) !== conversions.includes(k))
  }

  /** Empties what names an album: a group ID left from the one before would send this one into the wrong group. */
  function openForm() {
    inputs = ''
    groupId = ''
    path = ''
    usable = false
    error = ''
    formOpen = true
    if (!options.trackers.length) loadOptions()
  }

  function closeForm() {
    error = ''
    formOpen = false
  }

  /** What names an album in the form, each field kept apart; empty when none is filled in. */
  function albumFields(): string {
    const fields = [inputs.trim(), groupId.trim(), path.trim()]
    return fields.some(Boolean) ? JSON.stringify(fields) : ''
  }

  /** Whether the form names an album not yet submitted. */
  function unsubmitted(): boolean {
    const fields = albumFields()
    return fields !== '' && fields !== submitted
  }

  function show(id: string) {
    // A form on screen with something typed and not yet submitted stays, though the job picked is live.
    if (formShown && unsubmitted()) formOpen = true
    const status = jobStore.get(id)?.status
    keepClosed = !formShown && status !== undefined && FINISHED.includes(status)
    picked = true
    jobId = id
    showLog = false
    if (!formOpen) error = ''
  }

  /** A group ID, or the ID in a torrents.php?id= link; null for none, undefined when it is neither. */
  function parseGroupId(value: string): number | null | undefined {
    const trimmed = value.trim()
    if (!trimmed) return null
    const fromUrl = /torrents\.php\?(?:.*&)?id=(\d+)/.exec(trimmed)
    const digits = fromUrl ? fromUrl[1] : trimmed
    return /^\d+$/.test(digits) && Number(digits) > 0 ? Number(digits) : undefined
  }

  async function start() {
    error = ''
    const group = parseGroupId(groupId)
    if (group === undefined) {
      error = `The ${target} group ID must be a number or a torrents.php?id= link.`
      return
    }
    starting = true
    // A job picked with Show while the request is on its way stays shown.
    picked = false
    try {
      const started = await apiPost<Job>('/jobs', {
        kind: 'cross_upload',
        params: {
          inputs: given,
          source,
          target,
          path: path.trim() || null,
          group_id: group,
          conversions,
        },
        dry_run: dryRun,
        assume_defaults: assumeDefaults,
      })
      submitted = albumFields()
      keepClosed = picked && !live
      if (!picked) {
        jobId = started.id
        showLog = false
      }
      formOpen = false
    } catch (e) {
      error = String(e)
      // Closed meanwhile, the form comes back: the error is read there.
      formOpen = true
    } finally {
      starting = false
    }
  }

  async function cancel() {
    if (!job) return
    try {
      await apiPost(`/jobs/${encodeURIComponent(job.id)}/cancel`)
    } catch (e) {
      error = String(e)
    }
  }

  function toggleLog() {
    showLog = !showLog
    if (showLog && job) void jobStore.show(job.id)
  }
</script>

<!-- Ported from the cross-upload panel of the fork's Tools page (chodeus, 0b29d2d5, 9bfdddc3 and 3c69045a): the
     torrents to copy instead of a folder, the folder only when it is not where the torrent's name says, and the job
     asking what salmon cross-upload asks, in the order it asks it. -->
<h1>Cross-upload</h1>
<p class="lead">
  What <span class="mono">salmon cross-upload</span> does, here: read each torrent from one tracker, check the files
  on disk against it, show the plan, then upload it to the other tracker with the same questions and the same requests.
  A dry run reads from both trackers and sends nothing.
</p>

{#if !formShown}
  <!-- Not while a start is on its way: opening empties the form, and a refused start gives its values back. -->
  <button class="btn secondary another" disabled={starting} onclick={openForm}>Start another cross-upload</button>
{/if}

{#if formShown}
  <div class="card">
    <!-- Nothing can be typed or picked while the start is on its way: it would not be submitted, and be lost. -->
    <fieldset disabled={starting}>
      <label>
        Torrents
        <input
          type="text"
          class="mono"
          bind:value={inputs}
          placeholder="torrent IDs or torrent URLs, separated by spaces"
        />
        {#if given.length > options.max_releases}
          <small class="hint warn">At most {options.max_releases} per job.</small>
        {:else if showHelp}
          <small class="hint">
            Each a {source || 'source'} torrent ID or a torrents.php?torrentid= link, at most {options.max_releases}.
          </small>
        {/if}
        {#if liveJobs.length}
          <small class="hint">Torrents of one album go in one job: separate jobs may each make a new group for it.</small>
        {/if}
      </label>

      <div class="grid">
        <label>
          From
          <select bind:value={source}>
            {#each options.trackers as code (code)}<option value={code}>{code}</option>{/each}
          </select>
          {#if showHelp}<small class="hint">The tracker the torrents are on (SOURCE_TRACKER).</small>{/if}
        </label>
        <label>
          To
          <select bind:value={target}>
            {#each options.trackers as code (code)}<option value={code}>{code}</option>{/each}
          </select>
          {#if showHelp}<small class="hint">The tracker to upload them to (TARGET_TRACKER).</small>{/if}
        </label>
        <label>
          Group ID
          <input type="text" bind:value={groupId} placeholder="find it, or a new group" />
          {#if showHelp}
            <small class="hint">Upload into this {target || 'target'} group: an ID or a torrents.php?id= link (-g).</small>
          {/if}
        </label>
      </div>

      <div class="field folder">
        <span class="label">Album folder (optional)</span>
        <FolderPicker bind:value={path} bind:usable empty="the folder each torrent names, in download_directory" />
        {#if showHelp}
          <small class="hint">
            Only when the files are not in download_directory under the torrent's folder name (--path). One torrent
            only.
          </small>
        {/if}
      </div>

      <div class="field conversions">
        <span class="label">Conversions</span>
        <div class="opts">
          {#each options.conversion_kinds as kind (kind)}
            <label class="check">
              <input type="checkbox" checked={conversions.includes(kind)} onchange={() => toggleConversion(kind)} />
              {kind}
            </label>
          {/each}
        </div>
        {#if showHelp}
          <small class="hint">
            Also uploaded, into the same group, each made from the files on disk, as salmon up makes them (--conversions).
            A kind this FLAC cannot give is skipped, and a format the group already has in this edition is left out.
          </small>
        {/if}
      </div>

      <div class="row wrap chips">
        <button class="chip toggle" class:on={dryRun} aria-pressed={dryRun} onclick={() => (dryRun = !dryRun)}>
          dry run
        </button>
        <button
          class="chip toggle"
          class:on={assumeDefaults}
          aria-pressed={assumeDefaults}
          onclick={() => (assumeDefaults = !assumeDefaults)}
        >
          -yyy
        </button>
        <label class="check help">
          <input type="checkbox" bind:checked={showHelp} /> Explain the options
        </label>
      </div>
      {#if showHelp}
        <p class="hint">
          A dry run sends nothing: each upload's form is printed instead. -yyy answers the yes or no questions with their
          defaults, as in the terminal; the questions with no default are still asked.
        </p>
      {/if}
    </fieldset>

    <div class="row actions">
      <button
        class="btn"
        onclick={start}
        disabled={!given.length || given.length > options.max_releases || !source || !target || (!!path && !usable) || starting}
      >
        {dryRun ? 'Start the dry run' : 'Start the cross-upload'}
      </button>
      {#if closable}<button class="btn secondary" onclick={closeForm}>Close</button>{/if}
    </div>
    {#if loadError}<p class="error">{loadError}</p>{/if}
    {#if error}<p class="error">{error}</p>{/if}
  </div>
{/if}

{#if job}
  <!-- Keyed: nothing typed, picked or opened for one job carries over to the next one shown. -->
  {#key job.id}
    <div class="card">
      <div class="row head">
        <h2 class="grow">{job.title}</h2>
        {#if live}
          <button class="btn small secondary" onclick={cancel}>Cancel</button>
        {:else}
          <button class="btn small secondary" onclick={toggleLog}>{showLog ? 'Hide log' : 'Log'}</button>
        {/if}
      </div>
      <JobStatus {job} />

      {#if result}
        {#if result.uploads.length}
          {#if job.status !== 'done'}<p class="muted">Uploaded before it stopped:</p>{/if}
          {#if result.seedbox_failed}
            <p><span class="chip warn">A seedbox step failed (a copy, a client add, or the client could not be set up): a torrent may be seeded nowhere. See the log.</span></p>
            {#if result.seedbox_failures?.length}
              <ul class="uploads">
                {#each result.seedbox_failures as failure}
                  <li class="muted mono">{failure.step} on {failure.seedbox}: {failure.item}</li>
                {/each}
              </ul>
            {/if}
          {/if}
          <ul class="uploads">
            {#each result.uploads as each (each.url)}
              <li>
                <span class="chip ok">{each.tracker}</span>
                <span class="mono">{each.format}</span>
                <a href={each.url} target="_blank" rel="noreferrer">{each.url}</a>
              </li>
            {/each}
          </ul>
        {:else if job.status === 'done' && job.dry_run}
          <p class="muted">Dry run: nothing was sent. The forms it would have sent are in the log.</p>
        {:else if job.status === 'done'}
          <p class="muted">Nothing was uploaded.</p>
        {/if}
      {/if}

      <QuestionPanel {job} />
      {#if showLog || live}
        <JobActivity {job} logTail={showLog ? 0 : 40} />
      {/if}
    </div>
  {/key}
{/if}

{#if others.length}
  <div class="card">
    <h2>Other cross-uploads</h2>
    <ul class="others">
      {#each others as other (other.id)}
        <li>
          <div class="grow">
            <div class="title">{other.title}</div>
            <JobStatus job={other} />
          </div>
          <button class="btn small secondary" onclick={() => show(other.id)}>Show</button>
        </li>
      {/each}
    </ul>
    <p class="hint more">Every job, with its log, is on the <a href="#/jobs">Jobs page</a>.</p>
  </div>
{/if}

<style>
  /* Only there to disable the form at once: it must not show. */
  fieldset {
    border: 0;
    padding: 0;
    margin: 0;
    min-width: 0;
  }
  .grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(min(200px, 100%), 1fr));
    gap: 0.6rem 1rem;
    margin-top: 0.8rem;
  }
  label,
  .field {
    display: flex;
    flex-direction: column;
    gap: 0.2rem;
    font-size: 0.85rem;
    color: var(--text-dim);
  }
  label.check {
    flex-direction: row;
    align-items: center;
    gap: 0.35rem;
    color: var(--text);
  }
  .folder {
    margin-top: 0.8rem;
  }
  .wrap {
    flex-wrap: wrap;
    gap: 0.6rem;
  }
  .hint {
    display: block;
    color: var(--text-dim);
    font-size: 0.78rem;
    line-height: 1.35;
    margin: 0.15rem 0 0;
    max-width: 60ch;
  }
  .hint.warn {
    color: var(--err);
  }
  .conversions {
    margin-top: 0.9rem;
  }
  .opts {
    display: flex;
    flex-wrap: wrap;
    gap: 0.5rem 1.1rem;
  }
  .chips {
    margin-top: 0.9rem;
    align-items: center;
  }
  .toggle {
    cursor: pointer;
    border: 1px solid var(--border);
    background: transparent;
    color: var(--text-dim);
    font: inherit;
  }
  .toggle.on {
    border-color: var(--accent);
    color: var(--text);
    background: var(--bg-hover);
  }
  .help {
    margin-left: auto;
  }
  .actions {
    margin-top: 0.9rem;
  }
  .another {
    margin-bottom: 0.8rem;
  }
  .others {
    list-style: none;
    padding: 0;
    margin: 0;
    display: flex;
    flex-direction: column;
    gap: 0.7rem;
  }
  .others li {
    display: flex;
    gap: 0.7rem;
    align-items: center;
  }
  .others .title {
    overflow-wrap: anywhere;
    margin-bottom: 0.25rem;
  }
  .others .grow {
    min-width: 0;
  }
  .hint.more {
    margin-top: 0.8rem;
  }
  .error {
    color: var(--err);
    margin: 0.5rem 0 0;
  }
  .head {
    flex-wrap: wrap;
    margin-bottom: 0.4rem;
  }
  .head h2 {
    margin: 0;
    overflow-wrap: anywhere;
  }
  .uploads {
    list-style: none;
    padding: 0;
    margin: 0.8rem 0 0;
    display: flex;
    flex-direction: column;
    gap: 0.35rem;
  }
  .uploads li {
    display: flex;
    gap: 0.5rem;
    align-items: center;
    flex-wrap: wrap;
    overflow-wrap: anywhere;
  }
</style>
