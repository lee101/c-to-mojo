# C → Mojo mapping

Target: **Mojo 1.2** (`def` only, `comptime`, `Self.T` in structs, `std.*` imports, non-nullable
`Pointer`, no module-level `var`). Status: **direct**, **lowered** (different construct, same
behaviour), **shim** (`crt.mojo`), **unsupported** (stub + TODO + counted).

## Types (LP64)

| C | Mojo | status | notes |
| --- | --- | --- | --- |
| `char` / `signed char` / `unsigned char` | `Int8` / `Int8` / `UInt8` | direct | plain `char` is signed on Apple arm64 and x86-64 |
| `short`, `int`, `long`, `long long` (+ unsigned) | `Int16`, `Int32`, `Int64`, `Int64` (`UInt…`) | direct | fixed-width ints wrap, like C's unsigned arithmetic |
| `float`, `double`, `long double` | `Float32`, `Float64`, `Float64` | direct / lowered | `long double` narrowed |
| `_Bool` | `Bool` | direct | |
| `T *` | `CPtr[T]` | shim | nullable, arithmetic, casts, comparisons; `void *` is `CPtr[NoneType]` |
| `T (*)(A...)` | `CFn[def(A...) thin -> T]` | shim | raw address, nullable, castable; canonical per-function slot |
| `T a[N]` (struct field) | `Array[T, N]` | direct | indexed through `decay(a)[i]` (no bounds/`inbounds` assumptions; trailing `[1]` arrays work) |
| `T a[N]` (local, never escapes) | `Array[T, N]` value | lowered | indexed with `unsafe_get` |
| `T a[N]` (local, escapes) | `CPtr[T]` into the shadow stack | shim | |
| `T a[N]` (global) | `CPtr[T]` into heap storage in `CGlobals` | lowered | `static const` numeric tables → `global_constant` data |
| `T x[]` (flexible member) | accessor method returning `CPtr[T]` at the C offset | lowered | |
| `struct S` | `struct S(ImplicitlyCopyable, Movable)` | direct | zero `__init__`, field-wise `__init__`, explicit copy init; C layout |
| `union U` | `struct U` over `Array[UIntK, n]` storage + `ref` accessor per member | lowered | accessors return tracked `ref[self._storage]` |
| bit-fields | raw storage with C's layout; `f_get()` / `f_set(v)` accessors; plain members become `ref` accessors | lowered | reads, `=`, compound assignment, `++`/`--` and initialisers |
| `enum E { A, B = 5 }` | `comptime A: Int32 = 0` … (+ `comptime E = Int32`) | direct | |
| `typedef T name` | `comptime name = T` | direct | anonymous `typedef struct {..} name` names the struct |
| `FILE *` and other system types used only by pointer | `CPtr[COpaque]` | lowered | system structs used by value are translated |
| `va_list` | `CPtr[Int8]` (8-byte slot cursor) | shim | Apple arm64 layout |

## Expressions

| C | Mojo | status |
| --- | --- | --- |
| `a / b`, `a % b` (signed int) | `c_div(a, b)`, `c_rem(a, b)` | shim (C truncates, Mojo floors) |
| `a / b` (unsigned) | `a // b` | direct |
| `x++`, `--x` as statements | `x += 1` | direct |
| `x++` etc. inside expressions | `post_inc(x)` / `pre_dec(x)` (`mut` arg) | shim |
| `a = b` inside expressions | `c_set(a, b)` | shim |
| `a, b` | `c_seq(a, b)` | shim |
| `c ? a : b` | `a if c else b` | direct |
| `(void)e` inside expressions | `c_void(e)` / `None` | shim |
| comparisons, `!`, `&&`, `\|\|` | Mojo `Bool` expressions; `IntN(...)` where C uses the int value | lowered |
| `if (p)`, `p == NULL` | `if p:`, `not p` | direct |
| `*p`, `p->f`, `p[i]`, `&x` | `p[]`, `p[].f`, `p[i]`, `addr_of(x)` / slot pointer | shim |
| implicit / explicit conversions | `T(x)`, `.cast[U]()`, `CPtr[U](addr=…)`, `T(p.addr())` | lowered from clang's cast kinds |
| `sizeof(T)`, `_Alignof(T)` | `size_of[T]()`, `align_of[T]()` | direct (unions/bit-field structs use the layout engine) |
| `offsetof(T, a.b[2])` | constant from the layout engine | lowered |
| string literal | `c_str("...")` (static, NUL-terminated); non-UTF-8 → `c_bytes[...]()` | shim |
| compound literal | value; if its address escapes, `c_fill` / `c_box` into the shadow stack | lowered |
| `f(args)` (project function) | `f(args)` | direct |
| `f(args)` (libc / external) | `c_f(args)` → `external_call["f", R](...)` | lowered |
| variadic libc call (`printf`) | inline `external_call[..., num_fixed_args=k]` | lowered |
| variadic project function | extra args packed into `CPtr[Int64]` slots | shim |
| `memcpy`/`memmove`/`memset` | inlinable `crt_mem*` (Mojo intrinsics); on locals, tracked `mut` versions | shim |
| `fp(args)` | `fp.get()(args)` | shim |
| `__builtin_expect`, `clz/ctz/popcount`, `bswap`, `huge_val`, `nan` | Mojo equivalents | lowered |
| `__func__` | string literal | direct |
| `_Generic`, statement expressions, `?:` (GNU), `&&label` | — | unsupported |

