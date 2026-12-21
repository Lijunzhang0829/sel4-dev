let
  val thy = Thy_Info.get_theory "Semantic_Base.Semantic_Root"
  val hdr = Thy_Header.make ("Refine_Proofs.Probe", Position.none) [("Semantic_Base.Semantic_Root", Position.none)] []
  fun init () = Resources.begin_theory Path.current hdr [thy]
  fun run text st =
    fold (Toplevel.command_exception false) (Outer_Syntax.parse_text (Toplevel.theory_of st) init (Position.file "input") text) st
  val base = Toplevel.make_state (SOME (init ()))
  val arch = run "context begin interpretation Arch ." base
  val cache = Unsynchronized.ref ([] : (string * Toplevel.state) list)
  fun evaluate id text =
    let
      val pieces = String.fields (fn c => c = Char.chr 1) (String.extract (text,1,NONE))
      val start = if String.isPrefix "0" text then base else arch
      fun timed part = Timeout.apply (Time.fromSeconds 32) (run part)
      fun more prefix state [body] = timed body state
        | more prefix state (piece::parts) =
          let
            val key = prefix ^ String.str (Char.chr 1) ^ piece
            val cached = AList.lookup (op =) (!cache) key
            val _ = writeln ("PROBE_PREFIX " ^ id ^ " " ^ Int.toString (length parts) ^
              (if is_some cached then " hit" else " miss"))
            val next = (case cached of
                 SOME old => old
               | NONE => timed piece state)
            val _ = if Toplevel.is_theory next andalso not (is_some cached)
                      andalso length (!cache) >= 128 then writeln ("PROBE_PREFIX " ^ id ^ " eviction") else ()
            val _ = if Toplevel.is_theory next then
               cache := take 128 ((key,next)::AList.delete (op =) key (!cache)) else ()
          in more key next parts end
        | more _ state [] = state
    in more (String.substring(text,0,1)) start pieces end
  val req = Path.explode "request"
  fun job () =
   let val raw = File.read req
       val id = String.substring (raw, 0, 32)
       val budget = if String.sub (raw, 32) = #"L" then 140 else 10
       val text = String.extract (raw, 33, NONE)
       val _ = writeln ("PROBE_START " ^ id)
       val _ = File.rm req
       val result = Exn.capture (Timeout.apply (Time.fromSeconds budget) (evaluate id)) text
   in (case result of Exn.Res st => if Toplevel.is_proof st then writeln (Toplevel.string_of_state st) else writeln "PROBE_FINISHED"
        | Exn.Exn e => writeln ("PROBE_ERROR " ^ Runtime.exn_message e));
       writeln ("PROBE_DONE " ^ id); TextIO.flushOut TextIO.stdOut
   end
  fun loop () = if File.exists (Path.explode "stop") then () else
    ((if File.exists req then job () else OS.Process.sleep (Time.fromMilliseconds 30)); loop ())
in writeln "PROBE_READY"; loop () end
