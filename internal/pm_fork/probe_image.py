"""Generate internal Isabelle process arguments from the archived v5 Probe.

Pass save_ml as a raw -e argument, followed by a separate -e invoking
ML_Heap.save_child. The first evaluation must finish (normal Probe stop)
before Poly/ML can serialize its global binding. Load that child with -l
and pass restore_ml as -e. Probe's normal loop and job protocol stay intact.
"""

_ROOTS = '''  val base = Toplevel.make_state (SOME (init ()))
  val arch = run "context begin interpretation Arch ." base'''
_CACHE = "  val cache = Unsynchronized.ref ([] : (string * (int * Toplevel.state * unit Unsynchronized.ref)) list)"
_SELECT = "        else fold best (!cache) root"
_END = 'writeln "PROBE_READY"; loop () end'


def _checked(source: str) -> str:
    # Fail closed if the archived server layout changed. In particular, never
    # let the client verify a hot image by silently replaying missing prefixes.
    source = source.strip()
    if not (source.startswith("let\n") and source.endswith(_END)
            and all(source.count(anchor) == 1 for anchor in (_ROOTS, _CACHE, _SELECT, _END))):
        raise ValueError("unsupported Probe source for prefix heap")
    return source


def save_ml(source: str) -> str:
    """Keep the roots and LRU with its real Toplevel states reachable at save."""
    source = _checked(source)
    return ("structure PM_Probe_Seed = struct\n  val states =\n" + source[:-len(_END)]
            + '''writeln "PROBE_READY"; loop ();
   let
     (* The reverse hit sweep has moved all requested states to the front.
        Drop incidental ancestors created during initial materialization. *)
     val wanted = Value.parse_int (getenv "PM_HOT_COUNT")
     val _ = if 0 <= wanted andalso wanted <= length (!cache) then ()
             else error "Missing Probe heap prefixes"
     val _ = cache := take wanted (!cache)
   in (base, arch, cache) end
end
end''')


def restore_ml(source: str) -> str:
    """Recreate server-local state and demand exact prefix hits until verified."""
    source = _checked(source)
    source = source.replace(_ROOTS, "  val (base, arch, cache) = PM_Probe_Seed.states")
    source = source.replace(_CACHE, '''  val generation = getenv "PM_CHECKER"
  val _ = if generation = "" then error "missing Probe generation" else ()
  val _ = writeln ("PROBE_HEAP_LOADED " ^ Int.toString (length (!cache)))''')
    return source.replace(_SELECT, _SELECT + '''
      val _ = if depth < total - 1 andalso
          try File.read (Path.explode "hot-verified") <> SOME generation
        then error "Probe heap prefix miss before verification" else ()''')
