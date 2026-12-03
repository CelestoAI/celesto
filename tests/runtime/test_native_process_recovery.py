"""Adversarial launch boundaries, always inside disposable interpreters.

Failure design (before implementation): interrupt the native return before Python
can publish its handle, interrupt descriptor receipt, deliver SIGINT during exec
with the GIL detached, exhaust descriptor receipt, and fail exec with ordinary,
ignored, auto-reaped and externally reaped children. Check original exceptions,
errno, one launch, stable recovery, parent signal policy and descriptor cleanup.
The preload shim forces a real reaping thread to win the failed-exec wait; it
does not simulate a return value or depend on scheduling luck.

Additional failure design: deny send/sendto while allowing Unix sendmsg, kill
the failed-exec child immediately after its errno report, and deny CLONE_PIDFD
before any child can start. Check raw signal policy as well as Python handlers.
Stop a child after its errno report and interrupt the waiting parent to expose
unbounded cleanup. Targets die with their interpreter if its deadline fires.
"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux process pilot")


PRELOAD = r"""
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <sched.h>
#include <signal.h>
#include <stdarg.h>
#include <stdlib.h>
#include <string.h>
#include <sys/types.h>
#include <sys/prctl.h>
#include <sys/socket.h>
#include <sys/wait.h>
#include <unistd.h>

static pid_t parent;
static int mode, requests[2], replies[2], reaped, clones;
static pid_t last_child;
static struct sigaction original_chld, original_int;
static pid_t (*real_waitpid)(pid_t, int *, int);
static int (*real_waitid)(idtype_t, id_t, siginfo_t *, int);
static int (*real_execvp)(const char *, char *const []);
static int (*real_execve)(const char *, char *const [], char *const []);
static ssize_t (*real_send)(int, const void *, size_t, int);
static ssize_t (*real_recv)(int, void *, size_t, int);
static ssize_t (*real_sendmsg)(int, const struct msghdr *, int);
static int (*real_clone)(int (*)(void *), void *, int, void *, ...);

static void *reaper(void *unused) {
    (void)unused;
    pid_t pid;
    while (read(requests[0], &pid, sizeof(pid)) == sizeof(pid)) {
        int status, ok = real_waitpid(pid, &status, 0) == pid;
        reaped += ok;
        if (write(replies[1], &ok, sizeof(ok)) != sizeof(ok)) _exit(91);
    }
    return NULL;
}

__attribute__((constructor)) static void initialize(void) {
    parent = getpid();
    real_waitpid = dlsym(RTLD_NEXT, "waitpid");
    real_waitid = dlsym(RTLD_NEXT, "waitid");
    real_execvp = dlsym(RTLD_NEXT, "execvp");
    real_execve = dlsym(RTLD_NEXT, "execve");
    real_send = dlsym(RTLD_NEXT, "send");
    real_recv = dlsym(RTLD_NEXT, "recv");
    real_sendmsg = dlsym(RTLD_NEXT, "sendmsg");
    real_clone = dlsym(RTLD_NEXT, "clone");
    const char *setting = getenv("CELESTO_RECOVERY_PROBE");
    if (!setting) return;
    if (!strcmp(setting, "interrupt")) mode = 1;
    if (!strcmp(setting, "send-denied")) mode = 3;
    if (!strcmp(setting, "failed-signal")) mode = 4;
    if (!strcmp(setting, "clone-denied")) mode = 5;
    if (!strcmp(setting, "stopped-error")) mode = 6;
    if (!strcmp(setting, "external")) {
        mode = 2;
        pthread_t thread;
        if (pipe2(requests, O_CLOEXEC) || pipe2(replies, O_CLOEXEC) ||
            pthread_create(&thread, NULL, reaper, NULL)) _exit(92);
        pthread_detach(thread);
    }
    if (!strcmp(setting, "nocldwait")) {
        struct sigaction action = {0};
        action.sa_handler = SIG_DFL;
        action.sa_flags = SA_NOCLDWAIT;
        sigemptyset(&action.sa_mask);
        if (sigaction(SIGCHLD, &action, NULL)) _exit(93);
    }
}

static void external_reap(pid_t pid) {
    int ok;
    if (write(requests[1], &pid, sizeof(pid)) != sizeof(pid) ||
        read(replies[0], &ok, sizeof(ok)) != sizeof(ok) || !ok) _exit(94);
}

pid_t waitpid(pid_t pid, int *status, int options) {
    if (mode == 2 && getpid() == parent && pid > 0 && !options)
        external_reap(pid);
    return real_waitpid(pid, status, options);
}

int waitid(idtype_t type, id_t id, siginfo_t *info, int options) {
    if (mode == 2 && getpid() == parent && type == P_PIDFD &&
        (options == WEXITED || options == (WEXITED | WNOHANG))) {
        siginfo_t peek = {0};
        if (real_waitid(type, id, &peek, WEXITED | WNOWAIT) == 0 && peek.si_pid)
            external_reap(peek.si_pid);
    }
    return real_waitid(type, id, info, options);
}

