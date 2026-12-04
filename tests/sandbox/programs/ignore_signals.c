/* Ignores every catchable signal a supervisor might send, then spins. */
#include <signal.h>
#include <stdio.h>
#include <string.h>

int main(int argc, char **argv) {
    if (argc > 1 && strcmp(argv[1], "ok") == 0) {
        puts("ok");
        return 0;
    }
    int ignored[] = {SIGTERM, SIGXCPU, SIGINT, SIGHUP, SIGQUIT, SIGALRM, SIGUSR1, SIGVTALRM};
    for (size_t i = 0; i < sizeof ignored / sizeof ignored[0]; i++) {
        signal(ignored[i], SIG_IGN);
    }
    volatile unsigned long counter = 0;
    for (;;) {
        counter++;
    }
}
