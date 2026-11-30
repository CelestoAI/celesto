//! Linux child ownership, independent of Python and async executors.
//!
//! The child sends its own pidfd before exec. Every subsequent wait and signal
//! uses that identity, even if another manager reaps it and its PID is reused.

use std::ffi::OsString;
use std::fs::File;
use std::io;
use std::mem::ManuallyDrop;
use std::os::fd::{AsRawFd, BorrowedFd, FromRawFd, OwnedFd, RawFd};
use std::os::unix::net::UnixDatagram;
use std::os::unix::process::CommandExt;
use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicU32, Ordering};
use std::sync::{Mutex, OnceLock, mpsc};
use std::thread;
use std::time::{Duration, Instant};

const CLOSE_RANGE_CLOEXEC: libc::c_uint = 4;

fn same_process() -> bool {
    static CREATOR: AtomicU32 = AtomicU32::new(0);
    // SAFETY: getpid has no pointers or side effects. Set this before reaper
    // initialization so a raw-fork child never enters an inherited OnceLock.
    let current = unsafe { libc::getpid() } as u32;
    match CREATOR.compare_exchange(0, current, Ordering::Relaxed, Ordering::Relaxed) {
        Ok(_) => true,
        Err(creator) => creator == current,
    }
}

fn above_stdio(descriptor: OwnedFd) -> io::Result<OwnedFd> {
    if descriptor.as_raw_fd() >= 3 {
        return Ok(descriptor);
    }
    // SAFETY: duplicate a valid identity descriptor above standard-stream slots.
    let duplicate = unsafe { libc::fcntl(descriptor.as_raw_fd(), libc::F_DUPFD_CLOEXEC, 3) };
    if duplicate == -1 {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: fcntl returned a new, exclusively owned descriptor.
    Ok(unsafe { OwnedFd::from_raw_fd(duplicate) })
}

fn identity_channel() -> io::Result<(UnixDatagram, UnixDatagram)> {
    let (receiver, sender) = UnixDatagram::pair()?;
    Ok((
        UnixDatagram::from(above_stdio(receiver.into())?),
        UnixDatagram::from(above_stdio(sender.into())?),
    ))
}

/// Inputs for the existing detached QEMU launch contract. No shell or callbacks.
/// The caller retains its output and allowlisted FDs through spawn's return.
pub struct LaunchSpec<'a> {
    pub argv: &'a [OsString],
    pub environment: Option<&'a [(OsString, OsString)]>,
    pub cwd: Option<&'a PathBuf>,
    pub output: BorrowedFd<'a>,
    pub pass_fds: &'a [RawFd],
}

// This function also runs after fork: stack data and async-signal-safe syscalls
// only, including every error path. The socket belongs to the trusted launcher.
fn send_self_identity(socket: RawFd) -> io::Result<()> {
    // SAFETY: syscall arguments and stack-backed message buffers remain valid.
    unsafe {
        let pidfd = libc::syscall(libc::SYS_pidfd_open, libc::getpid(), 0u32);
        if pidfd == -1 {
            return Err(io::Error::last_os_error());
        }
        let mut byte = b'P';
        let mut iovec = libc::iovec {
            iov_base: (&mut byte as *mut u8).cast(),
            iov_len: 1,
        };
        let mut control = [0usize; 4]; // naturally aligned, room for one descriptor
        let mut message: libc::msghdr = std::mem::zeroed();
        message.msg_iov = &mut iovec;
        message.msg_iovlen = 1;
        message.msg_control = control.as_mut_ptr().cast();
        message.msg_controllen = libc::CMSG_SPACE(std::mem::size_of::<RawFd>() as u32) as usize;
        let header = libc::CMSG_FIRSTHDR(&message);
        (*header).cmsg_level = libc::SOL_SOCKET;
        (*header).cmsg_type = libc::SCM_RIGHTS;
        (*header).cmsg_len = libc::CMSG_LEN(std::mem::size_of::<RawFd>() as u32) as usize;
        libc::CMSG_DATA(header)
            .cast::<RawFd>()
            .write_unaligned(pidfd as RawFd);
        let result = loop {
            let count = libc::sendmsg(socket, &message, libc::MSG_NOSIGNAL);
            if count == 1 {
                break Ok(());
            }
            let error = if count == -1 {
                io::Error::last_os_error()
            } else {
                io::Error::from_raw_os_error(libc::EIO)
            };
            if error.raw_os_error() != Some(libc::EINTR) {
                break Err(error);
            }
        };
        libc::close(pidfd as RawFd);
        result
    }
}

