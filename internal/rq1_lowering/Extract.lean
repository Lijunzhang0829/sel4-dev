import Lean

open Lean Elab

partial def emit (stx : Syntax) : IO Unit := do
  if stx.isOfKind ``Lean.Parser.Command.«theorem» then
    let val := stx[3]
    unless val.isOfKind ``Lean.Parser.Command.declValSimple || val.isOfKind ``Lean.Parser.Command.declValEqns || val.isOfKind ``Lean.Parser.Command.whereStructInst do
      throw (IO.userError s!"unexpected declaration body {val.getKind}")
    let pos := stx.getPos?.get!
    let sep := val.getPos?.get!
    let stop := val.getTailPos?.get!
    IO.println s!"SPAN {pos.byteIdx} {sep.byteIdx} {stop.byteIdx}"
  else
    for child in stx.getArgs do
      emit child

unsafe def main (argv : List String) : IO Unit := do
  let [file, mod] := argv | throw (IO.userError "expected file and module")
  initSearchPath (← findSysroot)
  enableInitializersExecution
  let ctx := Parser.mkInputContext (← IO.FS.readFile file) file
  let (hdr, ps, log) ← Parser.parseHeader ctx
  let (env, msgs) ← processHeader hdr {} log ctx (mainModule := mod.toName)
  if msgs.hasErrors then
    for m in msgs.toList do IO.eprintln (← m.toString)
    throw (IO.userError "failed to load imports")
  let mut state := ps
  let mut e := env
  repeat
    let (cmd, ps', errors) := Parser.parseCommand ctx {env := e, options := {}} state {}
    if errors.hasErrors then
      for m in errors.toList do IO.eprintln (← m.toString)
      throw (IO.userError "parse failed")
    if Parser.isTerminalCommand cmd then break
    if cmd.isOfKind ``Lean.Parser.Command.«open» || (cmd.reprint.getD "").contains "local macro " then
      let (updated, _) ← Elab.process (cmd.reprint.getD "") e {}
      e := updated
    emit cmd
    state := ps'
