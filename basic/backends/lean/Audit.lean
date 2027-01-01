import Lean
import Lean.Replay
open Lean

structure Target where
  id : String
  name : String
  statement : String
  deriving FromJson

unsafe def main (args : List String) : IO Unit := do
  initSearchPath (← findSysroot)
  enableInitializersExecution
  let base ← importModules (args.toArray.map fun x => {module := x.toName}) {} (loadExts := true)
  let input ← (← IO.getStdin).getLine
  let targets : Array Target ← IO.ofExcept ((Json.parse input).bind fromJson?)
  let mut env := base
  for t in targets do
    let n := t.name.toName
    if env.contains n then throw (IO.userError s!"pre-existing target: {n}")
    let (md, _) ← readModuleData s!"Goal_{t.id}.olean"
    let mut cs := {}
    for ci in md.constants do
      if ci.isUnsafe || ci.isPartial || ci matches .axiomInfo _ then
        throw (IO.userError s!"invalid declaration: {ci.name}")
      cs := Std.HashMap.insert cs ci.name ci
    env ← Lean.Environment.replay cs env
    let (ref, msgs) ← Elab.process (t.statement ++ " := by sorry") base {}
    if msgs.hasErrors then throw (IO.userError "bad reference statement")
    let some (.thmInfo refThm) := ref.checked.get.find? n | throw (IO.userError "bad spec")
    let some (.thmInfo thm) := env.checked.get.find? n | throw (IO.userError "missing theorem")
    unless refThm.type == thm.type && refThm.levelParams == thm.levelParams do
      throw (IO.userError s!"type mismatch: {n}")
    let ctx : Core.Context := { fileName := "<audit>", fileMap := default }
    let ax ← ((collectAxioms n : CoreM _).run' ctx { env }).toIO (fun _ => IO.userError "audit failed")
    for a in ax do
      unless #[`propext, `Classical.choice, `Quot.sound].contains a do
        throw (IO.userError s!"invalid axiom: {a}")
    IO.println s!"kernel checked {n}"
