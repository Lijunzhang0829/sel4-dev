"""Opt-in, reversible filtering of generated helpers for lexical search only.

A history consumes *prior* workload events, never final proofs, benchmark labels,
the results of another retrieval policy, or provider proofs to predict cost.
"""
from collections import Counter, defaultdict
import json
import os


POLICIES = ("K0", "K1", "K2", "K3", "K4")
KINDS = ("selection_committed", "helper_decision", "board_need", "board_unneed",
         "library_read", "probe_queued", "probe_finished")


class History:
    """Clock advances by committed targets. No timers run in the background."""

    def __init__(self, total, bands=8, failures=8, scope="refine"):
        if min(total, bands, failures) < 1:
            raise ValueError("Expected positive inventory size, bands and threshold")
        self.width = (total + bands - 1) // bands
        self.threshold = failures
        self.scope = scope
        self.accepted = set()
        self.published = {}
        self.touched = {}
        self.needs = defaultdict(set)
        self.interest = defaultdict(set)
        self.failed = Counter()
        self.head = None
        self.problem = None
        self.seq = 0

    @property
    def count(self):
        return len(self.accepted)

    @property
    def stage(self):
        return max(0, self.count - 1) // self.width

    def observe(self, event):
        kind = event["event_type"]
        if kind == "selection_committed":
            if event.get("scope", self.scope) != self.scope:
                return
            # The experiment models monotone progress. Keep full retrieval if
            # a new generation, a missing transaction or a torn log intervenes.
            if (event["removed"] or event["replaced"] or self.accepted.intersection(event["added"])
                    or event["selection_seq"] != self.seq + 1):
                self.problem = "non_monotone_history"
                return
            self.seq += 1
            self.head = event["after"]
            self.accepted.update(event["added"])
            for target in event["added"]:
                self.published[target] = self.count
                for provider in event["direct_dependencies"][target]:
                    if provider.startswith("Library_"):
                        self.published.setdefault(provider, self.count)
            return
        target = event.get("logical_target") or next(iter(event.get("target_ids") or []), None)
        if not target or target in self.accepted:
            return
        if kind in ("board_need", "board_unneed"):
            providers = self.needs[target]
            if kind == "board_need":
                providers.add(event["provider"])
            else:
                providers.discard(event["provider"])
        elif kind == "probe_finished":
            if (event.get("probe_purpose") in ("proof", "helper")
                    and event["status"] in ("error", "timeout")):
                self.failed[target] += 1
        elif kind == "probe_queued":
            self.interest[target].update((p, None) for p in event.get("dependencies", []))
        elif kind in ("library_read", "helper_decision"):
            if kind == "helper_decision" and event["choice"] not in ("template", "import"):
                return
            provider = event.get("provider")
            if not provider or provider == "-":
                return
            key = provider, event.get("name") or None
            self.interest[target].add(key)
            if provider in self.published:
                self.touched[key] = self.count

    def pins(self):
        pins = {(p, None) for t, providers in self.needs.items() if t not in self.accepted
                for p in providers}
        for target, keys in self.interest.items():
            if target not in self.accepted:
                pins.update(keys)
        return pins


class Window:
    """K4 restores matches for this request only. No hit promotes itself."""

    def __init__(self, history, policy, target):
        if policy not in POLICIES:
            raise ValueError("Expected PM_RETIREMENT=K0..K4")
        self.history = history
        self.policy = policy
        self.pins = history.pins() if policy in ("K3", "K4") else set()
        self.pressure = history.failed[target] >= history.threshold
        self.stats = dict(policy=policy, accepted=history.count, stage=history.stage,
                          width=history.width, threshold=history.threshold, pressure=self.pressure,
                          eligible=0, active=0, dormant=0, reactivated=0, matching=0,
                          suppressed_matches=0, fallback=history.problem)

    def active(self, key):
        h = self.history
        p, _ = key
        born = h.published.get(p)
        if h.problem or self.policy == "K0" or born is None:
            return True
        if self.policy == "K1":
            return h.count - max(born, h.touched.get(key, 0), h.touched.get((p, None), 0)) < h.width
        return born > h.stage*h.width or key in self.pins or (p, None) in self.pins

    def admit(self, key, score, explicit):
        counts = self.stats
        counts["eligible"] += 1
        if score:
            counts["matching"] += 1
        if self.active(key):
            counts["active"] += 1
            return True
        counts["dormant"] += 1
        if self.policy == "K4" and (explicit or (self.pressure and score)):
            counts["reactivated"] += 1
            return True
        if score:
            counts["suppressed_matches"] += 1
        return False


def cursor(path):
    """Called under the selection lock. Never consume a later event."""
    if os.getenv("PM_RETIREMENT", "K0") == "K0":
        return None
    try:
        return path.stat().st_size
    except OSError:
        return 0


def pilot(inv, selected, target, report, end):
    """Rebuild the projection from the local journal for the small online pilot."""
    policy = os.getenv("PM_RETIREMENT", "K0")
    if policy == "K0" or end is None:
        return None
    from native import ROOT, tr
    h = History(len(inv.by_id), scope=inv.scope)
    try:
        with (ROOT/"state/timeline.jsonl").open("rb") as stream:
            while stream.tell() < end:
                line = stream.readline()
                if not line.endswith(b"\n") or stream.tell() > end:
                    raise ValueError("Partial journal record")
                event = json.loads(line)
                if event["event_type"] in KINDS:
                    h.observe(event)
        if h.accepted != selected.keys() or (selected and h.head != tr.fingerprint(selected)):
            h.problem = "snapshot_mismatch"
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        h.problem = "incomplete_history"
    window = Window(h, policy, target)
    window.stats["journal_bytes"] = end
    report["retirement"] = window.stats
    return window
