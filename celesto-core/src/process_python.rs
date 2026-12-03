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
struct PyProcess(std::sync::OnceLock<crate::process::Process>);

#[cfg(target_os = "linux")]
impl PyProcess {
    fn process(&self) -> PyResult<&crate::process::Process> {
        self.0.get().ok_or_else(|| {
            pyo3::exceptions::PyRuntimeError::new_err("No native child has been created")
        })
    }
}

#[cfg(target_os = "linux")]
#[pymethods]
impl PyProcess {
    #[staticmethod]
    #[pyo3(signature = (args, output_fd, environment, cwd, pass_fds, owner=None))]
    fn spawn(
        py: Python<'_>,
        args: Vec<std::ffi::OsString>,
        output_fd: i32,
        environment: Option<Vec<(std::ffi::OsString, std::ffi::OsString)>>,
        cwd: Option<std::path::PathBuf>,
        pass_fds: Vec<i32>,
        owner: Option<Bound<'_, PyAny>>,
    ) -> PyResult<Py<Self>> {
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
        let handle = Py::new(py, Self(std::sync::OnceLock::new()))?;
        if let Some(owner) = owner {
            // Publish the empty handle before detaching or creating any child.
            // A signal/profile exception at the native return cannot lose it.
            owner.setattr("_owner", &handle)?;
        }
        let destination = &handle.get().0;
        py.detach(|| {
            let process = crate::process::Process::spawn(crate::process::LaunchSpec {
                argv: &args,
                environment: environment.as_deref(),
                cwd: cwd.as_ref(),
                output,
                pass_fds: &pass_fds,
            })?;
            // The only writer owns this fresh cell. Store before detach's guard
            // reacquires the GIL, not after returning to Python bytecode.
            let _ = destination.set(process);
            Ok::<(), std::io::Error>(())
        })
        .map_err(process_error)?;
        Ok(handle)
    }

    #[getter]
    fn started(&self) -> bool {
        self.0.get().is_some()
    }

    #[getter]
    fn pid(&self) -> PyResult<u32> {
        Ok(self.process()?.pid())
    }

    fn check_launch(&self, py: Python<'_>) -> PyResult<()> {
        match self.check_launch_error(py)? {
            Some(error) => Err(PyErr::from_value(error.into_bound(py).into_any())),
            None => Ok(()),
        }
    }

    fn check_launch_error(
        &self,
        py: Python<'_>,
    ) -> PyResult<Option<Py<pyo3::exceptions::PyBaseException>>> {
        let process = self.process()?;
        loop {
            let outcome =
                py.detach(|| process.check_launch_timeout(std::time::Duration::from_millis(50)));
            // Python interruptions keep their original exception even when a
            // handler raises OSError. Native I/O errors travel as values so the
            // public wrapper can distinguish their source without guessing.
            py.check_signals()?;
            match outcome {
                Ok(true) => return Ok(None),
                Ok(false) => (),
                Err(error) => return Ok(Some(process_error(error).into_value(py))),
            }
        }
    }

    #[getter]
    fn returncode(&self) -> PyResult<Option<i32>> {
        self.process()?.returncode().map_err(process_error)
    }

    fn poll(&self, py: Python<'_>) -> PyResult<Option<i32>> {
        py.detach(|| self.process()?.poll().map_err(process_error))
    }

    fn wait(&self, py: Python<'_>, timeout: Option<f64>) -> PyResult<Option<i32>> {
        let timeout = timeout
            .map(std::time::Duration::try_from_secs_f64)
            .transpose()
            .map_err(|_| {
                pyo3::exceptions::PyValueError::new_err("timeout must be finite and nonnegative")
            })?;
        let start = std::time::Instant::now();
        let process = self.process()?;
        loop {
            let remaining = timeout.map(|limit| limit.saturating_sub(start.elapsed()));
            let interval = remaining
                .unwrap_or(std::time::Duration::MAX)
                .min(std::time::Duration::from_millis(50));
            if let Some(code) = py
                .detach(|| process.wait(Some(interval)))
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
        let process = self.process()?;
        py.detach(|| process.terminate()).map_err(process_error)
    }

    fn kill(&self, py: Python<'_>) -> PyResult<()> {
        let process = self.process()?;
        py.detach(|| process.kill()).map_err(process_error)
    }
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(has_native_process, m)?)?;
    #[cfg(target_os = "linux")]
    m.add_class::<PyProcess>()?;
    Ok(())
}
