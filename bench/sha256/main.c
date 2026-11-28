#include <stdio.h>
#include <stdlib.h>
#include "sha256.h"
int main(void) {
  size_t n = 1 << 20;
  BYTE *buf = malloc(n);
  for (size_t i = 0; i < n; i++) buf[i] = (BYTE)(i * 131 + 7);
  BYTE out[32];
  SHA256_CTX ctx;
  sha256_init(&ctx);
  for (int r = 0; r < 64; r++) sha256_update(&ctx, buf, n);   /* 64 MB */
  sha256_final(&ctx, out);
  for (int i = 0; i < 32; i++) printf("%02x", out[i]);
  printf("\n");
  free(buf);
  return 0;
}
