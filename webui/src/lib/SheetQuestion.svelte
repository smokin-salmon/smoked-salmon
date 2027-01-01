<script module lang="ts">
  export interface Row {
    id: number
    // Its place in the sheet's block, or null for a line added here.
    keep: number | null
    key: string
    value: string
    kind: 'edit' | 'fixed' | 'label'
    struck: boolean
    // A value with a line break or a long one is edited in a box of several lines.
    multi: boolean
    // Its line breaks were all CRLF: shown as LF, as a browser's text box holds no CR, and sent back as CRLF.
    crlf: boolean
    // It holds a CR the box would drop: kept or removed here, edited in the Text tab or the terminal.
    locked: boolean
  }

  export interface Card {
    block: number
    heading: string
    rows: Row[]
    open: boolean
  }

  interface Draft {
    // The sheet the answer was to, and the blocks the answer gives, both as JSON.
    sheet: string
    sent: string
    tab: 'grid' | 'text'
    cards: Card[]
    text: string
  }

  // The drafts of each job's last answer sent, by job: two jobs may show the same sheet. The panel drops this
  // component when the answer is taken and draws a new one for the question asked again, so they are kept here, out
  // of its life.
  const drafts = new Map<string, Draft>()
  // Unique across those components: a draft's rows keep their ids.
  let nextId = 0
</script>

