(* Read the same frozen parent and Arch interpretation as a default Probe.
   This is a search projection, never an input theory or verification receipt. *)
let
  val thy = Thy_Info.get_theory "Semantic_Base.Semantic_Root"
  val hdr = Thy_Header.make ("Refine_Proofs.Probe", Position.none)
    [("Semantic_Base.Semantic_Root", Position.none)] []
  fun init () = Resources.begin_theory Path.current hdr [thy]
  val base = Toplevel.make_state (SOME (init ()))
  val arch = fold (Toplevel.command_exception false)
    (Outer_Syntax.parse_text (Toplevel.theory_of base) init (Position.file "input")
      "context begin interpretation Arch .") base
  val ctxt = Toplevel.context_of arch
  val facts = Proof_Context.facts_of ctxt
  val globals = Global_Theory.facts_of (Proof_Context.theory_of ctxt)
  val consts = Proof_Context.consts_of ctxt
  val expanded = Config.put Proof_Context.show_abbrevs false ctxt

  (* Include a short spelling only when it resolves to this very binding. *)
  fun aliases space name resolves =
    let
      fun suffixes [] = []
        | suffixes (parts as _ :: rest) = Long_Name.implode parts :: suffixes rest
    in
      Name_Space.extern_shortest ctxt space name :: suffixes (Long_Name.explode name)
      |> distinct (op =)
      |> filter (fn a => not (String.isPrefix "??." a) andalso resolves a)
    end
  fun resolves_fact name a =
    let val local_name = Facts.intern facts a
    in
      (if Facts.defined facts local_name then local_name else Facts.intern globals a) = name
        andalso can (Proof_Context.get_thms ctxt) a
    end

  fun clean s = YXML.content_of s |> String.translate
    (fn c => if Char.isCntrl c then " " else String.str c)
  fun export stream =
    let
      fun emit _ _ [] _ = ()
        | emit kind name names text =
            File_Stream.outputs stream
              [kind, "\t", name, "\t", space_implode " " names, "\t", clean (text ()), "\n"]
      fun fact (name, thms) () =
        let val space = Facts.space_of (Proof_Context.facts_of_fact ctxt name)
        in
          emit "fact" name (aliases space name (resolves_fact name))
            (fn () => space_implode "  " (map (Thm.string_of_thm ctxt) thms))
        end
      fun symbol (name, (T, rhs)) =
        emit (if is_some rhs then "abbreviation" else "constant") name
          (aliases (Consts.space_of consts) name (fn a => Proof_Context.intern_const ctxt a = name))
          (fn () => Syntax.string_of_typ ctxt T ^
            (case rhs of NONE => "" | SOME t => " = " ^ Syntax.string_of_term expanded t))
      val _ = List.app symbol (#constants (Consts.dest consts))
      val _ = Facts.fold_static fact facts ()
      val _ = Facts.fold_static
        (fn (pair as (name, _)) => if Facts.defined facts name then I else fact pair) globals ()
    in File_Stream.output stream "PM_EXPORT_DONE\n" end
in File_Stream.open_output export (Path.explode (getenv "PM_FACT_EXPORT")) end
