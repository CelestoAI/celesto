//! One bounded POST /exec through Firecracker's Unix bridge. No pooling or retry.

use std::error::Error as _;
use std::io;
use std::pin::Pin;
use std::task::{Context, Poll};
use std::time::Duration;

use http_body_util::{BodyExt, Full};
use hyper::body::Bytes;
use hyper_util::rt::TokioIo;
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt, ReadBuf};
use tokio::net::UnixStream;
use tokio::time::{Sleep, sleep, timeout};

#[derive(Debug, thiserror::Error)]
pub enum Error {
    #[error(transparent)]
    Io(#[from] io::Error),
    #[error("response exceeded {limit} bytes")]
    TooLarge { status: u16, limit: usize },
    #[error("CONNECT rejected: {0}")]
    Handshake(String),
    #[error("invalid {name}: {value}")]
    InvalidSize { name: &'static str, value: String },
    #[error("incomplete response")]
    Incomplete {
        partial: Vec<u8>,
        expected: Option<usize>,
    },
    #[error("{0}")]
    Http(hyper::Error),
    #[error("timeouts must be positive finite seconds")]
    InvalidTimeout,
}

/// A call owns its current-thread executor, driver and socket until it returns.
/// There are no worker threads, global runtime, Python types or retained handles.
pub fn request(
    socket_path: &str,
    port: u32,
    body: &[u8],
    connect_timeout: f64,
    request_timeout: f64,
    max_bytes: usize,
) -> Result<(u16, Vec<u8>), Error> {
    let duration = |value: f64| {
        Duration::try_from_secs_f64(value)
            .ok()
            .filter(|d| !d.is_zero())
            .ok_or(Error::InvalidTimeout)
    };
    let connect_timeout = duration(connect_timeout)?;
    let request_timeout = duration(request_timeout)?;
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_io()
        .enable_time()
        .build()?;
    runtime.block_on(async {
        let mut socket = timeout(connect_timeout, UnixStream::connect(socket_path))
            .await
            .map_err(timed_out)??;
        timeout(
            connect_timeout,
            socket.write_all(format!("CONNECT {port}\n").as_bytes()),
        )
        .await
        .map_err(timed_out)??;
        let mut ack = Vec::new();
        // Bound malformed peer input; never consume any HTTP bytes after the line.
        while ack.len() < 64 * 1024 {
            let mut byte = [0];
            if timeout(connect_timeout, socket.read(&mut byte))
                .await
                .map_err(timed_out)??
                == 0
            {
                break;
            }
            ack.push(byte[0]);
            if byte[0] == b'\n' {
                break;
            }
        }
        let line = String::from_utf8_lossy(&ack).trim().to_owned();
        if !line.starts_with("OK") || (ack.len() == 64 * 1024 && !ack.ends_with(b"\n")) {
            return Err(Error::Handshake(line));
        }
        let io = TokioIo::new(IdleIo {
            socket,
            duration: request_timeout,
            read_timer: None,
            write_timer: None,
            request_written: false,
        });
        let (mut sender, connection) = hyper::client::conn::http1::handshake(io)
            .await
            .map_err(http_error)?;
        let driver = tokio::spawn(connection);
        let result = async {
            let request = hyper::Request::post("/exec")
                .header("Host", "celesto-guest-agent")
                .header("Accept-Encoding", "identity")
                .header("Accept", "application/json")
                .header("Content-Type", "application/json")
                .header("Connection", "close")
                .body(Full::new(Bytes::copy_from_slice(body)))
                .expect("static HTTP request is valid");
            let response = sender.send_request(request).await.map_err(http_error)?;
            let status = response.status().as_u16();
            let limit = if status >= 400 {
                max_bytes.min(1024 * 1024)
            } else {
                max_bytes
            };
            let too_large = || Error::TooLarge { status, limit };
            let mut declared = None;
            for name in ["Content-Length", "x-celesto-file-size"] {
                if let Some(value) = response.headers().get(name) {
                    let value = String::from_utf8_lossy(value.as_bytes()).into_owned();
                    // Validate decimal text before conversion; overflowing declarations
                    // exceed the cap without allocating a guest-sized integer.
                    let text = value.trim().trim_start_matches('+');
                    if text.is_empty() || !text.bytes().all(|c| c.is_ascii_digit()) {
                        return Err(Error::InvalidSize { name, value });
                    }
                    let size = text.parse::<usize>().map_err(|_| too_large())?;
                    if size > limit {
                        return Err(too_large());
                    }
                    if name == "Content-Length" {
                        declared = Some(size);
                    }
                }
            }
            let mut body = response.into_body();
            let mut data = Vec::new();
            while let Some(frame) = body.frame().await {
                let frame = match frame {
                    Ok(frame) => frame,
                    Err(error) => {
                        let incomplete = error.is_incomplete_message();
                        let error = http_error(error);
                        if incomplete || matches!(&error, Error::Io(io) if io.kind() == io::ErrorKind::UnexpectedEof) {
                            let expected = declared.map(|size| size.saturating_sub(data.len()));
                            return Err(Error::Incomplete { partial: data, expected });
                        }
                        return Err(error);
                    }
                };
                if let Ok(chunk) = frame.into_data() {
                    if chunk.len() > limit.saturating_sub(data.len()) {
                        return Err(too_large());
                    }
                    data.extend_from_slice(&chunk);
                }
            }
            Ok((status, data))
        }
        .await;
        // Always cancel and reap the driver before returning, including early
        // rejection and ambiguous submission. The command is never resubmitted.
        drop(sender);
        driver.abort();
        let _ = driver.await;
        result
    })
}

fn timed_out(_: tokio::time::error::Elapsed) -> Error {
    io::Error::from(io::ErrorKind::TimedOut).into()
}

fn http_error(error: hyper::Error) -> Error {
    let mut cause = error.source();
    while let Some(source) = cause {
        if let Some(io) = source.downcast_ref::<io::Error>() {
            return Error::Io(match io.raw_os_error() {
                Some(errno) => io::Error::from_raw_os_error(errno),
                None => io::Error::new(io.kind(), io.to_string()),
            });
        }
        cause = source.source();
    }
    Error::Http(error)
}

// Socket idle timeouts match Python's per-I/O timeout, rather than introducing
// a new overall HTTP deadline. Read and write waits have independent timers.
struct IdleIo {
    socket: UnixStream,
    duration: Duration,
    read_timer: Option<Pin<Box<Sleep>>>,
    write_timer: Option<Pin<Box<Sleep>>>,
    request_written: bool,
}

fn poll_idle<T>(
    result: Poll<io::Result<T>>,
    timer: &mut Option<Pin<Box<Sleep>>>,
    duration: Duration,
    cx: &mut Context<'_>,
) -> Poll<io::Result<T>> {
    if result.is_ready() {
        *timer = None;
        return result;
    }
    if timer
        .get_or_insert_with(|| Box::pin(sleep(duration)))
        .as_mut()
        .poll(cx)
        .is_ready()
    {
        Poll::Ready(Err(io::ErrorKind::TimedOut.into()))
    } else {
        Poll::Pending
    }
}

impl AsyncRead for IdleIo {
    fn poll_read(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &mut ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        // Python finishes sendall before starting response reads. Full<Bytes>
        // is one frame; Hyper's flattened writer flushes the complete request.
        if !self.request_written {
            return Poll::Pending;
        }
        let duration = self.duration;
        let result = Pin::new(&mut self.socket).poll_read(cx, buf);
        poll_idle(result, &mut self.read_timer, duration, cx)
    }
}

impl AsyncWrite for IdleIo {
    fn poll_write(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &[u8],
    ) -> Poll<io::Result<usize>> {
        let duration = self.duration;
        if !buf.is_empty()
            && self
                .write_timer
                .get_or_insert_with(|| Box::pin(sleep(duration)))
                .as_mut()
                .poll(cx)
                .is_ready()
        {
            return Poll::Ready(Err(io::ErrorKind::TimedOut.into()));
        }
        // sendall has a total deadline, including successful partial writes.
        Pin::new(&mut self.socket).poll_write(cx, buf)
    }
    fn poll_flush(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        let result = Pin::new(&mut self.socket).poll_flush(cx);
        if matches!(result, Poll::Ready(Ok(()))) && self.write_timer.take().is_some() {
            self.request_written = true;
            // A read polled before submission registered no socket readiness.
            cx.waker().wake_by_ref();
        }
        result
    }
    fn poll_shutdown(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.socket).poll_shutdown(cx)
    }
}
