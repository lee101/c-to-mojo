#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "cJSON.h"
int main(void) {
  /* build a document, print it, parse it back, many times */
  long total = 0;
  for (int r = 0; r < 300; r++) {
    cJSON *root = cJSON_CreateObject();
    cJSON *arr = cJSON_AddArrayToObject(root, "frames");
    for (int i = 0; i < 200; i++) {
      cJSON *f = cJSON_CreateObject();
      cJSON_AddNumberToObject(f, "t", i * 0.02);
      cJSON_AddNumberToObject(f, "jawOpen", (i % 17) / 17.0);
      cJSON_AddStringToObject(f, "viseme", (i % 3) ? "aa" : "oh");
      cJSON_AddItemToArray(arr, f);
    }
    char *s = cJSON_PrintUnformatted(root);
    cJSON *back = cJSON_Parse(s);
    total += (long)strlen(s) + cJSON_GetArraySize(cJSON_GetObjectItem(back, "frames"));
    free(s); cJSON_Delete(root); cJSON_Delete(back);
  }
  printf("%ld\n", total);
  return 0;
}
