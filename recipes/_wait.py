"""Wait for deployed VMs to finish their first boot, and report how it went.

The first-boot runner publishes its progress as guestinfo variables
(``guestinfo.firstboot.status`` / ``step`` / ``detail``, via open-vm-tools).
They are non-persistent: they live in the VM's VMX process, so they survive the
guest's own reboot but vanish at power-off. That is why a clone never inherits
the status its base reported, and why this can read them off a running VM with
no credentials for the guest.

Outcomes are returned per VM, never raised: in a batch one VM failing says
nothing about the others, and what to do about it (exit code, retry) is the
caller's call.
"""

import logging
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

import vmkit
from vmkit.esxi import get_vm_by_name

log = logging.getLogger("recipes.wait")

KEY_PREFIX = "guestinfo.firstboot."
DEFAULT_TIMEOUT_S = 30 * 60
DEFAULT_POLL_S = 10.0
#: Tools running this long with no status ever published: the base predates
#: status reporting.
DEFAULT_NO_STATUS_GRACE_S = 300.0
#: After ``done`` the guest reboots; wait this long for tools to come back and
#: report an address before reporting the VM without one.
POST_DONE_WAIT_S = 180.0
#: ``done`` is published just before the reboot, while tools still run. Until the
#: reboot is seen (tools leaving the running state) or this long has passed, an
#: address would be the pre-reboot one and "ready" would be premature.
REBOOT_SETTLE_S = 30.0
#: Consecutive failed reads of a VM before giving up on it.
MAX_READ_ERRORS = 5

#: Terminal states. In flight a VM is ``waiting`` (no status yet), ``running``
#: (``step`` is the script) or ``rebooting`` (done, awaiting its address).
TERMINAL = frozenset({"done", "failed", "timeout", "no-status", "cancelled"})

_IPV4 = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")


@dataclass(frozen=True)
class FirstbootStatus:
    """Where one VM's first boot stands.

    ``state`` is a terminal state (see ``TERMINAL``) or ``waiting`` / ``running``
    / ``rebooting``. ``step`` is the script it was on, ``detail`` the failed
    script's output or an explanation, ``ip`` the guest's reported IPv4 (``None``
    if none came back in time), ``elapsed`` seconds since the wait began.
    """

    state: str
    step: str | None = None
    detail: str | None = None
    ip: str | None = None
    elapsed: float = 0.0

    @property
    def ready(self) -> bool:
        return self.state == "done"


@dataclass
class _Track:
    last: tuple[str, str | None] | None = None
    tools_since: float | None = None
    done_at: float | None = None
    rebooted: bool = False
    ip: str | None = None
    errors: int = 0
    seen_status: bool = False


def _ipv4(guest: Any) -> str | None:
    """The guest's primary IPv4 address, else any other non-loopback, non-link-local one."""
    candidates = [getattr(guest, "ipAddress", None)]
    for nic in getattr(guest, "net", None) or []:
        candidates.extend(getattr(nic, "ipAddress", None) or [])
    for addr in candidates:
        if addr and _IPV4.match(addr) and not addr.startswith(("127.", "169.254.")):
            return addr
    return None


def _read(vm: Any) -> tuple[dict[str, str], str | None, bool]:
    """``(firstboot values, ipv4, tools running)`` for one VM."""
    values = {
        opt.key[len(KEY_PREFIX):]: opt.value
        for opt in getattr(vm.config, "extraConfig", None) or []
        if opt.key.startswith(KEY_PREFIX)
    }
    guest = vm.guest
    tools = getattr(guest, "toolsRunningStatus", None) == "guestToolsRunning"
    return values, _ipv4(guest), tools


