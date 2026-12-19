# Work on `celesto-core`

`celesto-core` is the native helper package installed with Celesto on supported platforms. Most users never import it directly; contributors use it for accelerated host-side capabilities.

## Check your local build

```bash
python -m celesto_core
```

The command prints a capability report. Rebuild the local extension after changing its Rust source before judging a behavior.

The [native process validation notes](native-process-validation.md) describe
the disabled process foundation and launch recovery, its merge requirements,
and the separate QEMU migration and qualification required before activation.

## Where to work

The package, its public Python modules, migration notes, and release versioning live in [`celesto-core/README.md`](../../celesto-core/README.md). The top-level package declares it as a workspace dependency in [`pyproject.toml`](../../pyproject.toml), while Celesto's integration coverage is in [`tests/api/test_celesto_core.py`](../../tests/api/test_celesto_core.py).

Keep this package's public API separate from its private extension boundary. If a Celesto guide depends on native behavior, link to the public capability check rather than assuming the native feature exists.

## Bounded guest execution

The SDK keeps Python execution as its default. Contributors testing the native
Firecracker Unix bridge use `celesto_core.guest_exec`, without importing `_ffi`:

```python
from celesto_core import guest_exec

print(guest_exec.available())
```

`available()` checks the installed extension. It does not enable SDK routing and
is separate from the existing four-flag `python -m celesto_core` report. Older
published core wheels may not contain this module.

`request(socket_path, port, body, connect_timeout, request_timeout, max_bytes)`
submits one `POST /exec` and returns `(status, body_bytes)`. `body` is the encoded
JSON request; the caller retains JSON and command-result conversion. Timeouts are
positive seconds: `connect_timeout` covers connection/bridge operations, while
`request_timeout` bounds request submission and response socket operations rather
than the total command duration. `max_bytes` caps the wire response body; HTTP
errors also have a 1 MiB ceiling. Oversized replies raise `ResponseTooLargeError`;
invalid bridge/size headers raise `ProtocolError`. Socket and HTTP failures retain
their standard Python exception types. The call releases the GIL and closes its
connection before returning. Cancelling an async waiter does not kill a submitted
guest command; never retry a submitted or ambiguous request through Python.

See [native execution validation](native-exec-validation.md) for paired tests,
exact candidate artifacts, rollback and the gates required before activation.
