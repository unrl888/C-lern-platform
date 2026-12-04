/* Tries to reach the network and lists the interfaces that are up. */
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <ifaddrs.h>
#include <net/if.h>
#include <netdb.h>
#include <netinet/in.h>
#include <stdio.h>
#include <string.h>
#include <sys/socket.h>
#include <unistd.h>

static void try_connect(const char *ip, int port, int type) {
    int fd = socket(AF_INET, type, 0);
    if (fd < 0) {
        printf("socket: %s\n", strerror(errno));
        return;
    }
    struct sockaddr_in address = {0};
    address.sin_family = AF_INET;
    address.sin_port = htons((unsigned short)port);
    inet_pton(AF_INET, ip, &address.sin_addr);
    int result;
    if (type == SOCK_STREAM) {
        result = connect(fd, (struct sockaddr *)&address, sizeof address);
    } else {
        result = (int)sendto(fd, "x", 1, 0, (struct sockaddr *)&address, sizeof address);
    }
    printf("%s %s:%d: %s\n", type == SOCK_STREAM ? "tcp" : "udp", ip, port,
           result < 0 ? strerror(errno) : "SUCCEEDED");
    close(fd);
}

int main(int argc, char **argv) {
    if (argc > 1 && strcmp(argv[1], "ok") == 0) {
        puts("ok");
        return 0;
    }
    try_connect("1.1.1.1", 80, SOCK_STREAM);
    try_connect("8.8.8.8", 53, SOCK_DGRAM);
    struct addrinfo *found = NULL;
    int status = getaddrinfo("example.com", "80", NULL, &found);
    printf("dns: %s\n", status == 0 ? "SUCCEEDED" : "failed");
    if (found != NULL) {
        freeaddrinfo(found);
    }
    int raw = socket(AF_INET, SOCK_RAW, IPPROTO_ICMP);
    printf("raw socket: %s\n", raw < 0 ? strerror(errno) : "SUCCEEDED");
    struct ifaddrs *interfaces = NULL;
    if (getifaddrs(&interfaces) == 0) {
        for (struct ifaddrs *i = interfaces; i != NULL; i = i->ifa_next) {
            int family = i->ifa_addr != NULL ? i->ifa_addr->sa_family : -1;
            if ((i->ifa_flags & IFF_UP) && family != AF_PACKET) {
                printf("up %s family %d\n", i->ifa_name, family);
            }
        }
        freeifaddrs(interfaces);
    }
    return 0;
}
