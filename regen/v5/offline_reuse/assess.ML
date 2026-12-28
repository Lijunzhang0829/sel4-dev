  (* No access to the held-out operation. All branches start at exactly st. *)
  fun report fields = writeln ("PM_" ^ space_implode " " fields)
  fun num n = Int.toString n
  fun millis t = num (LargeInt.toInt (Time.toMicroseconds (Time.-(Time.now (), t))))
  fun tick () = Time.now ()
  fun timed ms f = Timeout.apply (Time.fromMilliseconds (LargeInt.fromInt ms)) f
  val load_limit = if File.exists (Path.explode "/code/retry") then 60000 else 15000
  val fast = File.exists (Path.explode "/code/fast")
  val simplify = File.exists (Path.explode "/code/simplify")
  datatype view = Full of Toplevel.state | Inner of Proof.state
  fun proof (Full s) = Toplevel.proof_of s
    | proof (Inner p) = p
  fun open_goals st = Thm.prems_of (#goal (Proof.raw_goal (proof st)))
  fun same (x,y) = x aconv y
  fun same_list (xs,ys) = eq_list same (xs,ys)
  fun conclusion t = Logic.strip_assums_concl t
  fun consts t = Term.add_const_names t [] |> filter_out (fn c =>
      member (op =) ["Pure.imp", "Pure.all", "HOL.Trueprop", "HOL.eq", "Pure.eq"] c)
  fun eq_term (Const ("HOL.Trueprop",_) $ (Const ("HOL.eq",_) $ _ $ _)) = true
    | eq_term t = can Logic.dest_equals t
  fun fact ctxt target name =
    let val th = Proof_Context.get_thm ctxt name
        val c = Thm.concl_of th
        val top = conclusion target
        val d = if Term.could_unify (c,top) then 1 else 0
        val x = length (inter (op =) (consts c) (consts top))
        val n = Thm.nprems_of th
    in (name, d, x, n, eq_term c) end
  fun order ((a,d,x,n,_),(b,e,y,m,_)) =
    prod_ord int_ord (prod_ord int_ord (prod_ord int_ord string_ord))
      ((~d,(~x,(n,a))),(~e,(~y,(m,b))))
  fun match_tail original after =
    let val tail = tl original
        val left = length after - length tail
    in if left >= 0 andalso same_list (drop left after,tail)
       then SOME (take left after) else NONE end
  fun assess id st names =
    let
      val start = tick ()
      val st = Full st
      val orig = open_goals st
      val target = hd orig
      val ctxt = Proof.context_of (proof st)
      val ranked = sort order (map_filter (try (fact ctxt target)) names)
      val _ = report ["STATE",id,num (length orig), num (Term.size_of_term target),
                      num (length names),num (length ranked),millis start]
      (* Pure apply without forcing the pretty-printer for a failed method. *)
      fun command method s =
        if fast then
          let val p = proof s
              val (text, _) = Method.read_closure_input (Proof.context_of p)
                                (Input.string ("(" ^ method ^ ")"))
          in case Seq.pull (Proof.apply (text, Position.no_range) p) of
            SOME (Seq.Result result, _) => Inner result
          | _ => raise Match end
        else case s of Full orig => Full (run ("apply (" ^ method ^ ")\n") orig)
          | _ => raise Match
      fun attempt name method =
        let val t = tick ()
            fun act () =
              let val next = command method st
                  val gs = open_goals next
              in if same_list (orig,gs) then ("same",0,0)
                 else (case match_tail orig gs of NONE => ("other",0,0)
                   | SOME ts =>
                      let val sz = Integer.sum (map Term.size_of_term ts)
                          fun discharge 0 s = same_list (open_goals s,tl orig)
                            | discharge n s = let val v = command "assumption | rule refl" s
                                in length (open_goals v) = length (open_goals s) - 1
                                   andalso discharge (n-1) v end
                          val status = if null ts then "closed"
                            else if length ts <= 4 andalso
                              try (discharge (length ts)) next = SOME true
                            then "cheap" else "residual"
                      in (status,length ts,sz) end) end
            val (code,n,sz) = (timed 100 act ()
              handle Timeout.TIMEOUT _ => ("timeout",0,0)
                | exn => if Exn.is_interrupt exn then Exn.reraise exn else ("failed",0,0))
        in report ["TRY",id,name,code,num n,num sz,millis t] end
      val _ = attempt "local" "assumption | rule refl"
      val _ = attempt "simp" "simp"
      fun candidate (rank,(name,d,x,n,equality)) =
        let val _ = report ["FACT",id,name,num (rank+1),num d,num x,num n]
            val _ = if simplify then
                      (attempt ("only:" ^ name) ("simp only: " ^ name);
                       attempt ("add:" ^ name) ("simp add: " ^ name))
                    else (attempt ("rule:" ^ name) ("rule " ^ name);
                      if equality then
                        (attempt ("sym:" ^ name) ("rule " ^ name ^ "[symmetric]");
                         attempt ("subst:" ^ name) ("subst " ^ name)) else ())
        in () end
      val _ = List.app (fn item => (candidate item; report ["RANK",id,num (#1 item+1),millis start])) (map_index I ranked)
      val _ = if same_list (open_goals st,orig) then () else error "state changed"
    in report ["FIN",id,millis start] end
  fun job id =
    let
      val dir = "/samples/" ^ id
      val text = File.read (Path.explode (dir ^ ".input"))
      val names = space_explode "\n" (File.read (Path.explode (dir ^ ".names")))
           |> filter_out (fn x => x = "")
      val start = tick ()
      val first = Exn.capture (timed load_limit (evaluate id false true)) text
    in case first of
        Exn.Exn exn => report ["MISS", id, millis start,
               (case exn of Timeout.TIMEOUT _ => "timeout" | _ => "error")]
      | Exn.Res st =>
          (report ["LOAD",id,millis start];
           if Toplevel.is_proof st andalso not (null (open_goals (Full st)))
           then timed 4000 (assess id st) names
           else report ["SKIP",id,"no_goal"])
    end
  fun safe id = job id handle exn =>
     (report ["SKIP", id, "exception"]; writeln (Runtime.exn_message exn))
  val ids = space_explode "\n" (File.read (Path.explode "/samples/index")) |> filter_out (fn x => x="")
in report ["READY"]; List.app safe ids; report ["END"] end
