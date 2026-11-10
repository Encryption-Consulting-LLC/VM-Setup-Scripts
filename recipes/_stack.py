"""Stack files: a whole lab of VMs described in one TOML file.

    profile = "ubuntu"        # also: wait, timeout, jobs
    install = ["curl"]        # anything else here applies to every VM

    [vm.web01]
    ip = "192.168.1.50"
    install = ["nginx"]

    [vm."k8s-{n}"]
    range = "61-63"
    ip = "192.168.1.{n}"

This module only reads and merges. It knows the option names deploy-vm takes
but not how to validate their values: each VM is turned into the argv of an
equivalent ``deploy-vm`` command (``Stack.argv``), and deploy-vm's own parser
checks it. So a value is valid in a stack file exactly when it is valid on the
command line, and the two cannot drift apart.

Merging: list keys concatenate (top level, then the VM's own); scalars are
overridden by the VM's value. Paths in ``script``, ``file`` and ``ssh-key`` are
resolved against the stack file's directory.
"""

import os
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from recipes._batch import expand, parse_range

#: Per-VM keys whose values are lists; top level and the VM's own concatenate.
LIST_KEYS = ("install", "run", "script", "file", "add-user", "ssh-key", "reset-password")
#: Per-VM keys that take one value; the VM's overrides the top level's.
SCALAR_KEYS = (
    "platform", "ip", "dhcp", "prefix", "gateway", "dns1", "dns2", "dns-suffix", "backend",
    "base", "network", "cpus", "ram", "mac-address", "guest-os", "ssh-user", "range",
)
VM_KEYS = frozenset(LIST_KEYS + SCALAR_KEYS)
#: Whole-stack settings: only at the top level, and a CLI flag overrides them.
STACK_KEYS = frozenset({"profile", "wait", "timeout", "jobs"})

_PATH_KEYS = frozenset({"script", "file"})
_KEY_TYPES = ("ssh-", "ecdsa-", "sk-")


class StackError(ValueError):
    """A stack file is unreadable or holds an invalid entry. The message names the
    file (and table)."""


@dataclass(frozen=True)
class StackVm:
    """One ``[vm.X]`` table with the top-level values merged in.

    ``name`` may be a template with ``{n}`` when ``settings`` has a ``range``.
    ``table`` labels it in error messages.
    """

    name: str
    table: str
    settings: Mapping[str, Any]

    def names(self) -> list[str]:
        """The VM names this table stands for."""
        if "range" not in self.settings:
            return [self.name]
        return [expand(self.name, n) for n in self.numbers()]

    def numbers(self) -> list[str]:
        """The ``range`` numbers, as text. Raises ``StackError`` if it is malformed."""
        try:
            return parse_range(str(self.settings["range"]))
        except ValueError as exc:
            raise StackError(f"{self.table}: range: {exc}") from exc


@dataclass(frozen=True)
class Stack:
    path: Path
    vms: tuple[StackVm, ...]
    profile: str | None = None
    wait: bool | None = None
    timeout: int | None = None
    jobs: int | None = None
    #: Every key the file set at the top level, for the dry run.
    top_level: Mapping[str, Any] = field(default_factory=dict)

    def names(self) -> list[str]:
        return [n for vm in self.vms for n in vm.names()]

    def where(self, vm: StackVm) -> str:
        return f"{self.path} {vm.table}"


def _norm(key: str) -> str:
    return key.replace("_", "-")


def _values(table: Mapping[str, Any], where: str, allowed: Iterable[str]) -> dict[str, Any]:
    """Normalize key spellings, reject unknown keys, and check each value's shape
    (not its meaning: deploy-vm judges that)."""
    out: dict[str, Any] = {}
    allowed = set(allowed)
    for raw, value in table.items():
        key = _norm(raw)
        if key not in allowed:
            raise StackError(
                f"{where}: unknown key '{raw}'. Allowed: {', '.join(sorted(allowed))}.")
        if key in LIST_KEYS:
            items = value if isinstance(value, list) else [value]
            if not all(isinstance(i, str) for i in items):
                raise StackError(f"{where}: '{raw}' must be a string or a list of strings, "
                                 f"got {value!r}.")
            out[key] = list(items)
        elif isinstance(value, (list, dict)):
            raise StackError(f"{where}: '{raw}' takes a single value, got {value!r}.")
        else:
            out[key] = value
    return out


def _resolve_paths(settings: dict[str, Any], base: Path) -> None:
    """Make ``script`` / ``file`` / file-valued ``ssh-key`` entries relative to the
    stack file, with ``~`` expanded. A literal public key is left alone."""
    def resolve(value: str) -> str:
        path = Path(os.path.expanduser(value))
        return str(path if path.is_absolute() else base / path)

    for key in _PATH_KEYS & settings.keys():
        settings[key] = [resolve(v) for v in settings[key]]
    if "ssh-key" in settings:
        settings["ssh-key"] = [
            v if v.lstrip().startswith(_KEY_TYPES) else resolve(v) for v in settings["ssh-key"]
        ]


