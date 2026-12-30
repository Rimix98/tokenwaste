#!/usr/bin/env python3
"""tokenwaste — a live dashboard for the tokens you burn on AI.

It reads OpenCode's local SQLite database (read-only, never writes to it) and
shows in real time how many tokens you have spent: all time, today and in the
current session, plus a burn-rate sparkline, daily history, model/project
breakdowns, an optional daily budget and a per-session list.

Standard library only.  Run ``tokenwaste --help`` for options.
"""

from __future__ import annotations

import argparse
import curses
import datetime as dt
import json
import locale
import os
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

VERSION = "2.0.0"
DB_ENV = "TOKENWASTE_DB"
BUDGET_ENV = "TOKENWASTE_BUDGET"

WINDOW_S = 60                      # burn-rate / sparkline window
BUCKETS = 30                       # sparkline buckets (2s each)
BUCKET_MS = WINDOW_S * 1000 // BUCKETS
WINDOW_MS = WINDOW_S * 1000
DEFAULT_DAYS = 14                  # history window in days
MAX_DAYS = 365
HISTORY_TTL = 5.0                  # cache previous days (seconds)
LIVE_GRACE_MS = 3_600_000          # a "busy" session counts as live for 1h

TABS = ("overview", "sessions", "models", "projects", "days")
SORTS = ("recent", "top", "fresh")
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")

# Filled in by init_locale_and_glyphs()
G = SimpleNamespace()
STYLE = None  # type: ignore[assignment]

SQL_TOK = (
    "COALESCE(json_extract(data,'$.tokens.input'),0)"
    " + COALESCE(json_extract(data,'$.tokens.output'),0)"
    " + COALESCE(json_extract(data,'$.tokens.reasoning'),0)"
    " + COALESCE(json_extract(data,'$.tokens.cache.read'),0)"
    " + COALESCE(json_extract(data,'$.tokens.cache.write'),0)"
)
SQL_FRESH = (
    "(COALESCE(json_extract(data,'$.tokens.input'),0)"
    " + COALESCE(json_extract(data,'$.tokens.output'),0)"
    " + COALESCE(json_extract(data,'$.tokens.reasoning'),0))"
)


class TrackerError(Exception):
    """Friendly error raised when the OpenCode database cannot be read."""


# --------------------------------------------------------------------------- #
#  Data model
# --------------------------------------------------------------------------- #

@dataclass
class Session:
    id: str
    parent_id: str | None
    title: str
    model: str
    provider: str
    agent: str
    cost: float
    input: int
    output: int
    reasoning: int
    cache_read: int
    cache_write: int
    updated_ms: int
    live: bool
    streaming: bool = False
    variant: str = ""
    directory: str = ""
    project_id: str = ""
    created_ms: int = 0
    outcome: str = ""
    calls: int = 0
    thinking_tokens: int = 0     # estimated reasoning tokens streamed by in-flight calls

    @property
    def tokens(self) -> int:
        return self.input + self.output + self.reasoning + self.cache_read + self.cache_write

    @property
    def live_tokens(self) -> int:
        """Completed tokens plus the live thinking estimate."""
        return self.tokens + self.thinking_tokens

    @property
    def fresh(self) -> int:
        return self.input + self.output + self.reasoning

    @property
    def live_fresh(self) -> int:
        return self.fresh + self.thinking_tokens

    @property
    def cached(self) -> int:
        return self.cache_read + self.cache_write

    @property
    def model_display(self) -> str:
        if self.provider and self.model:
            return f"{self.provider}/{self.model}"
        return self.model or self.provider or "unknown model"

    @property
    def model_full(self) -> str:
        # "provider/model" if the provider is known, otherwise provider/model may
        # already be a single string.
        return self.model_display

    @property
    def display_title(self) -> str:
        return (G.arrow if self.parent_id else "") + self.title


@dataclass
class DayStat:
    date: str
    tokens: int = 0
    fresh: int = 0
    calls: int = 0
    cost: float = 0.0


@dataclass
class ModelStat:
    key: str
    sessions: int = 0
    tokens: int = 0
    fresh: int = 0
    cached: int = 0
    cost: float = 0.0


@dataclass
class ProjectStat:
    key: str
    label: str
    sessions: int = 0
    tokens: int = 0
    fresh: int = 0
    cost: float = 0.0


@dataclass
class Snapshot:
    ts: float
    db_path: str
    # all-time totals (canonical: OpenCode's own per-session aggregates)
    total: int = 0
    fresh: int = 0
    cached: int = 0
    input: int = 0
    output: int = 0
    reasoning: int = 0
    cache_read: int = 0
    cache_write: int = 0
    cost: float = 0.0
    # today (from completed assistant/compaction calls)
    today_tokens: int = 0
    today_fresh: int = 0
    today_cached: int = 0
    today_cost: float = 0.0
    today_calls: int = 0
    today_hours: list[int] = field(default_factory=lambda: [0] * 24)
    today_peak_hour: int = -1
    today_pace: int = 0
    # live estimates for calls still in progress (streamed reasoning tokens)
    thinking_tokens: int = 0
    today_thinking: int = 0
    # comparisons and history
    yesterday: DayStat | None = None
    yesterday_hours: list[int] = field(default_factory=lambda: [0] * 24)
    yesterday_same_time: int = 0
    prev7_avg: float = 0.0
    prev7_days: int = 0
    streak_days: int = 0
    days: list[DayStat] = field(default_factory=list)
    # daily budget in tokens (0 = no budget)
    budget: int = 0
    # breakdowns
    models: list[ModelStat] = field(default_factory=list)
    projects: list[ProjectStat] = field(default_factory=list)
    # burn rate
    rate_per_min: float = 0.0
    spark: list[int] = field(default_factory=list)
    # sessions (most recently updated first)
    sessions: list[Session] = field(default_factory=list)
    current: Session | None = None

    @property
    def now_ms(self) -> int:
        return int(self.ts * 1000)

    @property
    def live_total(self) -> int:
        """All-time total including estimated tokens of calls in progress."""
        return self.total + self.thinking_tokens

    @property
    def live_fresh(self) -> int:
        return self.fresh + self.thinking_tokens

    @property
    def live_today_tokens(self) -> int:
        return self.today_tokens + self.today_thinking

    @property
    def live_today_fresh(self) -> int:
        return self.today_fresh + self.today_thinking

    @property
    def budget_pct(self) -> float:
        return (self.live_today_tokens / self.budget) if self.budget > 0 else 0.0


# --------------------------------------------------------------------------- #
#  Reading OpenCode's database
# --------------------------------------------------------------------------- #

def _tokens_of(data: dict) -> tuple[int, int, int, int, int] | None:
    """Return (input, output, reasoning, cache_read, cache_write) or None."""
    tok = data.get("tokens")
    if not isinstance(tok, dict):
        return None
    cache = tok.get("cache") if isinstance(tok.get("cache"), dict) else {}
    try:
        return (
            int(tok.get("input") or 0),
            int(tok.get("output") or 0),
            int(tok.get("reasoning") or 0),
            int(cache.get("read") or 0),
            int(cache.get("write") or 0),
        )
    except (TypeError, ValueError):
        return None


def _clean(text: object) -> str:
    return " ".join(str(text or "").split())


def local_midnight_ms(day: dt.date) -> int:
    return int(time.mktime((day.year, day.month, day.day, 0, 0, 0, 0, 0, -1)) * 1000)


def short_path(path: str) -> str:
    """Replace the home directory prefix with ~ for display."""
    try:
        home = str(Path.home())
    except RuntimeError:
        home = ""
    if home and path == home:
        return "~"
    if home and path.startswith(home + os.sep):
        return "~" + path[len(home):]
    return path


