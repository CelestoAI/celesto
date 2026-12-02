//! One bounded POST /exec through Firecracker's Unix bridge. No pooling or retry.

use std::error::Error as _;
use std::io;
use std::pin::Pin;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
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
    #[error("overlong {0}")]
    LineTooLong(&'static str),
    #[error("{0}")]
    Protocol(String),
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
    limits: (usize, usize),
) -> Result<(u16, Vec<u8>), Error> {
    let (max_bytes, max_digits) = limits;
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
        let completed_chunks = Arc::new(BodyProgress::default());
        let io = TokioIo::new(IdleIo {
            socket,
            duration: request_timeout,
            read_timer: None,
            write_timer: None,
            request_written: false,
            reply: Reply::new(max_bytes, max_digits, completed_chunks.clone()),
        });
        let (mut sender, connection) = hyper::client::conn::http1::Builder::new()
            .max_buf_size(101 * 65536)
            .handshake(io)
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
            let chunked = response.headers().get("transfer-encoding")
                .is_some_and(|value| value.as_bytes().eq_ignore_ascii_case(b"chunked"));
            let mut declared = None;
            for name in ["Content-Length", "x-celesto-file-size"] {
                if let Some(value) = response.headers().get(name) {
                    let value = latin1(value.as_bytes());
                    let size = response_size(&value, name, status, limit, max_digits)?;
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
                        let eof = matches!(&error, Error::Io(io) if io.kind() == io::ErrorKind::UnexpectedEof);
                        let bad_chunk = chunked && matches!(&error, Error::Io(io)
                            if io.kind() == io::ErrorKind::InvalidInput && io.raw_os_error().is_none());
                        if incomplete || eof || bad_chunk {
                            if chunked && (incomplete || eof)
                                && completed_chunks.terminated.load(Ordering::Relaxed) {
                                // Python tolerates EOF while discarding trailers.
                                break;
                            }
                            if chunked {
                                // HTTPResponse.read discards an incomplete chunk,
                                // retaining only preceding complete chunks.
                                data.truncate(completed_chunks.completed.load(Ordering::Relaxed));
                            }
                            let expected = if chunked { None } else { declared.map(|size| size.saturating_sub(data.len())) };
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
            if let Some(protocol) = io.get_ref().and_then(|e| e.downcast_ref::<Error>()) {
                match protocol {
                    Error::InvalidSize { name, value } => {
                        return Error::InvalidSize {
                            name,
                            value: value.clone(),
                        };
                    }
                    Error::TooLarge { status, limit } => {
                        return Error::TooLarge {
                            status: *status,
                            limit: *limit,
                        };
                    }
                    Error::LineTooLong(kind) => return Error::LineTooLong(kind),
                    Error::Protocol(message) => return Error::Protocol(message.clone()),
                    _ => {}
                }
            }
            return Error::Io(match io.raw_os_error() {
                Some(errno) => io::Error::from_raw_os_error(errno),
                None => io::Error::new(io.kind(), io.to_string()),
            });
        }
        cause = source.source();
    }
    Error::Http(error)
}

fn latin1(bytes: &[u8]) -> String {
    bytes.iter().map(|&byte| char::from(byte)).collect()
}

// HTTPResponse decodes headers as Latin-1, then the SDK uses int(value.strip()).
// Validate the whole spelling before checking the cap, without a big integer.
fn response_size(
    value: &str,
    name: &'static str,
    status: u16,
    limit: usize,
    max_digits: usize,
) -> Result<usize, Error> {
    let invalid = || Error::InvalidSize {
        name,
        value: value.to_owned(),
    };
    let text = value.trim_matches(|c: char| {
        c.is_ascii_whitespace() || matches!(c, '\u{1c}'..='\u{1f}' | '\u{85}' | '\u{a0}')
    });
    let negative = text.starts_with('-');
    let digits = text.strip_prefix(['+', '-']).unwrap_or(text);
    let (mut size, mut count, mut previous_digit) = (0usize, 0usize, false);
    let mut overflow = false;
    for byte in digits.bytes() {
        if byte.is_ascii_digit() {
            size = match size
                .checked_mul(10)
                .and_then(|n| n.checked_add(usize::from(byte - b'0')))
            {
                Some(size) => size,
                None => {
                    overflow = true;
                    usize::MAX
                }
            };
            count += 1;
            previous_digit = true;
        } else if byte == b'_' && previous_digit {
            previous_digit = false;
        } else {
            return Err(invalid());
        }
    }
    if !previous_digit || (max_digits != 0 && count > max_digits) || (negative && size != 0) {
        return Err(invalid());
    }
    if overflow || size > limit {
        return Err(Error::TooLarge { status, limit });
    }
    Ok(size)
}

// Hyper remains the HTTP parser/driver. This bounded adapter validates the two
// SDK size headers before Hyper interprets Content-Length, and canonicalizes
// Python-accepted integer spellings for Hyper's stricter framing parser.
struct Reply {
    head: Option<Vec<u8>>,
    head_scanned: usize,
    head_line_start: usize,
    head_lines: usize,
    next_parse: usize,
    pending: Vec<u8>,
    cursor: usize,
    chunks: Option<ChunkProgress>,
    completed: Arc<BodyProgress>,
    max_bytes: usize,
    max_digits: usize,
    interim: usize,
    trailer_end_emitted: bool,
    #[cfg(test)]
    head_work: usize,
}

impl Reply {
    fn new(max_bytes: usize, max_digits: usize, completed: Arc<BodyProgress>) -> Self {
        Self {
            head: Some(Vec::new()),
            head_scanned: 0,
            head_line_start: 0,
            head_lines: 0,
            next_parse: 0,
            pending: Vec::new(),
            cursor: 0,
            chunks: None,
            completed,
            max_bytes,
            max_digits,
            interim: 0,
            trailer_end_emitted: false,
            #[cfg(test)]
            head_work: 0,
        }
    }

    fn prepare(&mut self, eof: bool) -> Result<bool, Error> {
        let Some(bytes) = self.head.as_ref() else {
            return Ok(true);
        };
        // Enforce wire limits on every read, visiting each new byte once.
        let mut complete = false;
        while self.head_scanned < bytes.len() {
            self.head_scanned += 1;
            #[cfg(test)]
            {
                self.head_work += 1;
            }
            if !eof && self.head_scanned - self.head_line_start > 65536 {
                return Err(Error::LineTooLong(if self.head_lines == 0 {
                    "status line"
                } else {
                    "header line"
                }));
            }
            if self.head_lines > 100 {
                return Err(Error::Protocol("got more than 100 headers".into()));
            }
            if bytes[self.head_scanned - 1] == b'\n' {
                let line = &bytes[self.head_line_start..self.head_scanned];
                if self.head_lines != 0 && (line == b"\r\n" || line == b"\n") {
                    complete = true;
                    break;
                }
                self.head_lines += 1;
                self.head_line_start = self.head_scanned;
            }
        }
        // httparse restarts from byte zero. Doubling the partial-input threshold
        // bounds cumulative parsing work, even for one-byte socket reads.
        if !eof && !complete && bytes.len() < self.next_parse {
            return Ok(false);
        }
        self.next_parse = bytes.len().saturating_mul(2).max(1);
        let mut headers = [httparse::EMPTY_HEADER; 100];
        let mut response = httparse::Response::new(&mut headers);
        #[cfg(test)]
        {
            self.head_work += bytes.len();
        }
        let end = match response.parse(bytes) {
            Ok(httparse::Status::Complete(end)) => end,
            Ok(httparse::Status::Partial) if bytes.len() < 101 * 65536 => return Ok(false),
            _ => {
                // Leave other malformed HTTP to Hyper, retaining its errors.
                self.pending = self.head.take().unwrap();
                return Ok(true);
            }
        };
        let status = response.code.expect("complete response has a status");
        if (100..200).contains(&status) && status != 101 {
            self.interim += 1;
            if self.interim >= 100 {
                return Err(Error::Protocol(
                    "got more than 100 interim responses".into(),
                ));
            }
            let mut head = self.head.take().unwrap();
            self.head = Some(head.split_off(end));
            self.head_scanned = 0;
            self.head_line_start = 0;
            self.head_lines = 0;
            self.next_parse = 0;
            self.pending = head;
            return Ok(true);
        }
        let limit = if status >= 400 {
            self.max_bytes.min(1024 * 1024)
        } else {
            self.max_bytes
        };
        let blank_line = if bytes[..end].ends_with(b"\r\n\r\n") {
            2
        } else {
            1
        };
        let mut length = None;
        for name in ["Content-Length", "x-celesto-file-size"] {
            let mut values = Vec::new();
            let mut span = None;
            for (index, header) in response.headers.iter().enumerate() {
                if !header.name.eq_ignore_ascii_case(name) {
                    continue;
                }
                let start = header.name.as_ptr() as usize - bytes.as_ptr() as usize;
                let next = response
                    .headers
                    .get(index + 1)
                    .map_or(end - blank_line, |h| {
                        h.name.as_ptr() as usize - bytes.as_ptr() as usize
                    });
                let raw = &bytes[start + header.name.len() + 1..next];
                let raw = raw
                    .strip_suffix(b"\r\n")
                    .or_else(|| raw.strip_suffix(b"\n"))
                    .unwrap_or(raw);
                let first = raw
                    .iter()
                    .position(|&b| b != b' ' && b != b'\t')
                    .unwrap_or(raw.len());
                values.push(latin1(&raw[first..]));
                span = Some(start..next);
            }
            if !values.is_empty() {
                // HTTPResponse.getheader joins repeated values with comma-space.
                let size = response_size(&values.join(", "), name, status, limit, self.max_digits)?;
                if name == "Content-Length" {
                    length = Some((span.unwrap(), size));
                }
            }
        }
        let chunked = response.headers.iter().any(|h| {
            h.name.eq_ignore_ascii_case("transfer-encoding")
                && h.value.eq_ignore_ascii_case(b"chunked")
        });
        let mut head = self.head.take().unwrap();
        if chunked {
            self.chunks = Some(ChunkProgress::new(self.completed.clone(), status, limit));
            let kept = self.observe(&head[end..])?;
            head.truncate(end + kept);
        }
        if let Some((span, size)) = length {
            head.splice(span, format!("Content-Length: {size}\r\n").bytes());
        }
        self.pending = head;
        self.emit_trailer_end();
        Ok(true)
    }

    fn observe(&mut self, bytes: &[u8]) -> Result<usize, Error> {
        if let Some(chunks) = &mut self.chunks {
            return chunks.observe(bytes);
        }
        Ok(bytes.len())
    }

    fn emit_trailer_end(&mut self) {
        if !self.trailer_end_emitted
            && self
                .chunks
                .as_ref()
                .is_some_and(|chunks| chunks.trailers && chunks.done)
        {
            // Python discards trailers. Bound/drain them before telling Hyper
            // they ended, preserving Python's larger line and count limits.
            self.pending.extend_from_slice(b"\r\n");
            self.trailer_end_emitted = true;
        }
    }
}

#[derive(Default)]
struct BodyProgress {
    completed: AtomicUsize,
    terminated: AtomicBool,
}

fn chunk_size(line: &[u8]) -> Option<u64> {
    let zeros = line.iter().take_while(|&&byte| byte == b'0').count();
    let first = if line.get(zeros).is_some_and(u8::is_ascii_hexdigit) {
        zeros
    } else {
        zeros.saturating_sub(1)
    };
    match httparse::parse_chunk_size(&line[first..]) {
        Ok(httparse::Status::Complete((_, size))) => Some(size),
        _ => None,
    }
}

// Keep only chunk completion counts, not a second copy of the response body.
// httparse reads sizes; Hyper still validates and decodes the actual body.
struct ChunkProgress {
    line: Vec<u8>,
    remaining: u64,
    ending: usize,
    current: usize,
    done: bool,
    completed: Arc<BodyProgress>,
    trailers: bool,
    trailer_lines: usize,
    status: u16,
    limit: usize,
}

impl ChunkProgress {
    fn new(completed: Arc<BodyProgress>, status: u16, limit: usize) -> Self {
        Self {
            line: Vec::new(),
            remaining: 0,
            ending: 0,
            current: 0,
            done: false,
            completed,
            trailers: false,
            trailer_lines: 0,
            status,
            limit,
        }
    }

    fn observe(&mut self, mut bytes: &[u8]) -> Result<usize, Error> {
        let original_len = bytes.len();
        let mut kept = if self.trailers { 0 } else { original_len };
        while !bytes.is_empty() && !self.done {
            if self.remaining != 0 {
                let count = self.remaining.min(bytes.len() as u64) as usize;
                self.remaining -= count as u64;
                self.current = self.current.saturating_add(count);
                // Python reads at most limit + 1 body bytes before checking
                // the cap. Later framing/trailer errors cannot supersede it.
                if self.current
                    > self
                        .limit
                        .saturating_sub(self.completed.completed.load(Ordering::Relaxed))
                {
                    return Err(Error::TooLarge {
                        status: self.status,
                        limit: self.limit,
                    });
                }
                bytes = &bytes[count..];
                if self.remaining == 0 {
                    self.completed
                        .completed
                        .fetch_add(self.current, Ordering::Relaxed);
                    self.current = 0;
                    self.ending = 2;
                }
            } else if self.ending != 0 {
                let count = self.ending.min(bytes.len());
                self.ending -= count;
                bytes = &bytes[count..];
            } else {
                let count = bytes
                    .iter()
                    .position(|&b| b == b'\n')
                    .map_or(bytes.len(), |n| n + 1);
                if self.line.len().saturating_add(count) > 65536 {
                    return Err(Error::LineTooLong(if self.trailers {
                        "trailer line"
                    } else {
                        "chunk size"
                    }));
                }
                self.line.extend_from_slice(&bytes[..count]);
                bytes = &bytes[count..];
                if self.line.ends_with(b"\n") {
                    if self.trailers {
                        if self.line == b"\r\n" || self.line == b"\n" {
                            self.done = true;
                        } else {
                            self.trailer_lines += 1;
                            if self.trailer_lines > 100 {
                                return Err(Error::Protocol("got more than 100 trailers".into()));
                            }
                        }
                        self.line.clear();
                        continue;
                    }
                    // httparse limits the hexadecimal spelling to 16 digits;
                    // Python and Hyper also accept arbitrarily padded zeroes.
                    match chunk_size(&self.line) {
                        Some(size) => {
                            self.remaining = size;
                            if size == 0 {
                                self.trailers = true;
                                kept = original_len - bytes.len();
                                self.completed.terminated.store(true, Ordering::Relaxed);
                            }
                        }
                        _ => self.done = true,
                    }
                    self.line.clear();
                }
            }
        }
        Ok(kept)
    }

    fn finish(&mut self) -> Result<&'static [u8], Error> {
        let mut suffix: &[u8] = b"";
        if self.done {
            return Ok(suffix);
        }
        if self.trailers {
            if !self.line.is_empty() && self.trailer_lines >= 100 {
                return Err(Error::Protocol("got more than 100 trailers".into()));
            }
        } else if self.remaining == 0 && self.ending == 0 && !self.line.is_empty() {
            // readline also returns a final unterminated size line at EOF.
            let ending: &[u8] = if self.line.ends_with(b"\r") {
                b"\n"
            } else {
                b"\r\n"
            };
            self.line.extend_from_slice(ending);
            if chunk_size(&self.line) == Some(0) {
                self.completed.terminated.store(true, Ordering::Relaxed);
                self.trailers = true;
                suffix = ending;
            }
        }
        self.done = true;
        Ok(suffix)
    }
}