<script lang="ts">
  import { tick } from 'svelte'
  import type { EditedBlock, EditedLine, Question, Sheet } from './jobs.svelte'

  /**
   * An edit that carries a sheet (#1259): every file's tags as cards, "All files" first, beside the exact text the
   * editor opens. Each tab is a draft of its own: nothing is converted between them here, as the server holds the one
   * parser. The cards send each block back, a line left as it was by its place, so the server writes it from its own
   * copy; it checks the rest, and asks again with an error if it cannot write it.
   */
  let {
    jobId,
    q,
    sheet,
    sending,
    send,
  }: {
    jobId: string
    q: Question
    sheet: Sheet
    sending: boolean
    send: (value: string | null | EditedBlock[]) => void
  } = $props()

  const LONG = 80
  let tab = $state<'grid' | 'text'>('grid')
  let cards = $state<Card[]>([])
  let text = $state('')
  let lastQuestionId = ''

  function fresh(): Card[] {
    return sheet.blocks.map((block, index) => ({
      block: index,
      heading: block.heading,
      open: true,
      rows: block.lines.map((line, at) => {
        const crlf = line.value.includes('\r\n') && !/[\r\n]/.test(line.value.replaceAll('\r\n', ''))
        return {
          id: nextId++,
          keep: at,
          key: line.key,
          value: crlf ? line.value.replaceAll('\r\n', '\n') : line.value,
          kind: line.kind,
          struck: false,
          multi: /[\r\n]/.test(line.value) || line.value.length > LONG,
          crlf,
          locked: !crlf && line.value.includes('\r'),
        }
      }),
    }))
  }

  /** The blocks the cards' answer gives, as the sheet's JSON writes them: what the server turns into the text. */
  function sentBlocks(from: Card[]): string {
    return JSON.stringify(
      from.map((card) => ({
        heading: card.heading,
        lines: kept(card).map((row) => ({ key: row.key, value: sent(row), kind: row.kind })),
      })),
    )
  }

  function kept(card: Card): Row[] {
    return card.rows.filter((row) => !row.struck && !blank(row))
  }

  /**
   * The draft's cards on the sheet of a question the tag step sent back (a save it refused, or "Back to the editor"):
   * that sheet's blocks are the answer's, so each line left in is the next line of its block, and a struck one, which
   * has no line there, stays struck as a line of its own, to restore with its value.
   */
  function remapped(draft: Card[]): Card[] {
    return draft.map((card) => {
      let at = 0
      return {
        ...card,
        rows: card.rows.map((row) => (!row.struck && !blank(row) ? { ...row, keep: at++ } : { ...row, keep: null })),
      }
    })
  }

  // Each question starts from the sheet as sent, unless it comes back to the answer just sent: one the server refused
  // comes back as the same sheet with an error, and the drafts come back as they were; one the tag step sent back
  // comes as the sheet of the answer's text, and the cards come back on it, struck lines included.
  $effect(() => {
    if (q.id === lastQuestionId) return
    lastQuestionId = q.id
    const draft = drafts.get(jobId)
    drafts.delete(jobId)
    const shown = JSON.stringify(sheet)
    if (draft && q.error && draft.sheet === shown) {
      cards = draft.cards
      text = draft.text
      tab = draft.tab
    } else if (draft && draft.tab === 'grid' && draft.sent === JSON.stringify(sheet.blocks)) {
      cards = remapped(draft.cards)
      text = q.initial ?? ''
      tab = 'grid'
    } else {
      cards = fresh()
      text = q.initial ?? ''
    }
    if (q.text_tab === false) tab = 'grid'
  })

  const notes = $derived(tab === 'text' ? sheet.notes.filter((note) => note.startsWith('Error:')) : sheet.notes)
  const common = $derived(cards.find((card) => card.heading === sheet.common) ?? null)
  const files = $derived(cards.filter((card) => card !== common))

  function original(card: Card, row: Row) {
    return row.keep === null ? null : sheet.blocks[card.block].lines[row.keep]
  }

  /** The value as it is sent: CRLF line breaks put back. */
  function sent(row: Row): string {
    return row.crlf ? row.value.replaceAll('\n', '\r\n') : row.value
  }

  function changed(card: Card, row: Row): boolean {
    const was = original(card, row)
    return was === null ? row.key !== '' || row.value !== '' : was.key !== row.key || was.value !== sent(row)
  }

  function blank(row: Row): boolean {
    return row.keep === null && row.key === '' && row.value === ''
  }

  // Lines struck, changed or added: what a save of the cards would send.
  const changes = $derived(
    cards.reduce(
      (count, card) =>
        count +
        card.rows.filter((row) => row.kind === 'edit' && (row.struck ? row.keep !== null : changed(card, row))).length,
      0,
    ),
  )
  const textChanged = $derived(text !== (q.initial ?? ''))
  // Struck lines the sheet no longer holds (a line struck before the tag step sent the question back): a save sends
  // nothing for them, but leaving the cards loses their restore.
  const restorable = $derived(
    cards.some((card) => card.rows.some((row) => row.struck && row.keep === null && row.key !== '')),
  )

  /** The tag a key names, as the files' format reads it: Vorbis comment names ignore case (they are ASCII). */
  function identity(key: string): string {
    return sheet.keys_ignore_case ? key.toUpperCase() : key
  }

  // In the All files card: each tag some file cards have and others do not, to strike everywhere at once. Named by
  // its first spelling.
  const partial = $derived.by(() => {
    const found = new Map<string, { key: string; count: number }>()
    for (const card of files) {
      const keys = card.rows.filter((r) => r.kind === 'edit' && r.key !== '').map((r) => r.key)
      for (const [id, key] of new Map(keys.map((key) => [identity(key), key]))) {
        const seen = found.get(id)
        found.set(id, { key: seen?.key ?? key, count: (seen?.count ?? 0) + 1 })
      }
    }
    return [...found].filter(([, tag]) => tag.count < files.length).map(([id, tag]) => ({ id, ...tag }))
  })

  function rowsOf(id: string): Row[] {
    return files.flatMap((card) => card.rows.filter((row) => row.kind === 'edit' && identity(row.key) === id))
  }

  function strikeEverywhere(id: string) {
    const rows = rowsOf(id)
    const restore = rows.every((row) => row.struck)
    for (const row of rows) row.struck = !restore
  }

  function edited(): EditedBlock[] {
    return cards.map((card) => ({
      block: card.block,
      lines: kept(card).map((row): EditedLine =>
          row.keep !== null && !changed(card, row) ? { keep: row.keep } : { key: row.key, value: sent(row) },
        ),
    }))
  }

  function save() {
    if (sending) return
    drafts.set(jobId, {
      sheet: JSON.stringify(sheet),
      sent: sentBlocks(cards),
      tab,
      cards: $state.snapshot(cards),
      text,
    })
    send(tab === 'text' ? text : edited())
  }

  function switchTo(next: 'grid' | 'text') {
    if (next === tab) return
    const dirty = tab === 'grid' ? changes > 0 || restorable : textChanged
    if (dirty && !confirm(`Drop your edits in ${tab === 'grid' ? 'the cards' : 'the text'}?`)) return
    if (tab === 'grid') cards = fresh()
    else text = q.initial ?? ''
    tab = next
  }

  async function addTag(card: Card) {
    const id = nextId++
    card.rows.push({
      id,
      keep: null,
      key: '',
      value: '',
      kind: 'edit',
      struck: false,
      multi: false,
      crlf: false,
      locked: false,
    })
    card.open = true
    await tick()
    document.getElementById(`sheet-key-${id}`)?.focus()
  }

  function setOpen(open: boolean) {
    for (const card of cards) card.open = open
  }

  function onkeydown(e: KeyboardEvent) {
    if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) {
      e.preventDefault()
      save()
    }
  }

  function tagCount(card: Card): number {
    return card.rows.filter((row) => row.kind === 'edit' && !row.struck && !blank(row)).length
  }
