#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <ctype.h>

struct point {
    int x;
    int y;
};

union number {
    int i;
    double d;
};

enum color { RED, GREEN };

typedef unsigned long counter_t;

int total = 0;

static int square(int value) {
    return value * value;
}

int main(void) {
    static int calls;
    struct point p = {1, 2};
    struct point *pp = &p;
    int values[4] = {0};
    char text[] = "hello";
    double ratio = 2.5;
    char letter = 'a';
    counter_t n = (counter_t)strlen(text);

    for (int i = 0; i < 4; i++) {
        values[i] = square(i);
        if (values[i] > 4) {
            break;
        }
    }
    while (n > 0) {
        n--;
        continue;
    }
    do {
        calls++;
    } while (calls < 2);
    switch (pp->x) {
    case 1:
        total += p.y;
        break;
    default:
        break;
    }
    total = isdigit(letter) ? 1 : -total;
    printf("%d %f %zu %d\n", total, ratio * 2, sizeof values, !calls);
    return 0;
}
