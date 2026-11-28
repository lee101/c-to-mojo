"""Project driver: parse every translation unit, build the program-wide symbol tables,
emit the Mojo package and the coverage report."""
from __future__ import annotations

import json
import os
import re
import shutil
import traceback
from dataclasses import asdict

from . import ctypes as T
from .clang_ast import SourceCache, dump_ast, loc_of
from .ctypes import Unsupported, ident
from .lower import (E, FieldInfo, FuncInfo, FuncLowerer, GlobalInfo, ItemRecord, Program,
                    RecordInfo, _GLOBAL_NAME_CACHE, _inner, _q, module_name_for, walk)

RUNTIME_DIR = os.path.join(os.path.dirname(__file__), "runtime")

CRT_NAMES = {"CPtr", "COpaque", "CVaList", "addr_of", "null", "c_str", "c_bytes", "stack_slot",
             "heap_zeroed", "mem_zero", "mem_copy", "c_div", "c_rem", "c_fmod", "to_int", "post_inc",
             "post_dec", "pre_inc", "pre_dec", "c_set", "extern_global", "make_argv", "argc", "c_exit",
             "todo", "todo_val", "cg", "decay", "CFn", "c_fill", "c_box", "c_seq", "_st", "crt_memcpy", "crt_memmove", "crt_memset", "crt_memcpy_into", "crt_memcpy_from", "const_table", "crt_memcpy_into_at", "crt_memcpy_from_at", "crt_memmove_within", "crt_memset_into", "va_f64", "va_arg_int", "va_arg_f64", "va_arg_ptr", "c_void", "shadow_stack", "ss_alloc", "_ss", "_sp", "external_call", "size_of", "align_of", "abort", "global_constant",
             "Pointer", "MutUntrackedOrigin"}


