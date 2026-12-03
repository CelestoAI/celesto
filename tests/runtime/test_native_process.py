"""Real disposable-child coverage for the native process ownership boundary."""

from __future__ import annotations

import concurrent.futures
import errno
import gc
import json
import os
import select
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from celesto.runtime import _process

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux process pilot")


def native():
    from celesto_core import process

    # Never silently skip a forced-native test on a wheel without the feature.
    assert process.available(), "Rebuild celesto-core: native process support is required"
    return process


def spawn(tmp_path, script, *args, env=None, cwd=None, pass_fds=()):
    with (tmp_path / "child.log").open("ab", buffering=0) as output:
        return native().Process.spawn(
            [sys.executable, "-c", script, *args],
            output_fd=output.fileno(),
            env=env,
            cwd=cwd,
            pass_fds=pass_fds,
        )


def cleanup(child):
    child.kill()
    child.wait(timeout=5)


def eventually(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def test_launch_contract(tmp_path):
    marker = tmp_path / "report.json"
    script = """
import json, os, signal, sys
with open(sys.argv[1], 'w') as f:
    json.dump(dict(argv=sys.argv[2:], env=dict(os.environ), cwd=os.getcwd(),
                   session=os.getsid(0), pid=os.getpid(), stdin=os.read(0, 1).hex()), f)
os.write(1, b'out:'); os.write(2, b'err')
sys.exit(23)
"""
    child = spawn(
        tmp_path, script, str(marker), "", "a b", "λ", env={"ONLY": "value"}, cwd=tmp_path
    )
    assert child.pid > 0
    assert child.wait(timeout=5) == 23
    assert child.poll() == child.returncode == child.wait(timeout=0) == 23
    report = json.loads(marker.read_text())
    assert report["argv"] == ["", "a b", "λ"]
    # Python adds LC_CTYPE at startup when the explicit environment has no locale.
    assert {k: v for k, v in report["env"].items() if k != "LC_CTYPE"} == {"ONLY": "value"}
    assert report["cwd"] == str(tmp_path)
    assert report["session"] == report["pid"] == child.pid
    assert report["stdin"] == ""
    assert (tmp_path / "child.log").read_bytes() == b"out:err"


def test_inherited_environment_and_early_exit(tmp_path, monkeypatch):
    monkeypatch.setenv("CELESTO_PROCESS_TEST", "present")
    child = spawn(tmp_path, "import os; assert os.environ['CELESTO_PROCESS_TEST'] == 'present'")
    eventually(lambda: child.poll() is not None)
    assert child.wait(timeout=0) == 0
    child.terminate()
    child.kill()
    assert child.poll() == 0


def test_spawn_failures_preserve_errno_and_fds(tmp_path):
    process = native()
    with (tmp_path / "output").open("wb") as output:
        before = len(os.listdir("/proc/self/fd"))
        for _ in range(5):
            with pytest.raises(FileNotFoundError) as missing:
                process.Process.spawn([str(tmp_path / "missing")], output_fd=output.fileno())
            assert missing.value.errno == errno.ENOENT
            with pytest.raises(FileNotFoundError):
                process.Process.spawn(
                    [sys.executable], output_fd=output.fileno(), cwd=tmp_path / "no"
                )
            with pytest.raises(OSError) as invalid:
                process.Process.spawn(
                    [sys.executable], output_fd=output.fileno(), pass_fds=(999999,)
                )
            assert invalid.value.errno == errno.EBADF
        assert len(os.listdir("/proc/self/fd")) == before


def test_wait_timeout_signals_and_concurrency(tmp_path):
    child = spawn(tmp_path, "import time; time.sleep(60)")
    try:
        with pytest.raises(subprocess.TimeoutExpired) as error:
            child.wait(timeout=0.02)
        assert error.value.cmd == child.args
        assert error.value.timeout == 0.02
        assert child.poll() is None and child.returncode is None
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            waits = [pool.submit(child.wait, timeout=5) for _ in range(6)]
            # An isolated native-entry handshake separately verifies GIL progress.
            assert child.poll() is None
            child.terminate()
            assert [f.result(timeout=6) for f in waits] == [-signal.SIGTERM] * 6
        assert child.poll() == -signal.SIGTERM
        child.kill()
    finally:
        cleanup(child)


def test_termination_escalates_for_ignored_term(tmp_path):
    marker = tmp_path / "ready"
    child = spawn(
        tmp_path,
        """
import pathlib, signal, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
pathlib.Path(sys.argv[1]).touch()
time.sleep(60)
""",
        str(marker),
    )
    try:
        eventually(marker.exists)
        child.terminate()
        with pytest.raises(subprocess.TimeoutExpired):
            child.wait(timeout=0.02)
        assert child.pid > 0 and child.poll() is None
        child.kill()
        assert child.wait(timeout=5) == -signal.SIGKILL
    finally:
        cleanup(child)


def test_external_exact_pid_reaping_is_safe(tmp_path):
    unrelated = subprocess.Popen([sys.executable, "-c", "raise SystemExit(37)"])
    child = spawn(tmp_path, "import time; time.sleep(60)")
    try:
        os.kill(child.pid, signal.SIGKILL)
        pid, status = os.waitpid(child.pid, 0)  # another manager owns recovery by PID
        assert pid == child.pid and os.waitstatus_to_exitcode(status) == -signal.SIGKILL
        assert child.poll() == child.wait(timeout=0) == 0  # Popen ECHILD parity
        child.kill()  # must not signal a potentially reused PID after ECHILD
        assert unrelated.wait(timeout=5) == 37  # native owner never waits for -1
    finally:
        cleanup(child)
        unrelated.wait(timeout=5)


def test_drop_survives_and_reaps_without_retaining_python_owner(tmp_path):
    read_fd, write_fd = os.pipe()
    receipt = tmp_path / "drop-completed"
    child = spawn(
        tmp_path,
        "import os,pathlib,sys; os.read(int(sys.argv[1]),1); "
        "pathlib.Path(sys.argv[2]).write_text(str(os.getpid()))",
        str(read_fd),
        str(receipt),
        pass_fds=(read_fd,),
    )
    pid = child.pid
    try:
        started = time.monotonic()
        del child
        gc.collect()
        assert time.monotonic() - started < 1
        os.kill(pid, 0)
        assert not receipt.exists()
        os.close(write_fd)
        write_fd = -1
        eventually(lambda: not Path(f"/proc/{pid}").exists())
        assert receipt.read_text() == str(pid)
        with pytest.raises(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)
    finally:
        os.close(read_fd)
        if write_fd >= 0:
            os.close(write_fd)


def test_descriptor_allowlist_and_parent_flags(tmp_path):
    read_fd, write_fd = os.pipe()
    foreign_fd = None
    child = None
    marker = tmp_path / "fds.json"
    script = """
import json, os, sys
foreign, allowed = map(int, sys.argv[2:])
try:
    os.fstat(foreign)
    foreign_open = True
except OSError:
    foreign_open = False
os.write(allowed, b'ok')
with open(sys.argv[1], 'w') as f:
    json.dump(foreign_open, f)
"""
    try:
        foreign_fd = os.open(tmp_path / "foreign", os.O_CREAT | os.O_RDWR, 0o600)
        os.set_inheritable(foreign_fd, True)
        child = spawn(
            tmp_path, script, str(marker), str(foreign_fd), str(write_fd), pass_fds=(write_fd,)
        )
        assert os.get_inheritable(foreign_fd)
        assert not os.get_inheritable(write_fd)
        os.close(write_fd)
        write_fd = -1
        assert child.wait(timeout=5) == 0
        assert select.select([read_fd], [], [], 5)[0], "child acknowledgment was not readable"
        assert os.read(read_fd, 2) == b"ok"
        assert json.loads(marker.read_text()) is False
    finally:
        if child is not None:
            cleanup(child)
        os.close(read_fd)
        if write_fd >= 0:
            os.close(write_fd)
        if foreign_fd is not None:
            os.close(foreign_fd)


def test_selection_guard_old_core_and_no_retry(tmp_path, monkeypatch):
    assert _process._NATIVE_PROCESS_ENABLED is False
    assert _process.native_available() == native().available()
    monkeypatch.setattr(_process, "native_available", lambda: False)
    assert not _process.use_native_process(eligible=True)
    monkeypatch.setattr(_process, "_NATIVE_PROCESS_ENABLED", True)
    assert not _process.use_native_process(eligible=True)
    with pytest.raises(RuntimeError, match="unavailable"):
        _process.use_native_process(eligible=True, required=True)
    monkeypatch.setattr(_process, "native_available", lambda: True)
    assert _process.use_native_process(eligible=True)
    assert not _process.use_native_process(eligible=False)
    with pytest.raises(RuntimeError, match="eligible"):
        _process.use_native_process(eligible=False, required=True)


def test_manager_close_detaches_without_retaining_manager(tmp_path):
    import weakref

    from celesto.vm import CelestoManager

    manager = CelestoManager(data_dir=tmp_path / "state", backend="qemu")
    reference = weakref.ref(manager)
    read_fd, write_fd = os.pipe()
    receipt = tmp_path / "manager-close-completed"
    output = (tmp_path / "manager.log").open("ab", buffering=0)
    child = native().Process.spawn(
        [
            sys.executable,
            "-c",
            "import os,pathlib,sys; os.read(int(sys.argv[1]),1); "
            "pathlib.Path(sys.argv[2]).write_text(str(os.getpid()))",
            str(read_fd),
            str(receipt),
        ],
        output_fd=output.fileno(),
        pass_fds=(read_fd,),
    )
    pid = child.pid
    manager._process_handles[pid] = child
    manager._log_files["qemu:test"] = output
    del child
    try:
        started = time.monotonic()
        manager.close()
        manager.close()
        assert time.monotonic() - started < 1
        assert output.closed and not manager._process_handles and not manager._log_files
        del manager
        gc.collect()
        assert reference() is None
        os.kill(pid, 0)
        assert not receipt.exists()
        os.close(write_fd)
        write_fd = -1
        eventually(lambda: not Path(f"/proc/{pid}").exists())
        assert receipt.read_text() == str(pid)
    finally:
        os.close(read_fd)
        if write_fd >= 0:
            os.close(write_fd)


def test_ambiguous_native_failure_never_relaunches(tmp_path, monkeypatch):
    process = native()
    original = process._ffi._Process
    owners = []
    marker = tmp_path / "submitted"

    class FailingOwner:
        @staticmethod
        def spawn(*args):
            owner = original.spawn(*args)
            owners.append(owner)  # retain the selected owner for test recovery
            raise OSError("injected error after native spawn")

    monkeypatch.setattr(process._ffi, "_Process", FailingOwner)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("duplicate Python launch"))
    try:
        with pytest.raises(OSError, match="after native spawn"):
            spawn(
                tmp_path,
                "import pathlib,sys; pathlib.Path(sys.argv[1]).write_text('once')",
                str(marker),
            )
        assert len(owners) == 1
        assert owners[0].wait(5.0) == 0
        assert marker.read_text() == "once"
    finally:
        for owner in owners:
            owner.kill()
            owner.wait(5.0)


