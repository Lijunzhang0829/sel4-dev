"""Streaming retrieval from accepted declarations. No scoring labels in this module."""
from collections import Counter, defaultdict
from functools import lru_cache
from heapq import nlargest
from math import log, sqrt
from pathlib import Path
import re
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / 'activation'))
import inventory as inv

WORD = re.compile(r"[a-zA-Z][a-zA-Z0-9']+")
LEMMA = re.compile(r"(?m)^\s*(?:lemma|theorem|corollary)\s+([\w']+)")
ISAR = re.compile(r"\\<[^>]*>|[a-zA-Z][a-zA-Z0-9_']*")
STOP = set("and by is for or where if else in of it on at to using apply shows assumes lemma "
           "fixes obtains that using unfolding case goal subgoal goals proof theorem have then "
           "corres lambda rule simp add def true false return top proof qed begin end".split())


def terms(text):
    return {x.lower() for x in WORD.findall(text)} - {
        "lemma", "theorem", "corres", "longrightarrow", "and", "top", "lambda", "def"}


def legacy(aux, lib):
    # Board.find's blank query + target, restricted to the same accepted helpers.
    marks = list(LEMMA.finditer(aux))
    for i, m in enumerate(marks):
        head = aux[m.start():marks[i+1].start() if i+1<len(marks) else len(aux)].strip()
        if not lib:
            head = re.split(r'(?m)^\s*(?:by|apply|proof)\b', head)[0]
        yield m[1], (terms(head), terms(m[1]))


def features(text):
    tokens = set()
    for x in ISAR.findall(text):
        if x.startswith("\\"):
            continue
        x = x.strip("'")
        if len(x)<2 or x.lower() in STOP:
            continue
        tokens.add(x.lower())
        for piece in re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", x).lower().split("_"):
            if len(piece)>2 and piece not in STOP:
                tokens.add(piece)
    return frozenset(tokens)


def top(scores, allowed):
    # Stable tie order inherited from board (provider, declaration order).
    return [k for v,k in nlargest(8, ((v,k) for k,v in scores.items() if v>0 and k in allowed),
                                    key=lambda x:(x[0], -x[1]))]


