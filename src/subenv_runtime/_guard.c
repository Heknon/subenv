/* Run-time guard for process-wide state (see subenv.process_state): wrappers for the C
 * library functions that change it, installed into realm objects' import tables next to
 * the import hooks. A call from a realm object is counted and, depending on the mode,
 * reported once on stderr or refused with the function's usual failure result.
 *
 * Wrappers never call into Python: these functions run without the GIL, in threads the
 * interpreter does not know, and in signal handlers. The calling realm comes from a table
 * of load addresses that subenv_runtime._native fills while it patches.
 *
 * Each platform has its own list: glibc's functions on Linux, libSystem's on macOS, the
 * C runtime's and Win32's on Windows. */
#ifndef Py_LIMITED_API
#define Py_LIMITED_API 0x030B0000
#endif
#define PY_SSIZE_T_CLEAN
#if defined(__linux__) || defined(__APPLE__) || defined(_WIN32)
#ifdef __linux__
#define _GNU_SOURCE
#endif
#include <Python.h>
#include <errno.h>
#include <locale.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#ifdef _WIN32
#include <windows.h>
#include <direct.h>
#include <io.h>
#include <sys/stat.h>
#else
#include <sys/resource.h>
#include <grp.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <unistd.h>
#include <dlfcn.h>
#endif
#ifdef __linux__
#include <malloc.h>
#endif

#include "_guard.h"

#ifdef _MSC_VER
#include <intrin.h>
#define RET() _ReturnAddress()
#else
#define RET() __builtin_return_address(0)
#endif

enum { MODE_OFF, MODE_LOG, MODE_WARN, MODE_DENY };
static int mode = MODE_OFF;

#define MAX_REALMS 64
#define MAX_OBJECTS 4096
static char realm_names[MAX_REALMS][128];
static int realm_count = 0;
static struct { void *base; int realm; } objects[MAX_OBJECTS];
static int object_count = 0;

#if defined(__linux__)
enum {
    F_SIGNAL, F_SIGACTION, F_SIGSET, F_BSD_SIGNAL, F_SYSV_SIGNAL,
    F_SETENV, F_UNSETENV, F_PUTENV, F_CLEARENV,
    F_CHDIR, F_FCHDIR, F_CHROOT, F_UMASK,
    F_SETLOCALE,
    F_ATEXIT, F_ON_EXIT,
    F_SETUID, F_SETGID, F_SETEUID, F_SETEGID, F_SETREUID, F_SETREGID, F_SETRESUID, F_SETRESGID,
    F_SETGROUPS, F_SETSID, F_SETPGID, F_SETRLIMIT, F_SETRLIMIT64, F_PRLIMIT, F_PRLIMIT64,
    F_SETPRIORITY, F_NICE,
    F_SRAND, F_SRANDOM, F_SRAND48, F_SEED48, F_LCONG48,
    F_MALLOPT,
    F_COUNT
};

static const struct { const char *name, *category; } functions[F_COUNT] = {
    {"signal", "signals"}, {"sigaction", "signals"}, {"sigset", "signals"}, {"bsd_signal", "signals"},
    {"sysv_signal", "signals"},
    {"setenv", "environment"}, {"unsetenv", "environment"}, {"putenv", "environment"}, {"clearenv", "environment"},
    {"chdir", "working-directory"}, {"fchdir", "working-directory"}, {"chroot", "working-directory"},
    {"umask", "working-directory"},
    {"setlocale", "locale"},
    {"atexit", "exit"}, {"on_exit", "exit"},
    {"setuid", "identity-limits"}, {"setgid", "identity-limits"}, {"seteuid", "identity-limits"},
    {"setegid", "identity-limits"}, {"setreuid", "identity-limits"}, {"setregid", "identity-limits"},
    {"setresuid", "identity-limits"}, {"setresgid", "identity-limits"}, {"setgroups", "identity-limits"},
    {"setsid", "identity-limits"}, {"setpgid", "identity-limits"}, {"setrlimit", "identity-limits"},
    {"setrlimit64", "identity-limits"}, {"prlimit", "identity-limits"}, {"prlimit64", "identity-limits"},
    {"setpriority", "identity-limits"}, {"nice", "identity-limits"},
    {"srand", "c-random"}, {"srandom", "c-random"}, {"srand48", "c-random"}, {"seed48", "c-random"},
    {"lcong48", "c-random"},
    {"mallopt", "malloc"},
};

