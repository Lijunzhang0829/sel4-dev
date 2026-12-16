let
  val request = Path.explode "../request"
  fun flush () = TextIO.flushOut TextIO.stdOut
  fun load names = ignore (Thy_Info.use_theories (Options.default ()) "Refine_Proofs"
     (map (fn name => (name,Position.none)) names))
  fun groups [] = ()
    | groups names = (load (take 12 names); groups (drop 12 names))
  fun run (roots, ordered) =
    let
      fun check name = ignore (Thy_Info.get_theory ("Refine_Proofs." ^ name))
      fun unload name = let val key = "Refine_Proofs." ^ name
        in if Thy_Info.defined_theory key then Thy_Info.remove_thy key else () end
    in
      List.app unload roots;
      groups ordered;
      List.app check ordered
    end
  fun job () =
    let
      val [id, targets, names] = space_explode "\n" (File.read request)
      val _ = File.rm request
      val _ = writeln ("RESIDENT_START " ^ id)
      val result = Exn.capture run (space_explode " " targets, space_explode " " names)
      val _ = (case result of Exn.Res () => writeln "HARNESS_COMPLETE"
            | Exn.Exn e => writeln ("*** " ^ Runtime.exn_message e))
    in writeln ("RESIDENT_END " ^ id); flush () end
  fun loop () = if File.exists (Path.explode "../stop") then () else
    ((if File.exists request then job () else OS.Process.sleep (Time.fromMilliseconds 100)); loop ())
in writeln "RESIDENT_READY"; flush (); loop () end
