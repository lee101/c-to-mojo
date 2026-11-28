"""C object layout (LP64 / AAPCS64 / SysV x86-64 agree for everything handled here)."""
from __future__ import annotations

from . import ctypes as T

_BUILTIN = {
    "char": 1, "signed char": 1, "unsigned char": 1, "_Bool": 1, "short": 2, "unsigned short": 2,
    "int": 4, "unsigned int": 4, "long": 8, "unsigned long": 8, "long long": 8,
    "unsigned long long": 8, "float": 4, "double": 8, "long double": 8, "__int128": 16,
    "unsigned __int128": 16, "_Float16": 2, "__fp16": 2, "void": 1,
}


class Layout:
    def __init__(self, prog):
        self.prog = prog
        self.cache = {}

    def has_bitfields(self, r: T.Record) -> bool:
        info = self.prog.records.get((r.kind, r.name))
        return bool(info and any(f.bitfield is not None for f in info.fields))

    def size_align(self, t: T.CType):
        env = self.prog.env
        t = env.resolve(t)
        if isinstance(t, T.Builtin):
            s = _BUILTIN.get(t.name, 4)
            return s, s
        if isinstance(t, (T.Pointer, T.Func)):
            return 8, 8
        if isinstance(t, T.Enum):
            return 4, 4
        if isinstance(t, T.Array):
            s, a = self.size_align(t.elem)
            return s * (t.size or 0), a
        if isinstance(t, T.Record):
            key = (t.kind, t.name)
            if key in self.cache:
                return self.cache[key]
            info = self.prog.records.get(key)
            if info is None:
                return 0, 1
            size, align = 0, 1
            bit_off = 0  # for bit-fields: bit offset within the struct
            for f in info.fields:
                fs, fa = self.size_align(f.ctype)
                align = max(align, fa)
                if t.kind == "union":
                    size = max(size, fs)
                    continue
                if f.bitfield is not None:
                    w = f.bitfield
                    unit = fs * 8
                    if w == 0:
                        bit_off = (bit_off + unit - 1) // unit * unit
                        continue
                    if bit_off // unit != (bit_off + w - 1) // unit:
                        bit_off = (bit_off + unit - 1) // unit * unit
                    bit_off += w
                    size = (bit_off + 7) // 8
                    continue
                size = max(size, (bit_off + 7) // 8)
                size = (size + fa - 1) // fa * fa
                size += fs
                bit_off = size * 8
            size = (size + align - 1) // align * align
            self.cache[key] = (size, align)
            return size, align
        return 8, 8

    def field_positions(self, r: T.Record):
        """[(FieldInfo, byte_offset, bit_offset_in_unit, unit_bytes)] for a struct, following the
        SysV / AAPCS64 bit-field rules for the common cases (a field never straddles an
        allocation unit of its declared type; `:0` aligns to the next unit)."""
        info = self.prog.records.get((r.kind, r.name))
        out = []
        bit = 0
        for f in info.fields:
            fs, fa = self.size_align(f.ctype)
            if r.kind == "union":
                out.append((f, 0, 0, fs))
                continue
            if f.bitfield is None:
                byte = ((bit + 7) // 8 + fa - 1) // fa * fa
                out.append((f, byte, 0, fs))
                bit = (byte + fs) * 8
                continue
            unit = fs * 8
            w = f.bitfield
            if w == 0:
                bit = (bit + unit - 1) // unit * unit
                continue
            if bit // unit != (bit + w - 1) // unit:
                bit = (bit + unit - 1) // unit * unit
            unit_start = bit // unit * unit
            out.append((f, unit_start // 8, bit - unit_start, fs))
            bit += w
        return out

    def field_offset(self, r: T.Record, field_name: str) -> int:
        info = self.prog.records.get((r.kind, r.name))
        if info is None or r.kind == "union":
            return 0
        off = 0
        for f in info.fields:
            fs, fa = self.size_align(f.ctype)
            off = (off + fa - 1) // fa * fa
            if f.name == field_name:
                return off
            off += fs
        raise KeyError(field_name)
