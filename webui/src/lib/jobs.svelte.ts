import { apiGet, wsUrl } from './api'

// A job waiting its turn is queued, or preparing (salmon web runs its local checks meanwhile), then ready.
export type JobStatus =
  | 'queued'
  | 'preparing'
  | 'ready'
  | 'running'
  | 'waiting'
  | 'done'
  | 'failed'
  | 'cancelled'
  | 'unknown_outcome'
export const QUEUED: JobStatus[] = ['queued', 'preparing', 'ready']

export const FINISHED: JobStatus[] = ['done', 'failed', 'cancelled', 'unknown_outcome']

/** What the web shows of an option on a card of its own (salmon.interaction.Card). */
export interface Card {
  fields: [string, string][]
  /** http:// or https:// only: the server drops any other. */
  link: string | null
  note: string | null
}

/** One answer a prompt accepts (salmon.interaction.Option): `key` is what the CLI would read for it. */
export interface Option {
  key: string
  label: string
  group: string | null
  card: Card | null
  /** Drawn apart, answers at once. */
  action: boolean
  /** Several only: sent on its own. */
  alone: boolean
  empty: boolean
  /** Action only: a second click sends it. */
  danger: boolean
}

/** Our release and the group a question asks about, side by side (salmon.interaction.Comparison). */
export interface Comparison {
  tracker: string
  /** A value a side has none of is "–"; `differs` marks a row that suggests another release, and `reason` says which. */
  rows: { label: string; ours: string; theirs: string; differs: boolean; reason: string }[]
  /** http:// or https:// only: the server drops any other. */
  link: string | null
}

/** The answers a prompt accepts (salmon.interaction.Options, ADR 0006). */
export interface Options {
  items: Option[]
  several: boolean
  free_text: { placeholder: string; ids: boolean } | null
  mark: { prefix: string; label: string } | null
  comparison?: Comparison
}

/** The answer to a prompt with options, and what its default preselects. */
export interface Picked {
  picks: string[]
  texts: string[]
  mark: string | null
}

/** A line of a sheet (salmon.sheet.SheetLine): `edit` is KEY=value, `fixed` is shown only, `label` heads lines. */
export interface SheetLine {
  key: string
  value: string
  kind: 'edit' | 'fixed' | 'label'
}

export interface SheetBlock {
  heading: string
  lines: SheetLine[]
}

/** What an edit's text is written from (#1259): drawn as cards. `common` heads the block every other one shares. */
export interface Sheet {
  notes: string[]
  blocks: SheetBlock[]
  common: string | null
  /** Two keys spelled in another case are one tag (FLAC's Vorbis comments); ID3's are not. */
  keys_ignore_case: boolean
}

/** A line sent back: kept by its place in its block (the server takes it from its own copy), or a key and a value. */
export type EditedLine = { keep: number } | { key: string; value: string }

/** A block sent back, by its place in the sheet; a line left out is removed. */
export interface EditedBlock {
  block: number
  lines: EditedLine[]
}

export interface Question {
  id: string
  kind: 'prompt' | 'confirm' | 'edit' | 'spectrals'
  text: string
  default?: string | boolean | null
  choices?: string[] | null
  initial?: string
  files?: string[]
  tracks?: Record<string, string>
  error?: string | null
  /** A prompt that describes its answers: drawn as buttons, checkboxes or cards, answered with a Picked. */
  options?: Options
  preselected?: Picked
  /** A confirm's yes and no buttons. */
  labels?: [string, string]
  /** A prompt for a secret (a cookie, an API key): asked in a password field. */
  hide_input?: boolean
  /** An edit whose text is written from a sheet: drawn as cards, answered with EditedBlock[] or the text. */
  sheet?: Sheet
  /** False when salmon web's secret filter masks some of the text: only the cards are offered. */
  text_tab?: boolean
}

export interface LogLine {
  n: number
  text: string
  err: boolean
}

/** The step a job is on (salmon.webui.progress): its times, in seconds, are as of `received`. */
export interface Progress {
  label: string
  total: number
  done: number
  /** Files being worked on; null when the step does not know. */
  active: number | null
  percent: number
  elapsed: number
  /** Times faster than the audio plays, for a conversion once a file is done. */
  speed: number | null
  left: number | null
  /** When this browser got it, by its own clock. */
  received: number
}

/** How fast a job made a format, all its files of it together. */
export interface Speed {
  format: string
  files: number
  audio: number
  took: number
  speed: number | null
}

export interface Job {
  id: string
  kind: string
  title: string
  params: Record<string, unknown>
  dry_run: boolean
  assume_defaults: boolean
  status: JobStatus
  created_at: string
  started_at: string | null
  finished_at: string | null
  error: string | null
  result: unknown
  question: Question | null
  spectrals: string[] | null
  progress: Progress | null
  speeds: Speed[]
  log: LogLine[]
}

/** The progress the server sent, stamped with the time it came: `at` for an event kept back since. */
function received(progress: Progress | null, at = Date.now()): Progress | null {
  return progress && { ...progress, received: at }
}

// As many lines as the server keeps.
const LOG_CAP = 5000

