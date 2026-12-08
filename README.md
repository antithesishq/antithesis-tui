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
| created / build / setup / ended | `created_at` and `completed_at` from `snouty runs show`; build start and ready times from build-log timestamps (first line, `[STATUS] ready`) and the current `[METRICS]` step; the setup timeout from `antithesis.setup_timeout` |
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
- Observed on this tenant (release 67.33), not documented: `created_at`
  changes when a run leaves the queue. atui keeps the earliest value it saw, so
  attach at launch to get the true creation time.
- Streaming needs a run created on release 65.3 or later (`snouty runs stream
  --help`); older runs fall back to polling.

## Development

`dev/record.sh <run_id>` saves a finished run's data; `dev/replay.sh <run_id>`
plays it back through atui on an ~80s timeline with a fake snouty, to exercise
the live path without launching a run.