class Translator:
    lowerer_class = FuncLowerer  # subclasses (cpp-to-mojo) can swap the function lowerer

    def __init__(self, files, root, pkg, include_dirs=(), defines=(), extra_args=(), lang="c", std=None,
                 optimize_hints=False):
        self.files = [os.path.abspath(f) for f in files]
        self.root = os.path.abspath(root)
        self.pkg = pkg
        self.include_dirs = list(include_dirs)
        self.defines = list(defines)
        self.extra_args = list(extra_args)
        self.lang = lang
        self.std = std
        self.prog = Program(pkg, self.root)
        self.prog.optimize_hints = optimize_hints
        self.prog.hints = []
        self.src = SourceCache()
        self.asts = {}
        self.seen_funcs = set()
        self.addr_taken_globals = set()
        self.module_of_file = {}
        self.record_by_id = {}

    # ------------------------------------------------------------------ collection
    def parse(self):
        for f in self.files:
            ast = dump_ast(f, include_dirs=self.include_dirs + [os.path.dirname(f)], defines=self.defines,
                           extra_args=self.extra_args, lang=self.lang, std=self.std)
            self.asts[f] = ast
            if '"OffsetOfExpr"' in json.dumps(ast)[:0] or any(n.get("kind") == "OffsetOfExpr" for n in walk(ast)):
                from .clang_ast import offsetof_table
                tbl = offsetof_table(f, include_dirs=self.include_dirs + [os.path.dirname(f)], defines=self.defines,
                                     extra_args=self.extra_args, lang=self.lang, std=self.std)
                for k, v in tbl.items():
                    self.prog.offsetof_text.setdefault(k, v)
        for f, ast in self.asts.items():
            self.collect(f, ast)
        self.finish_collection()

    def module_name(self, path):
        """Mojo module name for a source file (override to change the layout)."""
        return module_name_for(path, self.root)

    def module_for(self, path):
        if path not in self.module_of_file:
            self.module_of_file[path] = self.module_name(path)
        return self.module_of_file[path]

    def collect(self, tu_file, ast):
        prog = self.prog
        for n in ast.get("inner", []):
            f, line, _ = loc_of(n)
            if f is None:
                f, line, _ = loc_of(n, "range")
            system = f is None or not prog.is_project_file(os.path.abspath(f))
            f = os.path.abspath(f) if f else "<builtin>"
            k = n.get("kind")
            if k == "TypedefDecl":
                self.collect_typedef(n, f, line, system)
            elif k == "RecordDecl":
                self.collect_record(n, f, line, system)
            elif k == "EnumDecl":
                self.collect_enum(n, f, line, system)
            elif k == "FunctionDecl":
                self.collect_function(n, f, line, system, tu_file)
            elif k == "VarDecl":
                self.collect_var(n, f, line, system, tu_file)
        # records / enums declared inside functions or other records
        for n in walk(ast):
            if n.get("kind") == "RecordDecl" and n.get("completeDefinition"):
                f, line, _ = loc_of(n)
                f = os.path.abspath(f) if f else tu_file
                self.collect_record(n, f, line, not prog.is_project_file(f))
            elif n.get("kind") == "EnumDecl":
                f, line, _ = loc_of(n)
                f = os.path.abspath(f) if f else tu_file
                self.collect_enum(n, f, line, not prog.is_project_file(f))
            elif n.get("kind") == "TypedefDecl" and n.get("name") not in prog.env.typedefs:
                # block-scope typedefs (`typedef struct { char c; T t; } t_a;` inside a function)
                f, line, _ = loc_of(n)
                f = os.path.abspath(f) if f else tu_file
                self.collect_typedef(n, f, line, not prog.is_project_file(f))
            elif n.get("kind") == "UnaryOperator" and n.get("opcode") == "&":
                sub = _inner(n)[0]
                while sub.get("kind") in ("ParenExpr", "MemberExpr", "ArraySubscriptExpr", "ImplicitCastExpr") and _inner(sub):
                    sub = _inner(sub)[0]
                if sub.get("kind") == "DeclRefExpr":
                    self.addr_taken_globals.add(sub.get("referencedDecl", {}).get("id"))

    def record_key(self, n):
        name = n.get("name")
        if name:
            return name
        loc = n.get("loc", {})
        if "expansionLoc" in loc:
            loc = loc["expansionLoc"]
        return T.anon_key_for(loc.get("file"), loc.get("line"), loc.get("col"))

    def collect_typedef(self, n, f, line, system):
        name = n["name"]
        under = T.parse(n["type"]["qualType"])
        prog = self.prog
        # `typedef struct { .. } name;` : clang may print the type as `struct name`; link by decl id
        for m in walk(n):
            for k in ("ownedTagDecl", "decl"):
                d = m.get(k)
                if isinstance(d, dict) and d.get("id") in self.record_by_id:
                    rk = self.record_by_id[d["id"]]
                    if rk[1].startswith("anon") and isinstance(under, T.Record):
                        info = prog.records[rk]
                        prog.records.setdefault((under.kind, under.name), info)
                        prog.env.record_names[(under.kind, under.name)] = ident(name)
                        prog.env.record_names[rk] = ident(name)
                        info.mojo_name = ident(name)
        if name in prog.env.typedefs:
            return
        prog.env.typedefs[name] = under
        if not system:
            # `typedef struct {..} name;` -> the anonymous record takes the typedef's name
            if isinstance(under, (T.Record, T.Enum)) and under.name.startswith("anon"):
                if isinstance(under, T.Record):
                    prog.env.record_names[(under.kind, under.name)] = ident(name)
                else:
                    prog.env.enum_underlying.setdefault(under.name, "Int32")
                return
            if isinstance(under, (T.Record, T.Enum)) and under.name == name:
                return
            prog.env.project_typedefs.add(name)
            prog.typedef_nodes[name] = (n, f, line)
            prog.typedef_order.append(name)

    def collect_record(self, n, f, line, system):
        if not n.get("completeDefinition"):
            return
        prog = self.prog
        kind = n.get("tagUsed", "struct")
        if kind == "class":
            kind = "struct"
        key = self.record_key(n)
        if (kind, key) in prog.records:
            return
        fields = []
        anon_i = 0
        for c in _inner(n):
            if c.get("kind") == "FieldDecl":
                fname = c.get("name")
                if not fname:
                    fname = f"_anon{anon_i}"
                    anon_i += 1
                bw = None
                if c.get("isBitfield"):
                    bw = 0
                    for x in walk(c):
                        if x.get("kind") in ("ConstantExpr", "IntegerLiteral") and "value" in x:
                            bw = int(x["value"])
                            break
                fi = FieldInfo(fname, ident(fname), T.parse(c["type"]["qualType"]), bw, c["id"])
                ft = T.parse(c["type"]["qualType"])
                if isinstance(ft, T.Array) and ft.size is None:
                    fi.flexible = True
                prog.field_names[c["id"]] = fi.mojo_name
                fields.append(fi)
            elif c.get("kind") == "RecordDecl":
                self.collect_record(c, f, line, system)
        mojo_name = prog.env.record_names.get((kind, key)) or ident(key)
        prog.env.record_names.setdefault((kind, key), mojo_name)
        info = RecordInfo(kind, key, mojo_name, fields, f, line, n, system)
        prog.records[(kind, key)] = info
        prog.record_order.append((kind, key))
        self.record_by_id[n["id"]] = (kind, key)

    def collect_enum(self, n, f, line, system):
        prog = self.prog
        key = self.record_key(n)
        if key in prog.enums:
            return
        consts = []
        val = -1
        for c in _inner(n):
            if c.get("kind") != "EnumConstantDecl":
                continue
            v = None
            for x in walk(c):
                if x is c:
                    continue
                if "value" in x and x.get("kind") in ("ConstantExpr", "IntegerLiteral"):
                    v = int(x["value"])
                    break
            if v is None and _inner(c):
                v = self.const_eval(_inner(c)[0], consts)
            val = v if v is not None else val + 1
            consts.append((c["name"], val))
            prog.enum_consts[c["name"]] = (val, key)
        prog.enums[key] = consts
        prog.enum_order.append((key, f, line, system))
        fixed = n.get("fixedUnderlyingType")
        if fixed:
            prog.env.enum_underlying[key] = prog.env.mojo(T.parse(fixed["qualType"]))
        elif any(v < 0 for _, v in consts):
            prog.env.enum_underlying[key] = "Int32"
        elif any(v > 0x7FFFFFFF for _, v in consts):
            prog.env.enum_underlying[key] = "UInt32"
        else:
            prog.env.enum_underlying.setdefault(key, "UInt32" if False else "Int32")
        if not system and n.get("name"):
            prog.env.project_enums.add(key)

    def const_eval(self, n, consts):
        k = n.get("kind")
        if "value" in n and k in ("ConstantExpr", "IntegerLiteral", "CharacterLiteral"):
            return int(n["value"])
        if k in ("ParenExpr", "ImplicitCastExpr", "CStyleCastExpr", "ConstantExpr"):
            return self.const_eval(_inner(n)[0], consts)
        if k == "DeclRefExpr":
            nm = n.get("referencedDecl", {}).get("name")
            d = dict(consts)
            if nm in d:
                return d[nm]
            if nm in self.prog.enum_consts:
                return self.prog.enum_consts[nm][0]
        if k == "UnaryOperator":
            v = self.const_eval(_inner(n)[0], consts)
            if v is None:
                return None
            return {"-": -v, "+": v, "~": ~v, "!": int(not v)}.get(n["opcode"])
        if k == "BinaryOperator":
            a = self.const_eval(_inner(n)[0], consts)
            b = self.const_eval(_inner(n)[1], consts)
            if a is None or b is None:
                return None
            op = n["opcode"]
            try:
                return {"+": a + b, "-": a - b, "*": a * b, "/": int(a / b) if b else None, "%": a % b if b else None,
                        "<<": a << b, ">>": a >> b, "&": a & b, "|": a | b, "^": a ^ b}.get(op)
            except Exception:
                return None
        return None

    def collect_function(self, n, f, line, system, tu_file):
        prog = self.prog
        name = n["name"]
        has_body = any(c.get("kind") == "CompoundStmt" for c in _inner(n))
        if not has_body:
            if name not in prog.func_decls or any(p.get("name") for p in _inner(n) if p.get("kind") == "ParmVarDecl"):
                prog.func_decls.setdefault(name, n)
            return
        if system:
            prog.func_decls.setdefault(name, n)
            return
        key_file = f
        static = n.get("storageClass") == "static"
        sig = (key_file, line, name)
        if sig in self.seen_funcs:
            return
        self.seen_funcs.add(sig)
        module = self.module_for(key_file)
        mojo_name = "c_main" if name == "main" else ident(name)
        fi = FuncInfo(name, mojo_name, n, f, line, module, static, T.parse(n["type"]["qualType"]),
                      inline=bool(n.get("inline")))
        if static:
            prog.funcs[(module, name)] = fi
        else:
            if name in prog.funcs:
                return
            prog.funcs[name] = fi
        prog.modules.setdefault(module, []).append(fi)
        prog.func_decls.setdefault(name, n)
        # static locals become program globals
        for m in walk(n):
            if m.get("kind") == "VarDecl" and m.get("storageClass") == "static":
                fld = self.unique_global_field(f"{name}_{m.get('name')}")
                g = GlobalInfo(m["name"], fld, m, T.parse(m["type"]["qualType"]), f, module, True,
                               func_static_of=name)
                prog.globals[("static", m["id"])] = g
                prog.global_by_id[m["id"]] = g

    def unique_global_field(self, base):
        base = ident(base)
        used = {g.field for g in self.prog.globals.values()}
        name, i = base, 1
        while name in used or name in ("_inited",):
            name = f"{base}_{i}"
            i += 1
        return name

    def collect_var(self, n, f, line, system, tu_file):
        prog = self.prog
        name = n["name"]
        if system:
            return
        sc = n.get("storageClass")
        has_init = bool(n.get("init"))
        if sc == "extern" and not has_init:
            return
        if sc == "static":
            key = ("static", self.module_for(f), name)
        else:
            key = ("ext", name)
        if key in prog.globals:
            g = prog.globals[key]
            prog.global_by_id[n["id"]] = g
            if has_init and not g.node.get("init"):
                g.node = n
            return
        fld = self.unique_global_field(name if sc != "static" else name)
        g = GlobalInfo(name, fld, n, T.parse(n["type"]["qualType"]), f, self.module_for(f), sc == "static")
        prog.globals[key] = g
        prog.global_by_id[n["id"]] = g

    def finish_collection(self):
        prog = self.prog
        # extern declarations across TUs refer to the same global: map their ids
        for f, ast in self.asts.items():
            for n in ast.get("inner", []):
                if n.get("kind") == "VarDecl" and n.get("storageClass") == "extern":
                    g = prog.globals.get(("ext", n["name"]))
                    if g is not None:
                        prog.global_by_id[n["id"]] = g
        # const scalar globals with literal initialisers become comptime constants
        for g in prog.globals.values():
            t = g.ctype
            if t.const and (prog.env.is_integer(t) or prog.env.is_float(t)) and g.node.get("init") and _inner(g.node):
                if g.node["id"] in self.addr_taken_globals:
                    continue
                if all(m.get("kind") not in ("DeclRefExpr", "CallExpr", "StringLiteral") or
                       m.get("referencedDecl", {}).get("kind") == "EnumConstantDecl" for m in walk(_inner(g.node)[0])):
                    g.is_const_scalar = True
        self.find_ref_params()
        # `static const T table[] = {constants}` becomes read-only static data
        for g in prog.globals.values():
            t = prog.env.resolve(g.ctype)
            if isinstance(t, T.Array) and g.node.get("init") and _inner(g.node) and g.node["id"] not in self.addr_taken_globals:
                el = prog.env.resolve(t.elem)
                const_el = getattr(t.elem, "const", False) or getattr(el, "const", False) or g.ctype.const
                if const_el and (prog.env.is_integer(el) or prog.env.is_float(el)) and \
                        _inner(g.node)[0].get("kind") == "InitListExpr" and \
                        all(m.get("kind") not in ("DeclRefExpr", "CallExpr", "StringLiteral", "UnaryOperator") or
                            m.get("referencedDecl", {}).get("kind") == "EnumConstantDecl" or
                            (m.get("kind") == "UnaryOperator" and m.get("opcode") in ("-", "~", "+"))
                            for m in walk(_inner(g.node)[0])):
                    g.is_const_table = True
        # system records used by value / member access are translated, the rest are opaque
        used = set()
        for f, ast in self.asts.items():
            for top in ast.get("inner", []):
              tf, _, _ = loc_of(top)
              if not tf or not prog.is_project_file(os.path.abspath(tf)):
                  continue
              for n in walk(top):
                t = n.get("type", {}).get("qualType")
                if t and n.get("kind") not in ("TypedefDecl",):
                    self.mark_by_value(T.parse(t), used)
                if n.get("kind") == "MemberExpr":
                    bt = _q(_inner(n)[0])
                    if bt is not None:
                        r = prog.env.resolve(prog.env.pointee(bt) if n.get("isArrow") and prog.env.is_pointer(bt) else bt)
                        if isinstance(r, T.Record):
                            used.add((r.kind, r.name))
        changed = True
        while changed:
            changed = False
            for key in list(used):
                info = prog.records.get(key)
                if info:
                    for fld in info.fields:
                        before = len(used)
                        self.mark_by_value(fld.ctype, used)
                        changed |= len(used) != before
        for key, info in prog.records.items():
            if info.system and key not in used:
                prog.env.opaque_records.add(key[1])
        for key, info in prog.records.items():
            if info.system and key in used:
                prog.used_system_records.add(key)
        # incomplete records (only declared) are opaque too
        prog.env.complete_records = set(prog.records.keys())
        reserved = _GLOBAL_NAME_CACHE.setdefault(id(prog), set())
        reserved |= CRT_NAMES
        reserved |= {i.mojo_name for i in prog.records.values()}
        reserved |= {ident(t) for t in prog.typedef_order}
        reserved |= {ident(c) for c in prog.enum_consts}
        reserved |= {"_G", "cg"}

    def find_ref_params(self):
        """Pointer parameters of static functions that are only ever dereferenced become Mojo
        `mut` reference parameters (an out-parameter `T *p` -> `mut p: T`). Callers then pass
        the variable itself, so it needs no memory slot and the compiler tracks the write."""
        prog = self.prog
        env = prog.env
        used_as_value = set()
        for ast in self.asts.values():
            def visit(n, parent):
                if n.get("kind") == "ImplicitCastExpr" and n.get("castKind") == "FunctionToPointerDecay":
                    is_callee = parent is not None and parent.get("kind") == "CallExpr" and _inner(parent)[0] is n
                    if not is_callee:
                        d = _inner(n)[0]
                        while d.get("kind") == "ParenExpr":
                            d = _inner(d)[0]
                        used_as_value.add(d.get("referencedDecl", {}).get("name"))
                if n.get("kind") == "UnaryOperator" and n.get("opcode") == "&":
                    d = _inner(n)[0]
                    if d.get("kind") == "DeclRefExpr" and d.get("referencedDecl", {}).get("kind") == "FunctionDecl":
                        used_as_value.add(d["referencedDecl"].get("name"))
                for c in _inner(n):
                    if isinstance(c, dict) and c:
                        visit(c, n)
            visit(ast, None)
        for key, fi in prog.funcs.items():
            if not fi.static or fi.name in used_as_value:
                continue
            params = [c for c in _inner(fi.node) if c.get("kind") == "ParmVarDecl"]
            body = next((c for c in _inner(fi.node) if c.get("kind") == "CompoundStmt"), None)
            if body is None:
                continue
            refs = set()
            for i, p in enumerate(params):
                pt = T.parse(p["type"]["qualType"])
                if not env.is_pointer(pt) or env.is_func_pointer(pt) or env.is_void(env.pointee(pt)):
                    continue
                pointee = env.resolve(env.pointee(pt))
                if isinstance(pointee, (T.Array, T.Func)):
                    continue
                if self.deref_only(body, p["id"]):
                    refs.add(i)
            refs &= self.ref_safe_call_sites(fi.name, len(params))
            if refs:
                fi.ref_params = refs

    def ref_safe_call_sites(self, fname, nparams) -> set:
        """Param positions where every call site passes `&local` (or `&local.field`) of a
        local variable: such an object is unreachable from anywhere else, so turning the
        parameter into an exclusive Mojo `mut` reference cannot create aliasing."""
        ok = set(range(nparams))
        for ast in self.asts.values():
            for n in walk(ast):
                if n.get("kind") != "CallExpr":
                    continue
                c = _inner(n)[0]
                while c.get("kind") in ("ImplicitCastExpr", "ParenExpr"):
                    c = _inner(c)[0]
                if c.get("kind") != "DeclRefExpr" or c.get("referencedDecl", {}).get("name") != fname:
                    continue
                for i, a in enumerate(_inner(n)[1:]):
                    if i not in ok:
                        continue
                    u = a
                    while u.get("kind") in ("ImplicitCastExpr", "CStyleCastExpr", "ParenExpr") and _inner(u):
                        u = _inner(u)[0]
                    good = False
                    if u.get("kind") == "UnaryOperator" and u.get("opcode") == "&":
                        b = _inner(u)[0]
                        while b.get("kind") in ("MemberExpr",) and not b.get("isArrow"):
                            b = _inner(b)[0]
                        if b.get("kind") == "DeclRefExpr":
                            rd = b.get("referencedDecl", {})
                            good = rd.get("kind") in ("VarDecl", "ParmVarDecl") and rd.get("id") not in self.prog.global_by_id
                    if not good:
                        ok.discard(i)
        return ok

    @staticmethod
    def deref_only(body, pid) -> bool:
        ok = [True, False]  # all uses are derefs; at least one use

        def visit(n, chain):
            if n.get("kind") == "DeclRefExpr" and n.get("referencedDecl", {}).get("id") == pid:
                ok[1] = True
                # climb through rvalue casts / parens
                i = len(chain) - 1
                while i >= 0 and (chain[i].get("kind") == "ParenExpr" or
                                  (chain[i].get("kind") == "ImplicitCastExpr" and chain[i].get("castKind") in ("LValueToRValue", "NoOp"))):
                    i -= 1
                parent = chain[i] if i >= 0 else None
                good = parent is not None and (
                    (parent.get("kind") == "UnaryOperator" and parent.get("opcode") == "*") or
                    (parent.get("kind") == "MemberExpr" and parent.get("isArrow")))
                if good and i - 1 >= 0:
                    gp = chain[i - 1]
                    if gp.get("kind") == "UnaryOperator" and gp.get("opcode") == "&":
                        good = False  # &*p needs the pointer itself
                if not good:
                    ok[0] = False
                return
            for c in _inner(n):
                if isinstance(c, dict) and c:
                    visit(c, chain + [n])

        visit(body, [])
        return ok[0] and ok[1]

    def mark_by_value(self, t, used):
        env = self.prog.env
        t = env.resolve(t)
        if isinstance(t, T.Record):
            used.add((t.kind, t.name))
            info = self.prog.records.get((t.kind, t.name))
        elif isinstance(t, T.Array):
            self.mark_by_value(t.elem, used)

    # ------------------------------------------------------------------ emission
    def emit(self, out_dir):
        prog = self.prog
        pkg_dir = os.path.join(out_dir, self.pkg)
        os.makedirs(pkg_dir, exist_ok=True)
        shutil.copy(os.path.join(RUNTIME_DIR, "crt.mojo"), os.path.join(out_dir, "crt.mojo"))
        module_texts = {}
        for module, funcs in sorted(prog.modules.items()):
            module_texts[module] = self.emit_module(module, funcs)
        globals_text = self.emit_globals()
        types_text = self.emit_types()
        extern_text = self.emit_externs()
        files = {"__init__.mojo": "", "_types.mojo": types_text, "_globals.mojo": globals_text,
                 "_extern.mojo": extern_text}
        for m, txt in module_texts.items():
            files[m + ".mojo"] = txt
        # `from x import *` skips names that start with `_` (common in C): import them explicitly
        defined = set(re.findall(r"^(?:comptime|struct) (_[A-Za-z0-9_]*)", types_text, re.M))
        for name, txt in files.items():
            used = sorted(n for n in defined if re.search(r"\b" + re.escape(n) + r"\b", txt)) if name != "_types.mojo" else []
            line = f"from {self.pkg}._types import {', '.join(used)}" if used else ""
            txt = txt.replace("#__C2MOJO_UNDERSCORE_IMPORTS__\n", line + "\n" if line else "")
            with open(os.path.join(pkg_dir, name), "w") as fh:
                fh.write(txt)
        main = prog.funcs.get("main")
        if main is not None:
            ft = prog.env.resolve(main.ctype)
            if isinstance(ft, T.Func) and len(ft.params) >= 2:
                call = "c_main(argc(), make_argv())"
            else:
                call = "c_main()"
            rt = prog.env.resolve(ft.ret) if isinstance(ft, T.Func) else None
            body = f"    c_exit({call})\n" if rt is not None and not prog.env.is_void(rt) else f"    {call}\n    c_exit(0)\n"
            with open(os.path.join(out_dir, "main.mojo"), "w") as fh:
                fh.write(f"from crt import *\nfrom {self.pkg}.{main.module} import c_main\n\n\ndef main():\n{body}")
        self.write_report(out_dir)
        if self.prog.optimize_hints:
            with open(os.path.join(out_dir, "hints.json"), "w") as fh:
                json.dump(self.prog.hints, fh, indent=1)

    def header(self, extra_imports=(), types=True):
        lines = ["# Generated by c-to-mojo. Edit the C source or the translator, or record a patch.",
                 "from crt import *",
                 "from std.ffi import external_call",
                 "from std.sys import size_of, align_of",
                 "from std.os import abort",
                 "from std.memory import Pointer, stack_allocation"]
        if types:
            lines.append(f"from {self.pkg}._types import *")
            lines.append("#__C2MOJO_UNDERSCORE_IMPORTS__")
        lines += list(extra_imports)
        return lines

    def emit_module(self, module, funcs):
        prog = self.prog
        body = []
        imports = set()
        uses_globals = False
        for fi in funcs:
            text, rec, fl = self.emit_function(fi, module)
            body.append(text)
            prog.items.append(rec)
            if fl is not None:
                imports |= fl.imports
                uses_globals |= fl.uses_globals
        extra = []
        by_mod = {}
        for mod, name in sorted(imports):
            by_mod.setdefault(mod, set()).add(name)
        for mod, names in sorted(by_mod.items()):
            if mod == "_types":
                continue
            if mod.startswith("std."):
                extra.append(f"from {mod} import {', '.join(sorted(names))}")
            else:
                extra.append(f"from {self.pkg}.{mod} import {', '.join(sorted(names))}")
        if uses_globals:
            extra.append(f"from {self.pkg}._globals import cg")
        return "\n".join(self.header(extra)) + "\n\n\n" + "\n\n\n".join(body) + "\n"

    def signature(self, fi: FuncInfo, fl: FuncLowerer, params, mutated, slots):
        env = self.prog.env
        ft = env.resolve(fi.ctype)
        ps = []
        pre = []
        for i, p in enumerate(params):
            pname = p.get("name") or f"_p{i}"
            pt = T.parse(p["type"]["qualType"])
            nm = fl.fresh(pname)
            fl.names[p["id"]] = nm
            fl.var_types[p["id"]] = pt
            mt = env.mojo(pt)
            if env.is_array(pt):
                mt = f"CPtr[{env.mojo(env.pointee(pt))}]"
            if i in getattr(fi, "ref_params", ()):
                fl.ref_params.add(p["id"])
                ps.append(f"mut {nm}: {env.mojo(env.pointee(pt))}")
                continue
            if p["id"] in slots:
                arg = fl.fresh(pname + "_arg")
                ps.append(f"{arg}: {mt}")
                pre.append(f"var {nm} = ss_alloc[{mt}](_ss, 1)")
                pre.append(f"{nm}[] = {arg}")
            elif p["id"] in mutated:
                ps.append(f"var {nm}: {mt}")
            else:
                ps.append(f"{nm}: {mt}")
        if isinstance(ft, T.Func) and ft.variadic:
            fl.variadic_slots = fl.fresh("_va")
            ps.append(f"{fl.variadic_slots}: CPtr[Int64]")
        ret = ""
        if isinstance(ft, T.Func) and not env.is_void(ft.ret):
            ret = f" -> {env.mojo(ft.ret)}"
        return f"def {fi.mojo_name}({', '.join(ps)}){ret}:", pre

    def emit_function(self, fi: FuncInfo, module):
        prog = self.prog
        env = prog.env
        node = fi.node
        params = [c for c in _inner(node) if c.get("kind") == "ParmVarDecl"]
        body = next(c for c in _inner(node) if c.get("kind") == "CompoundStmt")
        fl = self.lowerer_class(prog, module, self.src)
        fl.func_name = fi.name
        ft = env.resolve(fi.ctype)
        fl.ret_type = ft.ret if isinstance(ft, T.Func) else T.Builtin("void")
        rec = ItemRecord("function", fi.name, os.path.relpath(fi.file, self.root), fi.line or 0, "translated")
        try:
            fl.analyse(body, params)
            sig, pre = self.signature(fi, fl, params, fl.mutated, {d for d, k in fl.slots.items() if k == "slot"})
            fl.ind = 1
            fl.block(body)
            if fl.has_frame():
                items = _inner(body)
                if not items or items[-1].get("kind") != "ReturnStmt":
                    fl.emit("_ss[].top = _sp")
            if isinstance(ft, T.Func) and not env.is_void(ft.ret):
                items = _inner(body)
                if not items or items[-1].get("kind") != "ReturnStmt":
                    if fi.name == "main":
                        fl.emit("return 0")
                    else:
                        try:
                            fl.emit(f"return {fl.zero_of(ft.ret)}  # C: falling off the end of a non-void function")
                        except Unsupported:
                            fl.emit(f'return todo_val[{env.mojo(ft.ret)}]("fell off the end of {fi.name}")')
            lines = [sig]
            if any(c.get("kind") == "AlwaysInlineAttr" for c in _inner(node)):
                lines.insert(0, "@always_inline")
            elif any(c.get("kind") == "NoInlineAttr" for c in _inner(node)):
                lines.insert(0, "@no_inline")
            doc = self.doc_comment(fi)
            if doc:
                lines.append(doc)
            for note in fl.notes:
                lines.append(f"    # TODO(c-to-mojo): {note}")
            if fl.uses_globals:
                lines.append("    var _G = cg()")
            if fl.has_frame():
                lines.append("    var _ss = shadow_stack()")
                lines.append("    var _sp = _ss[].top")
            for h in fl.hoisted:
                lines.append("    " + h)
            for p in pre:
                lines.append("    " + p)
            lines += fl.lines
            if fl.notes:
                rec.status = "partial"
                rec.reasons = list(fl.notes)
            return "\n".join(lines), rec, fl
        except Unsupported as u:
            if u.reason in ("backward goto", "goto into a block or backward goto") and not getattr(self, "_in_flat", False):
                self._in_flat = True
                try:
                    return self.emit_function_flat(fi, module, rec)
                except Unsupported as u2:
                    u = u2
                finally:
                    self._in_flat = False
            rec.status = "stubbed"
            rec.reasons = [u.reason]
            return self.stub(fi, u.reason, module), rec, self.stub_lowerer
        except Exception as ex:  # translator bug: never abort the run
            rec.status = "stubbed"
            rec.reasons = [f"internal error: {type(ex).__name__}: {ex}"]
            if os.environ.get("C2MOJO_DEBUG"):
                traceback.print_exc()
            return self.stub(fi, rec.reasons[0], module), rec, self.stub_lowerer

    def emit_function_flat(self, fi, module, rec):
        """Lower a function with unstructured gotos as a state machine (c2mojo/flat.py)."""
        from .flat import FlatLowerer

        prog = self.prog
        env = prog.env
        node = fi.node
        params = [c for c in _inner(node) if c.get("kind") == "ParmVarDecl"]
        body = next(c for c in _inner(node) if c.get("kind") == "CompoundStmt")
        fl = self.lowerer_class(prog, module, self.src)
        fl.func_name = fi.name
        fl.flat = True
        ft = env.resolve(fi.ctype)
        fl.ret_type = ft.ret if isinstance(ft, T.Func) else T.Builtin("void")
        fl.analyse(body, params)
        sig, pre = self.signature(fi, fl, params, fl.mutated, {d for d, k in fl.slots.items() if k == "slot"})
        flat = FlatLowerer(fl)
        body_lines = flat.lower_body(body)
        lines = [sig, "    # NOTE(c-to-mojo): unstructured gotos; lowered as a state machine over basic blocks"]
        if any(c.get("kind") == "AlwaysInlineAttr" for c in _inner(node)):
            lines.insert(0, "@always_inline")
        if fl.uses_globals:
            lines.append("    var _G = cg()")
        if fl.has_frame():
            lines.append("    var _ss = shadow_stack()")
            lines.append("    var _sp = _ss[].top")
        for h in fl.hoisted:
            lines.append("    " + h)
        for p in pre:
            lines.append("    " + p)
        for d in fl.flat_predecl:
            lines.append("    " + d)
        lines += ["    " + l for l in body_lines]
        if not env.is_void(fl.ret_type):
            lines.append(f'    return todo_val[{env.mojo(fl.ret_type)}]("unreachable")')
        rec.status = "partial" if fl.notes else "translated"
        rec.reasons = list(fl.notes) + ["lowered as a state machine (unstructured goto)"]
        rec.status = "partial"
        return "\n".join(lines), rec, fl

    def doc_comment(self, fi):
        return None

    def stub(self, fi: FuncInfo, reason: str, module):
        env = self.prog.env
        src = self.src.snippet(fi.node, fi.file)
        lines = [f"# TODO(c-to-mojo): stubbed `{fi.name}`: {reason}", "# --- original C ---"]
        lines += ["# " + l for l in src.splitlines()]
        fl = self.lowerer_class(self.prog, module, self.src)
        self.stub_lowerer = fl
        try:
            params = [c for c in _inner(fi.node) if c.get("kind") == "ParmVarDecl"]
            sig, _ = self.signature(fi, fl, params, set(), set())
            ft = env.resolve(fi.ctype)
            msg = f"{fi.name}: {reason}".replace("\\", "/").replace('"', "'")
            lines.append(sig)
            if isinstance(ft, T.Func) and not env.is_void(ft.ret):
                lines.append(f'    return todo_val[{env.mojo(ft.ret)}]("{msg}")')
            else:
                lines.append(f'    todo("{msg}")')
        except Unsupported as u:
            lines.append(f"# (signature not translatable: {u.reason})")
            self.stub_lowerer = None
        return "\n".join(lines)

    def emit_types(self):
        prog = self.prog
        env = prog.env
        out = self.header(types=False)
        out += ["", ""]
        self._emitted_consts = set()
        for key, f, line, system in prog.enum_order:
            consts = prog.enums[key]
            if system:
                for c, v in consts:
                    if c in prog.used_enum_consts and c not in self._emitted_consts:
                        self._emitted_consts.add(c)
                        out.append(f"comptime {ident(c)}: Int32 = {v}  # from a system header")
                continue
            ut = env.enum_underlying.get(key, "Int32")
            out.append(f"# enum {key}  ({os.path.relpath(f, self.root)}:{line})")
            if key in env.project_enums:
                out.append(f"comptime {ident(key)} = {ut}")
            for c, v in consts:
                if c in self._emitted_consts:
                    continue
                self._emitted_consts.add(c)
                out.append(f"comptime {ident(c)}: Int32 = {v}")
            out.append("")
        for name in prog.typedef_order:
            n, f, line = prog.typedef_nodes[name]
            under = env.typedefs[name]
            try:
                out.append(f"comptime {ident(name)} = {env.mojo(under)}")
                prog.items.append(ItemRecord("typedef", name, os.path.relpath(f, self.root), line or 0, "translated"))
            except Unsupported as u:
                out.append(f"# TODO(c-to-mojo): typedef {name}: {u.reason}")
                prog.items.append(ItemRecord("typedef", name, os.path.relpath(f, self.root), line or 0, "stubbed", [u.reason]))
        out.append("")
        for key in prog.record_order:
            info = prog.records[key]
            if info.system and key not in prog.used_system_records:
                continue
            if key[1] in env.opaque_records:
                continue
            text, rec = self.emit_record(info)
            out.append(text)
            out.append("")
            if not info.system:
                prog.items.append(rec)
        return "\n".join(out) + "\n"

    def emit_record(self, info: RecordInfo):
        env = self.prog.env
        name = info.mojo_name
        rec = ItemRecord(info.kind, info.key, os.path.relpath(info.file, self.root), info.line or 0, "translated")
        lines = []
        try:
            if info.kind == "union":
                size, align = self.prog.layout.size_align(T.Record("union", info.key))
                st = {1: "UInt8", 2: "UInt16", 4: "UInt32", 8: "UInt64", 16: "UInt128"}.get(align, "UInt64")
                cnt = max(1, size // max(1, align))
                lines.append(f"struct {name}(ImplicitlyCopyable, Movable):")
                lines.append(f'    """C union ({size} bytes); members are views of the same storage."""')
                lines.append(f"    var _storage: Array[{st}, {cnt}]")
                lines.append("")
                lines.append("    def __init__(out self):")
                lines.append(f"        self._storage = Array[{st}, {cnt}](fill=0)")
                lines.append("")
                lines.append("    def __init__(out self, *, copy: Self):")
                lines.append("        self._storage = copy._storage.copy()")
                for f in info.fields:
                    mt = env.mojo(f.ctype)
                    lines.append("")
                    lines.append("    @always_inline")
                    lines.append(f"    def {f.mojo_name}(ref self) -> ref[self._storage] {mt}:")
                    lines.append(f"        return Pointer(to=self._storage).unsafe_bitcast[{mt}]()[]")
                    lines.append("")
                    lines.append("    @staticmethod")
                    lines.append(f"    def from_{f.mojo_name}(v: {mt}) -> Self:")
                    lines.append("        var u = Self()")
                    lines.append(f"        u.{f.mojo_name}() = v")
                    lines.append("        return u^")
                return "\n".join(lines), rec
            if any(f.bitfield is not None for f in info.fields):
                return self.emit_bitfield_record(info, rec), rec
            lines.append(f"struct {name}(ImplicitlyCopyable, Movable):")
            if not info.fields:
                lines.append("    var _empty: UInt8")
                lines.append("")
                lines.append("    def __init__(out self):")
                lines.append("        self._empty = 0")
                return "\n".join(lines), rec
            fl = self.lowerer_class(self.prog, "_types", self.src)
            fam = [f for f in info.fields if f.flexible]
            info_fields = info.fields
            info = RecordInfo(info.kind, info.key, info.mojo_name, [f for f in info.fields if not f.flexible],
                              info.file, info.line, info.node, info.system)
            for f in info.fields:
                lines.append(f"    var {f.mojo_name}: {env.mojo(f.ctype)}")
            lines.append("")
            lines.append("    def __init__(out self):")
            for f in info.fields:
                lines.append(f"        self.{f.mojo_name} = {fl.zero_of(f.ctype)}")
            lines.append("")
            args = ", ".join(f"{f.mojo_name}: {env.mojo(f.ctype)}" for f in info.fields)
            lines.append(f"    def __init__(out self, {args}):")
            for f in info.fields:
                cp = ".copy()" if env.is_array(f.ctype) else ""
                lines.append(f"        self.{f.mojo_name} = {f.mojo_name}{cp}")
            lines.append("")
            lines.append("    def __init__(out self, *, copy: Self):")
            for f in info.fields:
                cp = ".copy()" if env.is_array(f.ctype) else ""
                lines.append(f"        self.{f.mojo_name} = copy.{f.mojo_name}{cp}")
            for f in fam:
                el = env.mojo(env.resolve(f.ctype).elem)
                off = self.prog.layout.field_offset(T.Record(info.kind, info.key), f.name)
                lines.append("")
                lines.append("    @always_inline")
                lines.append(f"    def {f.mojo_name}(ref self) -> CPtr[{el}]:")
                lines.append(f'        """Flexible array member: storage starts at byte offset {off}."""')
                lines.append(f"        return (CPtr[Self](Pointer(to=self)).cast[UInt8]() + {off}).cast[{el}]()")
            return "\n".join(lines), rec
        except Unsupported as u:
            rec.status = "stubbed"
            rec.reasons = [u.reason]
            return f"# TODO(c-to-mojo): {info.kind} {info.key}: {u.reason}\nstruct {name}(ImplicitlyCopyable, Movable):\n    var _opaque: UInt8\n    def __init__(out self):\n        self._opaque = 0", rec

    def emit_bitfield_record(self, info, rec):
        """A struct with bit-fields: raw storage with C's layout; ordinary members are `ref`
        accessors at their offsets, bit-fields are `<name>_get()` / `<name>_set(v)`."""
        env = self.prog.env
        r = T.Record(info.kind, info.key)
        size, align = self.prog.layout.size_align(r)
        st = {1: "UInt8", 2: "UInt16", 4: "UInt32", 8: "UInt64"}.get(align, "UInt64")
        cnt = max(1, size // max(1, align))
        name = info.mojo_name
        L = [f"struct {name}(ImplicitlyCopyable, Movable):",
             f'    """C struct with bit-fields ({size} bytes, C layout)."""',
             f"    var _storage: Array[{st}, {cnt}]", "",
             "    def __init__(out self):", f"        self._storage = Array[{st}, {cnt}](fill=0)", "",
             "    def __init__(out self, *, copy: Self):", "        self._storage = copy._storage.copy()"]
        for f, byte, bit, unit in self.prog.layout.field_positions(r):
            mt = env.mojo(f.ctype)
            if f.bitfield is None:
                L += ["", "    @always_inline", f"    def {f.mojo_name}(ref self) -> ref[self._storage] {mt}:",
                      f"        return Pointer(to=self._storage).unsafe_bitcast[UInt8]().unsafe_offset({byte}).unsafe_bitcast[{mt}]()[]"]
                continue
            ut = {1: "UInt8", 2: "UInt16", 4: "UInt32", 8: "UInt64"}[unit]
            w = f.bitfield
            mask = (1 << w) - 1
            signed = env.is_signed(f.ctype)
            L += ["", "    @always_inline", f"    def {f.mojo_name}_get(self) -> {mt}:",
                  f"        var u = Pointer(to=self._storage).unsafe_bitcast[UInt8]().unsafe_offset({byte}).unsafe_bitcast[{ut}]()[]",
                  f"        var v = (u >> {bit}) & {mask}"]
            if signed and env.mojo(f.ctype) != "Bool":
                L.append(f"        return {mt}(Int64(v << {64 - w} if False else v) << {64 - w} >> {64 - w}) if False else {mt}((Int64(v) << {64 - w}) >> {64 - w})")
            elif mt == "Bool":
                L.append("        return v != 0")
            else:
                L.append(f"        return {mt}(v)")
            conv = f"{ut}(Int(v))" if mt == "Bool" else f"{ut}(v)"
            L += ["", "    @always_inline", f"    def {f.mojo_name}_set(mut self, v: {mt}):",
                  f"        var p = Pointer(to=self._storage).unsafe_bitcast[UInt8]().unsafe_offset({byte}).unsafe_bitcast[{ut}]()",
                  f"        p[] = (p[] & ~{ut}({mask << bit})) | (({conv} & {mask}) << {bit})"]
        args = ", ".join(f"{f.mojo_name}: {env.mojo(f.ctype)}" for f in info.fields)
        L += ["", "    @staticmethod", f"    def from_fields({args}) -> Self:", "        var s = Self()"]
        for f in info.fields:
            if f.bitfield is None:
                L.append(f"        s.{f.mojo_name}() = {f.mojo_name}")
            else:
                L.append(f"        s.{f.mojo_name}_set({f.mojo_name})")
        L.append("        return s^")
        return "\n".join(L)

    def extra_global_fields(self):
        """Hook: extra (name, mojo type, zero value) fields for CGlobals (e.g. C++ vtables)."""
        return []

    def extra_global_init(self):
        """Hook: extra lines (indented 4) appended to _init_globals(_G)."""
        return []

    def emit_globals(self):
        prog = self.prog
        env = prog.env
        out = self.header()
        out.append("from std.ffi import _Global")
        consts = []
        fields = []
        init_lines = []
        imports = set()
        fl = self.lowerer_class(prog, "_globals", self.src)
        fl.in_global_init = True
        fl.ind = 1
        for key, g in prog.globals.items():
            fl.pref_module = g.module
            rec = ItemRecord("global", g.name if not g.func_static_of else f"{g.func_static_of}::{g.name}",
                             os.path.relpath(g.file, self.root), g.node.get("loc", {}).get("line") or 0, "translated")
            try:
                init = _inner(g.node)[0] if (g.node.get("init") and _inner(g.node)) else None
                t = g.ctype
                if g.is_const_scalar:
                    v = fl.typed(fl.val(fl.init_value(init, t)), t)
                    consts.append(f"comptime {g.field}: {env.mojo(t)} = {v.text}")
                    prog.items.append(rec)
                    continue
                if g.is_const_table:
                    r = env.resolve(t)
                    n = r.size if r.size is not None else len(_inner(init) if not init.get("array_filler") else init["array_filler"][1:])
                    v = fl.init_value(init, T.Array(r.elem, n))
                    consts.append(f"comptime {g.field}: Array[{env.mojo(r.elem)}, {n}] = {v.text}")
                    prog.items.append(rec)
                    continue
                r = env.resolve(t)
                if isinstance(r, T.Array):
                    if r.size is None:
                        if init is not None and init.get("kind") == "InitListExpr":
                            r = T.Array(r.elem, len(_inner(init)))
                        elif init is not None and init.get("kind") == "StringLiteral":
                            from .lower import c_string_bytes
                            r = T.Array(r.elem, len(c_string_bytes(init["value"])) + 1)
                        else:
                            raise Unsupported("global array of unknown size")
                    el = env.mojo(r.elem)
                    fields.append((g.field, f"CPtr[{el}]", f"CPtr[{el}]()"))
                    init_lines.append(f"    _G[].{g.field} = heap_zeroed[{el}]({r.size})")
                    if init is not None:
                        saved = fl.lines
                        fl.lines = []
                        fl.array_init(f"_G[].{g.field}", r, init)
                        init_lines += fl.lines
                        fl.lines = saved
                else:
                    fields.append((g.field, env.mojo(t), fl.zero_of(t)))
                    if init is not None:
                        v = fl.init_value(init, t)
                        init_lines.append(f"    _G[].{g.field} = {v.text}")
            except Unsupported as u:
                rec.status = "stubbed"
                rec.reasons = [u.reason]
                fields.append((g.field, "Int", "0"))
                init_lines.append(f"    # TODO(c-to-mojo): global {g.name}: {u.reason}")
            prog.items.append(rec)
        imports |= fl.imports
        fn_init = []
        for slot, (mname, module, sig) in sorted(prog.fn_values.items()):
            fields.append((slot, f"CFn[{sig}]", f"CFn[{sig}]()"))
            fn_init.append(f"    _G[].{slot} = CFn[{sig}]({mname})")
            if module != "_globals":
                imports.add((module, mname))
        init_lines = fn_init + init_lines
        fields += list(self.extra_global_fields())
        init_lines += list(self.extra_global_init())
        for mod, name in sorted(imports):
            if mod in ("_globals", "_types"):
                continue
            if mod.startswith("std."):
                out.append(f"from {mod} import {name}")
            else:
                out.append(f"from {self.pkg}.{mod} import {name}")
        out += ["", ""]
        out += consts
        out += ["", ""]
        out.append("struct CGlobals(Movable):")
        out.append('    """Every C global and static local of the program (Mojo has no global variables)."""')
        out.append("    var _inited: Bool")
        for name, mt, _ in fields:
            out.append(f"    var {name}: {mt}")
        out.append("")
        out.append("    def __init__(out self):")
        out.append("        self._inited = False")
        for name, _, z in fields:
            out.append(f"        self.{name} = {z}")
        out += ["", "",
                "def _make_globals() -> CGlobals:",
                "    return CGlobals()",
                "", "",
                f'comptime _CG = _Global["c2mojo_globals_{self.pkg}", _make_globals]',
                "", "",
                "@always_inline",
                "def cg() -> Pointer[CGlobals, MutUntrackedOrigin]:",
                "    try:",
                "        var p = _CG.get_or_create_ptr()",
                "        if not p[]._inited:",
                "            p[]._inited = True",
                "            _init_globals(p)",
                "        return p",
                "    except:",
                '        abort("c-to-mojo: cannot allocate globals")',
                "", "",
                "def _init_globals(_G: Pointer[CGlobals, MutUntrackedOrigin]):"]
        out += ["    " + h for h in fl.hoisted]
        out += init_lines or ["    pass"]
        return "\n".join(out) + "\n"

    def emit_externs(self):
        prog = self.prog
        env = prog.env
        out = self.header()
        out += ["", ""]
        for name in sorted(prog.used_externs):
            decl = prog.used_externs[name]
            ft = env.resolve(T.parse(decl["type"]["qualType"]))
            fl = self.lowerer_class(prog, "_extern", self.src)
            try:
                ps, args = [], []
                for i, pt in enumerate(ft.params):
                    if env.is_record(pt):
                        raise Unsupported("struct parameter")
                    if env.is_func_pointer(pt):
                        raise Unsupported("function pointer parameter")
                    mt = env.mojo(pt) if not env.is_array(pt) else f"CPtr[{env.mojo(env.pointee(pt))}]"
                    ps.append(f"a{i}: {mt}")
                    if env.is_pointer(pt) or env.is_array(pt):
                        args.append(f"a{i}.addr()")
                    elif env.is_bool(pt):
                        args.append(f"UInt8(Int(a{i}))")
                    else:
                        args.append(f"a{i}")
                rt = ft.ret
                if env.is_void(rt):
                    out.append(f"def c_{name}({', '.join(ps)}):")
                    out.append(f'    external_call["{name}", NoneType]({", ".join(args)})')
                elif env.is_pointer(rt):
                    if env.is_func_pointer(rt):
                        raise Unsupported("returns a function pointer")
                    out.append(f"def c_{name}({', '.join(ps)}) -> {env.mojo(rt)}:")
                    out.append(f'    return {env.mojo(rt)}(addr=external_call["{name}", Int]({", ".join(args)}))')
                elif env.is_record(rt):
                    raise Unsupported("returns a struct")
                else:
                    out.append(f"def c_{name}({', '.join(ps)}) -> {env.mojo(rt)}:")
                    out.append(f'    return external_call["{name}", {env.mojo(rt)}]({", ".join(args)})')
            except Unsupported as u:
                out.append(f"# TODO(c-to-mojo): extern {name}: {u.reason}")
            out += ["", ""]
        return "\n".join(out) + "\n"

    # ------------------------------------------------------------------ report
    def write_report(self, out_dir):
        items = self.prog.items
        counts = {}
        for it in items:
            counts[it.status] = counts.get(it.status, 0) + 1
        reasons = {}
        for it in items:
            if it.status in ("stubbed", "partial"):
                for r in it.reasons:
                    key = re.sub(r"`[^`]*`", "`…`", r) if not r.startswith("expression") and not r.startswith("statement") else r
                    reasons[key] = reasons.get(key, 0) + 1
        total = len(items) or 1
        data = {
            "package": self.pkg,
            "files": [os.path.relpath(f, self.root) for f in self.files],
            "totals": counts,
            "emitted_pct": round(100.0 * (counts.get("translated", 0) + counts.get("partial", 0)) / total, 1),
            "clean_pct": round(100.0 * counts.get("translated", 0) / total, 1),
            "stub_reasons": sorted(reasons.items(), key=lambda kv: -kv[1]),
            "items": [asdict(i) for i in items],
        }
        with open(os.path.join(out_dir, "coverage.json"), "w") as fh:
            json.dump(data, fh, indent=1)
        md = [f"# c-to-mojo coverage: `{self.pkg}`", "",
              "| items | translated | partial | stubbed | emitted % | clean % |", "| ---: | ---: | ---: | ---: | ---: | ---: |",
              f"| {len(items)} | {counts.get('translated', 0)} | {counts.get('partial', 0)} | {counts.get('stubbed', 0)} | {data['emitted_pct']} | {data['clean_pct']} |",
              "", "## Top reasons", ""]
        for r, c in data["stub_reasons"][:30]:
            md.append(f"- {c} × {r}")
        md += ["", "## Stubbed / partial items", "", "| item | where | status | reasons |", "| --- | --- | --- | --- |"]
        for it in items:
            if it.status != "translated":
                md.append(f"| {it.kind} `{it.name}` | {it.file}:{it.line} | {it.status} | {'; '.join(it.reasons)} |")
        with open(os.path.join(out_dir, "coverage.md"), "w") as fh:
            fh.write("\n".join(md) + "\n")
        self.summary = data


def translate(files, out_dir, root=None, pkg=None, **kw):
    files = list(files)
    root = root or os.path.commonpath([os.path.dirname(os.path.abspath(f)) for f in files])
    pkg = pkg or re.sub(r"[^A-Za-z0-9_]", "_", os.path.basename(root.rstrip("/"))) or "cprog"
    if pkg[0].isdigit() or pkg in T.MOJO_RESERVED or pkg in ("crt", "main"):
        pkg = "c_" + pkg
    tr = Translator(files, root, pkg, **kw)
    tr.parse()
    os.makedirs(out_dir, exist_ok=True)
    tr.emit(out_dir)
    return tr