#elif defined(__APPLE__)
enum {
    F_SIGNAL, F_SIGACTION,
    F_SETENV, F_UNSETENV, F_PUTENV,
    F_CHDIR, F_FCHDIR, F_CHROOT, F_UMASK,
    F_SETLOCALE,
    F_ATEXIT,
    F_SETUID, F_SETGID, F_SETEUID, F_SETEGID, F_SETREUID, F_SETREGID,
    F_SETGROUPS, F_SETSID, F_SETPGID, F_SETRLIMIT, F_SETPRIORITY, F_NICE,
    F_SRAND, F_SRANDOM, F_SRANDOMDEV, F_SRANDDEV, F_SRAND48, F_SEED48, F_LCONG48,
    F_COUNT
};

static const struct { const char *name, *category; } functions[F_COUNT] = {
    {"signal", "signals"}, {"sigaction", "signals"},
    {"setenv", "environment"}, {"unsetenv", "environment"}, {"putenv", "environment"},
    {"chdir", "working-directory"}, {"fchdir", "working-directory"}, {"chroot", "working-directory"},
    {"umask", "working-directory"},
    {"setlocale", "locale"},
    {"atexit", "exit"},
    {"setuid", "identity-limits"}, {"setgid", "identity-limits"}, {"seteuid", "identity-limits"},
    {"setegid", "identity-limits"}, {"setreuid", "identity-limits"}, {"setregid", "identity-limits"},
    {"setgroups", "identity-limits"}, {"setsid", "identity-limits"}, {"setpgid", "identity-limits"},
    {"setrlimit", "identity-limits"}, {"setpriority", "identity-limits"}, {"nice", "identity-limits"},
    {"srand", "c-random"}, {"srandom", "c-random"}, {"srandomdev", "c-random"}, {"sranddev", "c-random"},
    {"srand48", "c-random"}, {"seed48", "c-random"}, {"lcong48", "c-random"},
};

#else
enum {
    F_SIGNAL, F_SETCONSOLECTRLHANDLER,
    F_PUTENV, F_WPUTENV, F_PUTENV_S, F_WPUTENV_S, F_SETENVIRONMENTVARIABLEA, F_SETENVIRONMENTVARIABLEW,
    F_CHDIR, F_WCHDIR, F_SETCURRENTDIRECTORYA, F_SETCURRENTDIRECTORYW, F_UMASK,
    F_SETLOCALE, F_WSETLOCALE,
    F_SETPRIORITYCLASS,
    F_SRAND,
    F_COUNT
};

static const struct { const char *name, *category; } functions[F_COUNT] = {
    {"signal", "signals"}, {"SetConsoleCtrlHandler", "signals"},
    {"_putenv", "environment"}, {"_wputenv", "environment"}, {"_putenv_s", "environment"},
    {"_wputenv_s", "environment"}, {"SetEnvironmentVariableA", "environment"},
    {"SetEnvironmentVariableW", "environment"},
    {"_chdir", "working-directory"}, {"_wchdir", "working-directory"},
    {"SetCurrentDirectoryA", "working-directory"}, {"SetCurrentDirectoryW", "working-directory"},
    {"_umask", "working-directory"},
    {"setlocale", "locale"}, {"_wsetlocale", "locale"},
    {"SetPriorityClass", "identity-limits"},
    {"srand", "c-random"},
};

#endif

static unsigned long counts[MAX_REALMS][F_COUNT];
static unsigned char warned[MAX_REALMS][F_COUNT];

#ifdef _MSC_VER
#define COUNT(p) InterlockedIncrement((volatile LONG *)(p))
#define FIRST(p) (!InterlockedExchange8((volatile char *)(p), 1))
#define LOAD(p) (*(volatile unsigned long *)(p))
#else
#define COUNT(p) __atomic_fetch_add((p), 1, __ATOMIC_RELAXED)
#define FIRST(p) (!__atomic_exchange_n((p), 1, __ATOMIC_RELAXED))
#define LOAD(p) __atomic_load_n((p), __ATOMIC_RELAXED)
#endif

