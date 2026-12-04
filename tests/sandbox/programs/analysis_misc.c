#include <stdio.h>
#define HEADER "stdlib.h"
#include HEADER
/* #define COMMENTED_OUT 1
   #include <math.h> */
// #include <string.h>

struct pair { int a; int b; };

static int first(struct pair p) {
    return p.a;
}

int main(void) {
    int i = 0, j = 0;
    int *heap = malloc(sizeof *heap);
again:
    i++, j += 2;
    if (i < 3) {
        goto again;
    }
    int value = first((struct pair){i, j});
    free(heap);
    printf("%d %d %s\n", value, ~j, "/* not a comment */");
    return 0;
}
