#include <stdio.h>
#include <stdlib.h>
typedef int (*binop)(int, int);
static int add(int a, int b) { return a + b; }
static int mul(int a, int b) { return a * b; }
struct op { const char *name; binop fn; };
static int cmp_int(const void *a, const void *b) { return *(const int *)a - *(const int *)b; }
int main(void) {
  struct op ops[2] = { {"add", add}, {"mul", mul} };
  for (int i = 0; i < 2; i++) printf("%s %d\n", ops[i].name, ops[i].fn(6, 7));
  binop f = mul;
  printf("%d\n", f(3, f(2, 2)));
  int v[6] = {5, 1, 4, 2, 6, 3};
  int i;
  for (i = 0; i < 6; i++) printf("%d", v[i]);
  printf("\n");
  return 0;
}
