#include <stdio.h>
static const char *name(int d) {
  switch (d) {
    case 0: return "zero";
    case 1: case 2: return "small";
    default: return "big";
  }
}
static int classify(int c) {
  int r = 0;
  switch (c) {
    case 'a': r += 1;
    case 'b': r += 10; break;
    case 'c': r = 100; break;
    default: r = -1;
  }
  return r;
}
int main(void) {
  for (int i = 0; i < 4; i++) printf("%s ", name(i));
  printf("\n%d %d %d %d\n", classify('a'), classify('b'), classify('c'), classify('z'));
  int i = 0, s = 0;
  do { i++; if (i % 2) continue; s += i; } while (i < 10);
  printf("%d\n", s);
  int n = 0;
  while (1) { if (++n > 5) break; }
  printf("%d\n", n);
  for (int j = 10, k = 0; j > k; j -= 2, k++) s += j * k;
  printf("%d\n", s);
  int x = 5;
  int y = x++ + ++x;
  printf("%d %d\n", x, y);
  int cnt = 0;
  for (int a2 = 0; a2 < 3; a2++)
    for (int b2 = 0; b2 < 3; b2++) {
      if (b2 == a2) continue;
      cnt++;
    }
  printf("%d\n", cnt);
  return 0;
}