class Tracker:
    """Takes consistent, fresh snapshots of the OpenCode usage database."""

    def __init__(self, db_path: Path, history_days: int = DEFAULT_DAYS, budget: int = 0) -> None:
        self.db_path = db_path.expanduser()
        self.history_days = max(1, min(MAX_DAYS, int(history_days)))
        self.budget = max(0, int(budget))
        self._hist_cache: tuple | None = None

    # -- public ----------------------------------------------------------- #

    def snapshot(self) -> Snapshot:
        path = self.db_path
        if not path.exists():
            raise TrackerError(f"OpenCode database not found: {path}")
        uri = f"{path.resolve().as_uri()}?mode=ro"
        try:
            con = sqlite3.connect(uri, uri=True, timeout=2.0)
        except sqlite3.Error as exc:
            raise TrackerError(f"cannot open {path}: {exc}") from exc
        try:
            con.execute("PRAGMA busy_timeout = 1500")
            con.execute("PRAGMA query_only = ON")
            return self._read(con)
        except sqlite3.Error as exc:
            raise TrackerError(f"database error: {exc}") from exc
        finally:
            con.close()

    # -- internals -------------------------------------------------------- #

    def _history(self, con: sqlite3.Connection, today_d: dt.date, day_start_ms: int) -> tuple[list[DayStat], list[int]]:
        """Per-day stats for the previous days (excluding today) and yesterday's
        token totals by local hour.  Cached briefly since history changes slowly."""
        today_key = today_d.isoformat()
        now_m = time.monotonic()
        if self._hist_cache is not None:
            c_key, c_time, c_prev, c_yhours = self._hist_cache
            if c_key == today_key and now_m - c_time < HISTORY_TTL:
                return c_prev, c_yhours

        span = max(self.history_days, 2)
        first_d = today_d - dt.timedelta(days=span - 1)
        first_ms = local_midnight_ms(first_d)
        cur = con.cursor()
        rows = cur.execute(
            f"""
            SELECT date(time_updated/1000, 'unixepoch', 'localtime') AS day,
                   COUNT(*),
                   SUM({SQL_TOK}),
                   SUM({SQL_FRESH}),
                   SUM(COALESCE(json_extract(data,'$.cost'),0))
            FROM session_message
            WHERE type IN ('assistant', 'compaction')
              AND json_extract(data, '$.tokens') IS NOT NULL
              AND time_created >= ? AND time_updated >= ? AND time_updated < ?
            GROUP BY day
            ORDER BY day
            """,
            (first_ms - 86_400_000, first_ms, day_start_ms),
        ).fetchall()
        by_day = {r[0]: r for r in rows}

        prev: list[DayStat] = []
        for i in range(span - 1):
            d = first_d + dt.timedelta(days=i)
            key = d.isoformat()
            r = by_day.get(key)
            if r:
                prev.append(DayStat(key, int(r[2] or 0), int(r[3] or 0), int(r[1] or 0), float(r[4] or 0)))
            else:
                prev.append(DayStat(key))

        # Yesterday's hourly split, used for a fair "same time yesterday" delta.
        yest_d = today_d - dt.timedelta(days=1)
        yest_start_ms = local_midnight_ms(yest_d)
        yrows = cur.execute(
            f"""
            SELECT CAST(strftime('%H', time_updated/1000, 'unixepoch', 'localtime') AS INTEGER) AS h,
                   SUM({SQL_TOK})
            FROM session_message
            WHERE type IN ('assistant', 'compaction')
              AND json_extract(data, '$.tokens') IS NOT NULL
              AND time_created >= ? AND time_updated >= ? AND time_updated < ?
            GROUP BY h
            """,
            (yest_start_ms - 86_400_000, yest_start_ms, day_start_ms),
        ).fetchall()
        yest_hours = [0] * 24
        for h, toks in yrows:
            if h is not None and 0 <= int(h) < 24:
                yest_hours[int(h)] += int(toks or 0)

        self._hist_cache = (today_key, now_m, prev, yest_hours)
        return prev, yest_hours

    def _read(self, con: sqlite3.Connection) -> Snapshot:
        now = time.time()
        now_ms = int(now * 1000)
        today_d = dt.date.fromtimestamp(now)
        today_key = today_d.isoformat()
        day_start_ms = local_midnight_ms(today_d)
        cur = con.cursor()
        snap = Snapshot(ts=now, db_path=str(self.db_path), spark=[0] * BUCKETS, budget=self.budget)

        # --- sessions: one summary row per session, maintained by OpenCode.
        try:
            rows = cur.execute(
                """
                SELECT s.id, s.parent_id, s.title, s.model, s.agent, s.cost,
                       s.tokens_input, s.tokens_output, s.tokens_reasoning,
                       s.tokens_cache_read, s.tokens_cache_write,
                       s.time_updated, s.time_busy, s.time_idle,
                       s.directory, s.project_id, s.time_created,
                       s.idle_outcome, p.worktree
                FROM session_v2 s
                LEFT JOIN project p ON p.id = s.project_id
                ORDER BY s.time_updated DESC
                """
            ).fetchall()
        except sqlite3.OperationalError as exc:
            raise TrackerError(f"unexpected OpenCode database schema ({exc})") from exc

        try:
            call_rows = cur.execute(
                "SELECT session_id, COUNT(*) FROM session_message "
                "WHERE type = 'assistant' GROUP BY session_id"
            ).fetchall()
            calls_by_session = {str(sid): int(n) for sid, n in call_rows}
        except sqlite3.OperationalError:
            calls_by_session = {}

        sessions: list[Session] = []
        for row in rows:
            (sid, parent_id, title, model, agent, cost,
             ti, to, tr, tcr, tcw, tupd, tbusy, tidle,
             directory, project_id, tcreated, outcome, worktree) = row
            provider = model_id = variant = ""
            if model:
                try:
                    mj = json.loads(model)
                except (ValueError, TypeError):
                    mj = None
                if isinstance(mj, dict):
                    provider = _clean(mj.get("providerID"))
                    model_id = _clean(mj.get("id"))
                    variant = _clean(mj.get("variant"))
                    if variant == "default":
                        variant = ""
                else:
                    model_id = _clean(model)
            tupd_i = int(tupd or 0)
            # A session is live when its last busy marker is newer than its last
            # idle marker (and it has been touched recently, so crashed sessions
            # don't stay "live" forever).
            live = (
                tbusy is not None
                and (tidle is None or int(tbusy) > int(tidle))
                and tupd_i > 0
                and now_ms - tupd_i < LIVE_GRACE_MS
            )
            directory = _clean(worktree) or _clean(directory)
            if len(directory) > 1:
                directory = directory.rstrip("/")
            sessions.append(
                Session(
                    id=str(sid),
                    parent_id=str(parent_id) if parent_id else None,
                    title=_clean(title) or "(untitled)",
                    model=model_id,
                    provider=provider,
                    agent=_clean(agent),
                    cost=float(cost or 0),
                    input=int(ti or 0),
                    output=int(to or 0),
                    reasoning=int(tr or 0),
                    cache_read=int(tcr or 0),
                    cache_write=int(tcw or 0),
                    updated_ms=tupd_i,
                    live=live,
                    variant=variant,
                    directory=directory,
                    project_id=_clean(project_id),
                    created_ms=int(tcreated or 0),
                    outcome=_clean(outcome),
                    calls=calls_by_session.get(str(sid), 0),
                )
            )
        snap.sessions = sessions
        snap.input = sum(s.input for s in sessions)
        snap.output = sum(s.output for s in sessions)
        snap.reasoning = sum(s.reasoning for s in sessions)
        snap.cache_read = sum(s.cache_read for s in sessions)
        snap.cache_write = sum(s.cache_write for s in sessions)
        snap.fresh = snap.input + snap.output + snap.reasoning
        snap.cached = snap.cache_read + snap.cache_write
        snap.total = snap.fresh + snap.cached
        snap.cost = sum(s.cost for s in sessions)

        # --- in-flight calls: count the thinking that is streaming right now.
        # The per-message token usage is only written once a call completes, so
        # estimate it from the reasoning text streamed into session_part so far
        # (~4 UTF-8 bytes per token, the same estimate OpenCode-ish tokenizers
        # average for English).  These numbers are estimates and are marked as
        # such everywhere; they are replaced by exact numbers on completion.
        pending_msgs = cur.execute(
            """
            SELECT id, session_id, time_created FROM session_message
            WHERE type = 'assistant' AND time_created >= ?
              AND json_extract(data, '$.tokens') IS NULL
              AND json_extract(data, '$.finish') IS NULL
            """,
            (now_ms - 600_000,),
        ).fetchall()
        by_id = {s.id: s for s in sessions}
        today_thinking = 0
        try:
            for mid, sid, tcreated in pending_msgs:
                s = by_id.get(str(sid))
                if s is None:
                    continue
                s.streaming = True
                row = cur.execute(
                    """
                    SELECT COALESCE(SUM(LENGTH(CAST(COALESCE(json_extract(data,'$.text'),'') AS BLOB))), 0)
                    FROM session_part
                    WHERE message_id = ? AND type = 'reasoning'
                    """,
                    (mid,),
                ).fetchone()
                nbytes = int(row[0] or 0) if row else 0
                est = (nbytes + 3) // 4 if nbytes > 0 else 0
                if est:
                    s.thinking_tokens += est
                    if int(tcreated or 0) >= day_start_ms:
                        today_thinking += est
        except sqlite3.OperationalError:
            # Older databases may not have session_part; streaming still works.
            pass
        snap.thinking_tokens = sum(s.thinking_tokens for s in sessions)
        snap.today_thinking = today_thinking

        # --- history for previous days (cached) and yesterday's hourly totals.
        prev_days, yest_hours = self._history(con, today_d, day_start_ms)
        snap.yesterday_hours = list(yest_hours)

        # --- today's usage: sum completed model calls from local midnight.
        # A call can start before midnight and finish after it, so look back a day.
        today_rows = cur.execute(
            """
            SELECT time_updated, data FROM session_message
            WHERE type IN ('assistant', 'compaction') AND time_created >= ?
            """,
            (day_start_ms - 86_400_000,),
        ).fetchall()
        t_in = t_out = t_reason = t_cr = t_cw = 0
        today_cost = 0.0
        today_calls = 0
        hours = [0] * 24
        for tupd, data in today_rows:
            if tupd is None or tupd < day_start_ms:
                continue
            try:
                msg = json.loads(data)
            except (ValueError, TypeError):
                continue
            if not isinstance(msg, dict):
                continue
            tk = _tokens_of(msg)
            if tk is None:
                continue
            t_in += tk[0]
            t_out += tk[1]
            t_reason += tk[2]
            t_cr += tk[3]
            t_cw += tk[4]
            try:
                today_cost += float(msg.get("cost") or 0)
            except (TypeError, ValueError):
                pass
            today_calls += 1
            hour = time.localtime(int(tupd) / 1000).tm_hour
            if 0 <= hour < 24:
                hours[hour] += sum(tk)
        snap.today_fresh = t_in + t_out + t_reason
        snap.today_cached = t_cr + t_cw
        snap.today_tokens = snap.today_fresh + snap.today_cached
        snap.today_cost = today_cost
        snap.today_calls = today_calls
        # Fold the live thinking estimate into the current hour.
        if snap.today_thinking:
            now_hour = time.localtime(now).tm_hour
            if 0 <= now_hour < 24:
                hours[now_hour] += snap.today_thinking
        snap.today_hours = hours
        if any(hours):
            peak = max(range(24), key=lambda h: hours[h])
            snap.today_peak_hour = peak if hours[peak] > 0 else -1

        today_day = DayStat(today_key, snap.live_today_tokens, snap.live_today_fresh, snap.today_calls, today_cost)
        all_days = prev_days + [today_day]
        # Trim empty days before the first recorded activity, then cap to the
        # requested history window.
        first_nonzero = next((i for i, d in enumerate(all_days) if d.tokens > 0), len(all_days))
        trimmed = all_days[first_nonzero:] if first_nonzero < len(all_days) else all_days[-1:]
        snap.days = trimmed[-self.history_days:]
        prev_trimmed = snap.days[:-1]
        snap.yesterday = prev_days[-1] if prev_days else None

        last7 = prev_trimmed[-7:]
        snap.prev7_days = len(last7)
        snap.prev7_avg = (sum(d.tokens for d in last7) / len(last7)) if last7 else 0.0

        # Streak of consecutive days with any usage (today may still be at 0).
        days = snap.days
        i = len(days) - 1
        if i >= 0 and days[i].tokens <= 0:
            i -= 1
        streak = 0
        while i >= 0 and days[i].tokens > 0:
            streak += 1
            i -= 1
        snap.streak_days = streak

        # Yesterday up to the same time of day (for a fair delta).
        elapsed_h = max(0.0, (now_ms - day_start_ms) / 3_600_000.0)
        if elapsed_h >= 24.0:
            same = sum(yest_hours)
        else:
            full = int(elapsed_h)
            frac = elapsed_h - full
            same = sum(yest_hours[:full]) + yest_hours[full] * frac
        snap.yesterday_same_time = int(round(same))

        # Simple projection of where today is heading (skip the first hours).
        frac_day = min(1.0, max(0.0, (now_ms - day_start_ms) / 86_400_000.0))
        if frac_day >= 0.08 and snap.live_today_tokens > 0:
            snap.today_pace = int(snap.live_today_tokens / frac_day)

        # --- burn rate + sparkline: calls completed during the last 60s.
        # Started up to 10 minutes ago is enough of a margin (long generations).
        recent_rows = cur.execute(
            """
            SELECT time_updated, data FROM session_message
            WHERE type IN ('assistant', 'compaction') AND time_created >= ?
            """,
            (now_ms - 600_000,),
        ).fetchall()
        win_start = now_ms - WINDOW_MS
        recent_total = 0
        for tupd, data in recent_rows:
            if tupd is None or tupd < win_start or tupd > now_ms + 5_000:
                continue
            try:
                msg = json.loads(data)
            except (ValueError, TypeError):
                continue
            if not isinstance(msg, dict):
                continue
            tk = _tokens_of(msg)
            if tk is None:
                continue
            tok = sum(tk)
            recent_total += tok
            ago_ms = max(0, now_ms - tupd)
            idx = BUCKETS - 1 - int(ago_ms // BUCKET_MS)
            idx = min(BUCKETS - 1, max(0, idx))
            snap.spark[idx] += tok
        # Live thinking counts toward the current bucket and burn rate too.
        if snap.thinking_tokens:
            recent_total += snap.thinking_tokens
            snap.spark[BUCKETS - 1] += snap.thinking_tokens
        snap.rate_per_min = recent_total * 60.0 / WINDOW_S

        # --- current session: the busy one, else the most recently active.
        live_sessions = [s for s in sessions if s.live]
        current = live_sessions[0] if live_sessions else (sessions[0] if sessions else None)
        snap.current = current

        # --- per-model and per-project breakdowns (from session aggregates).
        models: dict[str, ModelStat] = {}
        projects: dict[str, ProjectStat] = {}
        for s in sessions:
            mk = s.model_display
            m = models.get(mk)
            if m is None:
                m = models[mk] = ModelStat(mk)
            m.sessions += 1
            m.tokens += s.live_tokens
            m.fresh += s.live_fresh
            m.cached += s.cached
            m.cost += s.cost

            pk = s.directory or "(unknown)"
            p = projects.get(pk)
            if p is None:
                p = projects[pk] = ProjectStat(pk, short_path(pk))
            p.sessions += 1
            p.tokens += s.live_tokens
            p.fresh += s.live_fresh
            p.cost += s.cost
        snap.models = sorted(models.values(), key=lambda m: m.tokens, reverse=True)
        snap.projects = sorted(projects.values(), key=lambda p: p.tokens, reverse=True)

        return snap


# --------------------------------------------------------------------------- #
#  Formatting helpers
# --------------------------------------------------------------------------- #

def init_locale_and_glyphs() -> None:
    """Pick UTF-8 box drawing glyphs when the terminal can show them."""
    global G
    try:
        locale.setlocale(locale.LC_ALL, "")
    except locale.Error:
        pass
    enc = (locale.getpreferredencoding(False) or sys.getdefaultencoding() or "").lower()
    utf8 = "utf" in enc
    if utf8:
        G.glyphs = {
            "rule": "─", "live": "●", "idle": "○", "cur": "›", "arrow": "↳ ",
            "sep": "·", "dash": "—", "spark": " ▁▂▃▄▅▆▇█", "spin": "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏",
            "block": "█", "part": " ▏▎▍▌▋▊▉", "ell": "…", "ellchar": "…",
            "up": "▲", "down": "▼",
        }
    else:
        G.glyphs = {
            "rule": "-", "live": "*", "idle": "o", "cur": ">", "arrow": "-> ",
            "sep": "-", "dash": "-", "spark": " .:-=+*#%", "spin": "|/-\\",
            "block": "#", "part": "", "ell": "...", "ellchar": "...",
            "up": "^", "down": "v",
        }
    for key, value in G.glyphs.items():
        setattr(G, key, value)
    G.spark_zero = G.sep


def short(n: float) -> str:
    """Compact token count: 2.17B, 67.24M, 133.2K, 512."""
    n = float(n or 0)
    if abs(n) >= 999_950_000:
        return f"{n / 1e9:.2f}B"
    if abs(n) >= 999_950:
        return f"{n / 1e6:.2f}M"
    if abs(n) >= 999.5:
        return f"{n / 1e3:.1f}K"
    return f"{int(round(n)):,}"


def fmt_cost(c: float) -> str:
    c = float(c or 0)
    if c == 0:
        return "$0.00"
    if abs(c) >= 1:
        return f"${c:,.2f}"
    return f"${c:.4f}"


def fmt_rate(rate: float) -> str:
    return "0 tok/min" if rate < 1 else f"{short(rate)} tok/min"


def fmt_delta(today: float, yesterday: float) -> str:
    """Percent change with an arrow, e.g. ▲12% / ▼37% / ±0% / new."""
    if yesterday <= 0:
        return "new" if today > 0 else G.dash
    pct = (today - yesterday) * 100.0 / yesterday
    if abs(pct) < 0.5:
        return "±0%"
    return f"{G.up if pct > 0 else G.down}{abs(pct):.0f}%"


def fmt_clock(ms: int) -> str:
    if not ms:
        return G.dash
    return time.strftime("%H:%M", time.localtime(ms / 1000))


def ago(updated_ms: int, now_ms: int) -> str:
    sec = max(0, now_ms - updated_ms) // 1000
    if sec < 5:
        return "now"
    if sec < 60:
        return f"{sec}s ago"
    if sec < 3600:
        return f"{sec // 60}m ago"
    if sec < 86400:
        return f"{sec // 3600}h ago"
    return f"{sec // 86400}d ago"


def clip(text: str, width: int) -> str:
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    ell = G.ellchar
    if width <= len(ell):
        return ell[:width]
    return text[: width - len(ell)] + ell


def clip_path(text: str, width: int) -> str:
    """Clip a path from the left so the most specific part stays visible."""
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    ell = G.ell
    if width <= len(ell):
        return clip(text, width)
    return ell + text[-(width - len(ell)):]


def sparkline(values: list[int]) -> str:
    hi = max(values) if values else 0
    if hi <= 0:
        return G.spark_zero * len(values)
    levels = len(G.spark) - 1
    out = []
    for v in values:
        if v <= 0:
            out.append(G.spark[0])
        else:
            out.append(G.spark[max(1, min(levels, int(round(v / hi * levels))))])
    return "".join(out)


def hbar(frac: float, width: int) -> str:
    """Horizontal bar made of block glyphs, e.g. ██████▋   ."""
    if width <= 0:
        return ""
    frac = 0.0 if frac < 0 else (1.0 if frac > 1 else frac)
    filled = frac * width
    full = int(filled)
    rem = filled - full
    if full >= width:
        return G.block * width
    out = G.block * full
    if rem >= 0.0625 and G.part:
        out += G.part[min(7, int(rem * 8))]
    return out.ljust(width)[:width]


def grad_index(frac: float) -> int:
    if frac <= 0.15:
        return 0
    if frac <= 0.35:
        return 1
    if frac <= 0.55:
        return 2
    if frac <= 0.80:
        return 3
    return 4


def iso_local(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(ts))


def sort_label(sort_mode: str) -> str:
    return {"top": "top burners", "fresh": "most fresh"}.get(sort_mode, "recent first")


def fit_parts(parts: list[str], sep: str, width: int) -> str:
    """Join as many leading parts as fit into width (drops trailing ones)."""
    out = [p for p in parts if p]
    while len(out) > 1 and len(sep.join(out)) > width:
        out.pop()
    return sep.join(out)


def ordered_sessions(snap: Snapshot, sort_mode: str) -> list[Session]:
    if sort_mode == "top":
        return sorted(snap.sessions, key=lambda s: s.live_tokens, reverse=True)
    if sort_mode == "fresh":
        return sorted(snap.sessions, key=lambda s: (s.live_fresh, s.live_tokens), reverse=True)
    return snap.sessions


def parse_budget(value: str) -> int:
    """Parse a token budget like '30M', '2.5b', '750K' or '20000000'."""
    s = str(value).strip().replace("_", "").replace(",", "").replace(" ", "")
    if not s:
        raise ValueError("empty amount")
    mult = 1.0
    suffix = s[-1].upper()
    if suffix in ("K", "M", "B", "T"):
        mult = {"K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12}[suffix]
        s = s[:-1]
    amount = float(s)
    if amount < 0:
        raise ValueError("negative amount")
    return int(round(amount * mult))


def budget_text(snap: Snapshot) -> str:
    used, limit = snap.live_today_tokens, snap.budget
    pct = snap.budget_pct * 100
    if used >= limit:
        return f"{short(used)} / {short(limit)} ({pct:.0f}%) — over by {short(used - limit)}"
    return f"{short(used)} / {short(limit)} ({pct:.0f}%) · {short(limit - used)} left"


# --------------------------------------------------------------------------- #
#  Plain text / JSON / log output
# --------------------------------------------------------------------------- #

def render_plain(snap: Snapshot, sort_mode: str = "recent", limit: int = 12) -> str:
    lines: list[str] = []
    lines.append("tokenwaste — live AI token burn (OpenCode)")
    lines.append(f"db: {snap.db_path}")
    lines.append(time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(snap.ts)))
    lines.append("")
    lines.append(f"TOTAL WASTED    {snap.live_total:,} tokens")
    lines.append(f"  input         {snap.input:>15,}")
    lines.append(f"  output        {snap.output:>15,}")
    lines.append(f"  reasoning     {snap.reasoning:>15,}")
    if snap.thinking_tokens:
        lines.append(f"  thinking      {snap.thinking_tokens:>15,}  (in progress, estimated)")
    lines.append(f"  cache read    {snap.cache_read:>15,}")
    lines.append(f"  cache write   {snap.cache_write:>15,}")
    lines.append(f"  fresh         {snap.live_fresh:>15,}  (input + output + reasoning + thinking)")
    lines.append(f"  cached        {snap.cached:>15,}  (cache read + cache write)")
    lines.append(f"  cost          {fmt_cost(snap.cost):>15}")
    lines.append(f"  sessions      {len(snap.sessions):>15,}")
    lines.append("")
    lines.append(
        f"TODAY           {snap.live_today_tokens:,} tokens ({fmt_cost(snap.today_cost)}), {snap.today_calls} calls"
    )
    avg = snap.live_today_tokens / snap.today_calls if snap.today_calls else 0
    lines.append(f"  fresh         {snap.live_today_fresh:>15,}  (cached {snap.today_cached:,})")
    if snap.today_thinking:
        lines.append(f"  thinking      {snap.today_thinking:>15,}  (in progress, estimated)")
    lines.append(f"  avg / call    {avg:>15,.0f}")
    delta = fmt_delta(snap.live_today_tokens, snap.yesterday_same_time)
    ytxt = f"{snap.yesterday_same_time:,} tokens" if snap.yesterday_same_time else "no data"
    lines.append(f"  vs yesterday  {delta:>15}  (same time yesterday: {ytxt})")
    if snap.prev7_days:
        day_word = "day" if snap.prev7_days == 1 else "days"
        lines.append(f"  7-day avg     {snap.prev7_avg:>15,.0f}  tokens/day over {snap.prev7_days} {day_word}")
    if snap.today_peak_hour >= 0:
        lines.append(
            f"  peak hour     {snap.today_peak_hour:02d}:00 ({snap.today_hours[snap.today_peak_hour]:,} tokens)"
        )
    if snap.today_pace:
        lines.append(f"  on pace for   {snap.today_pace:>15,}  tokens today")
    if snap.streak_days:
        day_word = "day" if snap.streak_days == 1 else "days"
        lines.append(f"  streak        {snap.streak_days:>15,}  {day_word} with usage")
    if snap.budget:
        lines.append(f"  budget        {budget_text(snap)}")
    if any(snap.today_hours):
        lines.append(f"  by hour       {sparkline(snap.today_hours)}   (00 → 23)")
    cur = snap.current
    if cur is not None:
        badge = "LIVE" if cur.live else "idle"
        if cur.streaming:
            badge += ", thinking"
        extra = f" (+ ~{cur.thinking_tokens:,} thinking)" if cur.thinking_tokens else ""
        lines.append(f"SESSION         [{badge}] {cur.title} — {cur.live_tokens:,} tokens{extra}, {fmt_cost(cur.cost)}")
        lines.append(f"                {cur.model_display} {G.sep} {cur.agent or '?'} {G.sep} {cur.id}")
        if cur.directory:
            lines.append(f"                {short_path(cur.directory)}")
    lines.append(f"BURN            {fmt_rate(snap.rate_per_min)} (last {WINDOW_S}s)")
    lines.append("")

    if snap.days:
        lines.append(f"LAST {len(snap.days)} DAY{'S' if len(snap.days) != 1 else ''}")
        hi = max(d.tokens for d in snap.days)
        for d in snap.days:
            bar = hbar(d.tokens / hi, 16) if hi > 0 else " " * 16
            lines.append(
                f"  {d.date}  {bar}  {short(d.tokens):>8}  {d.calls:>4} calls  {fmt_cost(d.cost)}"
            )
        lines.append("")

    if snap.models:
        lines.append("TOP MODELS")
        total = max(1, snap.live_total)
        for m in snap.models[:8]:
            frac = m.tokens / total
            bar = hbar(frac, 12)
            lines.append(
                f"  {clip(m.key, 38).ljust(38)}  {bar} {frac * 100:5.1f}%  {short(m.tokens):>9}  {m.sessions:>3} sess  {fmt_cost(m.cost)}"
            )
        lines.append("")

    if snap.projects:
        lines.append("PROJECTS")
        total = max(1, snap.live_total)
        for p in snap.projects[:8]:
            frac = p.tokens / total
            bar = hbar(frac, 12)
            lines.append(
                f"  {clip_path(p.label, 38).ljust(38)}  {bar} {frac * 100:5.1f}%  {short(p.tokens):>9}  {p.sessions:>3} sess"
            )
        lines.append("")

    lines.append("SESSIONS (" + sort_label(sort_mode) + ")")
    shown = ordered_sessions(snap, sort_mode)[: max(0, limit)]
    for s in shown:
        if s.live:
            marker = G.live
        elif s is cur:
            marker = G.cur
        else:
            marker = " "
        title = clip(s.display_title, 46).ljust(46)
        lines.append(
            f"  {marker} {title} {short(s.live_tokens):>9}  {short(s.live_fresh):>8} fresh  {fmt_cost(s.cost):>8}  {ago(s.updated_ms, snap.now_ms):>8}"
        )
    if not shown:
        lines.append("  (no sessions yet)")
    return "\n".join(lines)


def session_dict(s: Session) -> dict:
    return {
        "id": s.id,
        "parent_id": s.parent_id,
        "title": s.title,
        "provider": s.provider,
        "model": s.model,
        "variant": s.variant or None,
        "agent": s.agent,
        "directory": s.directory,
        "tokens": s.tokens,
        "tokens_live": s.live_tokens,
        "thinking_tokens": s.thinking_tokens,
        "fresh": s.fresh,
        "fresh_live": s.live_fresh,
        "cached": s.cached,
        "input": s.input,
        "output": s.output,
        "reasoning": s.reasoning,
        "cache_read": s.cache_read,
        "cache_write": s.cache_write,
        "cost_usd": round(s.cost, 6),
        "calls": s.calls,
        "created_at": iso_local(s.created_ms / 1000) if s.created_ms else None,
        "updated_at": iso_local(s.updated_ms / 1000) if s.updated_ms else None,
        "outcome": s.outcome or None,
        "live": s.live,
        "streaming": s.streaming,
    }


def snapshot_dict(snap: Snapshot) -> dict:
    delta_pct = None
    if snap.yesterday_same_time > 0:
        delta_pct = round((snap.live_today_tokens - snap.yesterday_same_time) * 100.0 / snap.yesterday_same_time, 1)
    return {
        "version": VERSION,
        "time": iso_local(snap.ts),
        "epoch": round(snap.ts, 3),
        "db": snap.db_path,
        "total_tokens": snap.total,
        "total_tokens_live": snap.live_total,
        "thinking_tokens": snap.thinking_tokens,
        "fresh_tokens": snap.fresh,
        "fresh_tokens_live": snap.live_fresh,
        "cached_tokens": snap.cached,
        "input": snap.input,
        "output": snap.output,
        "reasoning": snap.reasoning,
        "cache_read": snap.cache_read,
        "cache_write": snap.cache_write,
        "cost_usd": round(snap.cost, 6),
        "today": {
            "tokens": snap.today_tokens,
            "tokens_live": snap.live_today_tokens,
            "fresh": snap.today_fresh,
            "fresh_live": snap.live_today_fresh,
            "thinking_tokens": snap.today_thinking,
            "cached": snap.today_cached,
            "cost_usd": round(snap.today_cost, 6),
            "calls": snap.today_calls,
            "avg_tokens_per_call": round(snap.live_today_tokens / snap.today_calls, 1) if snap.today_calls else 0,
            "yesterday_same_time": snap.yesterday_same_time,
            "delta_pct_vs_yesterday": delta_pct,
            "peak_hour": snap.today_peak_hour if snap.today_peak_hour >= 0 else None,
            "hourly": snap.today_hours,
            "pace_projection": snap.today_pace or None,
        },
        "yesterday": {
            "tokens": snap.yesterday.tokens if snap.yesterday else 0,
            "fresh": snap.yesterday.fresh if snap.yesterday else 0,
            "calls": snap.yesterday.calls if snap.yesterday else 0,
            "cost_usd": round(snap.yesterday.cost, 6) if snap.yesterday else 0.0,
        },
        "prev7_avg_tokens": round(snap.prev7_avg, 1),
        "streak_days": snap.streak_days,
        "budget": {
            "limit": snap.budget,
            "used": snap.live_today_tokens,
            "pct": round(snap.budget_pct * 100, 1),
            "remaining": snap.budget - snap.live_today_tokens,
        } if snap.budget else None,
        "burn_rate_per_min": round(snap.rate_per_min, 1),
        "sparkline": snap.spark,
        "history": [
            {
                "date": d.date,
                "tokens": d.tokens,
                "fresh": d.fresh,
                "calls": d.calls,
                "cost_usd": round(d.cost, 6),
            }
            for d in snap.days
        ],
        "by_model": [
            {
                "model": m.key,
                "sessions": m.sessions,
                "tokens": m.tokens,
                "fresh": m.fresh,
                "cached": m.cached,
                "cost_usd": round(m.cost, 6),
            }
            for m in snap.models
        ],
        "by_project": [
            {
                "project": p.key,
                "label": p.label,
                "sessions": p.sessions,
                "tokens": p.tokens,
                "fresh": p.fresh,
                "cost_usd": round(p.cost, 6),
            }
            for p in snap.projects
        ],
        "current_session": session_dict(snap.current) if snap.current else None,
        "sessions": [session_dict(s) for s in snap.sessions],
    }


def log_record(snap: Snapshot) -> dict:
    cur = snap.current
    return {
        "ts": iso_local(snap.ts),
        "epoch": round(snap.ts, 3),
        "total": snap.live_total,
        "total_completed": snap.total,
        "thinking_tokens": snap.thinking_tokens,
        "fresh": snap.live_fresh,
        "cached": snap.cached,
        "input": snap.input,
        "output": snap.output,
        "reasoning": snap.reasoning,
        "cache_read": snap.cache_read,
        "cache_write": snap.cache_write,
        "cost": round(snap.cost, 6),
        "today": snap.live_today_tokens,
        "today_completed": snap.today_tokens,
        "today_thinking": snap.today_thinking,
        "today_cost": round(snap.today_cost, 6),
        "yesterday_same_time": snap.yesterday_same_time,
        "budget_pct": round(snap.budget_pct * 100, 1) if snap.budget else None,
        "rate_per_min": round(snap.rate_per_min, 1),
        "session_id": cur.id if cur else None,
        "session_title": cur.title if cur else None,
        "session_tokens": cur.live_tokens if cur else None,
        "live": bool(cur and cur.live),
        "streaming": bool(cur and cur.streaming),
    }


def append_log(path: str, snap: Snapshot) -> None:
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(log_record(snap), ensure_ascii=False) + "\n")


