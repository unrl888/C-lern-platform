/* Prints who PID 1 and this program are: command line, ids, capabilities. */
#define _GNU_SOURCE
#include <stdio.h>
#include <string.h>
#include <unistd.h>

static void print_cmdline(void) {
    FILE *file = fopen("/proc/1/cmdline", "rb");
    if (file == NULL) {
        perror("/proc/1/cmdline");
        return;
    }
    printf("1 cmdline:");
    char buffer[4096];
    size_t length = fread(buffer, 1, sizeof buffer, file);
    fclose(file);
    for (size_t start = 0; start < length; start += strlen(buffer + start) + 1) {
        printf(" %s", buffer + start);
    }
    printf("\n");
}

static void print_status(const char *who, const char *path) {
    static const char *const keys[] = {"Uid:",   "Gid:",   "Groups:", "CapInh:",     "CapPrm:",
                                       "CapEff:", "CapBnd:", "CapAmb:", "NoNewPrivs:", "Seccomp:"};
    FILE *file = fopen(path, "r");
    if (file == NULL) {
        perror(path);
        return;
    }
    char line[512];
    while (fgets(line, sizeof line, file) != NULL) {
        for (size_t i = 0; i < sizeof keys / sizeof keys[0]; i++) {
            if (strncmp(line, keys[i], strlen(keys[i])) == 0) {
                printf("%s %s", who, line);
            }
        }
    }
    fclose(file);
}

int main(void) {
    print_cmdline();
    print_status("1", "/proc/1/status");
    print_status("self", "/proc/self/status");
    printf("self ppid: %d\n", (int)getppid());
    printf("self pgid==pid: %d\n", getpgid(0) == getpid());
    printf("self sid==pid: %d\n", getsid(0) == getpid());
    return 0;
}
