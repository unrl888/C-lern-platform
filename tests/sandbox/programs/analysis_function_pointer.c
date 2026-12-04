#include <stdio.h>

static int add(int a, int b) {
    return a + b;
}

static int apply(int (*operation)(int, int), int a, int b) {
    return operation(a, b);
}

int main(void) {
    int (*chosen)(int, int) = add;
    printf("%d\n", apply(chosen, 1, 2));
    return 0;
}
