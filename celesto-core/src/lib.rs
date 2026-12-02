//! Rust-native core library for Celesto.
//!
//! The Rust modules are usable directly by Rust callers. The Python package
//! exposes them through public Python modules such as `celesto_core.network` and
//! keeps the compiled PyO3 module private as `celesto_core._ffi`.

pub mod disk;
#[cfg(target_os = "linux")]
pub mod error;
#[cfg(unix)]
pub mod firecracker;
#[cfg(unix)]
pub mod guest_exec;
#[cfg(target_os = "linux")]
pub mod network;
#[cfg(target_os = "linux")]
pub mod process;
pub mod qmp;

mod process_python;
mod python;
#[cfg(target_os = "linux")]
mod route;
#[cfg(target_os = "linux")]
mod sysctl;
#[cfg(target_os = "linux")]
mod tap;
