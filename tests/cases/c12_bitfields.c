#include <stdio.h>
struct flags { unsigned mode : 3; unsigned dirty : 1; unsigned count : 12; int delta : 5; unsigned char tag; };
struct hdr { unsigned short version : 4, kind : 4, len : 8; unsigned id; };
int main(void) {
  struct flags f = {5, 1, 4000, -7, 9};
  printf("%u %u %u %d %u %zu\n", f.mode, f.dirty, f.count, f.delta, f.tag, sizeof f);
  f.mode += 4; f.count++; f.delta = 15; f.dirty = 0; f.tag = 200;
  printf("%u %u %u %d %u\n", f.mode, f.dirty, f.count, f.delta, f.tag);
  struct hdr h; h.version = 3; h.kind = 12; h.len = 255; h.id = 77;
  struct hdr *p = &h;
  p->len >>= 2; p->kind ^= 5;
  unsigned short raw; __builtin_memcpy(&raw, &h, 2);
  printf("%u %u %u %u raw=%04x %zu\n", h.version, h.kind, h.len, h.id, raw, sizeof h);
  return 0;
}
