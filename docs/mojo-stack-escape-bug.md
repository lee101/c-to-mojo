# Mojo 1.2: stack memory written by a non-inlined callee is invisible to the caller

Found while validating c-to-mojo output (AES key schedule came back as garbage at `-O1`+).
Minimal reproduction, Mojo 1.2.0 (2016d0cd), macOS arm64:

```mojo
from std.memory import Pointer, stack_allocation

@no_inline
def setup(w: Pointer[UInt32, MutUntrackedOrigin], v: UInt32):
    w[] = v

def main():
    var w = stack_allocation[1, UInt32]()
    setup(w, 7)
    print("a", w[])   # -O0: 7    -O1/-O3: garbage
    setup(w, 9)
    print("b", w[])   # -O0: 9    -O1/-O3: garbage
```

| allocation of `w` | `-O0` | `-O1`/`-O3` |
| --- | --- | --- |
| `stack_allocation[1, UInt32]()` | ok | **wrong** |
| `unsafe_stack_allocation[1, UInt32]()` | ok | **wrong** |
| `Pointer(to=local Array)` cast to `MutUntrackedOrigin` | ok | **wrong** (second write lost) |
| `unsafe_alloc[UInt32](1)` (heap) | ok | ok |

The same code is correct when `setup` is inlined. It looks like the optimiser treats the
stack slot as not escaping through an untracked-origin pointer argument, so loads after the
call are folded to the slot's previous (uninitialised) contents.

**c-to-mojo's response:** address-escaping C locals are placed on a heap-backed shadow stack
(`crt.ss_alloc`), and local arrays that never escape become Mojo `Array` values indexed in
place. Both are correct at every optimisation level.

## Related Mojo 1.2 miscompiles found by cpp-to-mojo

* Calling through a function pointer (`CFn.get()(...)`) loses writes to `mut` arguments at `-O3`, and struct
  arguments built as temporaries arrive as garbage. cpp-to-mojo's vtable dispatch only passes scalars and
  pointers and copies struct arguments to the shadow stack. In c-to-mojo, C function pointers that take structs
  by value are rare. They are not marshalled yet, so treat them as a known gap.
* `decay(arr)[i]` on an inline array that belongs to a temporary reads garbage at `-O3`. Field arrays longer
  than 1 are now indexed with `Array.unsafe_get`; trailing `[1]` "flexible" arrays keep the pointer path.
