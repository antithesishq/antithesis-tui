"""atui: a live terminal dashboard for an Antithesis run.

    uv run atui <run_id>
"""

from __future__ import annotations

import argparse
import asyncio
import json
from datetime import datetime, timedelta

from rich.markup import escape
from rich.table import Table
from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widgets import DataTable, Footer, Header, Input, Label, OptionList, RichLog, Select, Static
from textual.widgets.option_list import Option

from . import snouty
from .model import DEFAULT_RATE, Prop, RunModel, Sample, median_rate, now, parse_ts

import os

_SCALE = float(os.environ.get("ATUI_POLL_SCALE", "1"))  # <1 polls faster (testing)
SHOW_POLL = 15 * _SCALE  # seconds between `runs show` while live
PROPS_POLL = 45 * _SCALE  # seconds between full property refreshes while live (counts aren't streamed)
SETUP_POLL = 30 * _SCALE

STATUS_STYLE = {
    "passing": ("✓", "green"),
    "failing": ("✗", "bold red"),
    "pending": ("…", "yellow"),
}
STATUS_FILTERS = {"all": None, "passing": "passing", "failing": "failing", "pending": "pending"}


def fmt_dur(td: timedelta | None) -> str:
    if td is None:
        return "—"
    s = int(td.total_seconds())
    if s < 0:
        s = 0
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h{m:02d}m"
    if m:
        return f"{m}m{s:02d}s"
    return f"{s}s"


def fmt_time(t: datetime | None) -> str:
    return t.astimezone().strftime("%H:%M:%S") if t else "—"


def short_count(n: int) -> str:
    if n >= 1_000_000:
        return f"{n/1e6:.1f}M"
    if n >= 10_000:
        return f"{n//1000}k"
    return str(n)


# ---------------------------------------------------------------------------
# Panels
# ---------------------------------------------------------------------------


class RunPanel(Static):
    """Run metadata, then the phase timeline. One grid, every column left-aligned:
    icon | label | value, with phase durations padded so their details line up."""

    def render_model(self, m: RunModel) -> None:
        t = Table.grid(padding=(0, 1))
        t.add_column(width=1)  # phase icon
        t.add_column(min_width=13)  # label
        t.add_column()  # value

        def meta(label: str, value) -> None:
            t.add_row("", Text(label, style="dim"), value)

        if not m.info:
            meta("run", m.run_id)
            meta("", Text("loading run…", style="dim italic"))
            self.update(t)
            return
        status = m.status + (f" · {m.sub_status.lower()}" if m.sub_status else "")
        colour = {
            "completed": "green",
            "in_progress": "cyan",
            "starting": "yellow",
            "cancelled": "magenta",
            "incomplete": "red",
        }.get(m.status, "white")
        meta("status", Text(f"● {status}", style=f"bold {colour}"))
        meta("run", m.title or "—")
        p = m.params
        launcher = m.info.get("launcher", "")
        tier = p.get("antithesis.performance_tier", "")
        meta("launcher", f"{launcher}  [dim]tier[/] {tier}" if tier else launcher)
        if p.get("vcs.repo_name"):
            meta(
                "source",
                f"{p.get('vcs.repo_name')}{'@' + p['vcs.repo_branch'] if p.get('vcs.repo_branch') else ''} "
                f"[dim]{(p.get('vcs.version_id') or '')[:8]}[/]",
            )
        if p.get("antithesis.fault_tolerance"):
            meta("faults", p["antithesis.fault_tolerance"]
                 + (f" [dim]excl[/] {p['antithesis.fault_exclusions']}" if p.get("antithesis.fault_exclusions") else ""))
        creator = (m.info.get("creator") or {}).get("name")
        if creator:
            meta("creator", creator)
        t.add_row("", "", "")

        # Phase timeline
        created = m.phases["queued"].started
        end = parse_ts(m.info.get("completed_at")) if m.terminal else now()
        meta("elapsed", Text(fmt_dur(end - created) if created and end else "—", style="bold"))

        def phase(icon: str, style: str, label: str, dur: str, detail: str) -> None:
            t.add_row(Text(icon, style=style), Text(label, style=style), f"{dur:<8} [dim]{detail}[/]")

        for ph in m.phases.values():
            if ph.key == "done":
                if ph.ended:
                    sty = "green" if ph.detail == "completed" else "red"
                    phase("■", sty, ph.label, ph.detail, f"at {fmt_time(ph.ended)}")
                else:
                    phase("○", "dim", ph.label, "", "run still going")
                continue
            state = ph.state
            if state == "waiting":
                phase("○", "dim", ph.label, "", "not started yet")
                continue
            icon, style = ("✓", "green") if state == "done" else ("◐", "cyan")
            if ph.started and (ph.ended or not ph.done):
                dur = fmt_dur((ph.ended or now()) - ph.started)
            else:
                dur = "—"
            detail = escape(ph.detail)
            if ph.key == "queued":
                detail = f"created {fmt_time(ph.started)}"
            elif ph.key == "fuzz" and ph.upper_bound:
                # atui wasn't watching when setup ended (opened later), so this
                # duration runs from the end of the build and includes setup.
                detail = "includes setup time (atui didn't see setup end)"
            elif ph.key == "setup":
                late = ph.done and not ph.ended
                if m.setup_event:
                    se = m.setup_event
                    vt = (se.get("moment") or {}).get("vtime")
                    who = (se.get("source") or {}).get("container", "")
                    vt_s = f"{vt:.1f}s" if isinstance(vt, (int, float)) else "?"
                    detail = f"setup_complete at vtime {vt_s}" + (f" from {escape(who)}" if who else "")
                    if not late:
                        msg = ((se.get("antithesis_setup") or {}).get("details") or {}).get("message", "")
                        detail += f": {escape(msg)}" if msg else ""
                elif late:
                    detail = "finished before atui was opened"
                elif m.setup_missing:
                    detail = "[yellow]no setup_complete event found[/]"
                elif state == "active":
                    detail = "starting the system, waiting for setup_complete"
            phase(icon, style, ph.label, dur, detail)
        self.update(t)


class ComputePanel(Static):
    def render_model(self, m: RunModel) -> None:
        used, est = m.compute_used()
        budget = m.budget
        width = max(10, (self.size.width or 40) - 4)
        lines = Text()
        lines.append("Compute hours\n", style="bold")
        if used is None:
            if m.terminal:
                lines.append("no usage reported yet (it appears a few minutes after a run ends)\n", style="dim italic")
            else:
                lines.append("waiting for billable usage to start…\n", style="dim italic")
        else:
            cap = budget if budget else max(used, 1.0)
            frac = used / cap if cap else 0
            fill = min(width, int(round(min(frac, 1.0) * width)))
            over = frac > 1.0
            # Runs that use their whole budget routinely end a few hours past it,
            # so going over isn't shown as an error.
            colour = "green"
            lines.append("█" * fill, style=colour)
            lines.append("░" * (width - fill), style="grey35")
            lines.append("\n")
            label = f"~{used:.1f}" if est else f"{used:.1f}"
            if budget:
                label += f" / {budget:.1f} h  ({frac*100:.0f}%)"
            else:
                label += " h  (no budget cap)"
            lines.append(label, style=f"bold {colour}")
            if est:
                lines.append(f"  est. @ {m.rate:.0f} ch/h", style="dim")
                if m.terminal:
                    lines.append(" · final figure pending", style="yellow")
            else:
                lines.append("  actual", style="dim")
            if over and budget:
                lines.append(f"\n+{used-budget:.1f} h past the budget", style="dim")
            # Where it went: billing is wall time × cores from the start of the
            # build, so each phase's share is its duration × the rate.
            split = []
            ph = m.phases
            for key, name in (("build", "build"), ("setup", "setup"), ("fuzz", "testing")):
                p_ = ph[key]
                if p_.started and (p_.ended or not p_.done):
                    hrs = ((p_.ended or now()) - p_.started).total_seconds() / 3600 * m.rate
                    if key == "fuzz" and p_.upper_bound:
                        name = "setup + testing"
                    split.append(f"{name} ~{hrs:.1f} h")
            if split:
                lines.append("\n" + " · ".join(split), style="dim")
        self.update(lines)


