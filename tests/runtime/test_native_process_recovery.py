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

Interruption fidelity: raise retained OSError and TimeoutError instances at
publication, receipt and an actual exec-time signal. Repeat with an interruption
subclass rejecting normal owner assignment. Preserve identity and recoverable
ownership for Python errors while native receipt errors retain their own API.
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
#include <stdatomic.h>
#include <stdlib.h>
#include <string.h>
#include <sys/types.h>
#include <sys/prctl.h>
#include <sys/socket.h>
#include <sys/wait.h>
#include <unistd.h>

static pid_t parent;
static int mode, requests[2], replies[2], reaped, clones, stopped_report_seen;
static pid_t last_child;
static int wait_entered, wait_release;
static atomic_int wait_armed;
static struct sigaction original_chld, original_int;
static pid_t (*real_waitpid)(pid_t, int *, int);
static int (*real_waitid)(idtype_t, id_t, siginfo_t *, int);
static int (*real_execvp)(const char *, char *const []);
static int (*real_execve)(const char *, char *const [], char *const []);
static ssize_t (*real_send)(int, const void *, size_t, int);
static ssize_t (*real_sendto)(int, const void *, size_t, int, const struct sockaddr *, socklen_t);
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
    real_sendto = dlsym(RTLD_NEXT, "sendto");
    real_recv = dlsym(RTLD_NEXT, "recv");
    real_sendmsg = dlsym(RTLD_NEXT, "sendmsg");
    real_clone = dlsym(RTLD_NEXT, "clone");
    const char *setting = getenv("CELESTO_RECOVERY_PROBE");
    if (!setting) return;
    if (!strcmp(setting, "interrupt") || !strcmp(setting, "oserror-interrupt") ||
        !strcmp(setting, "timeout-interrupt") || !strcmp(setting, "restricted-interrupt"))
        mode = 1;
    if (!strcmp(setting, "send-denied")) mode = 3;
    if (!strcmp(setting, "failed-signal")) mode = 4;
    if (!strcmp(setting, "clone-denied")) mode = 5;
    if (!strcmp(setting, "stopped-error")) mode = 6;
    if (!strcmp(setting, "wait-gil")) mode = 7;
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
    if (mode == 7 && getpid() == parent && type == P_PIDFD &&
        options == (WEXITED | WNOHANG) && atomic_exchange(&wait_armed, 0)) {
        char byte = 'W';
        if (write(wait_entered, &byte, 1) != 1 ||
            read(wait_release, &byte, 1) != 1 || byte != 'G') _exit(100);
    }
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

void recovery_arm_wait(int entered, int release) {
    wait_entered = entered;
    wait_release = release;
    atomic_store(&wait_armed, 1);
}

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
    if (mode == 6 && getpid() == parent && last_child > 0 && !stopped_report_seen &&
        (flags & MSG_PEEK) && count == (ssize_t)sizeof(int)) {
        stopped_report_seen = 1;
        int status;
        if (real_waitpid(last_child, &status, WUNTRACED) != last_child ||
            !WIFSTOPPED(status) || kill(parent, SIGINT)) _exit(99);
    }
    return count;
}

ssize_t send(int fd, const void *data, size_t size, int flags) {
    if (mode == 3) { errno = EPERM; return -1; }
    ssize_t count = real_send(fd, data, size, flags);
    after_report(count);
    return count;
}

