"""State-machine lowering for functions whose gotos cannot be structured.

Some C (LZ4's core loops, interpreters, generated parsers) jumps into the middle of loops
or backwards across blocks. For those functions the body is compiled into basic blocks and
emitted as

    var _st = 0
    while True:
        if _st == 0:
            ...            # straight-line code
            _st = 3        # goto block 3
            continue
        elif _st == 1:
            ...

which is fully general (any goto graph) and stays fast: LLVM turns the dispatch chain into
a jump table and threads most transitions. All locals are declared at the top, because
C's block scopes no longer nest.
"""
from __future__ import annotations

from . import ctypes as T
from .ctypes import Unsupported
from .lower import _inner, _q, strip_noops, walk


class FlatLowerer:
    def __init__(self, fl):
        self.fl = fl  # the FuncLowerer providing expression lowering and naming
        self.blocks: list = []  # each: list of (indent-relative) lines
        self.terminated: list = []
        self.cur = None
        self.label_block: dict = {}

    # -- blocks
    def new_block(self) -> int:
        self.blocks.append([])
        self.terminated.append(False)
        return len(self.blocks) - 1

    def set_block(self, b: int):
        self.cur = b

    def emit_lines(self, lines):
        if self.terminated[self.cur]:
            return  # unreachable code after a jump/return: drop
        self.blocks[self.cur].extend(lines)

    def goto(self, b: int):
        if self.terminated[self.cur]:
            return
        self.blocks[self.cur] += [f"_st = {b}", "continue"]
        self.terminated[self.cur] = True

    def branch(self, cond: str, a: int, b: int):
        if self.terminated[self.cur]:
            return
        self.blocks[self.cur] += [f"if {cond}:", f"    _st = {a}", "else:", f"    _st = {b}", "continue"]
        self.terminated[self.cur] = True

    def capture(self, fn):
        """Run a FuncLowerer emitter and collect what it emits as block lines."""
        fl = self.fl
        saved, saved_ind = fl.lines, fl.ind
        fl.lines, fl.ind = [], 0
        try:
            fn()
            return fl.lines
        finally:
            fl.lines, fl.ind = saved, saved_ind

    # -- statements
    def structured_ok(self, n) -> bool:
        """Can this subtree be emitted as ordinary structured code inside one block? Yes if it
        has no labels or gotos, and no break/continue that leaves it."""
        k0 = n.get("kind")
        loop_kinds = ("WhileStmt", "DoStmt", "ForStmt")

        def rec(m, loop_depth, switch_depth):
            k = m.get("kind")
            if k in ("LabelStmt", "GotoStmt"):
                return False
            if k == "BreakStmt" and loop_depth == 0 and switch_depth == 0:
                return False
            if k == "ContinueStmt" and loop_depth == 0:
                return False
            for c in _inner(m):
                if not isinstance(c, dict) or not c:
                    continue
                ck = c.get("kind")
                if not rec(c, loop_depth + (ck in loop_kinds), switch_depth + (ck == "SwitchStmt")):
                    return False
            return True

        return rec(n, int(k0 in loop_kinds), int(k0 == "SwitchStmt"))

    def stmt(self, n, brk=None, cont=None):
        if not n:
            return
        k = n.get("kind")
        fl = self.fl
        if k in ("IfStmt", "WhileStmt", "DoStmt", "ForStmt", "SwitchStmt") and self.structured_ok(n):
            self.emit_lines(self.capture(lambda: fl.stmt(n)))
            if self.ends_in_return(n):
                self.terminated[self.cur] = True
            return
        if k == "CompoundStmt":
            for s in _inner(n):
                self.stmt(s, brk, cont)
        elif k == "NullStmt":
            pass
        elif k == "DeclStmt":
            self.emit_lines(self.capture(lambda: fl.s_DeclStmt(n)))
        elif k == "LabelStmt":
            b = self.label_block[n["declId"]]
            self.goto(b)
            self.set_block(b)
            for c in _inner(n):
                self.stmt(c, brk, cont)
        elif k == "GotoStmt":
            self.goto(self.label_block[n["targetLabelDeclId"]])
        elif k == "BreakStmt":
            if brk is None:
                raise Unsupported("break outside loop/switch")
            self.goto(brk)
        elif k == "ContinueStmt":
            if cont is None:
                raise Unsupported("continue outside loop")
            self.goto(cont)
        elif k == "ReturnStmt":
            lines = self.capture(lambda: fl.s_ReturnStmt(n))
            self.emit_lines(lines)
            self.terminated[self.cur] = True
        elif k == "IfStmt":
            inner = _inner(n)
            cond, then = inner[0], inner[1]
            els = inner[2] if n.get("hasElse") and len(inner) > 2 else None
            c = fl.cond(fl.expr(cond))
            tb, join = self.new_block(), self.new_block()
            eb = self.new_block() if els is not None else join
            self.branch(c, tb, eb)
            self.set_block(tb)
            self.stmt(then, brk, cont)
            self.goto(join)
            if els is not None:
                self.set_block(eb)
                self.stmt(els, brk, cont)
                self.goto(join)
            self.set_block(join)
        elif k == "WhileStmt":
            cond, body = _inner(n)[-2], _inner(n)[-1]
            head, bb, exit_ = self.new_block(), self.new_block(), self.new_block()
            self.goto(head)
            self.set_block(head)
            self.branch(fl.cond(fl.expr(cond)), bb, exit_)
            self.set_block(bb)
            self.stmt(body, exit_, head)
            self.goto(head)
            self.set_block(exit_)
        elif k == "DoStmt":
            body, cond = _inner(n)
            bb, cb, exit_ = self.new_block(), self.new_block(), self.new_block()
            self.goto(bb)
            self.set_block(bb)
            self.stmt(body, exit_, cb)
            self.goto(cb)
            self.set_block(cb)
            self.branch(fl.cond(fl.expr(cond)), bb, exit_)
            self.set_block(exit_)
        elif k == "ForStmt":
            init, _cv, cond, inc, body = (_inner(n) + [{}] * 5)[:5]
            if init:
                self.stmt(init)
            head, bb, ib, exit_ = self.new_block(), self.new_block(), self.new_block(), self.new_block()
            self.goto(head)
            self.set_block(head)
            if cond:
                self.branch(fl.cond(fl.expr(cond)), bb, exit_)
            else:
                self.goto(bb)
            self.set_block(bb)
            self.stmt(body, exit_, ib)
            self.goto(ib)
            self.set_block(ib)
            if inc:
                self.emit_lines(self.capture(lambda: fl.expr_stmt(inc)))
            self.goto(head)
            self.set_block(exit_)
        elif k == "SwitchStmt":
            self.switch(n, cont)
        elif k == "AttributedStmt":
            for s in _inner(n):
                if not s.get("kind", "").endswith("Attr"):
                    self.stmt(s, brk, cont)
        elif k in ("CaseStmt", "DefaultStmt"):
            # reached through the switch's segment walk only
            raise Unsupported("case label outside switch body")
        else:
            self.emit_lines(self.capture(lambda: fl.stmt(n)))

    @staticmethod
    def ends_in_return(n) -> bool:
        return False

    def switch(self, n, cont):
        fl = self.fl
        inner = _inner(n)
        cond, body = inner[-2], inner[-1]
        exit_ = self.new_block()
        sw = fl.tmp("sw")
        fl.flat_predecl.append(f"var {sw}: {fl.mt(_q(cond))} = 0")
        ce = fl.typed(fl.val(fl.expr(cond)), _q(cond))
        self.emit_lines([f"{sw} = {ce.text}"])
        # walk the body; every case/default label starts a block
        targets = []  # (value expr text or None for default, block)
        items = _inner(body) if body.get("kind") == "CompoundStmt" else [body]
        # pre-allocate blocks for labels in order
        seq = []
        for s in items:
            while s and s.get("kind") in ("CaseStmt", "DefaultStmt"):
                b = self.new_block()
                if s["kind"] == "CaseStmt":
                    v = fl.typed(fl.val(fl.expr(_inner(s)[0])), _q(cond))
                    targets.append((v.text, b))
                    s = _inner(s)[-1] if len(_inner(s)) > 1 else {}
                else:
                    targets.append((None, b))
                    s = _inner(s)[0] if _inner(s) else {}
                seq.append(("label", b))
            if s:
                seq.append(("stmt", s))
        # dispatch
        default = next((b for v, b in targets if v is None), exit_)
        lines = []
        first = True
        for v, b in targets:
            if v is None:
                continue
            lines.append(f"{'if' if first else 'elif'} {sw} == {v}:")
            lines.append(f"    _st = {b}")
            first = False
        if first:
            lines.append(f"_st = {default}")
        else:
            lines.append("else:")
            lines.append(f"    _st = {default}")
        lines.append("continue")
        if not self.terminated[self.cur]:
            self.blocks[self.cur] += lines
            self.terminated[self.cur] = True
        # bodies (fallthrough = goto next label block)
        dead = self.new_block()
        self.set_block(dead)
        for kind, x in seq:
            if kind == "label":
                self.goto(x)
                self.set_block(x)
            else:
                self.stmt(x, exit_, cont)
        self.goto(exit_)
        self.set_block(exit_)

    def fuse_blocks(self):
        """Merge B into A when A ends with an unconditional `_st = B; continue` and nothing
        else jumps to B: fewer dispatches, straight-line code for LLVM."""
        import re
        jump = re.compile(r"_st = (\d+)$")
        changed = True
        while changed:
            changed = False
            preds = {}
            for i, blk in enumerate(self.blocks):
                for l in blk:
                    m = jump.search(l)
                    if m:
                        preds.setdefault(int(m.group(1)), []).append(i)
            for a, blk in enumerate(self.blocks):
                if len(blk) >= 2 and blk[-1] == "continue" and jump.fullmatch(blk[-2]):
                    b = int(jump.fullmatch(blk[-2]).group(1))
                    if b != a and b != 0 and preds.get(b) == [a] and self.blocks[b]:
                        self.blocks[a] = blk[:-2] + self.blocks[b]
                        self.blocks[b] = []
                        changed = True
                        break

    # -- driver
    def lower_body(self, body):
        fl = self.fl
        for m in walk(body):
            if m.get("kind") == "LabelStmt":
                self.label_block[m["declId"]] = None
        entry = self.new_block()
        for lid in list(self.label_block):
            self.label_block[lid] = self.new_block()
        self.set_block(entry)
        self.stmt(body)
        # falling off the end
        if not self.terminated[self.cur]:
            self.emit_lines(fl.flat_epilogue())
            self.terminated[self.cur] = True
        self.fuse_blocks()
        out = ["var _st: Int = 0", "while True:"]
        first = True
        for i, blk in enumerate(self.blocks):
            if not blk:
                continue
            out.append(f"    {'if' if first else 'elif'} _st == {i}:")
            first = False
            out += ["        " + l for l in blk]
        if first:
            out.append("    break")
        else:
            out.append("    else:")
            out.append("        break")
        return out
