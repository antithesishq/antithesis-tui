# atui — live terminal dashboard for Antithesis runs

Browse the tenant's runs, or attach straight to a run ID, and watch it fill in: phases and timings, compute hours
against the budget, the container images under test, and property results
streaming in. Select a property to see its sample moments, then jump straight
to the logs up to a moment, search the assertion's evaluations, or `exec` a
command at that moment.

Everything goes through [`snouty`](https://github.com/antithesishq/snouty)
(0.11+), so it uses your existing tenant, API key, profiles and cache.

```sh
uv run atui                   # list of the tenant's runs; enter opens one
uv run atui <run_id>          # straight to a run (esc goes up to the list)
uv run atui --latest          # straight to the most recent run
uv run atui --profile foo     # any of the above with a snouty profile
```

## What it shows, and where the data comes from

| Panel | Source |
| --- | --- |
| Status, launcher, tier, commit, faults | `snouty runs show` (polled every 15s while live) |
| Phases: Queued → Build images → Setup → Testing → Finished | creation time; build-log `[METRICS]`/`[STATUS] ready` markers; the first streamed result or the `setup_complete` event; `completed_at` |
| Setup complete | the SUT's `setup_complete` SDK event, via `snouty runs search 'filter(ev => ev.antithesis_setup)'` |
| Compute hours vs budget | budget = `antithesis.max_compute_hours`. Live value is atui's **estimate**, not the billing rule: wall time since the run's first build-log line × the median compute hours per wall-clock hour of this tenant's runs in `snouty runs usage` over 3 weeks. Replaced by the figure from `snouty runs usage <run>` once it has one. |
| Container images | build-log `Extracted the following images`, `planned_images`/`pulled_images` (digest, cache hit/miss) and `symbol_catalogs` (instrumented language) |
| Runs list | `snouty runs list` (with `--status` per filter) and `snouty runs usage --after <oldest listed run>` |
| Properties | `snouty runs stream` (opened first) merged with `snouty runs properties` (full refresh every 45s, since counts aren't streamed) |

Before data arrives, each panel says what it's waiting for.

## Keys

Runs list (newest first, refreshed every 20s; compute budget shows used / budget hours: actual usage once a run has it, otherwise `~` an estimate made the same way as the dashboard's):

| key | |
| --- | --- |
| enter | open the run's dashboard |
| `a` `l` `c` `x` | all / live (queued or running) / completed / cancelled or incomplete |
| `/` | filter by name, launcher, creator, repo, commit or ID (esc clears) |
| `d` | show or hide debugging sessions (hidden by default: they aren't test runs) |
| `n` | load 50 more runs |
| `r` | refresh now |

Run dashboard (esc: back to the runs list):

| key | |
| --- | --- |
| `a` `p` `f` `e` | filter by status: all / passing / failing / evaluating (pending) |
| `g` | focus the **Parent** list (Always, Sometimes, Reachability, … or category); enter to filter |
| `/` | filter by name (esc clears) |
| enter | open the selected property |
| `b` / `m` | build logs / instrumented modules |
| `w` | copy the run's web URL |
| `r` | refresh now |

Property screen (pick a sample moment first):

| key | |
| --- | --- |
| `l` / enter | `snouty runs logs <run> <hash> <vtime>`: the timeline up to that moment |
| `d` | same, with `--detail` (assertion details, source locations) |
| `f` / `a` | `snouty runs search` for this assertion's failing / all evaluations |
| `x` | `snouty runs exec` at the moment: in this run while it is ready (the moment is warm there); once it has ended, in a ready run you pick, with `--source-run-id` (the moment is rewarmed there unless already warm) |
| `c` | copy the logs command |

Any output screen: `s` saves to `./atui-out/`, `c` copies the snouty command.

## Caveats

- `--max-compute-hours` is a run's budget, setup included (`snouty launch
  --help`). atui shows reported usage against it; if usage is higher, it shows
  the difference without comment.
- `snouty runs usage` has no row for a run until it ends (`snouty runs usage
  --help`), so until then the bar shows atui's estimate, marked `~` and `est.`
  (and `final figure pending` once the run has ended).
- Observed on this tenant (release 67.33), not documented: `starting` is only
  the queue, a test run is `in_progress`/`Ready` from before its build until it
  ends, and `created_at` changes when a run leaves the queue. So atui takes
  testing's start from the first streamed result or the moment its
  `setup_complete` search first finds the event (accurate to ~10s), and keeps
  the earliest `created_at` it saw: attach at launch to get the true queue time.
- atui can only time Setup and Testing separately if it was open when setup
  ended. Otherwise (you opened it later, or the run is finished) Testing is
  measured from the end of the build and says it includes setup time.
- Streaming needs a run created on release 65.3 or later (`snouty runs stream
  --help`); older runs fall back to polling.

## Development

`dev/record.sh <run_id>` saves a finished run's data; `dev/replay.sh <run_id>`
plays it back through atui on an ~80s timeline with a fake snouty, to exercise
the live path without launching a run.