class Index:
    def __init__(self, spec):
        self.a = inv.Archive(spec)
        self.spec = spec
        self.tasks = {k:features(v["statement"]) for k,v in spec.items()}
        self.docs = []
        self.address = {}
        self.by_name = defaultdict(list)
        self.legacy = {}
        self.source = defaultdict(list)
        self.postings = defaultdict(list)
        self.cited = {}
        self.frequency = Counter()
        self.known = set()
        self.features = {}
        self.precedents = {}

    def accept(self, e):
        self.a.publish(e)
        added = sorted(set(self.a.entries)-self.known)
        for p in added:
            item = self.a.entries[p]
            raw = dict(legacy(item["aux"], p.startswith("Library_")))
            for name, kind, head, _ in inv.source_units(item):
                assert kind=="aux" and (p,name) not in self.address
                i = len(self.docs)
                self.legacy[i] = raw[name]
                self.source[p].append(i)
                self.address[p,name] = i
                self.by_name[name].append(i)
                self.docs.append((p,name))
                self.features[i] = features(head)
                for token in sorted(self.features[i]):
                    self.postings[token].append(i)
        self.known.update(added)
        for t in e["added"]:
            # Only proof text that has already passed acceptance in this batch.
            visible = self.a.closure(t)
            item = self.a.entries[t]
            names = self.by_name.keys() & set(inv.ci.ab.WORD.findall(item["aux"]+"\n"+item["proof"]))
            used = set()
            for part in (item["aux"], item["proof"]):
                for _,n,*_ in inv.ci.references(part,names):
                    which = [i for i in self.by_name[n] if self.docs[i][0] in visible]
                    if len(which)==1 and (t,n) not in self.address:
                        used.add(which[0])
            self.cited[t] = used
            self.frequency.update(sorted(used))
        self.weights = {w: (1+log((1+len(self.docs))/(1+len(ii))))**2
                        for w,ii in self.postings.items()}
        self.norm = {i:self.length(tokens) for i,tokens in self.features.items()}
        self.precedents.clear()
        self.sim.cache_clear()

    def length(self, tokens):
        return sqrt(sum(self.weights.get(x,0) for x in sorted(tokens))) or 1.

    @lru_cache(maxsize=80)
    def sim(self, query):
        if not query or not self.docs:
            return {}
        dot = defaultdict(float)
        for w in sorted(query):
            if w in self.weights:
                for i in self.postings[w]:
                    dot[i] += self.weights[w]
        q = self.length(query)
        return {i:d/(q*self.norm[i]) for i,d in dot.items()}

    def target(self, t):
        if t in self.precedents:
            return self.precedents[t]
        words = terms(self.spec[t]["statement"])
        order = sorted(self.legacy, key=lambda i:(self.docs[i][0],i))
        find = {i:len(words & self.legacy[i][0])+3*len(words & self.legacy[i][1]) for i in order}
        ranked = sorted((i for i in order if find[i]), key=lambda i:-find[i])
        find = {i:len(ranked)-j for j,i in enumerate(ranked)}
        qt = self.tasks[t]
        base = self.sim(qt)
        # Similar accepted contracts vote for their own helper family, imports
        # and especially the helpers directly named in their proof text.
        neighbors = []
        for other in sorted(self.cited):
            if t==other or t in self.a.closure(other):
                continue
            common = qt & self.tasks[other]
            if common:
                score = len(common)/sqrt(len(qt)*len(self.tasks[other]))
                neighbors.append((score, other))
        repo = defaultdict(float)
        for s, other in nlargest(8,neighbors):
            for i in self.source[other]:
                repo[i] += s * .35
            for p in sorted(self.a.dependencies[other]):
                for i in self.source[p]:
                    repo[i] += s * .15
            for i in self.cited[other]:
                repo[i] += s
        room = {i for i,(p,n) in enumerate(self.docs) if p!=t and t not in self.a.closure(p)}
        self.precedents[t] = find,base,dict(repo),room
        return self.precedents[t]

    def rank(self,t,exclude,exposed,recent,scope,local="",goal="",command="",error=""):
        if not self.docs:
            return {},set()
        find,base,repo,room = self.target(t)
        allowed = room.difference(i for n in exclude for i in self.by_name.get(n,()))
        # No scope inferred from the consumer's eventual formal dependencies.
        graph = dict(repo)
        for p in sorted(scope):
            for i in self.source.get(p,()):
                graph[i] = graph.get(i,0)+.5
        scores = [base, graph, self.sim(features(local)), self.sim(features(goal)),
                  self.sim(features(command+" "+error))]
        raw = {"find":top(find,allowed),"popular":top(self.frequency,allowed),
               "recent":[i for i in reversed(recent) if i in allowed][:8]}
        # Normalize each channel, same scale throughout. An empty channel adds nothing.
        weights = [1.,.75,1.,1.,.65]
        factors = [weight/(max((x[i] for i in x if i in allowed),default=0.) or 1)
                   for weight,x in zip(weights,scores)]
        variants = {k:{} for k in ("T","TR","TL","TG","TC","TGC","TLGC","TLGCR","TLGCRE",
                                    "TE","TRE","TRG","TLGCE")}
        for i in sorted(allowed):
            a,b,c,d,e = (s.get(i,0)*f for s,f in zip(scores,factors))
            current = a+c+d+e
            total = current+b
            f = .5*(i in exposed)
            values = (a,a+b,a+c,a+d,a+e,a+d+e,current,total,total+f,a+f,a+b+f,a+b+d,current+f)
            for k,v in zip(variants,values):
                if v:
                    variants[k][i] = v
        for k,v in variants.items():
            raw[k] = top(v,allowed)
        return raw,allowed