def test_high_descriptor_allowlist_closes_unrelated_fd(tmp_path):
    script = r"""
import fcntl, json, os, resource, select, sys
from contextlib import ExitStack
from celesto_core import process

soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
required = 4097
assert hard == resource.RLIM_INFINITY or hard >= required, (
    f'High-descriptor qualification requires RLIMIT_NOFILE hard >= {required}; got {hard}'
)
# Exercise the common low-soft-limit host without changing pytest's limits.
resource.setrlimit(resource.RLIMIT_NOFILE, (1024, hard))
soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
if soft != resource.RLIM_INFINITY and soft < required:
    resource.setrlimit(resource.RLIMIT_NOFILE, (required, hard))
before = len(os.listdir('/proc/self/fd'))

with ExitStack() as stack:
    read_fd, write_fd = os.pipe()
    reader = stack.enter_context(os.fdopen(read_fd, 'rb', buffering=0))
    writer = stack.enter_context(os.fdopen(write_fd, 'wb', buffering=0))
    allowed = stack.enter_context(os.fdopen(
        fcntl.fcntl(write_fd, fcntl.F_DUPFD_CLOEXEC, 2048), 'wb', buffering=0,
    ))
    foreign = stack.enter_context(os.fdopen(
        fcntl.fcntl(write_fd, fcntl.F_DUPFD, 4096), 'wb', buffering=0,
    ))
    high_allowed, high_foreign = allowed.fileno(), foreign.fileno()
    output = stack.enter_context(open(sys.argv[1], 'wb'))
    child = process.Process.spawn(
        [sys.executable, '-c', '''
import os, sys
allowed, foreign = map(int, sys.argv[1:])
os.write(allowed, b'high')
try:
    os.fstat(foreign)
except OSError:
    pass
else:
    raise SystemExit(99)
''', str(high_allowed), str(high_foreign)],
        output_fd=output.fileno(), pass_fds=(high_allowed,),
    )
    def cleanup():
        child.kill()
        child.wait(timeout=5)
    stack.callback(cleanup)
    assert not os.get_inheritable(high_allowed)
    assert os.get_inheritable(high_foreign)
    allowed.close()
    foreign.close()
    writer.close()
    assert child.wait(timeout=5) == 0
    assert select.select([reader], [], [], 5)[0], 'child acknowledgment was not readable'
    assert reader.read(4) == b'high'
assert len(os.listdir('/proc/self/fd')) == before
print(json.dumps(dict(allowed=high_allowed, foreign=high_foreign, acknowledged=True)))
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path / "high-descriptor.log")],
        capture_output=True,
        text=True,
        timeout=15,
    )
    (tmp_path / "high-descriptor.json").write_text(result.stdout)
    (tmp_path / "high-descriptor.stderr").write_text(result.stderr)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout)["acknowledged"]


def test_repeated_launch_drop_and_wait_do_not_leak(tmp_path):
    before = len(os.listdir("/proc/self/fd"))
    pids = []
    for index in range(20):
        child = spawn(tmp_path, "pass")
        pids.append(child.pid)
        if index % 2:
            assert child.wait(timeout=5) == 0
        del child
    gc.collect()
    eventually(
        lambda: (
            all(not Path(f"/proc/{pid}").exists() for pid in pids)
            and len(os.listdir("/proc/self/fd")) == before
        )
    )
    for pid in pids:
        with pytest.raises(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)


def test_filesystem_encoded_argv_environment_and_cwd_are_lossless(tmp_path):
    raw = os.fsdecode(b"byte-\xff")
    directory = tmp_path / raw
    directory.mkdir()
    child = spawn(
        tmp_path,
        """
