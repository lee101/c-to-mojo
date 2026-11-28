/* c-to-mojo example driver: parse, query, modify and print JSON. */
#include <stdio.h>
#include <stdlib.h>
#include "cJSON.h"

int main(void) {
  const char *text = "{\"name\":\"avatar\",\"fps\":30,\"blend\":[0.1,0.25,1e-3,-2],\"meta\":{\"ok\":true,\"tags\":[\"a\",\"b\"]},\"nul\":null}";
  cJSON *root = cJSON_Parse(text);
  if (!root) { printf("parse error\n"); return 1; }
  cJSON *name = cJSON_GetObjectItemCaseSensitive(root, "name");
  cJSON *fps = cJSON_GetObjectItemCaseSensitive(root, "fps");
  cJSON *blend = cJSON_GetObjectItemCaseSensitive(root, "blend");
  printf("name=%s fps=%d blend_n=%d\n", name->valuestring, fps->valueint, cJSON_GetArraySize(blend));
  double sum = 0;
  cJSON *it;
  cJSON_ArrayForEach(it, blend) sum += it->valuedouble;
  printf("sum=%.4f\n", sum);
  cJSON_AddNumberToObject(root, "frames", 120);
  cJSON_AddItemToArray(blend, cJSON_CreateNumber(0.5));
  cJSON_ReplaceItemInObject(root, "fps", cJSON_CreateNumber(60));
  char *out = cJSON_PrintUnformatted(root);
  printf("%s\n", out);
  free(out);
  out = cJSON_Print(root);
  printf("%s\n", out);
  free(out);
  cJSON *bad = cJSON_Parse("{\"a\": [1, 2,}");
  printf("bad=%s\n", bad ? "parsed" : "null");
  cJSON_Delete(root);
  return 0;
}