class ImagesPanel(Static):
    def render_model(self, m: RunModel) -> None:
        t = Table(box=None, padding=(0, 1), expand=True, show_edge=False)
        t.add_column("image", ratio=3, no_wrap=True, overflow="ellipsis")
        t.add_column("cache", style="dim")
        t.add_column("instr")
        t.add_column("digest", style="dim", no_wrap=True)
        if not m.images:
            if m.build_logs_done or m.terminal:
                t.add_row(Text("no images found in this run's build logs", style="dim italic"), "", "", "")
            else:
                t.add_row(Text("waiting for build logs…", style="dim italic"), "", "", "")
        for img in sorted(m.images.values(), key=lambda i: i.name):
            name = img.name
            if img.registry and not img.registry.startswith("docker.io/library"):
                name = f"[dim]{escape(img.registry.split('/')[-1])}/[/]{escape(img.name)}"
            else:
                name = escape(name)
            if img.pushed or m.build_ready_ts:  # cache hits are never pushed
                name = "[green]✓[/] " + name
            elif img.pinned:
                name = "[cyan]◐[/] " + name
            else:
                name = "[dim]·[/] " + name
            instr = Text(img.instrumented, style="green") if img.instrumented else Text("—", style="dim")
            digest = img.digest.removeprefix("sha256:")[:12]
            t.add_row(name, img.cache or "", instr, digest)
        if m.config_image:
            t.add_row(Text(f"config: {m.config_image.split('/')[-1][:60]}", style="dim"), "", "", "")
        self.update(t)


class PropsSummary(Static):
    def render_model(self, m: RunModel, status_filter: str, parent: str | None, query: str, shown: int) -> None:
        c = m.counts()
        txt = Text()
        txt.append(" Properties ", style="bold reverse")
        txt.append("  ")
        # "evaluating" only while the run can still decide; after it ends these never got a verdict
        pending_label = "no verdict" if m.terminal else "evaluating"
        for key, label in (("all", "all"), ("passing", "passing"), ("failing", "failing"), ("pending", pending_label)):
            n = len(m.props) if key == "all" else c.get(key, 0)
            hot = status_filter == key
            colour = {"passing": "green", "failing": "red", "pending": "yellow"}.get(key, "white")
            txt.append(f" {'apfe'[['all', 'passing', 'failing', 'pending'].index(key)]}", style="bold underline" if hot else "dim")
            txt.append(f" {label} {n} ", style=f"bold {colour} reverse" if hot else colour)
        txt.append("   g", style="dim")
        txt.append(f" parent: {parent or 'all'}", style="cyan")
        if query:
            txt.append(f"   /{query}", style="magenta")
        txt.append(f"   showing {shown}", style="dim")
        stream_style = {"open": "green", "waiting": "yellow", "error": "red", "done": "dim", "closed": "yellow"}
        txt.append(f"   stream: {m.stream_state}", style=stream_style.get(m.stream_state, "white"))
        self.update(txt)


# ---------------------------------------------------------------------------
# Screens
# ---------------------------------------------------------------------------


class OutputScreen(Screen):
    """Streams the text output of a snouty command into a scrollable log."""

    BINDINGS = [
        Binding("escape,q", "app.pop_screen", "Back"),
        Binding("s", "save", "Save to file"),
        Binding("c", "copy_cmd", "Copy command"),
    ]

    def __init__(self, title: str, args: list[str], note: str = "") -> None:
        super().__init__()
        self.title_text = title
        self.args = args
        self.note = note  # what's happening while there's no output yet, from the caller
        self.lines: list[str] = []

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(f"[bold]{escape(self.title_text)}[/]\n[dim]$ {escape(snouty.command_line(self.args))}[/]", id="out-head")
        yield Static("", id="out-wait")
        yield RichLog(id="out", wrap=False, highlight=False, markup=False, max_lines=200_000)
        yield Static("", id="out-status")
        yield Footer()

    SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

    def on_mount(self) -> None:
        self.started = datetime.now()
        self.progress = ""  # latest stderr line from snouty (spinner/progress text)
        self.state = "running"  # running | done | error
        self.error = ""
        self._frame = 0
        self.query_one("#out", RichLog).display = False
        self.render_wait()
        self._spinner = self.set_interval(0.1, self.render_wait)
        self.run_cmd()

    def render_wait(self) -> None:
        """Until output arrives, fill the screen with what's happening instead of a blank log."""
        self._frame += 1
        elapsed = fmt_dur(datetime.now() - self.started)
        spin = self.SPIN[self._frame % len(self.SPIN)]
        status = self.query_one("#out-status", Static)
        wait = self.query_one("#out-wait", Static)
        if self.state == "running":
            line = Text()
            line.append(f"{spin} running · {elapsed}", style="yellow")
            if self.progress:
                line.append(f" · {self.progress[:160]}", style="dim")
            status.update(line)
        if self.lines:
            return
        msg = Text(justify="center")
        if self.state == "running":
            msg.append(f"{spin}  ", style="bold yellow")
            msg.append(f"{self.title_text}\n\n", style="bold")
            msg.append(f"waiting for output · {elapsed}\n", style="yellow")
            if self.progress:
                msg.append(f"\n{self.progress[:200]}\n", style="")
            if self.note:
                msg.append(f"\n{self.note}", style="dim")
        elif self.state == "error":
            msg.append("Command failed\n\n", style="bold red")
            msg.append(self.error[:1000])
        else:
            msg.append("Finished with no output", style="bold")
            msg.append(f"  ({elapsed})", style="dim")
        wait.update(msg)

    def _first_output(self) -> None:
        self.query_one("#out-wait", Static).display = False
        self.query_one("#out", RichLog).display = True

    @work(exclusive=True)
    async def run_cmd(self) -> None:
        log = self.query_one("#out", RichLog)
        status = self.query_one("#out-status", Static)

        def on_err(line: str) -> None:
            self.progress = line

        try:
            async for line in snouty.stream_lines(self.args, json_out=False, on_stderr=on_err):
                if not self.lines:
                    self._first_output()
                self.lines.append(line)
                log.write(Text.from_ansi(line))
            self.state = "done"
            status.update(f"[green]done[/] · {len(self.lines)} lines · {fmt_dur(datetime.now() - self.started)}")
        except snouty.SnoutyError as e:
            self.state, self.error = "error", str(e)
            last = (str(e).strip().splitlines() or [""])[-1]
            status.update(f"[red]error:[/] {escape(last)[:300]}")
        finally:
            self._spinner.stop()
            self.render_wait()

    def action_save(self) -> None:
        import pathlib
        import re

        d = pathlib.Path.cwd() / "atui-out"
        d.mkdir(exist_ok=True)
        name = re.sub(r"[^A-Za-z0-9_.-]+", "_", "-".join(self.args[1:4]))[:100]
        path = d / f"{name}.log"
        path.write_text("\n".join(self.lines) + "\n")
        self.notify(f"saved {path}")

    def action_copy_cmd(self) -> None:
        self.app.copy_to_clipboard(snouty.command_line(self.args))
        self.notify("command copied (OSC 52)")


