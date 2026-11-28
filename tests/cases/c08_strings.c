#include <stdio.h>
#include <ctype.h>
#include <string.h>
static int count_words(const char *s) {
  int n = 0, in = 0;
  for (; *s; s++) {
    if (isspace((unsigned char)*s)) in = 0;
    else if (!in) { in = 1; n++; }
  }
  return n;
}
static void upcase(char *s) { while (*s) { *s = (char)toupper((unsigned char)*s); s++; } }
static unsigned hash(const char *s) { unsigned h = 5381; int c; while ((c = *s++)) h = h * 33 + (unsigned)c; return h; }
int main(void) {
  char text[] = "the quick  brown fox\tjumps";
  printf("%d\n", count_words(text));
  upcase(text);
  printf("%s\n", text);
  printf("%u\n", hash("hello"));
  char out[64];
  snprintf(out, sizeof out, "%s-%d", "x", 42);
  puts(out);
  const char *p = strchr(text, 'Q');
  printf("%ld\n", p ? (long)(p - text) : -1L);
  return 0;
}
