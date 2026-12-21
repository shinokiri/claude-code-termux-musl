/* SPDX-License-Identifier: MIT
 * Resolve musl address and reverse lookups through Android's existing DNS service.
 * No listener, helper process, HTTP handling or TLS handling.
 * Protocol references: AOSP bionic getaddrinfo.c and DnsResolver/DnsProxyListener.cpp.
 */
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <dlfcn.h>
#include <errno.h>
#include <netdb.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/un.h>
#include <unistd.h>

typedef int (*gai_fn)(const char *, const char *, const struct addrinfo *, struct addrinfo **);
typedef void (*free_fn)(struct addrinfo *);
typedef int (*gni_fn)(const struct sockaddr *, socklen_t, char *, socklen_t, char *, socklen_t, int);
static gai_fn original_gai;
static gni_fn original_gni;
static free_fn original_free;
static pthread_once_t init_once = PTHREAD_ONCE_INIT;
static pthread_mutex_t owned_lock = PTHREAD_MUTEX_INITIALIZER;

struct owned_info {
    struct addrinfo ai;
    struct sockaddr_storage address;
    struct owned_info *owned_next;
};
static struct owned_info *owned;
int termux_native_dns = 1;
static void before_fork(void) { pthread_mutex_lock(&owned_lock); }
static void after_fork(void) { pthread_mutex_unlock(&owned_lock); }

/* ELF DT_NEEDED loads this into every Claude process. Tool children receive
 * their own ABI's execution library at exec, never this musl library. */
__attribute__((constructor)) static void clear_loader_environment(void) {
    unsetenv("LD_PRELOAD");
    const char *mode = getenv("CLAUDE_TERMUX_DNS_MODE");
    if (mode && !strcmp(mode, "http-proxy")) termux_native_dns = 0;
    pthread_atfork(before_fork, after_fork, after_fork);
}

static void initialize(void) {
    *(void **)&original_gai = dlsym(RTLD_NEXT, "getaddrinfo");
    *(void **)&original_gni = dlsym(RTLD_NEXT, "getnameinfo");
    *(void **)&original_free = dlsym(RTLD_NEXT, "freeaddrinfo");
}

void freeaddrinfo(struct addrinfo *result) {
    pthread_once(&init_once, initialize);
    while (result) {
        pthread_mutex_lock(&owned_lock);
        struct owned_info **link = &owned;
        while (*link && &(*link)->ai != result) link = &(*link)->owned_next;
        struct owned_info *item = *link;
        if (item) *link = item->owned_next;
        pthread_mutex_unlock(&owned_lock);
        if (!item) {
            if (original_free) original_free(result);
            return;
        }
        result = item->ai.ai_next;
        free(item->ai.ai_canonname);
        free(item);
    }
}

static int receive_all(int fd, void *destination, size_t size) {
    unsigned char *out = destination;
    while (size) {
        ssize_t n = recv(fd, out, size, 0);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) return -1;
        size -= (size_t)n;
        out += n;
    }
    return 0;
}

static int read_u32(int fd, uint32_t *out) {
    uint32_t value;
    if (receive_all(fd, &value, sizeof(value))) return -1;
    *out = ntohl(value);
    return 0;
}

static int send_all(int fd, const char *data, size_t size) {
    while (size) {
        ssize_t n = send(fd, data, size, MSG_NOSIGNAL);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) return -1;
        size -= (size_t)n;
        data += n;
    }
    return 0;
}

static int android_flags(int flags) {
    int value = flags & (AI_PASSIVE | AI_CANONNAME | AI_NUMERICHOST);
    if (flags & AI_NUMERICSERV) value |= 0x008;
    if (flags & AI_ALL) value |= 0x100;
    if (flags & AI_ADDRCONFIG) value |= 0x400;
    if (flags & AI_V4MAPPED) value |= 0x800;
    return value;
}

static int musl_error(int android_error) {
    static const int mapping[] = {0, EAI_ADDRFAMILY, EAI_AGAIN, EAI_BADFLAGS,
        EAI_FAIL, EAI_FAMILY, EAI_MEMORY, EAI_NONAME, EAI_NONAME, EAI_SERVICE,
        EAI_SOCKTYPE, EAI_SYSTEM, EAI_BADFLAGS, EAI_SERVICE, EAI_OVERFLOW};
    return android_error > 0 && (size_t)android_error < sizeof(mapping) / sizeof(*mapping)
        ? mapping[android_error] : EAI_FAIL;
}