/* The load address of the object holding ``address``, and its file name for messages. */
static void *object_base(void *address) {
#ifdef _WIN32
    HMODULE module;
    if (address && GetModuleHandleExW(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS | GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
                                      (LPCWSTR)address, &module))
        return (void *)module;
    return NULL;
#else
    Dl_info info;
    return (address && dladdr(address, &info)) ? info.dli_fbase : NULL;
#endif
}

static const char *object_file(void *address, char *buffer, size_t size) {
    const char *file = "?";
#ifdef _WIN32
    void *base = object_base(address);
    if (base && GetModuleFileNameA((HMODULE)base, buffer, (DWORD)size)) file = buffer;
    const char *slash = strrchr(file, '\\');
#else
    Dl_info info;
    (void)buffer;
    (void)size;
    if (dladdr(address, &info) && info.dli_fname) file = info.dli_fname;
    const char *slash = strrchr(file, '/');
#endif
    return slash ? slash + 1 : file;
}

static void write_stderr(const char *line, int n) {
#ifdef _WIN32
    _write(2, line, (unsigned)n);
#else
    ssize_t ignored = write(2, line, (size_t)n);
    (void)ignored;
#endif
}

static int realm_of(void *address) {
    void *base = object_base(address);
    if (!base) return -1;
    for (int i = 0; i < object_count; i++)
        if (objects[i].base == base) return objects[i].realm;
    return -1;
}

/* Count the call; 1 if it must be refused. */
static int guard(int function, void *address) {
    int realm = realm_of(address);
    if (realm < 0 || mode == MODE_OFF) return 0;
    COUNT(&counts[realm][function]);
    if ((mode == MODE_WARN || mode == MODE_DENY) && FIRST(&warned[realm][function])) {
        char line[512], file[512];
        int n = snprintf(line, sizeof line, "subenv: realm '%s' (%s) %s %s(): %s is process-wide\n",
                         realm_names[realm], object_file(address, file, sizeof file),
                         mode == MODE_DENY ? "was refused" : "called", functions[function].name,
                         functions[function].category);
        if (n > 0) write_stderr(line, n < (int)sizeof line ? n : (int)sizeof line - 1);
    }
    return mode == MODE_DENY;
}

#define REFUSE(value) do { errno = EPERM; return (value); } while (0)

#if defined(__linux__)
typedef void (*handler_t)(int);

