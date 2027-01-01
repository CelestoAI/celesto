use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::os::fd::AsRawFd;
use std::process::Stdio;
use std::time::Duration;
use tokio::io::{AsyncRead, AsyncReadExt};
use tokio::process::{Child, Command};
use tokio::sync::{oneshot, watch};
use tokio::time::{Instant, timeout_at};

/// How long the answer waits for output that is still open after the shell ended.
///
/// A background process keeps the output of the shell open for as long as it
/// lives. Output that the shell wrote is already in the pipe at that time, so
/// this wait is only for a helper that ends just after the shell.
const OUTPUT_GRACE: Duration = Duration::from_secs(1);
/// The most output that the answer takes after the shell ended, for each pipe.
///
/// Output that is already in the pipe at that time does not count.
const MAX_LATE_OUTPUT: usize = 256 * 1024;
const OUTPUT_CHUNK: usize = 8 * 1024;

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq)]
#[serde(rename_all = "lowercase")]
pub enum ShellMode {
    Login,
    Raw,
}

fn default_shell() -> ShellMode {
    ShellMode::Login
}

fn default_timeout() -> u64 {
    30
}

#[derive(Debug, Deserialize)]
pub struct ExecRequest {
    pub command: String,
    #[serde(default = "default_shell")]
    pub shell: ShellMode,
    #[serde(default = "default_timeout")]
    pub timeout_seconds: u64,
    #[serde(default)]
    pub env: HashMap<String, String>,
}

