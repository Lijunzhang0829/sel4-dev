(* For candidate roots, time commands in the worker that evaluates them.
   Keep Thy_Info as the ordinary loader for dependencies, recovery and builds. *)
fun check_batch id partial seconds width roots ordered =
  let
    val session = "Refine_Proofs"
    fun key name = Long_Name.qualify session name
    fun present name = Thy_Info.defined_theory (key name)
    fun unload name = if present name then Thy_Info.remove_thy (key name) else ()
    val options = Options.default ()
    fun load [] = ()
      | load names =
          (ignore (Thy_Info.use_theories options session
             (map (fn name => (name, Position.none)) (take width names)));
           load (drop width names))
    fun verify names = (load names; List.app (ignore o Thy_Info.get_theory o key) names)
    fun read name = Resources.check_thy Path.current (key name)
    fun run name =
      let
        val {master = (path, digest), text, theory_pos, imports, keywords} = read name
        val dir = Path.dir path
        val parents = map (fn (s, _) =>
          Thy_Info.get_theory (#theory_name (Resources.import_name session dir s))) imports
        val header = Thy_Header.make (key name, theory_pos) imports keywords
        val keys = fold (curry Keyword.merge_keywords o Thy_Header.get_keywords) parents
          (Keyword.add_keywords keywords Keyword.empty_keywords)
        fun init () = Resources.begin_theory dir header parents
        val exec = Document_ID.make ()
        val pos = Position.put_id (Document_ID.print exec) (Position.file (File.symbolic_path path))
        val spans = Outer_Syntax.parse_spans (Token.explode keys pos text)
        fun step tr st =
          let
            val cmd = Toplevel.name_of tr
            fun transition state =
              let val (_, next) = Toplevel.element_result keys (Thy_Element.atom tr) state
              in ((state, tr, next), next) end
          in
            if Toplevel.is_ignored tr orelse
              not (Keyword.is_proof keys cmd orelse Toplevel.is_proof st)
            then transition st
            else Timeout.apply_physical (Time.fromSeconds seconds) transition st
              handle Timeout.TIMEOUT elapsed =>
                let
                  val line = the_default 0 (Position.line_of (Toplevel.pos_of tr))
                  val _ = writeln (space_implode " " ["PM_COMMAND_TIMEOUT", id, name, cmd,
                    string_of_int line, Value.print_time elapsed])
                in error (Timeout.print elapsed ^ " in " ^ name ^ " at " ^ cmd ^
                   Position.here (Toplevel.pos_of tr)) end
          end
        (* parallel_proofs=0: execute each prepared element as atomic transitions. *)
        fun element elem (st, _) =
          let
            val trs = map (Command.read_span keys st dir init) (Thy_Element.flat_element elem)
            val (results, next) = fold_map step trs st
          in (results, (next, Toplevel.pos_of (List.last trs))) end
        fun evaluate () =
          let
            val (results, (last, end_pos)) =
              fold_map element (Thy_Element.parse_elements keys spans)
                (Toplevel.make_state NONE, Position.none)
            val thy = Toplevel.end_theory end_pos last
            val _ = Execution.join [exec]
            val _ = Thm.consolidate_theory thy
            val _ = Par_Exn.release_all (map Exn.Exn (maps Task_Queue.group_status (Execution.peek exec)))
            val segments = (spans ~~ flat results)
              |> map (fn (span, (prev, tr, next)) =>
                  {span=span, prev_state=prev, command=tr, state=next})
            val _ = Thy_Info.apply_presentation
              {options=options, file_pos=pos, adjust_pos=I, segments=segments} thy
            val _ = if Context.theory_long_name thy = key name andalso
              SHA1.digest (File.read path) = digest then () else error "Changed candidate"
          in thy end
        val _ = writeln ("Loading theory " ^ quote (key name))
        val _ = Execution.running Document_ID.none exec [] orelse error "Cannot start theory execution"
        val result = Exn.capture_body (fn () =>
          cond_timeit true ("theory " ^ quote (key name)) evaluate)
        val _ = (case result of Exn.Res _ => () | _ => Execution.cancel exec)
        val _ = Execution.join [exec]
        val _ = Execution.purge [exec]
      in Exn.release result end

    (* Library imports are also direct imports of their consumer. Do not
       retry an unsuccessful root as somebody else's dependency. *)
    fun guarded () =
      let
        fun deps name table =
          let
            val prior = filter (member (op =) ordered) (map #1 (#imports (read name)))
            fun ancestors dep = the (Symtab.lookup table dep) @
              (if member (op =) roots dep then [dep] else [])
          in Symtab.update (name, distinct (op =) (maps ancestors prior)) table end
        val graph = fold deps ordered Symtab.empty
        fun parents name = the (Symtab.lookup graph name)
        fun report ex = if Exn.is_interrupt ex then Exn.reraise ex
          else writeln ("*** " ^ Runtime.exn_message ex)
        fun commit (Exn.Res thy) = Thy_Info.register_thy thy
          | commit (Exn.Exn ex) = report ex
        fun attempt names = List.app commit (Par_List.map (Exn.capture run) names)
        fun imports name = map #1 (#imports (read name))
        fun providers n = filter (String.isPrefix "Goal_") (imports n)
        fun libraries n = filter (String.isPrefix "Library_") (imports n)
        fun preload names =
          (case Exn.capture load (distinct (op =) (maps providers names)) of
            Exn.Res () => names
          | Exn.Exn ex =>
              (* An invalid import cannot deny independent candidates a receipt. *)
              if not partial orelse Exn.is_interrupt ex then Exn.reraise ex
              else filter (fn n =>
                (case Exn.capture load (providers n) of
                  Exn.Res () => true | Exn.Exn e => (report e; false))) names)
        fun layer [] = ()
          | layer todo =
            let
              val ready = take width (filter (fn n =>
                not (exists (member (op =) todo) (parents n))) todo)
              val _ = if null ready then error "Bad candidate order" else ()
              val (live, blocked) = List.partition (forall present o parents) ready
              val _ = List.app (fn n => writeln ("*** Blocked dependency of " ^ n)) blocked
              val prepared = preload live
              (* A newly proposed library is also untrusted proof work. Imported
                 provider versions have just been refreshed by Thy_Info. *)
              val _ = attempt (maps libraries prepared |> distinct (op =) |> filter_out present)
              val _ = attempt (filter (forall present o libraries) prepared)
            in layer (filter_out (member (op =) ready) todo) end
        val _ = layer roots
      in if forall present roots then () else error "Candidate check failed" end

    val _ = List.app unload roots
    val _ = if exists present roots then error "Target still loaded" else ()
    fun check () = if seconds > 0 then guarded () else verify ordered
  in
    (case Exn.capture_body check of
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
