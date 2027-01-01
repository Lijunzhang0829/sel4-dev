import Lean

open Lean

-- Match names inside their defining module, including private declarations.
structure Goal where
  id : String
  name : String
  «namespace» : String
  «module» : String
  deriving FromJson

structure Dataset where
  contracts : Array Goal
  deriving FromJson

unsafe def main (args : List String) : IO Unit := do
  let path :: roots := args | throw (IO.userError "expected dataset and root module")
  initSearchPath (← findSysroot)
  enableInitializersExecution
  let data : Dataset ← IO.ofExcept ((Json.parse (← IO.FS.readFile path)).bind fromJson?)
  let env ← importModules (roots.toArray.map fun root => {module := root.toName}) {} (loadExts := true)
  let ctx : Core.Context := { fileName := path, fileMap := default }
  for g in data.contracts do
    let some idx := env.getModuleIdx? g.module.toName | throw (IO.userError g.module)
    let key := (g.namespace ++ g.name).toName
    let matches' := env.header.moduleData[idx.toNat]!.constNames.filter fun n =>
      (privateToUserName? n).getD n == key
    let #[n] := matches' | throw (IO.userError s!"{g.id} missing or ambiguous: {key}")
    let some (.thmInfo info) := env.checked.get.find? n | throw (IO.userError s!"missing theorem {n}")
    let axioms ← ((collectAxioms n : CoreM _).run' ctx { env }).toIO (fun _ => IO.userError "axiom check")
    IO.println (Json.mkObj [("id",toJson g.id),("decl",toJson n.toString),
      ("type",toJson (toString (hash info.type))),("axioms",toJson (axioms.map Name.toString))]).compress
