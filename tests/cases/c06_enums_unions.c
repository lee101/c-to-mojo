#include <stdio.h>
#include <stdint.h>
enum color { RED, GREEN = 5, BLUE };
typedef enum { OP_ADD, OP_SUB } op_t;
union bits { float f; uint32_t u; unsigned char b[4]; };
static int apply(op_t op, int a, int b) { return op == OP_ADD ? a + b : a - b; }
int main(void) {
  enum color c = BLUE;
  printf("%d %d %d\n", RED, GREEN, c);
  printf("%d %d\n", apply(OP_ADD, 3, 4), apply(OP_SUB, 3, 4));
  union bits x;
  x.f = 1.0f;
  printf("%08x %u\n", x.u, (unsigned)x.b[3]);
  uint8_t small = 250;
  small += 10;
  int16_t s16 = (int16_t)40000;
  uint64_t big = UINT64_MAX;
  printf("%u %d %llu\n", small, s16, (unsigned long long)big);
  return 0;
}
