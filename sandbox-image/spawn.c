/*
 * clern-spawn: start a program as a fresh process forked from a tiny parent.
 *
 *     clern-spawn STATUS_FD PATH ARGV0 [ARG...]
 *
 * Why this exists: the kernel folds the RSS high-water mark of the address space
 * that exec() replaces into the new program's ru_maxrss. A child forked (or
 * vforked) from the Python supervisor therefore reports at least the supervisor's
 * own RSS, which would make `max_rss_kb` and the memory limit meaningless for
 * small programs. The supervisor execs this helper instead; the helper forks the
 * real program from its own small address space and exits at once, so the
 * program is re-parented to the supervisor (PID 1 of the container), which then
 * waits for it directly and gets its exact rusage.
 *
 * Protocol on STATUS_FD (a pipe whose read end the supervisor holds):
 *   "P<pid>\n"   the program's pid, written by the helper;
 *   "E<errno>\n" written instead of exec'ing, if fork() or exec() failed.
 * The program only starts running after the helper has exited (it waits for the
 * helper's end of a sync pipe to close), so untrusted code can never kill the
 * helper before the pid has been reported. STATUS_FD is close-on-exec in the
 * program, so the supervisor sees EOF on it exactly when exec() succeeded.
 *
 * Resource limits, the environment, the working directory and file descriptors
 * 0-2 are set up by the supervisor before it execs this helper; they are
 * inherited unchanged.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>

static void report(int fd, char tag, long value) {
    char buf[32];
    int len = snprintf(buf, sizeof buf, "%c%ld\n", tag, value);
    if (len > 0) {
        ssize_t ignored = write(fd, buf, (size_t)len);
        (void)ignored;
    }
}

int main(int argc, char **argv) {
    if (argc < 4) {
        return 120;
    }
    char *end = NULL;
    long status_fd = strtol(argv[1], &end, 10);
    if (end == argv[1] || *end != '\0' || status_fd < 3 || status_fd > 1023) {
        return 121;
    }
    int fd = (int)status_fd;

    int sync_pipe[2];
    if (pipe2(sync_pipe, O_CLOEXEC) != 0) {
        report(fd, 'E', errno);
        return 122;
    }

    pid_t pid = fork();
    if (pid < 0) {
        report(fd, 'E', errno);
        return 123;
    }
    if (pid == 0) {
        close(sync_pipe[1]);
        char byte;
        while (read(sync_pipe[0], &byte, 1) < 0 && errno == EINTR) {
        }
        close(sync_pipe[0]);
        if (fcntl(fd, F_SETFD, FD_CLOEXEC) != 0) {
            report(fd, 'E', errno);
            _exit(127);
        }
        execv(argv[2], argv + 3);
        report(fd, 'E', errno);
        _exit(127);
    }

    report(fd, 'P', (long)pid);
    /* Exiting closes the write end of the sync pipe and releases the child. */
    return 0;
}
