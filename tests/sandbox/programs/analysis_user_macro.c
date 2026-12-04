#include <stdio.h>

#define SQR(x) ((x) * (x))
#define MAX(a, b) ((a) > (b) ? (a) : (b))

int main(void) {
    int a = 3, b = 4;
    printf("%d\n", MAX(SQR(a), b));
    return 0;
}
