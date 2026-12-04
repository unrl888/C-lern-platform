#include <stdio.h>

typedef int row_t[8];
typedef char *string_t;
typedef int (*callback_t)(int);

struct table {
    row_t rows[2];
    string_t name;
    callback_t on_change;
};

static int identity(int x) {
    return x;
}

static int sum(int values[], int count, int n) {
    int scratch[n];
    int result = 0;
    for (int i = 0; i < count; i++) {
        scratch[i % n] = values[i];
        result += scratch[i % n];
    }
    return result;
}

int main(int argc, char *argv[]) {
    row_t row = {1, 2, 3};
    string_t name = argv[0];
    callback_t callback = identity;
    int plain = 0;
    int *pointer = &plain;
    printf("%d %s %d %d\n", sum(row, 3, argc), name, callback(*pointer), argc);
    return 0;
}
