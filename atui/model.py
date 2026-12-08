"""In-memory model of one Antithesis run, fed by snouty."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

TERMINAL = {"completed", "cancelled", "incomplete", "unknown"}

# Standard tier, measured over this tenant's recent runs: compute hours accrue at
# a constant rate per wall-clock hour of billable time. Recalibrated at startup.
DEFAULT_RATE = 48.0


def median_rate(rows: list[dict]) -> tuple[float, int] | None:
    """Median compute hours per wall-clock hour over finished runs' usage: (rate, samples)."""
    ratios = []
    for r in rows:
        a, b = parse_ts(r.get("start_time")), parse_ts(r.get("end_time"))
        if a and b and (b - a).total_seconds() > 60:
            ratios.append(r["hours"] / ((b - a).total_seconds() / 3600))
    if not ratios:
        return None
    ratios.sort()
    return ratios[len(ratios) // 2], len(ratios)


def parse_ts(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class Sample:
    kind: str  # "example" | "counterexample"
    input_hash: str | None = None
    vtime: float | None = None
    value: object = None

    @property
    def is_moment(self) -> bool:
        return self.input_hash is not None


@dataclass
class Prop:
    id: str
    name: str
    status: str = "pending"  # passing | failing | pending
    group: str | None = None
    category: str | None = None
    examples: int = 0
    counterexamples: int = 0
    is_event: bool = True
    samples: list[Sample] = field(default_factory=list)
    changed_at: datetime | None = None  # last time the stream touched it

    @property
    def parent(self) -> str:
        return self.group or self.category or "Other"

    @property
    def short_name(self) -> str:
        """Name without a redundant `<group>: ` prefix."""
        if self.group and self.name.startswith(self.group + ": "):
            return self.name[len(self.group) + 2 :]
        return self.name

    @property
    def assertion_message(self) -> str | None:
        """The SDK assertion message, for SDK-assertion groups."""
        if self.category == "Antithesis SDK" and self.group and self.name.startswith(self.group + ": "):
            return self.short_name
        return None

    def add_sample(self, s: Sample) -> None:
        key = (s.kind, s.input_hash, s.vtime, json.dumps(s.value, sort_keys=True, default=str))
        for o in self.samples:
            if (o.kind, o.input_hash, o.vtime, json.dumps(o.value, sort_keys=True, default=str)) == key:
                return
        self.samples.append(s)


def _samples_from(raw: list | None, kind: str) -> list[Sample]:
    out = []
    for item in raw or []:
        if isinstance(item, dict) and "moment" in item:
            m = item["moment"]
            out.append(Sample(kind, str(m.get("input_hash")), m.get("vtime")))
        elif item not in (None, []):
            out.append(Sample(kind, value=item))
    return out


def prop_from_api(d: dict) -> Prop:
    p = Prop(
        id=d["id"],
        name=d.get("name") or d["id"],
        status=(d.get("status") or "Pending").lower(),
        group=d.get("group"),
        category=d.get("category"),
        examples=d.get("example_count") or 0,
        counterexamples=d.get("counterexample_count") or 0,
        is_event=bool(d.get("is_event", True)),
    )
    for s in _samples_from(d.get("examples"), "example") + _samples_from(d.get("counterexamples"), "counterexample"):
        p.add_sample(s)
    return p


@dataclass
class Image:
    name: str  # name:tag as written in the compose file
    digest: str = ""
    registry: str = ""
    cache: str | None = None  # hit | miss | not_consulted
    instrumented: str | None = None  # e.g. "native", "Java"
    pinned: bool = False
    pushed: bool = False


@dataclass
class Phase:
    key: str
    label: str
    started: datetime | None = None
    ended: datetime | None = None
    detail: str = ""
    done: bool = False  # finished even though its end time is unknown
    upper_bound: bool = False  # duration is an upper bound (start not observed)

    @property
    def state(self) -> str:
        if self.ended or self.done:
            return "done"
        if self.started:
            return "active"
        return "waiting"


METRIC_RE = re.compile(r"^\[METRICS\] (\{.*\})\s*$")
STATUS_RE = re.compile(r"^\[STATUS\] (\{.*\})\s*$")
IMAGE_LINE_RE = re.compile(r'^\s*"([^"]+)",?\s*$')


class RunModel:
    def __init__(self, run_id: str) -> None:
        self.run_id = run_id
        self.info: dict = {}
        self.props: dict[str, Prop] = {}
        self.images: dict[str, Image] = {}  # keyed by short name (compose service image name)
        self.config_image: str | None = None
        # Raw observations; phases are derived from these on every render.
        self.build_ready_ts: datetime | None = None
        self.build_logs_done = False  # build-log stream ended (for runs with no build, e.g. debugging)
        # The API's status says little about phases: `starting` is only the
        # queue, and a test run is `in_progress`/`Ready` from before its build
        # until it ends. So testing's start is inferred from what we observe:
        self.created_first: datetime | None = None  # created_at changes when the run leaves the queue
        self.setup_pending_seen = False  # a search after the build found no setup_complete yet
        self.setup_seen_ts: datetime | None = None  # when we first found setup_complete
        self.results_from_empty = False  # first property load was empty: we saw results start
        self.first_result_ts: datetime | None = None  # first streamed sample/verdict
        self.build_step = ""  # current [METRICS] step during build
        self.setup_event: dict | None = None
        self.setup_missing = False  # run ended with no setup_complete event
        self.first_build_ts: datetime | None = None
        self.usage: dict | None = None
        self.rate = DEFAULT_RATE
        self.rate_samples = 0
        self.stream_state = "waiting"  # waiting | open | closed | error | done
        self.feed: list[str] = []
        self._in_image_block = False
        self._instr: dict[str, str] = {}

    # ---- run metadata -------------------------------------------------

    @property
    def status(self) -> str:
        return self.info.get("status", "…")

    @property
    def sub_status(self) -> str | None:
        return self.info.get("sub_status")

    @property
    def params(self) -> dict:
        return self.info.get("parameters") or {}

    @property
    def terminal(self) -> bool:
        return self.status in TERMINAL

    @property
    def ready(self) -> bool:
        if self.status != "in_progress":
            return False
        ss = self.sub_status
        return ss is None or ss.lower() == "ready"

    @property
    def title(self) -> str:
        p = self.params
        return p.get("antithesis.test_name") or self.info.get("description") or p.get("antithesis.event_description") or ""

    @property
    def budget(self) -> float | None:
        try:
            v = float(self.params.get("antithesis.max_compute_hours", "0"))
        except ValueError:
            return None
        return v or None

    def apply_show(self, info: dict) -> None:
        self.info = info
        c = parse_ts(info.get("created_at"))
        if c and (not self.created_first or c < self.created_first):
            self.created_first = c

    @property
    def testing_started(self) -> datetime | None:
        """When testing began, if we watched it happen (accurate to a poll)."""
        cands = []
        if self.setup_pending_seen and self.setup_seen_ts:
            cands.append(self.setup_seen_ts)
        if self.results_from_empty and self.first_result_ts and (
            not self.build_ready_ts or self.first_result_ts > self.build_ready_ts
        ):
            cands.append(self.first_result_ts)
        return min(cands) if cands else None

    @property
    def joined_late(self) -> bool:
        """Testing had already started when we attached, so its start is unknown."""
        if self.testing_started:
            return False
        if self.terminal:
            return True
        return bool(self.setup_event) and not self.setup_pending_seen

    @property
    def phases(self) -> dict[str, Phase]:
        created = self.created_first or parse_ts(self.info.get("created_at"))
        ended = parse_ts(self.info.get("completed_at")) if self.terminal else None
        status = self.info.get("status")
        past_starting = bool(self.info) and status != "starting"

        q = Phase("queued", "Queued", started=created)
        # Leaving `starting` isn't the end of the wait: provisioning continues
        # until the build begins. Only runs with no build at all end it early.
        q.ended = self.first_build_ts or (created if past_starting and self.build_logs_done else None)
        if not q.ended and ended:
            q.ended = ended

        b = Phase("build", "Build images", started=self.first_build_ts, ended=self.build_ready_ts)
        if self.build_ready_ts:
            b.detail = f"{len(self.images)} images"
        elif self.first_build_ts:
            b.detail = self.build_step.replace("_", " ")
        elif self.build_logs_done and past_starting:
            b.done, b.detail = True, "no build logs for this run"
        if b.started and not b.ended and ended:
            b.ended = ended

        s = Phase("setup", "Setup", started=self.build_ready_ts)
        t = Phase("fuzz", "Testing")
        if self.testing_started:
            s.ended = self.testing_started
            t.started = self.testing_started
        elif self.joined_late:
            # Testing was under way before we attached: we can't tell exactly
            # when setup ended. Show testing time as an upper bound.
            s.done = True
            s.detail = "finished before attach"
            t.started = self.build_ready_ts or created
            t.upper_bound = True
        if s.started and not s.ended and not s.done and ended:
            s.ended = ended
        if t.started and not t.ended and ended:
            t.ended = ended

        d = Phase("done", "Finished", started=ended, ended=ended, detail=status if ended else "")
        return {p.key: p for p in (q, b, s, t, d)}

    def props_waiting(self) -> tuple[str, str] | None:
        """Why there are no properties yet: (headline, explanation), or None if there are some."""
        if self.props:
            return None
        ph = self.phases
        if not self.info:
            return ("Connecting to the run…", "")
        if self.terminal:
            return ("No properties", f"The run ended ({self.status}) without reporting any property results.")
        later = "Properties appear once testing starts, when the system under test begins reporting assertions."
        if ph["build"].state == "active":
            return ("Building images", later)
        if ph["build"].state == "waiting":
            return ("Queued", "Waiting for capacity before the images are built. " + later)
        if not ph["fuzz"].started and not self.setup_event:
            return ("Setup in progress", "The system under test is starting up and hasn't reported setup_complete yet. " + later)
        return ("Testing started", "Waiting for the first property results to arrive…")

    # ---- compute ------------------------------------------------------

    def compute_used(self) -> tuple[float | None, bool]:
        """(hours, is_estimate)."""
        if self.usage:
            return float(self.usage["hours"]), False
        start = self.first_build_ts or (
            parse_ts(self.info.get("started_at")) if self.build_logs_done and self.status != "starting" else None
        )
        if not start:
            return None, True
        end = parse_ts(self.info.get("completed_at")) if self.terminal else now()
        end = end or now()
        hrs = max(0.0, (end - start).total_seconds() / 3600) * self.rate
        return hrs, True

    def calibrate(self, rows: list[dict]) -> None:
        r = median_rate(rows)
        if r:
            self.rate, self.rate_samples = r

    # ---- build logs ---------------------------------------------------

    def apply_build_line(self, row: dict) -> None:
        text: str = row.get("text") or ""
        ts = parse_ts(row.get("timestamp"))
        if ts and not self.first_build_ts:
            self.first_build_ts = ts

        if self._in_image_block:
            m = IMAGE_LINE_RE.match(text)
            if m:
                self._add_image_ref(m.group(1))
                return
            self._in_image_block = False
        if text.startswith("Extracted the following images from the config image"):
            self._in_image_block = True
            return

        if m := METRIC_RE.match(text):
            try:
                metric = json.loads(m.group(1))
            except json.JSONDecodeError:
                return
            for k, v in metric.items():
                if v == "start":
                    self.build_step = k
                if k.endswith("_pin") and v == "done":
                    if img := self.images.get(k[: -len("_pin")]):
                        img.pinned = True
                if k.endswith("_push_input_image") and v == "done":
                    if img := self.images.get(k[: -len("_push_input_image")]):
                        img.pushed = True
            return

        if m := STATUS_RE.match(text):
            try:
                st = json.loads(m.group(1))
            except json.JSONDecodeError:
                return
            self._apply_status(st, ts)

    def _add_image_ref(self, ref: str) -> None:
        # e.g. docker.io/library/postgres:12.22@sha256:... or driver:latest@sha256:...
        name_tag, _, digest = ref.partition("@")
        path, _, tag = name_tag.rpartition(":") if ":" in name_tag.rsplit("/", 1)[-1] else (name_tag, "", "")
        registry, _, short = path.rpartition("/")
        img = self.images.setdefault(short, Image(name=f"{short}:{tag}" if tag else short))
        img.digest = digest
        img.registry = registry

    def _apply_status(self, st: dict, ts: datetime | None) -> None:
        for key in ("planned_images", "pulled_images"):
            for p in st.get(key) or []:
                f = p.get("from") or {}
                short = f.get("name")
                if not short:
                    continue
                if short == "snouty-config" or (self.config_image and short == self.config_image):
                    self.config_image = p.get("locked_reference") or short
                    continue
                img = self.images.setdefault(short, Image(name=f"{short}:{f.get('tag','')}".rstrip(":")))
                if p.get("cache"):
                    img.cache = p.get("cache")
                if short in self._instr:
                    img.instrumented = self._instr[short]
                img.digest = img.digest or f.get("digest", "")
                img.registry = img.registry or f.get("registry", "")
        if "symbol_catalogs" in st:
            for c in st["symbol_catalogs"]:
                lang = (c.get("globals") or {}).get("language") or "yes"
                self._instr[c.get("image", "")] = lang
                if img := self.images.get(c.get("image", "")):
                    img.instrumented = lang
        if st.get("ready") is True:
            self.build_ready_ts = ts or now()

    # ---- properties ---------------------------------------------------

    def apply_properties(self, rows: list[dict]) -> None:
        for d in rows:
            fresh = prop_from_api(d)
            old = self.props.get(fresh.id)
            if old:
                for s in old.samples:
                    fresh.add_sample(s)
                fresh.changed_at = old.changed_at
            self.props[fresh.id] = fresh

    def apply_stream(self, ev: dict) -> str | None:
        """Apply one `snouty runs stream --json` event; return a feed line."""
        kind = ev.get("event")
        pid = ev.get("property_id")
        t = now()
        if kind in ("sample", "verdict") and not self.first_result_ts:
            self.first_result_ts = t
        if kind == "property":
            p = self.props.setdefault(pid, Prop(id=pid, name=ev.get("name") or pid))
            prefix, sep, _ = p.name.partition(": ")
            if sep and not p.group and prefix.endswith("assertions"):
                # Until the next full refresh, infer the SDK group from the name.
                p.group, p.category = prefix, "Antithesis SDK"
            p.changed_at = t
            return f"[cyan]new[/]       {p.name}"
        if kind == "sample":
            p = self.props.setdefault(pid, Prop(id=pid, name=pid))
            s = Sample(ev.get("kind", "example"), ev.get("input_hash"), ev.get("vtime"), ev.get("value"))
            p.add_sample(s)
            if s.kind == "counterexample":
                p.counterexamples = max(p.counterexamples, 1)
            else:
                p.examples = max(p.examples, 1)
            p.changed_at = t
            where = f"{s.input_hash} @ {s.vtime:.2f}" if s.is_moment and s.vtime is not None else json.dumps(s.value)[:40]
            colour = "red" if s.kind == "counterexample" else "green"
            return f"[{colour}]{s.kind:<14}[/] {p.name}  [dim]{where}[/]"
        if kind == "verdict":
            p = self.props.setdefault(pid, Prop(id=pid, name=ev.get("name") or pid))
            p.status = "passing" if ev.get("verdict") == "passed" else "failing"
            p.changed_at = t
            colour = "green" if p.status == "passing" else "bold red"
            return f"[{colour}]{ev.get('verdict'):<14}[/] {p.name}"
        if kind == "completed":
            self.stream_state = "done"
            return "[bold]run finalized[/]"
        return f"[dim]{json.dumps(ev)[:120]}[/]"

    def counts(self, parent: str | None = None) -> dict[str, int]:
        c = {"passing": 0, "failing": 0, "pending": 0}
        for p in self.props.values():
            if parent is None or p.parent == parent:
                c[p.status] = c.get(p.status, 0) + 1
        return c

    def parents(self) -> list[str]:
        # SDK assertion groups first, in a stable, familiar order.
        order = ["Always", "Sometimes", "Reachab", "Unreachab", "AlwaysOrUnreachable"]
        names = {p.parent for p in self.props.values()}

        def key(n: str):
            for i, o in enumerate(order):
                if n.startswith(o):
                    return (0, i, n)
            return (1, 0, n)

        return sorted(names, key=key)