fn receive_identity(socket: RawFd) -> io::Result<OwnedFd> {
    // SAFETY: aligned stack buffers; only our pre-exec child writes this socket.
    unsafe {
        let mut byte = 0u8;
        let mut iovec = libc::iovec {
            iov_base: (&mut byte as *mut u8).cast(),
            iov_len: 1,
        };
        let mut control = [0usize; 4];
        let mut message: libc::msghdr = std::mem::zeroed();
        message.msg_iov = &mut iovec;
        message.msg_iovlen = 1;
        message.msg_control = control.as_mut_ptr().cast();
        message.msg_controllen = std::mem::size_of_val(&control);
        // PEEK is essential: if EMFILE prevents descriptor receipt, the original
        // pidfd stays queued in the kernel for recovery through this same owner.
        let count = libc::recvmsg(
            socket,
            &mut message,
            libc::MSG_PEEK | libc::MSG_CMSG_CLOEXEC | libc::MSG_DONTWAIT,
        );
        if count == -1 {
            return Err(io::Error::last_os_error());
        }
        if message.msg_flags & libc::MSG_CTRUNC != 0 {
            return Err(io::Error::from_raw_os_error(libc::EMFILE));
        }
        let header = libc::CMSG_FIRSTHDR(&message);
        if count != 1
            || byte != b'P'
            || header.is_null()
            || (*header).cmsg_level != libc::SOL_SOCKET
            || (*header).cmsg_type != libc::SCM_RIGHTS
            || (*header).cmsg_len != libc::CMSG_LEN(std::mem::size_of::<RawFd>() as u32) as usize
        {
            return Err(io::Error::from_raw_os_error(libc::EPROTO));
        }
        let fd = libc::CMSG_DATA(header).cast::<RawFd>().read_unaligned();
        above_stdio(OwnedFd::from_raw_fd(fd))
    }
}

/// Probe the exact kernel operations before selecting the native owner.
pub fn available() -> bool {
    if !same_process() {
        return false;
    }
    // SAFETY: empty descriptor range; Linux FDs cannot reach UINT_MAX. No parent
    // descriptor flags are changed, and the signal probe sends only signal zero.
    unsafe {
        if libc::syscall(
            libc::SYS_close_range,
            u32::MAX,
            u32::MAX,
            CLOSE_RANGE_CLOEXEC,
        ) != 0
        {
            return false;
        }
        let Ok((receiver, sender)) = identity_channel() else {
            return false;
        };
        if send_self_identity(sender.as_raw_fd()).is_err() {
            return false;
        }
        let Ok(identity) = receive_identity(receiver.as_raw_fd()) else {
            return false;
        };
        if libc::syscall(
            libc::SYS_pidfd_send_signal,
            identity.as_raw_fd(),
            0,
            std::ptr::null::<libc::siginfo_t>(),
            0u32,
        ) != 0
        {
            return false;
        }
        let mut info: libc::siginfo_t = std::mem::zeroed();
        libc::waitid(
            libc::P_PIDFD,
            identity.as_raw_fd() as libc::id_t,
            &mut info,
            libc::WEXITED | libc::WNOHANG,
        ) == -1
            && io::Error::last_os_error().raw_os_error() == Some(libc::ECHILD)
    }
}

enum Identity {
    Pending(UnixDatagram),
    Ready(OwnedFd),
}

