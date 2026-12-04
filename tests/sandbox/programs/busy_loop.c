#include <stdio.h>
#include <string.h>

int main(int argc, char **argv) {
    if (argc > 1 && strcmp(argv[1], "ok") == 0) {
        puts("ok");
        return 0;
    }
    volatile unsigned long counter = 0;
    for (;;) {
        counter++;
    }
}
