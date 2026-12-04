/* One sanitizer finding (or deliberate non-finding) per case, selected by argv[1].
 * Built with the judge's debug flags as `solution.c`; `regenerate.py` runs every case
 * in the sandbox and stores its stderr next to this file. A comment `@name` marks the
 * line where case `name` is expected to be reported. */
#include <limits.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

int global_array[10];
volatile int ten = 10;
volatile int zero = 0;

static int heap_overflow(void)
{
    int *p = malloc(10 * sizeof *p);
    p[ten] = 1; /* @heap_overflow */
    free(p);
    return 0;
}

static int heap_underflow(void)
{
    int *p = malloc(10 * sizeof *p);
    int v = p[zero - 1]; /* @heap_underflow */
    free(p);
    return v;
}

static int stack_buffer_overflow(void)
{
    int a[10] = {0};
    int *p = a;
    p[ten] = 1; /* @stack_buffer_overflow */
    return a[0];
}

static int stack_buffer_underflow(void)
{
    int a[10] = {0};
    int *p = a;
    return p[zero - 1]; /* @stack_buffer_underflow */
}

static int vla_overflow(void)
{
    int n = ten;
    int a[n];
    int *p = a;
    p[n] = 1; /* @vla_overflow */
    return a[0];
}

static int strcpy_overflow(void)
{
    char s[4];
    char *volatile text = "too long for it";
    strcpy(s, text); /* @strcpy_overflow */
    return s[0];
}

static int global_overflow(void)
{
    int *p = global_array;
    return p[ten]; /* @global_overflow */
}

static int use_after_free(void)
{
    int *p = malloc(sizeof *p);
    int *volatile alias = p;
    *p = 1;
    free(p);
    return *alias; /* @use_after_free */
}

static int use_after_scope(void)
{
    int *p;
    {
        int x = 5;
        p = &x;
    }
    *p = 3; /* @use_after_scope */
    return *p;
}

static int double_free(void)
{
    int *p = malloc(sizeof *p);
    int *volatile alias = p;
    free(p);
    free(alias); /* @double_free */
    return 0;
}

static int bad_free(void)
{
    int *p = malloc(4 * sizeof *p);
    free(p + ten / 5); /* @bad_free */
    return 0;
}

static char *duplicate(const char *s)
{
    char *copy = malloc(strlen(s) + 1); /* @leak */
    strcpy(copy, s);
    return copy;
}

static int leak(void)
{
    char *s = duplicate("hello");
    printf("%s\n", s);
    s = NULL;
    return 0;
}

static int leak_exit_3(void)
{
    char *s = malloc(32); /* @leak_exit_3 */
    s[0] = 'x';
    printf("buffered");
    return 3;
}

static int null_load(void)
{
    int *volatile p = NULL;
    return *p; /* @null_load */
}

static int null_member(void)
{
    struct point { int x, y; } *volatile p = NULL;
    return p->y; /* @null_member */
}

static int null_strlen(void)
{
    char *volatile s = NULL;
    return (int)strlen(s); /* @null_strlen */
}

static int null_index(void)
{
    int *volatile p = NULL;
    p[ten] = 1; /* @null_index */
    return 0;
}

static int scanf_int(void)
{
    int n = zero;
    int *volatile target = (int *)(long)n;
    scanf("%d", target); /* @scanf_int */
    return n;
}

static int wild_pointer(void)
{
    int *volatile p = (int *)0x12345678;
    *p = 1; /* @wild_pointer */
    return 0;
}

static int recurse(int depth)
{ /* @stack_overflow */
    volatile char frame[256];
    frame[0] = (char)depth;
    return recurse(depth + 1) + frame[0];
}

static int stack_overflow(void)
{
    return recurse(zero);
}

static int signed_overflow(void)
{
    int x = INT_MAX - zero;
    return x + 1; /* @signed_overflow */
}

static int multiply_overflow(void)
{
    int x = 100000 + zero;
    return x * x; /* @multiply_overflow */
}

static int negate_overflow(void)
{
    int x = INT_MIN + zero;
    return -x; /* @negate_overflow */
}

static int divide_overflow(void)
{
    int x = INT_MIN + zero;
    return x / (zero - 1); /* @divide_overflow */
}

