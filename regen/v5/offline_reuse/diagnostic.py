"""Post-hoc diagnostics only. Neither lexical labels nor future actions feed the ranker."""
from collections import Counter
import gzip
import json
from pathlib import Path
from argparse import ArgumentParser
from score import CHANGED, SUCCESS, candidates, controls_failed, stats


def analyze(infile):
    by = {kind: Counter() for kind in ("obtains","remaining")}
    shapes = Counter()
    timing = {k:[] for k in ("attempts","accepted_prefix_us","controls","rank","top3_trials")}
    confirmed = []
    plain = []
    samples = []
    with gzip.open(infile,"rt") as stream:
        for row in map(json.loads,stream):
            i = row["id"]
            b,a = row["methods"],row["commands"]
            lab = row["heldout"] or {}
            mention = set(lab.get("next_names",[]))
            if lab.get("plain"):
                n = lab["plain"].split(":")[1]
                result = b["trials"].get(lab["plain"],["unknown"])[0]
                plain.append(dict(id=i,target=row["target"],method=lab["plain"],status=b["status"],
                                  result=result,rank=b["facts"].get(n,[None])[0]))
            if b["status"]!="ok":
                continue
            methods = b["trials"]
            obtains = set(row["obtains"])
            candidates_ok = candidates(b,SUCCESS)
            if b["visible"]:
                timing["accepted_prefix_us"].append(b["load_us"])
                timing["rank"].append(b["rank_us"])
                timing["controls"].append(sum(methods[k][-1] for k in ("local","simp")))
                timing["top3_trials"].append(sum(v[-1] for m,v in methods.items() if ":" in m and
                                               b["facts"][m.split(":")[1]][0] <= 3))
            for n, (rank,unify,overlap,_) in b["facts"].items():
                op="rule:"+n
                code, count, size, duration = methods[op]
                c=by["obtains" if n in obtains else "remaining"]
                c["trials"]+=1
                c["no_shared_constant"]+=int(not overlap)
                c["screen"]+=unify
                c[code]+=1
                c["expanded"]+=int(code=="residual" and count>1)
                c["next_name"]+=int(n in mention)
                c["plain_rule"]+=int(lab.get("plain")==op)
                c["top3"]+=int(rank<=3)
                if code in CHANGED:
                    c["changed"]+=1
                    c["changed_and_next_name"]+=int(n in mention)
                    c["changed_zero_overlap"]+=int(not overlap)
                    c["screen_missed_changed"]+=int(not unify)
                timing["attempts"].append(duration)
            if candidates_ok:
                shapes["candidate_win_states"]+=1
                shapes["wins_lost_without_obtains"]+=int(not (candidates_ok-obtains))
                wins = [k for k,v in methods.items() if ":" in k and v[0] in SUCCESS]
                tested = [k for k in wins if a["trials"].get(k,["missing"])[0] in SUCCESS]
                extra = bool(tested and controls_failed(a) and controls_failed(b))
                confirmed.append(dict(id=i,probe=row["probe"],target=row["target"],sample=row["kind"],
                                      wins=wins,matched=tested,additional=extra,
                                      local={k:methods[k][0] for k in ("local","simp")}))
            if mention:
                shapes["mentions"]+=1
                shapes["only_obtains"]+=int(not (mention-obtains))
            if i in ("00076","00205","00378","00951"):
                samples.append(dict(id=i,probe=row["probe"],target=row["target"],
                                    next_names=sorted(mention),controls={k:methods[k] for k in ("local","simp")},
                                    outcomes={k:v for k,v in methods.items() if k.split(":")[-1] in mention}))
    return dict(by_header=by, observations=shapes, timing={k:stats(v) for k,v in timing.items()},
                checked_wins=confirmed, plain=plain, sample_details=samples)


if __name__ == "__main__":
    cli = ArgumentParser(description=__doc__)
    cli.add_argument("out",type=Path)
    out = cli.parse_args().out
    data=analyze(out/"trials.jsonl.gz")
    (out/"diagnostic.json").write_text(json.dumps(data,indent=2,sort_keys=True)+"\n")
    print(data["by_header"])
