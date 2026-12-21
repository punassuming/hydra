"""Worker protocol version, importable without Redis.

Identifies the registration/heartbeat/dispatch protocol every worker flavor speaks (Python, Go, and the lite
edition's HTTP worker), so version skew is visible at a glance on the workers list. Informational only.

The scheduler image does not ship the worker package, so scheduler/utils/worker_event_identity.py keeps its own copy
(EXPECTED_WORKER_PROTOCOL_VERSION); tests/test_worker_protocol_mismatch.py pins the two together, and the Go
worker documents the same value. Bump all of them in one change.

History:
- 1.2: distributed workers echo assignment generation in every lifecycle/artifact event.
  Drain and upgrade distributed control plane and workers together.
- 1.1: the scheduler records each run before dispatch and sends its ``run_id`` in the envelope; workers report
  run_start/run_end under that id. 1.0 workers made up their own run IDs.
- 1.0: first versioned protocol.
"""

WORKER_PROTOCOL_VERSION = "1.2"
