"""Run clang, load its JSON AST, and attribute every node to a source file and line.

clang's JSON dumper only writes `file` / `line` on a location when they differ from the
previously written location, in document order. `annotate_locations` replays that walk and
fills them in everywhere, so later passes can ask "which file is this decl in?" directly.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass, field


def find_clang() -> str:
    for c in (os.environ.get("C2MOJO_CLANG"), "clang", "/usr/bin/clang", "/opt/homebrew/opt/llvm/bin/clang"):
        if c and shutil.which(c):
            return shutil.which(c)
    raise RuntimeError("clang not found (set C2MOJO_CLANG)")


DEFAULT_DEFINES = [
    # Keep libc calls as real calls rather than fortify builtins / inline ctype tables.
    "_FORTIFY_SOURCE=0",
    "_DONT_USE_CTYPE_INLINE_",
    "C2MOJO=1",
]


def clang_args(path, include_dirs=(), defines=(), extra_args=(), lang="c", std=None):
    a = ["-fno-color-diagnostics", "-Wno-everything", "-U__OPTIMIZE__", "-fno-blocks"]
    a += ["-x", "c", f"-std={std or 'gnu11'}"] if lang == "c" else ["-x", "c++", f"-std={std or 'c++17'}"]
    a += [f"-D{d}" for d in list(DEFAULT_DEFINES) + list(defines)]
    a += [f"-I{i}" for i in include_dirs]
    return a + list(extra_args) + [path]


def offsetof_table(path: str, **kw) -> dict:
    """(file, line) -> [ 'type, member' ... ] for every `__builtin_offsetof(...)` in the
    preprocessed source (clang's JSON AST drops OffsetOfExpr's components)."""
    import re
    p = subprocess.run([find_clang(), "-E"] + clang_args(path, **kw), capture_output=True, text=True)
    table = {}
    cur_file, cur_line = path, 1
    for raw in p.stdout.splitlines():
        m = re.match(r'^# (\d+) "([^"]*)"', raw)
        if m:
            cur_line, cur_file = int(m.group(1)), m.group(2)
            continue
        i = raw.find("__builtin_offsetof")
        while i >= 0:
            j = raw.find("(", i)
            depth, k = 0, j
            while k < len(raw):
                depth += raw[k] == "("
                depth -= raw[k] == ")"
                if depth == 0:
                    break
                k += 1
            table.setdefault((os.path.abspath(cur_file), cur_line), []).append(raw[j + 1:k])
            i = raw.find("__builtin_offsetof", k)
        cur_line += 1
    return table


def dump_ast(path: str, *, include_dirs=(), defines=(), extra_args=(), lang="c", std=None) -> dict:
    clang = find_clang()
    args = [clang, "-Xclang", "-ast-dump=json", "-fsyntax-only", "-fno-color-diagnostics",
            "-Wno-everything", "-U__OPTIMIZE__", "-fno-blocks"]
    if lang == "c":
        args += ["-x", "c", f"-std={std or 'gnu11'}"]
    else:
        args += ["-x", "c++", f"-std={std or 'c++17'}"]
    for d in list(DEFAULT_DEFINES) + list(defines):
        args.append(f"-D{d}")
    for inc in include_dirs:
        args.append(f"-I{inc}")
    args += list(extra_args)
    args.append(path)
    p = subprocess.run(args, capture_output=True, text=True)
    if p.returncode != 0 and not p.stdout:
        raise RuntimeError(f"clang failed on {path}:\n{p.stderr[-4000:]}")
    data = json.loads(p.stdout)
    annotate_locations(data)
    return data


def _is_bare_loc(d: dict) -> bool:
    return "offset" in d or ("file" in d and "line" in d and "col" in d)


def annotate_locations(root) -> None:
    cur = {"file": None, "line": None}

    def visit(o):
        if isinstance(o, dict):
            if _is_bare_loc(o):
                if "file" in o:
                    cur["file"] = o["file"]
                else:
                    o["file"] = cur["file"]
                if "line" in o:
                    cur["line"] = o["line"]
                else:
                    o["line"] = cur["line"]
                inc = o.get("includedFrom")
                if inc is not None:
                    visit(inc)
                return
            for k, v in o.items():
                if isinstance(v, (dict, list)):
                    visit(v)
        elif isinstance(o, list):
            for v in o:
                visit(v)

    visit(root)


def loc_of(node: dict, which="loc"):
    """(file, line, offset) of a node's location, preferring the macro expansion site."""
    loc = node.get(which) or {}
    if which == "range":
        loc = loc.get("begin", {})
    if "expansionLoc" in loc:
        loc = loc["expansionLoc"]
    return loc.get("file"), loc.get("line"), loc.get("offset")


def range_offsets(node: dict):
    r = node.get("range") or {}
    b, e = r.get("begin", {}), r.get("end", {})
    if "expansionLoc" in b:
        b = b["expansionLoc"]
    if "expansionLoc" in e:
        e = e["expansionLoc"]
    if "offset" not in b or "offset" not in e:
        return None
    return b.get("file"), b["offset"], e["offset"] + e.get("tokLen", 0)


@dataclass
class SourceCache:
    files: dict = field(default_factory=dict)

    def text(self, path: str) -> str:
        if path not in self.files:
            try:
                with open(path, "rb") as f:
                    self.files[path] = f.read().decode("utf-8", "replace")
            except OSError:
                self.files[path] = ""
        return self.files[path]

    def snippet(self, node: dict, default_file: str) -> str:
        ro = range_offsets(node)
        if not ro:
            return ""
        f, b, e = ro
        return self.text(f or default_file)[b:e]
