/* c-to-mojo example driver: LZ4 compress / decompress round trips (also a benchmark). */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "lz4.h"

static unsigned checksum(const char *p, int n) { unsigned h = 2166136261u; for (int i = 0; i < n; i++) h = (h ^ (unsigned char)p[i]) * 16777619u; return h; }

int main(void) {
  int n = 1 << 20;
  char *src = malloc(n);
  /* compressible text-like data */
  const char *words[8] = {"avatar ", "mouth ", "jaw ", "blend ", "shape ", "viseme ", "frame ", "audio "};
  int pos = 0; unsigned r = 1;
  while (pos < n) { r = r * 1103515245u + 12345u; const char *w = words[(r >> 16) & 7]; int l = (int)strlen(w); if (pos + l > n) l = n - pos; memcpy(src + pos, w, l); pos += l; }
  int cap = LZ4_compressBound(n);
  char *comp = malloc(cap), *back = malloc(n);
  int total = 0;
  for (int it = 0; it < 20; it++) {
    int c = LZ4_compress_default(src, comp, n, cap);
    int d = LZ4_decompress_safe(comp, back, c, n);
    total += c;
    if (it == 0) printf("compressed %d -> %d bytes, decompressed %d, match=%d, crc=%08x\n", n, c, d, memcmp(src, back, n) == 0, checksum(comp, c));
  }
  printf("total %d version %s\n", total, LZ4_versionString());
  int bad = LZ4_decompress_safe(comp, back, 100, n);
  printf("truncated input -> %d\n", bad < 0 ? -1 : bad);
  free(src); free(comp); free(back);
  return 0;
}