int recovery_reaped(void) { return reaped; }
int recovery_clones(void) { return clones; }

void recovery_snapshot_policy(void) {
    if (sigaction(SIGCHLD, NULL, &original_chld) ||
        sigaction(SIGINT, NULL, &original_int)) _exit(96);
}

static int same_action(int sig, const struct sigaction *original) {
    struct sigaction current;
    if (sigaction(sig, NULL, &current)) return 0;
    if (current.sa_handler != original->sa_handler ||
        current.sa_flags != original->sa_flags) return 0;
    for (int n = 1; n < NSIG; n++)
        if (sigismember(&current.sa_mask, n) != sigismember(&original->sa_mask, n))
            return 0;
    return 1;
}

int recovery_policy_unchanged(void) {
    return same_action(SIGCHLD, &original_chld) && same_action(SIGINT, &original_int);
}

int clone(int (*fn)(void *), void *stack, int flags, void *arg, ...) {
    if (getpid() == parent && (flags & CLONE_PIDFD)) {
        clones++;
        if (mode == 5) { errno = EPERM; return -1; }
    }
    va_list arguments;
    va_start(arguments, arg);
    void *pidfd = (flags & (CLONE_PIDFD | CLONE_PARENT_SETTID))
        ? va_arg(arguments, void *) : NULL;
    va_end(arguments);
    int pid = real_clone(fn, stack, flags, arg, pidfd);
    if (pid > 0) last_child = pid;
    return pid;
}

static void after_report(ssize_t count) {
    if (mode == 4 && getpid() != parent && count == (ssize_t)sizeof(int)) {
        kill(getpid(), SIGKILL);
        _exit(97);
    }
    if (mode == 6 && getpid() != parent && count == (ssize_t)sizeof(int))
        raise(SIGSTOP);
}

ssize_t recv(int fd, void *data, size_t size, int flags) {
    ssize_t count = real_recv(fd, data, size, flags);
    if (mode == 6 && getpid() == parent && last_child > 0 &&
        (flags & MSG_PEEK) && count == (ssize_t)sizeof(int)) {
        int status;
        if (real_waitpid(last_child, &status, WUNTRACED) != last_child ||
            !WIFSTOPPED(status) || kill(parent, SIGINT)) _exit(99);
    }
    return count;
}

ssize_t send(int fd, const void *data, size_t size, int flags) {
    if (mode == 3 && getpid() != parent) { errno = EPERM; return -1; }
    ssize_t count = real_send(fd, data, size, flags);
    after_report(count);
    return count;
}

ssize_t sendmsg(int fd, const struct msghdr *message, int flags) {
    ssize_t count = real_sendmsg(fd, message, flags);
    if (!message->msg_controllen) after_report(count);
    return count;
}

static void interrupt_parent(void) {
    if (getpid() != parent) {
        if (prctl(PR_SET_PDEATHSIG, SIGKILL) || getppid() != parent) _exit(98);
    }
    if (mode == 1 && getpid() != parent && kill(parent, SIGINT)) _exit(95);
}
int execvp(const char *file, char *const argv[]) {
    interrupt_parent();
    return real_execvp(file, argv);
}
int execve(const char *file, char *const argv[], char *const envp[]) {
    interrupt_parent();
    return real_execve(file, argv, envp);
}
"""


@pytest.fixture(scope="module")
def launch_probe(tmp_path_factory):
    directory = tmp_path_factory.mktemp("native-launch-probe")
    source, library = directory / "probe.c", directory / "probe.so"
    source.write_text(PRELOAD)
    subprocess.run(
        [
            "cc",
            "-shared",
            "-fPIC",
            "-O2",
            "-Wall",
            "-Wextra",
            "-Werror",
            str(source),
            "-o",
            str(library),
            "-ldl",
            "-pthread",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return library


ISOLATED = r"""
import ctypes, errno, json, os, signal, subprocess, sys
from celesto_core import process

def children():
    with open('/proc/self/task/' + str(os.getpid()) + '/children') as file:
        return [int(pid) for pid in file.read().split()]

def cleanup():
    for pid in children():
        try:
            descriptor = os.pidfd_open(pid)
        except ProcessLookupError:
            continue
        try:
            # An auto-reaped child may disappear before pidfd_open. Never signal
            # a replacement that no longer belongs to this isolated interpreter.
            if pid not in children():
                continue
            signal.pidfd_send_signal(descriptor, signal.SIGKILL)
            try:
                os.waitid(os.P_PIDFD, descriptor, os.WEXITED)
            except ChildProcessError:
                pass
        finally:
            os.close(descriptor)

