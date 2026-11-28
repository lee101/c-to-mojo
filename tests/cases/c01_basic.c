#include <stdio.h>
int add(int a, int b) { return a + b; }
int fact(int n) { return n <= 1 ? 1 : n * fact(n - 1); }
int main(void) {
  int x = 7, y = -3;
  printf("%d %d %d %d\n", add(x, y), x / y, x % y, -7 / 2);
  printf("%d %d\n", -7 % 2, fact(10));
  unsigned u = 4000000000u;
  u += 500000000u;
  printf("%u %d\n", u, (int)(u >> 3));
  long l = 1L << 40;
  printf("%ld\n", l + 3);
  double d = 1.0 / 3.0;
  float f = 2.5f;
  printf("%.6f %.2f %d\n", d, f * 2, (int)(f * 3.3));
  char c = 'A';
  c += 2;
  printf("%c %d\n", c, c);
  return 3;
}
