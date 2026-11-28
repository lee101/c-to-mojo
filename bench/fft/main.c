#include <stdio.h>
#include <stdlib.h>
#include <math.h>
#include "kiss_fft.h"
int main(void) {
  int n = 1024;
  kiss_fft_cfg cfg = kiss_fft_alloc(n, 0, NULL, NULL);
  kiss_fft_cpx *in = malloc(sizeof(kiss_fft_cpx) * n), *out = malloc(sizeof(kiss_fft_cpx) * n);
  for (int i = 0; i < n; i++) { in[i].r = (float)sin(i * 0.01); in[i].i = 0; }
  double acc = 0;
  for (int r = 0; r < 20000; r++) { in[r % n].i = (float)r * 1e-4f; kiss_fft(cfg, in, out); acc += out[r % n].r; }
  printf("%.3g\n", acc);
  free(in); free(out); kiss_fft_free(cfg);
  return 0;
}