import os, sys
assert os.fsencode(sys.argv[1]) == b'byte-\\xff'
assert os.fsencode(os.environ['RAW']) == b'byte-\\xff'
assert os.fsencode(os.path.basename(os.getcwd())) == b'byte-\\xff'
""",
        raw,
        env={"RAW": raw},
        cwd=directory,
    )
    assert child.wait(timeout=5) == 0


def test_pidfd_capture_failure_retains_owner_and_recovers(tmp_path):
    """Exhaust only an isolated caller after spawn and before pidfd receipt."""
    script = r"""
import errno, json, os, resource, sys
from celesto_core import process

original = process._ffi._Process
owners, descriptors = [], []
limits = resource.getrlimit(resource.RLIMIT_NOFILE)

class LimitedReceipt:
    @staticmethod
    def spawn(*args):
        owner = original.spawn(*args)
        owners.append(owner)
        resource.setrlimit(resource.RLIMIT_NOFILE, (128, limits[1]))
        try:
            while True:
                descriptors.append(os.open('/dev/null', os.O_RDONLY | os.O_CLOEXEC))
        except OSError as error:
            assert error.errno == errno.EMFILE
        return owner

process._ffi._Process = LimitedReceipt
selected = None
try:
    with open(sys.argv[1], 'wb') as log:
        try:
            process.Process.spawn(
                [sys.executable, '-c', 'import time; time.sleep(60)'],
                output_fd=log.fileno(),
            )
        except process.ProcessLaunchError as error:
            assert error.errno == errno.EMFILE
            selected = error.process
            assert selected.pid == owners[0].pid
        else:
            raise AssertionError('A failed pidfd receipt must expose its owning handle')