class ExecPrompt(ModalScreen[tuple[str, str, str] | None]):
    """Ask for a container and command; for an ended run, also which ready run hosts it."""

    BINDINGS = [Binding("escape", "dismiss_none", "Cancel")]

    def __init__(self, sample: Sample, where: str, hosts: list[tuple[str, str]] | None = None) -> None:
        super().__init__()
        self.sample = sample
        self.where = where  # one line on where and how it runs
        self.hosts = hosts or []  # (label, run_id), best first

    def compose(self) -> ComposeResult:
        with Vertical(id="exec-box"):
            yield Static(f"Run a command at moment {self.sample.input_hash} @ {self.sample.vtime:.3f}")
            yield Static(f"[dim]{escape(self.where)}[/]", classes="exec-note")
            if self.hosts:
                yield Static("Run it in:")
                yield Select(self.hosts, value=self.hosts[0][1], allow_blank=False, id="exec-host")
            yield Input(placeholder="container (blank = host)", id="exec-container")
            yield Input(placeholder="command, e.g. ps aux", id="exec-cmd")

    def on_mount(self) -> None:
        # with a host choice, start there (enter opens it, tab moves on)
        self.query_one("#exec-host" if self.hosts else "#exec-container").focus()

    def on_input_submitted(self, ev: Input.Submitted) -> None:
        if ev.input.id == "exec-container":
            self.query_one("#exec-cmd", Input).focus()
            return
        cmd = self.query_one("#exec-cmd", Input).value.strip()
        if not cmd:
            return
        host = str(self.query_one("#exec-host", Select).value) if self.hosts else ""
        self.dismiss((self.query_one("#exec-container", Input).value.strip(), cmd, host))

    def action_dismiss_none(self) -> None:
        self.dismiss(None)


class PropertyScreen(Screen):
    BINDINGS = [
        Binding("escape,q", "app.pop_screen", "Back"),
        Binding("enter,l", "logs", "Logs to moment"),
        Binding("d", "logs_detail", "Logs (detail)"),
        Binding("f", "search_fail", "Search failing evals"),
        Binding("a", "search_all", "Search all evals"),
        Binding("x", "exec", "Exec at moment"),
        Binding("c", "copy_cmd", "Copy logs cmd"),
        Binding("r", "refresh", "Refresh"),
    ]

    def __init__(self, model: RunModel, prop: Prop) -> None:
        super().__init__()
        self.model = model
        self.prop = prop

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(id="prop-head")
        yield DataTable(id="samples", cursor_type="row", zebra_stripes=True)
        yield Static(id="prop-hint")
        yield Footer()

    def on_mount(self) -> None:
        t = self.query_one("#samples", DataTable)
        t.add_column("kind", width=15)
        t.add_column("input_hash", width=22)
        t.add_column("vtime", width=12)
        t.add_column("value")
        self.render_prop()
        self.action_refresh()
        t.focus()

    def render_prop(self) -> None:
        p = self.prop
        icon, style = STATUS_STYLE.get(p.status, ("?", "white"))
        head = Text()
        head.append(f"{icon} {p.status.upper()}  ", style=style)
        head.append(p.name, style="bold")
        head.append(f"\nparent {p.parent}   id {p.id}   ", style="dim")
        head.append(f"✓ {p.examples}  ", style="green")
        head.append(f"✗ {p.counterexamples}", style="red")
        if p.assertion_message:
            head.append(f"\nassertion message: {p.assertion_message!r}", style="dim")
        self.query_one("#prop-head", Static).update(head)

        t = self.query_one("#samples", DataTable)
        t.clear()
        ordered = sorted(p.samples, key=lambda s: (s.kind != "counterexample", s.vtime or 0))
        for i, s in enumerate(ordered):
            kind = Text(s.kind, style="red" if s.kind == "counterexample" else "green")
            if s.is_moment:
                t.add_row(kind, s.input_hash, f"{s.vtime:.3f}" if s.vtime is not None else "", "", key=str(i))
            else:
                t.add_row(kind, "", "", json.dumps(s.value, default=str)[:200], key=str(i))
        self._ordered = ordered
        if ordered:
            hint = "Pick a moment, then: [b]l[/b] logs up to it · [b]d[/b] detailed logs"
            if self.model.ready:
                hint += " · [b]x[/b] exec a command there"
            elif self.model.terminal:
                hint += " · [b]x[/b] exec a command there (in another ready run: this one has ended)"
            if p.assertion_message:
                hint += " · [b]f[/b]/[b]a[/b] search this assertion's failing/all evaluations"
        else:
            if self.model.terminal:
                hint = "This property has no sample moments."
            else:
                hint = "No sample moments yet. They arrive from the stream or the next refresh ([b]r[/b])."
            if p.assertion_message:
                hint += " [b]f[/b]/[b]a[/b] search this assertion's evaluations."
        self.query_one("#prop-hint", Static).update(f"[dim]{hint}[/dim]")

    @work(exclusive=True, group="prop-refresh")
    async def action_refresh(self) -> None:
        try:
            d = await snouty.property_detail(self.model.run_id, self.prop.id)
        except snouty.SnoutyError as e:
            self.notify(f"refresh failed: {e}", severity="warning")
            return
        self.model.apply_properties([d])
        self.prop = self.model.props[self.prop.id]
        self.render_prop()

    def _selected(self) -> Sample | None:
        t = self.query_one("#samples", DataTable)
        if not getattr(self, "_ordered", None) or t.cursor_row is None or t.cursor_row >= len(self._ordered):
            return None
        return self._ordered[t.cursor_row]

    def _moment(self) -> Sample | None:
        s = self._selected()
        if not s or not s.is_moment:
            self.notify("select a sample that has a moment", severity="warning")
            return None
        return s

    def _logs_args(self, s: Sample, detail: bool) -> list[str]:
        args = ["runs", "logs", self.model.run_id, s.input_hash, repr(s.vtime)]
        return args + (["--detail"] if detail else [])

    def action_logs(self) -> None:
        if s := self._moment():
            self.app.push_screen(OutputScreen(f"Logs to {s.kind} of {self.prop.name}", self._logs_args(s, False)))

    def action_logs_detail(self) -> None:
        if s := self._moment():
            self.app.push_screen(OutputScreen(f"Detailed logs to {s.kind} of {self.prop.name}", self._logs_args(s, True)))

    def action_copy_cmd(self) -> None:
        if s := self._moment():
            self.app.copy_to_clipboard(snouty.command_line(self._logs_args(s, False)))
            self.notify("logs command copied (OSC 52)")

    def _search(self, failing: bool) -> None:
        msg = self.prop.assertion_message
        if not msg:
            self.notify("only SDK assertion properties can be searched by message", severity="warning")
            return
        cond = " && !ev.antithesis_assert.condition" if failing else ""
        q = f"filter(ev => ev.antithesis_assert?.hit && ev.antithesis_assert.message == {json.dumps(msg)}{cond})"
        title = f"{'Failing' if failing else 'All'} evaluations of {msg!r}"
        self.app.push_screen(OutputScreen(title, ["runs", "search", self.model.run_id, q, "-n", "200", "--detail"]))

    def action_search_fail(self) -> None:
        self._search(True)

    def action_search_all(self) -> None:
        self._search(False)

    def action_exec(self) -> None:
        s = self._moment()
        if not s:
            return
        m = self.model
        if m.ready:
            # Moments generated in this run are warm here: no rewarm needed.
            self._exec_prompt(s, m.run_id, None, warm=True,
                              where="Runs in this run, on a fresh branch from the moment, which is already warm here.")
        elif m.terminal:
            self._exec_elsewhere(s)
        else:
            self.notify("This run isn't ready yet; exec works once it is.", severity="warning")

    @work(exclusive=True, group="exec-hosts")
    async def _exec_elsewhere(self, s: Sample) -> None:
        """An ended run can't execute commands, but its moments can be pulled into a ready run."""
        self.notify("This run has ended: looking for a ready run to exec in…", timeout=4)
        try:
            hosts = await snouty.ready_runs(exclude=self.model.run_id)
            warm = await asyncio.gather(*(snouty.warm_in(h["run_id"], s.input_hash) for h in hosts), return_exceptions=True)
        except snouty.SnoutyError as e:
            self.notify(f"couldn't list ready runs: {e}", severity="error")
            return
        if not hosts:
            self.notify(
                "This run has ended and no other run is ready to execute commands. "
                "Start a debugging session on this moment (`snouty debug`), then try again.",
                severity="warning", timeout=12,
            )
            return
        is_warm = {h["run_id"]: w is True for h, w in zip(hosts, warm)}
        hosts.sort(key=lambda h: not is_warm[h["run_id"]])  # a run that already has the branch saves rewarming

        def label(h: dict) -> str:
            who = (h.get("creator") or {}).get("name") or "?"
            tag = "moment already warm" if is_warm[h["run_id"]] else "needs rewarm"
            started = fmt_age(parse_ts(h.get("created_at")))
            return f"{run_name(h)[:28]} · by {who} · {started} · {h['run_id'][:8]} · {tag}"

        self._exec_prompt(
            s, None, [(label(h), h["run_id"]) for h in hosts], warm=is_warm,
            where="This run has ended, so the command runs in another ready run, on a fresh branch "
                  "that doesn't disturb it. A cold moment is rewarmed there first.",
        )

    def _exec_prompt(self, s: Sample, host: str | None, hosts, warm, where: str) -> None:
        def go(res: tuple[str, str, str] | None) -> None:
            if not res:
                return
            container, cmd, picked = res
            run = host or picked
            args = ["runs", "exec", run, s.input_hash, repr(s.vtime), cmd]
            if container:
                args += ["--container", container]
            if run != self.model.run_id:
                args += ["--source-run-id", self.model.run_id]
            if run == self.model.run_id:
                note = "Running on a fresh branch from this moment, which is already warm in this run."
            elif warm.get(run):
                note = f"Running in ready run {run}, which already has this moment warm."
            else:
                note = (f"Rewarming this moment in ready run {run} before the command runs. "
                        f"That can take minutes, and longer for a later vtime (this one is {s.vtime:.1f}s).")
            title = f"exec at {s.input_hash} @ {s.vtime}" + (f" in {run}" if run != self.model.run_id else "")
            self.app.push_screen(OutputScreen(title, args, note=note))

        self.app.push_screen(ExecPrompt(s, where, hosts), go)


