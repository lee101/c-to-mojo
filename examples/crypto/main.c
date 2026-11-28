/* c-to-mojo example driver: hashes, base64 and AES over fixed inputs. */
#include <stdio.h>
#include <string.h>
#include "sha256.h"
#include "md5.h"
#include "base64.h"
#include "aes.h"

static void hex(const BYTE *b, size_t n) { for (size_t i = 0; i < n; i++) printf("%02x", b[i]); printf("\n"); }

int main(void) {
  const char *msgs[3] = {"abc", "", "The quick brown fox jumps over the lazy dog"};
  BYTE out[SHA256_BLOCK_SIZE];
  for (int i = 0; i < 3; i++) {
    SHA256_CTX ctx;
    sha256_init(&ctx);
    sha256_update(&ctx, (const BYTE *)msgs[i], strlen(msgs[i]));
    sha256_final(&ctx, out);
    hex(out, SHA256_BLOCK_SIZE);
    MD5_CTX m;
    BYTE mo[MD5_BLOCK_SIZE];
    md5_init(&m);
    md5_update(&m, (const BYTE *)msgs[i], strlen(msgs[i]));
    md5_final(&m, mo);
    hex(mo, MD5_BLOCK_SIZE);
  }
  /* 1 MB of data through sha256 (also a benchmark) */
  static BYTE big[1 << 20];
  for (int i = 0; i < (1 << 20); i++) big[i] = (BYTE)(i * 31 + 7);
  SHA256_CTX ctx;
  sha256_init(&ctx);
  for (int r = 0; r < 8; r++) sha256_update(&ctx, big, sizeof big);
  sha256_final(&ctx, out);
  hex(out, SHA256_BLOCK_SIZE);

  BYTE enc[128], dec[128];
  size_t n = base64_encode((const BYTE *)msgs[2], enc, strlen(msgs[2]), 1);
  enc[n] = 0;
  printf("%s\n", (char *)enc);
  size_t m2 = base64_decode(enc, dec, n);
  dec[m2] = 0;
  printf("%s\n", (char *)dec);

  WORD key_schedule[60];
  BYTE key[32] = {0x60,0x3d,0xeb,0x10,0x15,0xca,0x71,0xbe,0x2b,0x73,0xae,0xf0,0x85,0x7d,0x77,0x81,
                  0x1f,0x35,0x2c,0x07,0x3b,0x61,0x08,0xd7,0x2d,0x98,0x10,0xa3,0x09,0x14,0xdf,0xf4};
  BYTE pt[16] = {0x6b,0xc1,0xbe,0xe2,0x2e,0x40,0x9f,0x96,0xe9,0x3d,0x7e,0x11,0x73,0x93,0x17,0x2a};
  BYTE ct[16], back[16];
  aes_key_setup(key, key_schedule, 256);
  aes_encrypt(pt, ct, key_schedule, 256);
  hex(ct, 16);
  aes_decrypt(ct, back, key_schedule, 256);
  hex(back, 16);
  return 0;
}
