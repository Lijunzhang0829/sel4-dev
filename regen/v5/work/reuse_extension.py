"""ProofMason-only CLI and shared Theory support."""
import json
from pathlib import Path
import re

def library_name(lib, require, validate, tr):
    require(isinstance(lib,dict) and set(lib)=={"aux","imports","arch"} and
            isinstance(lib["arch"],bool) and isinstance(lib["aux"],str) and
            isinstance(lib["imports"],list) and all(isinstance(k,str) for k in lib["imports"]),
            "Expected a library with aux, imports and arch")
    validate(dict(aux=lib["aux"],proof="by simp"))
    require(re.search(r"(?m)^\s*(lemma|theorem|corollary)\s+",lib["aux"]), "Expected a named lemma")
    require(not re.search(r"\[\s*(simp|intro|elim|dest)\b",lib["aux"]), "Use local automation rules")
    return "Library_"+tr.fingerprint(lib)


def libraries(item, library_name, require):
    libs = item.get("libraries", [])
    require(isinstance(libs,list), "Expected libraries array")
    result = {}
    for lib in libs:
        name = library_name(lib)
        require(set(lib["imports"]) <= set(item["imports"]), "Declare library prerequisites in imports")
        result[name] = lib
    return result


def render(files, items, theory, base):
    for name,lib in items.items():
        lines = ["theory "+name, 'imports "' + base + '"']
        lines += ["  "+theory(dep) for dep in lib["imports"]]
        lines += ["begin"]
        if lib["arch"]:
            lines += ["context begin interpretation Arch ."]
        lines += [lib["aux"]] + ["end"]*(1+int(lib["arch"])) + [""]
        files[name+".thy"] = "\n".join(lines).encode()


def options(sub, show, c):
    lib = sub.add_parser("library", help="Package a helper draft. Only checked consumers can publish it.")
    lib.add_argument("file", type=Path)
    lib.add_argument("--dep", action="append",default=[])
    lib.add_argument("--arch",action="store_true")
    show.add_argument("--target", help="Consumer of this provider")
    view = show.add_mutually_exclusive_group()
    view.add_argument("--statement", action="store_true", help="Fixed context and statement only")
    view.add_argument("--declaration", help="One selected auxiliary declaration by name")
    view.add_argument("--aux-lines", help="Inclusive 1-based FIRST:LAST in the selected aux")
    c.add_argument("--library", type=Path, action="append",default=[])


def package(args, inv, library_name, require):
    lib = dict(aux=args.file.read_text(), imports=list(dict.fromkeys(args.dep)), arch=args.arch)
    library_name(lib)
    require(set(lib["imports"]) <= inv.selected().keys(), "Library requires selected imports")
    print(json.dumps(lib))


def show(args, inv, require, tr, digest, encode):
    if args.target:
        inv.contract(args.target)
    if __package__:
        from .knowledge_events import aux_excerpt, body_access
    else:
        from knowledge_events import aux_excerpt, body_access
    contract = inv.contract(args.id)
    selected = None if args.statement else inv.selected().get(args.id)
    if args.declaration is not None or args.aux_lines is not None:
        require(selected, "No selected proof available")
        rendered, access = aux_excerpt(selected["aux"], args.declaration, args.aux_lines)
        view = "declaration" if args.declaration is not None else "aux_lines"
    else:
        view = "statement" if args.statement else "full"
        rendered = (("\n".join([*contract["context"], contract["statement"]])+"\n").encode()
                    if args.statement else inv.render(args.id, selected))
        access = body_access("show", selected["aux"] if selected else "", contract["name"])
    tr.emit("provider_read" if selected else "contract_read",
            target_ids=[args.target] if args.target else [], provider=args.id, view=view,
            version=digest(encode(selected)) if selected else None, output_bytes=len(rendered),
            access=access)
    print(rendered.decode(), end="")