// Socket idle timeouts match Python's per-I/O timeout, rather than introducing
// a new overall HTTP deadline. Read and write waits have independent timers.
struct IdleIo {
    socket: UnixStream,
    duration: Duration,
    read_timer: Option<Pin<Box<Sleep>>>,
    write_timer: Option<Pin<Box<Sleep>>>,
    request_written: bool,
    reply: Reply,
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
        if buf.remaining() == 0 {
            return Poll::Ready(Ok(()));
        }
        loop {
            if self.reply.cursor < self.reply.pending.len() {
                let start = self.reply.cursor;
                let end = (start + buf.remaining()).min(self.reply.pending.len());
                buf.put_slice(&self.reply.pending[start..end]);
                self.reply.cursor = end;
                if end == self.reply.pending.len() {
                    self.reply.pending.clear();
                    self.reply.cursor = 0;
                }
                return Poll::Ready(Ok(()));
            }
            if self.reply.head.is_some() {
                match self.reply.prepare(false) {
                    Err(error) => return Poll::Ready(Err(io::Error::other(error))),
                    Ok(true) => continue,
                    Ok(false) => {}
                }
                let mut scratch = [0u8; 8192];
                let mut read = ReadBuf::new(&mut scratch);
                let duration = self.duration;
                let result = Pin::new(&mut self.socket).poll_read(cx, &mut read);
                match poll_idle(result, &mut self.read_timer, duration, cx) {
                    Poll::Ready(Ok(())) if read.filled().is_empty() => {
                        let head = self.reply.head.as_mut().unwrap();
                        if !head.is_empty() {
                            // HTTPResponse accepts headers terminated by EOF.
                            if head.ends_with(b"\n") {
                                head.extend_from_slice(b"\r\n");
                            } else if head.ends_with(b"\r") {
                                head.extend_from_slice(b"\n\r\n");
                            } else {
                                head.extend_from_slice(b"\r\n\r\n");
                            }
                            // Raw lengths were checked before this EOF read;
                            // do not count the synthetic terminator as wire bytes.
                            match self.reply.prepare(true) {
                                Err(error) => return Poll::Ready(Err(io::Error::other(error))),
                                Ok(true) => continue,
                                Ok(false) => {}
                            }
                        }
                        self.reply.pending = self.reply.head.take().unwrap();
                    }
                    Poll::Ready(Ok(())) => self
                        .reply
                        .head
                        .as_mut()
                        .unwrap()
                        .extend_from_slice(read.filled()),
                    other => return other,
                }
            } else {
                let start = buf.filled().len();
                let duration = self.duration;
                let result = Pin::new(&mut self.socket).poll_read(cx, buf);
                let result = poll_idle(result, &mut self.read_timer, duration, cx);
                if matches!(result, Poll::Ready(Ok(()))) {
                    let read = buf.filled().len() - start;
                    let kept = match self.reply.observe(&buf.filled()[start..]) {
                        Ok(kept) => kept,
                        Err(error) => return Poll::Ready(Err(io::Error::other(error))),
                    };
                    buf.set_filled(start + kept);
                    if read == 0 {
                        if let Some(chunks) = &mut self.reply.chunks {
                            let suffix = match chunks.finish() {
                                Ok(suffix) => suffix,
                                Err(error) => return Poll::Ready(Err(io::Error::other(error))),
                            };
                            self.reply.pending.extend_from_slice(suffix);
                        }
                    }
                    self.reply.emit_trailer_end();
                    if kept == 0 && (read != 0 || !self.reply.pending.is_empty()) {
                        continue;
                    }
                }
                return result;
            }
        }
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn fragmented_header_work_is_linear() {
        let mut head = b"HTTP/1.1 200 OK\r\n".to_vec();
        // Exercise the existing maximum line/count bounds, without body work.
        let line = [b"X: ".as_slice(), &vec![b'a'; 65531], b"\r\n"].concat();
        for _ in 0..99 {
            head.extend_from_slice(&line);
        }
        head.extend_from_slice(b"\r\n");
        for fragment in [1, 7, 8192] {
            let mut reply = Reply::new(8 * 1024 * 1024, 4300, Arc::default());
            let mut received = 0;
            for bytes in head.chunks(fragment) {
                reply.head.as_mut().unwrap().extend_from_slice(bytes);
                received += bytes.len();
                assert_eq!(reply.prepare(false).unwrap(), received == head.len());
                assert!(
                    reply.head_work <= 4 * received,
                    "fragment={fragment}, received={received}, work={}",
                    reply.head_work
                );
            }
            assert!(reply.head.is_none());
        }
    }
}
