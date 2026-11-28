"""C (clang JSON AST) -> Mojo source.

Honesty contract (same as rust-to-mojo):
  * every lowering either produces code believed to be semantically faithful, or raises
    `Unsupported(reason)`;
  * an unsupported function becomes a stub that keeps its signature (so callers still
    compile), aborts at runtime with a TODO, and carries the original C in comments;
  * lossy-but-safe choices emit code plus a `# TODO(c-to-mojo): ...` note and count the
    item as *partial*.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Optional

from . import ctypes as T
from .ctypes import Unsupported, ident
from .layout import Layout


# Mojo operator precedence (higher binds tighter)
P_TERN, P_OR, P_AND, P_NOT, P_CMP, P_BOR, P_BXOR, P_BAND, P_SHIFT, P_ADD, P_MUL, P_UNARY, P_POW, P_POST, P_ATOM = range(1, 16)

BINOP_PREC = {
    "*": P_MUL, "/": P_MUL, "%": P_MUL, "+": P_ADD, "-": P_ADD, "<<": P_SHIFT, ">>": P_SHIFT,
    "&": P_BAND, "^": P_BXOR, "|": P_BOR,
    "<": P_CMP, ">": P_CMP, "<=": P_CMP, ">=": P_CMP, "==": P_CMP, "!=": P_CMP,
}


@dataclass
class E:
    """A lowered expression."""

    text: str
    prec: int = P_ATOM
    is_bool: bool = False  # Mojo `Bool` standing in for a C int truth value
    lit: bool = False  # untyped numeric literal (adopts the type of its context)
    ctype: Optional[T.CType] = None
    local_arr: bool = False  # (part of) a non-escaping local array held as a Mojo `Array`

    def par(self, min_prec: int) -> str:
        return self.text if self.prec >= min_prec else f"({self.text})"


def _q(node) -> Optional[T.CType]:
    t = node.get("type")
    if not t:
        return None
    return T.parse(t.get("qualType", "int"))


def _qd(node) -> Optional[T.CType]:
    t = node.get("type")
    if not t:
        return None
    return T.parse(t.get("desugaredQualType") or t.get("qualType", "int"))


def _inner(node):
    return node.get("inner") or []


def init_items(n):
    """Elements of an InitListExpr. With an array filler clang lists [filler, elems...]."""
    if "array_filler" in n:
        return n["array_filler"][1:]
    return n.get("inner") or []


def strip_parens(n):
    while n.get("kind") in ("ParenExpr",) or (n.get("kind") == "ImplicitCastExpr" and n.get("castKind") in ("NoOp", "LValueToRValue") and False):
        n = _inner(n)[0]
    return n


def strip_noops(n):
    while True:
        k = n.get("kind")
        if k == "ParenExpr" or (k in ("ImplicitCastExpr",) and n.get("castKind") in ("NoOp",)) or k == "ConstantExpr" and _inner(n):
            n = _inner(n)[0]
            continue
        return n


def strip_casts(n):
    while n.get("kind") in ("ParenExpr", "ImplicitCastExpr", "CStyleCastExpr") and _inner(n):
        n = _inner(n)[0]
    return n


def walk(n):
    yield n
    for c in _inner(n):
        if isinstance(c, dict) and c:
            yield from walk(c)
    for key in ("array_filler",):
        for c in n.get(key) or []:
            if isinstance(c, dict):
                yield from walk(c)


# ----------------------------------------------------------------------------- string literals

def c_string_bytes(lit: str) -> bytes:
    """Decode a clang-printed C string literal (`"a\\n\\x01"`) into bytes (no terminator)."""
    s = lit
    m = re.match(r'^(u8|u|U|L)?"(.*)"$', s, re.S)
    if not m:
        raise Unsupported(f"string literal {lit[:30]}")
    if m.group(1) in ("u", "U", "L"):
        raise Unsupported("wide string literal")
    body = m.group(2)
    out = bytearray()
    i = 0
    esc = {"n": 10, "t": 9, "r": 13, "0": 0, "a": 7, "b": 8, "f": 12, "v": 11, "\\": 92, "'": 39, '"': 34, "?": 63, "e": 27}
    while i < len(body):
        c = body[i]
        if c != "\\":
            out += c.encode("utf-8")
            i += 1
            continue
        i += 1
        c = body[i]
        if c == "x":
            j = i + 1
            while j < len(body) and body[j] in "0123456789abcdefABCDEF":
                j += 1
            out.append(int(body[i + 1:j], 16) & 0xFF)
            i = j
        elif c in "01234567":
            j = i
            while j < len(body) and j < i + 3 and body[j] in "01234567":
                j += 1
            out.append(int(body[i:j], 8) & 0xFF)
            i = j
        else:
            out.append(esc.get(c, ord(c)))
            i += 1
    return bytes(out)


def mojo_string_literal(b: bytes) -> Optional[str]:
    """A Mojo string literal for bytes, or None if they are not plain printable text."""
    try:
        s = b.decode("utf-8")
    except UnicodeDecodeError:
        return None
    out = []
    for ch in s:
        o = ord(ch)
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\t":
            out.append("\\t")
        elif ch == "\r":
            out.append("\\r")
        elif o < 32 or o == 127:
            if o == 0:
                return None
            out.append(f"\\x{o:02x}")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


# ----------------------------------------------------------------------------- program model

@dataclass
class FieldInfo:
    name: str
    mojo_name: str
    ctype: T.CType
    bitfield: Optional[int] = None
    decl_id: str = ""
    flexible: bool = False  # C99 flexible array member `T x[];`


@dataclass
class RecordInfo:
    kind: str
    key: str
    mojo_name: str
    fields: list
    file: str
    line: int
    node: dict
    system: bool
    complete: bool = True
    notes: list = field(default_factory=list)


@dataclass
class FuncInfo:
    name: str
    mojo_name: str
    node: dict
    file: str
    line: int
    module: str
    static: bool
    ctype: T.CType
    system: bool = False
    inline: bool = False
    ref_params: set = field(default_factory=set)  # indexes of `T *p` params lowered to `mut p: T`


@dataclass
class GlobalInfo:
    name: str
    field: str
    node: dict
    ctype: T.CType
    file: str
    module: str
    static: bool
    is_const_scalar: bool = False
    is_const_table: bool = False
    func_static_of: Optional[str] = None


@dataclass
class ItemRecord:
    kind: str
    name: str
    file: str
    line: int
    status: str  # translated | partial | stubbed | skipped
    reasons: list = field(default_factory=list)


class Program:
    """All translation units of a project, merged."""

    def __init__(self, pkg: str, root: str):
        self.pkg = pkg
        self.root = root
        self.env = T.TypeEnv()
        self.records: dict = {}  # (kind, key) -> RecordInfo
        self.record_order: list = []
        self.typedef_nodes: dict = {}  # name -> (node, file, system)
        self.typedef_order: list = []
        self.enums: dict = {}  # enum name -> list[(const, value)]
        self.enum_consts: dict = {}  # const name -> (value, enum name)
        self.enum_order: list = []
        self.funcs: dict = {}  # (module, name) for statics, name otherwise -> FuncInfo
        self.func_decls: dict = {}  # name -> node (declaration only, maybe system)
        self.globals: dict = {}  # var decl key -> GlobalInfo
        self.global_by_id: dict = {}
        self.field_names: dict = {}  # FieldDecl id -> mojo name
        self.items: list = []
        self.used_externs: dict = {}  # name -> FuncType
        self.modules: dict = {}  # module -> list of FuncInfo
        self.layout = Layout(self)
        self.used_system_records: set = set()
        self.used_enum_consts: set = set()
        self.offsetof_text: dict = {}  # (file, line) -> ['type, member', ...] from `clang -E`
        self.offsetof_seen: dict = {}
        self.fn_values: dict = {}  # globals slot -> (mojo fn name, module, thin fn type)

    def is_project_file(self, f: Optional[str]) -> bool:
        if not f:
            return False
        import os

        f = os.path.abspath(f)
        return f.startswith(self.root.rstrip("/") + "/")


def module_name_for(path: str, root: str) -> str:
    import os

    rel = os.path.relpath(os.path.abspath(path), root)
    base = re.sub(r"[^A-Za-z0-9_]", "_", rel)
    base = re.sub(r"_c$", "", base)
    base = re.sub(r"_h$", "_h", base)
    if base[0].isdigit():
        base = "m_" + base
    if base in T.MOJO_RESERVED or base in ("crt", "std", "main"):
        base = base + "_mod"
    return base


# ----------------------------------------------------------------------------- function lowering

class LoopCtx:
    """A construct `break` / `continue` / `goto` can leave.

    kind: 'loop' (a C loop), 'switch' (a C switch) or 'goto' (a region wrapped in
    `while True:` so a forward goto can be a `break`). `uses_loop` says whether it is a
    real Mojo loop. `post` collects lines to emit right after the Mojo loop ends, used by
    jumps that leave several Mojo loops at once (flag + `if flag: break` chains).
    """

    def __init__(self, kind, inc_lines=None, label_id=None, uses_loop=None):
        self.kind = kind
        self.inc_lines = inc_lines or []
        self.label_id = label_id
        self.uses_loop = (kind != "switch") if uses_loop is None else uses_loop
        self.post = []
        self._post_keys = set()

    def add_post(self, lines):
        key = tuple(lines)
        if key not in self._post_keys:
            self._post_keys.add(key)
            self.post += list(lines)


class FuncLowerer:
    def __init__(self, prog: Program, module: str, src):
        self.prog = prog
        self.env = prog.env
        self.module = module
        self.src = src
        self.lines: list = []
        self.ind = 1
        self.names: dict = {}  # decl id -> mojo name
        self.used_names: set = set()
        self.slots: dict = {}  # decl id -> 'slot' | 'array'
        self.var_types: dict = {}  # decl id -> CType
        self.uses_globals = False
        self.notes: list = []
        self.imports: set = set()  # (module, name)
        self.tmp_counter = 0
        self.loops: list = []
        self.hoisted: list = []
        self.mutated: set = set()
        self.predeclared: set = set()
        self.flat = False
        self.flat_predecl: list = []
        self.ref_params: set = set()  # decl ids of this function's params lowered to `mut` references
        self.ref_args: set = set()  # ids of `&x` nodes passed to another function's ref param
        self.addr_taken: set = set()
        self.in_global_init = False

    # -- naming
    def fresh(self, base: str) -> str:
        base = ident(base)
        name = base
        i = 1
        while name in self.used_names or name in self.prog_reserved():
            name = f"{base}_{i}"
            i += 1
        self.used_names.add(name)
        return name

    def prog_reserved(self):
        return _GLOBAL_NAME_CACHE.setdefault(id(self.prog), set())

    def tmp(self, base="t"):
        self.tmp_counter += 1
        return self.fresh(f"_{base}{self.tmp_counter}")

    def emit(self, line: str):
        self.lines.append("    " * self.ind + line)

    def note(self, msg: str):
        if msg not in self.notes:
            self.notes.append(msg)

    # -- analysis
    def analyse(self, body: dict, params: list):
        """Find address-taken and mutated locals/params."""
        local_ids = set(p["id"] for p in params)
        arrays = set()
        for n in walk(body):
            if n.get("kind") == "VarDecl":
                local_ids.add(n["id"])
                if self.env.is_array(_q(n)) and n.get("storageClass") not in ("static", "extern"):
                    arrays.add(n["id"])
        self.subscript_bases = set()  # decay nodes used only as the base of `a[i]`
        for n in walk(body):
            if n.get("kind") == "ArraySubscriptExpr":
                b = _inner(n)[0]
                while b.get("kind") == "ParenExpr":
                    b = _inner(b)[0]
                if b.get("kind") == "ImplicitCastExpr" and b.get("castKind") == "ArrayToPointerDecay":
                    self.subscript_bases.add(id(b))
        self.memcpy_local_args = set()  # ids of `&x` / decay nodes consumed by mem* idioms
        for n in walk(body):
            if n.get("kind") == "CallExpr":
                for pos in self.memcpy_callee(n):
                    a = _inner(n)[1 + pos] if len(_inner(n)) > 1 + pos else None
                    if a is None:
                        continue
                    did, _, node = self.mem_operand(a)
                    if did is not None and did in local_ids:
                        self.memcpy_local_args.add(id(node))
        escaping = self.escaping_arrays(body, arrays)
        for n in walk(body):
            if n.get("kind") == "CompoundLiteralExpr":
                self.slots["__compound_literal__"] = "slot"  # needs a shadow-stack frame
            if n.get("kind") == "CallExpr":
                c = strip_noops(_inner(n)[0])
                if c.get("kind") == "ImplicitCastExpr":
                    d = strip_noops(_inner(c)[0])
                    if d.get("kind") == "DeclRefExpr" and d.get("referencedDecl", {}).get("kind") == "FunctionDecl":
                        fi = self.lookup_func(d["referencedDecl"]["name"])
                        if fi is not None:
                            ft = self.env.resolve(fi.ctype)
                            if isinstance(ft, T.Func) and ft.variadic and len(_inner(n)) - 1 > len(ft.params):
                                self.slots["__va_pack__"] = "slot"
        for a in arrays:
            self.slots[a] = "array" if a in escaping else "local_array"
        for n in walk(body):
            if n.get("kind") == "CallExpr":
                c = strip_noops(_inner(n)[0])
                if c.get("kind") == "ImplicitCastExpr":
                    d = strip_noops(_inner(c)[0])
                    if d.get("kind") == "DeclRefExpr" and d.get("referencedDecl", {}).get("kind") == "FunctionDecl":
                        fi = self.lookup_func(d["referencedDecl"]["name"])
                        for i in (fi.ref_params if fi is not None else ()):
                            if i + 1 < len(_inner(n)):
                                u = strip_casts(_inner(n)[i + 1])
                                if u.get("kind") == "UnaryOperator" and u.get("opcode") == "&":
                                    self.ref_args.add(id(u))
                                    b = self.base_decl(_inner(u)[0], through_index=True)
                                    if b:
                                        self.mutated.add(b)
        for n in walk(body):
            k = n.get("kind")
            if k == "UnaryOperator" and n.get("opcode") == "&":
                if id(n) in self.memcpy_local_args or id(n) in self.ref_args:
                    continue
                base = self.base_decl(_inner(n)[0])
                if base and base in local_ids:
                    self.addr_taken.add(base)
            elif k == "ImplicitCastExpr" and n.get("castKind") == "ArrayToPointerDecay":
                inner = strip_noops(_inner(n)[0])
                if inner.get("kind") == "MemberExpr" and not inner.get("isArrow"):
                    base = self.base_decl(inner)
                    if base and base in local_ids and id(n) not in self.subscript_bases:
                        self.addr_taken.add(base)
            if k in ("BinaryOperator", "CompoundAssignOperator") and (n.get("opcode", "").endswith("=") and n.get("opcode") not in ("==", "!=", "<=", ">=")):
                base = self.base_decl(_inner(n)[0], through_index=True)
                if base:
                    self.mutated.add(base)
            if k == "UnaryOperator" and n.get("opcode") in ("++", "--"):
                base = self.base_decl(_inner(n)[0], through_index=True)
                if base:
                    self.mutated.add(base)
            if k == "VAArgExpr":
                base = self.base_decl(_inner(n)[0])
                if base:
                    self.mutated.add(base)
        for d in self.addr_taken:
            if self.slots.get(d) != "array":
                self.slots[d] = "slot"

    MEM_FUNCS = {"memcpy": (0, 1), "memmove": (0, 1), "memset": (0,), "__builtin_memcpy": (0, 1),
                 "__builtin_memmove": (0, 1), "__builtin_memset": (0,)}

    def memcpy_callee(self, call):
        """Argument positions that may be local-variable operands, for memcpy/memmove/memset."""
        c = strip_noops(_inner(call)[0])
        if c.get("kind") == "ImplicitCastExpr":
            d = strip_noops(_inner(c)[0])
            if d.get("kind") == "DeclRefExpr":
                return self.MEM_FUNCS.get(d.get("referencedDecl", {}).get("name"), ())
        return ()

    def mem_operand(self, arg):
        """Classify a memcpy/memset pointer argument that names a local: returns
        (decl_id, index_node_or_None) for `&x`, `a` (array decay) or `&a[i]`."""
        u = strip_casts(arg)
        if u.get("kind") == "UnaryOperator" and u.get("opcode") == "&":
            d = strip_noops(_inner(u)[0])
            if d.get("kind") == "DeclRefExpr":
                return d.get("referencedDecl", {}).get("id"), None, u
            if d.get("kind") == "ArraySubscriptExpr":
                b = strip_noops(_inner(d)[0])
                if b.get("kind") == "ImplicitCastExpr" and b.get("castKind") == "ArrayToPointerDecay":
                    r = strip_noops(_inner(b)[0])
                    if r.get("kind") == "DeclRefExpr":
                        return r.get("referencedDecl", {}).get("id"), _inner(d)[1], u
        if arg.get("kind") in ("ImplicitCastExpr", "CStyleCastExpr"):
            x = arg
            while x.get("kind") in ("ImplicitCastExpr", "CStyleCastExpr", "ParenExpr") and _inner(x):
                if x.get("castKind") == "ArrayToPointerDecay":
                    r = strip_noops(_inner(x)[0])
                    if r.get("kind") == "DeclRefExpr":
                        return r.get("referencedDecl", {}).get("id"), None, x
                    break
                x = _inner(x)[0]
        return None, None, None

    def memcpy_local(self, arg, local_ids):
        """`&x` (through casts) where x is a local scalar/struct variable (not an array)."""
        u = strip_casts(arg)
        if u.get("kind") == "UnaryOperator" and u.get("opcode") == "&":
            d = strip_noops(_inner(u)[0])
            if d.get("kind") == "DeclRefExpr":
                did = d.get("referencedDecl", {}).get("id")
                if did in local_ids and not self.env.is_array(_q(d)):
                    return did
        return None

    def escaping_arrays(self, body, arrays) -> set:
        """Local arrays whose address escapes: any array-to-pointer decay of the array (or of
        one of its sub-arrays) that is not just the base of a subscript."""
        esc = set()

        def root(n):
            n = strip_noops(n)
            while n.get("kind") == "ArraySubscriptExpr":
                b = strip_noops(_inner(n)[0])
                if b.get("kind") == "ImplicitCastExpr" and b.get("castKind") == "ArrayToPointerDecay":
                    n = strip_noops(_inner(b)[0])
                else:
                    return None
            if n.get("kind") == "DeclRefExpr":
                return n.get("referencedDecl", {}).get("id")
            return None

        def visit(n, parent):
            k = n.get("kind")
            if k == "ImplicitCastExpr" and n.get("castKind") == "ArrayToPointerDecay":
                r = root(_inner(n)[0])
                if r in arrays and id(n) not in self.memcpy_local_args:
                    ok = parent is not None and parent.get("kind") == "ArraySubscriptExpr" and _inner(parent)[0] is n
                    if not ok:
                        esc.add(r)
            if k == "UnaryOperator" and n.get("opcode") == "&":
                r = root(_inner(n)[0])
                if r in arrays and id(n) not in self.memcpy_local_args:
                    esc.add(r)
            if k == "UnaryExprOrTypeTraitExpr":
                return
            for c in _inner(n):
                if isinstance(c, dict) and c:
                    visit(c, n)

        visit(body, None)
        return esc

    def base_decl(self, n, through_index=False) -> Optional[str]:
        n = strip_noops(n)
        while True:
            k = n.get("kind")
            if k == "ParenExpr" or (k == "ImplicitCastExpr" and n.get("castKind") in ("NoOp", "LValueToRValue")):
                n = _inner(n)[0]
            elif k == "MemberExpr" and not n.get("isArrow"):
                n = _inner(n)[0]
            elif k == "ArraySubscriptExpr" and through_index:
                b = strip_noops(_inner(n)[0])
                if b.get("kind") == "ImplicitCastExpr" and b.get("castKind") == "ArrayToPointerDecay":
                    n = _inner(b)[0]
                else:
                    return None
            elif k == "ImplicitCastExpr" and n.get("castKind") == "ArrayToPointerDecay" and through_index:
                n = _inner(n)[0]
            else:
                break
        if n.get("kind") == "DeclRefExpr":
            rd = n.get("referencedDecl", {})
            if rd.get("kind") in ("VarDecl", "ParmVarDecl"):
                return rd.get("id")
        return None

    # -- types
    def mt(self, t: T.CType) -> str:
        return self.env.mojo(t)

    def zero_of(self, t: T.CType) -> str:
        r = self.env.resolve(t)
        if isinstance(r, T.Builtin):
            if r.name == "_Bool":
                return "False"
            if r.name in T.FLOATS:
                return "0.0"
            return "0"
        if isinstance(r, T.Enum):
            return "0"
        if isinstance(r, T.Pointer):
            return f"{self.mt(t)}()"
        if isinstance(r, T.Record):
            return f"{self.mt(t)}()"
        if isinstance(r, T.Array):
            return f"{self.mt(t)}(fill={self.zero_of(r.elem)})"
        raise Unsupported(f"zero value of {t}")

    # -- conversions
    def typed(self, e: E, t: Optional[T.CType] = None) -> E:
        """Give an untyped literal an explicit Mojo type."""
        t = t or e.ctype
        if e.lit and t is not None:
            mt = self.mt(t)
            if mt == "Bool":
                return E("True" if e.text not in ("0", "0.0") else "False", P_ATOM, True, False, t)
            return E(f"{mt}({e.text})", P_POST, False, False, t)
        return e

    def val(self, e: E) -> E:
        """A C int value from a possibly-Bool expression."""
        if e.is_bool:
            t = e.ctype if e.ctype is not None and not self.env.is_bool(e.ctype) else T.Builtin("int")
            if self.env.is_bool(e.ctype or T.Builtin("int")):
                return e
            return E(f"{self.mt(t)}({e.text})", P_POST, False, False, t)
        return e

    def cond(self, e: E) -> str:
        if e.is_bool:
            return e.text
        t = e.ctype
        if t is not None and self.env.is_bool(t):
            return e.text
        if t is not None and self.env.is_pointer(t):
            return e.text
        if e.lit:
            return "True" if e.text not in ("0", "0.0") else "False"
        return f"{e.par(P_CMP + 1)} != 0"

    def cond_e(self, e: E) -> E:
        c = self.cond(e)
        return E(c, P_CMP if (not e.is_bool and c.endswith("!= 0")) else e.prec, True, False, T.Builtin("int"))

    def convert(self, e: E, src: T.CType, dst: T.CType, kind: str) -> E:
        env = self.env
        ms, md = None, None
        try:
            md = self.mt(dst)
        except Unsupported:
            raise
        if kind in ("NoOp", "LValueToRValue"):
            return e
        if kind == "ToVoid":
            return e
        if kind == "NullToPointer":
            return E(f"{md}()", P_POST, ctype=dst)
        if kind in ("IntegralToBoolean", "FloatingToBoolean", "PointerToBoolean", "MemberPointerToBoolean"):
            c = self.cond_e(e)
            return E(c.text, c.prec, True, False, dst)
        if kind in ("IntegralCast", "IntegralToFloating", "FloatingToIntegral", "FloatingCast", "BooleanToSignedIntegral"):
            if e.is_bool and env.is_bool(dst):
                return e
            if e.lit:
                if env.is_float(dst) and "." not in e.text and "e" not in e.text.lower():
                    return E(e.text + ".0", e.prec, False, True, dst)
                if env.is_integer(dst) and not env.is_float(e.ctype or dst):
                    return E(e.text, e.prec, False, True, dst)
                if env.is_bool(dst):
                    return E("True" if e.text not in ("0", "0.0") else "False", P_ATOM, True, False, dst)
            try:
                ms = self.mt(src)
            except Unsupported:
                ms = None
            if ms == md and not e.is_bool:
                return E(e.text, e.prec, False, False, dst)
            if md == "Bool":
                c = self.cond_e(e)
                return E(c.text, c.prec, True, False, dst)
            if kind == "BooleanToSignedIntegral":
                return E(f"-{md}({e.text})", P_UNARY, ctype=dst)
            return E(f"{md}({e.text})", P_POST, ctype=dst)
        if kind == "BitCast":
            if env.is_func_pointer(dst) or env.is_func_pointer(src):
                if self.mt(src) == md:
                    return e
                if env.is_func_pointer(dst) and env.is_func_pointer(src):
                    return E(f"{e.par(P_POST)}.cast[{env.fn_sig(dst)}]()", P_POST, ctype=dst)
                if env.is_func_pointer(src):
                    return E(f"{md}(addr={e.par(P_POST)}.addr)", P_POST, ctype=dst)
                return E(f"{md}(addr={e.par(P_POST)}.addr())", P_POST, ctype=dst)
            if env.is_pointer(dst) and env.is_pointer(src):
                if self.mt(src) == md:
                    return E(e.text, e.prec, ctype=dst)
                return E(f"{e.par(P_POST)}.cast[{env.pointee_mojo(env.pointee(dst))}]()", P_POST, ctype=dst)
            raise Unsupported("non-pointer bitcast")
        if kind == "IntegralToPointer":
            if env.is_func_pointer(dst):
                return E(f"{md}(addr=Int({self.typed(e, src).text}))", P_POST, ctype=dst)
            return E(f"{md}(addr=Int({self.typed(e, src).text}))", P_POST, ctype=dst)
        if kind == "PointerToIntegral":
            if env.is_func_pointer(src):
                return E(f"{md}({e.par(P_POST)}.addr)", P_POST, ctype=dst)
            return E(f"{md}({e.par(P_POST)}.addr())", P_POST, ctype=dst)
        if kind in ("ArrayToPointerDecay", "FunctionToPointerDecay", "BuiltinFnToFnPtr"):
            return e
        if kind == "ToUnion":
            raise Unsupported("cast to union")
        raise Unsupported(f"cast kind {kind}")

    # -- expressions
    def expr(self, n: dict) -> E:
        k = n.get("kind")
        fn = getattr(self, "x_" + k, None)
        if fn is None:
            raise Unsupported(f"expression `{k}`")
        return fn(n)

    def x_ParenExpr(self, n):
        e = self.expr(_inner(n)[0])
        return e

    def x_ConstantExpr(self, n):
        if _inner(n):
            return self.expr(_inner(n)[0])
        return E(n.get("value", "0"), lit=True, ctype=_q(n))

    def x_IntegerLiteral(self, n):
        return E(str(n["value"]), lit=True, ctype=_q(n))

    def x_CharacterLiteral(self, n):
        return E(str(n["value"]), lit=True, ctype=_q(n))

    def x_FloatingLiteral(self, n):
        v = n["value"]
        if "x" in v.lower():
            v = repr(float.fromhex(v.rstrip("fFlL")))
        v = v.rstrip("fFlL")
        if v in ("inf", "+inf"):
            return E(f"{self.mt(_q(n))}.MAX_FINITE * 2", P_MUL, ctype=_q(n))
        if "." not in v and "e" not in v.lower() and "inf" not in v and "nan" not in v:
            v += ".0"
        return E(v, lit=True, ctype=_q(n))

    def x_StringLiteral(self, n):
        b = c_string_bytes(n["value"])
        return self.string_ptr(b)

    def string_ptr(self, b: bytes) -> E:
        s = mojo_string_literal(b)
        t = T.Pointer(T.Builtin("char"))
        if s is not None:
            return E(f"c_str({s})", P_POST, ctype=t)
        data = ", ".join(str(x) for x in (b + b"\0"))
        name = self.tmp("bytes")
        self.hoisted.append(f"comptime {name}: Array[UInt8, {len(b) + 1}] = [{data}]")
        return E(f"c_bytes[{name}]()", P_POST, ctype=t)

    def x_PredefinedExpr(self, n):
        return self.string_ptr(getattr(self, "func_name", "").encode())

    def x_DeclRefExpr(self, n):
        rd = n.get("referencedDecl", {})
        kind = rd.get("kind")
        did = rd.get("id")
        if kind in ("VarDecl", "ParmVarDecl"):
            if did in self.names:
                name = self.names[did]
                if self.slots.get(did) == "slot":
                    return E(f"{name}[]", P_POST, ctype=_q(n))
                return E(name, P_ATOM, ctype=_q(n))
            g = self.prog.global_by_id.get(did) or self.prog.globals.get(("ext", rd.get("name")))
            if g is None:
                g = self.prog.globals.get(("ext", rd.get("name")))
            if g is not None:
                if g.is_const_scalar:
                    self.import_name("_globals", g.field)
                    return E(g.field, P_ATOM, ctype=_q(n))
                self.uses_globals = True
                return E(f"_G[].{g.field}", P_POST, ctype=_q(n))
            # a libc global (stdout, errno storage, ...)
            return self.extern_var(rd.get("name"), _q(n))
        if kind == "EnumConstantDecl":
            name = rd.get("name")
            self.prog.used_enum_consts.add(name)
            self.import_name("_types", ident(name))
            return E(ident(name), P_ATOM, ctype=T.Builtin("int"))
        if kind == "FunctionDecl":
            return E(self.func_ref(rd.get("name")), P_ATOM, ctype=_q(n))
        raise Unsupported(f"reference to {kind}")

    def extern_var(self, name: str, t: T.CType) -> E:
        sym = name
        self.note(f"libc global `{name}` resolved with dlsym at runtime")
        return E(f'extern_global[{self.mt(t)}]("{sym}")[]', P_POST, ctype=t)

    def import_name(self, module: str, name: str):
        if module != self.module:
            self.imports.add((module, name))

    def lookup_func(self, name: str):
        fi = self.prog.funcs.get((self.module, name)) or self.prog.funcs.get(name)
        if fi is None:
            # a static function referenced from generated code in another module (global initialisers)
            cands = [f for k, f in self.prog.funcs.items() if isinstance(k, tuple) and k[1] == name]
            pref = getattr(self, "pref_module", None)
            cands.sort(key=lambda f: f.module != pref)
            fi = cands[0] if cands else None
        return fi

    def fn_value(self, name: str, t) -> E:
        """A C function used as a value. Mojo gives a function different addresses at
        different use sites under -O3, while C code relies on identity (dispatch tables,
        `f == sub`), so every such function gets one canonical `CFn` slot in the globals."""
        mname = self.func_ref(name)
        fi = self.lookup_func(name)
        module = fi.module if fi is not None else "_extern"
        sig = self.env.fn_sig(t)
        slot = f"_fn_{mname}"
        self.prog.fn_values[slot] = (mname, module, sig)
        self.uses_globals = True
        return E(f"_G[].{slot}", P_POST, ctype=t)

    def func_ref(self, name: str) -> str:
        fi = self.lookup_func(name)
        if fi is not None:
            self.import_name(fi.module, fi.mojo_name)
            return fi.mojo_name
        # external (libc / other library)
        decl = self.prog.func_decls.get(name)
        if decl is None:
            raise Unsupported(f"call to undeclared function `{name}`")
        ft = self.env.resolve(T.parse(decl["type"]["qualType"]))
        if isinstance(ft, T.Func) and ft.variadic:
            raise Unsupported(f"address of variadic function `{name}`")
        self.prog.used_externs[name] = decl
        self.import_name("_extern", "c_" + name)
        return "c_" + name

    def x_ImplicitCastExpr(self, n):
        return self.cast(n)

    def x_CStyleCastExpr(self, n):
        return self.cast(n)

    def cast(self, n):
        kind = n.get("castKind")
        sub = _inner(n)[0]
        if kind == "ArrayToPointerDecay":
            return self.decay(sub, _q(n))
        if kind == "FunctionToPointerDecay":
            d = strip_noops(sub)
            if d.get("kind") == "DeclRefExpr" and d.get("referencedDecl", {}).get("kind") == "FunctionDecl":
                return self.fn_value(d["referencedDecl"]["name"], _q(n))
            return self.expr(sub)  # `*fp` etc. is already a CFn value
        if kind == "ToVoid":
            return E(self.void_expr(sub), P_POST, ctype=_q(n))
        if kind == "BitCast" and self.env.is_func_pointer(_q(n)) and self.is_null(sub):
            return E(f"{self.mt(_q(n))}()", P_POST, ctype=_q(n))
        e = self.expr(sub)
        return self.convert(e, _q(sub), _q(n), kind)

    def decay(self, arr: dict, ptr_t: T.CType) -> E:
        """An array lvalue used as a pointer to its first element."""
        a = strip_noops(arr)
        if a.get("kind") == "StringLiteral":
            return self.x_StringLiteral(a)
        if a.get("kind") == "DeclRefExpr":
            did = a.get("referencedDecl", {}).get("id")
            if did in self.names and self.slots.get(did) == "array":
                return E(self.names[did], P_ATOM, ctype=ptr_t)
            if did in self.names and self.slots.get(did) == "local_array":
                return E(f"decay({self.names[did]})", P_POST, ctype=ptr_t)
            g = self.prog.global_by_id.get(did) or self.prog.globals.get(("ext", a.get("referencedDecl", {}).get("name")))
            if g is not None:
                if g.is_const_table:
                    self.import_name("_globals", g.field)
                    return E(f"const_table[{g.field}]()", P_POST, ctype=ptr_t)
                self.uses_globals = True
                return E(f"_G[].{g.field}", P_POST, ctype=ptr_t)
            if did in self.names:
                # array-typed parameter would already be a pointer
                return E(self.names[did], P_ATOM, ctype=ptr_t)
        if a.get("kind") == "MemberExpr" and self.is_fam(a):
            return E(self.expr(a).text, P_POST, ctype=ptr_t)  # accessor already returns a pointer
        if a.get("kind") == "CompoundLiteralExpr":
            r = self.env.resolve(_q(a))
            if not isinstance(r, T.Array) or r.size is None:
                raise Unsupported("compound literal of incomplete array type")
            if self.in_global_init:
                raise Unsupported("array compound literal in a global initialiser")
            el = self.mt(r.elem)
            v = self.init_value(_inner(a)[0], _q(a))
            return E(f"c_fill[{el}, {r.size}](ss_alloc[{el}](_ss, {r.size}), {v.text})", P_POST, ctype=ptr_t)
        e = self.expr(arr)
        el = self.env.pointee_mojo(self.env.pointee(ptr_t))
        if self.env.is_array(_q(arr)) and self.mt(self.env.pointee(_q(arr))) == el:
            return E(f"decay({e.text})", P_POST, ctype=ptr_t)
        return E(f"addr_of({e.text}).cast[{el}]()", P_POST, ctype=ptr_t)

    def array_value_expr(self, n) -> Optional[E]:
        """If `n` is ArrayToPointerDecay of an array that is a Mojo `Array` value (struct field,
        sub-array), return the Array lvalue so it can be indexed directly."""
        n = strip_noops(n)
        if n.get("kind") == "ImplicitCastExpr" and n.get("castKind") == "ArrayToPointerDecay":
            a = strip_noops(_inner(n)[0])
            if a.get("kind") == "MemberExpr" and self.is_fam(a):
                return None
            if a.get("kind") in ("MemberExpr", "ArraySubscriptExpr"):
                e = self.expr(a)
                if a.get("kind") == "MemberExpr" and not a.get("isArrow"):
                    bd = self.base_decl(a)
                    if bd in self.names and self.slots.get(bd) is None:
                        e.local_arr = True  # a field of a local value: index it in place (tracked)
                return e
            if a.get("kind") == "DeclRefExpr":
                did = a.get("referencedDecl", {}).get("id")
                if self.slots.get(did) == "local_array":
                    return E(self.names[did], P_ATOM, ctype=_q(a), local_arr=True)
        return None

    def member_field(self, member):
        """(RecordInfo, FieldInfo) for a MemberExpr, matched by record type and field name
        (decl ids differ between translation units)."""
        base = _inner(member)[0]
        bt = _q(base)
        try:
            rec_t = self.env.pointee(bt) if member.get("isArrow") else bt
        except ValueError:
            return None, None
        rec = self.env.resolve(rec_t)
        info = self.prog.records.get((rec.kind, rec.name)) if isinstance(rec, T.Record) else None
        if info is None:
            return None, None
        name = member.get("name")
        mid = member.get("referencedMemberDecl")
        for f in info.fields:
            if (name and f.name == name) or f.decl_id == mid:
                return info, f
        if not name:
            # anonymous member: the n-th anonymous field
            anon = [f for f in info.fields if f.name.startswith("_anon")]
            if len(anon) == 1:
                return info, anon[0]
        return info, None

    def bitfield_lvalue(self, n):
        """(base expr text, field mojo name) if `n` is a bit-field member lvalue."""
        m = strip_noops(n)
        if m.get("kind") != "MemberExpr":
            return None
        info, f = self.member_field(m)
        if f is None or f.bitfield is None:
            return None
        base = self.expr(_inner(m)[0])
        b = f"{base.par(P_POST)}[]" if m.get("isArrow") else base.text
        return b, f.mojo_name

    def is_fam(self, member) -> bool:
        _, f = self.member_field(member)
        return bool(f and f.flexible)

    def x_ArraySubscriptExpr(self, n):
        base, idx = _inner(n)
        # C allows `i[p]`
        if not self.env.is_pointer(_q(base)) and not self.env.is_array(_q(base)) and self.env.is_pointer(_q(idx)):
            base, idx = idx, base
        av = self.array_value_expr(base)
        ie = self.typed(self.val(self.expr(idx)), _q(idx))
        if av is not None:
            if av.local_arr:
                # a non-escaping local array: a Mojo `Array` value, indexed in place (unchecked like C)
                return E(f"{av.par(P_POST)}.unsafe_get({ie.text})", P_POST, ctype=_q(n), local_arr=True)
            # trailing `x[1]` arrays are routinely over-indexed in C: go through a pointer;
            # longer field arrays use unchecked in-place indexing (decay() of a temporary's
            # array miscompiles at -O3, found by cpp-to-mojo)
            r = self.env.resolve(_q(strip_noops(_inner(strip_noops(base))[0])) or T.Builtin("int"))
            if isinstance(r, T.Array) and r.size is not None and r.size > 1:
                return E(f"{av.par(P_POST)}.unsafe_get({ie.text})", P_POST, ctype=_q(n))
            return E(f"decay({av.text})[{ie.text}]", P_POST, ctype=_q(n))
        be = self.expr(base)
        return E(f"{be.par(P_POST)}[{ie.text}]", P_POST, ctype=_q(n))

    def x_MemberExpr(self, n):
        base = _inner(n)[0]
        be = self.expr(base)
        info, fld = self.member_field(n)
        fname = fld.mojo_name if fld is not None else (self.prog.field_names.get(n.get("referencedMemberDecl")) or ident(n.get("name") or ""))
        if not fname:
            raise Unsupported("anonymous member access")
        bf_rec = info is not None and any(f.bitfield is not None for f in info.fields)
        if fld is not None and fld.bitfield is not None:
            acc = f"{fname}_get()"  # reads; assignments are rewritten to `_set` by bitfield_store
        else:
            fam = bool(fld and fld.flexible)
            acc = f"{fname}()" if (info is not None and (info.kind == "union" or fam or bf_rec)) else fname
        if n.get("isArrow"):
            d = strip_casts(base)
            if d.get("kind") == "DeclRefExpr" and d.get("referencedDecl", {}).get("id") in self.ref_params:
                return E(f"{self.names[d['referencedDecl']['id']]}.{acc}", P_POST, ctype=_q(n))
            return E(f"{be.par(P_POST)}[].{acc}", P_POST, ctype=_q(n))
        return E(f"{be.par(P_POST)}.{acc}", P_POST, ctype=_q(n))

    def x_UnaryExprOrTypeTraitExpr(self, n):
        name = n.get("name")
        if "argType" in n:
            t = T.parse(n["argType"].get("qualType"))
        else:
            t = _q(_inner(n)[0])
        rt = _q(n)
        if name == "sizeof":
            return E(f"{self.mt(rt)}({self.sizeof_text(t)})", P_POST, ctype=rt)
        if name in ("alignof", "_Alignof", "__alignof"):
            return E(f"{self.mt(rt)}(align_of[{self.mt(t)}]())", P_POST, ctype=rt)
        raise Unsupported(f"`{name}`")

    def sizeof_text(self, t: T.CType) -> str:
        r = self.env.resolve(t)
        if isinstance(r, T.Array):
            if r.size is None:
                raise Unsupported("sizeof incomplete array")
            return f"{r.size} * {self.sizeof_text(r.elem)}" if not isinstance(self.env.resolve(r.elem), T.Array) else f"{r.size} * ({self.sizeof_text(r.elem)})"
        if isinstance(r, T.Record) and (r.kind == "union" or self.prog.layout.has_bitfields(r)):
            return str(self.prog.layout.size_align(r)[0])
        if isinstance(r, T.Builtin) and r.name == "void":
            return "1"
        if isinstance(r, T.Func):
            return "1"
        return f"size_of[{self.mt(t)}]()"

    def x_OffsetOfExpr(self, n):
        # clang's JSON carries no components for offsetof; recover `offsetof(type, a.b[2])`
        # from the source text and recompute it with the layout engine
        import re as _re
        rt = _q(n)
        from .clang_ast import range_offsets
        cands = []
        ro = range_offsets(n)
        if ro:
            cands.append((ro[0], ro[1]))
        b = (n.get("range") or {}).get("begin", {})
        sp = b.get("spellingLoc")
        if sp and "offset" in sp and sp.get("file") and self.prog.is_project_file(sp["file"]):
            cands.append((sp["file"], sp["offset"]))
        text, pos = None, None
        for f, off in cands:
            t_ = self.src.text(f) if self.src is not None else ""
            if _re.match(r"(__builtin_)?offsetof\s*\(", t_[off:off + 40]):
                text, pos = t_, off
                break
        if text is None:
            # macro-wrapped offsetof: take it from the preprocessed source, by line and order
            import os as _os
            from .clang_ast import loc_of as _loc_of
            f, line, _ = _loc_of(n, "range")
            key = (_os.path.abspath(f) if f else "", line)
            lst = self.prog.offsetof_text.get(key)
            if not lst:
                raise Unsupported("offsetof (source text unavailable)")
            k = self.prog.offsetof_seen.get((key, id(self)), 0)
            self.prog.offsetof_seen[(key, id(self))] = k + 1
            text, pos = "offsetof(" + lst[min(k, len(lst) - 1)] + ")", 0
        start = text.find("(", pos)
        if start < 0:
            raise Unsupported("offsetof (unparsed)")
        depth, end = 0, -1
        for i in range(start, min(len(text), start + 2000)):
            depth += text[i] == "("
            depth -= text[i] == ")"
            if depth == 0:
                end = i
                break
        if end < 0:
            raise Unsupported("offsetof (unparsed)")
        inner = text[start + 1:end]
        depth, cut = 0, -1
        for i, ch in enumerate(inner):
            depth += ch in "([{"
            depth -= ch in ")]}"
            if ch == "," and depth == 0:
                cut = i
        if cut < 0:
            raise Unsupported("offsetof (unparsed)")
        tname, desig = inner[:cut].strip(), inner[cut + 1:].strip()
        cur = T.parse(tname)
        off = 0
        for part in _re.findall(r"[A-Za-z_]\w*|\[\s*\d+\s*\]", desig):
            r = self.env.resolve(cur)
            if part.startswith("["):
                if not isinstance(r, T.Array):
                    raise Unsupported("offsetof index on non-array")
                off += int(part.strip("[] ")) * self.prog.layout.size_align(r.elem)[0]
                cur = r.elem
                continue
            if not isinstance(r, T.Record) or (r.kind, r.name) not in self.prog.records:
                raise Unsupported(f"offsetof on unknown type `{tname}`")
            info = self.prog.records[(r.kind, r.name)]
            f = next((f for f in info.fields if f.name == part), None)
            if f is None:
                raise Unsupported(f"offsetof member `{part}`")
            off += self.prog.layout.field_offset(r, part)
            cur = f.ctype
        return E(f"{self.mt(rt)}({off})", P_POST, ctype=rt)

    def x_ConditionalOperator(self, n):
        c, a, b = _inner(n)
        ce = self.cond(self.expr(c))
        t = _q(n)
        if self.env.is_void(t):
            ae, be = self.void_expr(a), self.void_expr(b)
            return E(f"{ae} if {ce} else {be}", P_TERN, ctype=t)
        ae = self.typed(self.val(self.expr(a)), t)
        be = self.typed(self.val(self.expr(b)), t)
        return E(f"{ae.par(P_TERN + 1)} if {ce} else {be.par(P_TERN)}", P_TERN, ctype=t)

    def void_expr(self, n) -> str:
        """An expression evaluated for its side effects, as a Mojo expression of type None."""
        s_ = strip_casts(n)
        if s_.get("kind") in ("IntegerLiteral", "FloatingLiteral", "CharacterLiteral") or not self.has_side_effects(s_):
            return "None"
        e = self.expr(s_)
        if s_.get("kind") == "CallExpr" and self.env.is_void(_q(s_)):
            return e.par(P_TERN + 1)
        return f"c_void({e.text})"

    def x_BinaryConditionalOperator(self, n):
        raise Unsupported("GNU `?:` operator")

    def x_UnaryOperator(self, n):
        op = n["opcode"]
        sub = _inner(n)[0]
        t = _q(n)
        if op == "&":
            return self.address_of(sub, t)
        if op == "*":
            d = strip_casts(sub)
            if d.get("kind") == "DeclRefExpr" and d.get("referencedDecl", {}).get("id") in self.ref_params:
                return E(self.names[d["referencedDecl"]["id"]], P_ATOM, ctype=t)
            se = self.expr(sub)
            if self.env.is_func_pointer(_q(sub)):
                return se
            return E(f"{se.par(P_POST)}[]", P_POST, ctype=t)
        if op in ("++", "--"):
            lv = self.expr(sub)
            fn = ("post_" if n.get("isPostfix") else "pre_") + ("inc" if op == "++" else "dec")
            if self.env.is_bool(_q(sub)):
                raise Unsupported("++/-- on _Bool")
            return E(f"{fn}({lv.text})", P_POST, ctype=t)
        se = self.expr(sub)
        if op == "!":
            c = self.cond_e(se)
            return E(f"not {c.par(P_NOT)}", P_NOT, True, False, t)
        if op == "-":
            if se.lit:
                return E(f"-{se.par(P_UNARY)}", P_UNARY, False, True, t)
            return E(f"-{self.val(se).par(P_UNARY)}", P_UNARY, ctype=t)
        if op == "+":
            return self.val(se)
        if op == "~":
            se = self.typed(self.val(se), t)
            return E(f"~{se.par(P_UNARY)}", P_UNARY, ctype=t)
        if op in ("__extension__",):
            return se
        raise Unsupported(f"unary `{op}`")

    def address_of(self, sub, t) -> E:
        s = strip_noops(sub)
        k = s.get("kind")
        if k == "DeclRefExpr":
            rd = s.get("referencedDecl", {})
            did = rd.get("id")
            if rd.get("kind") == "FunctionDecl":
                return self.fn_value(rd.get("name"), t)
            if did in self.names:
                if self.slots.get(did) == "slot":
                    return E(self.names[did], P_ATOM, ctype=t)
                if self.slots.get(did) == "array":
                    return E(f"{self.names[did]}.cast[{self.env.pointee_mojo(self.env.pointee(t))}]()", P_POST, ctype=t)
            g = self.prog.global_by_id.get(did) or self.prog.globals.get(("ext", rd.get("name")))
            if g is not None:
                self.uses_globals = True
                if self.env.is_array(g.ctype):
                    return E(f"_G[].{g.field}.cast[{self.env.pointee_mojo(self.env.pointee(t))}]()", P_POST, ctype=t)
                return E(f"addr_of(_G[].{g.field})", P_POST, ctype=t)
        if k == "UnaryOperator" and s.get("opcode") == "*":
            return self.expr(_inner(s)[0])
        if k == "ArraySubscriptExpr":
            base, idx = _inner(s)
            if self.array_value_expr(base) is None:
                be = self.expr(base)
                ie = self.typed(self.val(self.expr(idx)), _q(idx))
                return E(f"{be.par(P_ADD + 1)} + {ie.par(P_ADD + 1)}", P_ADD, ctype=t)
        if k == "CompoundLiteralExpr":
            if self.in_global_init:
                raise Unsupported("address of compound literal in a global initialiser")
            v = self.x_CompoundLiteralExpr(s)
            mt = self.mt(_q(s))
            return E(f"c_box[{mt}](ss_alloc[{mt}](_ss, 1), {v.text})", P_POST, ctype=t)
        e = self.expr(sub)
        return E(f"addr_of({e.text})", P_POST, ctype=t)

    def x_BinaryOperator(self, n):
        op = n["opcode"]
        a, b = _inner(n)
        t = _q(n)
        env = self.env
        if op == "=":
            lv = self.expr(a)
            rv = self.typed(self.val(self.expr(b)), _q(a))
            return E(f"c_set({lv.text}, {rv.text})", P_POST, ctype=t)
        if op == ",":
            ae = self.expr(a)
            be = self.typed(self.val(self.expr(b)), _q(b))
            return E(f"c_seq({ae.text}, {be.text})", P_POST, ctype=t)
        if op in ("&&", "||"):
            def opnd(x):
                e = self.cond_e(self.expr(x))
                if self.env.is_pointer(_q(x)):
                    return E(f"Bool({e.text})", P_POST, True, False, T.Builtin("int"))
                return e
            ae, be = opnd(a), opnd(b)
            p = P_AND if op == "&&" else P_OR
            word = "and" if op == "&&" else "or"
            return E(f"{ae.par(p)} {word} {be.par(p + 1)}", p, True, False, T.Builtin("int"))
        ta, tb = _q(a), _q(b)
        ae, be = self.val(self.expr(a)), self.val(self.expr(b))
        # pointer arithmetic
        if op in ("+", "-") and (env.is_pointer(ta) or env.is_pointer(tb)):
            if env.is_pointer(ta) and env.is_pointer(tb):
                return E(f"{self.mt(t)}({ae.par(P_ADD)} - {be.par(P_ADD + 1)})", P_POST, ctype=t)
            if env.is_pointer(tb):
                ae, be = be, ae
            be = self.typed(be, tb if env.is_pointer(ta) else ta)
            return E(f"{ae.par(P_ADD)} {op} {be.par(P_ADD + 1)}", P_ADD, ctype=t)
        if op in ("==", "!=", "<", ">", "<=", ">="):
            # comparison against NULL
            if env.is_pointer(ta) and env.is_pointer(tb):
                na, nb = self.is_null(a), self.is_null(b)
                if nb or na:
                    other = ae if nb else be
                    if op == "==":
                        return E(f"not {other.par(P_NOT)}", P_NOT, True, False, T.Builtin("int"))
                    if op == "!=":
                        return E(f"Bool({other.text})", P_POST, True, False, T.Builtin("int"))
            if ae.lit:
                ae = self.typed(ae, ta)
            return E(f"{ae.par(P_CMP + 1)} {op} {be.par(P_CMP + 1)}", P_CMP, True, False, T.Builtin("int"))
        if ae.lit and be.lit:
            ae = self.typed(ae, ta)
        if op in ("/", "%") and env.is_integer(t):
            ae, be = self.typed(ae, ta), self.typed(be, tb)
            if env.is_signed(t):
                fn = "c_div" if op == "/" else "c_rem"
                return E(f"{fn}({ae.text}, {be.text})", P_POST, ctype=t)
            return E(f"{ae.par(P_MUL)} {'//' if op == '/' else '%'} {be.par(P_MUL + 1)}", P_MUL, ctype=t)
        if op == "%" and env.is_float(t):
            raise Unsupported("float %")
        if op in ("<<", ">>"):
            # Mojo needs both operands of the same type; C's result type is the (promoted) left type
            if self.mt(ta) != self.mt(tb):
                be = E(f"{self.mt(ta)}({be.text})", P_POST, ctype=ta) if not be.lit else be
            ae = self.typed(ae, ta)
            return E(f"{ae.par(P_SHIFT)} {op} {be.par(P_SHIFT + 1)}", P_SHIFT, ctype=t)
        if op in BINOP_PREC:
            p = BINOP_PREC[op]
            return E(f"{ae.par(p)} {op} {be.par(p + 1)}", p, ctype=t)
        raise Unsupported(f"binary `{op}`")

    def is_null(self, n) -> bool:
        n = strip_noops(n)
        while n.get("kind") in ("ImplicitCastExpr", "CStyleCastExpr", "ParenExpr"):
            if n.get("castKind") == "NullToPointer":
                return True
            n = _inner(n)[0]
        return n.get("kind") == "IntegerLiteral" and n.get("value") == "0"

    def x_CompoundAssignOperator(self, n):
        a, b = _inner(n)
        lv = self.expr(a)
        if self.has_side_effects(a):
            raise Unsupported("compound assignment with side-effecting target in expression")
        rhs = self.compound_rhs(n, lv)
        return E(f"c_set({lv.text}, {rhs.text})", P_POST, ctype=_q(n))

    def compound_rhs(self, n, lv: E) -> E:
        """The value `lhs op rhs` of a compound assignment, converted back to lhs type."""
        env = self.env
        a, b = _inner(n)
        op = n["opcode"][:-1]
        lt = _q(a)
        ct = T.parse(n.get("computeLHSType", {}).get("qualType", n["type"]["qualType"])) if "computeLHSType" in n else lt
        be = self.val(self.expr(b))
        if env.is_pointer(lt):
            be = self.typed(be, _q(b))
            return E(f"{lv.par(P_ADD)} {op} {be.par(P_ADD + 1)}", P_ADD, ctype=lt)
        same = self.mt(ct) == self.mt(lt)
        left = lv if same else E(f"{self.mt(ct)}({lv.text})", P_POST, ctype=ct)
        if op in ("/", "%") and env.is_integer(ct):
            if env.is_signed(ct):
                r = E(f"{'c_div' if op == '/' else 'c_rem'}({left.text}, {self.typed(be, _q(b)).text})", P_POST, ctype=ct)
            else:
                r = E(f"{left.par(P_MUL)} {'//' if op == '/' else '%'} {be.par(P_MUL + 1)}", P_MUL, ctype=ct)
        elif op in ("<<", ">>"):
            if self.mt(_q(b)) != self.mt(ct) and not be.lit:
                be = E(f"{self.mt(ct)}({be.text})", P_POST, ctype=ct)
            r = E(f"{left.par(P_SHIFT)} {op} {be.par(P_SHIFT + 1)}", P_SHIFT, ctype=ct)
        elif op == "%" and env.is_float(ct):
            raise Unsupported("float %=")
        else:
            p = BINOP_PREC[op]
            r = E(f"{left.par(p)} {op} {be.par(p + 1)}", p, ctype=ct)
        if not same:
            if env.is_bool(lt):
                r = E(f"({r.text}) != 0", P_CMP, True, ctype=lt)
            else:
                r = E(f"{self.mt(lt)}({r.text})", P_POST, ctype=lt)
        return r

    def has_side_effects(self, n) -> bool:
        for m in walk(n):
            k = m.get("kind")
            if k in ("CallExpr", "CompoundAssignOperator"):
                return True
            if k == "UnaryOperator" and m.get("opcode") in ("++", "--"):
                return True
            if k == "BinaryOperator" and m.get("opcode") == "=":
                return True
        return False

    def x_CallExpr(self, n):
        callee, *args = _inner(n)
        c = strip_noops(callee)
        direct = None
        if c.get("kind") == "ImplicitCastExpr" and c.get("castKind") in ("FunctionToPointerDecay", "BuiltinFnToFnPtr"):
            d = strip_noops(_inner(c)[0])
            if d.get("kind") == "DeclRefExpr" and d.get("referencedDecl", {}).get("kind") == "FunctionDecl":
                direct = d.get("referencedDecl", {}).get("name")
        rt = _q(n)
        if direct is not None:
            b = self.builtin_call(direct, args, rt)
            if b is not None:
                return b
            fi = self.lookup_func(direct)
            if fi is None:
                return self.extern_call(direct, args, rt)
            self.import_name(fi.module, fi.mojo_name)
            ftype = self.env.resolve(fi.ctype)
            if isinstance(ftype, T.Func) and ftype.variadic:
                fixed = len(ftype.params)
                argt = [self.val(self.expr(a)).text for a in args[:fixed]]
                argt.append(self.va_pack(args[fixed:]))
                self.import_name(fi.module, fi.mojo_name)
                return E(f"{fi.mojo_name}({', '.join(argt)})", P_POST, ctype=rt)
            argt = []
            params = ftype.params if isinstance(ftype, T.Func) else []
            for i, a in enumerate(args):
                if i in fi.ref_params:
                    u = strip_casts(a)
                    if u.get("kind") == "UnaryOperator" and u.get("opcode") == "&":
                        argt.append(self.expr(_inner(u)[0]).text)  # pass the lvalue itself
                    else:
                        argt.append(f"{self.expr(a).par(P_POST)}[]")
                    continue
                argt.append(self.val(self.expr(a)).text)
            return E(f"{fi.mojo_name}({', '.join(argt)})", P_POST, ctype=rt)
        fe = self.expr(callee)
        argt = [self.val(self.expr(a)).text for a in args]
        return E(f"{fe.par(P_POST)}.get()({', '.join(argt)})", P_POST, ctype=rt)

    def va_pack(self, extra) -> str:
        """Pack variadic arguments into 8-byte slots on the shadow stack."""
        if not extra:
            return "CPtr[Int64]()"
        env = self.env
        vals = []
        for a in extra:
            t = _q(a)
            e = self.typed(self.val(self.expr(a)), t)
            if env.is_func_pointer(t):
                vals.append(f"Int64({e.par(P_POST)}.addr)")
            elif env.is_pointer(t) or env.is_array(t):
                vals.append(f"Int64({e.par(P_POST)}.addr())")
            elif env.is_float(t):
                vals.append(f"va_f64(Float64({e.text}))")
            elif env.is_integer(t) or env.is_bool(t):
                vals.append(f"Int64({e.text})")
            else:
                raise Unsupported("struct passed through `...`")
        self.slots.setdefault("__va_pack__", "slot")  # needs a shadow-stack frame
        n = len(vals)
        return f"c_fill[Int64, {n}](ss_alloc[Int64](_ss, {n}), [{', '.join(vals)}])"

    def ffi_arg(self, a) -> str:
        t = _q(a)
        e = self.typed(self.val(self.expr(a)), t)
        env = self.env
        if env.is_func_pointer(t):
            self.note("function pointer passed to C code: relies on Mojo thin functions using the C calling convention")
            return f"{e.par(P_POST)}.addr"
        if env.is_pointer(t) or env.is_array(t):
            return f"{e.par(P_POST)}.addr()"
        if env.is_record(t):
            raise Unsupported("struct passed by value to an external function")
        if env.is_bool(t):
            return f"UInt8(Int({e.text}))"
        return e.text

    def ffi_ret(self, t: T.CType) -> str:
        env = self.env
        if env.is_void(t):
            return "NoneType"
        if env.is_pointer(t):
            if env.is_func_pointer(t):
                raise Unsupported("external function returning a function pointer")
            return "Int"
        if env.is_record(t):
            raise Unsupported("external function returning a struct")
        return self.mt(t)

    INLINE_LIBC = {"memcpy": "crt_memcpy", "memmove": "crt_memmove", "memset": "crt_memset"}

    def mem_local(self, arg):
        """(mojo var name, byte offset text) if `arg` is a mem* idiom operand naming a local."""
        did, idx, node = self.mem_operand(arg)
        if node is None or id(node) not in getattr(self, "memcpy_local_args", ()):
            return None
        if did not in self.names or self.slots.get(did) not in (None, "local_array"):
            return None
        off = "0"
        if idx is not None:
            el = self.env.pointee(self.var_types[did])
            ie = self.typed(self.val(self.expr(idx)), _q(idx))
            off = f"Int({ie.text}) * {self.sizeof_text(el)}"
        return self.names[did], off

    def mem_idiom(self, name, args, rt):
        n = self.val(self.expr(args[2])).text
        if name == "memset":
            d = self.mem_local(args[0])
            if d is None:
                return None
            c = self.typed(self.val(self.expr(args[1])), _q(args[1])).text
            return E(f"crt_memset_into({d[0]}, {d[1]}, {c}, {n})", P_POST, ctype=rt)
        d, s_ = self.mem_local(args[0]), self.mem_local(args[1])
        if d is None and s_ is None:
            return None
        if d is not None and s_ is not None:
            if d[0] != s_[0]:
                # local -> local: copy out of the source into the destination
                return E(f"crt_memcpy_into_at({d[0]}, {d[1]}, crt_memcpy_from_at(CPtr[NoneType](), {s_[0]}, {s_[1]}, 0), 0)", P_POST, ctype=rt) if False else None
            return E(f"crt_memmove_within({d[0]}, {d[1]}, {s_[1]}, {n})", P_POST, ctype=rt)
        if d is not None:
            src = self.val(self.expr(args[1])).text
            return E(f"crt_memcpy_into_at({d[0]}, {d[1]}, {src}, {n})", P_POST, ctype=rt)
        dst = self.val(self.expr(args[0])).text
        return E(f"crt_memcpy_from_at({dst}, {s_[0]}, {s_[1]}, {n})", P_POST, ctype=rt)

    def extern_call(self, name, args, rt) -> E:
        if name in ("memcpy", "memmove", "memset") and len(args) == 3:
            r = self.mem_idiom(name, args, rt)
            if r is not None:
                return r
        if name in self.INLINE_LIBC:
            argt = [self.val(self.expr(a)).text for a in args]
            return E(f"{self.INLINE_LIBC[name]}({', '.join(argt)})", P_POST, ctype=rt)
        decl = self.prog.func_decls.get(name)
        if decl is None:
            raise Unsupported(f"call to undeclared function `{name}`")
        ft = self.env.resolve(T.parse(decl["type"]["qualType"]))
        if not isinstance(ft, T.Func):
            raise Unsupported(f"callee type of `{name}`")
        if ft.variadic:
            ffi_args = [self.ffi_arg(a) for a in args]
            ret = self.ffi_ret(rt)
            call = f'external_call["{name}", {ret}, num_fixed_args={len(ft.params)}]({", ".join(ffi_args)})'
            if self.env.is_pointer(rt):
                return E(f"{self.mt(rt)}(addr={call})", P_POST, ctype=rt)
            return E(call, P_POST, ctype=rt)
        self.prog.used_externs[name] = decl
        self.import_name("_extern", "c_" + name)
        argt = []
        for i, a in enumerate(args):
            pt = ft.params[i] if i < len(ft.params) else _q(a)
            argt.append(self.typed(self.val(self.expr(a)), pt).text)
        return E(f"c_{name}({', '.join(argt)})", P_POST, ctype=rt)

    def builtin_call(self, name, args, rt) -> Optional[E]:
        if name == "__builtin_expect":
            return self.expr(args[0])
        if name == "__builtin_va_start":
            if not getattr(self, "variadic_slots", None):
                raise Unsupported("va_start outside a translated variadic function")
            ap = self.expr(args[0])
            return E(f"c_set({ap.text}, {self.variadic_slots}.cast[Int8]())", P_POST, ctype=rt)
        if name == "__builtin_va_end":
            return E("None", P_ATOM, ctype=rt)
        if name == "__builtin_va_copy":
            return E(f"c_set({self.expr(args[0]).text}, {self.expr(args[1]).text})", P_POST, ctype=rt)
        if name in ("__builtin_unreachable", "__builtin_trap", "abort"):
            if name != "abort":
                return E('abort("unreachable")', P_POST, ctype=rt)
            return None
        if name in ("__builtin_memcpy", "__builtin_memmove", "__builtin_memset"):
            return self.extern_call(name[len("__builtin_"):], args, rt)
        if name.startswith("__builtin_") and name[len("__builtin_"):] in LIBC_BUILTINS:
            return self.extern_call(name[len("__builtin_"):], args, rt) if self.prog.func_decls.get(name[len("__builtin_"):]) else None
        if name in ("__builtin_huge_val", "__builtin_inf"):
            return E("Float64.MAX_FINITE * 2", P_MUL, ctype=rt)
        if name in ("__builtin_huge_valf", "__builtin_inff"):
            return E("Float32.MAX_FINITE * 2", P_MUL, ctype=rt)
        if name in ("__builtin_nan", "__builtin_nanf"):
            return E(f"{self.mt(rt)}(0.0) / {self.mt(rt)}(0.0)", P_MUL, ctype=rt)
        if name in BIT_BUILTINS:
            fn, w = BIT_BUILTINS[name]
            a = self.typed(self.val(self.expr(args[0])), _q(args[0]))
            self.imports.add(("std.bit", fn))
            return E(f"{self.mt(rt)}({fn}({a.text}))", P_POST, ctype=rt)
        if name.startswith("__builtin_bswap"):
            a = self.typed(self.val(self.expr(args[0])), _q(args[0]))
            self.imports.add(("std.bit", "byte_swap"))
            return E(f"byte_swap({a.text})", P_POST, ctype=rt)
        if name.startswith("__builtin_") and name not in self.prog.func_decls:
            raise Unsupported(f"compiler builtin `{name}`")
        return None

    def x_InitListExpr(self, n, t=None):
        t = t or _q(n)
        r = self.env.resolve(t)
        items = init_items(n)
        if isinstance(r, T.Record):
            info = self.prog.records.get((r.kind, r.name))
            if info is None:
                raise Unsupported(f"init of unknown record {r.name}")
            if info.kind == "union":
                fid = n.get("field", {}).get("id")
                f = next((f for f in info.fields if f.decl_id == fid), info.fields[0] if info.fields else None)
                if f is None or not items:
                    return E(f"{self.mt(t)}()", P_POST, ctype=t)
                v = self.init_value(items[0], f.ctype)
                return E(f"{self.mt(t)}.from_{f.mojo_name}({v.text})", P_POST, ctype=t)
            if any(f.bitfield is not None for f in info.fields):
                vals = []
                for i, f in enumerate(info.fields):
                    vals.append(self.init_value(items[i], f.ctype).text if i < len(items) else self.zero_of(f.ctype))
                return E(f"{self.mt(t)}.from_fields({', '.join(vals)})", P_POST, ctype=t)
            vals = []
            for i, f in enumerate(info.fields):
                if f.bitfield is not None:
                    raise Unsupported("initializer for struct with bit-fields")
                if i < len(items):
                    vals.append(self.init_value(items[i], f.ctype).text)
                else:
                    vals.append(self.zero_of(f.ctype))
            return E(f"{self.mt(t)}({', '.join(vals)})", P_POST, ctype=t)
        if isinstance(r, T.Array):
            if r.size is None:
                raise Unsupported("init of incomplete array")
            if r.size > 4096:
                raise Unsupported("array initializer larger than 4096 elements")
            vals = [self.init_value(it, r.elem).text for it in items]
            z = self.zero_of(r.elem)
            if len(vals) < r.size:
                if not vals:
                    return E(f"{self.mt(t)}(fill={z})", P_POST, ctype=t)
                vals += [z] * (r.size - len(vals))
            return E(f"[{', '.join(vals)}]", P_ATOM, ctype=t)
        if items:
            return self.init_value(items[0], t)
        return E(self.zero_of(t), ctype=t)

    def init_value(self, n, t) -> E:
        k = n.get("kind")
        if k == "InitListExpr" and self.env.is_array(t) and len(init_items(n)) == 1 and strip_noops(init_items(n)[0]).get("kind") == "StringLiteral":
            n = strip_noops(init_items(n)[0])
            k = "StringLiteral"
        if k == "InitListExpr":
            return self.x_InitListExpr(n, t)
        if k == "ImplicitValueInitExpr":
            return E(self.zero_of(t), ctype=t)
        if k == "StringLiteral" and self.env.is_array(t):
            r = self.env.resolve(t)
            b = c_string_bytes(n["value"])
            b = (b + b"\0" * (r.size or 0))[: r.size or len(b) + 1]
            return E(f"[{', '.join(str(x if x < 128 else x - 256) for x in b)}]", P_ATOM, ctype=t)
        e = self.val(self.expr(n))
        if e.lit and self.env.is_bool(t):
            return self.typed(e, t)
        return e

    def x_ImplicitValueInitExpr(self, n):
        return E(self.zero_of(_q(n)), ctype=_q(n))

    def x_CompoundLiteralExpr(self, n):
        return self.init_value(_inner(n)[0], _q(n))

    def x_StmtExpr(self, n):
        raise Unsupported("GNU statement expression")

    def x_VAArgExpr(self, n):
        t = _q(n)
        ap = self.expr(_inner(n)[0])
        env = self.env
        if env.is_pointer(t) and not env.is_func_pointer(t):
            return E(f"va_arg_ptr[{env.pointee_mojo(env.pointee(t))}]({ap.text})", P_POST, ctype=t)
        if env.is_float(t):
            return E(f"{self.mt(t)}(va_arg_f64({ap.text}))", P_POST, ctype=t)
        if env.is_integer(t):
            dt = {"Int8": "int8", "UInt8": "uint8", "Int16": "int16", "UInt16": "uint16", "Int32": "int32",
                  "UInt32": "uint32", "Int64": "int64", "UInt64": "uint64"}.get(env.mojo(env.resolve(t), alias_ok=False))
            if dt:
                return E(f"va_arg_int[DType.{dt}]({ap.text})", P_POST, ctype=t)
        raise Unsupported(f"va_arg of type {t}")

    def x_GenericSelectionExpr(self, n):
        raise Unsupported("_Generic")

    # -- statements
    def block(self, n: dict):
        if n.get("kind") == "CompoundStmt":
            items = _inner(n)
            start = len(self.lines)
            self.stmt_list(items)
            if len(self.lines) == start:
                self.emit("pass")
        else:
            start = len(self.lines)
            self.stmt(n)
            if len(self.lines) == start:
                self.emit("pass")

    def stmt(self, n: dict):
        k = n.get("kind")
        if not n:
            return
        fn = getattr(self, "s_" + k, None)
        if fn is not None:
            return fn(n)
        if k.endswith("Expr") or k.endswith("Operator") or k == "ExprWithCleanups":
            return self.expr_stmt(n)
        raise Unsupported(f"statement `{k}`")

    def s_NullStmt(self, n):
        pass

    def s_CompoundStmt(self, n):
        self.stmt_list(_inner(n))

    # -- forward goto: wrap the statements before a label in a `while True:` region
    def gotos_in(self, nodes):
        out = set()
        for n in nodes:
            for m in walk(n):
                if m.get("kind") == "GotoStmt":
                    out.add(m.get("targetLabelDeclId"))
        return out

    def stmt_list(self, items):
        labels = [(i, s) for i, s in enumerate(items) if s.get("kind") == "LabelStmt"]
        if not labels:
            for s in items:
                self.stmt(s)
            return
        for k, lab in reversed(labels):
            if lab.get("declId") in self.gotos_in(items[:k]):
                break
        else:
            for s in items:
                self.stmt(s)
            return
        region, rest = items[:k], items[k:]
        if lab.get("declId") in self.gotos_in(rest):
            raise Unsupported("backward goto")
        # C declarations in the region stay visible after the label
        for s in region:
            if s.get("kind") == "DeclStmt":
                for d in _inner(s):
                    if d.get("kind") == "VarDecl" and d.get("storageClass") not in ("static", "extern") and d["id"] not in self.slots and d["id"] not in self.predeclared:
                        name = self.fresh(d.get("name") or "v")
                        self.names[d["id"]] = name
                        self.var_types[d["id"]] = _q(d)
                        self.predeclared.add(d["id"])
                        self.emit(f"var {name}: {self.mt(_q(d))} = {self.zero_of(_q(d))}")
        self.emit(f"while True:  # region before label `{lab.get('name')}`")
        ctx = LoopCtx("goto", label_id=lab.get("declId"))
        self.loops.append(ctx)
        self.ind += 1
        self.stmt_list(region)
        self.emit("break")
        self.ind -= 1
        self.loops.pop()
        self.emit_post(ctx)
        self.stmt_list(rest)

    def emit_post(self, ctx):
        for l in ctx.post:
            self.emit(l)

    def jump(self, kind, label_id=None):
        """Lower break / continue / goto, leaving as many Mojo loops as needed."""
        crossing = []
        target = None
        for ctx in reversed(self.loops):
            if kind == "break" and ctx.kind in ("loop", "switch"):
                target = ctx
                break
            if kind == "continue" and ctx.kind == "loop":
                target = ctx
                break
            if kind == "goto" and ctx.kind == "goto" and ctx.label_id == label_id:
                target = ctx
                break
            if ctx.uses_loop:
                crossing.append(ctx)
        if target is None:
            raise Unsupported(f"{kind} with no enclosing target" if kind != "goto" else "goto into a block or backward goto")
        if kind == "break" and not target.uses_loop and not crossing:
            raise Unsupported("internal: break in switch without loop")
        if kind == "goto":
            if not crossing:
                self.emit("break")
                return
            flag = self.flag("goto")
            self.emit(f"{flag} = True")
            self.emit("break")
            for c in crossing:
                c.add_post([f"if {flag}:", "    break"])
            target.add_post([f"{flag} = False"])
            return
        final = ["break"] if kind == "break" else list(target.inc_lines) + ["continue"]
        if not crossing:
            for l in final:
                self.emit(l)
            return
        flag = self.flag(kind)
        self.emit(f"{flag} = True")
        self.emit("break")
        for c in crossing[:-1]:
            c.add_post([f"if {flag}:", "    break"])
        crossing[-1].add_post([f"if {flag}:", f"    {flag} = False"] + ["    " + l for l in final])

    def flag(self, kind):
        name = self.tmp(kind)
        self.hoisted.append(f"var {name} = False")
        return name

    def s_DeclStmt(self, n):
        for d in _inner(n):
            k = d.get("kind")
            if k == "VarDecl":
                self.local_var(d)
            elif k in ("RecordDecl", "TypedefDecl", "EnumDecl"):
                pass  # collected program-wide
            else:
                raise Unsupported(f"local declaration `{k}`")

    def local_var(self, d):
        did = d["id"]
        t = _q(d)
        sc = d.get("storageClass")
        if self.flat and did not in self.predeclared and sc not in ("static", "extern") and self.slots.get(did) not in ("array", "slot"):
            # flat (state machine) mode: every local is declared once at function entry
            name = self.fresh(d.get("name") or "v")
            self.names[did] = name
            self.var_types[did] = t
            self.predeclared.add(did)
            if self.slots.get(did) == "local_array":
                self.flat_predecl.append(f"var {name} = {self.zero_of(t)}")
                init = _inner(d)[0] if (_inner(d) and d.get("init")) else None
                if init is not None:
                    self.emit(f"{name} = {self.init_value(init, t).text}")
                return
            self.flat_predecl.append(f"var {name}: {self.mt(t)} = {self.zero_of(t)}")
        if did in self.predeclared:
            init = _inner(d)[0] if (_inner(d) and d.get("init")) else None
            if init is not None:
                self.emit(f"{self.names[did]} = {self.init_value(init, t).text}")
            return
        if sc == "static":
            g = self.prog.global_by_id.get(did)
            if g is None:
                raise Unsupported("static local without global slot")
            return
        if sc == "extern":
            return
        name = self.fresh(d.get("name") or "v")
        self.names[did] = name
        self.var_types[did] = t
        init = _inner(d)[0] if (_inner(d) and d.get("init")) else None
        r = self.env.resolve(t)
        if self.slots.get(did) == "local_array":
            if not isinstance(r, T.Array) or r.size is None:
                raise Unsupported("variable-length array")
            if init is not None and init.get("kind") in ("InitListExpr", "StringLiteral"):
                v = self.init_value(init, t)
                self.emit(f"var {name}: {self.mt(t)} = {v.text}")
            else:
                self.emit(f"var {name} = {self.zero_of(t)}")
            return
        if self.slots.get(did) == "array":
            if not isinstance(r, T.Array) or r.size is None:
                raise Unsupported("variable-length array")
            el = self.mt(r.elem)
            self.hoisted.append(f"var {name} = ss_alloc[{el}](_ss, {r.size})")
            if init is not None:
                self.array_init(name, r, init)
            return
        if self.slots.get(did) == "slot":
            self.hoisted.append(f"var {name} = ss_alloc[{self.mt(t)}](_ss, 1)")
            if init is not None:
                v = self.init_value(init, t)
                self.emit(f"{name}[] = {v.text}")
            else:
                self.emit(f"mem_zero({name})")
            return
        if init is not None:
            v = self.init_value(init, t)
            self.emit(f"var {name}: {self.mt(t)} = {v.text}")
        else:
            self.emit(f"var {name}: {self.mt(t)} = {self.zero_of(t)}")

    def array_init(self, name: str, r: T.Array, init: dict):
        if init.get("kind") == "InitListExpr" and len(init_items(init)) == 1 and strip_noops(init_items(init)[0]).get("kind") == "StringLiteral" and self.env.is_integer(r.elem):
            init = strip_noops(init_items(init)[0])
        if init.get("kind") == "StringLiteral":
            b = c_string_bytes(init["value"])
            s = self.string_ptr(b)
            n = min(len(b) + 1, r.size)
            self.emit(f"mem_zero({name}, {r.size})")
            el = self.mt(r.elem)
            src = s.text if el == "Int8" else f"{s.text}.cast[{el}]()"
            self.emit(f"mem_copy({name}, {src}, {n})")
            return
        if init.get("kind") != "InitListExpr":
            raise Unsupported("array initialised from non-list")
        items = init_items(init)
        if len(items) < r.size or init.get("array_filler"):
            self.emit(f"mem_zero({name}, {r.size})")
        for i, it in enumerate(items):
            if it.get("kind") == "ImplicitValueInitExpr":
                continue
            v = self.init_value(it, r.elem)
            self.emit(f"{name}[{i}] = {v.text}")

    def expr_stmt(self, n):
        k = n.get("kind")
        n0 = n
        if k == "ExprWithCleanups":
            n = _inner(n)[0]
            k = n.get("kind")
        if k == "ParenExpr":
            return self.expr_stmt(_inner(n)[0])
        if k in ("CStyleCastExpr", "ImplicitCastExpr") and n.get("castKind") == "ToVoid":
            sub = _inner(n)[0]
            if self.has_side_effects(sub):
                return self.expr_stmt(sub)
            e = self.expr(sub)
            self.emit(f"_ = {e.text}")
            return
        if k in ("BinaryOperator", "CompoundAssignOperator", "UnaryOperator") and n.get("opcode") in (
                "=", "+=", "-=", "*=", "/=", "%=", "<<=", ">>=", "&=", "|=", "^=", "++", "--"):
            bf = self.bitfield_lvalue(_inner(n)[0])
            if bf is not None:
                b, fname = bf
                ft = _q(_inner(n)[0])
                cur = E(f"{b}.{fname}_get()", P_POST, ctype=ft)
                if n["opcode"] == "=":
                    v = self.typed(self.val(self.expr(_inner(n)[1])), ft)
                elif n["opcode"] in ("++", "--"):
                    v = E(f"{cur.text} {'+' if n['opcode'] == '++' else '-'} 1", P_ADD, ctype=ft)
                else:
                    v = self.compound_rhs(n, cur)
                if self.env.is_bool(ft) and not v.is_bool:
                    v = E(self.cond(v), P_CMP, True)
                self.emit(f"{b}.{fname}_set({v.text})")
                return
        if k == "BinaryOperator" and n["opcode"] == "=":
            a, b = _inner(n)
            lv = self.expr(a)
            rv = self.typed(self.val(self.expr(b)), _q(a))
            if self.env.is_bool(_q(a)) and not rv.is_bool:
                rv = E(self.cond(rv), P_CMP, True)
            self.emit(f"{lv.text} = {rv.text}")
            return
        if k == "BinaryOperator" and n["opcode"] == ",":
            for s in _inner(n):
                self.expr_stmt(s)
            return
        if k == "CompoundAssignOperator":
            a, b = _inner(n)
            lv = self.expr(a)
            op = n["opcode"][:-1]
            lt = _q(a)
            ct = T.parse(n["computeLHSType"]["qualType"]) if "computeLHSType" in n else lt
            simple = (self.mt(ct) == self.mt(lt) or self.env.is_pointer(lt)) and not (
                op in ("/", "%") and self.env.is_integer(ct) and self.env.is_signed(ct)) and not (
                op in ("<<", ">>") and self.mt(_q(b)) != self.mt(lt)) and not (op == "%" and self.env.is_float(ct))
            if simple:
                be = self.val(self.expr(b))
                if self.env.is_pointer(lt):
                    be = self.typed(be, _q(b))
                if op == "/" and self.env.is_integer(ct):
                    op = "//"
                self.emit(f"{lv.text} {op}= {be.text}")
                return
            if self.has_side_effects(a):
                raise Unsupported("compound assignment with side-effecting target")
            rhs = self.compound_rhs(n, lv)
            self.emit(f"{lv.text} = {rhs.text}")
            return
        if k == "UnaryOperator" and n["opcode"] in ("++", "--"):
            sub = _inner(n)[0]
            lv = self.expr(sub)
            if self.env.is_bool(_q(sub)):
                raise Unsupported("++/-- on _Bool")
            self.emit(f"{lv.text} {'+' if n['opcode'] == '++' else '-'}= 1")
            return
        if k == "ConditionalOperator":
            c, a, b = _inner(n)
            self.emit(f"if {self.cond(self.expr(c))}:")
            self.ind += 1
            self.expr_stmt(a)
            self.ind -= 1
            self.emit("else:")
            self.ind += 1
            self.expr_stmt(b)
            self.ind -= 1
            return
        e = self.expr(n)
        if k == "CallExpr" and self.env.is_void(_q(n)):
            self.emit(e.text)
        else:
            self.emit(f"_ = {e.text}")

    def flat_epilogue(self):
        lines = []
        if self.has_frame():
            lines.append("_ss[].top = _sp")
        if self.env.is_void(self.ret_type):
            lines.append("return")
        else:
            try:
                lines.append(f"return {self.zero_of(self.ret_type)}")
            except Unsupported:
                lines.append(f'return todo_val[{self.mt(self.ret_type)}]("fell off the end")')
        return lines

    def has_frame(self) -> bool:
        return any(k in ("slot", "array") for k in self.slots.values())

    def s_ReturnStmt(self, n):
        inner = _inner(n)
        if inner:
            e = self.expr(inner[0])
            rt = self.ret_type
            e = self.typed(self.val(e), rt)
            if self.env.is_bool(rt) and not e.is_bool:
                e = E(self.cond(e), P_CMP, True)
            if self.has_frame():
                r = self.tmp("ret")
                self.emit(f"var {r}: {self.mt(rt)} = {e.text}")
                self.emit("_ss[].top = _sp")
                self.emit(f"return {r}")
            else:
                self.emit(f"return {e.text}")
        else:
            if self.has_frame():
                self.emit("_ss[].top = _sp")
            self.emit("return")

    def s_IfStmt(self, n):
        inner = [x for x in _inner(n)]
        cond, then = inner[0], inner[1]
        els = inner[2] if n.get("hasElse") and len(inner) > 2 else None
        self.emit(f"if {self.cond(self.expr(cond))}:")
        self.ind += 1
        self.block(then)
        self.ind -= 1
        while els is not None:
            if els.get("kind") == "IfStmt":
                ei = _inner(els)
                self.emit(f"elif {self.cond(self.expr(ei[0]))}:")
                self.ind += 1
                self.block(ei[1])
                self.ind -= 1
                els = ei[2] if els.get("hasElse") and len(ei) > 2 else None
            else:
                self.emit("else:")
                self.ind += 1
                self.block(els)
                self.ind -= 1
                els = None

    def s_WhileStmt(self, n):
        cond, body = _inner(n)[-2], _inner(n)[-1]
        self.emit(f"while {self.cond(self.expr(cond))}:")
        self.loop_body(body, LoopCtx("loop"))

    def loop_body(self, body, ctx: LoopCtx, tail_lines=()):
        self.loops.append(ctx)
        self.ind += 1
        start = len(self.lines)
        self.block(body)
        for t in tail_lines:
            self.emit(t)
        if len(self.lines) == start:
            self.emit("pass")
        self.ind -= 1
        self.loops.pop()
        self.emit_post(ctx)

    def s_DoStmt(self, n):
        body, cond = _inner(n)
        has_cont = self.has_continue(body)
        c0 = strip_noops(cond)
        if c0.get("kind") == "IntegerLiteral" and c0.get("value") == "0" and not has_cont and not self.has_break(body):
            # `do { ... } while (0)` (statement macros): just the body
            self.block(body) if body.get("kind") != "CompoundStmt" else self.stmt_list(_inner(body))
            return
        ce = self.cond(self.expr(cond))
        if not has_cont:
            self.emit("while True:")
            self.loop_body(body, LoopCtx("loop"), tail_lines=[f"if not ({ce}):", "    break"])
        else:
            first = self.tmp("first")
            self.emit(f"var {first} = True")
            self.emit(f"while {first} or ({ce}):")
            ctx = LoopCtx("loop")
            self.loops.append(ctx)
            self.ind += 1
            self.emit(f"{first} = False")
            self.block(body)
            self.ind -= 1
            self.loops.pop()
            self.emit_post(ctx)

    def has_continue(self, body) -> bool:
        def rec(m, depth):
            k = m.get("kind")
            if k == "ContinueStmt" and depth == 0:
                return True
            for c in _inner(m):
                if not isinstance(c, dict) or not c:
                    continue
                d = depth + (1 if c.get("kind") in ("ForStmt", "WhileStmt", "DoStmt") else 0)
                if rec(c, d):
                    return True
            return False

        return rec(body, 0)

    def has_break(self, body) -> bool:
        def rec(m, depth):
            k = m.get("kind")
            if k == "BreakStmt" and depth == 0:
                return True
            for c in _inner(m):
                if not isinstance(c, dict) or not c:
                    continue
                d = depth + (1 if c.get("kind") in ("ForStmt", "WhileStmt", "DoStmt", "SwitchStmt") else 0)
                if rec(c, d):
                    return True
            return False

        return rec(body, 0)

    def s_ForStmt(self, n):
        init, condvar, cond, inc, body = (_inner(n) + [{}] * 5)[:5]
        if self.try_range_for(init, cond, inc, body):
            return
        if init:
            self.stmt(init)
        inc_lines = []
        if inc:
            saved, self.lines = self.lines, []
            saved_ind, self.ind = self.ind, 0
            self.expr_stmt(inc)
            inc_lines, self.lines, self.ind = self.lines, saved, saved_ind
        ce = self.cond(self.expr(cond)) if cond else "True"
        self.emit(f"while {ce}:")
        self.loop_body(body, LoopCtx("loop", inc_lines), tail_lines=inc_lines)

    def try_range_for(self, init, cond, inc, body) -> bool:
        """`for (int i = a; i < b; i++)` -> `for i in range(a, b)` when it is provably the same."""
        if not (init and cond and inc) or init.get("kind") != "DeclStmt" or len(_inner(init)) != 1:
            return False
        d = _inner(init)[0]
        if d.get("kind") != "VarDecl" or not d.get("init") or not self.env.is_integer(_q(d)):
            return False
        did = d["id"]
        if did in self.addr_taken:
            return False
        c = strip_noops(cond)
        if c.get("kind") != "BinaryOperator" or c["opcode"] not in ("<", "<=", "!=", ">", ">="):
            return False
        lhs = strip_noops(_inner(c)[0])
        while lhs.get("kind") == "ImplicitCastExpr" and lhs.get("castKind") in ("LValueToRValue", "IntegralCast"):
            if lhs.get("castKind") == "IntegralCast":
                return False
            lhs = strip_noops(_inner(lhs)[0])
        if lhs.get("kind") != "DeclRefExpr" or lhs.get("referencedDecl", {}).get("id") != did:
            return False
        bound = _inner(c)[1]
        # step
        step = None
        ik = inc.get("kind")
        if ik == "UnaryOperator" and inc["opcode"] in ("++", "--"):
            if self.base_decl(_inner(inc)[0]) == did:
                step = 1 if inc["opcode"] == "++" else -1
        elif ik == "CompoundAssignOperator" and inc["opcode"] in ("+=", "-=") and self.base_decl(_inner(inc)[0]) == did:
            sv = strip_noops(_inner(inc)[1])
            if sv.get("kind") == "IntegerLiteral":
                step = int(sv["value"]) * (1 if inc["opcode"] == "+=" else -1)
        if not step:
            return False
        op = c["opcode"]
        if step > 0 and op not in ("<", "<=", "!=") or step < 0 and op not in (">", ">=", "!="):
            return False
        if op == "!=" and abs(step) != 1:
            return False
        # body must not write i, and the bound must be invariant
        for m in walk(body):
            k = m.get("kind")
            if k in ("BinaryOperator", "CompoundAssignOperator") and m.get("opcode", "").endswith("=") and m.get("opcode") not in ("==", "!=", "<=", ">="):
                if self.base_decl(_inner(m)[0]) == did:
                    return False
            if k == "UnaryOperator" and m.get("opcode") in ("++", "--", "&") and self.base_decl(_inner(m)[0]) == did:
                return False
        if not self.invariant(bound, body):
            return False
        it = _q(d)
        name = self.fresh(d.get("name") or "i")
        self.names[did] = name
        start = self.typed(self.val(self.init_value(_inner(d)[0], it)), it)
        be = self.typed(self.val(self.expr(bound)), _q(bound))
        mt = self.mt(it)
        bt = be.text if self.mt(_q(bound)) == mt else f"{mt}({be.text})"
        if op == "<=" or op == ">=":
            bt = f"{bt} + 1" if step > 0 else f"{bt} - 1"
            if self.env.is_signed(it) or True:
                # avoid overflow when bound is the type maximum: fall back
                if strip_noops(bound).get("kind") != "IntegerLiteral":
                    return self._undo_range(did)
        args = f"{start.text}, {bt}" + (f", {step}" if step != 1 else "")
        hint = self.vectorize_hint(body, did) if getattr(self.prog, "optimize_hints", False) and step == 1 else None
        if hint:
            self.emit(f"# HINT(c-to-mojo/opt:{hint}): element-wise loop over `{name}`; candidate for "
                      f"`vectorize` / CPtr.load+store with a tunable SIMD width (scripts/autotune.py)")
            self.prog.hints.append({"function": getattr(self, "func_name", "?"), "kind": hint,
                                    "loop_var": name, "module": self.module})
        self.emit(f"for {name} in range({args}):")
        self.loop_body(body, LoopCtx("loop"))
        return True

    def vectorize_hint(self, body, ivar):
        """'vectorize' for a loop body that only does `p[i] = f(q[i], r[i], scalars)`;
        'vectorize-reduce' for `acc += f(q[i], ...)` (reassociation changes float results)."""
        stmts = _inner(body) if body.get("kind") == "CompoundStmt" else [body]
        if not stmts:
            return None
        kinds = set()

        def pure_elementwise(e):
            for m in walk(e):
                k = m.get("kind")
                if k in ("CallExpr", "UnaryOperator") and not (k == "UnaryOperator" and m.get("opcode") in ("-", "~", "!")):
                    return False
                if k == "ArraySubscriptExpr":
                    idx = strip_casts(_inner(m)[1])
                    if not (idx.get("kind") == "DeclRefExpr" and idx.get("referencedDecl", {}).get("id") == ivar):
                        return False
                if k in ("BinaryOperator",) and m.get("opcode") in ("=", ","):
                    return False
            return True

        for st in stmts:
            k = st.get("kind")
            if k == "BinaryOperator" and st.get("opcode") == "=":
                lhs, rhs = _inner(st)
                l = strip_noops(lhs)
                if l.get("kind") != "ArraySubscriptExpr" or not pure_elementwise(lhs) or not pure_elementwise(rhs):
                    return None
                kinds.add("vectorize")
            elif k == "CompoundAssignOperator" and st.get("opcode") in ("+=", "*=", "|=", "&=", "^="):
                lhs, rhs = _inner(st)
                l = strip_noops(lhs)
                if l.get("kind") == "ArraySubscriptExpr":
                    if not (pure_elementwise(lhs) and pure_elementwise(rhs)):
                        return None
                    kinds.add("vectorize")
                elif l.get("kind") == "DeclRefExpr" and pure_elementwise(rhs):
                    kinds.add("vectorize-reduce")
                else:
                    return None
            else:
                return None
        return "vectorize-reduce" if "vectorize-reduce" in kinds else "vectorize"

    def _undo_range(self, did):
        self.used_names.discard(self.names.pop(did, None))
        return False

    def invariant(self, e, body) -> bool:
        written = set()
        for m in walk(body):
            k = m.get("kind")
            if k in ("BinaryOperator", "CompoundAssignOperator") and m.get("opcode", "").endswith("=") and m.get("opcode") not in ("==", "!=", "<=", ">="):
                b = self.base_decl(_inner(m)[0])
                written.add(b if b else "*")
            if k == "UnaryOperator" and m.get("opcode") in ("++", "--"):
                b = self.base_decl(_inner(m)[0])
                written.add(b if b else "*")
            if k == "CallExpr":
                written.add("*call")
        for m in walk(e):
            k = m.get("kind")
            if k in ("CallExpr", "UnaryOperator", "BinaryOperator", "CompoundAssignOperator") and k != "BinaryOperator" or (k == "BinaryOperator" and m.get("opcode") in ("=",)):
                if k == "UnaryOperator" and m.get("opcode") not in ("++", "--", "*"):
                    continue
                return False
            if k == "MemberExpr" or k == "ArraySubscriptExpr":
                if written & {"*", "*call"}:
                    return False
            if k == "DeclRefExpr":
                rd = m.get("referencedDecl", {})
                if rd.get("kind") in ("VarDecl", "ParmVarDecl"):
                    did = rd.get("id")
                    if did in written or did in self.addr_taken:
                        return False
                    if did not in self.names and (written & {"*", "*call"}):
                        return False  # a global, possibly written by a call
        return True

    def s_BreakStmt(self, n):
        self.jump("break")

    def s_ContinueStmt(self, n):
        self.jump("continue")

    def s_SwitchStmt(self, n):
        inner = _inner(n)
        cond, body = inner[-2], inner[-1]
        segs = []  # list of (labels, stmts); label None = default
        cur = None

        def add_labelled(s):
            nonlocal cur
            labels = []
            while s.get("kind") in ("CaseStmt", "DefaultStmt"):
                if s["kind"] == "CaseStmt":
                    ci = _inner(s)
                    if s.get("isGNURange") or len(ci) > 2:
                        raise Unsupported("case range")
                    labels.append(ci[0])
                    s = ci[-1] if len(ci) > 1 else {}
                else:
                    labels.append(None)
                    s = _inner(s)[0] if _inner(s) else {}
            cur = (labels, [])
            segs.append(cur)
            if s:
                cur[1].append(s)

        items = _inner(body) if body.get("kind") == "CompoundStmt" else [body]
        for s in items:
            if s.get("kind") in ("CaseStmt", "DefaultStmt"):
                add_labelled(s)
            else:
                if cur is None:
                    continue  # unreachable code before the first label
                cur[1].append(s)

        def terminates(stmts):
            if not stmts:
                return False
            last = stmts[-1]
            while last.get("kind") == "CompoundStmt" and _inner(last):
                last = _inner(last)[-1]
            return last.get("kind") in ("BreakStmt", "ReturnStmt", "ContinueStmt", "GotoStmt")

        fallthrough = any(not terminates(st) for _, st in segs[:-1])
        nested_break = False
        for _, st in segs:
            body_stmts = st[:-1] if (st and st[-1].get("kind") == "BreakStmt") else st
            for s in body_stmts:
                if self.has_break(s) or s.get("kind") == "BreakStmt":
                    nested_break = True
        sw = self.tmp("sw")
        ce = self.typed(self.val(self.expr(cond)), _q(cond))
        self.emit(f"var {sw} = {ce.text}")

        def lab(l):
            v = self.typed(self.val(self.expr(l)), _q(cond))
            return f"{sw} == {v.text}"

        all_labels = [l for ls, _ in segs for l in ls if l is not None]
        if not fallthrough and not nested_break:
            first = True
            default_seg = None
            for labels, st in segs:
                if None in labels:
                    default_seg = st
                    continue
                c = " or ".join(lab(l) for l in labels)
                self.emit(f"{'if' if first else 'elif'} {c}:")
                first = False
                self.switch_seg(st, strip_break=True)
            if default_seg is not None:
                if first:
                    self.emit("if True:")
                else:
                    self.emit("else:")
                self.switch_seg(default_seg, strip_break=True)
            return
        # general form: fallthrough and nested breaks via `while True` + flags
        ft = self.tmp("ft")
        self.emit(f"var {ft} = False")
        self.emit("while True:")
        ctx = LoopCtx("switch", uses_loop=True)
        self.loops.append(ctx)
        self.ind += 1
        for labels, st in segs:
            parts = [lab(l) for l in labels if l is not None]
            if None in labels:
                parts.append("not (" + (" or ".join(lab(l) for l in all_labels) or "False") + ")")
            self.emit(f"if {ft} or {' or '.join(parts)}:")
            self.ind += 1
            self.emit(f"{ft} = True")
            self.stmt_list(st)
            self.ind -= 1
        self.emit("break")
        self.ind -= 1
        self.loops.pop()
        self.emit_post(ctx)

    def switch_seg(self, st, strip_break):
        if strip_break and st and st[-1].get("kind") == "BreakStmt":
            st = st[:-1]
        ctx = LoopCtx("switch", uses_loop=False)
        self.loops.append(ctx)
        self.ind += 1
        start = len(self.lines)
        self.stmt_list(st)
        if len(self.lines) == start:
            self.emit("pass")
        self.ind -= 1
        self.loops.pop()

    def s_LabelStmt(self, n):
        # reached only when the label's region has been set up (or the label is unused)
        for c in _inner(n):
            self.stmt(c)

    def s_GotoStmt(self, n):
        self.jump("goto", n.get("targetLabelDeclId"))

    def s_CaseStmt(self, n):
        raise Unsupported("case label outside switch body")

    def s_DefaultStmt(self, n):
        raise Unsupported("default label outside switch body")

    def s_AttributedStmt(self, n):
        for s in _inner(n):
            if s.get("kind", "").endswith("Attr"):
                continue
            self.stmt(s)

    def s_GCCAsmStmt(self, n):
        raise Unsupported("inline assembly")


_GLOBAL_NAME_CACHE: dict = {}

LIBC_BUILTINS = {"memcpy", "memset", "memmove", "memcmp", "strlen", "strcmp", "strcpy", "strncpy",
                 "strcat", "strchr", "fabs", "fabsf", "sqrt", "sqrtf", "floor", "ceil", "abs", "labs",
                 "malloc", "free", "calloc", "realloc", "printf", "sprintf", "snprintf", "puts", "putchar",
                 "fmin", "fmax", "fminf", "fmaxf", "copysign", "copysignf", "exp", "log", "pow", "sin", "cos"}

BIT_BUILTINS = {
    "__builtin_clz": ("count_leading_zeros", 32), "__builtin_clzl": ("count_leading_zeros", 64),
    "__builtin_clzll": ("count_leading_zeros", 64), "__builtin_ctz": ("count_trailing_zeros", 32),
    "__builtin_ctzl": ("count_trailing_zeros", 64), "__builtin_ctzll": ("count_trailing_zeros", 64),
    "__builtin_popcount": ("pop_count", 32), "__builtin_popcountl": ("pop_count", 64),
    "__builtin_popcountll": ("pop_count", 64),
}
