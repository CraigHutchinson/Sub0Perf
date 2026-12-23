"""ADR 0005 wait policy and blocked outcomes for timed commands."""

from contextlib import contextmanager, nullcontext
from dataclasses import asdict
import json
import os
import sys
import time

from . import output

INTERACTIVE_WAIT = 15 * 60
PUSH_WAIT = 120
NEXT_ACTION = "Rerun after the machine lease is released."
BLOCKED_EXIT = 75  # EX_TEMPFAIL: the machine was held by other work; nothing ran, retry later
PROGRESS = 30.0  # seconds between progress lines while waiting
ENV_HELD = "SUB0PERF_LEASE"  # "<mode>:<holder pid>:<lock path>", set for the commands run under a lease
LEASE_STATUS_SCHEMA = "sub0perf-lease-status-1"


class Busy(Exception):
    def __init__(self, owners, wait, reason=None):
        self.owners = owners
        self.wait = wait
        super().__init__(reason or f"retry: {owner_text(owners)} Waited {wait:g} seconds; nothing ran.")

    def blocked(self, deferred=False):
        return {"reason": "machine-lease", "holders": [asdict(owner) for owner in self.owners],
                "wait_seconds": self.wait, "deferred": deferred}


class Unavailable(Exception):
    """The Platform lease could not be loaded, opened or recorded."""


def platform_lease():
    # platform_proc resolves Sub0Platform before this is called. A cached older
    # package can still run correctness-only commands.
    try:
        from sub0platform import lease
    except ImportError as error:
        raise Unavailable("the Sub0Platform machine lease is unavailable. Reconfigure with the current Platform pin "
                          "or set SUB0PERF_PLATFORM_DIR to a checkout with sub0platform.lease.") from error
    return lease


def describe(owner):
    """One holder: tool, command, pid, start and age. It does not suggest stopping the holder, which may be another session's work."""
    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(owner.time))
    text = (f"held by {owner.tool or 'another tool'} ({owner.what}), pid {owner.pid}, since {since} "
            f"({max(0.0, time.time() - owner.time):.0f} s ago), {owner.mode}")
    return "".join(" " if ord(char) < 32 else char for char in text)


def owner_text(owners):
    return (" | ".join(describe(owner) for owner in owners) + ".") if owners else "the machine lease is held."


class Progress:
    """Says why the caller is waiting: at once, when the reason changes, and every `every` seconds."""

    def __init__(self, what, wait, every=PROGRESS, clock=time.monotonic):
        self.what, self.wait, self.every, self.clock = what, wait, every, clock
        self.start = clock()
        self.said = self.key = None

    def waited(self):
        return self.clock() - self.start

    def say(self, key, reason):
        now = self.clock()
        if key == self.key and now - self.said < self.every:
            return
        self.key, self.said = key, now
        print(f"sub0perf: lease: waiting to {self.what}: {reason} Waited {self.waited():.0f} of {self.wait:g} s.",
              file=sys.stderr, flush=True)

    def holders(self, owners, note=""):
        self.say((tuple(owner.pid for owner in owners), note), note + owner_text(owners))


def held_mode(lease):
    """The mode of the lease an ancestor command holds for this one, or None. A record whose holder has gone, or for another lock file, is ignored."""
    mode, _, rest = os.environ.get(ENV_HELD, "").partition(":")
    pid, _, path = rest.partition(":")
    if mode not in ("shared", "exclusive") or not pid.isdigit() or path != str(lease.defaultLockFile()):
        return None
    from sub0platform import proc
    return mode if proc.alive(int(pid)) else None


def held_record(lease, mode):
    return f"{mode}:{os.getpid()}:{lease.defaultLockFile()}"


@contextmanager
def _marked(lease, held):
    """Holds the lease and tells child commands, so a nested timing command does not wait for its own parent."""
    before = os.environ.get(ENV_HELD)
    with held:
        os.environ[ENV_HELD] = held_record(lease, "exclusive")
        try:
            yield held
        finally:
            if before is None:
                os.environ.pop(ENV_HELD, None)
            else:
                os.environ[ENV_HELD] = before


def take(what, *, no_wait=False, pre_push=False):
    lease = platform_lease()
    wait = 0 if no_wait else PUSH_WAIT if pre_push else INTERACTIVE_WAIT
    previous = None
    progress = Progress(f"time ({what})", wait)

    def waiting(owners):
        nonlocal previous
        previous = owners
        progress.holders(owners)

    try:
        inherited = held_mode(lease)
        if inherited == "exclusive":
            return nullcontext()
        if inherited == "shared":
            raise Busy(lease.readOwners(), 0, "this command runs inside a shared (build and test) lease, so it cannot take the "
                                              "machine for timing; run it outside `lease run`.")
        held = lease.acquire("exclusive", "sub0perf", what, timeout=wait, onWait=waiting)
        if held is not None:
            return _marked(lease, held)
        owners = lease.readOwners() or previous or []
    except OSError as error:
        raise Unavailable(f"cannot use the machine lease ({error})") from error
    raise Busy(owners, wait)


def status_command(args):
    """Show the Platform owner records without requesting or changing the lease."""
    try:
        owners = platform_lease().readOwners()
    except (Unavailable, OSError) as error:
        return report_unavailable(error)

    if output.resolve_format(args) == "json":
        print(json.dumps({"schema": LEASE_STATUS_SCHEMA, "advisory": True,
                          "reported_owners": [asdict(owner) for owner in owners]}))
    elif owners:
        print("sub0perf: machine lease owner records (advisory):")
        for owner in owners:
            print(f"  {owner.describe()}")
    else:
        print("sub0perf: no machine lease owners reported. Availability is determined when a lease is requested.")
    return 0


def report_blocked(args, error, *, deferred=False):
    code = 0 if deferred else BLOCKED_EXIT
    status = "DEFERRED" if deferred else "BLOCKED"
    action = ("Rerun the gate when the machine is free and the checkout includes the deferred range." if deferred else NEXT_ACTION)
    data = output.outcome(args.command, status, code, None, [], None, action, blocked=error.blocked(deferred))
    output.record_outcome(data)
    with output.speaking():
        if output.resolve_format(args) == "json":
            print(json.dumps(data))
        else:
            print(f"sub0perf: {status.lower()}: {error} {action}")
    return code


def report_unavailable(error):
    print(f"sub0perf: error: {error}", file=sys.stderr)
    return 1
