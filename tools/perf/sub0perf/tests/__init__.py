"""Tests of the tooling. None of them touches the machine's real lease: a test that gates or measures would otherwise wait on whatever else
the machine is doing, or, run under `lease run`, on its own parent."""

import atexit
import os
import tempfile

_state = tempfile.TemporaryDirectory(prefix="sub0perf-test-state-")
atexit.register(_state.cleanup)
os.environ["XDG_STATE_HOME"] = os.environ["LOCALAPPDATA"] = _state.name
os.environ.pop("SUB0PERF_LEASE", None)