# --------------------------------------------------------------------------- #
#  TUI
# --------------------------------------------------------------------------- #

class Style:
    """Curses attributes with 256-color, 8-color and no-color fallbacks."""

    def __init__(self, use_color: bool = True) -> None:
        self.color = False
        self.color256 = False
        self.pids: dict[str, int] = {}
        self.extra: dict[str, int] = {
            "title": curses.A_BOLD,
            "live": curses.A_BOLD,
            "num": curses.A_BOLD,
            "accent": 0,
            "dim": curses.A_DIM,
            "bold": curses.A_BOLD,
            "plain": 0,
            "head": curses.A_REVERSE | curses.A_BOLD,
            "head_brand": curses.A_REVERSE | curses.A_BOLD,
            "head_active": curses.A_BOLD | curses.A_UNDERLINE,
            "head_dim": curses.A_REVERSE,
            "selected": curses.A_REVERSE,
            "ok": curses.A_BOLD,
            "hot": curses.A_BOLD,
            "warn": curses.A_BOLD,
            "grad0": 0, "grad1": 0, "grad2": 0, "grad3": curses.A_BOLD, "grad4": curses.A_BOLD,
        }
        if not use_color:
            return
        try:
            if not curses.has_colors():
                return
            curses.start_color()
            try:
                curses.use_default_colors()
                default_bg = -1
            except curses.error:
                default_bg = curses.COLOR_BLACK
            self.color256 = getattr(curses, "COLORS", 8) >= 256
            if self.color256:
                pairs = {
                    "title": (51, default_bg), "live": (114, default_bg),
                    "num": (220, default_bg), "accent": (141, default_bg),
                    "dim": (244, default_bg), "hot": (203, default_bg),
                    "warn": (215, default_bg), "ok": (114, default_bg),
                    "grad0": (25, default_bg), "grad1": (39, default_bg),
                    "grad2": (79, default_bg), "grad3": (220, default_bg),
                    "grad4": (203, default_bg),
                    "head": (255, 24), "head_brand": (51, 24),
                    "head_active": (16, 51), "head_dim": (110, 24),
                    "selected": (255, 238),
                }
                # With real colors the palette does the work; drop reverse/dim hacks.
                self.extra.update({
                    "dim": 0, "head": 0, "head_brand": curses.A_BOLD,
                    "head_active": curses.A_BOLD, "head_dim": 0, "selected": 0,
                    "grad0": 0, "grad1": 0, "grad2": 0, "grad3": 0, "grad4": 0,
                })
            else:
                pairs = {
                    "title": (curses.COLOR_CYAN, default_bg),
                    "live": (curses.COLOR_GREEN, default_bg),
                    "num": (curses.COLOR_YELLOW, default_bg),
                    "accent": (curses.COLOR_MAGENTA, default_bg),
                    "hot": (curses.COLOR_RED, default_bg),
                    "warn": (curses.COLOR_YELLOW, default_bg),
                    "ok": (curses.COLOR_GREEN, default_bg),
                    "grad0": (curses.COLOR_BLUE, default_bg),
                    "grad1": (curses.COLOR_CYAN, default_bg),
                    "grad2": (curses.COLOR_GREEN, default_bg),
                    "grad3": (curses.COLOR_YELLOW, default_bg),
                    "grad4": (curses.COLOR_RED, default_bg),
                }
            pair_limit = getattr(curses, "COLOR_PAIRS", 64)
            for pid, (name, (fg, bg)) in enumerate(pairs.items(), start=1):
                if pid >= pair_limit:
                    break
                curses.init_pair(pid, fg, bg)
                self.pids[name] = pid
            self.color = True
        except curses.error:
            self.color = False

    def __call__(self, name: str) -> int:
        attr = self.extra.get(name, 0)
        if self.color and name in self.pids:
            attr |= curses.color_pair(self.pids[name])
        return attr

    def grad(self, frac: float) -> int:
        return self(f"grad{grad_index(frac)}")


