"""Linux first-boot setup scripts: users, packages, commands and SSH keys.

configgen renders the per-VM identity (hostname, network, password resets). What
a VM is *for* -- accounts, apt packages, a few commands -- is workflow content,
so it is rendered here, from the same primitives configgen uses
(``sh_literal`` for every value baked into a script, ``validate_username``).

The scripts run as root from the first-boot runner, in this order:

    10-hostname, 20-network, 30-password-*, 40-users, 50-packages,
    <the caller's own scripts>, 90-run

Users come first so that, if a package install fails (the runner stops at the
first failure and does not reboot, but the network is already live), you can
still ssh in to look. ``90-run`` comes last so a command can use anything the
caller's scripts installed.
"""

import os
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from configgen import ValidationError, sh_literal, validate_username

USERS_SCRIPT = "40-users.sh"
PACKAGES_SCRIPT = "50-packages.sh"
RUN_SCRIPT = "90-run.sh"

#: ``apt-get update`` retries: the network may still be settling at first boot.
APT_UPDATE_TRIES = 60
APT_UPDATE_DELAY_S = 5

# Debian policy 5.6.1 for the name, plus apt's ``=version`` / ``/release`` suffix.
_PACKAGE = re.compile(
    r"^[a-z0-9][a-z0-9+.-]+(?:=[A-Za-z0-9.+~:_-]+|/[A-Za-z0-9._-]+)?$"
)
_KEY_TYPES = (
    "ssh-ed25519", "ssh-rsa", "ecdsa-sha2-", "sk-ssh-ed25519@openssh.com", "sk-ecdsa-sha2-",
)


@dataclass(frozen=True)
class UserSpec:
    """An account to create (or add to sudo) on first boot.

    With a ``password`` it is set and sudo asks for it. Without one the account
    is key-only: password login stays off and sudo is passwordless, since there
    is no password to ask for.
    """

    name: str
    password: str | None = None


@dataclass(frozen=True)
class SetupSpec:
    """What first boot should do beyond hostname and network.

    ``run`` are shell commands, executed in order in one shell as root.
    ``ssh_keys`` are literal public-key lines (see ``read_ssh_keys``) authorized
    for every user in ``users`` and for ``ssh_user``, an account that must
    already exist on the image.
    """

    packages: tuple[str, ...] = ()
    run: tuple[str, ...] = ()
    users: tuple[UserSpec, ...] = ()
    ssh_keys: tuple[str, ...] = ()
    ssh_user: str | None = None

    @property
    def empty(self) -> bool:
        # ssh_user alone does nothing: it only names who the keys go to.
        return not (self.packages or self.run or self.users or self.ssh_keys)


def _error(message: str, field: str, code: str) -> ValidationError:
    return ValidationError(message, field=field, code=code)


def check_ssh_key(key: str) -> str:
    """One public-key line, stripped. Rejects private keys and anything that is
    not a single line of a known key type: a stray newline would otherwise
    inject an extra ``authorized_keys`` entry (e.g. one with a forced command)."""
    key = key.strip()
    if "PRIVATE KEY" in key:
        raise _error("That looks like a private key. Pass the public key (.pub) instead.",
                     "ssh_keys", "ssh_key_private")
    if "\n" in key or "\r" in key or not key.startswith(_KEY_TYPES):
        raise _error(
            f"Not a single-line SSH public key (expected one starting with "
            f"{', '.join(t.rstrip('-') for t in _KEY_TYPES)}): {key[:40]!r}.",
            "ssh_keys", "ssh_key_invalid",
        )
    return key


