#include <stdbool.h>
#include <stddef.h>
#include <stdio.h>

typedef unsigned long long big;
typedef struct { short x; } point;

#define REAL double

static double half(float value);
static void swap(char *, char *);
int apply(int (*f)(long), int);

static double half(float value) {
    return value / 2;
}

static void swap(char *a, char *b) {
    char t = *a;
    *a = *b;
    *b = t;
}

int main(void) {
    big count = 0;
    size_t length = sizeof(long double);
    bool ready = true;
    unsigned mask = 1u;
    signed char tiny = 1;
    const unsigned char *bytes = NULL;
    REAL ratio = (float)count;
    long int wide = 2;
    int grid[2][3] = {{0}};
    point origin = {0};
    struct { long double z; } anonymous = {0};
    signed int plain = 3;
    short int small = 4;
    char a = 'a', b = 'b';
    swap(&a, &b);
    for (unsigned long i = 0; i < length; i++) {
        wide += (long)sizeof wide;
    }
    printf("%f %d %d %u %d %p %f %ld %d %d %Lf %d %d\n", half(1.0f), (int)count, ready, mask, tiny,
           (const void *)bytes, ratio, wide, grid[0][0], origin.x, anonymous.z, plain, small);
    return 0;
}
