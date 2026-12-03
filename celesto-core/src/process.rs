//! Linux child ownership, independent of Python and async executors.
//!
//! The child sends its own pidfd before exec. Every subsequent wait and signal
//! uses that identity, even if another manager reaps it and its PID is reused.

use std::ffi::{CString, OsStr, OsString};
use std::fs::File;
use std::io;
use std::mem::ManuallyDrop;
use std::os::fd::{AsRawFd, BorrowedFd, FromRawFd, OwnedFd, RawFd};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::net::{UnixDatagram, UnixStream};
use std::path::PathBuf;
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

// Stack-only, also called in the clone child. Use sendmsg rather than send:
// policies can deny sendto even for Unix sockets while allowing sendmsg.
fn send_launch_error(socket: RawFd, error: i32) -> io::Result<()> {
    let bytes = error.to_ne_bytes();
    let mut sent = 0;
    while sent < bytes.len() {
        let mut iovec = libc::iovec {
            iov_base: bytes[sent..].as_ptr().cast_mut().cast(),
            iov_len: bytes.len() - sent,
        };
        // SAFETY: message and payload remain on this stack until sendmsg returns.
        let count = unsafe {
            let mut message: libc::msghdr = std::mem::zeroed();
            message.msg_iov = &mut iovec;
            message.msg_iovlen = 1;
            libc::sendmsg(socket, &message, libc::MSG_NOSIGNAL)
        };
        if count > 0 {
            sent += count as usize;
        } else {
            let error = if count == -1 {
                io::Error::last_os_error()
            } else {
                io::Error::from_raw_os_error(libc::EIO)
            };
            if error.raw_os_error() != Some(libc::EINTR) {
                return Err(error);
            }
        }
    }
    Ok(())
}

fn status_channel() -> io::Result<(UnixStream, UnixStream)> {
    let (receiver, sender) = UnixStream::pair()?;
    let receiver = UnixStream::from(above_stdio(receiver.into())?);
    let sender = UnixStream::from(above_stdio(sender.into())?);
    // Exercise the exact stream reporting/peek operations before any child can
    // exist. A datagram identity probe alone does not establish this capability.
    send_launch_error(sender.as_raw_fd(), 0)?;
    for flags in [libc::MSG_PEEK | libc::MSG_DONTWAIT, libc::MSG_DONTWAIT] {
        let mut bytes = [0u8; 4];
        loop {
            // SAFETY: valid receiver and writable stack buffer; four bytes queued.
            let count = unsafe {
                libc::recv(
                    receiver.as_raw_fd(),
                    bytes.as_mut_ptr().cast(),
                    bytes.len(),
                    flags,
                )
            };
            if count == 4 && bytes == [0; 4] {
                break;
            }
            if count == -1 {
                let error = io::Error::last_os_error();
                if error.raw_os_error() == Some(libc::EINTR) {
                    continue;
                }
                return Err(error);
            }
            return Err(io::Error::from_raw_os_error(libc::EPROTO));
        }
    }
    Ok((receiver, sender))
}

extern "C" fn probe_child(_: *mut libc::c_void) -> libc::c_int {
    // The kernel rejects the probe's out-of-userspace pidfd destination before starting a
    // task. This callback is required by libc but cannot run on supported Linux.
    unsafe { libc::_exit(0) }
}

/// Conservatively probe current kernel/policy support without starting a child.
/// Actual launch remains authoritative if resources or policy change afterward.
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
        if status_channel().is_err() {
            return false;
        }
        // pidfd_open support above also establishes CLONE_PIDFD (introduced one
        // kernel release earlier). With the exact launch flags and an unwritable
        // output address (the range wraps at usize::MAX), Linux rolls back
        // copy_process with EFAULT before wake_up_new_task: no child executes
        // and no SIGCHLD is generated.
        let mut stack = [0u128; 1024];
        let top = stack.as_mut_ptr().add(stack.len()).cast();
        if libc::clone(
            probe_child,
            top,
            libc::CLONE_PIDFD | libc::SIGCHLD,
            std::ptr::null_mut(),
            usize::MAX as *mut RawFd,
        ) != -1
            || io::Error::last_os_error().raw_os_error() != Some(libc::EFAULT)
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
    Launching {
        descriptor: OwnedFd,
        receipt: UnixDatagram,
        status: UnixStream,
        error: Option<i32>,
    },
    Ready(OwnedFd),
}

