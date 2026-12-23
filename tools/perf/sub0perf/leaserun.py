"""`lease run`: run any command under the machine lease (ADR 0005), so sessions sharing a machine do not need their own lock files.

A build or a functional test takes the lease **shared**: they run together, within two limits that protect the machine's memory (at most
`--slots` of them at once, each defaulting to `--jobs` parallel jobs, and none starts with less than `--min-free-mib` available). Anything
that times takes it **exclusive** (`--exclusive`), as the benchmark commands of this tooling do themselves. A caller that has to wait says
who holds the machine, then again every `--progress` seconds, and after `--wait` seconds gives up with status 75 and `retry: held by ...`.
The locks are the operating system's, so a holder that dies never blocks. Sub0Platform supplies the lease; this is only the policy.
"""

import argparse
import os
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path

from . import platform_path

SLOTS, JOBS, MIN_FREE_MIB, WAIT = 3, 8, 2048, 900.0


def _find_platform():
    """A Sub0Platform checkout beside this one serves a shell that runs this from a source tree, with nothing configured."""
    beside = Path(__file__).resolve().parents[3].parent / "Sub0Platform" / "python"
    if not os.environ.get(platform_path.ENV_VAR) and (beside / "sub0platform" / "lease.py").is_file():
        os.environ[platform_path.ENV_VAR] = str(beside)
    platform_path.ensure()


def _number(name, fallback, kind=int):
    try:
        return kind(os.environ.get(name) or fallback)
    except ValueError:
        return fallback


def parse(argv):
    parser = argparse.ArgumentParser(prog="bench_check.py lease", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=["run"])
    parser.add_argument("--exclusive", action="store_true", help="the command times something: it needs the machine to itself")
    parser.add_argument("--wait", type=float, default=_number("SUB0PERF_LEASE_WAIT", WAIT, float), metavar="S",
                        help=f"seconds to wait before giving up with status 75 (default {WAIT:g}; SUB0PERF_LEASE_WAIT)")
    parser.add_argument("--progress", type=float, default=30.0, metavar="S", help="seconds between progress lines (default 30)")
    parser.add_argument("--slots", type=int, default=_number("SUB0PERF_SLOTS", SLOTS), metavar="N",
                        help=f"shared commands at once (default {SLOTS}; SUB0PERF_SLOTS)")
    parser.add_argument("--jobs", type=int, default=_number("SUB0PERF_JOBS", JOBS), metavar="N",
                        help=f"CMAKE_BUILD_PARALLEL_LEVEL and CTEST_PARALLEL_LEVEL of a shared command that sets none (default {JOBS}; SUB0PERF_JOBS)")
    parser.add_argument("--min-free-mib", type=int, default=_number("SUB0PERF_MIN_FREE_MIB", MIN_FREE_MIB), metavar="M",
                        help=f"a shared command starts only with this much memory available (default {MIN_FREE_MIB}; 0 = no check)")
    parser.add_argument("--what", help="how other sessions see this holder (default: the command line)")
    split = argv.index("--") if "--" in argv else len(argv)
    args = parser.parse_args(argv[:split])
    args.command = argv[split + 1:]
    if not args.command:
        parser.error("a command is required after --")
    if not (args.wait >= 0 and args.wait < float("inf")) or args.slots < 1 or args.jobs < 1:
        parser.error("--wait must be finite and not negative; --slots and --jobs at least 1")
    return args


def _retry(reason, waited):
    print(f"sub0perf: lease: retry: {reason} Waited {waited:.0f} s; the command did not run.", file=sys.stderr, flush=True)


