# crt: the c-to-mojo runtime shim.
#
# Translated C goes through these helpers wherever Mojo's look-alike construct has
# different semantics (nullable pointers with arithmetic, truncating signed division,
# expression-level ++/--/assignment, string literals as char*, libc globals).
# Everything here is small and @always_inline so the optimiser sees straight through it.

from std.ffi import external_call
from std.memory import Pointer
from std.memory.alloc import unsafe_alloc
from std.sys import size_of, align_of
from std.os import abort


# ----------------------------------------------------------------------------- pointers


struct COpaque(Movable):
    """Stand-in for a C type that is only ever used through a pointer (FILE, ...)."""

    def __init__(out self):
        pass


struct CVaList(TrivialRegisterPassable, ImplicitlyCopyable):
    """Placeholder for va_list (not supported yet)."""

    var addr: Int

    def __init__(out self):
        self.addr = 0


struct CPtr[T: AnyType](
    TrivialRegisterPassable, ImplicitlyCopyable, Equatable, Boolable, Comparable, Writable
):
    """A C pointer: nullable, with element-scaled arithmetic, casts and comparisons.

    It wraps a `Pointer[T, MutUntrackedOrigin]` (built from a runtime address when null, which
    `Pointer` permits), so LLVM keeps pointer provenance: arithmetic is a GEP, not int math.
    It is exactly as unsafe as the C it came from.
    """

    var p: Pointer[Self.T, MutUntrackedOrigin]

    @always_inline
    def __init__(out self):
        var z: Int = 0
        self.p = Pointer[Self.T, MutUntrackedOrigin](unsafe_from_address=z)

    @always_inline
    def __init__(out self, *, addr: Int):
        self.p = Pointer[Self.T, MutUntrackedOrigin](unsafe_from_address=addr)

    @always_inline
    def __init__(out self, p: Pointer[Self.T, _]):
        self.p = p.unsafe_mut_cast[True]().unsafe_origin_cast[MutUntrackedOrigin]()

    @always_inline
    def addr(self) -> Int:
        return Int(self.p)

    @always_inline
    def ptr(self) -> Pointer[Self.T, MutUntrackedOrigin]:
        return self.p

    @always_inline
    def __getitem__(self) -> ref[MutUntrackedOrigin] Self.T:
        return self.p[]

    @always_inline
    def __getitem__[I: Indexer](self, i: I) -> ref[MutUntrackedOrigin] Self.T:
        return self.p.unsafe_offset(index(i))[]

    @always_inline
    def __add__[I: Indexer](self, i: I) -> Self:
        return Self(self.p.unsafe_offset(index(i)))

    @always_inline
    def __sub__[I: Indexer](self, i: I) -> Self:
        return Self(self.p.unsafe_offset(-index(i)))

    @always_inline
    def __sub__(self, o: Self) -> Int:
        return (self.addr() - o.addr()) // size_of[Self.T]()

    @always_inline
    def __iadd__[I: Indexer](mut self, i: I):
        self.p = self.p.unsafe_offset(index(i))

    @always_inline
    def __isub__[I: Indexer](mut self, i: I):
        self.p = self.p.unsafe_offset(-index(i))

    @always_inline
    def __eq__(self, o: Self) -> Bool:
        return self.addr() == o.addr()

    @always_inline
    def __ne__(self, o: Self) -> Bool:
        return self.addr() != o.addr()

    @always_inline
    def __lt__(self, o: Self) -> Bool:
        return self.addr() < o.addr()

    @always_inline
    def __le__(self, o: Self) -> Bool:
        return self.addr() <= o.addr()

    @always_inline
    def __gt__(self, o: Self) -> Bool:
        return self.addr() > o.addr()

    @always_inline
    def __ge__(self, o: Self) -> Bool:
        return self.addr() >= o.addr()

    @always_inline
    def __bool__(self) -> Bool:
        return self.addr() != 0

    @always_inline
    def cast[U: AnyType](self) -> CPtr[U]:
        return CPtr[U](self.p.unsafe_bitcast[U]())

    @always_inline
    def load[dt: DType, //, w: Int](self: CPtr[Scalar[dt]], i: Int = 0) -> SIMD[dt, w]:
        return self.p.unsafe_load[width=w](i)

    @always_inline
    def store[dt: DType, w: Int, //](self: CPtr[Scalar[dt]], i: Int, v: SIMD[dt, w]):
        self.p.unsafe_store(i, v)

    def write_to(self, mut writer: Some[Writer]):
        writer.write("0x", hex(self.addr()))


@always_inline
def addr_of[T: AnyType](ref x: T) -> CPtr[T]:
    """`&lvalue` for an lvalue that lives in memory."""
    return CPtr[T](Pointer(to=x))


@always_inline
def null[T: AnyType]() -> CPtr[T]:
    return CPtr[T]()


@always_inline
def c_str(s: StaticString) -> CPtr[Int8]:
    """A C string literal (static, NUL terminated, must not be written)."""
    return CPtr[UInt8](s.unsafe_ptr()).cast[Int8]()


@always_inline
def c_bytes[n: Int, //, data: Array[UInt8, n]]() -> CPtr[Int8]:
    """A string literal containing non-UTF-8 bytes, stored in static memory."""
    ref g = global_constant[data]()
    return CPtr[UInt8](Pointer(to=g[0])).cast[Int8]()


from std.builtin.globals import global_constant


@always_inline
def stack_slot[T: AnyType, n: Int = 1]() -> CPtr[T]:
    """Storage for an address-taken local or a local array (hoisted to function entry)."""
    from std.memory import stack_allocation

    return CPtr[T](stack_allocation[n, T]())


@always_inline
def heap_zeroed[T: AnyType](n: Int) -> CPtr[T]:
    var bytes = n * size_of[T]()
    if bytes <= 0:
        bytes = 1
    var a = external_call["calloc", Int](1, bytes)
    return CPtr[T](addr=a)


@always_inline
def mem_zero[T: AnyType](p: CPtr[T], n: Int = 1):
    _ = external_call["memset", Int](p.addr(), Int32(0), n * size_of[T]())


@always_inline
def mem_copy[T: AnyType](dst: CPtr[T], src: CPtr[T], n: Int = 1):
    _ = external_call["memcpy", Int](dst.addr(), src.addr(), n * size_of[T]())


# ----------------------------------------------------------------------------- integer semantics


@always_inline
def c_div[dt: DType](a: Scalar[dt], b: Scalar[dt]) -> Scalar[dt]:
    """C `/` for integers: truncates toward zero (Mojo's `//` floors)."""
    comptime if dt.is_unsigned():
        return a // b
    else:
        var q = a // b
        if (a % b != 0) and ((a < 0) != (b < 0)):
            q += 1
        return q


@always_inline
def c_rem[dt: DType](a: Scalar[dt], b: Scalar[dt]) -> Scalar[dt]:
    """C `%` for integers: the result has the sign of the dividend."""
    comptime if dt.is_unsigned():
        return a % b
    else:
        var r = a % b
        if r != 0 and ((r < 0) != (a < 0)):
            r -= b
        return r


@always_inline
def c_fmod(a: Float64, b: Float64) -> Float64:
    return external_call["fmod", Float64](a, b)


@always_inline
def to_int[dt: DType](b: Bool) -> Scalar[dt]:
    return Scalar[dt](1) if b else Scalar[dt](0)


# ----------------------------------------------------------------------------- expression-level side effects


@always_inline
def post_inc[dt: DType](mut x: Scalar[dt]) -> Scalar[dt]:
    var old = x
    x += 1
    return old


@always_inline
def post_dec[dt: DType](mut x: Scalar[dt]) -> Scalar[dt]:
    var old = x
    x -= 1
    return old


@always_inline
def pre_inc[dt: DType](mut x: Scalar[dt]) -> Scalar[dt]:
    x += 1
    return x


@always_inline
def pre_dec[dt: DType](mut x: Scalar[dt]) -> Scalar[dt]:
    x -= 1
    return x


@always_inline
def post_inc[T: AnyType](mut x: CPtr[T]) -> CPtr[T]:
    var old = x
    x += 1
    return old


@always_inline
def post_dec[T: AnyType](mut x: CPtr[T]) -> CPtr[T]:
    var old = x
    x -= 1
    return old


@always_inline
def pre_inc[T: AnyType](mut x: CPtr[T]) -> CPtr[T]:
    x += 1
    return x


@always_inline
def pre_dec[T: AnyType](mut x: CPtr[T]) -> CPtr[T]:
    x -= 1
    return x


@always_inline
def c_set[T: ImplicitlyCopyable & Deinitable](mut x: T, v: T) -> T:
    """An assignment used as an expression (`a = b = c`, `while ((c = next()) != 0)`)."""
    x = v
    return v


# ----------------------------------------------------------------------------- libc glue


@always_inline
def extern_global[T: AnyType](name: StaticString) -> CPtr[T]:
    """Address of a libc global (`stdout` is `__stdoutp` on macOS, `stdout` on glibc)."""
    var h = external_call["dlsym", Int](Int(-2), Int(name.unsafe_ptr()))  # RTLD_DEFAULT on macOS
    if h == 0:
        h = external_call["dlsym", Int](Int(0), Int(name.unsafe_ptr()))  # RTLD_DEFAULT on glibc
    if h == 0:
        abort(String("c-to-mojo: unresolved libc global ", name))
    return CPtr[T](addr=h)


def make_argv() -> CPtr[CPtr[Int8]]:
    """Build a C `char **argv` (NUL-terminated strings, NULL-terminated array)."""
    from std.sys import argv

    var args = argv()
    var n = len(args)
    var out = heap_zeroed[CPtr[Int8]](n + 1)
    for i in range(n):
        var s = String(args[i])
        var bytes = s.byte_length()
        var buf = heap_zeroed[Int8](bytes + 1)
        var src = s.unsafe_ptr()
        for j in range(bytes):
            buf[j] = Int8(src[unsafe_offset=j])
        out[i] = buf
    return out


def argc() -> Int32:
    from std.sys import argv

    return Int32(len(argv()))


def c_exit(code: Int32):
    _ = external_call["fflush", Int32](Int(0))
    external_call["exit", NoneType](code)


def todo(msg: StaticString):
    """Reached a stubbed function (see its TODO(c-to-mojo) header)."""
    abort(String("TODO(c-to-mojo): ", msg))


def todo_val[T: AnyType](msg: StaticString) -> T:
    abort(String("TODO(c-to-mojo): ", msg))


@always_inline
def decay[T: Copyable, n: Int](ref a: Array[T, n]) -> CPtr[T]:
    """C array-to-pointer decay for an array stored inline (struct field, sub-array).

    Indexing goes through the pointer, as in C: no bounds check, and trailing `x[1]`
    "flexible" arrays may be indexed past their declared length.
    """
    return CPtr[Array[T, n]](Pointer(to=a)).cast[T]()


# ----------------------------------------------------------------------------- shadow stack
#
# C locals whose address escapes (arrays passed to functions, `&x`) cannot live in Mojo
# stack memory: in Mojo 1.2, stack memory written by a non-inlined callee through a
# `Pointer[_, MutUntrackedOrigin]` is not seen by the caller at -O1 and above (see
# docs/mojo-stack-escape-bug.md). They live on this heap-backed bump stack instead; each
# translated function saves `top` on entry and restores it on every exit.

from std.ffi import _Global


struct CShadowStack(Movable):
    var base: Int
    var top: Int
    var end: Int

    def __init__(out self):
        comptime size = 64 * 1024 * 1024  # reserved address space; pages commit on touch
        self.base = external_call["malloc", Int](size)
        if self.base == 0:
            abort("c-to-mojo: cannot allocate the shadow stack")
        self.top = self.base
        self.end = self.base + size


def _make_shadow_stack() -> CShadowStack:
    return CShadowStack()


comptime _SS = _Global["c2mojo_shadow_stack", _make_shadow_stack]


@always_inline
def shadow_stack() -> Pointer[CShadowStack, MutUntrackedOrigin]:
    try:
        return _SS.get_or_create_ptr()
    except:
        abort("c-to-mojo: shadow stack unavailable")


@always_inline
def ss_alloc[T: AnyType](ss: Pointer[CShadowStack, MutUntrackedOrigin], n: Int) -> CPtr[T]:
    """Allocate `n` uninitialised `T` in the current C frame."""
    comptime a = align_of[T]()
    var p = (ss[].top + (a - 1)) & ~(a - 1)
    var top = p + n * size_of[T]()
    if top > ss[].end:
        abort("c-to-mojo: shadow stack overflow (deep recursion with large local arrays?)")
    ss[].top = top
    return CPtr[T](addr=p)


# ----------------------------------------------------------------------------- function pointers


struct CFn[F: ImplicitlyCopyable & Deinitable](
    TrivialRegisterPassable, ImplicitlyCopyable, Boolable, Equatable, Writable
):
    """A C function pointer: the raw code address, nullable and castable like in C
    (`(void *)f`, `(int (*)(int))p`, `fp == NULL`), with C's 8-byte layout.
    `F` is the Mojo thin function type it is called as (`get()`).
    """

    var addr: Int

    @always_inline
    def __init__(out self):
        self.addr = 0

    @always_inline
    def __init__(out self, *, addr: Int):
        self.addr = addr

    @always_inline
    @implicit
    def __init__(out self, f: Self.F):
        var tmp = f
        self.addr = Pointer(to=tmp).unsafe_bitcast[Int]()[]

    @always_inline
    def get(self) -> Self.F:
        var a = self.addr
        return Pointer(to=a).unsafe_bitcast[Self.F]()[]

    @always_inline
    def cast[G: ImplicitlyCopyable & Deinitable](self) -> CFn[G]:
        return CFn[G](addr=self.addr)

    @always_inline
    def __bool__(self) -> Bool:
        return self.addr != 0

    @always_inline
    def __eq__(self, o: Self) -> Bool:
        return self.addr == o.addr

    @always_inline
    def __ne__(self, o: Self) -> Bool:
        return self.addr != o.addr

    def write_to(self, mut writer: Some[Writer]):
        writer.write("fn@0x", hex(self.addr))


@always_inline
def c_fill[T: Copyable & Deinitable, n: Int](p: CPtr[T], var vals: Array[T, n]) -> CPtr[T]:
    """Storage for an array compound literal `(T[]){a, b}` whose address escapes."""
    for i in range(n):
        p.ptr().unsafe_offset(i).unsafe_write(copy=vals[i])
    return p


@always_inline
def c_box[T: Copyable & Deinitable](p: CPtr[T], var v: T) -> CPtr[T]:
    """Storage for `&(T){...}` (address of a compound literal)."""
    p.ptr().unsafe_write(v^)
    return p


@always_inline
def c_seq[A: AnyType, B: Movable](a: A, var b: B) -> B:
    """C's comma operator `(a, b)`: evaluate `a`, then `b`, yield `b` (Mojo evaluates
    call arguments left to right)."""
    return b^


# ----------------------------------------------------------------------------- inlinable libc memory functions
# C compilers turn `memcpy(&x, p, 4)` into a single load; calling libc's memcpy for that is a
# big slowdown in code like LZ4 that does unaligned reads through memcpy. These go through
# Mojo's memcpy (LLVM's intrinsic), so constant sizes inline.

from std.memory import unsafe_memcpy, unsafe_memmove, unsafe_memset


@always_inline
def crt_memcpy(dst: CPtr[NoneType], src: CPtr[NoneType], n: UInt64) -> CPtr[NoneType]:
    unsafe_memcpy(dest=dst.cast[UInt8]().ptr(), src=src.cast[UInt8]().ptr(), count=Int(n))
    return dst


@always_inline
def crt_memmove(dst: CPtr[NoneType], src: CPtr[NoneType], n: UInt64) -> CPtr[NoneType]:
    unsafe_memmove(dest=dst.cast[UInt8]().ptr(), src=src.cast[UInt8]().ptr(), count=Int(n))
    return dst


@always_inline
def crt_memset(dst: CPtr[NoneType], c: Int32, n: UInt64) -> CPtr[NoneType]:
    unsafe_memset(dst.cast[UInt8]().ptr(), UInt8(c & 0xFF), Int(n))
    return dst


@always_inline
def crt_memcpy_into[T: AnyType](mut x: T, src: CPtr[NoneType], n: UInt64) -> CPtr[NoneType]:
    """`memcpy(&x, src, n)` for a local `x`: copies into `x` through a tracked reference
    (no shadow-stack slot needed; constant sizes become a single load)."""
    unsafe_memcpy(dest=Pointer(to=x).unsafe_bitcast[UInt8](), src=src.cast[UInt8]().ptr(), count=Int(n))
    return CPtr[NoneType](addr=Int(Pointer(to=x)))


@always_inline
def crt_memcpy_from[T: AnyType](dst: CPtr[NoneType], x: T, n: UInt64) -> CPtr[NoneType]:
    """`memcpy(dst, &x, n)` for a local `x` (a single store for constant sizes)."""
    unsafe_memcpy(dest=dst.cast[UInt8]().ptr(), src=Pointer(to=x).unsafe_bitcast[UInt8](), count=Int(n))
    return dst


@always_inline
def const_table[T: Copyable & Deinitable, n: Int, //, data: Array[T, n]]() -> CPtr[T]:
    """A C `static const T table[n] = {...}`: read-only static data, no globals lookup."""
    ref g = global_constant[data]()
    return CPtr[Array[T, n]](Pointer(to=g)).cast[T]()


# memcpy / memset on local variables and local arrays, through tracked references
# (keeps them out of the shadow stack; byte offsets select `&a[i]`).

@always_inline
def crt_memcpy_into_at[T: AnyType](mut x: T, off: Int, src: CPtr[NoneType], n: UInt64) -> CPtr[NoneType]:
    var d = Pointer(to=x).unsafe_bitcast[UInt8]().unsafe_offset(off)
    unsafe_memcpy(dest=d, src=src.cast[UInt8]().ptr(), count=Int(n))
    return CPtr[NoneType](addr=Int(d))


@always_inline
def crt_memcpy_from_at[T: AnyType](dst: CPtr[NoneType], x: T, off: Int, n: UInt64) -> CPtr[NoneType]:
    unsafe_memcpy(dest=dst.cast[UInt8]().ptr(), src=Pointer(to=x).unsafe_bitcast[UInt8]().unsafe_offset(off), count=Int(n))
    return dst


@always_inline
def crt_memmove_within[T: AnyType](mut x: T, doff: Int, soff: Int, n: UInt64) -> CPtr[NoneType]:
    var base = Pointer(to=x).unsafe_bitcast[UInt8]()
    var src = base.unsafe_offset(soff).unsafe_origin_cast[MutUntrackedOrigin]()
    unsafe_memmove(dest=base.unsafe_offset(doff), src=src, count=Int(n))
    return CPtr[NoneType](addr=Int(base.unsafe_offset(doff)))


@always_inline
def crt_memset_into[T: AnyType](mut x: T, off: Int, c: Int32, n: UInt64) -> CPtr[NoneType]:
    var d = Pointer(to=x).unsafe_bitcast[UInt8]().unsafe_offset(off)
    unsafe_memset(d, UInt8(c & 0xFF), Int(n))
    return CPtr[NoneType](addr=Int(d))


# ----------------------------------------------------------------------------- varargs
# A translated variadic C function takes its variadic arguments as a trailing
# `CPtr[Int64]` of 8-byte slots (ints sign/zero-extended, doubles bit-cast, pointers as
# addresses). That is exactly Apple arm64's `va_list` layout, so a `va_list` built here can
# be passed straight to libc's vprintf/vsnprintf on macOS. (On Linux x86-64/aarch64 va_list
# is a struct; passing one to libc is not supported there.)

from std.memory import bitcast


@always_inline
def va_f64(x: Float64) -> Int64:
    return bitcast[DType.int64](x)


@always_inline
def va_arg_int[dt: DType](mut ap: CPtr[Int8]) -> Scalar[dt]:
    var v = ap.cast[Int64]()[]
    ap += 8
    return Scalar[dt](v)


@always_inline
def va_arg_f64(mut ap: CPtr[Int8]) -> Float64:
    var v = ap.cast[Float64]()[]
    ap += 8
    return v


@always_inline
def va_arg_ptr[T: AnyType](mut ap: CPtr[Int8]) -> CPtr[T]:
    var v = ap.cast[Int]()[]
    ap += 8
    return CPtr[T](addr=v)


@always_inline
def c_void[T: AnyType](x: T) -> NoneType:
    """`(void)expr` inside an expression: evaluate for side effects, yield None."""
    return None
