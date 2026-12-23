<script lang="ts">
  import { tick } from 'svelte'
  import { ApiError, apiGet } from './api'

  /**
   * `value`: the folder the job uses, set by a Select or by typing it (a page empties it after a start); it starts
   *   empty.
   * `empty`: what the job uses when nothing is chosen, for a page where the folder is optional.
   * `usable`: set by the picker, true once the server has checked the folder in the box and not refused it (or could
   *   not check it: the job checks it again). A page starts a job on the folder only then.
   */
  let {
    value = $bindable(''),
    empty = 'nothing chosen',
    usable = $bindable(false),
  }: { value: string; empty?: string; usable?: boolean } = $props()

  interface Folder {
    name: string
    path: string
    audio: boolean
    library?: boolean
  }

  interface Listing {
    path: string | null
    missing: string | null
    parent: string | null
    library: boolean
    audio: boolean
    refused: string | null
    folders: Folder[]
    /** More folders were found than are listed. */
    truncated: boolean
    /** The server did not read the folder to its end: one in it may be missing whatever the filter. */
    partial: boolean
    sort: Sort
    roots: { path: string; name: string; library: boolean }[]
  }

  interface Summary {
    path: string
    summary: string
  }

  type Sort = 'newest' | 'name'
  const SORT_KEY = 'salmon.folderSort'
  const LAST_KEY = 'salmon.folderLast'
  const DEBOUNCE_MS = 400

  /** The viewer's last choice; blocked or cleared storage (a private window) falls back to newest first. */
  function remembered(): Sort {
    try {
      return localStorage.getItem(SORT_KEY) === 'name' ? 'name' : 'newest'
    } catch {
      return 'newest'
    }
  }

  /** The last folder browsed in this browser, where Browse opens; none (or blocked storage) opens the roots. */
  function lastBrowsed(): string | null {
    try {
      return localStorage.getItem(LAST_KEY)
    } catch {
      return null
    }
  }

  /** Remembered for Browse only: it never becomes the job's folder. */
  function rememberBrowsed(path: string | null) {
    try {
      if (path) localStorage.setItem(LAST_KEY, path)
      else localStorage.removeItem(LAST_KEY)
    } catch {
      // Not remembered: the next Browse opens the roots.
    }
  }

  let open = $state(false)
  let listing = $state<Listing | null>(null)
  let error = $state('')
  let loading = $state(false)
  let sort = $state<Sort>(remembered())
  let filter = $state('')
  let filterInput = $state<HTMLInputElement | null>(null)

  /** Case- and accent-insensitive, so `cafe` finds `Café`. The server folds as this does (`paths._fold`). */
  function fold(s: string): string {
    return s.normalize('NFD').replace(/\p{M}/gu, '').toLowerCase()
  }

  const words = $derived(fold(filter).split(/\s+/).filter(Boolean))
  const filtering = $derived(words.length > 0)
  // The filter as the server is sent it, and the one the listing shown was asked with: the server filters the whole
  // folder (#1292), and the listing is narrowed here too while its answer is on the way.
  const query = $derived(words.join(' '))
  let listedQuery = $state('')
  // The filter of the latest request for the folder shown, null once its answer was dropped: when it is not the filter
  // in the box, the folder is asked for again, so that a refresh is never lost to a filter typed meanwhile.
  let askedQuery = $state<string | null>('')
  // The filter of the latest relisting that failed (`relist`): no answer is coming for it, and `relistError` says why.
  let failedQuery = $state<string | null>(null)
  let relistError = $state('')
  // The filter Enter was pressed for before its answer was in: its one match opens when the answer comes (`relist`).
  let enteredQuery = $state<string | null>(null)
  const searching = $derived(query !== listedQuery && query !== failedQuery)
  // Whether `shown` can be taken for the server's answer to the filter in the box: it is that answer, or the listing
  // shown lacks no folder and the filter only narrows the one it was asked with. Not so right after a filter is
  // shortened or cleared, nor once its request failed: other folders may match.
  const complete = $derived(
    query === listedQuery ||
      (listing !== null &&
        !listing.truncated &&
        !listing.partial &&
        listedQuery.split(' ').every((listed) => words.some((w) => w.includes(listed)))),
  )
  const shown = $derived(
    listing ? listing.folders.filter((f) => words.every((w) => fold(f.name).includes(w))) : [],
  )

  /**
   * What the server says about the folder in the box: the folder it resolves it to and one line counting its audio
   * files, its reason for refusing it (a 4xx answer), or that the folder could not be checked (no answer, or a 5xx).
   */
  let checked = $state<{ value: string; path: string; line: string; kind: 'count' | 'refused' | 'failed' } | null>(
    null,
  )
  const current = $derived(checked?.value === value ? checked : null)
  // The folder the job would use: the one the server resolved the box to, once it has.
  const shownPath = $derived(current?.path || value)

  $effect(() => {
    usable = !!value && current !== null && current.kind !== 'refused'
  })

  // Bumped to check the same folder again: what is on disk may have changed since (a download that finished).
  let recheck = $state(0)

  $effect(() => {
    const folder = value
    void recheck
    if (!folder) {
      checked = null
      return
    }
    let stale = false
    const timer = setTimeout(() => {
      apiGet<Summary>(`/folder?path=${encodeURIComponent(folder)}`)
        .then((found) => {
          if (!stale) checked = { value: folder, path: found.path, line: found.summary, kind: 'count' }
        })
        .catch((e) => {
          if (stale) return
          const line = e instanceof Error ? e.message : String(e)
          if (e instanceof ApiError && e.status === 401) {
            // Logged out: the login screen takes over.
            checked = null
          } else if (e instanceof ApiError && e.status >= 400 && e.status < 500) {
            checked = { value: folder, path: '', line, kind: 'refused' }
          } else {
            checked = { value: folder, path: '', line: `Could not check this folder: ${line}`, kind: 'failed' }
          }
        })
    }, DEBOUNCE_MS)
    return () => {
      stale = true
      clearTimeout(timer)
    }
  })

  let latest = 0
  // The filter's relisting, waiting for typing to pause.
  let filterTimer: ReturnType<typeof setTimeout> | undefined

  function request(path: string | null | undefined, sent: string): Promise<Listing> {
    let params = path ? `path=${encodeURIComponent(path)}&sort=${sort}` : `sort=${sort}`
    if (sent) params += `&filter=${encodeURIComponent(sent)}`
    return apiGet<Listing>(`/browse?${params}`)
  }

  /**
   * The answer to a request that sent the filter `sent`; another folder than the one shown empties the filter.
   * `again`: the folder shown was only listed again (a relisting, the other sort). The note that a folder opened was
   * gone (`missing`) then stays, unless that folder, or one above it, is in the list: the server was asked for the
   * folder shown, so its answer no longer says it.
   */
  function show(found: Listing, sent: string, again: boolean) {
    if ((found.path ?? null) !== (listing?.path ?? null)) filter = ''
    if (again) {
      const missing = found.missing ?? listing?.missing ?? null
      const back = missing !== null && found.folders.some((f) => within(f.path, missing))
      found = { ...found, missing: back ? null : missing }
    }
    listedQuery = sent
    failedQuery = null
    relistError = ''
    listing = found
  }

  /**
   * Opens the roots (no path), or a folder; the server refuses anything outside the roots, and lists the nearest
   * folder above one that is gone. Only the latest request applies its answer, so a slower, older one (another
   * folder, the other sort, a relisting) cannot overwrite it; while it is out (`loading`), nothing relists the folder
   * shown. The filter goes with a request for the folder shown, and is emptied for another. The folder listed is
   * remembered for Browse unless `remember` is false. `again`: only the sort changed (`show`). The error when the
   * latest request failed, else null.
   */
  async function browse(
    path?: string | null,
    { focus = false, remember = true, again = false } = {},
  ): Promise<unknown> {
    const mine = ++latest
    clearTimeout(filterTimer)
    loading = true
    error = ''
    enteredQuery = null
    const sent = listing && (path ?? null) === listing.path ? query : ''
    askedQuery = sent
    try {
      const found = await request(path, sent)
      if (mine !== latest) return null
      show(found, sent, again)
      open = true
      if (remember) rememberBrowsed(found.path)
      if (focus && window.matchMedia('(pointer: fine)').matches) {
        await tick()
        if (mine === latest) filterInput?.focus()
      }
    } catch (e) {
      if (mine !== latest) return null
      askedQuery = listedQuery // The folder shown stays, as it was listed.
      error = String(e)
      return e
    } finally {
      if (mine === latest) loading = false
    }
    return null
  }

  /**
   * Browse opens at the folder in the box, else at the last folder browsed, else at the roots; the server lists the
   * nearest folder above one that is gone. A remembered folder the server refuses (400, 403, 404: the roots changed)
   * is forgotten; one it could not answer for is kept.
   */
  async function openBrowser() {
    if (current && current.kind !== 'count') recheck++
    const last = lastBrowsed()
    for (const start of new Set([value, last])) {
      if (!start) continue
      const failed = await browse(start, { focus: true })
      if (failed === null) return
      if (start === last && failed instanceof ApiError && [400, 403, 404].includes(failed.status)) {
        rememberBrowsed(null)
      }
    }
    await browse(null, { focus: true, remember: false })
  }

  /**
   * The folder shown, listed again with the filter as it is now (#1292): once typing in the filter pauses, and when
   * the window regains focus (back from the download client, say), as what is in the folder may have changed since.
   * Never while a folder is opening (`loading`): it would overtake it, and its answer is as fresh. A newer request
   * replaces it. Its failure is kept apart from a folder's that would not open (`relistError`), and what Browse
   * remembers stays as it is. A focus lists again after a failure too: one request, asked for by coming back.
   * An answer (or a failure) for a filter changed since is dropped, and the folder asked for again (`askedQuery`).
   */
  async function relist() {
    if (!open || !listing || loading) return
    const mine = ++latest
    clearTimeout(filterTimer)
    const sent = query
    askedQuery = sent
    try {
      const found = await request(listing.path, sent)
      if (mine !== latest) return
      if (sent === query) {
        // Not when the folder shown is gone: the matches are then those of a folder above it.
        const entered = enteredQuery === sent && found.path === listing.path
        show(found, sent, true)
        enteredQuery = null
        if (entered && shown.length === 1) void browse(shown[0].path)
      } else askedQuery = null
    } catch (e) {
      if (mine !== latest) return
      if (sent === query) {
        relistError = String(e)
        failedQuery = sent
        enteredQuery = null
      } else askedQuery = null
    }
  }

  // Asks once typing pauses; not for a filter already asked for, so not again on its own for one that failed until it
  // changes (a focus still lists again: the user is back, and the server may be too).
  $effect(() => {
    if (!open || !listing || loading || query === askedQuery) return
    filterTimer = setTimeout(() => void relist(), DEBOUNCE_MS)
    return () => clearTimeout(filterTimer)
  })

  // A filter moved off the one that failed is a new one, even when it comes back to it, and the failure goes with it.
  $effect(() => {
    if (failedQuery === null || query === failedQuery) return
    if (askedQuery === failedQuery) askedQuery = null
    failedQuery = null
    relistError = ''
  })

  // An Enter waiting for its filter's answer is forgotten once the filter changes, even when it comes back to it.
  $effect(() => {
    if (enteredQuery !== null && enteredQuery !== query) enteredQuery = null
  })

  function sortBy(next: Sort) {
    if (next === sort) return
    sort = next
    try {
      localStorage.setItem(SORT_KEY, next)
    } catch {
      // Not remembered: the choice still holds until the page is closed.
    }
    if (listing) void browse(listing.path, { again: true })
  }

  /** Closed, an answer still on its way (a folder opened, a relisting) must not open it again, and a relisting's
   * failure goes with the listing it was about. */
  function closeListing() {
    latest++
    clearTimeout(filterTimer)
    loading = false
    open = false
    filter = ''
    relistError = ''
    failedQuery = null
    enteredQuery = null
  }

  /**
   * Opens the filter's one match. While other folders may match (not `complete`), it asks at once rather than when
   * typing pauses, again if that failed, and the answer opens it (`relist`). Not while a folder is opening.
   */
  function enter() {
    if (loading) return
    if (complete) {
      if (shown.length === 1) void browse(shown[0].path)
    } else {
      enteredQuery = query
      if (query !== askedQuery || query === failedQuery) void relist()
    }
  }

  function filterKey(event: KeyboardEvent) {
    if (event.isComposing || event.keyCode === 229) return
    if (event.key === 'Escape' && filter) {
      event.preventDefault()
      filter = ''
    } else if (event.key === 'Enter') {
      event.preventDefault()
      if (!event.repeat) enter()
    }
  }

  function select(path: string) {
    if (path === value) recheck++
    value = path
    closeListing()
  }

  function within(root: string, path: string): boolean {
    return path === root || path.startsWith(root.endsWith('/') ? root : root + '/')
  }