def _run(command, record, environment):
    """Runs the command, passing on the signals that ask this process to stop, so the lease lasts as long as the command does."""
    from . import machine
    child = None
    pending = []
    names = [name for name in ("SIGTERM", "SIGINT", "SIGHUP") if hasattr(signal, name)]

    def forward(number, frame):
        if child is None:
            pending.append(number)
        else:
            child.send_signal(number)

    before = {name: signal.signal(getattr(signal, name), forward) for name in names}
    try:
        try:
            child = subprocess.Popen(command, env={**environment, machine.ENV_HELD: record})
        except OSError as error:
            print(f"sub0perf: lease: cannot run {command[0]} ({error})", file=sys.stderr)
            return 127
        for number in pending:
            child.send_signal(number)
        code = child.wait()
        return 128 - code if code < 0 else code
    finally:
        for name, handler in before.items():
            signal.signal(getattr(signal, name), handler)


def run(args):
    from . import machine, platform_proc
    lease = machine.platform_lease()
    from sub0platform import _file_lock

    mode = "exclusive" if args.exclusive else "shared"
    what = args.what or shlex.join(args.command)
    what = what if len(what) <= 160 else what[:157] + "..."
    environment = dict(os.environ)
    if not args.exclusive:
        environment.setdefault("CMAKE_BUILD_PARALLEL_LEVEL", str(args.jobs))
        environment.setdefault("CTEST_PARALLEL_LEVEL", str(args.jobs))

    inherited = machine.held_mode(lease)
    if inherited == "exclusive" or (inherited == "shared" and mode == "shared"):  # the outer command's lease covers this one
        return _run(args.command, os.environ[machine.ENV_HELD], environment)
    if inherited == "shared":
        print("sub0perf: lease: retry: this command runs inside a shared lease and asks for the machine alone, which would wait for "
              "itself; run it outside the outer `lease run`.", file=sys.stderr)
        return machine.BLOCKED_EXIT

    progress = machine.Progress(f"run {what!r} ({mode})", args.wait, args.progress)
    deadline = time.monotonic() + args.wait
    path = lease.defaultLockFile()
    path.parent.mkdir(parents=True, exist_ok=True)
    slot = None
    try:
        while not args.exclusive:  # a place among the shared commands, then enough memory; neither holds the machine lease meanwhile
            if slot is None:
                for index in range(args.slots):
                    slot = _file_lock.tryLock(path.with_name(f"{path.name}.slot{index}"), True)
                    if slot is not None:
                        break
            free = platform_proc.available_mib() if args.min_free_mib > 0 else None
            if slot is not None and (free is None or free >= args.min_free_mib):
                break
            owners = lease.readOwners(path)
            if slot is None:
                key, reason = "slots", f"all {args.slots} build and test places are taken: {machine.owner_text(owners)}"
            else:
                key, reason = "memory", (f"{free} MiB of memory available, {args.min_free_mib} needed"
                                         f"{': ' + machine.owner_text(owners) if owners else '.'}")
            if time.monotonic() >= deadline:
                _retry(reason, progress.waited())
                return machine.BLOCKED_EXIT
            progress.say((key, tuple(owner.pid for owner in owners)), reason)
            time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))

        seen = []

        def waiting(owners):
            seen[:] = owners
            queued = mode == "shared" and owners and all(owner.mode == "shared" for owner in owners)
            progress.holders(owners, "a timing run is queued for the machine, behind: " if queued else "")

        held = lease.acquire(mode, "lease run", what, timeout=max(0.0, deadline - time.monotonic()), onWait=waiting)
        if held is None:
            _retry(machine.owner_text(lease.readOwners(path) or seen), progress.waited())
            return machine.BLOCKED_EXIT
        with held:
            if progress.said is not None:
                print(f"sub0perf: lease: acquired after {progress.waited():.0f} s", file=sys.stderr, flush=True)
            return _run(args.command, machine.held_record(lease, mode), environment)
    finally:
        if slot is not None:
            slot()


def main(argv):
    args = parse(argv)
    try:
        _find_platform()
        return run(args)
    except KeyboardInterrupt:
        return 130
    except ImportError as error:
        print(f"sub0perf: lease: {error}", file=sys.stderr)
        return 1
    except Exception as error:
        from . import machine
        if not isinstance(error, (OSError, machine.Unavailable)):
            raise
        print(f"sub0perf: lease: cannot use the machine lease ({error})", file=sys.stderr)
        return 1