static handler_t g_signal(int sig, handler_t h) { if (guard(F_SIGNAL, RET())) REFUSE(SIG_ERR); return signal(sig, h); }
static handler_t g_bsd_signal(int sig, handler_t h) { if (guard(F_BSD_SIGNAL, RET())) REFUSE(SIG_ERR); return signal(sig, h); }
static handler_t g_sysv_signal(int sig, handler_t h) {
    if (guard(F_SYSV_SIGNAL, RET())) REFUSE(SIG_ERR);
    handler_t (*real)(int, handler_t) = (handler_t (*)(int, handler_t))dlsym(RTLD_DEFAULT, "sysv_signal");
    return real ? real(sig, h) : signal(sig, h);
}
static handler_t g_sigset(int sig, handler_t h) {
    if (guard(F_SIGSET, RET())) REFUSE(SIG_ERR);
    handler_t (*real)(int, handler_t) = (handler_t (*)(int, handler_t))dlsym(RTLD_DEFAULT, "sigset");
    return real ? real(sig, h) : signal(sig, h);
}
static int g_sigaction(int sig, const struct sigaction *act, struct sigaction *old) {
    if (act && guard(F_SIGACTION, RET())) REFUSE(-1);  /* act == NULL only reads */
    return sigaction(sig, act, old);
}
static int g_setenv(const char *k, const char *v, int o) { if (guard(F_SETENV, RET())) REFUSE(-1); return setenv(k, v, o); }
static int g_unsetenv(const char *k) { if (guard(F_UNSETENV, RET())) REFUSE(-1); return unsetenv(k); }
static int g_putenv(char *s) { if (guard(F_PUTENV, RET())) REFUSE(-1); return putenv(s); }
static int g_clearenv(void) { if (guard(F_CLEARENV, RET())) REFUSE(-1); return clearenv(); }
static int g_chdir(const char *p) { if (guard(F_CHDIR, RET())) REFUSE(-1); return chdir(p); }
static int g_fchdir(int fd) { if (guard(F_FCHDIR, RET())) REFUSE(-1); return fchdir(fd); }
static int g_chroot(const char *p) { if (guard(F_CHROOT, RET())) REFUSE(-1); return chroot(p); }
static mode_t g_umask(mode_t m) {
    if (guard(F_UMASK, RET())) {  /* umask cannot fail: report the mask, change nothing */
        mode_t current = umask(m);
        umask(current);
        return current;
    }
    return umask(m);
}
static char *g_setlocale(int category, const char *locale) {
    if (locale && guard(F_SETLOCALE, RET())) REFUSE(NULL);  /* locale == NULL only reads */
    return setlocale(category, locale);
}
static int g_atexit(void (*f)(void)) { if (guard(F_ATEXIT, RET())) REFUSE(-1); return atexit(f); }
static int g_on_exit(void (*f)(int, void *), void *arg) { if (guard(F_ON_EXIT, RET())) REFUSE(-1); return on_exit(f, arg); }
static int g_setuid(uid_t u) { if (guard(F_SETUID, RET())) REFUSE(-1); return setuid(u); }
static int g_setgid(gid_t g) { if (guard(F_SETGID, RET())) REFUSE(-1); return setgid(g); }
static int g_seteuid(uid_t u) { if (guard(F_SETEUID, RET())) REFUSE(-1); return seteuid(u); }
static int g_setegid(gid_t g) { if (guard(F_SETEGID, RET())) REFUSE(-1); return setegid(g); }
static int g_setreuid(uid_t a, uid_t b) { if (guard(F_SETREUID, RET())) REFUSE(-1); return setreuid(a, b); }
static int g_setregid(gid_t a, gid_t b) { if (guard(F_SETREGID, RET())) REFUSE(-1); return setregid(a, b); }
static int g_setresuid(uid_t a, uid_t b, uid_t c) { if (guard(F_SETRESUID, RET())) REFUSE(-1); return setresuid(a, b, c); }
static int g_setresgid(gid_t a, gid_t b, gid_t c) { if (guard(F_SETRESGID, RET())) REFUSE(-1); return setresgid(a, b, c); }
static int g_setgroups(size_t n, const gid_t *list) { if (guard(F_SETGROUPS, RET())) REFUSE(-1); return setgroups(n, list); }
static int g_prlimit(pid_t pid, int r, const struct rlimit *l, struct rlimit *old) {
    if (l && guard(F_PRLIMIT, RET())) REFUSE(-1);  /* l == NULL only reads */
    return prlimit(pid, r, l, old);
}
static int g_prlimit64(pid_t pid, int r, const struct rlimit64 *l, struct rlimit64 *old) {
    if (l && guard(F_PRLIMIT64, RET())) REFUSE(-1);
    return prlimit64(pid, r, l, old);
}
static pid_t g_setsid(void) { if (guard(F_SETSID, RET())) REFUSE(-1); return setsid(); }
static int g_setpgid(pid_t a, pid_t b) { if (guard(F_SETPGID, RET())) REFUSE(-1); return setpgid(a, b); }
static int g_setrlimit(int r, const struct rlimit *l) { if (guard(F_SETRLIMIT, RET())) REFUSE(-1); return setrlimit(r, l); }
static int g_setrlimit64(int r, const struct rlimit64 *l) { if (guard(F_SETRLIMIT64, RET())) REFUSE(-1); return setrlimit64(r, l); }
static int g_setpriority(int w, id_t who, int p) { if (guard(F_SETPRIORITY, RET())) REFUSE(-1); return setpriority(w, who, p); }
static int g_nice(int inc) { if (guard(F_NICE, RET())) REFUSE(-1); return nice(inc); }
static void g_srand(unsigned s) { if (!guard(F_SRAND, RET())) srand(s); }
static void g_srandom(unsigned s) { if (!guard(F_SRANDOM, RET())) srandom(s); }
static void g_srand48(long s) { if (!guard(F_SRAND48, RET())) srand48(s); }
static unsigned short *g_seed48(unsigned short s[3]) {
    if (guard(F_SEED48, RET())) {  /* seed48 cannot fail: keep the state, return the previous seed */
        static unsigned short kept[3];
        unsigned short *previous = seed48(s);
        memcpy(kept, previous, sizeof kept);
        seed48(kept);
        return kept;
    }
    return seed48(s);
}
static void g_lcong48(unsigned short p[7]) { if (!guard(F_LCONG48, RET())) lcong48(p); }
static int g_mallopt(int p, int v) { if (guard(F_MALLOPT, RET())) return 0; return mallopt(p, v); }

