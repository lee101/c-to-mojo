/* c-to-mojo example driver: complex and real FFTs, round trips, a power spectrum. */
#include <stdio.h>
#include <math.h>
#include <stdlib.h>
#include "kiss_fft.h"
#include "kiss_fftr.h"

int main(void) {
  int sizes[4] = {8, 60, 256, 1024};
  for (int s = 0; s < 4; s++) {
    int n = sizes[s];
    kiss_fft_cfg cfg = kiss_fft_alloc(n, 0, NULL, NULL);
    kiss_fft_cfg icfg = kiss_fft_alloc(n, 1, NULL, NULL);
    kiss_fft_cpx *in = malloc(sizeof(kiss_fft_cpx) * n);
    kiss_fft_cpx *out = malloc(sizeof(kiss_fft_cpx) * n);
    kiss_fft_cpx *back = malloc(sizeof(kiss_fft_cpx) * n);
    for (int i = 0; i < n; i++) { in[i].r = (float)sin(0.1 * i) + 0.25f * (float)(i % 7); in[i].i = (float)cos(0.05 * i); }
    kiss_fft(cfg, in, out);
    kiss_fft(icfg, out, back);
    double err = 0, energy = 0;
    for (int i = 0; i < n; i++) {
      err = fmax(err, fabs(back[i].r / n - in[i].r) + fabs(back[i].i / n - in[i].i));
      energy += out[i].r * out[i].r + out[i].i * out[i].i;
    }
    printf("n=%d out0=(%.4f,%.4f) out1=(%.4f,%.4f) energy=%.6g roundtrip_err<1e-3:%d\n", n, out[0].r, out[0].i, out[1].r, out[1].i, energy, err < 1e-3);
    free(in); free(out); free(back); kiss_fft_free(cfg); kiss_fft_free(icfg);
  }
  /* real FFT of a 440 Hz tone at 16 kHz: peak bin */
  int n = 512;
  kiss_fftr_cfg rc = kiss_fftr_alloc(n, 0, NULL, NULL);
  kiss_fft_scalar *x = malloc(sizeof(kiss_fft_scalar) * n);
  kiss_fft_cpx *X = malloc(sizeof(kiss_fft_cpx) * (n / 2 + 1));
  for (int i = 0; i < n; i++) x[i] = (float)sin(2 * 3.14159265 * 440.0 * i / 16000.0);
  kiss_fftr(rc, x, X);
  int peak = 0; float best = 0;
  for (int k = 0; k <= n / 2; k++) { float p = X[k].r * X[k].r + X[k].i * X[k].i; if (p > best) { best = p; peak = k; } }
  printf("peak bin %d (%.1f Hz) power %.1f\n", peak, peak * 16000.0 / n, best);
  free(x); free(X); kiss_fftr_free(rc);
  return 0;
}