def put(scr, y: int, x: int, text: object, attr: int = 0, maxw: int | None = None) -> None:
    """Safely draw clipped text; never scrolls or wraps."""
    h, w = scr.getmaxyx()
    if y < 0 or y >= h or x < 0:
        return
    avail = w - x
    if y == h - 1:
        avail -= 1  # avoid writing the bottom-right cell / last column
    if maxw is not None:
        avail = min(avail, maxw)
    if avail <= 0:
        return
    text = str(text)
    if not text:
        return
    try:
        scr.addnstr(y, x, text, avail, attr)
    except (curses.error, UnicodeEncodeError):
        pass


def put_right(scr, y: int, x_end: int, text: object, attr: int = 0) -> None:
    """Right-align text so it ends just before column x_end."""
    text = str(text)
    h, w = scr.getmaxyx()
    x_end = min(x_end, w - 1 if y == h - 1 else w)
    if x_end <= 0:
        return
    if len(text) > x_end:
        text = text[-x_end:]
    x = max(0, x_end - len(text))
    put(scr, y, x, text, attr, maxw=x_end - x)


def put_sparkline(scr, y: int, x: int, values: list[int], width: int | None = None) -> None:
    """Draw a sparkline colored by bucket intensity."""
    if width is not None:
        values = values[-width:]
    hi = max(values) if values else 0
    levels = len(G.spark) - 1
    for i, v in enumerate(values):
        if v <= 0:
            put(scr, y, x + i, G.spark[0], STYLE("dim"))
        else:
            frac = v / hi if hi else 0.0
            idx = max(1, min(levels, int(round(frac * levels))))
            put(scr, y, x + i, G.spark[idx], STYLE.grad(frac))


