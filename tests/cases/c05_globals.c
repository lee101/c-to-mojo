#include <stdio.h>
static int counter = 10;
int table[4] = {1, 2, 4, 8};
static const int LIMIT = 3;
static const char *greeting = "hi";
struct cfg { int a; double b; } config = {7, 2.5};
static int next_id(void) { static int id = 100; return id++; }
static void bump(int *p) { (*p)++; }
int main(void) {
  counter += table[2];
  bump(&counter);
  bump(&table[0]);
  printf("%d %d %d %s\n", counter, table[0], LIMIT, greeting);
  printf("%d %d %d\n", next_id(), next_id(), next_id());
  config.a *= 2;
  printf("%d %.1f\n", config.a, config.b);
  return 0;
}