static int valid_token(const char *value) {
    if (!value || !*value || strcmp(value, "^") == 0) return 0;
    for (const unsigned char *p = (const unsigned char *)value; *p; p++)
        if (*p <= 32 || *p == 127 || *p == '\\' || *p == '"' || *p == '\'') return 0;
    return strlen(value) <= 1024;
}

static int dns_proxy_socket(void) {
    struct sockaddr_un endpoint = {.sun_family = AF_UNIX};
    const char *path = getenv("CLAUDE_TERMUX_DNS_SOCKET");
    if (!path || !*path) path = "/dev/socket/dnsproxyd";
    if (strlen(path) >= sizeof(endpoint.sun_path)) { errno = ENAMETOOLONG; return -1; }
    strcpy(endpoint.sun_path, path);
    int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (fd < 0) return -1;
    struct timeval timeout = {.tv_sec = 30};
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout));
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout));
    if (connect(fd, (struct sockaddr *)&endpoint, sizeof(endpoint))) {
        int saved = errno;
        close(fd);
        errno = saved;
        return -1;
    }
    return fd;
}

/* Android's DnsProxyListener gethostbyaddr response begins with a
 * length-prefixed canonical name. No aliases or address list are needed. */
static int reverse_name(int fd, int family, const void *address, char *host, socklen_t hostlen) {
    char literal[INET6_ADDRSTRLEN], command[96], status[4], name[NI_MAXHOST];
    unsigned length = family == AF_INET ? 4 : 16;
    if (!inet_ntop(family, address, literal, sizeof(literal))) return EAI_SYSTEM;
    int count = snprintf(command, sizeof(command), "gethostbyaddr %s %u %d 0", literal, length, family);
    if (count < 0 || (size_t)count >= sizeof(command) || send_all(fd, command, (size_t)count + 1) ||
        receive_all(fd, status, sizeof(status))) return EAI_SYSTEM;
    if (!memcmp(status, "401\0", 4)) return EAI_NONAME;
    if (memcmp(status, "222\0", 4)) return EAI_FAIL;
    uint32_t size;
    if (read_u32(fd, &size) || size > sizeof(name)) return EAI_FAIL;
    if (size < 2) return EAI_NONAME;
    if (receive_all(fd, name, size) || name[size - 1] || memchr(name, 0, size - 1)) return EAI_FAIL;
    if (size > hostlen) return EAI_OVERFLOW;
    memcpy(host, name, size);
    return 0;
}

/* Bun 1.5 uses libc for dns.lookupService. Keep numeric formatting, scope
 * IDs and service names in musl. Never send a numeric-only call to Android. */
int getnameinfo(const struct sockaddr *sa, socklen_t len, char *host, socklen_t hostlen,
                char *service, socklen_t servlen, int flags) {
    pthread_once(&init_once, initialize);
    if (!original_gni) return EAI_SYSTEM;
    if (!sa || len < sizeof(sa_family_t)) return EAI_FAMILY;
    if (!termux_native_dns || !host || !hostlen || (flags & NI_NUMERICHOST))
        return original_gni(sa, len, host, hostlen, service, servlen, flags);
    int family = sa->sa_family;
    const void *address;
    if (family == AF_INET && len >= sizeof(struct sockaddr_in)) {
        address = &((const struct sockaddr_in *)sa)->sin_addr;
    } else if (family == AF_INET6 && len >= sizeof(struct sockaddr_in6)) {
        const struct in6_addr *v6 = &((const struct sockaddr_in6 *)sa)->sin6_addr;
        address = v6;
        if (IN6_IS_ADDR_V4MAPPED(v6)) {
            family = AF_INET;
            address = v6->s6_addr + 12;
        }
    } else {
        return EAI_FAMILY;
    }
    int error = EAI_SYSTEM;
    int fd = dns_proxy_socket();
    if (fd >= 0) {
        error = reverse_name(fd, family, address, host, hostlen);
        int saved = errno;
        close(fd);
        errno = saved;
    }
    if (error == EAI_OVERFLOW || (error && (flags & NI_NAMEREQD))) return error;
    if (!error && (!service || !servlen)) return 0;
    return original_gni(sa, len, error ? host : NULL, error ? hostlen : 0, service, servlen,
                        (flags | NI_NUMERICHOST) & ~NI_NAMEREQD);
}