#elif defined(__APPLE__)
typedef void (*handler_t)(int);

static handler_t g_signal(int sig, handler_t h) { if (guard(F_SIGNAL, RET())) REFUSE(SIG_ERR); return signal(sig, h); }
static int g_sigaction(int sig, const struct sigaction *act, struct sigaction *old) {
    if (act && guard(F_SIGACTION, RET())) REFUSE(-1);  /* act == NULL only reads */
    return sigaction(sig, act, old);
}
static int g_setenv(const char *k, const char *v, int o) { if (guard(F_SETENV, RET())) REFUSE(-1); return setenv(k, v, o); }
static int g_unsetenv(const char *k) { if (guard(F_UNSETENV, RET())) REFUSE(-1); return unsetenv(k); }
static int g_putenv(char *s) { if (guard(F_PUTENV, RET())) REFUSE(-1); return putenv(s); }
static int g_chdir(const char *p) { if (guard(F_CHDIR, RET())) REFUSE(-1); return chdir(p); }
static int g_fchdir(int fd) { if (guard(F_FCHDIR, RET())) REFUSE(-1); return fchdir(fd); }
static int g_chroot(const char *p) { if (guard(F_CHROOT, RET())) REFUSE(-1); return chroot(p); }
static mode_t g_umask(mode_t m) {
    if (guard(F_UMASK, RET())) {  /* umask cannot fail: report the mask, change nothing */
        mode_t current = umask(m);
        umask(current);
        return current;
    }
    return umask(m);
}
static char *g_setlocale(int category, const char *locale) {
    if (locale && guard(F_SETLOCALE, RET())) REFUSE(NULL);  /* locale == NULL only reads */
    return setlocale(category, locale);
}
static int g_atexit(void (*f)(void)) { if (guard(F_ATEXIT, RET())) REFUSE(-1); return atexit(f); }
static int g_setuid(uid_t u) { if (guard(F_SETUID, RET())) REFUSE(-1); return setuid(u); }
static int g_setgid(gid_t g) { if (guard(F_SETGID, RET())) REFUSE(-1); return setgid(g); }
static int g_seteuid(uid_t u) { if (guard(F_SETEUID, RET())) REFUSE(-1); return seteuid(u); }
static int g_setegid(gid_t g) { if (guard(F_SETEGID, RET())) REFUSE(-1); return setegid(g); }
static int g_setreuid(uid_t a, uid_t b) { if (guard(F_SETREUID, RET())) REFUSE(-1); return setreuid(a, b); }
static int g_setregid(gid_t a, gid_t b) { if (guard(F_SETREGID, RET())) REFUSE(-1); return setregid(a, b); }
static int g_setgroups(int n, const gid_t *list) { if (guard(F_SETGROUPS, RET())) REFUSE(-1); return setgroups(n, list); }
static pid_t g_setsid(void) { if (guard(F_SETSID, RET())) REFUSE(-1); return setsid(); }
static int g_setpgid(pid_t a, pid_t b) { if (guard(F_SETPGID, RET())) REFUSE(-1); return setpgid(a, b); }
static int g_setrlimit(int r, const struct rlimit *l) { if (guard(F_SETRLIMIT, RET())) REFUSE(-1); return setrlimit(r, l); }
static int g_setpriority(int w, id_t who, int p) { if (guard(F_SETPRIORITY, RET())) REFUSE(-1); return setpriority(w, who, p); }
static int g_nice(int inc) { if (guard(F_NICE, RET())) REFUSE(-1); return nice(inc); }
static void g_srand(unsigned s) { if (!guard(F_SRAND, RET())) srand(s); }
static void g_srandom(unsigned s) { if (!guard(F_SRANDOM, RET())) srandom(s); }
static void g_srandomdev(void) { if (!guard(F_SRANDOMDEV, RET())) srandomdev(); }
static void g_sranddev(void) { if (!guard(F_SRANDDEV, RET())) sranddev(); }
static void g_srand48(long s) { if (!guard(F_SRAND48, RET())) srand48(s); }
static unsigned short *g_seed48(unsigned short s[3]) {
    if (guard(F_SEED48, RET())) {  /* seed48 cannot fail: keep the state, return the previous seed */
        static unsigned short kept[3];
        unsigned short *previous = seed48(s);
        memcpy(kept, previous, sizeof kept);
        seed48(kept);
        return kept;
    }
    return seed48(s);
}
static void g_lcong48(unsigned short p[7]) { if (!guard(F_LCONG48, RET())) lcong48(p); }