def read_ssh_keys(values: Iterable[str]) -> tuple[str, ...]:
    """Turn ``FILE|KEY`` arguments into validated public-key lines.

    An argument that names an existing file (after ``~`` expansion) is read, and
    each non-blank, non-comment line of it is a key; anything else is taken as a
    literal key. Duplicates are dropped. Raises ``ValidationError``.
    """
    keys: list[str] = []
    for value in values:
        path = Path(os.path.expanduser(value))
        if path.is_file():
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise _error(f"Cannot read SSH key file {value}: {exc}.",
                             "ssh_keys", "ssh_key_unreadable") from exc
            lines = [ln for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
            if "PRIVATE KEY" in text:
                raise _error(f"{value} holds a private key. Pass the public key (.pub) instead.",
                             "ssh_keys", "ssh_key_private")
            if not lines:
                raise _error(f"SSH key file {value} is empty.", "ssh_keys", "ssh_key_empty")
        else:
            lines = [value]
        for line in lines:
            key = check_ssh_key(line)
            if key not in keys:
                keys.append(key)
    return tuple(keys)


def validate_setup(platform: str, setup: SetupSpec | None) -> None:
    """Check ``setup`` is renderable for ``platform``. Raises ``ValidationError``."""
    if setup is None or setup.empty:
        return
    if platform != "linux":
        raise _error("Packages, commands, users and SSH keys are Linux-only; "
                     "use a script for Windows.", "setup", "setup_linux_only")
    seen: set[str] = set()
    for user in setup.users:
        validate_username(user.name, field="users")
        if user.name in seen:
            raise _error(f"Duplicate user '{user.name}'.", "users", "users_duplicate")
        seen.add(user.name)
    if setup.ssh_user is not None:
        validate_username(setup.ssh_user, field="ssh_user")
    for pkg in setup.packages:
        if not _PACKAGE.match(pkg):
            raise _error(
                f"Invalid package '{pkg}': expected a Debian package name, optionally "
                "with =VERSION or /RELEASE.", "packages", "package_invalid")
    for key in setup.ssh_keys:
        check_ssh_key(key)
    if setup.ssh_keys and not (setup.users or setup.ssh_user):
        raise _error("--ssh-key needs --add-user or --ssh-user (or ssh-user in the profile).",
                     "ssh_keys", "ssh_keys_no_user")
    for cmd in setup.run:
        if not cmd.strip():
            raise _error("A --run command must not be empty.", "run", "run_empty")


_HEADER = "#!/usr/bin/env bash\n"


def _render_users(setup: SetupSpec) -> str:
    out = [_HEADER, "set -euo pipefail\n"]
    keyed = [u.name for u in setup.users]
    if setup.ssh_keys and setup.ssh_user and setup.ssh_user not in keyed:
        keyed.append(setup.ssh_user)
    keys = " ".join(sh_literal(k) for k in setup.ssh_keys)
    if setup.ssh_keys:
        out.append(
            "\n# Append each key to the user's authorized_keys, once, with strict modes.\n"
            "install_keys() {\n"
            '    local user=$1 group home\n'
            "    shift\n"
            '    group=$(id -gn "$user")\n'
            '    home=$(getent passwd "$user" | cut -d: -f6)\n'
            '    install -d -m 700 -o "$user" -g "$group" "$home/.ssh"\n'
            '    touch "$home/.ssh/authorized_keys"\n'
            '    chmod 600 "$home/.ssh/authorized_keys"\n'
            '    for key in "$@"; do\n'
            '        grep -qxF -- "$key" "$home/.ssh/authorized_keys" \\\n'
            '            || printf \'%s\\n\' "$key" >> "$home/.ssh/authorized_keys"\n'
            "    done\n"
            '    chown "$user:$group" "$home/.ssh/authorized_keys"\n'
            "}\n"
        )
    for user in setup.users:
        name = sh_literal(user.name)
        out.append(f"\n# --- user {user.name} ---\n")
        out.append(
            f"created=0\n"
            f"if ! id -u {name} >/dev/null 2>&1; then\n"
            f"    useradd -m -s /bin/bash -G sudo {name}\n"
            f"    created=1\n"
            f"else\n"
            f"    usermod -aG sudo {name}\n"
            f"fi\n"
        )
        if user.password is not None:
            out.append(
                f"printf '%s\\n' {sh_literal(f'{user.name}:{user.password}')} | chpasswd\n"
            )
        else:
            # '*' rather than '!': a '!' account is locked, which stops sshd from
            # accepting even a valid key. Only a new account is touched; an
            # existing one keeps whatever password it has.
            sudoers = f"/etc/sudoers.d/90-vmsetup-{user.name.replace('.', '_')}"  # '.' files are ignored
            line = sh_literal(f"{user.name} ALL=(ALL) NOPASSWD:ALL")
            out.append(
                f'if [ "$created" = 1 ]; then usermod -p \'*\' {name}; fi\n'
                f"tmp=$(mktemp)\n"
                f"printf '%s\\n' {line} > \"$tmp\"\n"
                f'chmod 0440 "$tmp"\n'
                f'visudo -cf "$tmp" >/dev/null\n'
                f'install -m 0440 -o root -g root "$tmp" {sh_literal(sudoers)}\n'
                f'rm -f "$tmp"\n'
            )
    if setup.ssh_keys and setup.ssh_user and setup.ssh_user not in {u.name for u in setup.users}:
        name = sh_literal(setup.ssh_user)
        out.append(
            f"\n# --- ssh-user {setup.ssh_user} ---\n"
            f"if ! id -u {name} >/dev/null 2>&1; then\n"
            f"    echo \"ssh-user {setup.ssh_user} does not exist on this image\" >&2\n"
            f"    exit 1\n"
            f"fi\n"
        )
    if setup.ssh_keys:
        out.append("\n")
        out.extend(f"install_keys {sh_literal(n)} {keys}\n" for n in keyed)
    return "".join(out)


def _render_packages(setup: SetupSpec) -> str:
    packages = " ".join(sh_literal(p) for p in setup.packages)
    return (
        f"{_HEADER}set -euo pipefail\n"
        "export DEBIAN_FRONTEND=noninteractive\n"
        "\n# The network may still be settling, so retry the index refresh.\n"
        f"for i in $(seq {APT_UPDATE_TRIES}); do\n"
        "    apt-get update && break\n"
        f"    [ \"$i\" -lt {APT_UPDATE_TRIES} ] || {{ echo 'apt-get update kept failing' >&2; exit 1; }}\n"
        f"    sleep {APT_UPDATE_DELAY_S}\n"
        "done\n"
        f"apt-get -y -o DPkg::Lock::Timeout=600 install {packages}\n"
    )


def _render_run(setup: SetupSpec) -> str:
    out = [_HEADER, "set -euo pipefail\n"]
    for cmd in setup.run:
        # Echo first so the runner's log shows what ran; the command itself is
        # spliced in verbatim, so cd/exports carry over to the next one.
        out.append(f"\nprintf '+ %s\\n' {sh_literal(cmd)}\n{cmd}\n")
    return "".join(out)


def render_setup_scripts(
    platform: str, setup: SetupSpec | None
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Render ``setup`` as ``(before, after)`` lists of ``(disc_name, text)``.

    ``before`` (40-users, 50-packages) goes ahead of the caller's own scripts and
    ``after`` (90-run) behind them. Only non-empty parts are produced. Raises
    ``configgen.ValidationError``.
    """
    validate_setup(platform, setup)
    before: list[tuple[str, str]] = []
    after: list[tuple[str, str]] = []
    if setup is None:
        return before, after
    if setup.users or setup.ssh_keys:
        before.append((USERS_SCRIPT, _render_users(setup)))
    if setup.packages:
        before.append((PACKAGES_SCRIPT, _render_packages(setup)))
    if setup.run:
        after.append((RUN_SCRIPT, _render_run(setup)))
    return before, after


def build_setup(
    *,
    packages: Sequence[str] = (),
    run: Sequence[str] = (),
    users: Sequence[tuple[str, str | None]] = (),
    ssh_keys: Sequence[str] = (),
    ssh_user: str | None = None,
) -> SetupSpec | None:
    """A ``SetupSpec`` from loose parts, or ``None`` when there is nothing to do.

    ``ssh_keys`` are literal key lines; run them through ``read_ssh_keys`` first.
    """
    spec = SetupSpec(
        packages=tuple(packages), run=tuple(run),
        users=tuple(UserSpec(name, password) for name, password in users),
        ssh_keys=tuple(ssh_keys), ssh_user=ssh_user,
    )
    return None if spec.empty else spec