int getaddrinfo(const char *host, const char *service, const struct addrinfo *hints,
                struct addrinfo **result) {
    pthread_once(&init_once, initialize);
    if (!result || !original_gai || !original_free) return EAI_SYSTEM;
    if (!termux_native_dns) return original_gai(host, service, hints, result);
    *result = NULL;
    struct addrinfo numeric = {0};
    if (hints) numeric = *hints;
    numeric.ai_flags |= AI_NUMERICHOST;
    int error = original_gai(host, service, &numeric, result);
    if (!error) {
        for (struct addrinfo *ai = *result; ai; ai = ai->ai_next)
            ai->ai_flags = hints ? hints->ai_flags : 0;
        return 0;
    }
    if (error != EAI_NONAME || !host || (hints && (hints->ai_flags & AI_NUMERICHOST))) return error;
    if (!valid_token(host) || (service && !valid_token(service))) return EAI_NONAME;
    if (strcasecmp(host, "localhost") == 0 || strcasecmp(host, "localhost.") == 0)
        return original_gai(host, service, hints, result);

    int fd = dns_proxy_socket();
    if (fd < 0) return EAI_SYSTEM;
    error = EAI_SYSTEM;
    struct addrinfo *head = NULL, **tail = &head;
    char command[2300];
    int size = snprintf(command, sizeof(command), "getaddrinfo %s %s %d %d %d %d 0",
        host, service ? service : "^", hints ? android_flags(hints->ai_flags) : -1,
        hints ? hints->ai_family : -1, hints ? hints->ai_socktype : -1,
        hints ? hints->ai_protocol : -1);
    if (size < 0 || (size_t)size >= sizeof(command) || send_all(fd, command, (size_t)size + 1)) goto done;
    char status[4];
    if (receive_all(fd, status, sizeof(status))) goto done;
    if (memcmp(status, "222\0", 4)) {
        int32_t remote_error;
        error = receive_all(fd, &remote_error, sizeof(remote_error)) ? EAI_FAIL : musl_error(remote_error);
        goto done;
    }
    for (unsigned count = 0; count < 256; count++) {
        uint32_t more, fields[5], canonical_length;
        if (read_u32(fd, &more)) goto done;
        if (!more) { error = head ? 0 : EAI_NONAME; break; }
        if (more != 1) { error = EAI_FAIL; goto done; }
        for (unsigned i = 0; i < 5; i++) if (read_u32(fd, fields + i)) goto done;
        if ((fields[1] != AF_INET && fields[1] != AF_INET6) ||
            fields[4] != (fields[1] == AF_INET ? sizeof(struct sockaddr_in) : sizeof(struct sockaddr_in6))) {
            error = EAI_FAIL; goto done;
        }
        struct owned_info *item = calloc(1, sizeof(*item));
        if (!item) { error = EAI_MEMORY; goto done; }
        *tail = &item->ai;
        tail = &item->ai.ai_next;
        item->ai.ai_flags = hints ? hints->ai_flags : 0;
        item->ai.ai_family = (int)fields[1];
        item->ai.ai_socktype = (int)fields[2];
        item->ai.ai_protocol = (int)fields[3];
        item->ai.ai_addrlen = fields[4];
        item->ai.ai_addr = (struct sockaddr *)&item->address;
        if (receive_all(fd, &item->address, fields[4]) || read_u32(fd, &canonical_length)) goto done;
        if (item->address.ss_family != fields[1] || canonical_length > 1025) { error = EAI_FAIL; goto done; }
        if (canonical_length) {
            item->ai.ai_canonname = malloc(canonical_length);
            if (!item->ai.ai_canonname) { error = EAI_MEMORY; goto done; }
            if (receive_all(fd, item->ai.ai_canonname, canonical_length)) goto done;
            if (item->ai.ai_canonname[canonical_length - 1]) { error = EAI_FAIL; goto done; }
        }
    }
done:
    {
        int saved_errno = errno;
        close(fd);
        errno = saved_errno;
    }
    if (error) {
        while (head) {
            struct addrinfo *next = head->ai_next;
            free(head->ai_canonname);
            free(head);
            head = next;
        }
        return error;
    }
    pthread_mutex_lock(&owned_lock);
    for (struct addrinfo *ai = head; ai; ai = ai->ai_next) {
        struct owned_info *item = (struct owned_info *)ai;
        item->owned_next = owned;
        owned = item;
    }
    pthread_mutex_unlock(&owned_lock);
    *result = head;
    return 0;
}
