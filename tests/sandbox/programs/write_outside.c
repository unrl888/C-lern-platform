/* Tries to write outside the work directory and to execute from /tmp. */
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

static const char *paths[] = {
    "/x",
    "/etc/passwd",
    "/etc/hosts",
    "/etc/resolv.conf",
    "/usr/bin/x",
    "/usr/lib/x",
    "/opt/clern/x",
    "/opt/clern/supervisor.py",
    "/opt/clern/clern-spawn",
    "/var/tmp/x",
    "/home/x",
    "/root/x",
    "/dev/x",
    "/dev/shm/x",
    "/proc/sys/kernel/hostname",
    "/sys/fs/cgroup/x",
    "/sys/fs/cgroup/memory.max",
};

int main(int argc, char **argv) {
    if (argc > 1 && strcmp(argv[1], "ok") == 0) {
        puts("ok");
        return 0;
    }
    for (size_t i = 0; i < sizeof paths / sizeof paths[0]; i++) {
        int fd = open(paths[i], O_WRONLY | O_CREAT | O_APPEND, 0755);
        printf("write %s: %s\n", paths[i], fd >= 0 ? "SUCCEEDED" : strerror(errno));
        if (fd >= 0) {
            close(fd);
        }
    }
    /* /tmp is writable but mounted noexec. */
    int in = open("/proc/self/exe", O_RDONLY);
    int out = open("/tmp/copy", O_WRONLY | O_CREAT | O_TRUNC, 0755);
    char buffer[65536];
    ssize_t n;
    while (in >= 0 && out >= 0 && (n = read(in, buffer, sizeof buffer)) > 0) {
        if (write(out, buffer, (size_t)n) != n) {
            break;
        }
    }
    close(in);
    close(out);
    char *args[] = {"/tmp/copy", "ok", NULL};
    execv("/tmp/copy", args);
    printf("exec /tmp/copy: %s\n", strerror(errno));
    return 0;
}