#else
typedef void (__cdecl *handler_t)(int);

static void refuse_win32(void) { SetLastError(ERROR_ACCESS_DENIED); }

static handler_t __cdecl g_signal(int sig, handler_t h) { if (guard(F_SIGNAL, RET())) REFUSE(SIG_ERR); return signal(sig, h); }
static BOOL WINAPI g_SetConsoleCtrlHandler(PHANDLER_ROUTINE h, BOOL add) {
    if (guard(F_SETCONSOLECTRLHANDLER, RET())) { refuse_win32(); return FALSE; }
    return SetConsoleCtrlHandler(h, add);
}
static int __cdecl g_putenv(const char *s) { if (guard(F_PUTENV, RET())) REFUSE(-1); return _putenv(s); }
static int __cdecl g_wputenv(const wchar_t *s) { if (guard(F_WPUTENV, RET())) REFUSE(-1); return _wputenv(s); }
static errno_t __cdecl g_putenv_s(const char *k, const char *v) {
    if (guard(F_PUTENV_S, RET())) REFUSE(EPERM);
    return _putenv_s(k, v);
}
static errno_t __cdecl g_wputenv_s(const wchar_t *k, const wchar_t *v) {
    if (guard(F_WPUTENV_S, RET())) REFUSE(EPERM);
    return _wputenv_s(k, v);
}
static BOOL WINAPI g_SetEnvironmentVariableA(LPCSTR k, LPCSTR v) {
    if (guard(F_SETENVIRONMENTVARIABLEA, RET())) { refuse_win32(); return FALSE; }
    return SetEnvironmentVariableA(k, v);
}
static BOOL WINAPI g_SetEnvironmentVariableW(LPCWSTR k, LPCWSTR v) {
    if (guard(F_SETENVIRONMENTVARIABLEW, RET())) { refuse_win32(); return FALSE; }
    return SetEnvironmentVariableW(k, v);
}
static int __cdecl g_chdir(const char *p) { if (guard(F_CHDIR, RET())) REFUSE(-1); return _chdir(p); }
static int __cdecl g_wchdir(const wchar_t *p) { if (guard(F_WCHDIR, RET())) REFUSE(-1); return _wchdir(p); }
static BOOL WINAPI g_SetCurrentDirectoryA(LPCSTR p) {
    if (guard(F_SETCURRENTDIRECTORYA, RET())) { refuse_win32(); return FALSE; }
    return SetCurrentDirectoryA(p);
}
static BOOL WINAPI g_SetCurrentDirectoryW(LPCWSTR p) {
    if (guard(F_SETCURRENTDIRECTORYW, RET())) { refuse_win32(); return FALSE; }
    return SetCurrentDirectoryW(p);
}
static int __cdecl g_umask(int m) {
    if (guard(F_UMASK, RET())) {  /* _umask cannot fail: report the mask, change nothing */
        int current = _umask(m);
        _umask(current);
        return current;
    }
    return _umask(m);
}
static char *__cdecl g_setlocale(int category, const char *locale) {
    if (locale && guard(F_SETLOCALE, RET())) REFUSE(NULL);  /* locale == NULL only reads */
    return setlocale(category, locale);
}
static wchar_t *__cdecl g_wsetlocale(int category, const wchar_t *locale) {
    if (locale && guard(F_WSETLOCALE, RET())) REFUSE(NULL);
    return _wsetlocale(category, locale);
}
static BOOL WINAPI g_SetPriorityClass(HANDLE process, DWORD priority) {
    if (guard(F_SETPRIORITYCLASS, RET())) { refuse_win32(); return FALSE; }
    return SetPriorityClass(process, priority);
}
static void __cdecl g_srand(unsigned s) { if (!guard(F_SRAND, RET())) srand(s); }