mode = sys.argv[1]
assert not children()
library = ctypes.CDLL(None)
if mode == 'clone-denied':
    assert not process.available(), 'availability missed denied CLONE_PIDFD'
    from celesto_core.errors import CoreUnavailableError
    with open(os.devnull, 'wb') as output:
        try:
            process.Process.spawn([sys.executable], output_fd=output.fileno())
        except CoreUnavailableError:
            pass
        else:
            raise AssertionError('denied clone did not prevent native selection')
    assert library.recovery_clones() > 0 and not children()
    print(json.dumps(dict(mode=mode, unavailable=True, cleaned=True)))
    sys.exit(0)
assert process.available(), 'Rebuild native extension from candidate'
if mode == 'ignored':
    signal.signal(signal.SIGCHLD, signal.SIG_IGN)
sigchld = signal.getsignal(signal.SIGCHLD)
sigint = signal.getsignal(signal.SIGINT)
library.recovery_snapshot_policy()
before = len(os.listdir('/proc/self/fd'))

# Never permit the public wrapper to relaunch through Popen.
subprocess.Popen = lambda *a, **kw: (_ for _ in ()).throw(AssertionError('relaunch'))
try:
    with open(os.devnull, 'wb') as output:
        if mode in ('publication', 'receipt', 'interrupt', 'stopped-error'):
            fired = []
            interruption = KeyboardInterrupt('original interruption')
            def profile(frame, event, function):
                target = 'spawn' if mode == 'publication' else 'check_launch'
                if event == 'c_return' and getattr(function, '__name__', '') == target:
                    sys.setprofile(None)
                    fired.append(True)
                    raise interruption
            if mode in ('publication', 'receipt'):
                sys.setprofile(profile)
            if mode == 'stopped-error':
                # A failing implementation hangs in native waitid; the deadline
                # terminates this interpreter and PDEATHSIG cleans its child.
                signal.alarm(5)
            try:
                process.Process.spawn(
                    ['/definitely-not-a-celesto-recovery-executable']
                    if mode == 'stopped-error'
                    else [sys.executable, '-c', 'import time; time.sleep(60)'],
                    output_fd=output.fileno(),
                )
            except KeyboardInterrupt as error:
                sys.setprofile(None)
                if mode in ('publication', 'receipt'):
                    assert fired and error is interruption
                selected = getattr(error, 'process', None)
                assert selected is not None, 'live child lost its owning handle'
                assert selected.pid in children() and selected.poll() is None
                assert len(children()) == 1, 'launch must happen exactly once'
                selected.kill()
                assert selected.wait(timeout=5) == -signal.SIGKILL
            else:
                raise AssertionError('launch interruption was not delivered')
            finally:
                sys.setprofile(None)
                signal.alarm(0)
        elif mode == 'failed-signal':
            from celesto_core import _ffi
            selected = _ffi._Process.spawn(
                ['/definitely-not-a-celesto-recovery-executable'],
                output.fileno(), None, None, [],
            )
            try:
                selected.check_launch()
            except FileNotFoundError as error:
                assert error.errno == errno.ENOENT
            else:
                raise AssertionError('signaled failed exec lost ENOENT')
            assert selected.returncode == -signal.SIGKILL
            assert selected.poll() == selected.wait(0) == -signal.SIGKILL
        else:
            try:
                process.Process.spawn(
                    ['/definitely-not-a-celesto-recovery-executable'],
                    output_fd=output.fileno(),
                )
            except FileNotFoundError as error:
                assert error.errno == errno.ENOENT
            else:
                raise AssertionError('failed exec did not preserve ENOENT')
            if mode == 'external':
                assert ctypes.CDLL(None).recovery_reaped() == 1
    assert not children(), 'failed launch left a child or zombie'
    assert len(os.listdir('/proc/self/fd')) == before
    assert signal.getsignal(signal.SIGCHLD) == sigchld
    assert signal.getsignal(signal.SIGINT) == sigint
    assert library.recovery_policy_unchanged() == 1
    print(json.dumps(dict(mode=mode, owned=True, errno_preserved=True, cleaned=True)))
finally:
    cleanup()
"""


@pytest.mark.parametrize(
    "mode",
    [
        "publication",
        "receipt",
        "interrupt",
        "normal",
        "ignored",
        "nocldwait",
        "external",
        "send-denied",
        "failed-signal",
        "clone-denied",
        "stopped-error",
    ],
)
def test_isolated_launch_recovery(mode, launch_probe, tmp_path):
    environment = dict(os.environ, LD_PRELOAD=str(launch_probe), CELESTO_RECOVERY_PROBE=mode)
    result = subprocess.run(
        [sys.executable, "-c", ISOLATED, mode],
        env=environment,
        capture_output=True,
        text=True,
        timeout=15,
    )
    (tmp_path / f"{mode}.json").write_text(result.stdout)
    (tmp_path / f"{mode}.stderr").write_text(result.stderr)
    assert result.returncode == 0, result.stdout + result.stderr