impl Identity {
    fn fd(&mut self) -> io::Result<RawFd> {
        if let Self::Pending(socket) = self {
            let descriptor = receive_identity(socket.as_raw_fd())?;
            // Replacing Pending closes the socket and releases the queued copy.
            *self = Self::Ready(descriptor);
        }
        match self {
            Self::Ready(descriptor) => Ok(descriptor.as_raw_fd()),
            Self::Pending(_) => unreachable!(),
        }
    }

    fn poll(&mut self) -> io::Result<Option<i32>> {
        let descriptor = self.fd()?;
        // SAFETY: valid owned pidfd and writable siginfo; no numeric PID lookup.
        unsafe {
            loop {
                let mut info: libc::siginfo_t = std::mem::zeroed();
                if libc::waitid(
                    libc::P_PIDFD,
                    descriptor as libc::id_t,
                    &mut info,
                    libc::WEXITED | libc::WNOHANG,
                ) == 0
                {
                    if info.si_pid() == 0 {
                        return Ok(None);
                    }
                    return Ok(Some(if info.si_code == libc::CLD_EXITED {
                        info.si_status()
                    } else {
                        -info.si_status()
                    }));
                }
                let error = io::Error::last_os_error();
                match error.raw_os_error() {
                    Some(libc::EINTR) => continue,
                    // Popen-compatible unknown status after an external reap.
                    Some(libc::ECHILD) => return Ok(Some(0)),
                    _ => return Err(error),
                }
            }
        }
    }
}

fn reaper() -> io::Result<&'static mpsc::Sender<Identity>> {
    static REAPER: OnceLock<io::Result<mpsc::Sender<Identity>>> = OnceLock::new();
    REAPER
        .get_or_init(|| {
            let (sender, receiver) = mpsc::channel::<Identity>();
            thread::Builder::new()
                .name("celesto-child-reaper".into())
                .spawn(move || {
                    let mut children: Vec<Identity> = Vec::new();
                    loop {
                        let received = if children.is_empty() {
                            receiver
                                .recv()
                                .map_err(|_| mpsc::RecvTimeoutError::Disconnected)
                        } else {
                            receiver.recv_timeout(Duration::from_millis(10))
                        };
                        match received {
                            Ok(child) => children.push(child),
                            Err(mpsc::RecvTimeoutError::Timeout) => (),
                            Err(mpsc::RecvTimeoutError::Disconnected) => return,
                        }
                        children.retain_mut(|child| !matches!(child.poll(), Ok(Some(_))));
                    }
                })?;
            Ok(sender)
        })
        .as_ref()
        .map_err(|error| io::Error::new(error.kind(), error.to_string()))
}

struct State {
    child: Option<Identity>,
    returncode: Option<i32>,
}

/// One owning identity. PID is observation/recovery metadata, never a wait target.
pub struct Process {
    pid: u32,
    state: ManuallyDrop<Mutex<State>>,
    reaper: &'static mpsc::Sender<Identity>,
}

