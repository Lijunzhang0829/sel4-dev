let
  val roots = map (space_explode " ") (split_lines (File.read (Path.explode "/task/probe-imports")))
  fun begin_parents names =
    let val imports = map (fn name => (name,Position.none)) names
        val hdr = Thy_Header.make ("Refine_Proofs.Probe", Position.none) imports []
    in Resources.begin_theory Path.current hdr (map Thy_Info.get_theory names) end
  fun init () = begin_parents [hd (hd roots)]
  fun run_commands step text st =
    fold step (Outer_Syntax.parse_text (Toplevel.theory_of st) init (Position.file "input") text) st
  val run = run_commands (Toplevel.command_exception false)
  fun fresh names = Toplevel.make_state (SOME (begin_parents names))
  fun prepare (name :: cmds) =
        let val base = fresh [name]
        in (if null cmds then base else run (space_implode " " cmds) base, Unsynchronized.ref ()) end
    | prepare [] = error "Empty parent"
  val starts = map (fn row => Lazy.lazy (fn () => prepare row)) roots
  val _ = List.app (fn (row, st) => if length row > 1 then ignore (Lazy.force st) else ())
                   (roots ~~ starts)
  (* Keep just the last completed and in-flight transitions. Emit after both
     timeout handlers and outside the cache's output observers. Never invoke
     methods or pretty printers to obtain goal counts. *)
  fun progress id =
    let
      val stage = Unsynchronized.ref ("dispatch", 0)
      val checkpoint = Unsynchronized.ref 0
      type command = (string * int) * int * Toplevel.transition * thm option * thm option
      val commands = Unsynchronized.ref (NONE : command option, NONE : command option)
      fun goals st =
        if Toplevel.is_proof st then
          try (#goal o Proof.raw_goal o Toplevel.proof_of) st
        else NONE
      fun enter where_ = stage := where_
      fun resume d tr st =
        (checkpoint := d; commands := (SOME (!stage, d, tr, NONE, goals st), NONE))
      fun execute d tr st =
        if Toplevel.is_ignored tr then Toplevel.command_exception false tr st
        else
          let
            val prior = goals st
            val _ = commands := (#1 (!commands), SOME (!stage, d, tr, prior, NONE))
            val next = Toplevel.command_exception false tr st
            val _ = commands := (SOME (!stage, d, tr, prior, goals next), NONE)
          in next end
      fun plain text st =
        let
          val n = Unsynchronized.ref 0
          fun step tr state =
            (if Toplevel.is_ignored tr then () else n := !n + 1;
             execute (!n) tr state)
        in run_commands step text st end
      fun number n = the_default "-" (Option.map Int.toString n)
      (* Compare just the last completed transition. Drop matched occurrences
         one by one, so two identical obligations do not both count as retained.
         Rewriting, instantiation and discharge can all remove an old term. *)
      fun delta (SOME old, SOME new) =
            (let
              fun consume _ [] = NONE
                | consume t (u::us) =
                    if t aconv u then SOME us else Option.map (cons u) (consume t us)
              fun count [] _ n = n
                | count (t::ts) rest n =
                    (case consume t rest of
                       NONE => count ts rest n
                     | SOME rest' => count ts rest' (n+1))
              val a = Thm.nprems_of old
              val b = Thm.nprems_of new
              fun retained () = count (Thm.prems_of old) (Thm.prems_of new) 0
            in if a <= 32 andalso b <= 32 then
                 let val same = Timeout.apply (Time.fromMilliseconds 15) retained ()
                 in writeln (space_implode " " ["PROBE_DELTA", id, Int.toString same,
                      Int.toString (a-same), Int.toString (b-same)]) end
               else ()
            end handle Timeout.TIMEOUT _ => ())
        | delta _ = ()
      fun emit _ NONE = ()
        | emit kind (SOME ((phase,segment),n,tr,prior,after)) =
            (writeln (space_implode " " ["PROBE_COMMAND", id, kind, phase,
              Int.toString segment, Int.toString n, number (Position.line_of (Toplevel.pos_of tr)),
              number (Option.map Thm.nprems_of prior), number (Option.map Thm.nprems_of after),
              Toplevel.name_of tr]); delta (prior, after))
      fun report timeout =
        let val (phase,segment) = !stage in
          writeln (space_implode " " ["PROBE_PROGRESS", id, phase, Int.toString segment,
            Int.toString (!checkpoint), if timeout then "timeout" else "stop"]);
          emit "last" (#1 (!commands)); emit "active" (#2 (!commands))
        end
    in (enter, plain, (execute, resume, checkpoint), report) end
  (* Keys include the initial context and complete segment boundaries. The
     disposable body has its own bounded proof-only cache. *)
  val cache = Unsynchronized.ref ([] : (string * (int * Toplevel.state * unit Unsynchronized.ref)) list)
  (* The live prefix state, not just its text, identifies a branch. Evicting
     and replaying a segment therefore cannot resurrect its proof states. *)
  val steps = Unsynchronized.ref
    ([] : (unit Unsynchronized.ref * int * string list * Toplevel.state) list)
  (* Keep a sparse second window: an edit near the middle of a long
     script should not lose every checkpoint to the unchanged tail. *)
  val anchors = Unsynchronized.ref ([] : (unit Unsynchronized.ref * int * string list * Toplevel.state) list)
  fun forget token =
    let fun live (owner,_,_,_) = owner <> token
    in steps := filter live (!steps); anchors := filter live (!anchors) end
  fun branch id identity (command, resume, checkpoint) body st =
    let
      val theory = Toplevel.theory_of st
      (* Same lexer and parser as Outer_Syntax.parse_text. Keep full spans
         including whitespace and comments so source positions stay valid. *)
      val symbols = Symbol_Pos.explode (body, Position.file "input")
      val spans = symbols
        |> Token.tokenize (Thy_Header.get_keywords theory) {strict = false}
        |> Outer_Syntax.parse_spans |> map Command_Span.content
      (* Token.source_of may encode deleted delimiters. Slice original
         symbols at Isabelle offsets, not bytes or pretty-printed tokens. *)
      fun parse toks (start, rest) =
        let
          val stop = the_default start (Position.offset_of (#2 (Token.range_of toks)))
          val (part, tail) = chop (stop - start) rest
          (* Outer commands like apply can invoke arbitrary ML and tools. *)
          val unsafe = exists (fn tok => member (op =)
            ["tactic", "raw_tactic", "eval", "smt", "smt_oracle", "sledgehammer",
             "oracle", "ML", "method_setup"] (Token.content_of tok)) toks
          val cmd = (Symbol_Pos.content part, exists Token.is_proper toks, unsafe,
                     Outer_Syntax.parse_span theory init toks)
        in (cmd, (stop, tail)) end
      val (cmds, _) = fold_map parse spans (1, symbols)
      val count = length (filter #2 cmds)
      val eligible = ["lemma", "theorem", "corollary", "context", "interpretation",
        "definition", "abbreviation", ".", "..", "end", "proof", "qed", "by", "done", "apply", "apply_end",
        "using", "unfolding", "supply", "from", "with", "then", "also", "finally",
        "moreover", "ultimately", "next", "case", "fix", "assume", "presume",
        "have", "show", "thus", "hence", "obtain", "let", "note", "define",
        "consider", "prefer", "defer", "subgoal", "including", "include", "{", "}"]
      fun mark tag n = writeln ("PROBE_STEP " ^ id ^ " " ^ tag ^ " " ^ Int.toString n)
      val _ = mark "total" count
      val ok = count >= 3 andalso size body <= 131072 andalso
        String.concat (map #1 cmds) = body
      (* Compare complete spans only. Do not skip the last command, even on
         an identical retry. Commands outside the allowlist end caching. *)
      fun scan _ _ _ [] acc = rev acc
        | scan safe depth key ((src,proper,unsafe,tr)::rest) acc =
           let
             val d = if proper then depth + 1 else depth
             val k = src :: key
             val allowed = safe andalso not unsafe andalso (not proper orelse
               member (op =) eligible (Toplevel.name_of tr))
             val _ = if safe andalso not allowed then mark "barrier" d else ()
           in scan allowed d k rest ((tr,d,k,allowed andalso proper)::acc) end
      val plan = scan ok 0 [] cmds []
      val candidates = !steps @ !anchors
      fun pick (tr,d,k,true) =
            if d >= count then NONE
            else get_first (fn (owner,n,key,state) =>
              if owner = identity andalso n = d andalso key = k
              then SOME (d,tr,state) else NONE) candidates
        | pick _ = NONE
      val found = get_first pick (rev plan)
      val (depth,initial) = case found of NONE => (0,st)
        | SOME (d,tr,state) => (resume d tr state; (d,state))
      val _ = mark "resumed" depth
      val last_bucket = Unsynchronized.ref (depth div 32)
      val saved = Unsynchronized.ref 0
      fun store d k next =
        let
          val entry = (identity,d,k,next)
          fun keep (owner,n,key,_) = owner <> identity orelse n <> d orelse key <> k
          val _ = steps := take 16 (entry :: filter keep (!steps))
          val _ = checkpoint := d
          val _ = if d div 32 > !last_bucket then
             (last_bucket := d div 32;
              anchors := take 16 (entry :: filter keep (!anchors)))
            else ()
        in saved := !saved + 1 end
      (* Probe serializes requests and disables parallel proofs. Observe
         live output during execution only. Do not reuse a checkpoint which
         would suppress an earlier warning or printed proof diagnostic. *)
      val noisy = Unsynchronized.ref false
      fun observe channel f =
        let val send = !channel
        in Unsynchronized.setmp channel (fn msg => (noisy := true; send msg)) f end
      fun execute (tr,d,k,save) state =
        let
          val next = command d tr state
          val _ = if save andalso not (!noisy) andalso d >= 2 andalso Toplevel.is_proof next then
            store d k next
            else ()
        in next end
      val remaining = if depth=0 then plan else
        drop_prefix (fn (_,d,_,_) => d <= depth) plan
      val checked = fold execute remaining
        |> observe Private_Output.writeln_fn
        |> observe Private_Output.warning_fn
        |> observe Private_Output.tracing_fn
        |> observe Private_Output.error_message_fn
      val result = Exn.capture checked initial
      val _ = if !noisy then mark "output" 1 else ()
      val _ = mark "saves" (!saved)
      val _ = mark "entries" (length (!steps) + length (!anchors))
    in Exn.release result end
  (* Disposable semantic queries. Parse the query as data, never append it
     to the user's Isar commands. Only the explicitly supplied proof fragment
     runs. Compare against the actual starting state, including imports. *)
  fun lookup id plain body initial =
    let
      val header :: value :: lines = space_explode "\n" body
      val [_,mode,n] = space_explode " " header
      val limit = Int.max (1, Int.min (50, Value.parse_int n))
      val st = plain (cat_lines lines) initial
      val ctxt = Toplevel.context_of st
      val base_ctxt = Toplevel.context_of initial
      val count = Unsynchronized.ref 0
      fun clean text = space_implode " " (String.tokens Char.isSpace text)
      fun emit kind name text =
        let
          val normalized = clean text
          val preview = if size normalized <= 1024 then normalized else
            implode (take 512 (Symbol.explode normalized)) ^ "..."
        in writeln (space_implode "\t" ["PROBE_RESULT", id, kind, clean name, preview]) end
      fun item kind name text =
        if !count < limit then (emit kind name text; count := !count + 1) else ()
      fun proposition th = Syntax.string_of_term ctxt (Thm.prop_of th)
      fun local_info () =
        let
          val old = Proof_Context.facts_of base_ctxt
          val fresh = Facts.dest_static false [old] (Proof_Context.facts_of ctxt)
          val assumptions = Assumption.all_assms_of ctxt |> map Thm.term_of
          val lower = String.map Char.toLower
          fun offer kind name text =
            if String.isSubstring (lower value) (lower (name ^ " " ^ text))
            then item kind name text else ()
          fun named (a,ths) =
            let val name = #2 (Proof_Context.markup_extern_fact ctxt a)
            in if !count >= limit then () else
              offer (if exists (member (op aconv) assumptions o Thm.prop_of) ths
                then "assumption" else "fact") name (cat_lines (map proposition ths)) end
          val _ = List.app named fresh
          val known = maps (map Thm.prop_of o #2) fresh @
            map Thm.term_of (Assumption.all_assms_of base_ctxt)
          val _ = List.app (fn t => if member (op aconv) known t then ()
            else offer "assumption" "<unnamed>" (Syntax.string_of_term ctxt t)) assumptions
          (* The same user spelling may be shadowed by a subgoal binder. *)
          val fixes = subtract (op =) (Variable.dest_fixes base_ctxt) (Variable.dest_fixes ctxt)
            |> filter (fn (name,x) => Variable.lookup_fixed ctxt name = SOME x)
          fun binding (name,x) = emit "binding" name
            (case Variable.default_type ctxt x of SOME T => Syntax.string_of_typ ctxt T | NONE => "?")
          val _ = List.app binding (take limit fixes)
        in
          (case try (Proof.raw_goal o Toplevel.proof_of) st of
             SOME {goal,...} => List.app (emit "goal" "-" o Syntax.string_of_term ctxt)
                (take limit (Thm.prems_of goal))
           | NONE => ())
        end
      fun exact () =
        let
          val (r,attrs) = Token.explode (Thy_Header.get_keywords (Toplevel.theory_of st)) Position.none value
            |> filter Token.is_proper
            |> Scan.error (Scan.finite Token.stopper (Parse.!!! (Parse.thm --| Scan.ahead Parse.eof)))
            |> #1
          fun allowed a = member (op =) ["of","where","OF","THEN","simplified","unfolded",
            "folded","symmetric","rotated","rule_format"] (#1 (Token.name_of_src a))
          val _ = if Facts.ref_name r <> "" andalso forall allowed attrs then ()
            else error "Unsupported fact attributes"
        in item "fact" (Facts.string_of_ref r)
          (cat_lines (map proposition (Attrib.eval_thms ctxt [(r,attrs)]))) end
      val _ =
        (case mode of
           "local" => local_info ()
         | "fact" => exact ()
         | "term" => let val t = Syntax.read_term ctxt value
             in item "term" value (Syntax.string_of_term ctxt t ^ " :: " ^
               Syntax.string_of_typ ctxt (fastype_of t)) end
         | "pattern" => Find_Theorems.find_theorems_cmd ctxt NONE (SOME limit) true
             [(true,Find_Theorems.Pattern value)] |> #2 |> rev
             |> List.app (fn (r,th) => item "fact" (Facts.string_of_ref r) (proposition th))
         | _ => error "Unknown live query")
      val _ = writeln ("PROBE_ANSWER " ^ id ^ " " ^ Int.toString (!count))
    in st end
  fun evaluate id warm incremental (enter, plain, tracking) text =
    let
      val started = Time.now ()
      val sep = Char.chr 1
      val (key,rest) = Substring.splitl (fn c => c <> Char.chr 2) (Substring.full text)
      val ctx = Substring.string key
      val body = Substring.string (Substring.triml 1 rest)
      val pieces = String.fields (fn c => c = sep) body
      val request_key = ctx ^ String.str sep ^ body
      val ids = map (fn c => Char.ord c - 48) (String.explode ctx)
      val (start,identity) = (case ids of [i] => Lazy.force (nth starts i)
        | _ => (fresh (map (fn i => hd (nth roots i)) ids), Unsynchronized.ref ()))
      val total = length pieces
      fun best (key,(depth,st,owner)) (prev as (k,_,_,_)) =
        if size key > size k andalso size key < size request_key andalso
           String.sub (request_key,size key) = sep andalso String.isPrefix key request_key
        then (key,depth,st,owner) else prev
      val root = (ctx,0,start,identity)
      val (prefix,depth,state,owner) = if total = 1 then root
        else fold best (!cache) root
      fun remember k d st token =
        let
          val fresh = (k,(d,st,token)) :: AList.delete (op =) k (!cache)
          val _ = List.app (fn (_,(_,_,old)) => forget old) (drop 128 fresh)
        in cache := take 128 fresh end
      fun signal count result = writeln ("PROBE_PREFIX " ^ id ^ " " ^
        Int.toString count ^ " " ^ result)
      val _ = if depth > 0 then
        (remember prefix depth state owner; signal (total-depth) "hit") else ()
      fun timed part = Timeout.apply (Time.fromSeconds 32) (plain part)
      fun more _ st token [body] =
            (enter ("body",0);
             writeln ("PROBE_BODY " ^ id ^ " " ^ Time.toString (Time.-(Time.now (),started)));
             Timeout.apply (Time.fromSeconds (if warm then 10 else 32))
               (if String.isPrefix "PM_QUERY_V1 " body then lookup id plain body
                else if incremental andalso size body <= 131072 andalso
                   (total = 1 orelse Toplevel.is_theory st)
                then branch id token tracking body else plain body) st)
        | more prev st _ (piece::parts) =
          let
            val remaining = length parts
            val key = prev ^ String.str sep ^ piece
            val _ = enter ("prefix",total-remaining)
            val _ = signal remaining "miss"
            val next = timed piece st
            val token = Unsynchronized.ref ()
            val _ = if Toplevel.is_theory next then
              (if length (!cache) >= 128 then signal remaining "eviction" else ();
               remember key (total-remaining) next token;
               writeln ("PROBE_STORED " ^ id ^ " " ^ Int.toString (total-remaining))) else ()
          in more key next token parts end
        | more _ st _ [] = st
    in more prefix state owner (drop depth pieces) end
  val req = Path.explode "request"
  fun job () =
   let val raw = File.read req
       val id = String.substring (raw, 0, 32)
       val flag = String.sub (raw, 32)
       val mode = Char.toUpper flag
       val budget = if mode = #"L" then 140 else if mode = #"W" then 40 else 10
       val text = String.extract (raw, 33, NONE)
       val _ = writeln ("PROBE_START " ^ id)
       val (enter,plain,tracking,report) = progress id
       val result = Exn.capture (Timeout.apply (Time.fromSeconds budget)
         (evaluate id (mode = #"W") (Char.isLower flag) (enter,plain,tracking))) text
   in report (case result of Exn.Exn (Timeout.TIMEOUT _) => true | _ => false);
      (case result of Exn.Res st => if Toplevel.is_proof st then writeln (Toplevel.string_of_state st) else writeln "PROBE_FINISHED"
        | Exn.Exn e => writeln ("PROBE_ERROR " ^ Runtime.exn_message e));
       (* Preserve in-flight evidence even if the waiting client exits. *)
       File.rm req;
       writeln ("PROBE_DONE " ^ id); TextIO.flushOut TextIO.stdOut
   end
  val checker = getenv "PM_CHECKER"
  val managed = File.exists (Path.explode "managed")
  val stop = Path.explode "stop"
  fun stopping () = File.exists stop andalso
    (not managed orelse try File.read stop = SOME checker)
  fun loop () = if stopping () then () else
    ((if File.exists req then job () else OS.Process.sleep (Time.fromMilliseconds 30)); loop ())
in File.write (Path.explode "loaded") checker;
   writeln "PROBE_READY"; loop () end