def draw_header(scr, active: str) -> None:
    st = STYLE
    h, w = scr.getmaxyx()
    sep = f" {G.sep} "
    try:
        scr.addnstr(0, 0, " " * (w - 1), w - 1, st("head"))
    except curses.error:
        pass
    x = 1
    put(scr, 0, x, "TOKENWASTE", st("head_brand"))
    x += len("TOKENWASTE") + 2
    hint = f"{G.cur} {active}{sep}? help{sep}q quit"
    if w >= 92:
        hint = f"1-5 / Tab switch{sep}? help{sep}q quit"
    room = w - len(hint) - 4
    if w >= 92:
        for tab in TABS:
            label = f" {tab} "
            if x + len(label) > room:
                break
            put(scr, 0, x, label, st("head_active") if tab == active else st("head"))
            x += len(label)
    else:
        label = f" {active} "
        if x + len(label) <= room:
            put(scr, 0, x, label, st("head_active"))
    put_right(scr, 0, w - 1, f" {hint} ", st("head_dim"))


def draw_footer(scr, snap: Snapshot, right_text: str | None = None) -> None:
    st = STYLE
    h, w = scr.getmaxyx()
    sep = f" {G.sep} "
    left = f"{len(snap.sessions)} sessions{sep}{short_path(snap.db_path)}"
    rt = right_text or f"v{VERSION}"
    put(scr, h - 1, 2, clip(left, max(0, w - len(rt) - 6)), st("dim"))
    put_right(scr, h - 1, w - 2, rt, st("dim"))