ssize_t sendto(int fd, const void *data, size_t size, int flags,
               const struct sockaddr *address, socklen_t length) {
    if (mode == 3) { errno = EPERM; return -1; }
    ssize_t count = real_sendto(fd, data, size, flags, address, length);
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
library = ctypes.CDLL(None, use_errno=True)
if mode == 'send-denied':
    import socket
    sender, receiver = socket.socketpair()
    with sender, receiver:
        # Prove both interposed entry points deny this interpreter too, while
        # sendmsg remains a working control for preflight and the child report.
        for name in ('send', 'sendto'):
            arguments = (sender.fileno(), ctypes.c_char_p(b'control'), ctypes.c_size_t(7), 0)
            if name == 'sendto':
                arguments += (ctypes.c_void_p(), ctypes.c_uint(0))
            assert getattr(library, name)(*arguments) == -1
            assert ctypes.get_errno() == errno.EPERM
        assert sender.sendmsg([b'control']) == 7
        assert receiver.recv(7) == b'control'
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
boundary = mode
interruption = KeyboardInterrupt('original interruption')
if mode.startswith(('oserror-', 'timeout-', 'restricted-')):
    kind, boundary = mode.split('-', 1)
    if kind == 'oserror':
        interruption = OSError(errno.EINTR, 'original interruption')
    elif kind == 'timeout':
        interruption = TimeoutError(errno.ETIMEDOUT, 'original interruption')
    else:
        class RestrictedInterruption(KeyboardInterrupt):
            def __setattr__(self, name, value):
                if name == 'process':
                    raise AttributeError('normal owner assignment is forbidden')
                super().__setattr__(name, value)
        interruption = RestrictedInterruption('original interruption')
if boundary in ('interrupt', 'stopped-error', 'wait-interrupt'):
    def interrupt_handler(signum, frame):
        raise interruption
    signal.signal(signal.SIGINT, interrupt_handler)
sigchld = signal.getsignal(signal.SIGCHLD)
sigint = signal.getsignal(signal.SIGINT)
library.recovery_snapshot_policy()
before = len(os.listdir('/proc/self/fd'))

# Never permit the public wrapper to relaunch through Popen.
subprocess.Popen = lambda *a, **kw: (_ for _ in ()).throw(AssertionError('relaunch'))
try:
    with open(os.devnull, 'wb') as output:
        if mode == 'wait-interrupt':
            import threading, time
            selected = process.Process.spawn(
                [sys.executable, '-c', 'import time; time.sleep(60)'],
                output_fd=output.fileno(),
            )
            interrupt = threading.Timer(0.05, lambda: os.kill(os.getpid(), signal.SIGINT))
            watchdog = threading.Timer(1.0, selected.kill)
            try:
                started = time.monotonic()
                interrupt.start()
                watchdog.start()
                try:
                    selected.wait()
                except KeyboardInterrupt as error:
                    assert error is interruption
                else:
                    raise AssertionError('blocking wait was not interrupted')
                assert time.monotonic() - started < 0.5
                assert selected.poll() is None
            finally:
                interrupt.cancel()
                watchdog.cancel()
                interrupt.join()
                watchdog.join()
                selected.kill()
                selected.wait(timeout=5)
        elif mode == 'wait-gil':
            import pathlib, select, threading
            from contextlib import ExitStack
            with ExitStack() as stack:
                def pipe():
                    read_fd, write_fd = os.pipe()
                    stack.callback(os.close, read_fd)
                    stack.callback(os.close, write_fd)
                    return read_fd, write_fd
                child_read, child_write = pipe()
                entered_read, entered_write = pipe()
                release_read, release_write = pipe()
                selected = process.Process.spawn(
                    [sys.executable, '-c', 'import os,sys; os.read(int(sys.argv[1]),1)',
                     str(child_read)], output_fd=output.fileno(), pass_fds=(child_read,),
                )
                results, errors = [], []
                def wait():
                    try:
                        results.append(selected.wait(timeout=5))
                    except BaseException as error:
                        errors.append(error)
                worker = threading.Thread(target=wait)
                library.recovery_arm_wait(entered_write, release_read)
                try:
                    worker.start()
                    assert select.select([entered_read], [], [], 5)[0], 'native wait not entered'
                    assert os.read(entered_read, 1) == b'W'
                    # This Python progress happens while the worker is held
                    # inside libc waitid called by the real native owner.
                    assert selected.pid in children()
                    state = pathlib.Path('/proc', str(selected.pid), 'stat').read_text()
                    assert state.rsplit(') ', 1)[1].split()[0] not in ('Z', 'X')
                    pathlib.Path(sys.argv[2], 'wait-gil-progress.json').write_text(
                        json.dumps(dict(pid=selected.pid, native_wait_active=True, progressed=True))
                    )
                finally:
                    os.write(release_write, b'G')
                    selected.terminate()
                    worker.join(timeout=6)
                    selected.kill()
                    selected.wait(timeout=5)
                assert not worker.is_alive() and not errors
                assert results == [-signal.SIGTERM]
        elif boundary in ('publication', 'receipt', 'interrupt', 'stopped-error'):
            fired = []
            def profile(frame, event, function):
                targets = ('spawn',) if boundary == 'publication' else (
                    'check_launch', 'check_launch_error',
                )
                if event == 'c_return' and getattr(function, '__name__', '') in targets:
                    sys.setprofile(None)
                    fired.append(True)
                    raise interruption
            if boundary in ('publication', 'receipt'):
                sys.setprofile(profile)
            if boundary == 'stopped-error':
                # A failing implementation hangs in native waitid; the deadline
                # terminates this interpreter and PDEATHSIG cleans its child.
                signal.alarm(5)
            try:
                process.Process.spawn(
                    ['/definitely-not-a-celesto-recovery-executable']
                    if boundary == 'stopped-error'
                    else [sys.executable, '-c', 'import time; time.sleep(60)'],
                    output_fd=output.fileno(),
                )
            except BaseException as error:
                sys.setprofile(None)
                assert error is interruption, (type(error), type(interruption))
                if boundary in ('publication', 'receipt'):
                    assert fired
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
        "oserror-publication",
        "oserror-receipt",
        "oserror-interrupt",
        "timeout-publication",
        "timeout-receipt",
        "timeout-interrupt",
        "restricted-publication",
        "restricted-receipt",
        "restricted-interrupt",
        "wait-interrupt",
        "wait-gil",
    ],
)
def test_isolated_launch_recovery(mode, launch_probe, tmp_path):
    environment = dict(os.environ, LD_PRELOAD=str(launch_probe), CELESTO_RECOVERY_PROBE=mode)
    result = subprocess.run(
        [sys.executable, "-c", ISOLATED, mode, str(tmp_path)],
        env=environment,
        capture_output=True,
        text=True,
        timeout=15,
    )
    (tmp_path / f"{mode}.json").write_text(result.stdout)
    (tmp_path / f"{mode}.stderr").write_text(result.stderr)
    assert result.returncode == 0, result.stdout + result.stderr
