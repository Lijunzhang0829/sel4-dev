let
  val request = Path.explode "../request"
  fun flush () = TextIO.flushOut TextIO.stdOut
  (* BATCH_CHECK *)
  fun job () =
    let
      val (id, targets, names, policy, budget) =
        (case space_explode "\n" (File.read request) of
          [i, t, n, p, b] => (i, space_explode " " t, space_explode " " n, p, Value.parse_int b)
        | [i, t, n, p] => (i, space_explode " " t, space_explode " " n, p, 0)
        | _ => error "Bad resident request")
      val _ = File.rm request
      val _ = writeln ("RESIDENT_START " ^ id)
      val result = Exn.capture (check_batch id (policy = "partial") budget 12 targets) names
      val _ = (case result of Exn.Res () => ()
            | Exn.Exn e => writeln ("*** " ^ Runtime.exn_message e))
    in writeln ("RESIDENT_END " ^ id); flush () end
  fun loop () = if File.exists (Path.explode "../stop") then () else
    ((if File.exists request then job () else OS.Process.sleep (Time.fromMilliseconds 100)); loop ())
in writeln "RESIDENT_READY"; flush (); loop () end
