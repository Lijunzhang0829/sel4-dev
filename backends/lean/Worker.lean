import Lean
open Lean Elab

structure Item where
  name : String
  statement : String
  aux : String
  proof : String
  deriving FromJson, BEq, Inhabited

structure Request where
  items : Array Item
  query : String
  cache : Bool
  deriving FromJson

def elabText (env : Environment) (src : String) (verbose := false) : IO (Environment × String) := do
  let (out, msgs) ← Elab.process src env (Options.empty.setBool `Elab.async false)
  let mut text := ""
  for m in msgs.toList do
    if verbose || m.severity == .error then text := text ++ (← m.toString)
  if msgs.hasErrors then throw (IO.userError text)
  return (out, text)

def verify (base env : Environment) (i : Item) : IO Environment := do
  let n := i.name.toName
  if env.contains n then throw (IO.userError s!"already defined: {n}")
  let (spec, _) ← elabText base (i.statement ++ " := by sorry")
  let (out, _) ← elabText env (i.aux ++ "\n" ++ i.statement ++ " := " ++ i.proof)
  let some (.thmInfo ref) := spec.checked.get.find? n | throw (IO.userError "invalid spec")
  let some (.thmInfo got) := out.checked.get.find? n | throw (IO.userError "missing theorem")
  unless ref.type == got.type && ref.levelParams == got.levelParams do
    throw (IO.userError s!"statement mismatch: {n}")
  let ctx : Core.Context := { fileName := "<audit>", fileMap := default }
  let ax ← ((collectAxioms n : CoreM _).run' ctx { env := out }).toIO (fun _ => IO.userError "audit failed")
  for a in ax do
    unless #[`propext, `Classical.choice, `Quot.sound].contains a do
      throw (IO.userError s!"forbidden axiom: {a}")
  return out

unsafe def main (args : List String) : IO Unit := do
  initSearchPath (← findSysroot)
  enableInitializersExecution
  let base ← importModules (args.toArray.map fun x => {module := x.toName}) {} (loadExts := true)
  let stdout ← IO.getStdout
  stdout.putStrLn "READY"
  stdout.flush
  let mut prev : Array (Item × Environment) := #[]
  repeat
    let line ← (← IO.getStdin).getLine
    if line.isEmpty then break
    try
      let req : Request ← IO.ofExcept <| (Json.parse line).bind fromJson?
      let mut env := base
      let mut next := #[]
      let mut hits := 0
      for i in req.items do
        if req.cache && hits == next.size && prev[hits]?.map Prod.fst == some i then
          env := (prev[hits]?.getD (i, base)).2
          hits := hits + 1
        else
          env ← verify base env i
        next := next.push (i, env)
      if req.cache then prev := next
      let (_, msg) ← elabText env req.query true
      stdout.putStrLn (Json.mkObj [("ok", toJson true), ("reuse", toJson hits), ("log", toJson msg)]).compress
    catch e =>
      stdout.putStrLn (Json.mkObj [("ok", toJson false), ("log", toJson e.toString)]).compress
    stdout.flush
