/* "big":   one huge file (RLIMIT_FSIZE), then many files until the tmpfs is full;
 * "fsize": one huge file without ignoring SIGXFSZ (the kernel kills us);
 * "check": report what the work directory looks like. */
#include <dirent.h>
#include <errno.h>
#include <signal.h>
#include <stdio.h>
#include <string.h>
#include <sys/statvfs.h>

static char block[1 << 20];

static long fill(const char *path, long max_mb) {
    FILE *file = fopen(path, "wb");
    if (file == NULL) {
        return -1;
    }
    long written = 0;
    while (written < max_mb && fwrite(block, 1, sizeof block, file) == sizeof block) {
        written++;
        if (fflush(file) != 0) {
            break;
        }
    }
    fclose(file);
    return written;
}

static void list(const char *path) {
    DIR *dir = opendir(path);
    if (dir == NULL) {
        printf("%s: %s\n", path, strerror(errno));
        return;
    }
    struct dirent *entry;
    while ((entry = readdir(dir)) != NULL) {
        if (strcmp(entry->d_name, ".") != 0 && strcmp(entry->d_name, "..") != 0) {
            printf("%s/%s\n", path, entry->d_name);
        }
    }
    closedir(dir);
}

int main(int argc, char **argv) {
    const char *mode = argc > 1 ? argv[1] : "big";
    memset(block, 'x', sizeof block);
    if (strcmp(mode, "check") == 0) {
        list("/work");
        list("/work/run");
        list("/tmp");
        struct statvfs info;
        statvfs("/work", &info);
        printf("free %lu of %lu blocks\n", (unsigned long)info.f_bavail,
               (unsigned long)info.f_blocks);
        return 0;
    }
    if (strcmp(mode, "fsize") == 0) {
        fill("huge.bin", 1 << 20);
        return 0;
    }
    signal(SIGXFSZ, SIG_IGN);
    long big = fill("huge.bin", 1 << 20);
    errno = 0;
    printf("huge file stopped after %ld MiB\n", big);
    long total = big, files = 0;
    char name[64];
    for (;;) {
        snprintf(name, sizeof name, "/work/junk%ld", files);
        long mb = fill(name, 4);
        if (mb <= 0) {
            printf("filling stopped: %s\n", strerror(errno));
            break;
        }
        total += mb;
        files++;
    }
    printf("wrote %ld MiB in %ld extra files\n", total, files);
    return 0;
}
