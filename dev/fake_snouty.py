#!/usr/bin/env python3
"""Replays a recorded run as if live. Time zero is the mtime of $FAKE_DIR/t0."""
import json, os, sys, time, random
from datetime import datetime, timezone, timedelta
D = os.environ["FAKE_DIR"]  # fixtures from dev/record.sh
T0 = os.path.getmtime(os.path.join(D, "t0"))
t = lambda: time.time() - T0
BUILD_AT, LIVE_AT, STREAM_AT, END_AT = 4, 22, 26, 80
iso = lambda ts: datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")
args = [a for a in sys.argv[1:] if a != "--json"]
props = [json.loads(l) for l in open(f"{D}/props.ndjson")]
random.seed(7)
# each property is revealed at a time in the live window; failing ones a bit later
reveal = {p["id"]: STREAM_AT + 2 + random.random() * (END_AT - STREAM_AT - 8) for p in props}
pending_props = set(random.sample([p["id"] for p in props if p["status"] == "Passing"], 6))

def out(o): print(json.dumps(o), flush=True)

def show():
    s = json.load(open(f"{D}/show.json"))
    s["created_at"] = s["started_at"] = iso(T0)
    s.pop("completed_at", None); s.pop("sub_status", None)
    if t() < LIVE_AT: s["status"] = "starting"
    elif t() < END_AT: s["status"] = "in_progress"; s["sub_status"] = "Ready"
    else: s["status"] = "completed"; s["completed_at"] = iso(T0 + END_AT)
    return s

def prop_now(p):
    q = dict(p); frac = min(1, (t() - STREAM_AT) / (END_AT - STREAM_AT))
    if t() < reveal[p["id"]]:
        return None
    q["example_count"] = int(p["example_count"] * frac); q["counterexample_count"] = int(p["counterexample_count"] * frac)
    if p["id"] in pending_props and t() < END_AT: q["status"] = "Pending"
    return q

cmd = args[1] if args and args[0] == "runs" else None
if cmd == "show" and "--web" not in args:
    print(json.dumps(show(), indent=2))
elif cmd == "properties":
    for p in props:
        if (q := prop_now(p)): out(q)
elif cmd == "build-logs":
    if t() < BUILD_AT:
        print("no build logs yet", file=sys.stderr); sys.exit(1)
    rows = [json.loads(l) for l in open(f"{D}/build.ndjson")]
    first = datetime.fromisoformat(rows[0]["timestamp"].replace("Z", "+00:00")).timestamp()
    last = datetime.fromisoformat(rows[-1]["timestamp"].replace("Z", "+00:00")).timestamp()
    span = LIVE_AT - 2 - BUILD_AT
    for r in rows:
        rel = (datetime.fromisoformat(r["timestamp"].replace("Z", "+00:00")).timestamp() - first) / (last - first) * span
        wait = BUILD_AT + rel - t()
        if wait > 0: time.sleep(wait)
        r["timestamp"] = iso(T0 + BUILD_AT + rel); out(r)
elif cmd == "stream":
    while t() < STREAM_AT: time.sleep(0.5)
    print(f"the stream of run {args[2]} is open", file=sys.stderr, flush=True)
    order = sorted(props, key=lambda p: reveal[p["id"]])
    for p in order:
        w = reveal[p["id"]] - t()
        if w > 0: time.sleep(w)
        if w < -1: continue  # happened before this stream opened
        out({"event": "property", "property_id": p["id"], "name": p["name"]})
        for kind in ("examples", "counterexamples"):
            for e in (p.get(kind) or [])[:1]:
                if isinstance(e, dict) and "moment" in e:
                    out({"event": "sample", "property_id": p["id"], "kind": kind[:-1], "input_hash": e["moment"]["input_hash"], "vtime": e["moment"]["vtime"]})
        if p["id"] not in pending_props:
            out({"event": "verdict", "property_id": p["id"], "verdict": "passed" if p["status"] == "Passing" else "failed", "name": p["name"]})
    while t() < END_AT: time.sleep(0.5)
    for pid in pending_props:
        p = next(x for x in props if x["id"] == pid)
        out({"event": "verdict", "property_id": pid, "verdict": "passed", "name": p["name"]})
    out({"event": "completed", "run_id": args[2]})
elif cmd == "search" and "antithesis_setup" in " ".join(args):
    if t() < LIVE_AT: sys.exit(0)
    sys.stdout.write(open(f"{D}/setup.ndjson").read())
elif cmd == "usage" and len(args) > 2 and not args[2].startswith("-"):
    if t() < END_AT: sys.exit(0)
    out({"run_id": args[2], "hours": 16.15, "start_time": iso(T0 + BUILD_AT), "end_time": iso(T0 + END_AT)})
else:
    os.execvp("snouty", ["snouty", *sys.argv[1:]])