</script>

<!-- svelte-ignore a11y_no_static_element_interactions -->
<div class="sheet" {onkeydown}>
  {#if q.error}<p class="error">{q.error}</p>{/if}
  <!-- The Text tab holds the notes as its first lines: only an error, the reason the question came back, is shown. -->
  {#if notes.length}
    <div class="notes muted">
      {#each notes as note, i (i)}<p class={{ error: note.startsWith('Error:') }}>{note}</p>{/each}
    </div>
  {/if}

  <div class="row bar">
    {#if q.text_tab !== false}
      <div class="tabs" role="tablist">
        <button class={['btn small', { secondary: tab !== 'grid' }]} role="tab" aria-selected={tab === 'grid'}
          onclick={() => switchTo('grid')}>Cards</button>
        <button class={['btn small', { secondary: tab !== 'text' }]} role="tab" aria-selected={tab === 'text'}
          onclick={() => switchTo('text')}>Text</button>
      </div>
    {/if}
    {#if tab === 'grid'}
      <span class="grow"></span>
      <button class="btn small secondary" onclick={() => setOpen(true)}>Expand all</button>
      <button class="btn small secondary" onclick={() => setOpen(false)}>Collapse all</button>
    {/if}
  </div>

  {#if tab === 'text'}
    <textarea class="text" bind:value={text} rows={Math.min(30, Math.max(8, text.split('\n').length + 1))}></textarea>
  {:else}
    {#each cards as card (card.block)}
      <details class="sheet-card" bind:open={card.open}>
        <summary>
          <span class="heading mono">{card === common ? 'All files' : card.heading}</span>
          <span class="muted count">{tagCount(card)} tag{tagCount(card) === 1 ? '' : 's'}</span>
        </summary>

        {#if card === common && partial.length}
          <div class="partial">
            {#each partial as { id, key, count } (id)}
              {const struck = $derived(rowsOf(id).every((row) => row.struck))}
              <div class={['line', { struck }]}>
                <span class="mono key">{key}</span>
                <span class="muted">in {count} file{count === 1 ? '' : 's'} only</span>
                <button class="x" aria-label={struck ? `Restore ${key} in every file` : `Remove ${key} from every file`}
                  title={struck ? 'Restore in every file' : 'Remove from every file'}
                  onclick={() => strikeEverywhere(id)}>{struck ? '↺' : '×'}</button>
              </div>
            {/each}
          </div>
        {/if}

        {#each card.rows as row (row.id)}
          {#if row.kind === 'label'}
            <p class="label muted">{row.value}</p>
          {:else if row.kind === 'fixed'}
            <div class="line fixed" title="Can't be edited here">
              <span class="mono key">{row.key}</span>
              <span class="mono value">{row.value}</span>
              <span></span>
            </div>
          {:else}
            <div class={['line', { struck: row.struck, changed: !row.struck && changed(card, row) }]}>
              <input id={`sheet-key-${row.id}`} type="text" class="mono key" bind:value={row.key}
                disabled={row.struck} readonly={row.locked} aria-label="Tag" placeholder="TAG" />
              {#if row.locked}
                <span class="mono value locked" title="Holds carriage returns a browser's text box would drop: edit it in the Text tab or the terminal"
                  >{row.value.replaceAll('\r', '\\r')}</span>
              {:else if row.multi}
                <textarea class="mono value" bind:value={row.value} disabled={row.struck} aria-label={`${row.key} value`}
                  rows={Math.min(12, row.value.split('\n').length + 1)}></textarea>
              {:else}
                <input type="text" class="mono value" bind:value={row.value} disabled={row.struck}
                  aria-label={`${row.key} value`} />
              {/if}
              <button class="x" aria-label={row.struck ? `Restore ${row.key}` : `Remove ${row.key}`}
                title={row.struck ? 'Restore' : 'Remove'} onclick={() => (row.struck = !row.struck)}
                >{row.struck ? '↺' : '×'}</button>
            </div>
          {/if}
        {/each}
        <button class="btn small secondary add" onclick={() => addTag(card)}>+ add tag</button>
      </details>
    {/each}
  {/if}

  <div class="row actions">
    <button class="btn" disabled={sending} onclick={save}>Save</button>
    <button class="btn secondary" disabled={sending} onclick={() => send(null)}>Leave unchanged</button>
    {#if tab === 'grid' && changes}
      <span class="muted">{changes} change{changes === 1 ? '' : 's'}</span>
    {/if}
    <span class="muted hint">Ctrl+Enter saves</span>
  </div>
</div>

<style>
  .notes p {
    margin: 0 0 0.25rem;
    font-size: 0.85rem;
    white-space: pre-wrap;
    overflow-wrap: anywhere;
  }
  .error {
    color: var(--err);
  }
  .bar {
    margin: 0.6rem 0;
  }
  .tabs {
    display: flex;
    gap: 0.3rem;
  }
  .sheet-card {
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 0.4rem 0.7rem;
    margin-bottom: 0.5rem;
    background: var(--bg-raised);
  }
  summary {
    cursor: pointer;
    display: flex;
    gap: 0.7rem;
    align-items: baseline;
    padding: 0.2rem 0;
  }
  .heading {
    overflow-wrap: anywhere;
  }
  .count {
    font-size: 0.8rem;
  }
  .line {
    display: grid;
    grid-template-columns: minmax(7rem, 14rem) 1fr 2rem;
    gap: 0.4rem;
    align-items: start;
    padding: 0.15rem 0.3rem;
    border-left: 3px solid transparent;
  }
  .line.changed {
    border-left-color: var(--accent);
    background: var(--bg-hover);
  }
  .line.struck .key,
  .line.struck .value {
    text-decoration: line-through;
    opacity: 0.5;
  }
  .line.fixed {
    color: var(--text-dim);
  }
  .line.fixed .value {
    overflow-wrap: anywhere;
  }
  .value.locked {
    color: var(--text-dim);
    white-space: pre-wrap;
    overflow-wrap: anywhere;
  }
  .partial {
    border-bottom: 1px dashed var(--border);
    margin-bottom: 0.3rem;
    padding-bottom: 0.3rem;
  }
  .label {
    font-size: 0.75rem;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    margin: 0.5rem 0 0.15rem 0.3rem;
  }
  .x {
    background: none;
    border: 1px solid var(--border);
    border-radius: 6px;
    color: var(--text-dim);
    cursor: pointer;
    line-height: 1.4;
  }
  .x:hover {
    color: var(--text);
  }
  .add {
    margin: 0.3rem 0 0.2rem;
  }
  .actions {
    margin-top: 0.5rem;
  }
  .hint {
    font-size: 0.8rem;
    margin-left: auto;
  }
  textarea {
    width: 100%;
    background: var(--bg);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 0.35rem 0.6rem;
    font-family: 'JetBrains Mono', monospace;
    font-size: 0.85rem;
  }
  .mono {
    font-family: 'JetBrains Mono', monospace;
    font-size: 0.85rem;
  }
  @media (max-width: 700px) {
    .line {
      grid-template-columns: 1fr 2rem;
    }
    .line .key {
      grid-column: 1 / -1;
    }
    textarea {
      font-size: 16px;
    }
  }
</style>
