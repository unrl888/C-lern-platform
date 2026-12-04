#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static char *duplicate(const char *text) {
    char *copy = malloc(strlen(text) + 1);
    strcpy(copy, text);
    return copy;
}

int main(void) {
    char *leaked = duplicate("never freed");
    printf("%s\n", leaked);
    leaked = NULL;
    return 0;
}
