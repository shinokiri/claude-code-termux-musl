/* SPDX-License-Identifier: MIT
 * Load the selected reporting policy before Bun starts, including direct
 * self-spawns with an empty environment. Policy is outside immutable releases.
 * This does not constrain arbitrary networking by native code or other tools.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/syscall.h>
#include <sys/stat.h>
#include <unistd.h>

static int privacy_enabled;
int termux_privacy_enabled(void) { return privacy_enabled; }

static void privacy_failure(const char *reason) {
    const char *prefix = "claude-termux: privacy policy unavailable: ";
    syscall(SYS_write, STDERR_FILENO, prefix, strlen(prefix));
    syscall(SYS_write, STDERR_FILENO, reason, strlen(reason));
    syscall(SYS_write, STDERR_FILENO, "\n", 1);
    _exit(78);
}

static void privacy_env(const char *name, const char *value) {
    if (setenv(name, value, 1)) privacy_failure("cannot initialize environment");
}

#ifdef CLAUDE_AOT_SITES
#include <stdint.h>
/* One immutable image per install. Match every reviewed word on startup,
 * including direct exec and self-spawns that discard the environment. */
static const struct { uint32_t offset, standard, private; } reporting_sites[] = {
#include CLAUDE_AOT_SITES
};

static void verify_image(int optional_off) {
    int fd = open("/proc/self/exe", O_RDONLY | O_CLOEXEC);
    if (fd < 0) privacy_failure("cannot verify reporting controls");
    for (size_t i = 0; i < sizeof(reporting_sites)/sizeof(reporting_sites[0]); i++) {
        uint32_t word, expected = optional_off ? reporting_sites[i].private : reporting_sites[i].standard;
        if (pread(fd, &word, sizeof(word), reporting_sites[i].offset) != sizeof(word) || word != expected)
            privacy_failure("Claude image does not match the selected policy; reinstall for this mode");
    }
    close(fd);
}

/* The launcher passes sanitized settings via anonymous read-only files.
 * Keep them available to Claude, but never pass the descriptors to its tools. */
static void protect_settings_fds(void) {
    const char *list = getenv("CLAUDE_TERMUX_SETTINGS_FDS");
    if (!list) return;
    while (*list) {
        char *end = NULL;
        long fd = strtol(list, &end, 10);
        struct stat file;
        if (end == list || (*end && *end != ',') || fd < 3 || fd > INT32_MAX ||
            fstat((int)fd, &file) || !S_ISREG(file.st_mode) || file.st_nlink ||
            file.st_uid != getuid() || (fcntl((int)fd, F_GETFL) & O_ACCMODE) != O_RDONLY ||
            fcntl((int)fd, F_SETFD, FD_CLOEXEC))
            privacy_failure("invalid private settings descriptor");
        list = *end ? end + 1 : end;
    }
    unsetenv("CLAUDE_TERMUX_SETTINGS_FDS");
}

static void private_environment(void) {
    protect_settings_fds();
    privacy_env("DISABLE_ERROR_REPORTING", "1");
    privacy_env("DISABLE_FEEDBACK_COMMAND", "1");
    privacy_env("CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY", "1");
    privacy_env("OTEL_LOG_RAW_API_BODIES", "false");
    privacy_env("OTEL_LOG_USER_PROMPTS", "false");
    privacy_env("OTEL_LOG_ASSISTANT_RESPONSES", "false");
    privacy_env("OTEL_LOG_TOOL_CONTENT", "false");
    privacy_env("OTEL_LOG_TOOL_DETAILS", "false");
    privacy_env("OTEL_LOG_TOOL_NAMES", "false");
    privacy_env("OTEL_LOG_MANAGED_SETTINGS", "false");
}
#endif

__attribute__((constructor)) static void privacy_initialize(void) {
    char selected[64] = "standard";
    const char *mode = getenv("CLAUDE_TERMUX_PRIVACY");
    if (!mode) {
        int fd = (int)syscall(SYS_openat, AT_FDCWD, PRIVACY_MODE_FILE, O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK, 0);
        if (fd >= 0) {
            struct stat info;
            if (fstat(fd, &info) || !S_ISREG(info.st_mode)) privacy_failure("mode file is not regular");
            ssize_t count = syscall(SYS_read, fd, selected, sizeof(selected) - 1);
            syscall(SYS_close, fd);
            if (count <= 0 || count == sizeof(selected) - 1) privacy_failure("invalid mode file");
            selected[count] = 0;
            if (selected[count - 1] == '\n') selected[count - 1] = 0;
        } else if (errno != ENOENT) privacy_failure("cannot read mode file");
        mode = selected;
    }
    if (strcmp(mode, "standard") && strcmp(mode, "optional-off")) privacy_failure("expected standard or optional-off");
#ifdef CLAUDE_AOT_SITES
    verify_image(!strcmp(mode, "optional-off"));
#endif
    privacy_env("CLAUDE_TERMUX_PRIVACY_ACTIVE", mode);
    if (!strcmp(mode, "standard")) return;
    privacy_enabled = 1;
    privacy_env("CLAUDE_TERMUX_PRIVACY", "optional-off");
#ifdef CLAUDE_AOT_SITES
    private_environment();
#else
    if (access(PRIVACY_PRELOAD, R_OK)) privacy_failure("preload file missing");
    privacy_env("CLAUDE_TERMUX_PRIVACY_TARGET", CLAUDE_BINARY);
    privacy_env("CLAUDE_TERMUX_PRIVACY_PRELOAD", PRIVACY_PRELOAD);
    const char *old = getenv("BUN_OPTIONS");
    const char *leading = "--preload " PRIVACY_PRELOAD;
    size_t leading_size = strlen(leading);
    if (old && !strncmp(old, leading, leading_size) &&
        (!old[leading_size] || old[leading_size] == ' ')) return;
    /* Bun's BUN_OPTIONS parser does not shell-unquote --preload values. */
    if (strpbrk(PRIVACY_PRELOAD, " \t\r\n")) privacy_failure("preload path contains whitespace");
    size_t needed = strlen(PRIVACY_PRELOAD) + (old ? strlen(old) : 0) + 32;
    char *options = malloc(needed);
    if (!options) privacy_failure("out of memory");
    char *p = stpcpy(options, "--preload ");
    p = stpcpy(p, PRIVACY_PRELOAD);
    if (old && *old) { *p++ = ' '; p = stpcpy(p, old); }
    *p = 0;
    privacy_env("BUN_OPTIONS", options);
    free(options);
#endif
}
