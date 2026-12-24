(* Shared by cold and resident checks. Unload before entering the exception
   handler, so a failure to unload can never produce a subset receipt. *)
fun check_batch id partial width roots ordered =
  let
    fun key name = "Refine_Proofs." ^ name
    fun present name = Thy_Info.defined_theory (key name)
    fun unload name = if present name then Thy_Info.remove_thy (key name) else ()
    fun load [] = ()
      | load names =
          (ignore (Thy_Info.use_theories (Options.default ()) "Refine_Proofs"
             (map (fn name => (name, Position.none)) (take width names)));
           load (drop width names))
    fun verify names = (load names; List.app (ignore o Thy_Info.get_theory o key) names)
    val _ = List.app unload roots
    val _ = if exists present roots then error "Target still loaded" else ()
  in
    (case Exn.capture verify ordered of
      Exn.Res () => writeln "HARNESS_COMPLETE"
    | Exn.Exn ex =>
        if not partial orelse Exn.is_interrupt ex then Exn.reraise ex
        else
          let
            val _ = writeln ("*** " ^ Runtime.exn_message ex)
            val good = filter present roots
          in
            if null good orelse good = roots then ()
            else (verify good;
              File.write (Path.explode ("../verified-" ^ id)) (cat_lines good))
          end)
  end