finally:
    for descriptor in descriptors:
        os.close(descriptor)
    resource.setrlimit(resource.RLIMIT_NOFILE, limits)

try:
    assert selected is not None and len(owners) == 1
    assert selected.poll() is None
    selected.terminate()
    assert selected.wait(timeout=5) == -15
    print(json.dumps(dict(pid=selected.pid, recovered=True, returncode=selected.returncode)))
finally:
    for owner in owners:
        owner.kill()
        owner.wait(5.0)
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path / "capture.log")],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    receipt = json.loads(result.stdout)
    assert receipt["recovered"] and receipt["returncode"] == -signal.SIGTERM
    (tmp_path / "pidfd-recovery.json").write_text(result.stdout)


def test_external_reap_before_pidfd_receipt_retains_original_identity(tmp_path):
    """Even an already-reaped child must deliver its original pidfd."""
    process = native()
    with (tmp_path / "raw.log").open("wb") as output:
        owner = process._ffi._Process.spawn(
            [sys.executable, "-c", "raise SystemExit(29)"], output.fileno(), None, None, []
        )
    pid, status = os.waitpid(owner.pid, 0)
    assert pid == owner.pid and os.waitstatus_to_exitcode(status) == 29
    owner.check_launch()
    assert owner.poll() == owner.wait(0.0) == 0
    owner.kill()
    unrelated = subprocess.Popen([sys.executable, "-c", "raise SystemExit(37)"])
    assert unrelated.wait(timeout=5) == 37