impl Identity {
    fn fd(&mut self) -> io::Result<RawFd> {
        match self {
            Self::Launching { descriptor, .. } => Ok(descriptor.as_raw_fd()),
            Self::Ready(descriptor) => Ok(descriptor.as_raw_fd()),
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

fn c_string(value: &OsStr) -> io::Result<CString> {
    CString::new(value.as_bytes()).map_err(|_| io::Error::from_raw_os_error(libc::EINVAL))
}

// All storage and pointer arrays are prepared before clone. The child has its
// own address space and stack; it never allocates, unwinds, or takes Rust locks.
struct ChildLaunch<'a> {
    argv: &'a [*const libc::c_char],
    environment: &'a [*const libc::c_char],
    cwd: Option<&'a CString>,
    input: RawFd,
    output: RawFd,
    identity: RawFd,
    status: RawFd,
    pass_fds: &'a [RawFd],
}

impl ChildLaunch<'_> {
    unsafe fn exec(&self) -> io::Result<()> {
        // SAFETY: only in the clone child; all descriptors and C strings were
        // validated/prepared in the parent and remain valid in this address space.
        unsafe {
            if libc::setsid() == -1
                || libc::dup2(self.input, 0) == -1
                || libc::dup2(self.output, 1) == -1
                || libc::dup2(self.output, 2) == -1
            {
                return Err(io::Error::last_os_error());
            }
            libc::signal(libc::SIGPIPE, libc::SIG_DFL);
            libc::signal(libc::SIGXFSZ, libc::SIG_DFL);
            if let Some(cwd) = self.cwd {
                if libc::chdir(cwd.as_ptr()) == -1 {
                    return Err(io::Error::last_os_error());
                }
            }
            if libc::syscall(libc::SYS_close_range, 3u32, u32::MAX, CLOSE_RANGE_CLOEXEC) != 0 {
                return Err(io::Error::last_os_error());
            }
            for &fd in self.pass_fds {
                let flags = libc::fcntl(fd, libc::F_GETFD);
                if flags == -1 || libc::fcntl(fd, libc::F_SETFD, flags & !libc::FD_CLOEXEC) == -1 {
                    return Err(io::Error::last_os_error());
                }
            }
            send_self_identity(self.identity)?;
            libc::execve(self.argv[0], self.argv.as_ptr(), self.environment.as_ptr());
            Err(io::Error::last_os_error())
        }
    }
}

extern "C" fn launch_child(argument: *mut libc::c_void) -> libc::c_int {
    // SAFETY: clone receives the live ChildLaunch in its copied address space.
    // No Rust destructor is run in this child, including on failed setup/exec.
    unsafe {
        let launch = &*argument.cast::<ChildLaunch<'_>>();
        let error = match launch.exec() {
            Err(error) => error.raw_os_error().unwrap_or(libc::EIO),
            Ok(()) => libc::EIO,
        };
        // This exact transport was checked before clone. Never unwind or run
        // destructors here, even if the parent has already closed its endpoint.
        let _ = send_launch_error(launch.status, error);
        libc::_exit(127)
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
    /// Create an owning identity atomically with the child. check_launch checks
    /// launch reporting and descriptor receipt without relinquishing a live child.
    /// EOF means no error report, including an early exit before exec.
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
        let (status, child_status) = status_channel()?;
        let input = above_stdio(File::open("/dev/null")?.into())?;
        let output = above_stdio(spec.output.try_clone_to_owned()?)?;
        // A reserved slot lets dup3 move an atomic pidfd above 2 even with closed
        // standard streams and no spare descriptor capacity after clone.
        let reserved = above_stdio(File::open("/dev/null")?.into())?;
        let arguments: Vec<_> = spec
            .argv
            .iter()
            .map(|arg| c_string(arg))
            .collect::<io::Result<_>>()?;
        let mut argv: Vec<_> = arguments.iter().map(|arg| arg.as_ptr()).collect();
        argv.push(std::ptr::null());
        let environment: std::collections::BTreeMap<_, _> = match spec.environment {
            Some(environment) => environment.iter().cloned().collect(),
            None => std::env::vars_os().collect(),
        };
        let environment: Vec<_> = environment
            .into_iter()
            .map(|(mut key, value)| {
                if key.as_bytes().contains(&b'=') || key.is_empty() {
                    return Err(io::Error::from_raw_os_error(libc::EINVAL));
                }
                key.push("=");
                key.push(value);
                c_string(&key)
            })
            .collect::<io::Result<_>>()?;
        let mut envp: Vec<_> = environment.iter().map(|entry| entry.as_ptr()).collect();
        envp.push(std::ptr::null());
        let cwd = spec.cwd.map(|cwd| c_string(cwd.as_os_str())).transpose()?;
        let mut launch = ChildLaunch {
            argv: &argv,
            environment: &envp,
            cwd: cwd.as_ref(),
            input: input.as_raw_fd(),
            output: output.as_raw_fd(),
            identity: sender.as_raw_fd(),
            status: child_status.as_raw_fd(),
            pass_fds: spec.pass_fds,
        };
        // libc's clone trampoline supplies a separate, aligned stack. No shared
        // VM/files/signal handlers, no Rust or Python atfork callbacks. CLONE_PIDFD
        // predates pidfd_open; denied/unsupported clone fails before a child exists.
        let mut stack = vec![0u8; 128 * 1024];
        let top = (stack.as_mut_ptr() as usize + stack.len()) & !15usize;
        let mut pidfd: RawFd = -1;
        // SAFETY: child callback and its stack/data live in the copied address
        // space; CLONE_PIDFD writes a new parent-owned FD, never a PID lookup.
        let pid = unsafe {
            libc::clone(
                launch_child,
                top as *mut libc::c_void,
                libc::CLONE_PIDFD | libc::SIGCHLD,
                (&mut launch as *mut ChildLaunch<'_>).cast(),
                &mut pidfd as *mut RawFd,
            )
        };
        if pid == -1 {
            return Err(io::Error::last_os_error());
        }
        // No fallible operation may abandon this descriptor after clone.
        // SAFETY: successful CLONE_PIDFD returned this exclusively owned FD.
        let mut descriptor = unsafe { OwnedFd::from_raw_fd(pidfd) };
        let mut error = None;
        if pidfd < 3 {
            // SAFETY: both descriptors are exclusively owned, and distinct.
            if unsafe { libc::dup3(pidfd, reserved.as_raw_fd(), libc::O_CLOEXEC) } == -1 {
                error = Some(
                    io::Error::last_os_error()
                        .raw_os_error()
                        .unwrap_or(libc::EIO),
                );
            } else {
                descriptor = reserved;
            }
        }
        Ok(Self {
            pid: pid as u32,
            state: ManuallyDrop::new(Mutex::new(State {
                child: Some(Identity::Launching {
                    descriptor,
                    receipt: receiver,
                    status,
                    error,
                }),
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
        while !self.check_launch_timeout(Duration::from_millis(50))? {}
        Ok(())
    }

    /// Bounded intervals let the binding check Python signals after ownership is
    /// published. EINTR means check again, never another launch or another owner.
    pub fn check_launch_timeout(&self, timeout: Duration) -> io::Result<bool> {
        let start = Instant::now();
        let mut state = self.lock()?;
        let Some(identity) = state.child.as_mut() else {
            return Ok(true);
        };
        if let Identity::Launching {
            descriptor,
            receipt,
            status,
            error,
            ..
        } = identity
        {
            if let Some(error) = *error {
                return Err(io::Error::from_raw_os_error(error));
            }
            let mut poll = libc::pollfd {
                fd: status.as_raw_fd(),
                events: libc::POLLIN,
                revents: 0,
            };
            // SAFETY: borrowed live status descriptor and writable pollfd.
            let ready = unsafe {
                libc::poll(
                    &mut poll,
                    1,
                    timeout.as_millis().min(i32::MAX as u128) as i32,
                )
            };
            if ready == 0 {
                return Ok(false);
            }
            if ready == -1 {
                let error = io::Error::last_os_error();
                return if error.raw_os_error() == Some(libc::EINTR) {
                    Ok(false)
                } else {
                    Err(error)
                };
            }
            let mut errno = [0u8; 4];
            // PEEK keeps even a partial error report recoverable across failures.
            // SAFETY: stack buffer and live stream; child writes one four-byte errno.
            let count = unsafe {
                libc::recv(
                    status.as_raw_fd(),
                    errno.as_mut_ptr().cast(),
                    errno.len(),
                    libc::MSG_PEEK | libc::MSG_DONTWAIT,
                )
            };
            if count == -1 {
                let error = io::Error::last_os_error();
                return match error.raw_os_error() {
                    Some(libc::EINTR | libc::EAGAIN) => Ok(false),
                    _ => Err(error),
                };
            }
            if count != 0 {
                if count != 4 {
                    return if poll.revents & libc::POLLHUP == 0 {
                        Ok(false)
                    } else {
                        Err(io::Error::from_raw_os_error(libc::EPROTO))
                    };
                }
                // The child reports errno then exits. Reap only the atomic pidfd;
                // ignored SIGCHLD or an external reaper may legitimately yield ECHILD.
                let mut exit_poll = libc::pollfd {
                    fd: descriptor.as_raw_fd(),
                    events: libc::POLLIN,
                    revents: 0,
                };
                // A child can stop after reporting errno. Wait only within this
                // interval, so Python can deliver signals and cleanup can take
                // the owner lock. The peeked report remains intact for recovery.
                let ready = unsafe {
                    libc::poll(
                        &mut exit_poll,
                        1,
                        timeout
                            .saturating_sub(start.elapsed())
                            .as_millis()
                            .min(i32::MAX as u128) as i32,
                    )
                };
                if ready == 0 {
                    return Ok(false);
                }
                if ready == -1 {
                    let error = io::Error::last_os_error();
                    return if error.raw_os_error() == Some(libc::EINTR) {
                        Ok(false)
                    } else {
                        Err(error)
                    };
                }
                let mut info: libc::siginfo_t = unsafe { std::mem::zeroed() };
                // SAFETY: owned pidfd, never a numeric PID or wait(-1).
                if unsafe {
                    libc::waitid(
                        libc::P_PIDFD,
                        descriptor.as_raw_fd() as libc::id_t,
                        &mut info,
                        libc::WEXITED | libc::WNOHANG,
                    )
                } == 0
                {
                    if unsafe { info.si_pid() } == 0 {
                        return Ok(false);
                    }
                    state.returncode = Some(unsafe {
                        if info.si_code == libc::CLD_EXITED {
                            info.si_status()
                        } else {
                            -info.si_status()
                        }
                    });
                } else {
                    let error = io::Error::last_os_error();
                    match error.raw_os_error() {
                        Some(libc::EINTR) => return Ok(false),
                        Some(libc::ECHILD) => state.returncode = Some(0),
                        _ => return Err(error), // retain the live identity on cleanup failure
                    }
                }
                state.child = None;
                return Err(io::Error::from_raw_os_error(i32::from_ne_bytes(errno)));
            }
            // Never release the atomic pidfd until receipt succeeds: EOF can
            // also mean the child died before its identity handoff. EMFILE keeps
            // both the queued descriptor and the atomic owner recoverable.
            let descriptor = receive_identity(receipt.as_raw_fd())?;
            *identity = Identity::Ready(descriptor);
        }
        if let Some(identity) = state.child.as_mut() {
            identity.fd()?;
        }
        Ok(true)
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
