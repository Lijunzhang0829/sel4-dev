(* Parse each statement in an isolated context; collect only a term.
     The unfinished proof state cannot contribute a fact to subsequent cases. *)
  val root = "/samples/"
  fun read key = File.read (Path.explode (root ^ key))
  fun lines key = space_explode "\n" (read key) |> filter_out (fn s => s="")
  val contexts = Unsynchronized.ref (Symtab.empty: Toplevel.state Symtab.table)
  fun context key =
    case Symtab.lookup (!contexts) key of
      SOME st => st
    | NONE =>
      let val str = read (key ^ ".def")
          val first = "context begin interpretation Arch .\n"
          val st = if String.isPrefix first str then run (String.extract(str,size first,NONE)) arch
                   else run str base
          val _ = contexts := Symtab.update (key,st) (!contexts)
      in st end
  fun statement id key =
    let val st = context key
        val ctxt = Toplevel.context_of st
        val state = Toplevel.proof_of (run (read (id ^ ".head")) st)
        val {context=c,goal,...} = Proof.raw_goal state
        val hyps = map Thm.term_of (Assumption.local_assms_of c ctxt)
        val prop = Logic.list_implies (hyps,Thm.term_of (Thm.cprem_of goal 1))
        val t = singleton (Variable.export_terms c ctxt) prop
        val _ = if null (Term.add_frees t []) then () else error "free variables left"
    in (id, t, Logic.strip_imp_concl t, Logic.strip_imp_prems t) end
  fun parse line =
    let val [id,key] = space_explode " " line
    in case Exn.capture (statement id) key of
       Exn.Res x => (writeln ("PM_OK " ^ id ^ " " ^ Int.toString (length (#4 x))); SOME x)
     | Exn.Exn e => (writeln ("PM_SKIP " ^ id ^ " " ^ hd (space_explode "\n" (Runtime.exn_message e))); NONE)
    end
  val props = map_filter parse (lines "index")
  fun covers [] _ _ = true
    | covers (p::ps) qs env =
      exists (fn q => covers ps (remove1 (op aconv) q qs) (Pattern.match thy (p,q) env)
                      handle Pattern.MATCH => false) qs
  fun check (i,t,c,ps) (j,u,d,qs) =
    if i = j orelse length ps > length qs orelse not (Term.could_unify (c,d)) then ()
    else let
      val m = Pattern.match thy (c,d) (Vartab.empty, Vartab.empty)
      val kind = if Pattern.matches thy (t,u) then "ordered"
                 else if covers ps qs m then (if length ps = length qs then "reorder" else "fewer")
                 else ""
    in if kind = "" then () else writeln ("PM_EDGE " ^ i ^ " " ^ j ^ " " ^ kind) end
    handle Pattern.MATCH => ()
  val _ = List.app (fn x => List.app (check x) props) props
in writeln "PM_END" end
