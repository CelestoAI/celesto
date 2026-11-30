//! Conversion-only binding for the Linux process owner.

use pyo3::prelude::*;

#[cfg(target_os = "linux")]
fn process_error(error: std::io::Error) -> PyErr {
    if let Some(errno) = error.raw_os_error() {
        let message = error.to_string();
        let suffix = format!(" (os error {errno})");
        pyo3::exceptions::PyOSError::new_err((
            errno,
            message.strip_suffix(&suffix).unwrap_or(&message).to_owned(),
        ))
    } else {
        pyo3::exceptions::PyOSError::new_err(error.to_string())
    }
}

#[pyfunction]
fn has_native_process() -> bool {
    #[cfg(target_os = "linux")]
    {
        crate::process::available()
    }
    #[cfg(not(target_os = "linux"))]
    {
        false
    }
}

#[cfg(target_os = "linux")]
#[pyclass(name = "_Process", frozen)]
struct PyProcess(crate::process::Process);

#[cfg(target_os = "linux")]
#[pymethods]
impl PyProcess {
    #[staticmethod]
    fn spawn(
        py: Python<'_>,
        args: Vec<std::ffi::OsString>,
        output_fd: i32,
        environment: Option<Vec<(std::ffi::OsString, std::ffi::OsString)>>,
        cwd: Option<std::path::PathBuf>,
        pass_fds: Vec<i32>,
    ) -> PyResult<Self> {
        use std::os::fd::BorrowedFd;
        // Validate before constructing BorrowedFd, whose safety contract requires
        // a valid descriptor. The caller keeps it open through spawn's return.
        if output_fd < 0 || unsafe { libc::fcntl(output_fd, libc::F_GETFD) } == -1 {
            return Err(process_error(std::io::Error::from_raw_os_error(
                libc::EBADF,
            )));
        }
        // SAFETY: descriptor checked above, borrowed from the Python caller.
        let output = unsafe { BorrowedFd::borrow_raw(output_fd) };
        py.detach(|| {
            crate::process::Process::spawn(crate::process::LaunchSpec {
                argv: &args,
                environment: environment.as_deref(),
                cwd: cwd.as_ref(),
                output,
                pass_fds: &pass_fds,
            })
        })
        .map(Self)
        .map_err(process_error)
    }

    #[getter]
    fn pid(&self) -> u32 {
        self.0.pid()
    }

    fn check_launch(&self, py: Python<'_>) -> PyResult<()> {
        py.detach(|| self.0.check_launch()).map_err(process_error)
    }

    #[getter]
    fn returncode(&self) -> PyResult<Option<i32>> {
        self.0.returncode().map_err(process_error)
    }

    fn poll(&self, py: Python<'_>) -> PyResult<Option<i32>> {
        py.detach(|| self.0.poll()).map_err(process_error)
    }

    fn wait(&self, py: Python<'_>, timeout: Option<f64>) -> PyResult<Option<i32>> {
        let timeout = timeout
            .map(std::time::Duration::try_from_secs_f64)
            .transpose()
            .map_err(|_| {
                pyo3::exceptions::PyValueError::new_err("timeout must be finite and nonnegative")
            })?;
        let start = std::time::Instant::now();
        loop {
            let remaining = timeout.map(|limit| limit.saturating_sub(start.elapsed()));
            let interval = remaining
                .unwrap_or(std::time::Duration::MAX)
                .min(std::time::Duration::from_millis(50));
            if let Some(code) = py
                .detach(|| self.0.wait(Some(interval)))
                .map_err(process_error)?
            {
                return Ok(Some(code));
            }
            // Deliver Ctrl-C without cancelling the child or holding its mutex.
            py.check_signals()?;
            if timeout.is_some_and(|limit| start.elapsed() >= limit) {
                return Ok(None);
            }
        }
    }

    fn terminate(&self, py: Python<'_>) -> PyResult<()> {
        py.detach(|| self.0.terminate()).map_err(process_error)
    }

    fn kill(&self, py: Python<'_>) -> PyResult<()> {
        py.detach(|| self.0.kill()).map_err(process_error)
    }
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(has_native_process, m)?)?;
    #[cfg(target_os = "linux")]
    m.add_class::<PyProcess>()?;
    Ok(())
}
