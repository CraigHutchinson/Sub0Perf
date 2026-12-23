"""`lease run` with real processes and the real operating-system locks, in a state directory of the test's own."""

import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest

from .. import machine

TOOL = Path(__file__).resolve().parents[2] / "bench_check.py"
# Says it is running, then stays until the test releases it: overlap is proven by a handshake, never by timing.
HOLD = "import sys, time, pathlib; d = pathlib.Path(sys.argv[1]); (d / sys.argv[2]).touch()\nwhile not (d / 'release').exists(): time.sleep(0.02)"


class LeaseRunTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        platform = Path(machine.platform_lease().__file__).parents[1]
        self.env = {**os.environ, "XDG_STATE_HOME": str(self.root), "LOCALAPPDATA": str(self.root),
                    "SUB0PERF_PLATFORM_DIR": str(platform), "PYTHONPATH": str(platform)}
        self.env.pop(machine.ENV_HELD, None)
        self.holders = []
        self.addCleanup(self.release)

    def command(self, *options, child=("-c", "pass")):
        return [sys.executable, str(TOOL), "lease", "run", "--min-free-mib", "0", *options, "--", sys.executable, *child]

    def hold(self, name, *options):
        process = subprocess.Popen(self.command(*options, child=("-c", HOLD, str(self.root), name)), env=self.env,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.holders.append(process)
        return process

    def started(self, name, process):
        deadline = time.monotonic() + 60
        while not (self.root / name).exists():
            self.assertIsNone(process.poll(), "the holder ended before its command ran")
            self.assertLess(time.monotonic(), deadline, f"{name} did not start")
            time.sleep(0.02)

    def release(self):
        (self.root / "release").touch()
        for process in self.holders:
            process.communicate(timeout=60)

    def run_lease(self, *options, child=("-c", "pass"), env=None):
        return subprocess.run(self.command(*options, child=child), env=env or self.env, capture_output=True, text=True, timeout=120)

    def test_shared_commands_run_together(self):
        first, second = self.hold("first"), self.hold("second")
        self.started("first", first)
        self.started("second", second)

    def test_exclusive_is_excluded_by_shared_and_says_who_and_why(self):
        holder = self.hold("build", "--what", "a build")
        self.started("build", holder)
        result = self.run_lease("--exclusive", "--wait", "1", "--progress", "0.2")
        self.assertEqual(result.returncode, machine.BLOCKED_EXIT, result.stderr)
        first, *later = result.stderr.splitlines()
        self.assertIn("waiting to run", first)
        self.assertIn(f"(a build), pid {holder.pid}, since ", first)
        self.assertGreater(len([line for line in later if "waiting to run" in line]), 1, "periodic progress")
        self.assertIn("retry: held by lease run (a build)", later[-1])

    def test_exclusive_excludes_shared_and_exclusive(self):
        holder = self.hold("timing", "--exclusive", "--what", "a benchmark")
        self.started("timing", holder)
        for options in ((), ("--exclusive",)):
            result = self.run_lease(*options, "--wait", "0")
            self.assertEqual(result.returncode, machine.BLOCKED_EXIT, result.stderr)
            self.assertIn("retry: held by lease run (a benchmark)", result.stderr)
            self.assertIn("did not run", result.stderr)

    def test_slots_bound_the_shared_commands(self):
        holder = self.hold("only", "--slots", "1")
        self.started("only", holder)
        result = self.run_lease("--slots", "1", "--wait", "0")
        self.assertEqual(result.returncode, machine.BLOCKED_EXIT, result.stderr)
        self.assertIn("all 1 build and test places are taken", result.stderr)

    @unittest.skipUnless(Path("/proc/meminfo").exists(), "available memory is read on Linux only")
    def test_memory_floor_waits_and_says_so(self):
        result = self.run_lease("--min-free-mib", str(10**9), "--wait", "0")
        self.assertEqual(result.returncode, machine.BLOCKED_EXIT, result.stderr)
        self.assertIn("MiB of memory available", result.stderr)

    def test_a_dead_holder_never_blocks(self):
        holder = self.hold("doomed", "--exclusive", "--slots", "1")
        self.started("doomed", holder)
        holder.kill()  # no chance to release or to remove its record
        holder.wait(timeout=60)
        for options in (("--slots", "1"), ("--exclusive",)):
            result = self.run_lease(*options, "--wait", "0")
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_status_and_job_limit_reach_the_command(self):
        env = {**self.env}
        env.pop("CTEST_PARALLEL_LEVEL", None)
        result = self.run_lease("--jobs", "5", child=("-c", "import os, sys; print(os.environ['CTEST_PARALLEL_LEVEL']); sys.exit(3)"), env=env)
        self.assertEqual((result.returncode, result.stdout.strip()), (3, "5"), result.stderr)

    def test_nested_commands_do_not_wait_for_their_parent(self):
        inner = [sys.executable, str(TOOL), "lease", "run", "--wait", "0", "--slots", "1", "--min-free-mib", "0"]
        call = "import subprocess, sys; sys.exit(subprocess.run(sys.argv[1:]).returncode)"
        for outer, nested, expected in (((), (), 0), (("--exclusive",), ("--exclusive",), 0), (("--exclusive",), (), 0),
                                        ((), ("--exclusive",), machine.BLOCKED_EXIT)):
            with self.subTest(outer=outer, nested=nested):
                child = ("-c", call, *inner, *nested, "--", sys.executable, "-c", "pass")
                result = self.run_lease("--slots", "1", "--wait", "0", *outer, child=child)
                self.assertEqual(result.returncode, expected, result.stderr)


if __name__ == "__main__":
    unittest.main()