impl Process {
    /// Launch once. After return, check_launch reports descriptor-receipt errors
    /// without relinquishing this owner; poll/signal can retry the same receipt.
    pub fn spawn(spec: LaunchSpec<'_>) -> io::Result<Self> {
        let executable = spec.argv.first().ok_or_else(|| {
            io::Error::new(
                io::ErrorKind::InvalidInput,
                "process argv must not be empty",
            )
        })?;
        if !std::path::Path::new(executable).is_absolute() {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "executable must be absolute",
            ));
        }
        if !available() {
            return Err(io::Error::new(
                io::ErrorKind::Unsupported,
                "native process launch is unavailable",
            ));
        }
        for &fd in spec.pass_fds {
            if fd < 3 {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidInput,
                    "pass_fds must be at least 3",
                ));
            }
            // SAFETY: validates the caller's still-borrowed descriptor.
            if unsafe { libc::fcntl(fd, libc::F_GETFD) } == -1 {
                return Err(io::Error::last_os_error());
            }
        }
        let reaper = reaper()?; // must exist before any child does
        let (receiver, sender) = identity_channel()?;
        let output = File::from(spec.output.try_clone_to_owned()?);
        let errors = output.try_clone()?;
        let mut command = Command::new(executable);
        command
            .args(&spec.argv[1..])
            .stdin(Stdio::null())
            .stdout(output)
            .stderr(errors);
        if let Some(environment) = spec.environment {
            command
                .env_clear()
                .envs(environment.iter().map(|(key, value)| (key, value)));
        }
        if let Some(cwd) = spec.cwd {
            command.current_dir(cwd);
        }
        let pass_fds = spec.pass_fds.to_vec();
        // SAFETY: child code uses only stack data and async-signal-safe syscalls,
        // including the identity handoff; no Python callbacks, allocation or locks.
        unsafe {
            command.pre_exec(move || {
                if libc::setsid() == -1 {
                    return Err(io::Error::last_os_error());
                }
                libc::signal(libc::SIGPIPE, libc::SIG_DFL);
                libc::signal(libc::SIGXFSZ, libc::SIG_DFL);
                // Preserve the private exec-error and handoff sockets until exec,
                // while closing every unrelated FD even during concurrent opens.
                if libc::syscall(libc::SYS_close_range, 3u32, u32::MAX, CLOSE_RANGE_CLOEXEC) != 0 {
                    return Err(io::Error::last_os_error());
                }
                for &fd in &pass_fds {
                    let flags = libc::fcntl(fd, libc::F_GETFD);
                    if flags == -1
                        || libc::fcntl(fd, libc::F_SETFD, flags & !libc::FD_CLOEXEC) == -1
                    {
                        return Err(io::Error::last_os_error());
                    }
                }
                send_self_identity(sender.as_raw_fd())
            });
        }
        let child = command.spawn()?;
        let pid = child.id();
        // Child has no pipes and drop does not wait/kill. From here, our queued
        // pidfd is the sole native owner; never call Child's PID-based methods.
        drop(child);
        drop(command);
        Ok(Self {
            pid,
            state: ManuallyDrop::new(Mutex::new(State {
                child: Some(Identity::Pending(receiver)),
                returncode: None,
            })),
            reaper,
        })
    }

    pub fn pid(&self) -> u32 {
        self.pid
    }

    fn lock(&self) -> io::Result<std::sync::MutexGuard<'_, State>> {
        if !same_process() {
            return Err(io::Error::from_raw_os_error(libc::ECHILD));
        }
        self.state
            .lock()
            .map_err(|_| io::Error::other("process owner lock poisoned"))
    }

    pub fn check_launch(&self) -> io::Result<()> {
        if let Some(identity) = self.lock()?.child.as_mut() {
            identity.fd()?;
        }
        Ok(())
    }

    pub fn returncode(&self) -> io::Result<Option<i32>> {
        Ok(self.lock()?.returncode)
    }

    fn poll_state(state: &mut State) -> io::Result<Option<i32>> {
        let Some(identity) = state.child.as_mut() else {
            return Ok(state.returncode);
        };
        let Some(code) = identity.poll()? else {
            return Ok(None);
        };
        state.returncode = Some(code);
        state.child = None;
        Ok(Some(code))
    }

    pub fn poll(&self) -> io::Result<Option<i32>> {
        Self::poll_state(&mut *self.lock()?)
    }

    /// None means timeout, without killing or relinquishing ownership.
    pub fn wait(&self, timeout: Option<Duration>) -> io::Result<Option<i32>> {
        let start = Instant::now();
        let mut delay = Duration::from_millis(1);
        loop {
            if let Some(code) = self.poll()? {
                return Ok(Some(code));
            }
            let sleep = if let Some(timeout) = timeout {
                let remaining = timeout.saturating_sub(start.elapsed());
                if remaining.is_zero() {
                    return Ok(None);
                }
                delay.min(remaining)
            } else {
                delay
            };
            thread::sleep(sleep); // mutex released so another caller can kill
            delay = (delay * 2).min(Duration::from_millis(50));
        }
    }

    pub fn send_signal(&self, signal: i32) -> io::Result<()> {
        let mut state = self.lock()?;
        if Self::poll_state(&mut state)?.is_some() {
            return Ok(());
        }
        let descriptor = state.child.as_mut().expect("live identity").fd()?;
        // SAFETY: owned pidfd pins identity, including external reap/PID reuse.
        if unsafe {
            libc::syscall(
                libc::SYS_pidfd_send_signal,
                descriptor,
                signal,
                std::ptr::null::<libc::siginfo_t>(),
                0u32,
            )
        } == -1
        {
            let error = io::Error::last_os_error();
            if error.raw_os_error() != Some(libc::ESRCH) {
                return Err(error);
            }
        }
        Ok(())
    }

    pub fn terminate(&self) -> io::Result<()> {
        self.send_signal(libc::SIGTERM)
    }
    pub fn kill(&self) -> io::Result<()> {
        self.send_signal(libc::SIGKILL)
    }
}

