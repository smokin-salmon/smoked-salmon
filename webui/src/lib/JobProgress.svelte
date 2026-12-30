<script lang="ts">
  import type { Job } from './jobs.svelte'

  let { job }: { job: Job } = $props()

  const step = $derived(job.progress)

  // The server sends the times as they were: between two events, they go on here.
  let now = $state(Date.now())
  $effect(() => {
    if (!step) return
    now = Date.now()
    const timer = setInterval(() => (now = Date.now()), 1000)
    return () => clearInterval(timer)
  })
  const since = $derived(step ? Math.max(0, now - step.received) / 1000 : 0)
  const left = $derived(step?.left == null ? 0 : Math.round(step.left - since))

  function clock(seconds: number): string {
    const whole = Math.round(seconds)
    return `${Math.floor(whole / 60)}:${String(whole % 60).padStart(2, '0')}`
  }

  const files = (count: number) => `${count} file${count === 1 ? '' : 's'}`
</script>

<!-- What the job is doing now, and how fast each conversion it made went (#1310). -->
{#if job.speeds.length}
  <ul class="speeds">
    {#each job.speeds as made (made.format)}
      <li>
        <span class="chip">{made.format}</span>
        {#if made.speed !== null}<strong>{made.speed}x real time</strong>{/if}
        <span class="muted">{clock(made.audio)} of audio in {clock(made.took)}, {files(made.files)}</span>
      </li>
    {/each}
  </ul>
{/if}

{#if step}
  <div class="step">
    <div class="line">
      <strong>{step.label}</strong>
      <strong class="figures">{step.percent}%</strong>
    </div>
    <div
      class="progress"
      role="progressbar"
      aria-label={step.label}
      aria-valuemin="0"
      aria-valuemax="100"
      aria-valuenow={step.percent}
    >
      <div style:width="{step.percent}%"></div>
    </div>
    <div class="line muted small figures">
      <span>
        {step.done} of {files(step.total)}{#if step.active}&nbsp;· {step.active} at once{/if}{#if step.speed !== null}&nbsp;· {step.speed}x
          real time{/if}
      </span>
      <span>{clock(step.elapsed + since)} elapsed{#if left > 0}&nbsp;· about {clock(left)} left{/if}</span>
    </div>
  </div>
{/if}

<style>
  .step {
    margin-top: 0.8rem;
  }
  .line {
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    gap: 0.2rem 1rem;
    overflow-wrap: anywhere;
  }
  .progress {
    margin: 0.35rem 0;
  }
  .small {
    font-size: 0.85rem;
  }
  .figures {
    font-variant-numeric: tabular-nums;
  }
  .speeds {
    list-style: none;
    padding: 0;
    margin: 0.8rem 0 0;
    display: grid;
    gap: 0.45rem;
    font-size: 0.88rem;
  }
  .speeds li {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.2rem 0.6rem;
  }
</style>
