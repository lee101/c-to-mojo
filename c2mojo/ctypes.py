"""C type model, a parser for clang's printed `qualType` strings, and the C -> Mojo type map.

clang prints types the way a C declaration would spell them with the name removed
(`int (*)(void *, const char *)`, `unsigned char [16][4]`, `struct node *const`), so the
parser is a small C abstract-declarator parser. Typedef names are kept as `Named` and
resolved through the translation's typedef table, so project typedefs can still be
emitted as Mojo aliases while semantic checks look at the canonical type.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional


class CType:
    const: bool = False

    def strip(self) -> "CType":
        return self


@dataclass
class Builtin(CType):
    name: str  # canonical: 'int', 'unsigned int', 'char', 'float', 'void', '_Bool', ...
    const: bool = False


@dataclass
class Pointer(CType):
    to: CType
    const: bool = False


@dataclass
class Array(CType):
    elem: CType
    size: Optional[int]  # None for `[]`
    const: bool = False


@dataclass
class Func(CType):
    ret: CType
    params: list
    variadic: bool = False
    const: bool = False


@dataclass
class Record(CType):
    kind: str  # 'struct' | 'union'
    name: str  # tag name, or a synthesised `anon_<line>_<col>` key
    const: bool = False


@dataclass
class Enum(CType):
    name: str
    const: bool = False


@dataclass
class Named(CType):
    """A typedef name (resolved later through the typedef table)."""

    name: str
    const: bool = False


@dataclass
class Unknown(CType):
    text: str
    const: bool = False


# ----------------------------------------------------------------------------- parser

_TOKEN = re.compile(
    r"\s*(?:(?P<anon>\((?:unnamed|anonymous)[^)]*\))|(?P<id>[A-Za-z_][A-Za-z_0-9:]*)|"
    r"(?P<num>\d+)|(?P<ell>\.\.\.)|(?P<p>[*()\[\],&]))"
)

_QUALS = {"const", "volatile", "restrict", "__restrict", "_Nonnull", "_Nullable",
          "_Null_unspecified", "__unaligned", "_Atomic", "__strong", "__weak"}
_INT_WORDS = {"signed", "unsigned", "short", "long", "int", "char"}
_BASE_WORDS = _INT_WORDS | {"void", "float", "double", "_Bool", "bool", "__int128", "_Float16", "__fp16"}


def _tokenize(s: str):
    toks = []
    pos = 0
    s = re.sub(r"__attribute__\(\(.*?\)\)", "", s)
    while pos < len(s):
        m = _TOKEN.match(s, pos)
        if not m or m.end() == pos:
            if s[pos:].strip() == "":
                break
            raise ValueError(f"cannot tokenize type {s!r} at {pos}")
        pos = m.end()
        for k in ("anon", "id", "num", "ell", "p"):
            v = m.group(k)
            if v is not None:
                toks.append((k, v))
                break
    return toks


def anon_key(text: str) -> str:
    """`(unnamed struct at /x/t.c:3:9)` -> `anon_3_9` (file dropped; collisions resolved by caller)."""
    m = re.search(r"at (.*?):(\d+):(\d+)\)", text)
    if m:
        return anon_key_for(m.group(1), m.group(2), m.group(3))
    return "anon"


def anon_key_for(path, line, col) -> str:
    import os

    base = re.sub(r"[^A-Za-z0-9]", "_", os.path.basename(path or "x"))
    return f"anon_{base}_{line}_{col}"


class _Parser:
    def __init__(self, s: str):
        self.src = s
        self.toks = _tokenize(s)
        self.i = 0

    def peek(self, k=0):
        j = self.i + k
        return self.toks[j] if j < len(self.toks) else (None, None)

    def take(self):
        t = self.peek()
        self.i += 1
        return t

    def expect(self, v):
        t = self.take()
        if t[1] != v:
            raise ValueError(f"expected {v!r} in {self.src!r}, got {t}")

    def parse_type(self) -> CType:
        base = self.parse_specifiers()
        t = self.parse_abstract(base)
        return t

    def parse_specifiers(self) -> CType:
        const = False
        words = []
        tag = None
        name = None
        while True:
            k, v = self.peek()
            if k == "id" and v in _QUALS:
                self.take()
                if v == "const":
                    const = True
                continue
            if k == "id" and v in ("struct", "union", "enum", "class"):
                self.take()
                tag = "struct" if v == "class" else v
                k2, v2 = self.peek()
                if k2 == "anon":
                    self.take()
                    name = anon_key(v2)
                elif k2 == "id":
                    self.take()
                    name = v2
                    # `struct S::(anonymous at ..)` etc
                    if self.peek()[0] == "anon":
                        name = anon_key(self.take()[1])
                else:
                    name = "anon"
                continue
            if k == "anon" and tag is None and not words and name is None:
                # bare `(unnamed struct at ...)` spelled without tag keyword
                self.take()
                txt = v
                tag = "union" if "union" in txt else ("enum" if "enum" in txt else "struct")
                name = anon_key(txt)
                continue
            if k == "id" and v in _BASE_WORDS and tag is None and name is None:
                self.take()
                words.append(v)
                continue
            if k == "id" and tag is None and not words and name is None:
                self.take()
                name = v
                continue
            break
        if tag in ("struct", "union"):
            return Record(tag, name or "anon", const)
        if tag == "enum":
            return Enum(name or "anon", const)
        if words:
            return Builtin(_canon_builtin(words), const)
        if name is not None:
            return Named(name, const)
        raise ValueError(f"no type specifier in {self.src!r}")

    def _nested_declarator_follows(self) -> bool:
        # after '(' : nested declarator if next is '*', '(', '[' or '^'(blocks); params otherwise.
        k, v = self.peek(1)
        return v in ("*", "(", "[", "&")

    def parse_abstract(self, base: CType) -> CType:
        while self.peek()[1] in ("*", "&"):
            self.take()
            const = False
            while self.peek()[0] == "id" and self.peek()[1] in _QUALS:
                if self.take()[1] == "const":
                    const = True
            base = Pointer(base, const)
        if self.peek()[1] == "(" and self._nested_declarator_follows():
            self.take()
            start = self.i
            depth = 1
            while depth:
                v = self.take()[1]
                if v is None:
                    raise ValueError(f"unbalanced parens in {self.src!r}")
                depth += v == "("
                depth -= v == ")"
            end = self.i  # just after ')'
            base = self.parse_suffixes(base)
            after = self.i
            sub = _Parser.__new__(_Parser)
            sub.src, sub.toks, sub.i = self.src, self.toks[start:end - 1], 0
            t = sub.parse_abstract(base)
            self.i = after
            return t
        return self.parse_suffixes(base)

    def parse_suffixes(self, base: CType) -> CType:
        sufs = []
        while self.peek()[1] in ("[", "("):
            if self.take()[1] == "[":
                n = None
                if self.peek()[0] == "num":
                    n = int(self.take()[1])
                while self.peek()[1] != "]":
                    self.take()
                self.expect("]")
                sufs.append(("arr", n))
            else:
                params = []
                variadic = False
                if self.peek()[1] != ")":
                    while True:
                        if self.peek()[0] == "ell":
                            self.take()
                            variadic = True
                        else:
                            params.append(self.parse_type())
                        if self.peek()[1] == ",":
                            self.take()
                            continue
                        break
                self.expect(")")
                if len(params) == 1 and isinstance(params[0], Builtin) and params[0].name == "void":
                    params = []
                sufs.append(("fn", (params, variadic)))
            # trailing qualifiers e.g. `int (void) const` (C++)
            while self.peek()[0] == "id" and self.peek()[1] in _QUALS | {"noexcept"}:
                self.take()
        for kind, val in reversed(sufs):
            if kind == "arr":
                base = Array(base, val)
            else:
                base = Func(base, val[0], val[1])
        return base


def _canon_builtin(words: list) -> str:
    ws = list(words)
    if ws == ["bool"]:
        return "_Bool"
    if any(w in ("float", "double", "void", "_Bool", "__int128", "_Float16", "__fp16") for w in ws):
        if "long" in ws and "double" in ws:
            return "long double"
        if "__int128" in ws:
            return "unsigned __int128" if "unsigned" in ws else "__int128"
        for w in ("float", "double", "void", "_Bool", "_Float16", "__fp16"):
            if w in ws:
                return w
    unsigned = "unsigned" in ws
    signed = "signed" in ws
    nlong = ws.count("long")
    if "char" in ws:
        return "unsigned char" if unsigned else ("signed char" if signed else "char")
    if "short" in ws:
        return "unsigned short" if unsigned else "short"
    if nlong >= 2:
        return "unsigned long long" if unsigned else "long long"
    if nlong == 1:
        return "unsigned long" if unsigned else "long"
    return "unsigned int" if unsigned else "int"


_cache: dict = {}


_parser_hook = None


def use_parser(fn):
    """Install a different type-string parser (e.g. one that understands C++ types);
    pass None to restore the C parser. Returns the previous hook."""
    global _parser_hook
    prev, _parser_hook = _parser_hook, fn
    _cache.clear()
    return prev


def parse(s: str) -> CType:
    if _parser_hook is not None:
        return _parser_hook(s)
    t = _cache.get(s)
    if t is None:
        try:
            t = _Parser(s).parse_type()
        except Exception:
            t = Unknown(s)
        _cache[s] = t
    return t


# ----------------------------------------------------------------------------- mapping

# LP64 (macOS / Linux 64-bit). The translation is target specific, like the C it came from.
BUILTIN_MOJO = {
    "char": "Int8",
    "signed char": "Int8",
    "unsigned char": "UInt8",
    "short": "Int16",
    "unsigned short": "UInt16",
    "int": "Int32",
    "unsigned int": "UInt32",
    "long": "Int64",
    "unsigned long": "UInt64",
    "long long": "Int64",
    "unsigned long long": "UInt64",
    "__int128": "Int128",
    "unsigned __int128": "UInt128",
    "float": "Float32",
    "double": "Float64",
    "long double": "Float64",
    "_Float16": "Float16",
    "__fp16": "Float16",
    "_Bool": "Bool",
    "void": "NoneType",
}

INT_RANK = {
    "_Bool": (1, False), "char": (8, True), "signed char": (8, True), "unsigned char": (8, False),
    "short": (16, True), "unsigned short": (16, False), "int": (32, True), "unsigned int": (32, False),
    "long": (64, True), "unsigned long": (64, False), "long long": (64, True),
    "unsigned long long": (64, False), "__int128": (128, True), "unsigned __int128": (128, False),
}

FLOATS = {"float", "double", "long double", "_Float16", "__fp16"}


@dataclass
class TypeEnv:
    """Typedef table + record naming, shared by a whole translation."""

    typedefs: dict = field(default_factory=dict)  # name -> CType (as parsed from the typedef's underlying qualType)
    project_typedefs: set = field(default_factory=set)  # names emitted as Mojo aliases
    record_names: dict = field(default_factory=dict)  # (kind, key) -> mojo name
    opaque_records: set = field(default_factory=set)  # record keys emitted as opaque
    project_enums: set = field(default_factory=set)
    enum_underlying: dict = field(default_factory=dict)  # enum name -> mojo int type
    complete_records: Optional[set] = None  # keys of records with a definition (others are opaque)

    def resolve(self, t: CType, depth=0) -> CType:
        """Canonical type: typedefs expanded (outer level only)."""
        while isinstance(t, Named) and depth < 64:
            u = self.typedefs.get(t.name)
            if u is None:
                return t
            c = t.const
            t = u
            if c and not t.const:
                t = _with_const(t)
            depth += 1
        return t

    def is_integer(self, t: CType) -> bool:
        t = self.resolve(t)
        return (isinstance(t, Builtin) and t.name in INT_RANK) or isinstance(t, Enum)

    def is_signed(self, t: CType) -> bool:
        t = self.resolve(t)
        if isinstance(t, Enum):
            return self.enum_underlying.get(t.name, "Int32").startswith("Int")
        return isinstance(t, Builtin) and INT_RANK.get(t.name, (0, False))[1]

    def is_float(self, t: CType) -> bool:
        t = self.resolve(t)
        return isinstance(t, Builtin) and t.name in FLOATS

    def is_bool(self, t: CType) -> bool:
        t = self.resolve(t)
        return isinstance(t, Builtin) and t.name == "_Bool"

    def is_pointer(self, t: CType) -> bool:
        return isinstance(self.resolve(t), Pointer)

    def is_func_pointer(self, t: CType) -> bool:
        t = self.resolve(t)
        return isinstance(t, Pointer) and isinstance(self.resolve(t.to), Func)

    def is_void(self, t: CType) -> bool:
        t = self.resolve(t)
        return isinstance(t, Builtin) and t.name == "void"

    def is_record(self, t: CType) -> bool:
        return isinstance(self.resolve(t), Record)

    def is_array(self, t: CType) -> bool:
        return isinstance(self.resolve(t), Array)

    def pointee(self, t: CType) -> CType:
        t = self.resolve(t)
        if isinstance(t, Pointer):
            return t.to
        if isinstance(t, Array):
            return t.elem
        raise ValueError(f"not a pointer: {t}")

    def record_name(self, r: Record) -> str:
        return self.record_names.get((r.kind, r.name), _ident(r.name))

    def mojo(self, t: CType, *, alias_ok: bool = True) -> str:
        """Mojo spelling of a C type used as a value (variable, field, param)."""
        if isinstance(t, Named):
            if alias_ok and t.name in self.project_typedefs:
                return _ident(t.name)
            r = self.resolve(t)
            if r is t:
                if t.name in KNOWN_SYSTEM_TYPEDEFS:
                    return KNOWN_SYSTEM_TYPEDEFS[t.name]
                raise Unsupported(f"unknown type name `{t.name}`")
            return self.mojo(r, alias_ok=alias_ok)
        if isinstance(t, Builtin):
            return BUILTIN_MOJO.get(t.name, "Int32")
        if isinstance(t, Pointer):
            to = self.resolve(t.to)
            if isinstance(to, Func):
                return self.fn_type(to)
            return f"CPtr[{self.pointee_mojo(t.to)}]"
        if isinstance(t, Array):
            if t.size is None:
                return f"CPtr[{self.mojo(t.elem)}]"
            return f"Array[{self.mojo(t.elem)}, {t.size}]"
        if isinstance(t, Record):
            key = (t.kind, t.name)
            if t.name in self.opaque_records or (self.complete_records is not None and key not in self.complete_records):
                return "COpaque"
            return self.record_names.get(key, _ident(t.name))
        if isinstance(t, Enum):
            if alias_ok and t.name in self.project_enums:
                return _ident(t.name)
            return self.enum_underlying.get(t.name, "Int32")
        if isinstance(t, Func):
            return self.fn_type(t)
        raise Unsupported(f"type `{getattr(t, 'text', t)}`")

    def pointee_mojo(self, t: CType) -> str:
        r = self.resolve(t)
        if isinstance(r, Builtin) and r.name == "void":
            return "NoneType"
        if isinstance(r, Record) and r.name in self.opaque_records:
            return "COpaque"
        if isinstance(r, Array) and r.size is not None:
            return self.mojo(r)
        return self.mojo(t)

    def fn_type(self, f: Func) -> str:
        if f.variadic:
            raise Unsupported("pointer to variadic function")
        ps = ", ".join(self.mojo(p) for p in f.params)
        rt = self.resolve(f.ret)
        ret = "" if (isinstance(rt, Builtin) and rt.name == "void") else f" -> {self.mojo(f.ret)}"
        return f"CFn[def({ps}) thin{ret}]"

    def fn_sig(self, t: CType) -> str:
        """The bare Mojo thin function type of a function / function-pointer type."""
        r = self.resolve(t)
        if isinstance(r, Pointer):
            r = self.resolve(r.to)
        m = self.fn_type(r)
        return m[len("CFn["):-1]


KNOWN_SYSTEM_TYPEDEFS = {
    "__builtin_va_list": "CVaList",
    "va_list": "CVaList",
    "__va_list_tag": "CVaList",
}


class Unsupported(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _with_const(t: CType) -> CType:
    import copy

    t2 = copy.copy(t)
    t2.const = True
    return t2


MOJO_RESERVED = {
    "def", "fn", "var", "let", "in", "is", "not", "and", "or", "pass", "from", "import", "as",
    "with", "lambda", "None", "True", "False", "ref", "mut", "out", "owned", "inout", "borrowed",
    "comptime", "alias", "struct", "trait", "raise", "raises", "try", "except", "finally", "yield",
    "del", "global", "nonlocal", "async", "await", "match", "case", "self", "Self", "elif", "assert",
    "class", "deinit", "read", "imm", "print", "len", "range", "abs", "min", "max", "str", "int",
    "float", "bool", "type", "object", "list", "dict", "set", "tuple", "Int", "String", "List",
    "Dict", "Bool", "Float32", "Float64", "Int8", "Int16", "Int32", "Int64", "UInt8", "UInt16",
    "UInt32", "UInt64", "SIMD", "Scalar", "DType", "Pointer", "Array", "Optional", "abort", "exit",
    "main", "CPtr", "COpaque", "unsafe", "origin", "where", "then", "comptime", "__init__",
    "round", "pow", "Error", "Span", "Tuple", "UInt", "NoneType", "Copyable", "Movable",
}


def _ident(name: str) -> str:
    name = name.replace("::", "_")
    if name in MOJO_RESERVED:
        return name + "_"
    return name


ident = _ident
