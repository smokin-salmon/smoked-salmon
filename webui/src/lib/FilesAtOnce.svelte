<script lang="ts">
  import { ApiError, apiGet, apiPost } from './api'

  interface Processing {
    /** null when the config file cannot be read: `error` says why. */
    files_at_once: number | null
    highest: number
    max_jobs: number
    writable: boolean
    error: string | null
  }

  let answer = $state<Processing | null>(null)
  let loadError = $state('')
  let typed = $state<number | null>(null)
  let saving = $state(false)
  let saved = $state(false)
  let saveError = $state('')

  const usable = $derived(!!answer?.writable && answer.files_at_once !== null)
  const valid = $derived(!!answer && typed !== null && Number.isInteger(typed) && typed >= 1 && typed <= answer.highest)

  $effect(() => {
    apiGet<Processing>('/settings/processing')
      .then((a) => {
        answer = a
        typed = a.files_at_once
      })
      .catch((e) => (loadError = String(e)))
  })

  async function save(event: SubmitEvent) {
    event.preventDefault()
    if (!usable || !valid || saving) return
    const sent = typed
    saving = true
    saved = false
    saveError = ''
    try {
      answer = await apiPost<Processing>('/settings/processing', { files_at_once: sent })
      // Only when it was not changed meanwhile.
      saved = typed === sent
    } catch (e) {
      saveError = e instanceof ApiError ? e.message : String(e)
    } finally {
      saving = false
    }
  }
</script>

<div class="card">
  <h2>Processing</h2>
  {#if loadError}
    <p class="muted">Could not load this setting: {loadError}</p>
  {:else if !answer}
    <p class="muted">Loading…</p>
  {:else}
    <form onsubmit={save}>
      <label for="files-at-once">Files processed at once</label>
      <div class="row">
        <input
          id="files-at-once"
          type="number"
          inputmode="numeric"
          min="1"
          max={answer.highest}
          step="1"
          aria-describedby="files-at-once-help"
          bind:value={typed}
          oninput={() => (saved = false)}
          disabled={!usable}
        />
        <button class="btn small" disabled={!usable || !valid || saving || typed === answer.files_at_once}>
          {saving ? 'Saving…' : 'Save'}
        </button>
        {#if saved}<span class="chip ok" role="status">saved</span>{/if}
      </div>
    </form>
    <p class="muted small" id="files-at-once-help">
      From 1 to {answer.highest}: how many tracks a job converts, checks or makes spectrals of at the same time. It
      applies to jobs started after a save.
      {#if answer.max_jobs > 1}
        Each job has its own: with {answer.max_jobs} jobs running, up to {answer.max_jobs} times as many files.
      {/if}
      A finished conversion shows its speed, to compare.
    </p>
    {#if answer.error}<p class="err-text small">{answer.error}</p>{/if}
    {#if saveError}<p class="err-text small">{saveError}</p>{/if}
  {/if}
</div>

<style>
  form {
    display: grid;
    gap: 0.3rem;
    margin: 0.6rem 0;
  }
  form .row {
    flex-wrap: wrap;
  }
  form input {
    width: 6rem;
  }
  .small {
    font-size: 0.85rem;
  }
  .err-text {
    color: var(--err);
    overflow-wrap: anywhere;
  }
</style>
