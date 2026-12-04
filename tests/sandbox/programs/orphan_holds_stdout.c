/* The parent exits at once; a detached child keeps stdout open and runs forever. */
#include <stdio.h>
#include <string.h>
#include <unistd.h>

int main(int argc, char **argv) {
    if (argc > 1 && strcmp(argv[1], "ok") == 0) {
        puts("ok");
        return 0;
    }
    fflush(stdout);
    if (fork() == 0) {
        setsid();
        for (;;) {
            sleep(100);
        }
    }
    puts("parent done");
    return 0;
}
