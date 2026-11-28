/* c-to-mojo example driver: evaluate expressions with tinyexpr. */
#include <stdio.h>
#include "tinyexpr.h"

int main(void) {
  const char *exprs[6] = {"1+2*3", "sqrt(16)+2^3", "sin(pi/2)*10", "(5+5)/3", "abs(-4.5)+fac(5)", "ncr(6,2)+log10(1000)"};
  for (int i = 0; i < 6; i++) printf("%s = %.6f\n", exprs[i], te_interp(exprs[i], 0));
  double x = 0, y = 0;
  te_variable vars[] = {{"x", &x}, {"y", &y}};
  int err;
  te_expr *e = te_compile("x*x + y*3 - 1", vars, 2, &err);
  if (e) {
    for (int i = 0; i < 4; i++) { x = i; y = i * 0.5; printf("f(%d) = %.3f\n", i, te_eval(e)); }
    te_free(e);
  }
  int perr;
  te_interp("1+*2", &perr);
  printf("error at %d\n", perr);
  return 0;
}