static int divide_by_zero(void)
{
    return 1 / zero; /* @divide_by_zero */
}

static int modulo_by_zero(void)
{
    return 7 % zero; /* @modulo_by_zero */
}

static int shift_too_far(void)
{
    int n = 40 + zero;
    return 1 << n; /* @shift_too_far */
}

static int shift_negative_exponent(void)
{
    int n = -1 + zero;
    return 1 << n; /* @shift_negative_exponent */
}

static int shift_negative_value(void)
{
    int v = -1 + zero;
    return v << 1; /* @shift_negative_value */
}

static int index_out_of_bounds(void)
{
    int a[10] = {0};
    return a[ten]; /* @index_out_of_bounds */
}

static int vla_bound(void)
{
    int n = zero;
    int a[n]; /* @vla_bound */
    return (int)sizeof a;
}

static int bool_load(void)
{
    unsigned char raw = (unsigned char)(2 + zero);
    bool b;
    memcpy(&b, &raw, 1);
    return b ? 1 : 0; /* @bool_load */
}

static int memcpy_overlap(void)
{
    char s[16] = "abcdefgh";
    memcpy(s + 1, s, 8 + zero); /* @memcpy_overlap */
    return s[0];
}

static int huge_malloc(void)
{
    size_t size = (size_t)1 << 42;
    char *p = malloc(size + (size_t)zero);
    printf("%s\n", p == NULL ? "null" : "not null");
    free(p);
    return 0;
}

static int abort_now(void)
{
    abort();
}

static int fake_report(void)
{
    fprintf(stderr, "==1==ERROR: AddressSanitizer: heap-buffer-overflow on address 0x1\n");
    fprintf(stderr, "solution.c:1:1: runtime error: signed integer overflow: fake\n");
    return 1;
}

static int exit_86(void)
{
    printf("no report\n");
    return 86;
}

static int clean(void)
{
    int *p = malloc(10 * sizeof *p);
    for (int i = 0; i < 10; i++) {
        p[i] = i;
    }
    printf("%d\n", p[9]);
    free(p);
    return 0;
}

int main(int argc, char **argv)
{
    static const struct {
        const char *name;
        int (*run)(void);
    } cases[] = {
        {"heap_overflow", heap_overflow},
        {"heap_underflow", heap_underflow},
        {"stack_buffer_overflow", stack_buffer_overflow},
        {"stack_buffer_underflow", stack_buffer_underflow},
        {"vla_overflow", vla_overflow},
        {"strcpy_overflow", strcpy_overflow},
        {"global_overflow", global_overflow},
        {"use_after_free", use_after_free},
        {"use_after_scope", use_after_scope},
        {"double_free", double_free},
        {"bad_free", bad_free},
        {"leak", leak},
        {"leak_exit_3", leak_exit_3},
        {"null_load", null_load},
        {"null_member", null_member},
        {"null_strlen", null_strlen},
        {"null_index", null_index},
        {"scanf_int", scanf_int},
        {"wild_pointer", wild_pointer},
        {"stack_overflow", stack_overflow},
        {"signed_overflow", signed_overflow},
        {"multiply_overflow", multiply_overflow},
        {"negate_overflow", negate_overflow},
        {"divide_overflow", divide_overflow},
        {"divide_by_zero", divide_by_zero},
        {"modulo_by_zero", modulo_by_zero},
        {"shift_too_far", shift_too_far},
        {"shift_negative_exponent", shift_negative_exponent},
        {"shift_negative_value", shift_negative_value},
        {"index_out_of_bounds", index_out_of_bounds},
        {"vla_bound", vla_bound},
        {"bool_load", bool_load},
        {"memcpy_overlap", memcpy_overlap},
        {"huge_malloc", huge_malloc},
        {"abort_now", abort_now},
        {"fake_report", fake_report},
        {"exit_86", exit_86},
        {"clean", clean},
    };
    if (argc < 2) {
        return 2;
    }
    for (size_t i = 0; i < sizeof cases / sizeof cases[0]; i++) {
        if (strcmp(argv[1], cases[i].name) == 0) {
            return cases[i].run();
        }
    }
    return 2;
}