#[derive(Debug, Serialize)]
pub struct ExecResponse {
    pub ok: bool,
    pub exit_code: i32,
    pub stdout: String,
    pub stderr: String,
    pub timed_out: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

fn shell_command(req: &ExecRequest) -> Command {
    let mut cmd = match req.shell {
        ShellMode::Raw => {
            let mut cmd = Command::new("/bin/sh");
            cmd.arg("-c").arg(&req.command);
            cmd
        }
        ShellMode::Login => {
            let shell = std::env::var("SHELL").unwrap_or_else(|_| "/bin/sh".to_string());
            let mut cmd = Command::new(shell);
            cmd.arg("-lc").arg(&req.command);
            cmd
        }
    };

    cmd.stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .kill_on_drop(true);
    for (key, value) in &req.env {
        cmd.env(key, value);
    }
    configure_process_group(&mut cmd);
    cmd
}

#[cfg(unix)]
fn configure_process_group(command: &mut Command) {
    unsafe {
        command.pre_exec(|| {
            if libc::setsid() == -1 {
                Err(std::io::Error::last_os_error())
            } else {
                Ok(())
            }
        });
    }
}

#[cfg(not(unix))]
fn configure_process_group(_command: &mut Command) {}

async fn kill_child_tree(child: &mut Child) {
    #[cfg(unix)]
    {
        if let Some(pid) = child.id() {
            let rc = unsafe { libc::kill(-(pid as libc::pid_t), libc::SIGKILL) };
            if rc == 0 {
                let _ = child.wait().await;
                return;
            }
        }
    }

    let _ = child.kill().await;
    let _ = child.wait().await;
}

/// Read one output pipe of the shell until every process closes it.
///
/// `shell` closes when the shell ends or the request goes away. `answer` gets
/// the output of the command. Later output is from a background process: it is
/// read and thrown away, because a closed pipe would end that process (SIGPIPE)
/// and a full pipe would stop it.
async fn read_output<R: AsyncRead + AsRawFd + Unpin>(
    mut pipe: R,
    mut shell: watch::Receiver<()>,
    answer: oneshot::Sender<Vec<u8>>,
) {
    let mut output = Vec::new();
    let mut chunk = vec![0; OUTPUT_CHUNK];
    let mut open = true;

    while open {
        tokio::select! {
            read = pipe.read(&mut chunk) => open = keep_output(read, &chunk, &mut output),
            _ = shell.changed() => break,
        }
    }

    let deadline = Instant::now() + OUTPUT_GRACE;
    let limit = output.len() + unread_bytes(&pipe) + MAX_LATE_OUTPUT;
    while open && output.len() < limit {
        // The read comes before the deadline check, so it always takes the
        // output that is already in the pipe.
        match timeout_at(deadline, pipe.read(&mut chunk)).await {
            Ok(read) => open = keep_output(read, &chunk, &mut output),
            Err(_) => break,
        }
    }
    let _ = answer.send(output);

    while open {
        open = matches!(pipe.read(&mut chunk).await, Ok(size) if size > 0);
    }
}

/// The output that is in the pipe now. The size of a pipe is not the same on
/// every guest, and a command can change it.
fn unread_bytes(pipe: &impl AsRawFd) -> usize {
    let mut size: libc::c_int = 0;
    let result = unsafe { libc::ioctl(pipe.as_raw_fd(), libc::FIONREAD as _, &mut size) };
    if result == 0 {
        usize::try_from(size).unwrap_or(0)
    } else {
        0
    }
}

/// Add what one read returned. False means that the pipe is closed.
fn keep_output(read: std::io::Result<usize>, chunk: &[u8], output: &mut Vec<u8>) -> bool {
    let size = read.unwrap_or(0);
    output.extend_from_slice(&chunk[..size]);
    size > 0
}

fn start_reader<R>(pipe: Option<R>, shell: &watch::Sender<()>) -> oneshot::Receiver<Vec<u8>>
where
    R: AsyncRead + AsRawFd + Unpin + Send + 'static,
{
    let (answer, output) = oneshot::channel();
    if let Some(pipe) = pipe {
        tokio::spawn(read_output(pipe, shell.subscribe(), answer));
    }
    output
}

pub async fn run_command(req: ExecRequest) -> ExecResponse {
    if req.command.trim().is_empty() {
        return ExecResponse {
            ok: false,
            exit_code: -1,
            stdout: String::new(),
            stderr: String::new(),
            timed_out: false,
            error: Some("missing command".to_string()),
        };
    }

    let timeout_seconds = req.timeout_seconds.max(1);
    let timeout = Duration::from_secs(timeout_seconds);
    let mut child = match shell_command(&req).spawn() {
        Ok(child) => child,
        Err(error) => {
            return ExecResponse {
                ok: false,
                exit_code: -1,
                stdout: String::new(),
                stderr: String::new(),
                timed_out: false,
                error: Some(format!("spawn failed: {error}")),
            };
        }
    };

    let (shell, _) = watch::channel(());
    let stdout = start_reader(child.stdout.take(), &shell);
    let stderr = start_reader(child.stderr.take(), &shell);

    let exit_code;
    let mut timed_out = false;
    tokio::select! {
        status = child.wait() => {
            exit_code = status.ok().and_then(|status| status.code()).unwrap_or(-1);
        }
        _ = tokio::time::sleep(timeout) => {
            timed_out = true;
            kill_child_tree(&mut child).await;
            exit_code = -1;
        }
    }

    // The shell ended. A process that it left in the background keeps running
    // and the readers stay with it, also after this request and its time limit.
    drop(shell);
    let stdout = stdout.await.unwrap_or_default();
    let stderr = stderr.await.unwrap_or_default();

    ExecResponse {
        ok: !timed_out,
        exit_code,
        stdout: String::from_utf8_lossy(&stdout).into_owned(),
        stderr: String::from_utf8_lossy(&stderr).into_owned(),
        timed_out,
        error: timed_out.then(|| format!("Command timed out after {timeout_seconds}s")),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use once_cell::sync::Lazy;
    use std::fs;
    use std::path::{Path, PathBuf};
    use std::sync::Mutex;
    use tokio::time::{Duration, sleep};

    static ENV_LOCK: Lazy<Mutex<()>> = Lazy::new(|| Mutex::new(()));

    #[tokio::test]
    async fn exec_success() {
        let res = run_command(ExecRequest {
            command: "printf hello".to_string(),
            shell: ShellMode::Raw,
            timeout_seconds: 5,
            env: HashMap::new(),
        })
        .await;
        assert!(res.ok);
        assert_eq!(res.exit_code, 0);
        assert_eq!(res.stdout, "hello");
    }

    #[tokio::test]
    async fn exec_nonzero_and_stderr() {
        let res = run_command(ExecRequest {
            command: "echo oops >&2; exit 7".to_string(),
            shell: ShellMode::Raw,
            timeout_seconds: 5,
            env: HashMap::new(),
        })
        .await;
        assert!(res.ok);
        assert_eq!(res.exit_code, 7);
        assert!(res.stderr.contains("oops"));
    }

    #[tokio::test]
    async fn exec_timeout() {
        let res = run_command(ExecRequest {
            command: "sleep 10".to_string(),
            shell: ShellMode::Raw,
            timeout_seconds: 1,
            env: HashMap::new(),
        })
        .await;
        assert!(!res.ok);
        assert!(res.timed_out);
        assert_eq!(res.exit_code, -1);
        assert_eq!(res.stderr, "");
        assert_eq!(res.error.as_deref(), Some("Command timed out after 1s"));
    }

    #[tokio::test]
    async fn exec_rejects_missing_command() {
        let res = run_command(ExecRequest {
            command: "  \n\t  ".to_string(),
            shell: ShellMode::Raw,
            timeout_seconds: 5,
            env: HashMap::new(),
        })
        .await;
        assert!(!res.ok);
        assert!(!res.timed_out);
        assert_eq!(res.exit_code, -1);
        assert_eq!(res.error.as_deref(), Some("missing command"));
    }

    #[tokio::test(flavor = "current_thread")]
    async fn exec_spawn_failure_reports_error() {
        let _guard = ENV_LOCK.lock().unwrap();
        let old_shell = std::env::var_os("SHELL");
        unsafe {
            std::env::set_var("SHELL", "/definitely/missing/celesto-test-shell");
        }

        let res = run_command(ExecRequest {
            command: "printf never-runs".to_string(),
            shell: ShellMode::Login,
            timeout_seconds: 5,
            env: HashMap::new(),
        })
        .await;

        unsafe {
            match old_shell {
                Some(value) => std::env::set_var("SHELL", value),
                None => std::env::remove_var("SHELL"),
            }
        }

        assert!(!res.ok);
        assert!(!res.timed_out);
        assert_eq!(res.exit_code, -1);
        assert!(
            res.error
                .as_deref()
                .unwrap_or("")
                .starts_with("spawn failed:")
        );
    }

    #[tokio::test]
    async fn exec_timeout_kills_process_group() {
        let dir = tempfile_dir();
        let pid_file = dir.join("child.pid");
        let command = format!(
            "sleep 30 & echo $! > {}; printf parent-ready; wait",
            pid_file.display()
        );

        let res = run_command(ExecRequest {
            command,
            shell: ShellMode::Raw,
            timeout_seconds: 1,
            env: HashMap::new(),
        })
        .await;

        assert!(!res.ok);
        assert!(res.timed_out);
        assert_eq!(res.stdout, "parent-ready");

        let child_pid = read_pid(&pid_file).await;
        for _ in 0..50 {
            if !process_is_running(child_pid) {
                return;
            }
            sleep(Duration::from_millis(20)).await;
        }
        panic!("timed-out command left child process {child_pid} running");
    }

    async fn run_raw(command: String, timeout_seconds: u64) -> ExecResponse {
        run_command(ExecRequest {
            command,
            shell: ShellMode::Raw,
            timeout_seconds,
            env: HashMap::new(),
        })
        .await
    }

    #[tokio::test]
    async fn exec_answers_while_a_background_process_keeps_the_output_open() {
        let dir = tempfile_dir();
        let pid_file = dir.join("child.pid");
        let started = Instant::now();
        let res = run_raw(
            format!(
                "sleep 30 & echo $! > {}; echo started; echo note >&2; exit 3",
                pid_file.display()
            ),
            2,
        )
        .await;
        let elapsed = started.elapsed();

        let child_pid = read_pid(&pid_file).await;
        sleep(Duration::from_secs(3).saturating_sub(started.elapsed())).await;
        let running = process_is_running(child_pid);
        unsafe { libc::kill(child_pid, libc::SIGKILL) };

        assert!(elapsed < Duration::from_secs(10), "answered in {elapsed:?}");
        assert!(res.ok && !res.timed_out);
        assert_eq!(
            (res.exit_code, res.stdout.as_str(), res.stderr.as_str()),
            (3, "started\n", "note\n")
        );
        assert!(running, "the time limit of the command ended the process");
    }

    #[tokio::test]
    async fn background_process_survives_output_after_the_answer() {
        let done = tempfile_dir().join("done");
        // A closed pipe ends this subshell at its first late echo.
        let res = run_raw(
            format!(
                "(sleep 2; echo late; echo late >&2; sleep 0.2; echo late; echo late >&2; echo ok > {}) & echo started",
                done.display()
            ),
            1,
        )
        .await;

        assert!(
            !done.exists(),
            "the answer must come before the late output"
        );
        assert!(res.ok);
        assert_eq!(
            (res.stdout.as_str(), res.stderr.as_str()),
            ("started\n", "")
        );
        wait_for(&done).await;
    }

    #[tokio::test]
    async fn exec_returns_all_output_of_the_shell_before_a_background_process() {
        let res = run_raw(
            "sleep 20 & head -c 5000000 /dev/zero | tr '\\0' x; head -c 60000 /dev/zero | tr '\\0' y; printf end"
                .to_string(),
            10,
        )
        .await;

        assert!(res.ok);
        assert_eq!(res.stdout.len(), 5_060_003);
        assert!(res.stdout.ends_with("yend"));
    }

    #[cfg(target_os = "linux")]
    #[tokio::test]
    async fn answer_has_all_output_of_a_large_pipe() {
        let (writer, reader) = tokio::net::unix::pipe::pipe().unwrap();
        let size = 1024 * 1024;
        let set = unsafe { libc::fcntl(writer.as_raw_fd(), libc::F_SETPIPE_SZ, size) };
        assert_eq!(set, size, "could not make the pipe larger");
        let queued = 3 * MAX_LATE_OUTPUT;
        writer.writable().await.unwrap();
        assert_eq!(writer.try_write(&vec![b'x'; queued]).unwrap(), queued);

        let (shell, _) = watch::channel(());
        let output = start_reader(Some(reader), &shell);
        drop(shell);

        // The writer stays open, as with a background process.
        assert_eq!(output.await.unwrap().len(), queued);
        drop(writer);
    }

    #[cfg(target_os = "linux")]
    #[tokio::test]
    async fn late_background_output_does_not_fill_the_memory() {
        let done = tempfile_dir().join("done");
        let before = resident_kib();
        let res = run_raw(
            format!(
                "(sleep 0.3; head -c 400000000 /dev/zero; echo ok > {}) & echo started",
                done.display()
            ),
            5,
        )
        .await;

        assert!(res.stdout.starts_with("started\n"));
        assert!(res.stdout.len() <= 8 + MAX_LATE_OUTPUT + OUTPUT_CHUNK);
        wait_for(&done).await;
        let growth = resident_kib().saturating_sub(before);
        assert!(growth < 100_000, "the agent kept {growth} KiB");
    }

    #[cfg(target_os = "linux")]
    #[tokio::test]
    async fn exec_timeout_answers_when_a_process_left_the_group() {
        let dir = tempfile_dir();
        let pid_file = dir.join("child.pid");
        let started = Instant::now();
        let res = run_raw(
            format!(
                "setsid sh -c 'echo $$ > {}; exec sleep 30' & printf ready; sleep 30",
                pid_file.display()
            ),
            1,
        )
        .await;
        let elapsed = started.elapsed();
        let child_pid = read_pid(&pid_file).await;
        unsafe { libc::kill(child_pid, libc::SIGKILL) };

        assert!(elapsed < Duration::from_secs(10), "answered in {elapsed:?}");
        assert!(res.timed_out);
        assert_eq!(res.stdout, "ready");
    }

    async fn wait_for(path: &Path) {
        for _ in 0..500 {
            if path.exists() {
                return;
            }
            sleep(Duration::from_millis(20)).await;
        }
        panic!("the background process did not write {}", path.display());
    }

    #[cfg(target_os = "linux")]
    fn resident_kib() -> usize {
        let status = fs::read_to_string("/proc/self/status").unwrap();
        let line = status.lines().find(|line| line.starts_with("VmRSS:"));
        line.and_then(|line| line.split_whitespace().nth(1))
            .and_then(|value| value.parse().ok())
            .unwrap()
    }

    async fn read_pid(path: &Path) -> i32 {
        for _ in 0..50 {
            if let Ok(raw) = fs::read_to_string(path) {
                if let Ok(pid) = raw.trim().parse() {
                    return pid;
                }
            }
            sleep(Duration::from_millis(20)).await;
        }
        panic!("child pid was not written to {}", path.display());
    }

    #[cfg(target_os = "linux")]
    fn process_is_running(pid: i32) -> bool {
        let stat = match fs::read_to_string(format!("/proc/{pid}/stat")) {
            Ok(stat) => stat,
            Err(_) => return false,
        };
        !stat.contains(") Z ")
    }

    #[cfg(not(target_os = "linux"))]
    fn process_is_running(pid: i32) -> bool {
        unsafe { libc::kill(pid as libc::pid_t, 0) == 0 }
    }

    fn tempfile_dir() -> PathBuf {
        let path = std::env::temp_dir().join(format!(
            "celesto-agent-exec-test-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap_or_default()
                .as_nanos()
        ));
        fs::create_dir(&path).unwrap();
        path
    }
}
