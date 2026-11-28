/* agent-pass demo: bit-fields are unsupported by the translator, so `pack` and `unpack`
   are stubbed; the agent pass hand-ports them and the runtime diff verifies the result. */
#include <stdio.h>
struct flags { unsigned mode : 3; unsigned dirty : 1; unsigned count : 12; };
static unsigned pack(unsigned mode, unsigned dirty, unsigned count) {
  struct flags f; f.mode = mode; f.dirty = dirty; f.count = count;
  return f.mode | (f.dirty << 3) | (f.count << 4);
}
static unsigned unpack_count(unsigned v) { struct flags f; f.count = (v >> 4) & 0xFFF; return f.count; }
int main(void) {
  unsigned total = 0;
  for (unsigned i = 0; i < 20; i++) { unsigned v = pack(i & 7, i & 1, i * 300); total += v ^ unpack_count(v); printf("%u ", v); }
  printf("\n%u %zu\n", total, sizeof(struct flags));
  return 0;
}
