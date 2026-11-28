#include <stdio.h>
#include <stdlib.h>
typedef struct { float x, y; } vec2;
typedef struct node { int value; struct node *next; } node;
struct rect { vec2 min, max; int tag[3]; };
static vec2 vadd(vec2 a, vec2 b) { vec2 r = { a.x + b.x, a.y + b.y }; return r; }
static node *push(node *head, int v) { node *n = malloc(sizeof *n); n->value = v; n->next = head; return n; }
static float area(const struct rect *r) { return (r->max.x - r->min.x) * (r->max.y - r->min.y); }
int main(void) {
  vec2 a = {1.5f, 2.0f}, b = {0.5f, -1.0f};
  vec2 c = vadd(a, b);
  printf("%.2f %.2f\n", c.x, c.y);
  node *list = NULL;
  for (int i = 0; i < 5; i++) list = push(list, i * 10);
  int total = 0;
  for (node *n = list; n; n = n->next) total += n->value;
  printf("total %d first %d\n", total, list->value);
  while (list) { node *nx = list->next; free(list); list = nx; }
  struct rect r = { {0, 0}, {3, 4}, {7, 8, 9} };
  r.tag[1] += 10;
  printf("area %.1f tag %d %d size %zu\n", area(&r), r.tag[1], r.tag[2], sizeof(struct rect));
  struct rect copy = r;
  copy.max.x = 10;
  printf("%.1f %.1f\n", area(&r), area(&copy));
  return 0;
}