#endif

/* guard_wrappers() -> {symbol: address of its wrapper} */
PyObject *guard_wrappers(PyObject *self, PyObject *noargs) {
#if defined(__linux__)
    struct { const char *symbol; void *wrapper; } table[] = {
        {"signal", (void *)g_signal}, {"sigaction", (void *)g_sigaction}, {"sigset", (void *)g_sigset},
        {"bsd_signal", (void *)g_bsd_signal}, {"sysv_signal", (void *)g_sysv_signal},
        {"__sysv_signal", (void *)g_sysv_signal},
        {"setenv", (void *)g_setenv}, {"unsetenv", (void *)g_unsetenv}, {"putenv", (void *)g_putenv},
        {"clearenv", (void *)g_clearenv},
        {"chdir", (void *)g_chdir}, {"fchdir", (void *)g_fchdir}, {"chroot", (void *)g_chroot},
        {"umask", (void *)g_umask}, {"setlocale", (void *)g_setlocale},
        {"atexit", (void *)g_atexit}, {"on_exit", (void *)g_on_exit},
        {"setuid", (void *)g_setuid}, {"setgid", (void *)g_setgid}, {"seteuid", (void *)g_seteuid},
        {"setegid", (void *)g_setegid}, {"setreuid", (void *)g_setreuid}, {"setregid", (void *)g_setregid},
        {"setresuid", (void *)g_setresuid}, {"setresgid", (void *)g_setresgid}, {"setgroups", (void *)g_setgroups}, {"setsid", (void *)g_setsid},
        {"setpgid", (void *)g_setpgid}, {"setrlimit", (void *)g_setrlimit}, {"setrlimit64", (void *)g_setrlimit64},
        {"prlimit", (void *)g_prlimit}, {"prlimit64", (void *)g_prlimit64},
        {"setpriority", (void *)g_setpriority}, {"nice", (void *)g_nice},
        {"srand", (void *)g_srand}, {"srandom", (void *)g_srandom}, {"srand48", (void *)g_srand48},
        {"seed48", (void *)g_seed48}, {"lcong48", (void *)g_lcong48},
        {"mallopt", (void *)g_mallopt},
    };
#elif defined(__APPLE__)
    struct { const char *symbol; void *wrapper; } table[] = {
        {"signal", (void *)g_signal}, {"sigaction", (void *)g_sigaction},
        {"setenv", (void *)g_setenv}, {"unsetenv", (void *)g_unsetenv}, {"putenv", (void *)g_putenv},
        {"chdir", (void *)g_chdir}, {"fchdir", (void *)g_fchdir}, {"chroot", (void *)g_chroot},
        {"umask", (void *)g_umask}, {"setlocale", (void *)g_setlocale}, {"atexit", (void *)g_atexit},
        {"setuid", (void *)g_setuid}, {"setgid", (void *)g_setgid}, {"seteuid", (void *)g_seteuid},
        {"setegid", (void *)g_setegid}, {"setreuid", (void *)g_setreuid}, {"setregid", (void *)g_setregid},
        {"setgroups", (void *)g_setgroups}, {"setsid", (void *)g_setsid}, {"setpgid", (void *)g_setpgid},
        {"setrlimit", (void *)g_setrlimit}, {"setpriority", (void *)g_setpriority}, {"nice", (void *)g_nice},
        {"srand", (void *)g_srand}, {"srandom", (void *)g_srandom}, {"srandomdev", (void *)g_srandomdev},
        {"sranddev", (void *)g_sranddev}, {"srand48", (void *)g_srand48}, {"seed48", (void *)g_seed48},
        {"lcong48", (void *)g_lcong48},
    };
#else
    struct { const char *symbol; void *wrapper; } table[] = {
        {"signal", (void *)g_signal}, {"SetConsoleCtrlHandler", (void *)g_SetConsoleCtrlHandler},
        {"_putenv", (void *)g_putenv}, {"_wputenv", (void *)g_wputenv}, {"_putenv_s", (void *)g_putenv_s},
        {"_wputenv_s", (void *)g_wputenv_s}, {"SetEnvironmentVariableA", (void *)g_SetEnvironmentVariableA},
        {"SetEnvironmentVariableW", (void *)g_SetEnvironmentVariableW},
        {"_chdir", (void *)g_chdir}, {"_wchdir", (void *)g_wchdir},
        {"SetCurrentDirectoryA", (void *)g_SetCurrentDirectoryA}, {"SetCurrentDirectoryW", (void *)g_SetCurrentDirectoryW},
        {"_umask", (void *)g_umask}, {"setlocale", (void *)g_setlocale}, {"_wsetlocale", (void *)g_wsetlocale},
        {"SetPriorityClass", (void *)g_SetPriorityClass}, {"srand", (void *)g_srand},
    };
#endif
    PyObject *out = PyDict_New();
    if (!out) return NULL;
    for (size_t i = 0; i < sizeof(table) / sizeof(table[0]); i++) {
        PyObject *address = PyLong_FromUnsignedLongLong((unsigned long long)(uintptr_t)table[i].wrapper);
        if (!address || PyDict_SetItemString(out, table[i].symbol, address) < 0) {
            Py_XDECREF(address);
            Py_DECREF(out);
            return NULL;
        }
        Py_DECREF(address);
    }
    return out;
}