def wait_for_firstboot(
    conn: vmkit.Connection,
    names: Iterable[str],
    *,
    timeout: float = DEFAULT_TIMEOUT_S,
    poll: float = DEFAULT_POLL_S,
    no_status_grace: float = DEFAULT_NO_STATUS_GRACE_S,
    should_cancel: Callable[[], bool] | None = None,
    on_change: Callable[[str, FirstbootStatus], None] | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, FirstbootStatus]:
    """Poll every VM in ``names`` until each reaches a terminal state.

    One session polls them all, so a batch is waited for together. ``timeout``
    and ``no_status_grace`` are seconds. ``on_change(name, status)`` is called
    when a VM's state or step changes. ``should_cancel`` is checked every poll;
    VMs still waiting then end as ``cancelled``. ``clock`` and ``sleep`` exist
    so tests need not wait.

    Terminal states:

    - ``done``: every script succeeded. ``ip`` is its IPv4 once tools report it
      again after the reboot, or ``None`` if that took too long.
    - ``failed``: a script failed; ``step`` and ``detail`` say which and why.
    - ``timeout``: still running at ``timeout``.
    - ``no-status``: tools have run past ``no_status_grace`` and nothing was
      ever published, so the base image predates status reporting and needs a
      fresh ``bake-base``. (Its first boot may well have succeeded.)
    - ``cancelled``.
    """
    pending = list(dict.fromkeys(names))
    tracks = {name: _Track() for name in pending}
    results: dict[str, FirstbootStatus] = {}
    start = clock()

    def emit(name: str, status: FirstbootStatus) -> None:
        track = tracks[name]
        key = (status.state, status.step)
        if key != track.last:
            track.last = key
            if on_change is not None:
                try:
                    on_change(name, status)
                except Exception:  # reporting must not break the wait
                    log.exception("on_change callback failed for %s", name)

    def finish(name: str, state: str, elapsed: float, **fields: Any) -> None:
        status = FirstbootStatus(state, elapsed=elapsed, **fields)
        results[name] = status
        pending.remove(name)
        emit(name, status)

    while pending:
        elapsed = clock() - start
        if should_cancel is not None and should_cancel():
            for name in list(pending):
                finish(name, "cancelled", elapsed, step=(tracks[name].last or (None, None))[1])
            break

        for name in list(pending):
            track = tracks[name]
            try:
                vm = get_vm_by_name(conn.content, name)
                if vm is None:
                    finish(name, "failed", elapsed, detail="The VM no longer exists on the host.")
                    continue
                values, ip, tools = _read(vm)
                track.errors = 0
            except Exception as exc:
                track.errors += 1
                log.debug("Reading %s failed (%d): %s", name, track.errors, exc, exc_info=True)
                if track.errors >= MAX_READ_ERRORS:
                    finish(name, "failed", elapsed, detail=f"Could not read the VM's state: {exc}")
                continue

            status, step = values.get("status"), values.get("step")
            track.seen_status = track.seen_status or bool(status)
            if tools and track.tools_since is None:
                track.tools_since = elapsed

            if status == "failed":
                finish(name, "failed", elapsed, step=step, detail=values.get("detail"))
            elif status == "done" or track.done_at is not None:
                if track.done_at is None:
                    track.done_at = elapsed
                if ip:
                    track.ip = ip
                if not tools or elapsed - track.done_at >= REBOOT_SETTLE_S:
                    track.rebooted = True
                if track.rebooted and tools and ip:
                    finish(name, "done", elapsed, step=step, ip=ip)
                elif elapsed - track.done_at >= POST_DONE_WAIT_S:
                    finish(name, "done", elapsed, step=step, ip=track.ip)
                else:
                    emit(name, FirstbootStatus("rebooting", step, elapsed=elapsed))
            elif (not track.seen_status and track.tools_since is not None
                  and elapsed - track.tools_since > no_status_grace):
                finish(name, "no-status", elapsed, detail=(
                    f"Guest tools have run for over {int(no_status_grace)}s but the VM never "
                    "reported a first-boot status: its base image predates status "
                    "reporting. Re-bake the base with bake-base. (The first boot itself may "
                    "have succeeded; check /var/log/firstboot.log on the VM.)"))
            elif elapsed >= timeout:
                finish(name, "timeout", elapsed, step=step, detail=(
                    f"Did not finish within {int(timeout)}s"
                    + (f"; it was on {step}." if step else ".")))
            elif status == "running":
                emit(name, FirstbootStatus("running", step, elapsed=elapsed))
            else:
                emit(name, FirstbootStatus("waiting", elapsed=elapsed))

        if pending:
            sleep(poll)
    return results
