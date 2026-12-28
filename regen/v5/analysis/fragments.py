"""Exact bytes and block hashes establish text retention, not authorship."""
from collections import defaultdict
import json
import re
from ..work.usage_examples import declaration_hashes, mask_syntax
from .archive import sha


def recover(work, events):
    """Recover matching files below role directories without following agent paths."""
    widths, roles, wanted = set(), set(), set()
    for e in events:
        if e["event_type"] in ("proof_file", "board_assist_complete"):
            if e.get("file_bytes"):
                widths.add(e["file_bytes"])
                wanted.add(e["file_hash"])
            roles.add(e.get("agent_id"))
    result = {}
    for role in sorted(r for r in roles if r and r != "state" and re.fullmatch(r"[\w-]+", r)):
        folder = work/role
        if folder.is_symlink() or not folder.is_dir():
            continue
        for path in folder.rglob("*"):
            if path.is_symlink() or not path.is_file() or path.stat().st_size not in widths:
                continue
            body = path.read_bytes()
            key = sha(body)
            if key in wanted:
                result[key] = body
    return result


def blocks(item):
    output = defaultdict(set)
    for field, text in [("aux", item["aux"]), *[("library", lib["aux"]) for lib in item.get("libraries", [])]]:
        for key in declaration_hashes(text):
            output[key].add(field)
    return output


def retention(event, raw, item, target, index):
    """Match a candidate, library descriptor, file or individual complete declarations."""
    if raw is not None and sha(raw) != event["file_hash"]:
        raise ValueError("Mismatched delivery")
    mode, where, matched = None, set(), set()
    text = raw.decode(errors="replace").strip() if raw else ""
    if text:
        try:
            packed = json.loads(text)
        except ValueError:
            packed = None
        if isinstance(packed, dict) and (packed == item or packed.get(target) == item):
            mode = "candidate"
        elif packed in item.get("libraries", []):
            mode = "descriptor"
        else:
            for field, body in [("aux", item["aux"]), ("proof", item["proof"]),
                                *[("library", lib["aux"]) for lib in item.get("libraries", [])]]:
                if text in body:
                    code = mask_syntax(body)[0]
                    if any(code[m.start():m.end()].strip() for m in re.finditer(re.escape(text), body)):
                        where.add(field)
            if where:
                mode = "whole"
    hashes = event.get("declaration_hashes")
    if hashes is None:
        hashes = declaration_hashes(text) if text else []
    for key in hashes:
        if key in index:
            matched.add(key)
            where.update(index[key])
    if not mode and matched:
        mode = "declarations"
    return dict(match=mode, fields=sorted(where), matching_blocks=sorted(matched),
                delivered_blocks=len(set(hashes)), recovered=raw is not None)