</script>

<svelte:window onfocus={relist} />

<!-- Ported from the fork's FolderPicker (chodeus a18e0e25, styx-techno 6e91041a): roots side by side, and a
     select button on each row, apart from the name that opens it. Only folders with audio files in them or in their
     disc folders can be picked. -->
<div class="picker">
  <div class="row">
    <input
      type="text"
      class="mono grow"
      bind:value
      placeholder="Browse, or type an album folder's path"
      aria-label="Album folder"
    />
    <button class="btn secondary" disabled={loading} onclick={openBrowser}>Browse</button>
  </div>
  <p class="small will-use">
    {#if current?.kind === 'refused'}
      Cannot use: <span class="mono">{value}</span>
    {:else if value && !current}
      Checking: <span class="mono">{value}</span>
    {:else}
      Will use: {#if value}<span class="mono">{shownPath}</span>{:else}<span class="muted">{empty}</span>{/if}
    {/if}
  </p>
  <p
    class="small checked"
    class:error={current?.kind === 'refused'}
    class:muted={current?.kind !== 'refused'}
    aria-live="polite"
  >
    {#if current}{current.line}{/if}
  </p>

  {#if open && listing}
    <div class="listing">
      {#if listing.roots.length > 1}
        <div class="roots">
          {#each listing.roots as root (root.path)}
            <button
              class="root"
              class:current={listing.path !== null && within(root.path, listing.path)}
              onclick={() => browse(root.path)}
            >
              {root.name}{root.library ? ' (library)' : ''}
            </button>
          {/each}
        </div>
      {/if}
      {#if listing.missing}
        <p class="muted small missing">
          There is no folder <span class="mono">{listing.missing}</span>: this is the nearest folder above it.
        </p>
      {/if}
      <div class="row here">
        <span class="mono grow">{listing.path ?? 'Your folders'}</span>
        {#if listing.path && listing.audio}
          <button class="btn small" onclick={() => select(listing!.path!)}>Select this folder</button>
        {/if}
        {#if listing.path}
          <span
            class="sorts"
            role="group"
            aria-label="Sort folders"
            title="Newest is by when the folder was last changed or copied in"
          >
            <button class="sort" class:current={sort === 'newest'} aria-pressed={sort === 'newest'} onclick={() => sortBy('newest')}
              >Newest</button
            >
            <button class="sort" class:current={sort === 'name'} aria-pressed={sort === 'name'} onclick={() => sortBy('name')}
              >Name</button
            >
          </span>
        {/if}
        <button class="btn small secondary" onclick={closeListing}>Close</button>
      </div>
      {#if listing.refused}
        <p class="small error refused">Cannot select this folder: {listing.refused}</p>
      {/if}
      {#if listing.folders.length > 0 || filtering || listedQuery}
        <input
          type="text"
          class="filter"
          bind:this={filterInput}
          bind:value={filter}
          onkeydown={filterKey}
          placeholder="Filter these folders"
          aria-label="Filter folders"
        />
        {#if filtering && (searching || complete)}
          <p class="muted small count">
            {#if searching}Searching this folder...{:else if listing.truncated || listing.partial}{shown.length} matching folder{shown.length === 1 ? '' : 's'}
              listed{:else}{shown.length} folder{shown.length === 1 ? ' matches' : 's match'}{/if}
          </p>
        {/if}
      {/if}
      <ul>
        {#if listing.parent}
          <li><button class="nav" onclick={() => browse(listing!.parent)}>..</button></li>
        {:else if listing.path}
          <li><button class="nav" onclick={() => browse(null)}>..</button></li>
        {/if}
        {#each shown as folder (folder.path)}
          <li>
            <button class="nav" onclick={() => browse(folder.path)}>
              {folder.name}/{#if folder.library}<span class="muted"> (library)</span>{/if}
            </button>
            {#if folder.audio}
              <span class="chip ok" title="Audio files in it or its disc folders">audio</span>
              <button class="btn small secondary" onclick={() => select(folder.path)}>Select</button>
            {/if}
          </li>
        {:else}
          {#if !searching && complete}
            <li class="muted">
              {#if filtering && listing.partial}No folder read here matches "{filter}".{:else if filtering}No folder here
                matches "{filter}".{:else}No folders here.{/if}
            </li>
          {/if}
        {/each}
      </ul>
      <!-- Of the listing shown, not of a filter it does not answer: none while that is asked, nor once it failed. -->
      {#if listing.truncated && query === listedQuery}
        <p class="muted small">
          {#if listedQuery}Only the first {listing.folders.length} matching folders are
            listed: add a word to the filter, or type the path to reach another.{:else}Only the first {listing.folders.length} folders are listed: type the path
            to reach another.{/if}
        </p>
      {/if}
      {#if listing.partial && !searching}
        <p class="muted small">
          This folder holds too much to read it all, so a folder in it may be missing here: type its path to reach it.
        </p>
      {/if}
    </div>
  {/if}
  {#if error}<p class="error">{error}</p>{/if}
  {#if relistError}<p class="error">{relistError}</p>{/if}
</div>

<style>
  .listing {
    margin-top: 0.5rem;
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 0.6rem 0.7rem;
    max-height: 340px;
    overflow-y: auto;
    background: var(--bg);
  }
  .roots {
    display: flex;
    flex-wrap: wrap;
    gap: 0.35rem;
    margin-bottom: 0.5rem;
  }
  .root {
    font-size: 0.78rem;
    padding: 0.25rem 0.55rem;
    border-radius: 999px;
    border: 1px solid var(--border);
    background: var(--bg-raised);
    color: var(--text-dim);
    cursor: pointer;
  }
  .root.current {
    border-color: var(--accent);
    color: var(--text);
  }
  .sorts {
    display: inline-flex;
    gap: 0.25rem;
  }
  .sort {
    font-size: 0.78rem;
    padding: 0.2rem 0.5rem;
    border-radius: 999px;
    border: 1px solid var(--border);
    background: var(--bg-raised);
    color: var(--text-dim);
    cursor: pointer;
  }
  .sort.current {
    border-color: var(--accent);
    color: var(--text);
  }
  .here {
    flex-wrap: wrap;
    margin-bottom: 0.3rem;
  }
  .here .mono {
    overflow-wrap: anywhere;
  }
  .filter {
    width: 100%;
    box-sizing: border-box;
    margin-bottom: 0.3rem;
  }
  .count {
    margin: 0 0 0.3rem;
  }
  ul {
    list-style: none;
    padding: 0;
    margin: 0;
  }
  li {
    display: flex;
    align-items: center;
    gap: 0.4rem;
  }
  li button.nav {
    background: none;
    border: none;
    color: var(--text);
    cursor: pointer;
    font-family: 'JetBrains Mono', monospace;
    font-size: 0.85rem;
    padding: 0.15rem 0.3rem;
    flex: 1;
    text-align: left;
    border-radius: 5px;
    overflow-wrap: anywhere;
  }
  li button.nav:hover {
    background: var(--bg-hover);
    color: var(--accent);
  }
  .small {
    font-size: 0.8rem;
    margin: 0.4rem 0 0;
  }
  /* Kept in the page while empty, so a screen reader hears what arrives in it; it takes no room then. */
  .checked:empty {
    margin: 0;
  }
  .will-use .mono,
  .missing .mono {
    overflow-wrap: anywhere;
  }
  .missing,
  .refused {
    margin: 0 0 0.4rem;
  }
  .error {
    color: var(--err);
    margin: 0.4rem 0 0;
    font-size: 0.85rem;
  }
</style>