## Statements

| C | Mojo | status |
| --- | --- | --- |
| `if` / `else if` / `else` | `if` / `elif` / `else` | direct |
| `while` | `while` | direct |
| `do … while (c)` | `while True: …; if not c: break` (or a first-iteration flag when the body uses `continue`) | lowered |
| `do { … } while (0)` macros | the body | lowered |
| `for (int i = a; i < b; i++)` | `for i in range(a, b)` when `i` and `b` are provably untouched | lowered |
| other `for` | `while` with the increment duplicated before each `continue` | lowered |
| `switch` (no fall-through) | `if` / `elif` chain | lowered |
| `switch` with fall-through or nested `break` | `while True:` + fall-through flag | lowered |
| `break` / `continue` across emulation loops | flag + `if flag: break` chains | lowered |
| forward `goto L` to a label in the same block | the statements before `L` wrapped in `while True:`; `goto` = (multi-level) `break` | lowered |
| any other `goto` | the function becomes a basic-block state machine (`var _st`, `while True`, `if _st == k`) | lowered |
| `return` in a function with a shadow-stack frame | value saved, frame popped, return | lowered |
| `asm` | — | unsupported |

## Functions and storage

| C | Mojo | status |
| --- | --- | --- |
| `int f(int a)` | `def f(a: Int32) -> Int32` | direct |
| parameter assigned in the body | `var a: Int32` | direct |
| parameter whose address escapes | copied into a shadow-stack slot | lowered |
| `static` helper's `T *out` param, only dereferenced, always passed `&local` | `mut out: T` | lowered |
| `__attribute__((always_inline))` / `noinline` | `@always_inline` / `@no_inline` | direct |
| `int main(int argc, char **argv)` | `c_main(...)` + `main.mojo` (`make_argv`, `c_exit`) | lowered |
| global / `static` global / `static` local | field of `CGlobals` (`var _G = cg()` on entry, then `_G[].x`) | lowered |
| `const` scalar global with a constant initialiser | `comptime` | direct |
| `extern` libc globals (`stdout`) | `extern_global[T]("__stdoutp")[]` via `dlsym` | shim |
| static inline functions from system headers | treated as external (avoid with `-D` switches; macOS ctype handled) | partial |

## Mojo 1.2 behaviours that shaped the design

All of these were found by runtime diffs; the minimal reproductions are in `docs/` and the git history.

1. Stack memory written through a `Pointer[_, MutUntrackedOrigin]` by a **non-inlined** callee is not seen by
   the caller at `-O1`+ → shadow stack for escaping locals.
2. The public `stack_allocation` is not always-inlined, so LLVM's inliner scopes the alloca's lifetime to the
   helper → the shadow stack, not allocas.
3. Writes through untracked refs into Mojo-owned values can be dropped by the optimiser → union accessors return
   tracked `ref[self._storage]`; `memcpy` on locals uses tracked `mut` references.
4. A function's address differs between use sites at `-O3` → canonical `CFn` slots.
5. Indexing an `Array[T, 1]` field past its length is UB to LLVM (`inbounds`) → field arrays are indexed via
   `decay(a)[i]`.
6. `from x import *` skips `_`-prefixed names → explicit imports for them.
7. Mojo `mut` arguments are exclusive (noalias) → C pointers become `mut` references only for unaliased locals.
