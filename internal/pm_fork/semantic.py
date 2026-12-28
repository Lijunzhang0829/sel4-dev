"""Offline semantic inventory for internal forks of quiescent v5 campaigns.

The parent snapshot store binds the actual files, including heap bytes. This
module records the warm-up recipe, not a dump of a live ML process. A Resident
cost hint is never a proof receipt. A Probe source identifies only the prefix,
never a candidate body to execute. Live locks, pending clients, and the ML
step cache must be recreated or discarded by the launcher.
"""
from graphlib import TopologicalSorter
import json
from pathlib import Path
import re

from regen.v5.prewarm.start import verify_receipt
from regen.v5.tooling.vero.isabelle.campaign_log import recovery_index
from regen.v5.work import routing
from regen.v5.work.pmtrace import fingerprint


def _read(path):
    if path.resolve() != path or not path.is_file():
        raise ValueError(f"Missing or unsafe semantic record: {path}")
    return json.loads(path.read_bytes())


def _inputs(lane):
    # Recent requests are far more likely to contain the LRU prefixes. Fall
    # back to the actual archive even when the last log record was torn.
    log = lane / "probes.jsonl"
    seen = set()
    if log.is_file() and not log.is_symlink():
        for line in reversed(log.read_bytes().splitlines()):
            try:
                event = json.loads(line)
            except ValueError:
                continue
            run = event.get("run")
            if (event.get("prefix_bytes") and isinstance(run, str)
                    and re.fullmatch("[a-f0-9]{32}", run) and run not in seen):
                seen.add(run)
                path = lane / run / "input"
                if path.exists():
                    yield path
    for path in sorted(lane.glob("*/input")):
        if path.parent.name not in seen:
            yield path


def _sources(lane, keys):
    """Locate a deterministic witness for each archived LRU key across generations."""
    pending = set(keys)
    found = {}
    for path in _inputs(lane) if pending else ():
        if path.is_symlink() or path.parent.is_symlink() or not path.is_file():
            raise ValueError(f"Unsafe Probe input: {path}")
        raw = path.read_text()
        if len(raw) < 34 or raw[33] not in "01" or raw[:32] != path.parent.name:
            continue
        parts = raw[34:].split(chr(1))[:-1]
        for i, part in enumerate(parts, 1):
            if not part.endswith("\n"):
                break
            key = fingerprint([raw[33], parts[:i]])
            if key in pending:
                found[key] = dict(run=path.parent.name, context=raw[33], segments=i)
                pending.remove(key)
                if not pending:
                    return found
    return found


def _probes(state, warnings):
    probes = {}
    for lane in sorted(state.glob("probe*")):
        if not re.fullmatch(r"probe(?:-long|-[1-9][0-9]*)?", lane.name):
            continue
        if lane.resolve() != lane or not lane.is_dir():
            raise ValueError(f"Unsafe Probe lane: {lane}")
        path = lane / "prefixes.json"
        if not path.exists():
            warnings.append(f"{lane.name}: no saved prefix index, cold start only")
            continue
        hints = _read(path)
        keys = hints["keys"]
        if (not isinstance(keys, list) or len(keys) > 128 or
                any(not re.fullmatch("[a-f0-9]{64}", key) for key in keys) or
                len(keys) != len(set(keys))):
            raise ValueError(f"Invalid Probe cache order: {lane.name}")
        generation = lane / "generation"
        if generation.is_symlink():
            raise ValueError(f"Unsafe Probe generation: {generation}")
        current = generation.read_text().strip() if generation.exists() else None
        if current and current != hints["generation"]:
            warnings.append(f"{lane.name}: prefix hints from a retired generation")
        sources = _sources(lane, keys)
        missing = sorted(set(keys) - sources.keys())
        if missing:
            warnings.append(f"{lane.name}: {len(missing)} prefix witnesses unavailable")
        probes[lane.name] = dict(generation=hints["generation"], observed=current,
                                 keys=keys, count=len(keys), keys_sha256=fingerprint(keys),
                                 sources=sources, missing=missing)
    return probes


