let
  val thy = Thy_Info.get_theory "Semantic_Base.Semantic_Root"
  val hdr = Thy_Header.make ("Refine_Proofs.Probe", Position.none) [("Semantic_Base.Semantic_Root", Position.none)] []
  fun init () = Resources.begin_theory Path.current hdr [thy]
  fun run text st =
    fold (Toplevel.command_exception false) (Outer_Syntax.parse_text (Toplevel.theory_of st) init (Position.file "input") text) st
  val base = Toplevel.make_state (SOME (init ()))
  val arch = run "context begin interpretation Arch ." base
  (* Keys include the initial context and complete segment boundaries. The
     last piece is always a disposable branch, never a cached continuation. *)
  val cache = Unsynchronized.ref ([] : (string * (int * Toplevel.state)) list)
  fun evaluate id warm text =
    let
      val started = Time.now ()
      val sep = Char.chr 1
      val pieces = String.fields (fn c => c = sep) (String.extract (text,1,NONE))
      val ctx = String.substring (text,0,1)
      val request_key = ctx ^ String.str sep ^ String.extract (text,1,NONE)
      val start = if ctx = "0" then base else arch
      val total = length pieces
      fun best (key,(depth,st)) (prev as (k,_,_)) =
        if size key > size k andalso size key < size request_key andalso
           String.sub (request_key,size key) = sep andalso String.isPrefix key request_key
        then (key,depth,st) else prev
      val (prefix,depth,state) = if total = 1 then (ctx,0,start)
        else fold best (!cache) (ctx,0,start)
      fun remember k d st =
        cache := take 128 ((k,(d,st)) :: AList.delete (op =) k (!cache))
      fun signal count result = writeln ("PROBE_PREFIX " ^ id ^ " " ^
        Int.toString count ^ " " ^ result)
      val _ = if depth > 0 then
        (remember prefix depth state; signal (total-depth) "hit") else ()
      fun timed part = Timeout.apply (Time.fromSeconds 32) (run part)
      fun more _ st [body] =
            (writeln ("PROBE_BODY " ^ id ^ " " ^ Time.toString (Time.-(Time.now (),started)));
             if warm then Timeout.apply (Time.fromSeconds 10) (run body) st
             else timed body st)
        | more prev st (piece::parts) =
          let
            val remaining = length parts
            val key = prev ^ String.str sep ^ piece
            val _ = signal remaining "miss"
            val next = timed piece st
            val _ = if Toplevel.is_theory next then
              (if length (!cache) >= 128 then signal remaining "eviction" else ();
               remember key (total-remaining) next;
               writeln ("PROBE_STORED " ^ id ^ " " ^ Int.toString (total-remaining))) else ()
          in more key next parts end
        | more _ st [] = st
    in more prefix state (drop depth pieces) end
  val req = Path.explode "request"
  fun job () =
   let val raw = File.read req
       val id = String.substring (raw, 0, 32)
       val mode = String.sub (raw, 32)
       val budget = if mode = #"L" then 140 else if mode = #"W" then 40 else 10
       val text = String.extract (raw, 33, NONE)
       val _ = writeln ("PROBE_START " ^ id)
       val _ = File.rm req
       val result = Exn.capture (Timeout.apply (Time.fromSeconds budget) (evaluate id (mode = #"W"))) text
   in (case result of Exn.Res st => if Toplevel.is_proof st then writeln (Toplevel.string_of_state st) else writeln "PROBE_FINISHED"
        | Exn.Exn e => writeln ("PROBE_ERROR " ^ Runtime.exn_message e));
       writeln ("PROBE_DONE " ^ id); TextIO.flushOut TextIO.stdOut
   end
  fun loop () = if File.exists (Path.explode "stop") then () else
    ((if File.exists req then job () else OS.Process.sleep (Time.fromMilliseconds 30)); loop ())
in writeln "PROBE_READY"; loop () end
