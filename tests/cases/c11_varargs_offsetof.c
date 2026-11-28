#include <stdio.h>
#include <stdarg.h>
#include <stddef.h>
struct rec { char tag; double value; int ids[3]; struct { short a, b; } pair; };
static int sum_ints(int n, ...) {
  va_list ap; va_start(ap, n);
  int s = 0;
  for (int i = 0; i < n; i++) s += va_arg(ap, int);
  va_end(ap);
  return s;
}
static double mix(const char *spec, ...) {
  va_list ap; va_start(ap, spec);
  double acc = 0;
  for (const char *p = spec; *p; p++) {
    if (*p == 'i') acc += va_arg(ap, int);
    else if (*p == 'd') acc += va_arg(ap, double);
    else if (*p == 'l') acc += (double)va_arg(ap, long);
    else if (*p == 's') acc += (double)(*va_arg(ap, const char *));
  }
  va_end(ap);
  return acc;
}
static int my_printf(const char *fmt, ...) {
  char buf[128];
  va_list ap; va_start(ap, fmt);
  int n = vsnprintf(buf, sizeof buf, fmt, ap);
  va_end(ap);
  fputs(buf, stdout);
  return n;
}
int main(void) {
  printf("%d %d %d\n", sum_ints(0), sum_ints(3, 1, 2, 3), sum_ints(5, -1, -2, 10, 20, 30));
  printf("%.2f\n", mix("idls", 2, 0.5, 100L, "A"));
  int n = my_printf("hello %s %d %.3f %c\n", "world", 42, 3.14159, 'x');
  printf("%d\n", n);
  printf("%zu %zu %zu %zu\n", offsetof(struct rec, value), offsetof(struct rec, ids), offsetof(struct rec, pair), offsetof(struct rec, pair.b));
  return 0;
}
