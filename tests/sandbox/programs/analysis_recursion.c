#include <stdio.h>

static int is_odd(unsigned n);

static unsigned long factorial(unsigned n) {
    return n <= 1 ? 1 : n * factorial(n - 1);
}

static int is_even(unsigned n) {
    if (n == 0) {
        return 1;
    }
    return is_odd(n - 1);
}

static int is_odd(unsigned n) {
    if (n == 0) {
        return 0;
    }
    return is_even(n - 1);
}

int main(void) {
    printf("%lu %d\n", factorial(5), is_even(10));
    return 0;
}