def test_closed_parent_standard_streams_do_not_clobber_identity_socket(tmp_path):
    script = r"""
import os, sys
from celesto_core import process
for descriptor in (0, 1, 2):
    os.close(descriptor)
with open(sys.argv[1], 'wb') as output:
    child = process.Process.spawn(
        [sys.executable, '-c',
         "import pathlib,sys; pathlib.Path(sys.argv[1]).touch()", sys.argv[2]],
        output_fd=output.fileno(),
    )
    try:
        for descriptor in (1, 2):
            try:
                os.fstat(descriptor)
            except OSError:
                pass
            else:
                raise AssertionError('A private identity descriptor occupied a standard stream')
        assert child.wait(timeout=5) == 0
    except BaseException as error:
        os.write(output.fileno(), repr(error).encode())
        raise
    finally:
        child.kill()
        child.wait(timeout=5)
"""
    receipt = tmp_path / "closed-stdio-completed"
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path / "closed-stdio.log"), str(receipt)],
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == 0, (result.stderr, (tmp_path / "closed-stdio.log").read_bytes())
    assert receipt.exists()


def test_drop_with_pending_pidfd_receipt_retries_and_reaps(tmp_path):
    script = r"""
import errno, gc, json, os, pathlib, resource, sys, time
from celesto_core import process

read_fd, write_fd = os.pipe()
limits = resource.getrlimit(resource.RLIMIT_NOFILE)
descriptors = []
receipt = pathlib.Path(sys.argv[2])
with open(sys.argv[1], 'wb') as output:
    owner = process._ffi._Process.spawn(
        [sys.executable, '-c',
         'import os,pathlib,sys; os.read(int(sys.argv[1]),1); '
         'pathlib.Path(sys.argv[2]).write_text(str(os.getpid()))', str(read_fd), str(receipt)],
        output.fileno(), None, None, [read_fd],
    )
    pid = owner.pid
    os.close(read_fd)
    try:
        resource.setrlimit(resource.RLIMIT_NOFILE, (128, limits[1]))
        try:
            while True:
                descriptors.append(os.open('/dev/null', os.O_RDONLY | os.O_CLOEXEC))
        except OSError as error:
            assert error.errno == errno.EMFILE
        try:
            owner.check_launch()
        except OSError as error:
            assert error.errno == errno.EMFILE
        else:
            raise AssertionError('Expected pending pidfd under FD exhaustion')
        started = time.monotonic()
        del owner
        gc.collect()
        assert time.monotonic() - started < 1
        os.kill(pid, 0)
        assert not receipt.exists()
    finally:
        for descriptor in descriptors:
            os.close(descriptor)
        resource.setrlimit(resource.RLIMIT_NOFILE, limits)
        os.close(write_fd)

deadline = time.monotonic() + 5
while os.path.exists('/proc/' + str(pid)):
    assert time.monotonic() < deadline
    time.sleep(0.01)
assert receipt.read_text() == str(pid), 'child did not survive owner drop until release'
try:
    os.waitpid(pid, os.WNOHANG)
except ChildProcessError:
    pass
else:
    raise AssertionError('Native reaper left the child unreaped')
print(json.dumps(dict(pid=pid, detached=True, reaped=True)))
"""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            script,
            str(tmp_path / "pending-drop.log"),
            str(tmp_path / "pending-drop-completed"),
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["reaped"]
    (tmp_path / "pending-drop.json").write_text(result.stdout)


def test_raw_fork_keeps_parent_owner_and_selects_python_in_child(tmp_path):
    script = r"""
import gc, json, os, sys
from celesto.runtime import _process
from celesto_core import process

with open(sys.argv[1], 'wb') as output:
    owner = process.Process.spawn(
        [sys.executable, '-c', 'import time; time.sleep(60)'], output_fd=output.fileno()
    )
try:
    forked = os.fork()
    if forked == 0:
        try:
            assert not process.available()
            _process._NATIVE_PROCESS_ENABLED = True
            assert not _process.use_native_process(eligible=True)
            try:
                owner.poll()
            except ChildProcessError:
                pass
            else:
                raise AssertionError('A fork child cannot use its parent native owner')
            pid = owner.pid
            del owner
            gc.collect()
            os.kill(pid, 0)
            os._exit(0)
        except BaseException as error:
            os.write(2, repr(error).encode())
            os._exit(1)
    waited, status = os.waitpid(forked, 0)
    assert waited == forked and status == 0
    assert process.available() and owner.poll() is None
    print(json.dumps(dict(pid=owner.pid, parent_owner_retained=True, fork_child_python=True)))
finally:
    owner.kill()
    owner.wait(timeout=5)
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path / "fork.log")],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["parent_owner_retained"]
    (tmp_path / "fork-owner.json").write_text(result.stdout)