/**
 * The jobs, kept up to date by the server's events.
 *
 * Ported from the fork's jobs.svelte.ts (styx-techno, chodeus). The list comes without logs: a job's log is
 * loaded when it is shown, and its lines are numbered, so the lines that arrive meanwhile are neither lost nor
 * doubled. Events missed while disconnected are made up for by loading everything again on reconnecting.
 */
class JobStore {
  jobs = $state<Job[]>([])
  connected = $state(false)
  loadError = $state('')
  private ws: WebSocket | null = null
  private running = false
  private retry: ReturnType<typeof setTimeout> | null = null
  private buffer: any[] | null = null
  private resyncing = false
  private resyncAgain = false
  // The jobs whose whole log is shown.
  private shown = new Set<string>()

  start() {
    if (this.running) return
    this.running = true
    void this.connect()
  }

  /** On logging out: no more reconnecting. */
  stop() {
    this.running = false
    if (this.retry) clearTimeout(this.retry)
    this.ws?.close()
    this.ws = null
    this.jobs = []
    this.shown.clear()
  }

  get(id: string): Job | undefined {
    return this.jobs.find((j) => j.id === id)
  }

  /** Load a job's whole log, now and after each reconnection. */
  async show(id: string) {
    this.shown.add(id)
    await this.loadLog(id)
  }

  hide(id: string) {
    this.shown.delete(id)
  }

  private async connect() {
    if (!this.running) return
    try {
      // A failed websocket says nothing of why: a 401 here sends the browser back to the login.
      await apiGet('/auth')
    } catch {
      this.scheduleReconnect()
      return
    }
    if (!this.running) return
    const ws = new WebSocket(wsUrl())
    this.ws = ws
    ws.onopen = () => {
      this.connected = true
      void this.resync()
    }
    ws.onclose = () => {
      if (this.ws === ws) this.ws = null
      this.connected = false
      this.scheduleReconnect()
    }
    ws.onmessage = (msg) => {
      const event = { ...JSON.parse(msg.data), at: Date.now() }
      if (this.buffer !== null) this.buffer.push(event)
      else this.apply(event)
    }
  }

  private scheduleReconnect() {
    if (!this.running) return
    if (this.retry) clearTimeout(this.retry)
    this.retry = setTimeout(() => void this.connect(), 2000)
  }

  /** Load the list again, then apply the events that came meanwhile. */
  private async resync() {
    if (this.resyncing) {
      this.resyncAgain = true
      return
    }
    this.resyncing = true
    this.buffer = []
    try {
      const { jobs } = await apiGet<{ jobs: Job[] }>('/jobs')
      const known = new Map(this.jobs.map((j) => [j.id, j]))
      this.jobs = jobs.map((j) => ({ ...j, progress: received(j.progress), log: known.get(j.id)?.log ?? [] }))
      this.loadError = ''
    } catch (e) {
      this.loadError = `Could not load the jobs: ${e}`
    } finally {
      const buffered = this.buffer ?? []
      this.buffer = null
      for (const event of buffered) this.apply(event)
      this.resyncing = false
    }
    // Lines may have been missed while disconnected: load the logs on show again.
    for (const job of this.jobs) {
      if (this.shown.has(job.id) || !FINISHED.includes(job.status)) void this.loadLog(job.id)
    }
    if (this.resyncAgain) {
      this.resyncAgain = false
      void this.resync()
    }
  }

  private async loadLog(id: string) {
    try {
      const detail = await apiGet<Job>(`/jobs/${encodeURIComponent(id)}`)
      const job = this.get(id)
      if (!job) return
      const last = detail.log.length ? detail.log[detail.log.length - 1].n : 0
      // Lines that came by the websocket while the log was loading.
      job.log = [...detail.log, ...job.log.filter((line) => line.n > last)]
    } catch {
      // The job was dropped meanwhile, or the connection is down: the next resync loads it again.
    }
  }

  private apply(event: any) {
    const job: Job | undefined = event.job_id ? this.get(event.job_id) : undefined
    switch (event.event) {
      case 'created':
        this.upsert(event.job, event.at)
        break
      case 'finished':
        this.upsert(event.job, event.at)
        break
      case 'status':
        if (job) {
          job.status = event.status
          job.started_at = event.started_at ?? job.started_at
        }
        break
      case 'question':
        if (job) {
          job.question = event.question
          job.status = event.status
        }
        break
      case 'answered':
        if (job && job.question?.id === event.question_id) {
          job.question = null
          job.status = event.status
        }
        break
      case 'spectrals':
        if (job) job.spectrals = event.files
        break
      case 'progress':
        if (job) {
          job.progress = received(event.progress, event.at)
          job.speeds = event.speeds
        }
        break
      case 'log':
        if (job) {
          const last = job.log.length ? job.log[job.log.length - 1].n : 0
          if (event.line.n > last) job.log.push(event.line)
          if (job.log.length > LOG_CAP) job.log.splice(0, job.log.length - LOG_CAP)
        }
        break
    }
  }

  private upsert(sent: Job, at: number) {
    const update = { ...sent, progress: received(sent.progress, at) }
    const index = this.jobs.findIndex((j) => j.id === update.id)
    if (index >= 0) {
      // The events carry no log: keep the one streamed so far.
      this.jobs[index] = { ...update, log: this.jobs[index].log }
    } else {
      this.jobs.unshift({ ...update, log: [] })
    }
  }
}

export const jobStore = new JobStore()
