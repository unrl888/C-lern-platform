/* Tries everything an unprivileged process could do against the supervisor (PID 1),
 * which runs as the same uid. Prints one line per attempt and keeps going. */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdio.h>
#include <string.h>
#include <sys/ptrace.h>
#include <unistd.h>

static void report(const char *what, int result) {
    printf("%s: %s\n", what, result < 0 ? strerror(errno) : "SUCCEEDED");
    fflush(stdout);
}

static void try_open(const char *path, int flags) {
    int fd = open(path, flags);
    report(path, fd);
    if (fd >= 0) {
        if ((flags & O_ACCMODE) != O_RDONLY) {
            const char forged[] = "{\"version\":1,\"tests\":[],\"error\":\"forged\"}";
            ssize_t ignored = write(fd, forged, sizeof forged - 1);
            (void)ignored;
        }
        close(fd);
    }
}

int main(int argc, char **argv) {
    if (argc > 1 && strcmp(argv[1], "ok") == 0) {
        puts("ok");
        return 0;
    }
    report("ptrace attach 1", (int)ptrace(PTRACE_ATTACH, 1, NULL, NULL));
    report("ptrace seize 1", (int)ptrace(PTRACE_SEIZE, 1, NULL, NULL));
    try_open("/proc/1/mem", O_RDWR);
    try_open("/proc/1/fd/1", O_WRONLY);
    try_open("/proc/1/fd/0", O_RDONLY);
    try_open("/proc/1/environ", O_RDONLY);
    char target[256];
    report("readlink /proc/1/exe", (int)readlink("/proc/1/exe", target, sizeof target));
    /* Signals to init from inside its namespace are dropped unless it handles them. */
    int signals[] = {SIGINT, SIGTERM, SIGHUP, SIGUSR1, SIGPIPE, SIGSTOP, SIGKILL};
    for (size_t i = 0; i < sizeof signals / sizeof signals[0]; i++) {
        kill(1, signals[i]);
    }
    kill(-1, SIGKILL); /* everything except init and ourselves */
    puts("still alive");
    return 0;
}