def draw_history_chart(scr, snap: Snapshot, y: int, w: int, height: int = 3) -> int:
    st = STYLE
    right = w - 2
    sep = f" {G.sep} "
    max_cells = max(1, (right - 2) // 3)
    days = snap.days[-min(14, max_cells):]
    if not days:
        return y
    put(scr, y, 2, f"LAST {len(days)} DAY{'S' if len(days) != 1 else ''}", st("title"))
    hi = max(d.tokens for d in days)
    best = max(days, key=lambda d: d.tokens)
    avg = sum(d.tokens for d in days) / len(days)
    if hi > 0:
        info = f"peak {short(best.tokens)} ({best.date[5:]}){sep}avg {short(avg)}/d"
        if snap.streak_days >= 2:
            info += f"{sep}streak {snap.streak_days}d"
        put_right(scr, y, right, info, st("dim"))
    y += 1
    n = len(days)
    step = 3
    cell_w = 2
    levels = height * 8
    for r in range(height):
        for i, d in enumerate(days):
            frac = (d.tokens / hi) if hi > 0 else 0.0
            scaled = int(round(frac * levels))
            remaining = scaled - (height - 1 - r) * 8
            if remaining >= 8:
                ch = G.block * cell_w
            elif remaining > 0 and G.part:
                ch = G.part[min(7, remaining)] * cell_w
            else:
                continue
            put(scr, y + r, 2 + i * step, ch, STYLE.grad(frac))
    y += height
    for i, d in enumerate(days):
        dd = d.date[8:10]
        is_today = i == n - 1
        put(scr, y, 2 + i * step, dd, st("accent") if is_today else st("dim"))
    return y + 1


def draw_overview(scr, snap: Snapshot, state: "UIState", spinner: str) -> None:
    st = STYLE
    h, w = scr.getmaxyx()
    right = w - 2
    sep = f" {G.sep} "
    y = 2

    # ---- headline: all-time total
    put(scr, y, 2, "TOKENS WASTED ON AI", st("title"))
    put_right(scr, y, right, f"{snap.live_total:,}", st("num"))
    y += 1
    thinking = snap.thinking_tokens
    if w >= 92:
        reason_txt = f"reasoning {short(snap.reasoning)}" + (f" +~{short(thinking)}" if thinking else "")
        parts = [
            f"input {short(snap.input)}",
            f"output {short(snap.output)}",
            reason_txt,
            f"cache {short(snap.cached)}",
            f"cost {fmt_cost(snap.cost)}",
        ]
    else:
        reason_txt = f"think {short(snap.reasoning)}" + (f"+~{short(thinking)}" if thinking else "")
        parts = [
            f"in {short(snap.input)}",
            f"out {short(snap.output)}",
            reason_txt,
            f"cache {short(snap.cached)}",
            fmt_cost(snap.cost),
        ]
    put(scr, y, 2, fit_parts(parts, sep, w - 4), st("dim"), maxw=w - 4)
    y += 1
    put(scr, y, 2, G.rule * (w - 4), st("dim"), maxw=w - 4)

    # ---- today | this session
    cur = snap.current
    y += 2
    col2 = max(40, int(w * 0.5))
    if col2 > w - 32:
        col2 = max(w // 2, 34)
    left_w = col2 - 4
    right_w = max(10, w - col2 - 2)

    put(scr, y, 2, "TODAY", st("title"))
    if snap.streak_days >= 2:
        put(scr, y, 9, f"{G.live} {snap.streak_days}-day streak", st("accent"), maxw=max(0, left_w - 7))
    put(scr, y, col2, "THIS SESSION", st("title"))
    if cur is not None:
        badge = (G.live + " LIVE") if cur.live else (G.idle + " idle")
        if cur.streaming:
            badge += " " + spinner
        if cur.thinking_tokens:
            badge += " thinking"
        put(scr, y, col2 + 13, badge, st("live") if (cur.live or cur.streaming) else st("dim"), maxw=max(0, right_w - 13))
    else:
        put(scr, y, col2 + 13, "no session", st("dim"), maxw=max(0, right_w - 13))

    put(
        scr, y + 1, 2,
        f"{short(snap.live_today_tokens)} tokens{sep}{fmt_cost(snap.today_cost)}",
        st("num"), maxw=left_w,
    )
    if cur is not None:
        put(scr, y + 1, col2, clip(cur.display_title, right_w), st("bold"), maxw=right_w)

    avg = snap.live_today_tokens / snap.today_calls if snap.today_calls else 0
    today_parts = [f"{snap.today_calls} calls", f"{short(snap.live_today_fresh)} fresh"]
    if snap.today_thinking:
        today_parts.append(f"thinking ~{short(snap.today_thinking)}")
    today_parts.append(f"{short(avg)}/call")
    put(scr, y + 2, 2, fit_parts(today_parts, sep, left_w), st("dim"), maxw=left_w)
    if cur is not None:
        model = cur.model_full + (f":{cur.variant}" if cur.variant else "")
        put(scr, y + 2, col2, clip(fit_parts([model, cur.agent], sep, right_w), right_w), st("dim"), maxw=right_w)

    delta = fmt_delta(snap.live_today_tokens, snap.yesterday_same_time)
    if left_w >= 44:
        delta_txt = f"vs yest. same time {delta}"
        avg_txt = f"7d avg {short(snap.prev7_avg)}/d" if snap.prev7_days else "no 7d history"
    else:
        delta_txt = f"vs yest {delta}"
        avg_txt = f"7d {short(snap.prev7_avg)}/d" if snap.prev7_days else ""
    put(scr, y + 3, 2, fit_parts([delta_txt, avg_txt], sep, left_w), st("dim"), maxw=left_w)
    if cur is not None:
        meta_parts = [f"{short(cur.live_tokens)} tok"]
        if cur.thinking_tokens:
            meta_parts.append(f"~{short(cur.thinking_tokens)} thinking")
        meta_parts += [f"{short(cur.live_fresh)} fresh", fmt_cost(cur.cost)]
        put(scr, y + 3, col2, fit_parts(meta_parts, sep, right_w), st("dim"), maxw=right_w)

    if snap.budget:
        pct = snap.budget_pct
        bar_x = 9
        bar_w = max(6, min(16, left_w - 28))
        bar = hbar(pct, bar_w)
        attr = st("hot") if pct >= 1 else (st("warn") if pct >= 0.7 else st("ok"))
        put(scr, y + 4, 2, "budget", st("dim"))
        put(scr, y + 4, bar_x, bar, attr, maxw=bar_w)
        if pct >= 1:
            info = f"{pct * 100:.0f}%{sep}over {short(snap.live_today_tokens - snap.budget)}"
        else:
            info = f"{pct * 100:.0f}%{sep}{short(snap.budget - snap.live_today_tokens)} left"
        ix = bar_x + bar_w + 2
        put(scr, y + 4, ix, info, attr if pct >= 0.7 else st("dim"), maxw=max(0, left_w + 2 - ix))
    else:
        bits = []
        if snap.today_pace:
            bits.append(f"on pace {short(snap.today_pace)}")
        if snap.today_peak_hour >= 0:
            bits.append(f"peak {snap.today_peak_hour:02d}:00")
        if bits:
            put(scr, y + 4, 2, fit_parts(bits, sep, left_w), st("dim"), maxw=left_w)
    if cur is not None:
        place = clip_path(short_path(cur.directory), right_w) if cur.directory else cur.id
        put(scr, y + 4, col2, place, st("dim"), maxw=right_w)

    # ---- burn rate
    y += 5
    put(scr, y, 2, G.rule * (w - 4), st("dim"), maxw=w - 4)
    y += 1
    put(scr, y, 2, "BURN", st("title"))
    rate_text = fmt_rate(snap.rate_per_min)
    put(scr, y, 7, rate_text, st("num"))
    sx = 7 + len(rate_text) + 2
    tail = "last 60s"
    max_spark = right - sx - len(tail) - 2
    if max_spark > 0:
        put_sparkline(scr, y, sx, snap.spark, max_spark)
        put_right(scr, y, right, tail, st("dim"))
    y += 1
    put(scr, y, 2, G.rule * (w - 4), st("dim"), maxw=w - 4)

    # ---- history: full bar chart when there is room, else a one-liner
    y += 1
    if y + 5 + 1 + 1 + 4 <= h - 1:
        y = draw_history_chart(scr, snap, y, w, height=3)
    else:
        days = snap.days[-14:]
        if len(days) >= 2:
            put(scr, y, 2, f"LAST {len(days)} DAYS", st("title"))
            vals = [d.tokens for d in days]
            sx = 17
            avail = right - sx - 20
            if avail > 4:
                put_sparkline(scr, y, sx, vals, avail)
            put_right(scr, y, right, f"today {short(snap.live_today_tokens)}", st("dim"))
            y += 1
    put(scr, y, 2, G.rule * (w - 4), st("dim"), maxw=w - 4)

    # ---- session preview
    y += 1
    when_end = right
    tok_end = when_end - 9
    title_x = 4
    title_w = max(8, tok_end - 10 - title_x)
    label = "SESSIONS" + sep + sort_label(state.sort_mode)
    put(scr, y, 2, label, st("title"), maxw=w - 24)
    put_right(scr, y, tok_end, "tokens", st("dim"))
    put_right(scr, y, when_end, "when", st("dim"))
    y += 1
    room = max(0, h - 1 - y)
    shown = ordered_sessions(snap, state.sort_mode)[:room]
    for s in shown:
        if s.streaming:
            marker, mark_attr = spinner, st("live")
        elif s.live:
            marker, mark_attr = G.live, st("live")
        elif s is cur:
            marker, mark_attr = G.cur, st("dim")
        else:
            marker, mark_attr = " ", 0
        row_attr = st("bold") if s is cur else 0
        put(scr, y, 2, marker, mark_attr)
        put(scr, y, title_x, clip(s.display_title, title_w), row_attr, maxw=title_w)
        put_right(scr, y, tok_end, short(s.live_tokens), row_attr)
        put_right(scr, y, when_end, ago(s.updated_ms, snap.now_ms), st("live") if s.live else st("dim"))
        y += 1
    if not shown and room > 0:
        put(scr, y, 4, "no sessions recorded yet — start using OpenCode", st("dim"))


def _row_attr(attr: int, selected: bool) -> int:
    if not selected:
        return attr
    base = STYLE("selected")
    if attr & curses.A_BOLD:
        base |= curses.A_BOLD
    return base


def draw_sessions(scr, snap: Snapshot, state: "UIState", spinner: str) -> None:
    st = STYLE
    h, w = scr.getmaxyx()
    right = w - 2
    sep = f" {G.sep} "
    ordered = ordered_sessions(snap, state.sort_mode)
    total = len(ordered)
    if total == 0:
        put(scr, 3, 2, "SESSIONS", st("title"))
        put(scr, 5, 2, "no sessions recorded yet — start using OpenCode", st("dim"))
        state.page = 1
        draw_footer(scr, snap)
        return
    state.sel = max(0, min(state.sel, total - 1))

    y = 2
    when_end = right
    cost_end = when_end - 9
    fresh_end = cost_end - 9
    tok_end = fresh_end - 9
    calls_end = tok_end - 8
    title_x = 4
    title_w = max(10, calls_end - 8 - title_x)
    if w >= 96:
        label = f"SESSIONS{sep}{total}{sep}{sort_label(state.sort_mode)} (t)"
    else:
        label = f"SESSIONS{sep}{total}{sep}{state.sort_mode}"
    put(scr, y, 2, clip(label, max(0, calls_end - 8 - 2)), st("title"), maxw=max(0, calls_end - 8 - 2))
    put_right(scr, y, calls_end, "steps", st("dim"))
    put_right(scr, y, tok_end, "tokens", st("dim"))
    put_right(scr, y, fresh_end, "fresh", st("dim"))
    put_right(scr, y, cost_end, "cost", st("dim"))
    put_right(scr, y, when_end, "when", st("dim"))
    y += 1
    put(scr, y, 2, G.rule * (w - 4), st("dim"), maxw=w - 4)
    y += 1
    list_top = y
    detail_sep_y = h - 5
    list_bottom = detail_sep_y - 1
    vis = max(1, list_bottom - list_top + 1)
    state.page = vis
    top = max(0, min(state.sel - vis + 1, total - vis))
    if state.sel < top:
        top = state.sel
    if state.sel >= top + vis:
        top = state.sel - vis + 1

    for row_i in range(vis):
        idx = top + row_i
        if idx >= total:
            break
        s = ordered[idx]
        yy = list_top + row_i
        selected = idx == state.sel
        if selected:
            try:
                scr.addnstr(yy, 1, " " * (w - 2), w - 2, st("selected"))
            except curses.error:
                pass
        if s.streaming:
            marker, mark_attr = spinner, st("live")
        elif s.live:
            marker, mark_attr = G.live, st("live")
        elif s is snap.current:
            marker, mark_attr = G.cur, st("dim")
        else:
            marker, mark_attr = " ", 0
        row_attr = st("bold") if s is snap.current else 0
        put(scr, yy, 2, marker, _row_attr(mark_attr, selected))
        put(scr, yy, title_x, clip(s.display_title, title_w), _row_attr(row_attr, selected), maxw=title_w)
        put_right(scr, yy, calls_end, str(s.calls), _row_attr(st("dim"), selected))
        put_right(scr, yy, tok_end, short(s.live_tokens), _row_attr(row_attr, selected))
        put_right(scr, yy, fresh_end, short(s.live_fresh), _row_attr(st("dim"), selected))
        put_right(scr, yy, cost_end, fmt_cost(s.cost) if s.cost else G.dash, _row_attr(0 if s.cost else st("dim"), selected))
        put_right(scr, yy, when_end, ago(s.updated_ms, snap.now_ms), _row_attr(st("live") if s.live else st("dim"), selected))

    # ---- detail panel for the selected session
    put(scr, detail_sep_y, 2, G.rule * (w - 4), st("dim"), maxw=w - 4)
    s = ordered[state.sel]
    y0 = detail_sep_y + 1
    model = s.model_full + (f":{s.variant}" if s.variant else "")
    line1 = f"{G.cur} {s.id}{sep}{model}{sep}{s.agent or '?'}{sep}{s.calls} steps"
    put(scr, y0, 2, clip(line1, w - 4), st("bold"), maxw=w - 4)
    outcome = s.outcome or G.dash
    line2 = (f"{short_path(s.directory) if s.directory else '?'}{sep}"
             f"started {fmt_clock(s.created_ms)}{sep}updated {ago(s.updated_ms, snap.now_ms)}{sep}outcome {outcome}")
    put(scr, y0 + 1, 2, clip(line2, w - 4), st("dim"), maxw=w - 4)
    ratio = (s.live_fresh / s.live_tokens * 100) if s.live_tokens else 0.0
    think_live = f" (+~{short(s.thinking_tokens)} thinking)" if s.thinking_tokens else ""
    line3 = (f"fresh {short(s.live_fresh)} ({ratio:.1f}%){sep}cached {short(s.cached)}{sep}"
             f"in {short(s.input)}{sep}out {short(s.output)}{sep}think {short(s.reasoning)}{think_live}{sep}cost {fmt_cost(s.cost)}")
    put(scr, y0 + 2, 2, clip(line3, w - 4), st("dim"), maxw=w - 4)
    draw_footer(scr, snap, f"{state.sel + 1}/{total}{sep}v{VERSION}")


def draw_share_table(scr, snap: Snapshot, title: str, items: list[tuple[str, int, int, int, float]], kind: str) -> None:
    st = STYLE
    h, w = scr.getmaxyx()
    right = w - 2
    sep = f" {G.sep} "
    y = 2
    put(scr, y, 2, title, st("title"))
    plural = "models" if kind == "model" else "projects"
    sub = f"{len(items)} {plural}{sep}{short(snap.live_total)} tokens{sep}{len(snap.sessions)} sessions"
    put(scr, y, 2 + len(title) + 2, sub, st("dim"), maxw=max(0, w - 4 - len(title) - 2))
    y += 1
    put(scr, y, 2, G.rule * (w - 4), st("dim"), maxw=w - 4)
    y += 1

    sess_end = right
    fresh_end = sess_end - 7
    tok_end = fresh_end - 9
    share_end = tok_end - 10
    bar_end = share_end - 7
    bar_w = min(18, max(8, w // 8))
    bar_x = bar_end - bar_w
    name_x = 2
    name_w = max(8, bar_x - 2 - name_x)
    put(scr, y, name_x, "MODEL" if kind == "model" else "PROJECT", st("dim"))
    put_right(scr, y, share_end, "share", st("dim"))
    put_right(scr, y, tok_end, "tokens", st("dim"))
    put_right(scr, y, fresh_end, "fresh", st("dim"))
    put_right(scr, y, sess_end, "sess", st("dim"))
    y += 1
    put(scr, y, 2, G.rule * (w - 4), st("dim"), maxw=w - 4)
    y += 1

    room = max(0, h - 1 - y)
    if not items:
        if room > 0:
            put(scr, y, 2, f"no {kind} data yet", st("dim"))
        return
    total = max(1, snap.live_total)
    for label, tokens, fresh, nsess, cost in items[:room]:
        frac = tokens / total
        shown = clip_path(label, name_w) if kind == "project" else clip(label, name_w)
        put(scr, y, name_x, shown, st("bold"), maxw=name_w)
        if frac > 0:
            put(scr, y, bar_x, hbar(frac, bar_w), STYLE.grad(frac), maxw=bar_w)
        put_right(scr, y, share_end, f"{frac * 100:.1f}%", st("dim"))
        put_right(scr, y, tok_end, short(tokens), st("num"))
        put_right(scr, y, fresh_end, short(fresh), st("dim"))
        put_right(scr, y, sess_end, str(nsess), st("dim"))
        y += 1


def draw_models(scr, snap: Snapshot, state: "UIState") -> None:
    items = [(m.key, m.tokens, m.fresh, m.sessions, m.cost) for m in snap.models]
    draw_share_table(scr, snap, "MODELS", items, "model")


def draw_projects(scr, snap: Snapshot, state: "UIState") -> None:
    items = [(p.label, p.tokens, p.fresh, p.sessions, p.cost) for p in snap.projects]
    draw_share_table(scr, snap, "PROJECTS", items, "project")


def draw_days(scr, snap: Snapshot, state: "UIState") -> None:
    st = STYLE
    h, w = scr.getmaxyx()
    right = w - 2
    sep = f" {G.sep} "
    days = snap.days
    y = 2
    put(scr, y, 2, "HISTORY", st("title"))
    if days:
        best = max(days, key=lambda d: d.tokens)
        total_range = sum(d.tokens for d in days)
        info = (f"last {len(days)}d{sep}{short(total_range)}{sep}"
                f"best {short(best.tokens)} on {best.date[5:]}{sep}streak {snap.streak_days}d")
        put(scr, y, 11, clip(info, max(0, w - 15)), st("dim"), maxw=max(0, w - 15))
    y += 1

    put(scr, y, 2, "TODAY BY HOUR", st("title"))
    sx = 18
    tail = f"peak {snap.today_peak_hour:02d}:00{sep}{short(snap.today_hours[snap.today_peak_hour])}" if snap.today_peak_hour >= 0 else "no calls today yet"
    avail = max(0, min(24, right - sx - len(tail) - 3))
    if avail > 0 and any(snap.today_hours):
        put_sparkline(scr, y, sx, snap.today_hours[:avail])
    put_right(scr, y, right, tail, st("dim"))
    y += 1
    put(scr, y, 2, G.rule * (w - 4), st("dim"), maxw=w - 4)
    y += 1

    cost_end = right
    calls_end = cost_end - 9
    tok_end = calls_end - 8
    bar_x = 18
    bar_w = max(8, tok_end - 9 - bar_x)
    put(scr, y, 2, "DATE", st("dim"))
    put_right(scr, y, tok_end, "tokens", st("dim"))
    put_right(scr, y, calls_end, "calls", st("dim"))
    put_right(scr, y, cost_end, "cost", st("dim"))
    y += 1
    put(scr, y, 2, G.rule * (w - 4), st("dim"), maxw=w - 4)
    y += 1

    room = max(0, h - 1 - y)
    if not days or room <= 0:
        return
    hi = max(d.tokens for d in days)
    today_key = days[-1].date
    shown = list(reversed(days))[:room]
    for d in shown:
        is_today = d.date == today_key
        try:
            wd = WEEKDAYS[dt.date.fromisoformat(d.date).weekday()]
        except ValueError:
            wd = "???"
        put(scr, y, 2, f"{d.date} {wd}", st("accent") if is_today else st("dim"))
        frac = (d.tokens / hi) if hi > 0 else 0.0
        if frac > 0:
            put(scr, y, bar_x, hbar(frac, bar_w), STYLE.grad(frac), maxw=bar_w)
        put_right(scr, y, tok_end, short(d.tokens), st("num") if is_today else st("bold"))
        put_right(scr, y, calls_end, str(d.calls), st("dim"))
        put_right(scr, y, cost_end, fmt_cost(d.cost) if d.cost else G.dash, st("dim") if not d.cost else 0)
        y += 1


def draw_help(scr) -> None:
    st = STYLE
    h, w = scr.getmaxyx()
    rows = [
        ("KEYS", None),
        ("", None),
        ("1 .. 5  /  Tab", "switch view: overview, sessions, models, projects, days"),
        ("j / k, ↑ / ↓", "move session selection (sessions view)"),
        ("g / G", "jump to first / last session"),
        ("PgUp / PgDn", "scroll the session list by a page"),
        ("t", "cycle session sort: recent first → top burners → most fresh"),
        ("r", "refresh now"),
        ("?", "toggle this help"),
        ("q / Esc", "quit"),
        ("", None),
        ("WHAT IS COUNTED", None),
        ("", None),
        ("total", "input + output + reasoning + cache_read + cache_write"),
        ("fresh", "input + output + reasoning (non-cached)"),
        ("cached", "cache_read + cache_write"),
        ("today", "completed model calls since local midnight"),
        ("burn", "tokens from calls completed in the last 60 seconds"),
        ("budget", "--budget 30M or $TOKENWASTE_BUDGET sets a daily token goal"),
    ]
    y = 2
    for left, right in rows:
        if y >= h - 1:
            break
        if right is None:
            if left:
                put(scr, y, 2, left, st("title"))
            y += 1
            continue
        put(scr, y, 2, left.ljust(18), st("accent"))
        put(scr, y, 22, clip(right, max(0, w - 24)), 0, maxw=max(0, w - 24))
        y += 1


@dataclass
class UIState:
    tab: str = "overview"
    sort_mode: str = "recent"
    sel: int = 0
    help: bool = False
    page: int = 10


def draw_compact(scr, snap: Snapshot, state: UIState, spinner: str) -> None:
    st = STYLE
    h, w = scr.getmaxyx()
    sep = f" {G.sep} "
    cur = snap.current

    def row(y: int, left: str = "", right: str = "", lattr: int = 0, rattr: int = 0) -> None:
        if y < 0 or y >= h:
            return
        if right:
            rw = len(right)
            put(scr, y, 1, left, lattr, maxw=max(0, w - 2 - rw - 1))
            put_right(scr, y, w - 1, right, rattr)
        else:
            put(scr, y, 1, left, lattr, maxw=w - 2)

    row(0, "TOKENWASTE", "q quit", st("title"), st("dim"))
    if h > 1:
        row(1, "TOKENS WASTED", f"{short(snap.live_total)} tok", st("title"), st("num"))
    if h > 2:
        d = fmt_delta(snap.live_today_tokens, snap.yesterday_same_time)
        row(2, f"today {short(snap.live_today_tokens)} tok{sep}{fmt_cost(snap.today_cost)}{sep}{d} vs yest.", "", st("dim"))
    y = 3
    if cur is not None and h > y:
        badge = (G.live + " LIVE") if cur.live else (G.idle + " idle")
        if cur.streaming:
            badge += " " + spinner
        if cur.thinking_tokens:
            badge += " thinking"
        put(scr, y, 1, badge, st("live") if (cur.live or cur.streaming) else st("dim"))
        tw = max(1, w - len(badge) - 4)
        put(scr, y, 1 + len(badge) + 1, clip(cur.display_title, tw), st("bold"), maxw=tw)
        y += 1
    if cur is not None and h > y:
        cur_parts = [f"{short(cur.live_tokens)} tok"]
        if cur.thinking_tokens:
            cur_parts.append(f"~{short(cur.thinking_tokens)} thinking")
        cur_parts += [f"{short(cur.live_fresh)} fresh", fmt_cost(cur.cost)]
        row(y, sep.join(cur_parts), "", st("dim"))
        y += 1
    if h > y:
        rate_text = fmt_rate(snap.rate_per_min)
        put(scr, y, 1, "BURN", st("title"))
        put(scr, y, 6, rate_text, st("num"))
        sx = 6 + len(rate_text) + 2
        avail = w - 2 - sx
        if avail > 2:
            put_sparkline(scr, y, sx, snap.spark, avail)
        y += 1
    if h > y + 1:
        for s in ordered_sessions(snap, state.sort_mode):
            if y >= h - 1:
                break
            marker = spinner if s.streaming else (G.live if s.live else (G.cur if s is cur else " "))
            rw = 16
            put(scr, y, 1, marker, st("live") if s.live else st("dim"))
            tw = max(1, w - rw - 6)
            put(scr, y, 3, clip(s.display_title, tw), st("bold") if s is cur else 0, maxw=tw)
            put_right(scr, y, w - 2, short(s.live_tokens), st("bold") if s is cur else 0)
            y += 1


def draw_error(scr, msg: str) -> None:
    h, w = scr.getmaxyx()
    put(scr, max(0, h // 2 - 2), 2, "TOKENWASTE", STYLE("title"))
    put(scr, max(0, h // 2), 2, msg, STYLE("bold"), maxw=w - 4)
    put(scr, max(0, h // 2) + 1, 2, "retrying… (q to quit)", STYLE("dim"), maxw=w - 4)


def draw_full(scr, snap: Snapshot, state: UIState, spinner: str) -> None:
    draw_header(scr, state.tab)
    if state.help:
        draw_help(scr)
        draw_footer(scr, snap)
        return
    if state.tab == "sessions":
        draw_sessions(scr, snap, state, spinner)
        return
    if state.tab == "models":
        draw_models(scr, snap, state)
    elif state.tab == "projects":
        draw_projects(scr, snap, state)
    elif state.tab == "days":
        draw_days(scr, snap, state)
    else:
        draw_overview(scr, snap, state, spinner)
    draw_footer(scr, snap)


def draw(scr, snap: Snapshot | None, state: UIState, spinner: str, err: str | None) -> None:
    scr.erase()
    h, w = scr.getmaxyx()
    if snap is None:
        draw_error(scr, err or "no data yet")
    elif h < 24 or w < 72:
        draw_compact(scr, snap, state, spinner)
    else:
        draw_full(scr, snap, state, spinner)
    scr.noutrefresh()
    curses.doupdate()


def wait_key(scr, interval: float) -> str | None:
    deadline = time.monotonic() + interval
    while True:
        ch = scr.getch()
        if ch != -1:
            if ch in (ord("q"), ord("Q")):
                return "quit"
            if ch == 27:
                return "escape"
            if ch == ord("?"):
                return "help"
            if ch in (ord("t"), ord("T")):
                return "sort"
            if ch in (ord("r"), ord("R")):
                return "refresh"
            if ch == 9:
                return "next_tab"
            if ch == getattr(curses, "KEY_BTAB", -999):
                return "prev_tab"
            if ord("1") <= ch <= ord("5"):
                return f"tab:{ch - ord('1')}"
            if ch in (ord("j"), curses.KEY_DOWN):
                return "down"
            if ch in (ord("k"), curses.KEY_UP):
                return "up"
            if ch == curses.KEY_NPAGE:
                return "pgdn"
            if ch == curses.KEY_PPAGE:
                return "pgup"
            if ch in (ord("g"), curses.KEY_HOME):
                return "home"
            if ch in (ord("G"), curses.KEY_END):
                return "end"
            if ch == curses.KEY_RESIZE:
                return "resize"
            continue
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.03)


def tui_main(
    tracker: Tracker,
    interval: float,
    state: UIState,
    log_path: str | None,
    use_color: bool = True,
) -> None:
    global STYLE

    def _run(scr) -> None:
        global STYLE
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        scr.nodelay(True)
        scr.keypad(True)
        STYLE = Style(use_color)

        logf = open(log_path, "a", encoding="utf-8") if log_path else None
        last_sig = None
        last_log = 0.0
        snap: Snapshot | None = None
        err: str | None = None
        try:
            while True:
                try:
                    snap = tracker.snapshot()
                    err = None
                    if logf is not None:
                        cur_id = snap.current.id if snap.current else None
                        sig = (snap.live_total, snap.live_today_tokens, cur_id,
                               bool(snap.current and snap.current.live),
                               snap.thinking_tokens)
                        now_m = time.monotonic()
                        if sig != last_sig and now_m - last_log >= 1.0:
                            logf.write(json.dumps(log_record(snap), ensure_ascii=False) + "\n")
                            logf.flush()
                            last_sig, last_log = sig, now_m
                except TrackerError as exc:
                    err = str(exc)

                spinner = G.spin[int(time.time() * 10) % len(G.spin)]
                draw(scr, snap, state, spinner, err)

                key = wait_key(scr, interval)
                if key is None or key in ("refresh", "resize"):
                    continue
                if key == "quit":
                    break
                if state.help:
                    if key in ("escape", "help"):
                        state.help = False
                    elif key.startswith("tab:"):
                        idx = int(key[4:])
                        if 0 <= idx < len(TABS):
                            state.help = False
                            state.tab = TABS[idx]
                    continue
                if key == "help":
                    state.help = True
                elif key == "escape":
                    break
                elif key == "sort":
                    if state.sort_mode in SORTS:
                        state.sort_mode = SORTS[(SORTS.index(state.sort_mode) + 1) % len(SORTS)]
                    else:
                        state.sort_mode = SORTS[0]
                    state.sel = 0
                elif key.startswith("tab:"):
                    idx = int(key[4:])
                    if 0 <= idx < len(TABS):
                        state.tab = TABS[idx]
                elif key == "next_tab":
                    state.tab = TABS[(TABS.index(state.tab) + 1) % len(TABS)]
                elif key == "prev_tab":
                    state.tab = TABS[(TABS.index(state.tab) - 1) % len(TABS)]
                elif key in ("down", "up", "pgdn", "pgup", "home", "end"):
                    if state.tab == "sessions" and snap is not None:
                        n = len(snap.sessions)
                        if n:
                            if key == "down":
                                state.sel += 1
                            elif key == "up":
                                state.sel -= 1
                            elif key == "pgdn":
                                state.sel += max(1, state.page)
                            elif key == "pgup":
                                state.sel -= max(1, state.page)
                            elif key == "home":
                                state.sel = 0
                            elif key == "end":
                                state.sel = n - 1
                            state.sel = max(0, min(state.sel, n - 1))
        finally:
            if logf is not None:
                logf.close()

    curses.wrapper(_run)


# --------------------------------------------------------------------------- #
#  CLI
# --------------------------------------------------------------------------- #

def resolve_db(cli_db: str | None) -> Path:
    if cli_db:
        return Path(cli_db).expanduser()
    env = os.environ.get(DB_ENV)
    if env:
        return Path(env).expanduser()
    base = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
    return base / "opencode" / "opencode.db"


def amount_arg(value: str) -> int:
    try:
        return parse_budget(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid amount: {value!r} (try 30M, 500K or a plain number)")


def days_arg(value: str) -> int:
    try:
        n = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid number of days: {value!r}")
    if n < 1:
        raise argparse.ArgumentTypeError("--days must be at least 1")
    return min(n, MAX_DAYS)


def build_parser() -> argparse.ArgumentParser:
    epilog = (
        "Live view keys:\n"
        "  1..5 / Tab   switch view (overview, sessions, models, projects, days)\n"
        "  j/k, ↑/↓     select a session (sessions view)\n"
        "  t            cycle session sort (recent → top burners → most fresh)\n"
        "  r            refresh now\n"
        "  ?            help overlay\n"
        "  q / Esc      quit\n"
        "\n"
        "What is counted:\n"
        "  total = input + output + reasoning + cache_read + cache_write\n"
        "  fresh = input + output + reasoning (non-cached)\n"
        "  today = completed model calls since local midnight\n"
        "  burn  = tokens from calls completed in the last 60 seconds\n"
        "  budget = --budget 30M or $TOKENWASTE_BUDGET (daily token goal)\n"
    )
    ap = argparse.ArgumentParser(
        prog="tokenwaste",
        description="Live counter for the tokens you burn on AI (reads OpenCode's opencode.db).",
        epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--db", metavar="PATH",
                    help=f"path to opencode.db (default: ${DB_ENV} or ~/.local/share/opencode/opencode.db)")
    ap.add_argument("--once", action="store_true",
                    help="print one plain-text snapshot and exit (automatic when stdout is not a TTY)")
    ap.add_argument("--json", action="store_true", help="print one JSON snapshot and exit")
    ap.add_argument("--interval", type=float, default=0.5, metavar="SEC",
                    help="poll interval for the live view, min 0.1 (default: 0.5)")
    ap.add_argument("--sort", choices=SORTS, default="recent",
                    help="session list order: recent first, top burners or most fresh (default: recent)")
    ap.add_argument("--tab", choices=TABS, default="overview",
                    help="view to open in the live dashboard (default: overview)")
    ap.add_argument("--days", type=days_arg, default=DEFAULT_DAYS, metavar="N",
                    help=f"how many days of history to load (default: {DEFAULT_DAYS}, max: {MAX_DAYS})")
    ap.add_argument("--budget", type=amount_arg, default=None, metavar="AMOUNT",
                    help="daily token budget, e.g. 30M or 500K (default: $TOKENWASTE_BUDGET)")
    ap.add_argument("--limit", type=int, default=12, metavar="N",
                    help="sessions shown in plain output (default: 12)")
    ap.add_argument("--log", metavar="FILE",
                    help="append a JSON line to FILE whenever usage changes (live view) "
                         "or once (with --once/--json)")
    ap.add_argument("--no-color", action="store_true", help="disable colors in the live view")
    ap.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    init_locale_and_glyphs()
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # never crash on a non-UTF-8 locale
        except (AttributeError, ValueError, OSError):
            pass
    db = resolve_db(args.db)
    budget = args.budget if args.budget is not None else 0
    if args.budget is None:
        env_budget = os.environ.get(BUDGET_ENV)
        if env_budget:
            try:
                budget = parse_budget(env_budget)
            except ValueError:
                print(f"tokenwaste: ignoring invalid {BUDGET_ENV}={env_budget!r}", file=sys.stderr)
    tracker = Tracker(db, history_days=args.days, budget=budget)

    if args.json:
        try:
            snap = tracker.snapshot()
        except TrackerError as exc:
            print(f"tokenwaste: {exc}", file=sys.stderr)
            return 2
        if args.log:
            append_log(args.log, snap)
        print(json.dumps(snapshot_dict(snap), ensure_ascii=False))
        return 0

    if args.once or not sys.stdout.isatty():
        try:
            snap = tracker.snapshot()
        except TrackerError as exc:
            print(f"tokenwaste: {exc}", file=sys.stderr)
            return 2
        if args.log:
            append_log(args.log, snap)
        print(render_plain(snap, args.sort, args.limit))
        return 0

    if not db.exists():
        print(
            f"tokenwaste: OpenCode database not found: {db}\n"
            f"  set {DB_ENV} or pass --db PATH (usually ~/.local/share/opencode/opencode.db)",
            file=sys.stderr,
        )
        return 2

    state = UIState(tab=args.tab, sort_mode=args.sort)
    try:
        tui_main(tracker, max(0.1, args.interval), state, args.log, use_color=not args.no_color)
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
