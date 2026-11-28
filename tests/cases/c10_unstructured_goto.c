#include <stdio.h>
/* jumps into a loop body and backwards across blocks (LZ4-style), plus a goto-based loop */
static int scan(const int *v, int n, int resume) {
  int i = 0, acc = 0;
  if (resume) { i = 2; goto mid; }
  for (;;) {
    if (i >= n) break;
    acc += v[i];
mid:
    acc += 100;
    if (v[i] < 0) goto neg;
    i++;
    continue;
neg:
    acc -= 1000;
    i++;
  }
  return acc;
}
static int count_down(int k) {
  int steps = 0;
again:
  if (k <= 0) return steps;
  k -= (k % 3 == 0) ? 2 : 1;
  steps++;
  goto again;
}
static int classify(int x) {
  switch (x) {
    case 0: goto zero;
    case 1: x += 5;
    case 2: x *= 2; goto done;
    default: break;
  }
  x = -x;
  goto done;
zero:
  x = 42;
done:
  return x;
}
int main(void) {
  int v[6] = {1, 2, -3, 4, -5, 6};
  printf("%d %d\n", scan(v, 6, 0), scan(v, 6, 1));
  printf("%d %d %d\n", count_down(10), count_down(1), count_down(0));
  printf("%d %d %d %d\n", classify(0), classify(1), classify(2), classify(7));
  int t = 0, k = 0;
loop:
  t += k * k;
  if (++k < 5) goto loop;
  printf("%d (t, k = %d, %d)\n", t, t, k);
  return 0;
}
