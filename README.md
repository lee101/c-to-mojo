# c-to-mojo

An open-source, AST-based **C → Mojo translator**. It reads clang's JSON AST, so macros are
expanded, types are resolved and every implicit conversion is explicit. It then emits a Mojo
package that behaves like the C program: same output, same exit code, similar speed. Anything
it cannot translate faithfully becomes a visible, counted stub that keeps its signature, with the
original C attached. Coding agents (codex `gpt-6.2-sol` at low effort by default, or Claude) then work through
those stubs, compile errors and optimisation opportunities one verified item at a time.

It is a sibling of [rust-to-mojo](https://github.com/lee101/rust-to-mojo). C++ support lives in
[cpp-to-mojo](https://github.com/lee101/cpp-to-mojo), which builds on this package.

## Results

Every result here is a **runtime diff**: each program is compiled with clang and run, then translated, built
with Mojo 1.2 (default `-O3`) and run, and stdout plus the exit code must match exactly.

| project | C lines | items | emitted | runtime diff |
| --- | ---: | ---: | ---: | --- |
| [cJSON](examples/cjson) | 3.2k | 125 | 100% | pass |
| [crypto-algorithms](examples/crypto) (SHA-256, MD5, AES, base64) | 1.4k | 47 | 100% | pass |
| [kissfft](examples/kissfft) (complex + real FFT) | 0.9k | 22 | 100% | pass |
| [tinyexpr](examples/tinyexpr) | 0.8k | 54 | 100% | pass |
| [lz4](examples/lz4) | 3.0k | 141 | 100% | pass |
| **Lua 5.4.7** interpreter ([scripts/lua_demo.sh](scripts/lua_demo.sh)) | 30k | 1247 | 100% | **18 files of Lua's own test suite give the same result as native** (strings, math, sort, closures, coroutines, errors, goto, utf8, pack, db, ...) |
| tests/cases (c01–c12) | | | | 12/12 pass |

Speed of the translated code against the original (`scripts/bench.py`, Apple M-series, best of 5; the Mojo
times include about 10 ms of runtime start-up):

| program | C (clang -O2) | translated Mojo | Mojo / C |
| --- | ---: | ---: | ---: |
| kissfft, 20k × 1024-point FFT | 74.3 ms | 76.3 ms | 1.03× |
| cJSON, build + print + parse | 66.7 ms | 75.9 ms | 1.14× |
| lz4, 20 × compress + decompress 1 MB | 33.1 ms | 46.6 ms | 1.41× |
| SHA-256, 64 MB | 207.8 ms | 210.6 ms | 1.01× |
| Lua 5.4 interpreter, mixed benchmark | 0.34 s | 0.30 s | 0.88× |

The committed translations are in `examples/<lib>/mojo/`, with a `coverage.md` for each.

## Quick start

```bash
pip install mojo==1.2.0           # or any Mojo 1.2 install; clang must be on PATH
python3 -m c2mojo path/to/project/ -o out/            # every .c under the dir
python3 -m c2mojo a.c b.c -o out/ -I include -D NDEBUG
mojo build -I out -o prog out/main.mojo               # if the project has a main()
python3 tests/run_diff.py                              # runtime-diff suite
python3 tests/run_diff.py --cases examples             # the example libraries
python3 scripts/bench.py                               # C vs Mojo timings
scripts/lua_demo.sh                                    # translate + test Lua 5.4
```

Output layout:

| file | what |
| --- | --- |
| `out/<pkg>/<file>.mojo` | one module per C source file (functions) |
| `out/<pkg>/_types.mojo` | structs, unions, enums and typedefs from the whole project (deduplicated) |
| `out/<pkg>/_globals.mojo` | `CGlobals`: every global and `static` local (Mojo has no global variables), constant tables as `global_constant` data |
| `out/<pkg>/_extern.mojo` | typed `external_call` wrappers for the libc / library functions used |
| `out/crt.mojo` | the runtime shim (below) |
| `out/main.mojo` | entry point that calls the translated `main(argc, argv)` |
| `out/coverage.json`, `coverage.md` | every item marked translated / partial / stubbed, with ranked reasons |

## Design

```
 .c ──clang -ast-dump=json──▶ AST (+ file/line on every node)
      │
      ├─ collect (all TUs): records, typedefs, enums, functions, globals, statics
      ├─ analyse (per function): address-taken / escaping locals, mutated params,
      │    mem* idioms on locals, deref-only pointer params, unstructured gotos
      └─ lower ──▶ Mojo text ──▶ package + coverage report
                     │
                     └─ stub (signature kept, TODO + original C) on Unsupported
```

* `c2mojo/clang_ast.py`: runs clang and fills in file/line on every node (clang omits repeats).
* `c2mojo/ctypes.py`: a parser for clang's type strings (a C abstract-declarator parser) and the C→Mojo type map (LP64).
* `c2mojo/lower.py`: expressions and statements. Each lowering either returns faithful Mojo or raises `Unsupported(reason)`.
* `c2mojo/flat.py`: functions whose gotos cannot be structured become a state machine over basic blocks. Label-free subtrees stay structured.
* `c2mojo/layout.py`: C struct and union layout, for unions, bit-field sizes and `offsetof`.
* `c2mojo/driver.py`: the multi-TU driver, emission and coverage.
* `c2mojo/runtime/crt.mojo`: the runtime shim.

See [MAPPING.md](MAPPING.md) for the construct-by-construct mapping.

### The honesty contract

1. A lowering either produces code believed to be semantically faithful, or raises `Unsupported`.
2. An unsupported function becomes a stub. The stub keeps its signature, so callers still compile; it aborts
   with `TODO(c-to-mojo): <reason>` if reached, and the original C is quoted above it.
3. Lossy-but-safe choices emit code plus a `# TODO(c-to-mojo)` note, and the item counts as *partial*.
4. Translator crashes are caught per item and reported as `internal error`. A run never aborts.
5. Wherever Mojo's look-alike construct means something different, the code goes through `crt`:
   signed `/` and `%` (Mojo floors, C truncates), nullable pointers with arithmetic,
   `x++` and `a = b` used inside expressions, string literals as `char *`, and so on.

### How C maps onto Mojo (short version)

* **Pointers** become `CPtr[T]`, a register-passable wrapper around `Pointer[T, MutUntrackedOrigin]`. It can be null,
  supports `p + n`, `p - q`, `p[i]`, `p[]`, comparisons and `.cast[U]()`, and keeps pointer provenance for LLVM.
* **Function pointers** become `CFn[def(...) thin -> R]`: a raw code address with C's 8-byte layout, nullable and
  castable (tinyexpr stores functions of every arity in a `void *`). Each function used as a value gets one
  canonical slot, because Mojo `-O3` gives a function different addresses at different use sites and C code
  compares function pointers.
* **Locals**:
  * Plain locals become Mojo `var`s.
  * Local arrays that never escape become Mojo `Array` values, indexed in place.
  * Locals whose address escapes go on a heap-backed **shadow stack**. In Mojo 1.2, stack memory written by a
    non-inlined callee through an untracked pointer is not seen by the caller at `-O1` and above; see
    [docs/mojo-stack-escape-bug.md](docs/mojo-stack-escape-bug.md).
  * Common C idioms skip the shadow stack:
    * `memcpy(&x, p, n)` and `memset(&x, …)` go through tracked `mut` references;
    * a `static` function whose pointer parameter is only dereferenced, and is always called with `&local`,
      gets a Mojo `mut` reference parameter.
* **Globals and `static` locals** live in one `CGlobals` struct behind Mojo's `_Global` registry. Each function
  that needs them does one lookup on entry. `static const` lookup tables become read-only `global_constant` data.
* **Control flow**:
  * `for` loops become `for i in range(...)` when that is provably equivalent;
  * `switch` becomes `if`/`elif`, or a fall-through emulation;
  * forward `goto`s become `while True:` regions with multi-level `break`s;
  * anything else (jumps into loops, backward gotos) becomes a basic-block state machine.
* **libc** is called directly through `external_call`. Variadic calls pass `num_fixed_args`, so arm64's
  variadic ABI is correct. `memcpy`/`memset`/`memmove` go through Mojo's intrinsics so they inline. C libc
  globals (`stdout`, `__stderrp`) are resolved with `dlsym`.
* **Variadic functions** take their variadic arguments as a trailing `CPtr[Int64]` of 8-byte slots. That is Apple
  arm64's `va_list` layout, so it can be passed on to `vsnprintf`.
* **`setjmp`/`longjmp`** are plain libc calls. Lua's error handling and coroutines work.

## The agent passes

The translator is stage 1. `scripts/agent_pass.py` drives stages 2 and 3, one small work item at a time:

```bash
python3 scripts/agent_pass.py examples/lz4 --mode patch       # hand-port stubs / fix build errors / runtime diffs
python3 scripts/agent_pass.py examples/lz4 --mode teach       # teach the translator a recurring stub reason
python3 scripts/agent_pass.py bench/lz4 --mode optimize --function LZ4_decompress_generic
python3 scripts/agent_pass.py examples/cjson --backend dry-run   # just print the prompts
```

* **Work items** come from `coverage.json` (stub reasons), `mojo build` errors, and the runtime diff.
* **Backends**:
  * `codex exec -m gpt-6.2-sol -c model_reasoning_effort=low` (default; set `C2MOJO_CODEX_MODEL` /
    `C2MOJO_CODEX_EFFORT` to change it);
  * `claude -p`;
  * `dry-run`.
* **Verification**: each item runs in an isolated copy and is kept only if the score improves. The score orders
  build ok, then runtime diff ok, then fewer stubs, then fewer errors.
  * `patch` and `optimize` results are saved as `patches/<project>/*.patch`. `c2mojo --patches DIR` re-applies
    them after every re-translation, so hand work survives translator upgrades.
  * `optimize` also needs byte-identical output and a ≥3% faster benchmark.
  * `teach` runs in a git worktree and must keep the whole runtime-diff suite green.
* **Optimisation hints for the agent**: SIMD loads/stores through `CPtr.load/store`, `vectorize`, `comptime`
  unrolling, hoisting global lookups, and a simple autotune: build a few `comptime` variants (tile size, SIMD
  width) and keep the fastest.

Most of what made the examples pass came from the "teach" loop done by hand while building this, and the
history shows it: goto regions, the state machine, `CFn`, varargs, `offsetof`, and the
shadow-stack/`mut`-reference work driven by the Lua and LZ4 runs.

**A real run** (`agent_demo/bitfields`, Claude backend; codex works the same way once logged in): bit-field
access is unsupported, so `pack` and `unpack_count` were stubbed and the runtime diff failed. The first work
item (the runtime diff) produced a faithful hand-port, which truncates to the field widths as C does. The diff
went green, so the change was accepted and saved as
[`patches/bitfields/…_patch_main_output.patch`](patches/bitfields). `python3 -m c2mojo agent_demo/bitfields -o out
--patches patches/bitfields` reproduced the fixed output. Since then the translator has been taught bit-fields
(C layout in raw storage, `x_get()` / `x_set(v)` accessors, see `tests/cases/c12_bitfields.c`), so that demo now
translates with no stubs at all and the patch is no longer needed. That is the intended
patch-then-teach cycle.

**Optimisation helpers.** `--optimize-hints` marks loops that are element-wise (`vectorize`) or reductions
(`vectorize-reduce`; reassociation changes float results) with `# HINT(c-to-mojo/opt:…)` comments and writes
`hints.json`. `scripts/autotune.py` is a simple autotuner for the `optimize` pass. Mark knobs like
`comptime TILE = 16  # tune: 8, 16, 32`; it builds every combination, rejects variants whose output changes
(unless `--no-check`), and writes the fastest back.

## Limitations (honest list)

* The output is LP64 and target-specific, like the C it came from. It was developed on macOS arm64. Linux should
  work except for passing a `va_list` to libc.
* No VLAs, no computed `goto` (`&&label`), no `_Generic`, no
  GNU statement expressions, no wide string literals, no `long double` beyond `double`.
* Function pointers passed *to* C code (`qsort` comparators) rely on Mojo thin functions using the C calling
  convention. Calls through function pointers that pass structs by value can be miscompiled by Mojo 1.2 at `-O3`
  (see docs/mojo-stack-escape-bug.md).
* Extension hooks for other front ends (used by cpp-to-mojo): `Translator.lowerer_class`, `Translator.module_name()`,
  `Translator.extra_global_fields()/extra_global_init()`, `ctypes.use_parser()`.
* Globals cost a registry lookup (about 10 ns) on entry to each function that uses them. Hot small functions that
  touch globals are the main remaining performance gap; this is an `optimize` target.
* Single-threaded semantics for globals and the shadow stack (one per process).
* Readability: the output is faithful first. It is verbose where C's semantics demand it (`c_div`, explicit
  conversions, `CPtr`). Turning faithful code into idiomatic Mojo (Lists, Spans, owned types) is agent work.

## Licence

MIT. The example libraries keep their own licences (BSD-3 kissfft, MIT cJSON, zlib tinyexpr, public-domain
crypto-algorithms, BSD-2 lz4), and their licence files are vendored next to the sources.