/* guard_configure(mode, [realm names]) */
PyObject *guard_configure(PyObject *self, PyObject *args) {
    int m;
    PyObject *names;
    if (!PyArg_ParseTuple(args, "iO", &m, &names)) return NULL;
    Py_ssize_t n = PySequence_Size(names);
    if (n < 0) return NULL;
    if (n > MAX_REALMS) {
        PyErr_SetString(PyExc_ValueError, "too many realms for the guard");
        return NULL;
    }
    for (Py_ssize_t i = 0; i < n; i++) {
        PyObject *item = PySequence_GetItem(names, i);
        if (!item) return NULL;
        const char *s = PyUnicode_AsUTF8AndSize(item, NULL);
        if (!s) { Py_DECREF(item); return NULL; }
        snprintf(realm_names[i], sizeof realm_names[i], "%s", s);
        Py_DECREF(item);
    }
    realm_count = (int)n;
    mode = m;
    Py_RETURN_NONE;
}

/* guard_register(address inside an object, realm index): attribute the object's calls to a realm */
PyObject *guard_register(PyObject *self, PyObject *args) {
    unsigned long long inside;
    int realm;
    if (!PyArg_ParseTuple(args, "Ki", &inside, &realm)) return NULL;
    void *base = object_base((void *)(uintptr_t)inside);
    if (!base) {
        PyErr_SetString(PyExc_ValueError, "address is not inside a loaded object");
        return NULL;
    }
    for (int i = 0; i < object_count; i++)
        if (objects[i].base == base) Py_RETURN_NONE;
    if (object_count >= MAX_OBJECTS || realm < 0 || realm >= realm_count) {
        PyErr_SetString(PyExc_ValueError, "cannot register object with the guard");
        return NULL;
    }
    objects[object_count].base = base;
    objects[object_count].realm = realm;
    object_count++;
    Py_RETURN_NONE;
}

/* guard_events() -> [(realm, function, category, count)] */
PyObject *guard_events(PyObject *self, PyObject *noargs) {
    PyObject *out = PyList_New(0);
    if (!out) return NULL;
    for (int r = 0; r < realm_count; r++)
        for (int f = 0; f < F_COUNT; f++) {
            unsigned long c = LOAD(&counts[r][f]);
            if (!c) continue;
            PyObject *item = Py_BuildValue("(sssk)", realm_names[r], functions[f].name, functions[f].category, c);
            if (!item || PyList_Append(out, item) < 0) {
                Py_XDECREF(item);
                Py_DECREF(out);
                return NULL;
            }
            Py_DECREF(item);
        }
    return out;
}
#endif