def _residents(home, versions, warnings):
    residents = {}
    for endpoint in sorted(home.glob("service*.json")):
        match = re.fullmatch(r"service(?:-([1-9][0-9]*))?\.json", endpoint.name)
        if not match:
            continue
        service = _read(endpoint)
        lane = int(match[1] or 1)
        generation = Path(service["path"]).name
        if (service.get("lane", lane) != lane or
                not re.fullmatch("[a-f0-9]{32}", generation)):
            raise ValueError(f"Invalid Resident endpoint: {endpoint.name}")
        folder = home / "services" / generation
        cost = folder / "cost.json"
        loaded = _read(cost).get("versions", {}) if cost.exists() else {}
        pinned = service.get("pinned", {})
        stale = sorted(k for k, v in pinned.items() if versions.get(k) != v)
        if stale:
            warnings.append(f"{endpoint.name}: incompatible pinned versions")
        residents[endpoint.name] = dict(lane=lane, generation=generation, versions=loaded,
                                        pinned=pinned, checkpoint=service.get("checkpoint"),
                                        stale_pins=stale, retired=(folder/"stop").exists()
                                        or (folder/"exit.json").exists())
    return residents


def capture(root: Path) -> dict:
    """Return a relocatable summary of recorded v5 semantic state before retirement."""
    state = Path(root).resolve() / "work/state"
    home = state / "refine"
    if home.resolve() != home:
        raise ValueError("Unsafe semantic state path")
    path = home / "selected.json"
    selected = _read(path) if path.exists() else {}
    dag = {key: item["imports"] for key, item in selected.items()}
    order = list(TopologicalSorter(dag).static_order())
    if set(order) != set(selected):
        raise ValueError("Missing selected import")
    versions = routing.versions(order, selected)
    libraries = sorted({"Library_" + fingerprint(lib) for item in selected.values()
                        for lib in item.get("libraries", [])})
    warnings = []
    probes = _probes(state, warnings)
    residents = _residents(home, versions, warnings)
    heaps = {}
    index = recovery_index(home)
    for run, obj in sorted(index["objects"].items()):
        folder = home / "runs" / run
        inputs = _read(folder / "manifest.json")["inputs"]
        result = _read(folder / "result.json")
        # Candidate only. The v5 loader verifies the image, parent and theory
        # identities under its own lease before actually mapping any heap.
        compatible = bool(inputs and inputs.items() <= selected.items() and
                          set(inputs) == set(result["ids"]) and result["run"] == run and
                          result["status"] == "passed" and result["returncode"] == 0 and
                          (result["operation"] == "checkpoint" or
                           (result["operation"] == "build" and "recovery.json" in index["heaps"][run])))
        heaps[run] = dict(**obj, targets=len(inputs), compatible=compatible,
                          metadata=index["heaps"][run])
    if selected and not any(h["compatible"] for h in heaps.values()):
        warnings.append("No matching Resident heap, all selected targets require reconstruction")
    return dict(selected=len(selected), versions=versions, selection_hash=fingerprint(versions),
                libraries=libraries, probes=probes, residents=residents, heaps=heaps,
                warnings=warnings)


def verify(root: Path, summary: dict) -> None:
    if capture(root) != summary:
        raise ValueError("Semantic snapshot differs from recorded state")


def validate_rebuilt(summary: dict, reconstruction: dict) -> None:
    """Compare a trusted v5 reconstruction.json with the fork's warm-up recipe."""
    if reconstruction.get("status") != "reconstruction_verified":
        raise ValueError("Missing successful reconstruction")
    receipt = reconstruction["receipt"]
    probes = summary["probes"]
    heaps = {run: obj for run, obj in summary["heaps"].items() if obj["compatible"]}
    verify_receipt(dict(verified_targets=summary["selected"],
                        recovery=dict(probes=probes, heaps=heaps, objects=heaps)), receipt)
    if (receipt["selection_hash"] != summary["selection_hash"] or
            receipt.get("libraries") != len(summary["libraries"]) or
            (receipt["heap"] and receipt["pinned"] != heaps[receipt["heap"]]["targets"])):
        raise ValueError("Resident context mismatch")
    if set(receipt["probes"]) != set(probes):
        raise ValueError("Probe topology mismatch")
    for name, old in probes.items():
        new = receipt["probes"][name]
        if (old["missing"] or not new.get("generation") or new["generation"] == old["generation"]
                or new.get("count") != old["count"] or new.get("keys_sha256") != old["keys_sha256"]):
            raise ValueError(f"Probe reconstruction mismatch: {name}")
