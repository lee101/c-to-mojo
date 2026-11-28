#include <stdio.h>
#include <stdlib.h>
#include <string.h>
static void swap(int *a, int *b) { int t = *a; *a = *b; *b = t; }
static int sum(const int *p, int n) { int s = 0; for (int i = 0; i < n; i++) s += p[i]; return s; }
static size_t my_strlen(const char *s) { const char *p = s; while (*p) p++; return (size_t)(p - s); }
int main(void) {
  int a = 1, b = 2;
  swap(&a, &b);
  printf("%d %d\n", a, b);
  int arr[5] = {5, 4, 3, 2, 1};
  printf("%d\n", sum(arr, 5));
  int *heap = malloc(10 * sizeof(int));
  for (int i = 0; i < 10; i++) heap[i] = i * i;
  int *q = heap + 3;
  printf("%d %d %ld\n", *q, q[2], (long)(q - heap));
  free(heap);
  char buf[32];
  strcpy(buf, "hello");
  strcat(buf, " world");
  printf("%s %zu %zu\n", buf, strlen(buf), my_strlen(buf));
  char *dup = strdup(buf);
  dup[0] = 'H';
  printf("%s %d\n", dup, strcmp(dup, buf) < 0);
  free(dup);
  int *np = NULL;
  if (!np) printf("null ok\n");
  return 0;
}
