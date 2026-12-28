(* Immutable initial states. Factor only the identical leading Arch command.
     No consumer assertion or lemma from another arm is in the supplier state. *)
  fun read file = File.read (Path.explode ("/samples/" ^ file))
  val twice = Lazy.lazy (fn () => run "context begin interpretation Arch ." arch)
  fun sample id =
    let
      fun data suffix = read (id ^ "." ^ suffix)
      val start = case data "level" of "0" => base | "1" => arch | "2" => Lazy.force twice
                                     | _ => error "bad initial state"
      fun test tag f =
        let
          val t = Time.now ()
          val res = Exn.capture (Timeout.apply (Time.fromSeconds 32) f) ()
          val seconds = Time.toString (Time.-(Time.now (),t))
          val code = case res of
              Exn.Res st => if Toplevel.is_theory st then "theory"
                            else if Toplevel.is_proof st then "proof" else "other"
            | Exn.Exn (Timeout.TIMEOUT _) => "timeout"
            | Exn.Exn e =>
                let val parts = space_explode "\n" (Runtime.exn_message e)
                    val cmd = the_default "" (find_first (String.isPrefix "At command") parts)
                in writeln ("PM_REASON " ^ id ^ " " ^ tag ^ " " ^ hd parts ^ " | " ^ cmd); "error" end
          val _ = writeln ("PM_RESULT " ^ id ^ " " ^ tag ^ " " ^ code ^ " " ^ seconds)
        in if code = "theory" then SOME (Exn.release res) else NONE end
      val _ = test "O" (fn () => run (data "orig") start)
      val name = data "name"
    in
      if name = "" then ()
      else let
        val _ = test "D" (fn () => run (data "drop") start)
        fun supply () =
          let val st = run (data "source") start
              val thms = Proof_Context.get_thms (Toplevel.context_of st) name
          in if null thms then error "no exported fact" else st end
      in case test "S" supply of
          NONE => ()
        | SOME st => ignore (test "V" (fn () => run (data "drop") st))
      end
    end
  val ids = space_explode "\n" (read "index") |> filter_out (fn s => s="")
in List.app sample ids; writeln "PM_END" end
