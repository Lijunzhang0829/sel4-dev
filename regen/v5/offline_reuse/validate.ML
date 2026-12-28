  (* An independent exact-script replay after candidate lists and winners were frozen.
     Reuse declarations only. Never reuse a proof-body checkpoint. *)
  fun check id =
    let val text = File.read (Path.explode ("/samples/" ^ id ^ ".input"))
        val t = Time.now ()
        val outcome = Exn.capture (Timeout.apply (Time.fromSeconds 50) (evaluate id false false)) text
        val code = case outcome of
            Exn.Res st => if Toplevel.is_theory st then "theory"
                          else if Toplevel.is_proof st then "proof" else "other"
          | Exn.Exn (Timeout.TIMEOUT _) => "timeout"
          | Exn.Exn exn =>
              let val message = Runtime.exn_message exn
                  val line = hd (space_explode "\n" message)
              in writeln ("PM_REASON " ^ id ^ " " ^ line); "error" end
    in writeln ("PM_VALIDATE " ^ id ^ " " ^ code ^ " " ^ Time.toString (Time.-(Time.now (),t))) end
  val ids = space_explode "\n" (File.read (Path.explode "/samples/index")) |> filter_out (fn x => x="")
in List.app check ids; writeln "PM_END" end
