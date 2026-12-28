  (* Extends the frozen probe evaluator in a disposable Isabelle process.
     Reload no target proof. Every branch starts from the same Arch state. *)
  fun emit fields = writeln ("PM_" ^ space_implode " " fields)
  fun file id kind = File.read (Path.explode ("/samples/" ^ id ^ "." ^ kind))
  fun us t = Time.toMicroseconds (Time.- (Time.now (), t)) |> LargeInt.toInt
  fun n i = Int.toString i
  val extended = File.exists (Path.explode "/samples/extended")
  fun bounded id ready (policy,limit,actions) =
    let
      val start = Time.now ()
      fun finish code = emit ["RESULT",id,policy,n limit,code,n (us start)]
      fun walk deferred [] = finish (if deferred then "deferred" else "open")
        | walk deferred ((key,text)::rest) =
          let
            val left = limit * 1000 - us start
            val slice = if (policy = "split" orelse policy = "retry") andalso not (null rest)
                        then Int.min (left,limit * 500) else left
          in if left <= 0 then finish "deadline"
             else let
               val t = Time.now ()
               val verdict =
                 (if Toplevel.is_theory
                     (Timeout.apply (Time.fromMicroseconds (LargeInt.fromInt slice))
                         (run text) ready)
                  then "closed" else "partial")
                 handle Timeout.TIMEOUT _ => "timeout"
                  | exn => if Exn.is_interrupt exn then Exn.reraise exn else "failed"
               val elapsed = us start
               val _ = emit ["ACTION",id,policy,n limit,key,verdict,n (us t),n elapsed]
             in
               if elapsed > limit * 1000 then finish "deadline"
               else if verdict = "timeout" then
                 if policy = "split" orelse policy = "retry" then walk true rest
                 else finish "deadline"
               else if verdict = "closed" then finish key
               else walk deferred rest
             end
          end
    in walk false actions end
  fun sample (index,id) =
    let
      val prefix = file id "prefix"
      val head = file id "head"
      val keys = space_explode " " (file id "actions")
      val strategies = map (fn k => (k,head ^ file id k)) keys
      val local_only = map (fn k => (k,head ^ "by " ^ k ^ "\n")) ["simp","auto","blast"]
      val t = Time.now ()
      val ready = if prefix = "" then arch else
          Timeout.apply (Time.fromSeconds 15) (run prefix) arch
      val _ = if Toplevel.is_theory ready then () else error "Bad prefix"
      val _ = emit ["LOADED",id,n (us t)]
      fun pair limit = [("feedback",limit,strategies), ("local",limit,local_only)] @
        (if extended then [("split",limit,strategies)] else [])
      val order = if index mod 2 = 0 then pair 100 @ rev (pair 1000)
                  else pair 1000 @ rev (pair 100)
        val followup = if extended andalso member (op =) ["alpha_eq_pt","delta_eq_pg","priority"] id
                     then [("retry",12000,tl strategies)] else []
    in List.app (bounded id ready) (order @ followup) end
  fun safe (i,id) = sample (i,id) handle exn =>
    (emit ["BROKEN",id]; writeln (Runtime.exn_message exn))
  val ids = File.read (Path.explode "/samples/index") |> split_lines |> filter_out (fn s => s="")
in emit ["READY"]; List.app safe (map_index I ids); emit ["END"] end
