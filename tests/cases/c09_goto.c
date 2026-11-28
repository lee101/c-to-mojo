#include <stdio.h>
#include <stdlib.h>
static int parse(const char *s, int *out) {
  int v = 0;
  int *buf = malloc(16);
  if (!s) goto fail;
  for (; *s; s++) {
    switch (*s) {
      case ' ': continue;
      case ';': goto done;
      default:
        if (*s < '0' || *s > '9') goto fail;
        v = v * 10 + (*s - '0');
    }
  }
done:
  *out = v;
  free(buf);
  return 1;
fail:
  free(buf);
  return 0;
}
static int find(int m[3][3], int t) {
  int found = -1;
  for (int i = 0; i < 3; i++)
    for (int j = 0; j < 3; j++)
      if (m[i][j] == t) { found = i * 3 + j; goto out; }
out:
  return found;
}
int main(void) {
  int v = 0;
  printf("%d ", parse("12 34", &v)); printf("%d\n", v);
  printf("%d ", parse("56;78", &v)); printf("%d\n", v);
  printf("%d\n", parse("9x", &v));
  int m[3][3] = {{1, 2, 3}, {4, 5, 6}, {7, 8, 9}};
  printf("%d %d\n", find(m, 6), find(m, 10));
  int total = 0;
  for (int i = 0; i < 10; i++) {
    switch (i % 4) {
      case 0: if (i > 6) break; total += 1;
      case 1: total += 10; break;
      case 2: continue;
      default: total += 100;
    }
    total += 1000;
  }
  printf("%d\n", total);
  return 0;
}
