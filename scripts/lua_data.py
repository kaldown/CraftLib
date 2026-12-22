"""Read the data out of a Lua file as text; nothing of the file is ever run.

Two readers over one tokenizer:

  read_globals(text)      a saved-variables file: only `NAME = <literal>` statements.
                          Anything else in it is an error, so a cut-off copy is noticed.
  read_assignments(text)  a data file with code around it: every `path = <literal>`
                          statement as (path, value); code is skipped. A `local X = path`
                          name is followed, so `S.seen[5] = 1` comes back under the table
                          S stands for.

A table with only positional entries is a list, any other one a dict (positional entries
then have the keys 1, 2, ... as in Lua); an empty table is {}. A nil entry is left out.
"""
import re

_TOKEN = re.compile(r"""
    (?P<space>\s+|--\[(?P<c>=*)\[.*?\](?P=c)\]|--(?!\[=*\[)[^\n]*)
  | (?P<long>\[(?P<l>=*)\[(?P<body>.*?)\](?P=l)\])
  | (?P<string>"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*')
  | (?P<number>0[xX][0-9a-fA-F]+|(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)
  | (?P<name>[A-Za-z_]\w*)
  | (?P<op>\.\.\.|\.\.|==|~=|<=|>=|.)
""", re.X | re.S)
_ESCAPE = re.compile(r"\\(\d{1,3}|.)", re.S)
_SIMPLE = {"n": "\n", "t": "\t", "r": "\r", "a": "\a", "b": "\b", "f": "\f", "v": "\v"}
_CONSTANTS = {"true": True, "false": False, "nil": None}
# A literal followed by one of these is the start of an expression, not the value.
_OPERATORS = frozenset(("..", "+", "-", "*", "/", "%", "^", "==", "~=", "<", ">", "<=", ">=",
                        "and", "or", "(", ".", "[", ":"))


class LuaDataError(ValueError):
    pass


def _unescape(text: str) -> str:
    def one(m):
        code = m.group(1)
        return chr(int(code)) if code.isdigit() else _SIMPLE.get(code, code)
    return _ESCAPE.sub(one, text)


def _number(text: str):
    if text[:2].lower() == "0x":
        return int(text, 16)
    return int(text) if text.isdigit() else float(text)


def _tokens(text: str) -> "list[tuple[str, object, int]]":
    """(kind, value, offset) per token; kind is "value", "name" or "op"."""
    out = []
    for m in _TOKEN.finditer(text):
        kind = m.lastgroup
        if m.group("space") is not None:
            continue
        if m.group("long") is not None:
            out.append(("value", m.group("body").removeprefix("\n"), m.start()))
        elif kind == "string":
            out.append(("value", _unescape(m.group()[1:-1]), m.start()))
        elif kind == "number":
            out.append(("value", _number(m.group()), m.start()))
        else:
            out.append((kind, m.group(), m.start()))
    return out


class _Reader:
    def __init__(self, text: str):
        self.text, self.tokens, self.at = text, _tokens(text), 0

    def peek(self, ahead: int = 0) -> "tuple[str, object, int]":
        i = self.at + ahead
        return self.tokens[i] if i < len(self.tokens) else ("end", None, len(self.text))

    def is_op(self, op: str, ahead: int = 0) -> bool:
        return self.peek(ahead)[:2] == ("op", op)

    def fail(self, what: str):
        kind, value, offset = self.peek()
        line = self.text.count("\n", 0, offset) + 1
        found = "the end of the file" if kind == "end" else repr(value)
        raise LuaDataError(f"line {line}: expected {what}, found {found}")

    def expect(self, op: str) -> None:
        if not self.is_op(op):
            self.fail(f"'{op}'")
        self.at += 1

    def literal(self):
        kind, value, _ = self.peek()
        if kind == "value":
            self.at += 1
            return value
        if kind == "name" and value in _CONSTANTS:
            self.at += 1
            return _CONSTANTS[value]
        if self.is_op("-"):
            number = self.peek(1)
            if number[0] == "value" and isinstance(number[1], (int, float)):
                self.at += 2
                return -number[1]
        if self.is_op("{"):
            return self.table()
        self.fail("a value")

    def table(self):
        self.expect("{")
        keyed, items, position = {}, [], 0
        while not self.is_op("}"):
            if self.is_op("["):
                self.at += 1
                key = self.literal()
                self.expect("]")
                self.expect("=")
                value = self.literal()
            elif self.peek()[0] == "name" and self.is_op("=", 1):
                key = self.peek()[1]
                self.at += 2
                value = self.literal()
            else:
                position += 1
                key, value = None, self.literal()
                if value is not None:
                    items.append((position, value))
            if key is not None and value is not None:
                if isinstance(key, (dict, list)):
                    self.fail("a string or number key")
                keyed[key] = value
            if self.is_op(",") or self.is_op(";"):
                self.at += 1
            elif not self.is_op("}"):
                self.fail("',' or '}'")
        self.at += 1
        if keyed or len(items) != position:
            return {**dict(items), **keyed}
        return [value for _, value in items] if items else {}

    def path(self) -> "tuple | None":
        """A name with .name and [literal] steps, or None; the position moves past it."""
        kind, value, _ = self.peek()
        if kind != "name" or value in _CONSTANTS:
            return None
        self.at += 1
        steps = [value]
        while True:
            if self.is_op(".") and self.peek(1)[0] == "name":
                steps.append(self.peek(1)[1])
                self.at += 2
            elif self.is_op("[") and self.peek(1)[0] == "value" and self.is_op("]", 2):
                steps.append(self.peek(1)[1])
                self.at += 3
            else:
                return tuple(steps)

    def ends_here(self) -> bool:
        return self.peek()[1] not in _OPERATORS or self.peek()[0] == "value"


def read_globals(text: str) -> dict:
    """name -> value of a saved-variables file (`NAME = <literal>` statements only)."""
    r, out = _Reader(text), {}
    while r.peek()[0] != "end":
        kind, name, _ = r.peek()
        if kind != "name":
            r.fail("a variable name")
        r.at += 1
        r.expect("=")
        out[name] = r.literal()
    return out


def read_assignments(text: str) -> "list[tuple[tuple, object]]":
    """(path, value) of every statement that assigns a literal, outside function bodies."""
    r = _Reader(text)
    out, names = [], {}
    # Open blocks: a function body is code whose assignments are not the file's data. Every
    # Lua block ends with "end" (or "until"); for/while take theirs through "do".
    blocks: list[str] = []
    while r.peek()[0] != "end":
        kind, word, _ = r.peek()
        if kind == "name" and word in ("function", "do", "if", "repeat"):
            blocks.append(word)
            r.at += 1
            continue
        if kind == "name" and word in ("end", "until"):
            if blocks:
                blocks.pop()
            r.at += 1
            continue
        local = kind == "name" and word == "local"
        if local:
            r.at += 1
        start = r.at
        path = r.path()
        if path is None:
            r.at = max(start, r.at) + (0 if local else 1)
            continue
        if not r.is_op("=") or "function" in blocks:
            continue
        r.at += 1
        path = names.get(path[0], (path[0],)) + path[1:] if not local else path
        begin = r.at
        try:
            value = r.literal()
            if r.ends_here():
                if local:
                    names.pop(path[0], None)
                out.append((path, value))
                continue
        except LuaDataError:
            pass
        r.at = begin
        target = r.path() if local and len(path) == 1 else None
        if target is not None and r.ends_here():
            names[path[0]] = names.get(target[0], (target[0],)) + target[1:]
            continue
        r.at = begin
    return out