# ---------------------------------------------------------------------------
# Main app
# ---------------------------------------------------------------------------


class RunScreen(Screen):
    BINDINGS = [
        Binding("escape", "up", "All runs"),
        Binding("a", "status('all')", "All"),
        Binding("p", "status('passing')", "Passing"),
        Binding("f", "status('failing')", "Failing"),
        Binding("e", "status('pending')", "Evaluating"),
        Binding("slash", "search", "Search"),
        Binding("g", "focus_parents", "Parents"),
        Binding("b", "build_logs", "Build logs"),
        Binding("m", "modules", "Modules"),
        Binding("w", "web", "Web URL"),
        Binding("r", "refresh", "Refresh"),
    ]

    def __init__(self, run_id: str) -> None:
        super().__init__()
        self.model = RunModel(run_id)
        self.status_filter = "all"
        self.parent_filter: str | None = None
        self.query_text = ""
        self._row_ids: list[str] = []
        self._parents_sig: tuple = ()
        self._props_loaded = asyncio.Event()
        self._new_props: list[str] = []

    # ---- layout ------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with Horizontal(id="top"):
            yield RunPanel(id="run-panel")
            with Vertical(id="right"):
                yield ComputePanel(id="compute")
                with VerticalScroll(id="images-scroll"):
                    yield ImagesPanel(id="images")
        with Horizontal(id="mid"):
            yield OptionList(id="parents")
            with Vertical(id="props-box"):
                yield PropsSummary(id="summary")
                yield Input(placeholder="filter by name (enter to apply, esc to clear)", id="search")
                yield DataTable(id="props", cursor_type="row", zebra_stripes=True)
                yield Static("", id="props-empty")
        yield RichLog(id="feed", markup=True, max_lines=500, wrap=False)
        yield Footer()

    def on_mount(self) -> None:
        self.sub_title = self.model.run_id
        self.query_one("#run-panel").border_title = "Run"
        self.query_one("#compute").border_title = "Budget"
        self.query_one("#images-scroll").border_title = "Container images"
        self.query_one("#parents").border_title = "Parent"
        self.query_one("#feed").border_title = "Live events"
        t = self.query_one("#props", DataTable)
        t.add_column("", key="st", width=2)
        t.add_column("✓", key="ex", width=7)
        t.add_column("✗", key="cx", width=7)
        t.add_column("parent", key="parent", width=24)
        t.add_column("property", key="name")
        t.focus()
        self.feed("[dim]connecting to run…[/]")
        self.render_all()
        self.set_interval(1.0, self.tick)

        self.poll_show()
        self.follow_build_logs()
        self.follow_stream()
        self.poll_properties()
        self.find_setup()
        self.calibrate()

    def feed(self, line: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        self.query_one("#feed", RichLog).write(f"[dim]{ts}[/] {line}")

    def flush_new_props(self) -> None:
        # Properties arrive in bursts at the start of testing: one line per burst.
        names, self._new_props = self._new_props, []
        if len(names) == 1:
            self.feed(f"[cyan]new[/]       {escape(names[0])}")
        elif names:
            shown = ", ".join(escape(n) for n in names[:3])
            self.feed(f"[cyan]new[/]       {len(names)} properties [dim]({shown}{', …' if len(names) > 3 else ''})[/]")

    def tick(self) -> None:
        self.flush_new_props()
        # Elapsed timers and the compute estimate move every second.
        self.query_one(RunPanel).render_model(self.model)
        self.query_one(ComputePanel).render_model(self.model)
        if not self.model.props:
            self.render_props()  # the waiting message follows the phases

    def render_all(self) -> None:
        m = self.model
        self.title = f"atui · {m.title}" if m.title else "atui"
        self.query_one("#feed").border_title = "Events" if m.terminal else "Live events"
        self.query_one(RunPanel).render_model(m)
        self.query_one(ComputePanel).render_model(m)
        self.query_one(ImagesPanel).render_model(m)
        self.render_parents()
        self.render_props()

    def render_parents(self) -> None:
        m = self.model
        ol = self.query_one("#parents", OptionList)
        parents = m.parents()
        sig = tuple((p, tuple(m.counts(p).values())) for p in parents) + ((None, tuple(m.counts().values())),)
        if sig == self._parents_sig:
            return
        self._parents_sig = sig
        highlighted = ol.highlighted
        ol.clear_options()

        def label(name: str, c: dict) -> Text:
            t = Text()
            t.append(f"{name[:24]:<24} ")
            t.append(f"{c['passing']:>2}", style="green")
            t.append(" ")
            t.append(f"{c['failing']:>2}", style="bold red" if c["failing"] else "dim")
            t.append(" ")
            t.append(f"{c['pending']:>2}", style="yellow" if c["pending"] else "dim")
            return t

        ol.add_option(Option(label("All", m.counts()), id="__all__"))
        for p in parents:
            ol.add_option(Option(label(p, m.counts(p)), id=p))
        if highlighted is not None and highlighted < ol.option_count:
            ol.highlighted = highlighted

    def visible_props(self) -> list[Prop]:
        sf = STATUS_FILTERS[self.status_filter]
        q = self.query_text.lower()
        out = [
            p
            for p in self.model.props.values()
            if (sf is None or p.status == sf)
            and (self.parent_filter is None or p.parent == self.parent_filter)
            and (not q or q in p.name.lower())
        ]
        rank = {"failing": 0, "pending": 1, "passing": 2}
        out.sort(key=lambda p: (rank.get(p.status, 3), p.parent, p.short_name.lower()))
        return out

    def render_props(self) -> None:
        t = self.query_one("#props", DataTable)
        props = self.visible_props()
        ids = [p.id for p in props]
        # Follow the selected property across re-sorts only once the user has
        # moved off the top row; otherwise stay at the top (failing first).
        cur_id = (
            self._row_ids[t.cursor_row]
            if self._row_ids and 0 < t.cursor_row < len(self._row_ids)
            else None
        )
        recent = now() - timedelta(seconds=10)

        def cells(p: Prop):
            icon, style = STATUS_STYLE.get(p.status, ("?", "white"))
            hot = p.changed_at and p.changed_at > recent
            name = Text(p.short_name, style="bold" if hot else "")
            if hot:
                name.append("  ●", style="cyan")
            return (
                Text(icon, style=style),
                Text(short_count(p.examples), style="green" if p.examples else "dim"),
                Text(short_count(p.counterexamples), style="red" if p.counterexamples else "dim"),
                Text(p.parent[:24], style="dim"),
                name,
            )

        if ids != self._row_ids:
            t.clear()
            for p in props:
                t.add_row(*cells(p), key=p.id)
            self._row_ids = ids
            if cur_id in ids:
                t.move_cursor(row=ids.index(cur_id))
        else:
            cols = ["st", "ex", "cx", "parent", "name"]
            for p in props:
                for col, val in zip(cols, cells(p)):
                    t.update_cell(p.id, col, val)
        self.query_one(PropsSummary).render_model(
            self.model, self.status_filter, self.parent_filter, self.query_text, len(props)
        )
        # An empty table says nothing: explain what it's waiting for, or why it's empty.
        empty = self.query_one("#props-empty", Static)
        why = self.model.props_waiting()
        if why:
            head, body = why
            msg = Text()
            msg.append(head, style="bold yellow")
            if body:
                msg.append("\n\n" + body, style="dim")
        elif not props:
            msg = Text()
            msg.append("No properties match the current filters", style="bold")
            msg.append("\n\npress a for all statuses, g → All for every parent, esc to clear the name filter", style="dim")
        else:
            msg = None
        if msg is not None:
            empty.update(msg)
        empty.display = msg is not None
        t.display = msg is None

    # ---- workers -----------------------------------------------------

    @work(group="show")
    async def poll_show(self) -> None:
        first = True
        while True:
            try:
                info = await snouty.show(self.model.run_id)
                prev = self.model.status
                self.model.apply_show(info)
                if first or prev != self.model.status:
                    self.feed(f"status → [bold]{self.model.status}[/]" + (f" ({self.model.sub_status})" if self.model.sub_status else ""))
                first = False
                self.render_all()
                if self.model.terminal:
                    await self.load_usage()
                    return
            except snouty.SnoutyError as e:
                self.feed(f"[yellow]runs show: {escape(str(e))[:150]} (retrying)[/]")
            await asyncio.sleep(SHOW_POLL)

    async def load_usage(self) -> None:
        # Usage can take several minutes to appear after a run ends.
        for _ in range(60):
            try:
                u = await snouty.usage(self.model.run_id)
                if u:
                    self.model.usage = u
                    self.feed(f"compute usage final: [bold]{u['hours']:.2f} h[/]")
                    self.render_all()
                    return
            except snouty.SnoutyError:
                pass
            await asyncio.sleep(30 * _SCALE)

    @work(group="build")
    async def follow_build_logs(self) -> None:
        while True:
            saw_ready = False
            try:
                async for line in snouty.stream_lines(["runs", "build-logs", self.model.run_id], json_out=True):
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    m = self.model
                    before = (len(m.images), m.build_ready_ts, m.build_step, m.first_build_ts)
                    m.apply_build_line(row)
                    if not before[3] and m.first_build_ts:
                        self.feed("build started")
                    if m.build_ready_ts and not before[1]:
                        saw_ready = True
                        self.feed(f"[green]build complete[/] · {len(m.images)} images")
                    if (len(m.images), m.build_ready_ts, m.build_step) != before[:3]:
                        self.query_one(ImagesPanel).render_model(m)
            except snouty.SnoutyError as e:
                if not self.model.info or self.model.status == "starting":
                    pass  # build hasn't produced logs yet
                else:
                    self.feed(f"[yellow]build-logs: {escape(str(e))[:150]}[/]")
            if saw_ready or self.model.build_ready_ts or self.model.terminal:
                self.model.build_logs_done = True
                self.render_all()
                return
            await asyncio.sleep(15 * _SCALE)

    @work(group="stream")
    async def follow_stream(self) -> None:
        m = self.model

        async def on_err(line: str) -> None:
            if "is open" in line and m.stream_state != "open":
                m.stream_state = "open"
                self.feed("[green]property stream open[/]")
                # Per snouty docs: open the stream first, then read current results and merge.
                await self.load_properties()

        while True:
            if m.info and m.terminal and m.stream_state != "waiting":
                return
            m.stream_state = "waiting"
            try:
                async for line in snouty.stream_lines(["runs", "stream", m.run_id], json_out=True, on_stderr=on_err):
                    try:
                        ev = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    msg = m.apply_stream(ev)
                    if ev.get("event") == "property":
                        self._new_props.append(ev.get("name") or ev.get("property_id"))
                    elif msg:
                        self.feed(msg)
                    self.render_parents()
                    self.render_props()
                    if ev.get("event") == "completed":
                        await self.load_properties()
                        return
                m.stream_state = "closed"
            except snouty.SnoutyError as e:
                m.stream_state = "error"
                self.feed(f"[yellow]stream: {escape(str(e))[:200]} — reconnecting[/]")
            self.render_props()
            await asyncio.sleep(5 * _SCALE)

    async def load_properties(self) -> None:
        try:
            rows = await snouty.properties(self.model.run_id)
        except snouty.SnoutyError as e:
            self.feed(f"[yellow]properties: {escape(str(e))[:150]}[/]")
            return
        had = len(self.model.props)
        self.model.apply_properties(rows)
        if not self._props_loaded.is_set():
            self.model.results_from_empty = not rows
            self._props_loaded.set()
            c = self.model.counts()
            if not rows:
                self.feed("[dim]no property results yet: they appear once testing starts[/]")
            else:
                self.feed(f"loaded {len(rows)} properties · [green]{c['passing']} passing[/] [red]{c['failing']} failing[/] [yellow]{c['pending']} evaluating[/]")
        elif len(self.model.props) != had:
            self.feed(f"{len(self.model.props) - had} new properties")
        self.render_parents()
        self.render_props()

    @work(group="props")
    async def poll_properties(self) -> None:
        # Full refresh: picks up counts the stream doesn't carry, and covers runs
        # that predate streaming or have already finished.
        while True:
            await self.load_properties()
            if self.model.info and self.model.terminal and self.model.stream_state in ("done", "error", "closed", "waiting"):
                await asyncio.sleep(20 * _SCALE)
                await self.load_properties()  # results can still settle just after the end
                return
            await asyncio.sleep(PROPS_POLL)

    @work(group="setup")
    async def find_setup(self) -> None:
        m = self.model
        while not m.info:
            await asyncio.sleep(1)
        while not m.setup_event:
            # setup_complete can only exist once the build is done and the SUT deploys.
            if m.terminal or (m.ready and (m.build_ready_ts or m.build_logs_done)):
                try:
                    evs = await snouty.search(m.run_id, "filter(ev => ev.antithesis_setup)", limit=5)
                    done = [e for e in evs if (e.get("antithesis_setup") or {}).get("status") == "complete"]
                    if done:
                        m.setup_event = min(done, key=lambda e: (e.get("moment") or {}).get("vtime", 0))
                        m.setup_seen_ts = now()
                        msg = ((m.setup_event.get("antithesis_setup") or {}).get("details") or {}).get("message", "")
                        self.feed(f"[green]setup complete[/] {escape(msg)}")
                        self.render_all()
                        return
                    if m.terminal:
                        m.setup_missing = True
                        return
                    m.setup_pending_seen = True
                except snouty.SnoutyError as e:
                    self.feed(f"[dim]setup search: {escape(str(e))[:120]}[/]")
                    if m.terminal:
                        return
                await asyncio.sleep(SETUP_POLL / 3)  # setup is in progress: watch closely
            else:
                await asyncio.sleep(SETUP_POLL / 6)

    @work(group="calibrate")
    async def calibrate(self) -> None:
        try:
            self.model.calibrate(await snouty.recent_usage())
        except snouty.SnoutyError:
            pass

    # ---- actions -----------------------------------------------------

    def action_status(self, which: str) -> None:
        self.status_filter = which
        self.render_props()

    def action_search(self) -> None:
        s = self.query_one("#search", Input)
        s.add_class("visible")
        s.focus()

    @on(Input.Submitted, "#search")
    def search_submitted(self, ev: Input.Submitted) -> None:
        self.query_text = ev.value.strip()
        if not self.query_text:
            ev.input.remove_class("visible")
        self.render_props()
        self.query_one("#props", DataTable).focus()

    @on(Input.Changed, "#search")
    def search_changed(self, ev: Input.Changed) -> None:
        self.query_text = ev.value.strip()
        self.render_props()

    def action_up(self) -> None:
        s = self.query_one("#search", Input)
        if s.has_focus or self.query_text:
            # esc first clears an active name filter
            s.value = ""
            self.query_text = ""
            s.remove_class("visible")
            self.query_one("#props", DataTable).focus()
            self.render_props()
            return
        below = self.app.screen_stack[-2] if len(self.app.screen_stack) > 1 else None
        if isinstance(below, RunListScreen):
            self.app.pop_screen()
        else:
            # opened straight to a run: go up to the run list in its place
            self.app.switch_screen(RunListScreen(select=self.model.run_id))

    def action_focus_parents(self) -> None:
        self.query_one("#parents", OptionList).focus()

    @on(OptionList.OptionSelected, "#parents")
    def parent_selected(self, ev: OptionList.OptionSelected) -> None:
        self.parent_filter = None if ev.option.id == "__all__" else ev.option.id
        self.render_props()
        self.query_one("#props", DataTable).focus()

    @on(DataTable.RowSelected, "#props")
    def row_selected(self, ev: DataTable.RowSelected) -> None:
        pid = ev.row_key.value
        if pid in self.model.props:
            self.app.push_screen(PropertyScreen(self.model, self.model.props[pid]))

    def action_open(self) -> None:
        t = self.query_one("#props", DataTable)
        if self._row_ids and t.cursor_row < len(self._row_ids):
            self.app.push_screen(PropertyScreen(self.model, self.model.props[self._row_ids[t.cursor_row]]))

    def action_build_logs(self) -> None:
        self.app.push_screen(OutputScreen("Build logs", ["runs", "build-logs", self.model.run_id]))

    def action_modules(self) -> None:
        self.app.push_screen(OutputScreen("Instrumented modules", ["runs", "modules", self.model.run_id, "--detail"]))

    @work(group="web")
    async def action_web(self) -> None:
        try:
            url = await snouty.web_url(self.model.run_id)
        except snouty.SnoutyError as e:
            self.notify(str(e), severity="error")
            return
        if url:
            self.app.copy_to_clipboard(url)
            self.feed(f"run page: [link={url}]{escape(url)}[/link]  [dim](copied)[/]")

    async def action_refresh(self) -> None:
        await self.load_properties()
        try:
            self.model.apply_show(await snouty.show(self.model.run_id))
        except snouty.SnoutyError:
            pass
        self.render_all()


RUN_STATUS = {
    "starting": ("◌", "yellow", "queued"),
    "in_progress": ("●", "bold cyan", "running"),
    "completed": ("✓", "green", "completed"),
    "cancelled": ("⊘", "dim", "cancelled"),
    "incomplete": ("!", "red", "incomplete"),
    "unknown": ("?", "dim", "unknown"),
}
RUN_FILTERS = {  # key -> (label, statuses passed to `runs list --status`; None = all)
    "all": ("all", None),
    "live": ("live", ["in_progress", "starting"]),
    "completed": ("completed", ["completed"]),
    "stopped": ("cancelled/incomplete", ["cancelled", "incomplete"]),
}
RUNS_POLL = 20 * _SCALE


def fmt_age(t: datetime | None) -> str:
    if not t:
        return "—"
    s = (now() - t).total_seconds()
    if s < 3600:
        return f"{int(s // 60)}m ago"
    if s < 86400:
        return f"{int(s // 3600)}h ago"
    return f"{int(s // 86400)}d ago"


def is_debugging(r: dict) -> bool:
    """A debugging session (interactive exploration of a moment), not a test run."""
    p = r.get("parameters") or {}
    return r.get("launcher") == "debugging" or "antithesis.debugging.session_id" in p


def run_name(r: dict) -> str:
    p = r.get("parameters") or {}
    name = p.get("antithesis.test_name") or (r.get("description") or "").strip().splitlines()[:1]
    if isinstance(name, list):
        name = name[0] if name else ""
    return name or r.get("launcher_display_name") or r.get("launcher") or "—"


class RunListScreen(Screen):
    """Every run on the tenant, newest first; enter opens the run dashboard."""

    BINDINGS = [
        Binding("a", "filter('all')", "All"),
        Binding("l", "filter('live')", "Live"),
        Binding("c", "filter('completed')", "Completed"),
        Binding("x", "filter('stopped')", "Stopped"),
        Binding("slash", "search", "Search"),
        Binding("n", "more", "More"),
        Binding("d", "toggle_debug", "Debugging sessions"),
        Binding("r", "refresh", "Refresh"),
        Binding("escape", "clear_search", "Clear", show=False),
    ]

    def __init__(self, select: str | None = None) -> None:
        super().__init__()
        self.runs: list[dict] = []
        self.hours: dict[str, float] = {}
        self.limit = 50
        self.filter = "all"
        self.query_text = ""
        self.show_debug = False
        self.hidden_debug = 0
        # Usage isn't reported until a run ends: estimate like the dashboard does,
        # build start → now (or end) × the tenant's median rate over 3 weeks.
        self.rate = DEFAULT_RATE
        self.build_start: dict[str, datetime] = {}
        self.select = select  # run to put the cursor on after the first load
        self._row_ids: list[str] = []
        self.loaded = False
        self.error = ""

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield Static("", id="runs-summary")
        yield Input(placeholder="filter by name, launcher, creator, repo or ID (enter to apply, esc to clear)", id="runs-search")
        yield DataTable(id="runs", cursor_type="row", zebra_stripes=True)
        yield Footer()

    def on_mount(self) -> None:
        self.title = "atui · runs"
        self.sub_title = "tenant" if not snouty.GLOBAL_ARGS else " ".join(snouty.GLOBAL_ARGS)
        t = self.query_one("#runs", DataTable)
        t.add_column("", key="st", width=2)
        t.add_column("created", key="created", width=12)
        t.add_column("age", key="age", width=8)
        t.add_column("wall time", key="took", width=9)
        t.add_column("compute budget", key="hours", width=15)
        t.add_column("launcher", key="launcher", width=18)
        t.add_column("by", key="by", width=14)
        t.add_column("run", key="name", width=36)
        t.add_column("source", key="source", width=26)
        t.add_column("id", key="id")
        t.focus()
        self.render_runs()
        self.calibrate()
        self.poll_runs()
        self.set_interval(5.0, self.render_runs)  # ages and running durations

    # ---- data --------------------------------------------------------

    async def load(self) -> None:
        statuses = RUN_FILTERS[self.filter][1]
        # Debugging sessions are hidden by default, so ask for more than a page
        # and widen until a page of real runs remains (or the tenant runs out).
        n = self.limit if self.show_debug else self.limit * 2
        try:
            while True:
                args_list = [["runs", "list", "-n", str(n)]]
                if statuses:
                    args_list = [a + ["--status", s] for a in args_list for s in statuses]
                batches = await asyncio.gather(*(snouty.run_json(a, ndjson=True) for a in args_list))
                fetched = sorted((r for b in batches for r in b), key=lambda r: r.get("created_at") or "", reverse=True)
                kept = [r for r in fetched if self.show_debug or not is_debugging(r)]
                exhausted = all(len(b) < n for b in batches)
                if len(kept) >= self.limit or exhausted or n >= self.limit * 8:
                    break
                n *= 2
            self.hidden_debug = 0 if self.show_debug else len(fetched) - len(kept)
            self.runs = kept[: self.limit]
            self.error = ""
        except snouty.SnoutyError as e:
            self.error = str(e)
        self.loaded = True
        oldest = min((r.get("created_at") for r in self.runs if r.get("created_at")), default=None)
        if oldest:
            try:
                rows = await snouty.run_json(["runs", "usage", "--after", oldest], ndjson=True)
                self.hours.update({r["run_id"]: r["hours"] for r in rows if r.get("run_id")})
            except snouty.SnoutyError:
                pass  # hours are a nice-to-have
        self.render_runs()

    @work(exclusive=True, group="runs")
    async def poll_runs(self) -> None:
        while True:
            await self.load()
            await self.load_build_starts()
            await asyncio.sleep(RUNS_POLL)

    @work(group="rate")
    async def calibrate(self) -> None:
        try:
            r = median_rate(await snouty.recent_usage())
        except snouty.SnoutyError:
            return
        if r:
            self.rate = r[0]
            self.render_runs()

    async def load_build_starts(self) -> None:
        """First build-log time for runs that have no usage figure yet (live, or just ended)."""
        need = [r["run_id"] for r in self.runs
                if r["run_id"] not in self.hours and r["run_id"] not in self.build_start
                and r.get("status") in ("in_progress", "completed", "cancelled", "incomplete")
                and (r.get("status") == "in_progress" or self._recent(r))]
        if not need:
            return
        got = await asyncio.gather(*(snouty.first_build_time(rid) for rid in need[:10]))
        for rid, ts in zip(need, got):
            if ts and (t := parse_ts(ts)):
                self.build_start[rid] = t
        self.render_runs()

    @staticmethod
    def _recent(r: dict) -> bool:
        # usage appears minutes after the end; older runs without it never get one
        done = parse_ts(r.get("completed_at"))
        return bool(done and (now() - done).total_seconds() < 3600)

    # ---- rendering ---------------------------------------------------

    def visible(self) -> list[dict]:
        q = self.query_text.lower()
        if not q:
            return self.runs

        def hay(r: dict) -> str:
            p = r.get("parameters") or {}
            return " ".join(
                str(x)
                for x in (
                    run_name(r), r.get("launcher"), r.get("launcher_display_name"), (r.get("creator") or {}).get("name"),
                    p.get("vcs.repo_name"), p.get("vcs.repo_owner"), p.get("vcs.version_id"), r.get("run_id"), r.get("description"),
                )
                if x
            ).lower()

        return [r for r in self.runs if q in hay(r)]

    def cells(self, r: dict):
        st = r.get("status") or "unknown"
        icon, style, _ = RUN_STATUS.get(st, RUN_STATUS["unknown"])
        p = r.get("parameters") or {}
        created = parse_ts(r.get("created_at"))
        done = parse_ts(r.get("completed_at"))
        took = fmt_dur((done or now()) - created) if created and (done or st in ("in_progress", "starting")) else "—"
        try:
            budget = float(p.get("antithesis.max_compute_hours") or 0)
        except ValueError:
            budget = 0
        used = self.hours.get(r.get("run_id"))
        hrs = Text()
        start = self.build_start.get(r.get("run_id"))
        if used is not None:
            hrs.append(f"{used:.1f}")
        elif start:
            est = max(0.0, ((done or now()) - start).total_seconds() / 3600) * self.rate
            hrs.append(f"~{est:.1f}", style="cyan")
        elif st == "starting":
            hrs.append("queued", style="yellow")
        elif st == "in_progress":
            hrs.append("…", style="cyan")  # build hasn't started, or its time is loading
        else:
            hrs.append("—", style="dim")
        if budget:
            hrs.append(f" / {budget:g}", style="dim")
        repo = p.get("vcs.repo_name")
        sha = (p.get("vcs.version_id") or "")[:7]
        source = f"{repo} {sha}".strip() if repo else "—"
        return (
            Text(icon, style=style),
            Text(created.astimezone().strftime("%b %d %H:%M") if created else "—"),
            Text(fmt_age(created), style="dim"),
            Text(took, style="cyan" if not done and st == "in_progress" else ""),
            hrs,
            Text((r.get("launcher_display_name") or r.get("launcher") or "—")[:18]),
            Text(((r.get("creator") or {}).get("name") or "—")[:14], style="dim"),
            Text(run_name(r)[:36], style="bold" if st == "in_progress" else ""),
            Text(source[:26], style="dim"),
            Text(r.get("run_id") or "", style="dim"),
        )

    def render_runs(self) -> None:
        t = self.query_one("#runs", DataTable)
        runs = self.visible()
        ids = [r["run_id"] for r in runs]
        cur = self._row_ids[t.cursor_row] if self._row_ids and t.cursor_row < len(self._row_ids) else None
        if ids != self._row_ids:
            t.clear()
            for r in runs:
                t.add_row(*self.cells(r), key=r["run_id"])
            self._row_ids = ids
            want = self.select if self.select in ids else cur
            if want in ids:
                t.move_cursor(row=ids.index(want))
                self.select = None
        else:
            cols = ["st", "created", "age", "took", "hours", "launcher", "by", "name", "source", "id"]
            for r in runs:
                for col, val in zip(cols, self.cells(r)):
                    t.update_cell(r["run_id"], col, val)
        s = Text()
        if not self.loaded:
            s.append("loading runs…", style="yellow")
        elif self.error:
            s.append(f"runs list: {self.error[:150]}", style="red")
        else:
            counts: dict[str, int] = {}
            for r in self.runs:
                counts[r.get("status") or "unknown"] = counts.get(r.get("status") or "unknown", 0) + 1
            s.append(f"{len(runs)} of {len(self.runs)} most recent runs")
            s.append(f" · filter: {RUN_FILTERS[self.filter][0]}", style="bold")
            if self.show_debug:
                s.append(" · incl. debugging sessions", style="bold")
            elif self.hidden_debug:
                s.append(f" · debugging sessions hidden (d)", style="dim")
            if self.query_text:
                s.append(f' · "{self.query_text}"', style="bold")
            for st, (icon, style, label) in RUN_STATUS.items():
                if counts.get(st):
                    s.append(f"  {icon} {counts[st]} {label}", style=style)
            s.append("   enter: open · n: load 50 more", style="dim")
        self.query_one("#runs-summary", Static).update(s)

    # ---- actions -----------------------------------------------------

    def action_filter(self, which: str) -> None:
        self.filter = which
        self.runs, self._row_ids, self.loaded = [], [], False
        self.render_runs()
        self.poll_runs()

    def action_toggle_debug(self) -> None:
        self.show_debug = not self.show_debug
        self.notify("showing debugging sessions" if self.show_debug else "hiding debugging sessions")
        self.runs, self._row_ids, self.loaded = [], [], False
        self.render_runs()
        self.poll_runs()

    def action_more(self) -> None:
        self.limit += 50
        self.notify(f"loading {self.limit} runs…")
        self.poll_runs()

    def action_refresh(self) -> None:
        self.poll_runs()

    def action_search(self) -> None:
        s = self.query_one("#runs-search", Input)
        s.add_class("visible")
        s.focus()

    def action_clear_search(self) -> None:
        s = self.query_one("#runs-search", Input)
        s.value = ""
        self.query_text = ""
        s.remove_class("visible")
        self.query_one("#runs", DataTable).focus()
        self.render_runs()

    @on(Input.Changed, "#runs-search")
    def search_changed(self, ev: Input.Changed) -> None:
        self.query_text = ev.value.strip()
        self.render_runs()

    @on(Input.Submitted, "#runs-search")
    def search_submitted(self, ev: Input.Submitted) -> None:
        if not self.query_text:
            ev.input.remove_class("visible")
        self.query_one("#runs", DataTable).focus()

    @on(DataTable.RowSelected, "#runs")
    def row_selected(self, ev: DataTable.RowSelected) -> None:
        self.app.push_screen(RunScreen(ev.row_key.value))

class AtuiApp(App):
    TITLE = "atui"
    CSS = """
    #top { height: auto; max-height: 50%; }
    #run-panel { width: 1fr; border: round $primary; padding: 0 1; height: auto; }
    #right { width: 1fr; height: auto; }
    #compute { border: round $primary; padding: 0 1; height: auto; }
    #images-scroll { border: round $primary; padding: 0 1; height: auto; max-height: 14; }
    #mid { height: 1fr; }
    #parents { width: 40; border: round $secondary; }
    #props-box { width: 1fr; }
    #props { height: 1fr; }
    #summary { height: 1; }
    #props-empty { height: 1fr; content-align: center middle; text-align: center; padding: 0 4; display: none; }
    #search { display: none; height: 3; }
    #search.visible { display: block; }
    #runs-summary { height: 1; padding: 0 1; }
    #runs-search { display: none; height: 3; }
    #runs-search.visible { display: block; }
    #runs { height: 1fr; }
    #feed { height: 7; border: round $secondary; }
    #out-head { padding: 0 1; height: auto; }
    #out { height: 1fr; }
    #out-wait { height: 1fr; content-align: center middle; padding: 0 4; }
    #out-status { height: 1; padding: 0 1; }
    #prop-head { padding: 1 1; height: auto; border: round $primary; }
    #samples { height: 1fr; }
    #prop-hint { height: auto; padding: 0 1; }
    ExecPrompt { align: center middle; }
    #exec-box { width: 100; max-width: 95%; height: auto; border: thick $primary; padding: 1 2; background: $surface; }
    #exec-box Static { width: 100%; }
    #exec-box .exec-note { margin-bottom: 1; }
    #exec-host { width: 100%; }
    """
    BINDINGS = [Binding("q", "quit", "Quit")]

    def __init__(self, run_id: str | None = None) -> None:
        super().__init__()
        self.start_run = run_id

    def on_mount(self) -> None:
        self.push_screen(RunScreen(self.start_run) if self.start_run else RunListScreen())

    async def on_unmount(self) -> None:
        await snouty.shutdown()


def main() -> None:
    ap = argparse.ArgumentParser(description="Live TUI for Antithesis runs (uses snouty).")
    ap.add_argument("run_id", nargs="?", help="open this run directly; omit to browse the tenant's runs")
    ap.add_argument("--latest", action="store_true", help="open the most recent run directly")
    ap.add_argument("--profile", help="snouty settings profile")
    args = ap.parse_args()
    if args.profile:
        snouty.GLOBAL_ARGS += ["--profile", args.profile]
    run_id = args.run_id
    if not run_id and args.latest:
        rows = asyncio.run(snouty.run_json(["runs", "list", "-n", "1"], ndjson=True))
        if not rows:
            raise SystemExit("no runs found")
        run_id = rows[0].get("run_id")
    AtuiApp(run_id).run()


if __name__ == "__main__":
    main()
