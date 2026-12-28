"""Replay the two corrections on the paused Refine snapshot, without writing to the run."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, ".")
from regen.v5 import knowledge
from regen.v5.work import foundation, pmtrace
sys.path.insert(0, "docs/pm-v5/prediction")
import legacy_demand as knowledge_demand
from audit import read, body

root = Path(sys.argv[1])
log = root/"log"
for name, sha in read(log/"archive.json").items():
    assert hashlib.sha256((log/name).read_bytes()).hexdigest()==sha
events = list(map(json.loads,(log/"timeline.jsonl").read_bytes().splitlines()))
selected = read(log/"cutoff/selected.json")
audit = knowledge.analyze(events,selected=selected)
old = read(root/"analysis/knowledge_details.json")
for k,v in old.items():
    if k!="rows":
        assert audit[k]==v,k

before = read(Path(__file__).with_name("refine.json"))["undefined_fact"]
frozen = {r["event"]:r for r in before}
base = root/"work/state/foundation"
assert hashlib.sha256((base/"base.sqlite").read_bytes()).hexdigest()==read(log/"foundation.json")["sha256"]
db,version = foundation.active(base)
event = {e["event_id"]:e for e in events}
diff = []
with closing(db):
    for eid,old in frozen.items():
        request = event[eid]
        ranking = event[request["ranking_id"]]
        d = event[request["demand_id"]]
        p = event[d["probe_event_id"]]
        diag = (root/"work"/p["diagnostic"]).read_bytes()
        assert hashlib.sha256(diag).hexdigest()==d["diagnostic_hash"]
        signal = knowledge_demand.analyze(dict(d,event_type="probe_finished"), d["status"],
                                          body(root,p), diag.decode("utf-8",errors="replace"))
        signal["scope_versions"] = d.get("scope_versions") or {}
        assert pmtrace.fingerprint(signal)==d["signal_hash"] and signal["missing"]==old["missing"]
        assert ranking["limit"]==4 and request["origin_filter"]=="all"
        # These ten archived requests all returned zero base hits. Preserve
        # their generated candidates and the original mixed display capacity.
        generated = [h["name"] for h in request["hits"]]
        assert ranking["base_returned"]==0 and generated==old["hits"]
        candidates = knowledge_demand.base_hits(signal,db,version,4,namespace_hints=True) if d["arch"] else []
        direct = bool(generated and generated[0]==signal["missing"].split(".")[-1])
        n = min(len(candidates),max(int(not direct),2,4-len(generated)))
        current = candidates[:n]
        for h in current:
            binding = foundation.resolve(db,h["name"])
            assert h["id"]=="Base_"+str(binding["id"]) and h["version"]==version
        names = [h["name"] for h in current]
        diff.append(dict(target=old["target"],missing=old["missing"],previous=generated,
                         suggested=names, new_count=len(generated[:4-n])+n,
                         matched_later=sorted(set(names)&set(old["later_spellings"]))))
print(json.dumps(dict(namespace=diff,empty_before=sum(not x["previous"] for x in diff),
                      empty_after=sum(not x["new_count"] for x in diff),
                      later_matches=sum(bool(x["matched_later"]) for x in diff),
                      cross_attempt=audit["cross_attempt"],
                      named_references={k:v for k,v in audit["named_references"].items() if k!="details"}),
                 indent=2,sort_keys=True))