def _merge(top: Mapping[str, Any], own: Mapping[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = {k: list(v) if isinstance(v, list) else v for k, v in top.items()}
    for key, value in own.items():
        merged[key] = [*merged.get(key, []), *value] if key in LIST_KEYS else value
    return merged


def load_stack(path: str | Path) -> Stack:
    """Read and merge a stack file. Raises ``StackError`` naming the file."""
    path = Path(path)
    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
    except OSError as exc:
        raise StackError(f"Cannot read stack file {path}: {exc.strerror}.") from exc
    except tomllib.TOMLDecodeError as exc:
        raise StackError(f"Invalid TOML in {path}: {exc}") from exc

    tables = data.pop("vm", None)
    if not isinstance(tables, dict) or not tables:
        raise StackError(f"{path}: no VMs. Add at least one [vm.NAME] table.")
    top_raw = _values(data, f"{path} (top level)", VM_KEYS | STACK_KEYS)
    stack_level = {k: top_raw.pop(k) for k in list(top_raw) if k in STACK_KEYS}
    for key, kind, label in (("profile", str, "a profile name"), ("wait", bool, "true or false"),
                             ("timeout", int, "a number of minutes"), ("jobs", int, "a number")):
        value = stack_level.get(key)
        # (bool is an int in Python; a timeout of `true` is not a number of minutes)
        if value is not None and not (
            isinstance(value, kind) and (kind is bool or not isinstance(value, bool))
        ):
            raise StackError(f"{path}: '{key}' must be {label}, got {value!r}.")
    _resolve_paths(top_raw, path.parent)

    vms = []
    for name, table in tables.items():
        bare = name.replace("_", "").replace("-", "").isalnum()  # else TOML needs quotes
        label = f"[vm.{name}]" if bare else f'[vm."{name}"]'
        if not isinstance(table, dict):
            raise StackError(f"{path}: {label} must be a table.")
        own = _values(table, f"{path} {label}", VM_KEYS)
        _resolve_paths(own, path.parent)
        settings = _merge(top_raw, own)
        if "range" in settings and "mac-address" in settings:
            raise StackError(f"{path} {label}: mac-address cannot be used with range: "
                             "the VMs would share it.")
        vms.append(StackVm(name=name, table=label, settings=settings))
    return Stack(path=path, vms=tuple(vms), top_level={**top_raw, **stack_level}, **stack_level)


def select_vms(stack: Stack, only: Iterable[str]) -> Stack:
    """Keep only the VMs named in ``only`` (matched against the expanded names).

    From a ``range`` table only the numbers asked for stay. Raises ``StackError``
    for a name the stack does not have.
    """
    wanted = list(dict.fromkeys(only))
    unknown = [n for n in wanted if n not in stack.names()]
    if unknown:
        raise StackError(f"--only: no VM named {', '.join(unknown)} in {stack.path}. "
                         f"The stack has: {', '.join(stack.names())}.")
    kept = []
    for vm in stack.vms:
        chosen = [n for n in vm.names() if n in wanted]
        if not chosen:
            continue
        if "range" in vm.settings:
            numbers = [n for n, name in zip(vm.numbers(), vm.names()) if name in chosen]
            vm = replace(vm, settings={**vm.settings, "range": ",".join(numbers)})
        kept.append(vm)
    return replace(stack, vms=tuple(kept))


def argv_for(vm: StackVm) -> list[str]:
    """The ``deploy-vm`` arguments (after the program name) that stand for ``vm``.

    Every option is written ``--name=value`` so a value that starts with ``-`` is
    not mistaken for another option.
    """
    argv = [vm.name]
    settings = vm.settings
    for key in SCALAR_KEYS:
        if key not in settings:
            continue
        value = settings[key]
        if isinstance(value, bool):
            argv.append(f"--{key}" if value else f"--no-{key}")
        else:
            argv.append(f"--{key}={value}")
    for key in LIST_KEYS:
        values = settings.get(key, [])
        if key == "reset-password" and values:
            argv.append(f"--{key}={','.join(values)}")  # one flag: the option is not repeatable
        else:
            argv.extend(f"--{key}={v}" for v in values)
    return argv


__all__ = [
    "LIST_KEYS", "SCALAR_KEYS", "STACK_KEYS", "VM_KEYS",
    "Stack", "StackError", "StackVm", "argv_for", "load_stack", "select_vms",
]
