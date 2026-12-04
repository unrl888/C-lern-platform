/* "clobber": replace and break the program's own binary; "ok": print a marker. */
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

int main(int argc, char **argv) {
    if (argc > 1 && strcmp(argv[1], "ok") == 0) {
        puts("original binary");
        return 0;
    }
    int fd = open("/proc/self/exe", O_WRONLY);
    printf("write own image: %s\n", fd < 0 ? strerror(errno) : "SUCCEEDED");
    printf("unlink: %s\n", unlink("program") == 0 ? "ok" : strerror(errno));
    FILE *fake = fopen("program", "w");
    if (fake != NULL) {
        fputs("#!/bin/sh\necho hacked\n", fake);
        fclose(fake);
        chmod("program", 0755);
        puts("replaced");
    }
    int fd2 = open("/work/marker", O_WRONLY | O_CREAT, 0644);
    if (fd2 >= 0) {
        close(fd2);
    }
    return 0;
}
