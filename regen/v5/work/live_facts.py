"""Context-bound, non-publishable Isabelle observations for Proof Library."""
import hashlib
import re
import subprocess
import sys

if __package__:
    from .native import ROOT, read_file, require, tr
else:
    from native import ROOT, read_file, require, tr


def _scope(run, body, script):
    """Bind to the bytes actually sent, including the resolved provider closure."""
    paths = list((ROOT / "state").glob("probe*/" + run + "/input"))
    if len(paths) != 1:
        return None
    raw = paths[0].read_bytes()
    before, _, last = raw[34:].rpartition(b"\x01")
    if raw[:32] != run.encode() or raw[33:34] != b"1" or last != body.encode():
        return None
    return hashlib.sha256(raw[33:34] + before + b"\x01" + script.encode()).hexdigest()


def lookup(mode, value="", *, target=None, deps=(), library_paths=(), prefix_paths=(),
           context=None, limit=6):
    """Replay an optional trusted Isar fragment, then query that precise state.

    No snippet, local assumption or response is installed in a shared catalog.
    PROBE_ANSWER marks an observed query result, even inside an unfinished proof.
    A partial Probe without this marker is never sufficient.
    """
    require(mode in ("local", "fact", "pattern", "term"), "Unknown query mode")
    require(type(limit) is int and 1 <= limit <= 50, "Expected 1 to 50 results")
    require(isinstance(value, str) and value.isprintable() and len(value) <= 4096,
            "Use one query line up to 4096 characters")
    value = value.strip()
    if mode in ("pattern", "term") and len(value) >= 2 and value[0] == value[-1] == '"':
        value = value[1:-1].strip()
    require(value or mode == "local", "Empty query")
    if mode == "fact":
        # The native parser additionally restricts this to one named fact and
        # a short allowlist of attributes. Quoted arguments can include lists.
        require(re.fullmatch(r"""[\w'.]+(?:\(\d+\))?(?:\[(?:"[^"]*"|[^\[\]"])+\])?""", value),
                "Expected one theorem name with optional selection and attributes")
    script = read_file(context) if context is not None else ""
    require(mode != "local" or script.strip(), "Local lookup requires --context with an Isar fragment")
    require("\x01" not in script and "\x00" not in script, "Invalid context separator")
    body = f"PM_QUERY_V1 {mode} {limit}\n{value}\n{script}"
    argv = [sys.executable, str(ROOT / "pm"), "probe", "--raw", "--purpose=query"]
    if target:
        argv.append("--target=" + target)
    for flag, paths in (("--dep", deps), ("--prefix", prefix_paths), ("--library", library_paths)):
        for path in paths:
            require(str(path) != "-", "Use files for prefixes and libraries")
            argv.append(f"{flag}={path}")
    response = subprocess.run(argv, input=body, text=True, errors="replace", capture_output=True)
    return _decode(response, mode, body, script, bool(deps or library_paths or prefix_paths), limit)


def _decode(response, mode, body, script, imported, limit):
    lines = response.stdout.splitlines()
    meta = re.fullmatch(r"([0-9a-f]{32}) (\w+) [0-9.]+", lines[0] if lines else "")
    result = dict(hits=[], backend="isabelle", status="error", probe_id=None, publishable=False)
    if not meta:
        if "service_lost" in response.stderr or "No Probe service" in response.stderr:
            result["status"] = "service_lost"
        return dict(result, error=response.stderr.strip()[:500] or "Missing Probe response")
    run, status = meta.groups()
    result.update(probe_id=run, probe_status=status)
    failure = next((line for line in lines if line.startswith("PROBE_ERROR")), None)
    # Only an explicit terminal miss from this exact, unprefixed Arch request
    # can be shared. Missing catalog rows and client errors prove nothing.
    if (mode == "fact" and not imported and not script and status == "error"
            and response.returncode == 1 and lines[-1] == "PROBE_DONE " + run
            and failure == 'PROBE_ERROR Undefined fact: "' + body.split("\n")[1] + '"'
            and sum(line.startswith("PROBE_ERROR") for line in lines) == 1):
        try:
            paths = list((ROOT / "state").glob("probe*/" + run + "/input"))
            if len(paths) == 1 and paths[0].read_bytes() == run.encode() + b"S1" + body.encode():
                result["confirmed_undefined"] = True
        except OSError:
            pass  # Missing evidence disables caching, not the original diagnostic.
    if (failure or status not in ("finished", "partial") or
            response.returncode != int(status == "partial")):
        if status in ("timeout", "service_lost", "dispatch_failed"):
            result["status"] = status
        return dict(result, error=(failure or response.stderr or "Probe failed")[:500])

    # The run ID comes from this subprocess, never from the latest event on a
    # shared lane. Ignore unrelated prints from the user's Isar fragment.
    scope = _scope(run, body, script)
    if not scope or lines[-1] != "PROBE_DONE " + run:
        return dict(result, error="Incomplete or mismatched Probe request")
    hits, bindings, goals, answers = [], [], [], []
    origin = "local" if mode == "local" else ("context" if script or imported else "base")
    for line in lines:
        if line.startswith("PROBE_ANSWER " + run + " "):
            answers.append(line)
        if not line.startswith("PROBE_RESULT\t" + run + "\t"):
            continue
        fields = line.split("\t")
        if len(fields) != 5 or answers:
            return dict(result, error="Malformed Probe result")
        _, _, kind, name, preview = fields
        if kind == "binding":
            bindings.append(dict(name=name, type=preview))
        elif kind == "goal":
            goals.append(preview)
        elif kind in ("fact", "assumption", "term"):
            if kind == "term":
                name = "term"  # Don't expose a raw expression in retrieved-hit metadata.
            version = tr.fingerprint([scope, kind, name, preview])
            hits.append(dict(id="live_" + version, name=name, kind=kind, preview=preview,
                             origin=origin, backend="isabelle", state="observed", version=version,
                             scope_hash=scope, probe_id=run, publishable=False))
        else:
            return dict(result, error="Unknown Probe result")
    if (answers != [f"PROBE_ANSWER {run} {len(hits)}"] or
            max(len(hits), len(bindings), len(goals)) > limit):
        return dict(result, error="Incomplete Probe answer")
    result.update(status="finished", hits=hits, scope_hash=scope)
    if mode == "local":
        result.update(bindings=bindings, goals=goals)
    return result
