# tokenwaste

A tiny live dashboard for the tokens you burn on AI.

It reads OpenCode's local SQLite database (`opencode.db`) **read-only** and shows,
in real time, how many tokens you have spent: all time, today, and in the current
session — plus a live burn rate, a 60-second sparkline, daily history charts,
model and project breakdowns, an optional daily budget, and a selectable session
list with per-session details.

No dependencies beyond Python 3.10+ (standard library only).

```
$ tokenwaste
 TOKENWASTE   overview  sessions  models  projects  days      1-5 / Tab switch · ? help · q quit

  TOKENS WASTED ON AI                                              2,172,553,072
  input 67.38M · output 7.89M · reasoning 8.64M · cache 2.09B · cost $0.2550
  ────────────────────────────────────────────────────────────────────────────────

  TODAY  ● 13-day streak                          THIS SESSION ● LIVE ⠋
  21.41M tokens · $0.00                           List directory contents
  262 calls · 1.40M fresh · 81.7K/call            opencode/deepseek-v4.1-flash-free · build
  vs yest. same time ▲12% · 7d avg 28.94M/d       1.04M tok · 193.4K fresh · $0.00
  budget  █████████████▋   86% · 3.59M left       ~/Проекты/jff/token
  ────────────────────────────────────────────────────────────────────────────────
  BURN 414.0K tok/min           ▇           █ █  █                        last 60s
  ────────────────────────────────────────────────────────────────────────────────
  LAST 13 DAYS                                     peak 51.20M (12-27) · avg 24.80M/d · streak 13d
                             ▊▊ ██
  ▌▌ ▍▍ ▏▏       ▎▎    ▍▍ ▏▏ ██ ██ ▉▉ ▎▎
  ██ ██ ██ ▉▉ ▉▉ ██ ▍▍ ██ ██ ██ ██ ██ ██
  17 18 19 20 21 22 23 24 25 26 27 28 29
  ────────────────────────────────────────────────────────────────────────────────
  SESSIONS · recent first                                                          tokens     when
  ● List directory contents                                                         1.04M      now
    Live AI token usage tracker                                                     1.62M  10m ago
    Iris–Sodium RenderSectionManager mixin failure                                  1.21M  19m ago
    ...
```

## Usage

```bash
tokenwaste                       # live dashboard (polls every 0.5s)
tokenwaste --tab sessions        # open straight on a specific view
tokenwaste --sort top            # session list sorted by top burners
tokenwaste --budget 30M          # show a daily token budget bar
tokenwaste --days 30             # load 30 days of history instead of 14
tokenwaste --once                # one plain-text snapshot and exit
tokenwaste --json | jq          # one JSON snapshot (for scripts / status bars)
tokenwaste --log usage.jsonl     # also append a JSON line whenever usage changes
tokenwaste --db /path/to/opencode.db
tokenwaste --help
```

`./tokenwaste` in this repo is a symlink to `tokenwaste.py`. It is installed on
`PATH` via a symlink in `~/.local/bin` (`~/.local/bin/tokenwaste`). To re-create
that link elsewhere:

```bash
ln -sf "$PWD/tokenwaste.py" ~/.local/bin/tokenwaste
```

If stdout is not a TTY (pipes, `watch`, scripts) it automatically prints the
plain snapshot instead of starting the live view.

### Live view

| Key | Action |
| --- | --- |
| `1` … `5` / `Tab` / `Shift-Tab` | switch view (see below) |
| `j` / `k`, `↑` / `↓` | move session selection (sessions view) |
| `g` / `G` | jump to first / last session |
| `PgUp` / `PgDn` | scroll the session list by a page |
| `t` | cycle session sort: recent first → top burners → most fresh |
| `r` | refresh immediately |
| `?` | toggle help overlay |
| `q` / `Esc` | quit |

Views:

| View | What it shows |
| --- | --- |
| **overview** | all-time total and breakdown, today vs. same time yesterday, current session, burn rate + 60s sparkline, last-14-days bar chart, session preview |
| **sessions** | full scrollable session table (steps, tokens, fresh, cost, age) with a detail panel for the selected session: id, model, agent, directory, start time, outcome, fresh/cached split, in/out/thinking tokens |
| **models** | usage by model (`provider/model`) with share bars, tokens, fresh tokens, session counts |
| **projects** | usage by project directory (worktree) with share bars |
| **days** | daily history table (`--days` window) with tokens, calls, cost, bars, plus today's 24-hour activity strip |

The view refreshes every `--interval` seconds (default `0.5`). While the model
is generating, a spinner is shown next to `● LIVE`. Completed call usage is
written to the database only when a call finishes, so the dashboard also counts
the **thinking being streamed right now**: for every in-flight assistant call it
estimates reasoning tokens from the reasoning text already stored in
`session_part` (~4 UTF-8 bytes per token). Those amounts are marked `~` and
`estimated` everywhere, update live as the model thinks, and are replaced by the
exact numbers when the call completes. A session counts as live while its busy
marker is newer than its idle marker (and it was touched within the last hour).

Colors use 256-color pairs when available, fall back to 8 basic colors, and can
be turned off with `--no-color`. Narrow/short terminals automatically switch to
a compact layout. Non-UTF-8 locales fall back to ASCII glyphs.

## What is counted

The program only reads; it never modifies the database.

