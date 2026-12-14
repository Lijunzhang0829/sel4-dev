"""Lexical body metrics, not counts of tactic invocations by the kernel."""
import re

TOKEN = re.compile(r'\\<comment>|\\<open>|\\<close>|\(\*|\*\)|‹|›|"(?:\\.|[^"\\])*"|[\w\'.]+|\s+|.',re.S)


def measure(body):
    comments = cartouche = ignored = 0
    words, lines = [], set()
    line = 1
    for match in TOKEN.finditer(body):
        t = match.group()
        start = line
        line += t.count('\n')
        if comments:
            comments += int(t == '(*') - int(t == '*)')
            continue
        if not cartouche and t == '(*':
            comments = 1
            continue
        if not cartouche and t == r'\<comment>':
            ignored = 1
            continue
        nested = cartouche
        if t in ('‹',r'\<open>'):
            cartouche += 1
        if t in ('›',r'\<close>'):
            cartouche = max(0, cartouche - 1)
        if ignored:
            if nested and not cartouche:
                ignored = 0
            continue
        if not t.isspace():
            lines.update(range(start, line+1))
            if not nested and not cartouche:
                words.append(t)
    return dict(loc=len(lines), have=words.count('have'), hence=words.count('hence'), wp=words.count('wp'))