impl Drop for Process {
    fn drop(&mut self) {
        if !same_process() {
            // A fork may snapshot another thread mutating this mutex's data.
            // Never inspect/drop that snapshot or use the absent reaper. Copied
            // CLOEXEC descriptors close at exec/exit in this unqualified child.
            return;
        }
        let state = self
            .state
            .get_mut()
            .unwrap_or_else(|error| error.into_inner());
        if let Some(child) = state.child.take() {
            // Only native descriptors cross this boundary, never a manager.
            let _ = self.reaper.send(child);
        }
        // SAFETY: creator process only; its state is exclusively borrowed here
        // and is dropped exactly once. Fork children deliberately skip it.
        unsafe {
            ManuallyDrop::drop(&mut self.state);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::fd::AsFd;

    fn sleeper() -> Process {
        let output = File::create("/dev/null").unwrap();
        let argv = [OsString::from("/bin/sleep"), OsString::from("60")];
        Process::spawn(LaunchSpec {
            argv: &argv,
            environment: None,
            cwd: None,
            output: output.as_fd(),
            pass_fds: &[],
        })
        .unwrap()
    }

    #[test]
    fn failed_signal_preserves_owning_identity() {
        let child = sleeper();
        let pid = child.pid();
        let error = child.send_signal(-1).unwrap_err();
        assert_eq!(error.raw_os_error(), Some(libc::EINVAL));
        assert_eq!(child.pid(), pid);
        assert_eq!(child.poll().unwrap(), None);
        child.kill().unwrap();
        assert_eq!(
            child.wait(Some(Duration::from_secs(5))).unwrap(),
            Some(-libc::SIGKILL)
        );
    }

    #[test]
    fn signal_and_wait_ignore_stale_numeric_pid() {
        let mut child = sleeper();
        let unrelated = sleeper();
        let original_pid = child.pid;
        // Deterministic stand-in for stale PID metadata: the old implementation
        // would signal the unrelated live child; pidfd operations cannot do so.
        child.pid = unrelated.pid;
        let signal_result = child.kill();
        let wait_result = child.wait(Some(Duration::from_secs(1)));
        let unrelated_status = unrelated.poll();
        child.pid = original_pid;
        child.kill().unwrap();
        unrelated.kill().unwrap();
        child.wait(Some(Duration::from_secs(5))).unwrap();
        unrelated.wait(Some(Duration::from_secs(5))).unwrap();
        signal_result.unwrap();
        assert_eq!(wait_result.unwrap(), Some(-libc::SIGKILL));
        assert_eq!(unrelated_status.unwrap(), None);
    }

    #[test]
    fn identity_descriptor_is_close_on_exec() {
        let child = sleeper();
        child.check_launch().unwrap();
        let flags = {
            let mut state = child.lock().unwrap();
            let fd = state.child.as_mut().unwrap().fd().unwrap();
            // SAFETY: descriptor is borrowed under its owner lock.
            unsafe { libc::fcntl(fd, libc::F_GETFD) }
        };
        child.kill().unwrap();
        child.wait(Some(Duration::from_secs(5))).unwrap();
        assert_ne!(flags & libc::FD_CLOEXEC, 0);
    }
}