- **Total tokens** = `input + output + reasoning + cache_read + cache_write`
  (sum of OpenCode's per-session `session_v2` aggregates — the same numbers
  OpenCode shows for a session), **plus the estimated thinking tokens of calls
  still in progress**. Completed numbers are exact; live estimates are always
  prefixed with `~`.
- **fresh** = `input + output + reasoning + live thinking` (non-cached tokens).
- **cached** = `cache_read + cache_write`. Cache reads dominate the grand total
  (they still count as processed tokens, and they're the reason the number is
  in the billions).
- **Today** = sum of completed `assistant`/`compaction` calls since local
  midnight (from the per-message records in `session_message`), with a 24-hour
  split and peak hour, plus live thinking for calls started today.
- **vs yesterday** = today's total compared with yesterday up to the same time
  of day (fair while the day is still in progress).
- **7-day avg** = average tokens per day over the previous 7 recorded days.
- **on pace** = projection of today's total from the elapsed part of the day
  (shown after the first ~2 hours).
- **streak** = consecutive days with recorded usage.
- **Burn rate** = tokens from calls completed in the last 60 seconds, plus the
  current live thinking estimate.
- **Cost** = the `cost` field OpenCode stores per session/message (free models
  report `$0.00`).
- **Budget** = optional daily token goal (`--budget` / `$TOKENWASTE_BUDGET`);
  shows a bar, percentage and remaining/over amount for today.
- **Models / Projects** = aggregated from `session_v2` rows (including subagent
  child sessions and live thinking).
- **Sessions** = all rows in `session_v2`, including subagent child sessions
  (marked with `↳`); the compact per-session `tokens` field keeps the exact
  completed count while `tokens_live` adds the live thinking estimate.

It works with current OpenCode databases (`session_v2` + `session_message`
tables, plus `project` for worktree labels). The database defaults to
`$TOKENWASTE_DB` or `~/.local/share/opencode/opencode.db` (respects
`XDG_DATA_HOME`).

## Options

| Option | Meaning |
| --- | --- |
| `--db PATH` | path to `opencode.db` (default `$TOKENWASTE_DB` or `~/.local/share/opencode/opencode.db`) |
| `--once` | print one plain-text snapshot and exit |
| `--json` | print one JSON snapshot and exit |
| `--interval SEC` | poll interval for the live view, min `0.1` (default `0.5`) |
| `--sort recent\|top\|fresh` | session list order (default `recent`) |
| `--tab overview\|sessions\|models\|projects\|days` | view to open in the live dashboard (default `overview`) |
| `--days N` | days of history to load, 1–365 (default `14`) |
| `--budget AMOUNT` | daily token budget, e.g. `30M`, `500K`, `2.5B` (default `$TOKENWASTE_BUDGET`) |
| `--limit N` | sessions shown in plain output (default `12`) |
| `--log FILE` | append a JSON line when usage changes (live view, max once per second) or once with `--once`/`--json` |
| `--no-color` | disable colors in the live view |
| `--version` | print version |

Environment: `TOKENWASTE_DB` (database path), `TOKENWASTE_BUDGET` (daily token
budget, same format as `--budget`).

## Plain and JSON output

`--once` prints everything the dashboard knows: totals, today vs. yesterday,
streak, pace, budget, per-hour sparkline, current session, burn rate, a daily
history block, top models, top projects, and the session list (newest sections
were added in v2.0).

`--json` is backwards compatible with v1 and adds: `version`, `today`
(`fresh`, `cached`, `avg_tokens_per_call`, `yesterday_same_time`,
`delta_pct_vs_yesterday`, `peak_hour`, `hourly`, `pace_projection`),
`yesterday`, `prev7_avg_tokens`, `streak_days`, `budget` (or null), `history`
(`date`, `tokens`, `fresh`, `calls`, `cost_usd`), `by_model`, `by_project`, and
extra session fields (`variant`, `directory`, `calls`, `created_at`,
`outcome`).

Live-thinking additions: top-level `thinking_tokens`, `total_tokens_live`,
`fresh_tokens_live`; `today.thinking_tokens`, `today.tokens_live`,
`today.fresh_live`; per-session `thinking_tokens`, `tokens_live`,
`fresh_live`; and `streaming: true` on in-flight calls. The exact completed
totals remain in `total_tokens`, `today.tokens`, per-session `tokens`, etc.
`today.hourly`, `today.pace_projection`, `budget.used`, `by_model` and
`by_project` include the live thinking estimate, matching what the dashboard
shows (so sums stay equal to `total_tokens_live`).

## Log format

Each `--log` line is one JSON object (`total`, `fresh`, `today` and
`session_tokens` include live thinking; `*_completed` keep the exact counts):

```json
{"ts": "2026-12-29T15:12:02+0300", "epoch": 1798546322.5, "total": 2171574530,
 "total_completed": 2171573000, "thinking_tokens": 1530,
 "fresh": 83721530, "cached": 2087854530, "input": 67280000, "output": 7840000,
 "reasoning": 8600000, "cache_read": 2087854530, "cache_write": 0, "cost": 0.254986,
 "today": 20331530, "today_completed": 20330000, "today_thinking": 1530,
 "today_cost": 0.0, "yesterday_same_time": 18100000,
 "budget_pct": 67.8, "rate_per_min": 498200.0,
 "session_id": "ses_...", "session_title": "Live AI token usage tracker",
 "session_tokens": 1631500, "live": true, "streaming": true}
```

## Files

- `tokenwaste.py` — the whole program (single file)
- `tokenwaste` — symlink to `tokenwaste.py`
- `README.md` — this file
