#!/usr/bin/env python3
"""deploy-vm — Generate a VM's first-boot config, pack it, and clone the VM, in one step.

Thin CLI over ``recipes.deploy``. Equivalent to running gen-hostname,
gen-network, (gen-password,) pack-iso and clone-vm in turn, but the scripts are
rendered in memory and the ISO lives in a temp directory unless --keep-iso is
given. --dry-run prints those equivalent commands instead of running anything.
--install, --run, --add-user and --ssh-key add users, packages and commands to
the first boot (Linux); they have no single-step command, so --dry-run prints
the scripts they render to.

Settings that do not change from VM to VM (ESXi host, base, gateway, DNS, ...)
belong in a config profile; see cli/_config.py or the README.

Many VMs at once: put {n} in NAME (and --ip, --keep-iso) and give --range; the
batch is checked as a whole, then deployed -j at a time (recipes.deploy_batch).
"""

import argparse
import logging
import shlex
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import configgen
import vmkit
from configgen import NetworkConfig, ValidationError
from vmkit.vmx import DEFAULT_NETWORK
from vmkit.validate import validate_cpus, validate_mac, validate_memory

import recipes
from cli._common import (
    DEFAULT_LINUX_BACKEND,
    DEFAULT_WAIT_TIMEOUT_MIN,
    WaitTarget,
    add_wait_args,
    add_connection_args,
    arg_validator,
    batch_connector,
    batch_exit_code,
    batch_range,
    exit_on_error,
    log_batch_summary,
    parse_accounts,
    prompt_new_password,
    resolve_password,
    setup_cli_logging,
    tag_batch_log_lines,
    run_wait,
)
from cli._config import (
    ACCESS_KEYS, CLONE_KEYS, NETWORK_KEYS, add_config_args, apply_config,
)

log = logging.getLogger("deploy-vm")

DEFAULT_BASE = "ws-2025-base"

#: Config keys deploy-vm reads.
CONFIG_KEYS = CLONE_KEYS | NETWORK_KEYS | ACCESS_KEYS


def _csv(value: str) -> list[str]:
    """``a,b`` -> ``["a", "b"]``; blanks are dropped."""
    return [item.strip() for item in value.split(",") if item.strip()]


def _ip_or_cidr(value: str) -> tuple[str, int | None]:
    """``ADDR`` or ``ADDR/LEN`` -> ``(addr, len | None)``."""
    addr, sep, prefix = value.partition("/")
    addr = configgen.validate_ipv4(addr)
    return addr, configgen.validate_prefix(prefix) if sep else None


def build_parser(
    parser_class: type[argparse.ArgumentParser] = argparse.ArgumentParser,
) -> argparse.ArgumentParser:
    """deploy-vm's parser. deploy-stack passes a subclass whose ``error()`` raises,
    so each VM of a stack file is validated by exactly these rules."""
    parser = parser_class(
        prog="deploy-vm",
        description=(
            "Deploy a VM in one step: generate its hostname and network first-boot "
            "scripts (and optional password resets), pack them into a config ISO, "
            "clone the base VM with that ISO attached, and power it on."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  %(prog)s web01 --profile ubuntu --ip 192.168.1.50\n"
            "  %(prog)s web01 --profile ubuntu --ip 192.168.1.50/24 --reset-password root\n"
            "  %(prog)s web02 --profile ubuntu --dhcp --dry-run\n"
            "  %(prog)s 'cbom-ha-{n}' --range 91-96 --ip '192.168.4.{n}/16' --profile k8s -j 3\n"
            "  %(prog)s web03 --profile ubuntu --ip 192.168.1.52 --install nginx,postgresql \\\n"
            "      --run 'systemctl enable --now nginx' --add-user alice --ssh-key ~/.ssh/id_ed25519.pub\n"
            "  %(prog)s web04 --profile ubuntu --ip 192.168.1.53 --install nginx --wait\n"
            "  %(prog)s dc01 --platform windows --ip 10.0.0.10/24 --gateway 10.0.0.1 \\\n"
            "      --dns1 10.0.0.10 -s esxi.example.com -u root -b ws-2025-base\n\n"
            "Any option except NAME, --ip, --mac-address, the passwords, the first-boot\n"
            "content (--install, --run, --add-user) and the on/off switches can come\n"
            "from a config profile; a flag overrides it. --ssh-key and --ssh-user can too."
        ),
    )
    parser.add_argument(
        "name", metavar="NAME",
        help="VM name and hostname (RFC 1123). With --range, a template containing {n}.",
    )
    parser.add_argument(
        "--platform", required=True, choices=configgen.PLATFORMS,
        help="Guest OS family of the base image.",
    )

    net = parser.add_argument_group("guest network (the generated network script)")
    net.add_argument(
        "--ip", metavar="ADDR[/LEN]",
        help="Static IPv4 address, optionally with its prefix length. Required unless --dhcp. "
             "With --range, a template containing {n}.",
    )
    net.add_argument(
        "--prefix", type=arg_validator(configgen.validate_prefix), metavar="LEN",
        help="Subnet prefix length (1-32), if --ip has no /LEN.",
    )
    net.add_argument(
        "--gateway", type=arg_validator(configgen.validate_ipv4), metavar="ADDR",
        help="Default gateway. Required unless --dhcp.",
    )
    net.add_argument(
        "--dns1", type=arg_validator(configgen.validate_ipv4), metavar="ADDR",
        help="Primary DNS server. Required for static; optional for DHCP.",
    )
    net.add_argument(
        "--dns2", type=arg_validator(configgen.validate_ipv4), metavar="ADDR",
        help="Secondary DNS server.",
    )
    net.add_argument("--dns-suffix", metavar="SUFFIX", help="DNS search suffix.")
    net.add_argument(
        "--dhcp", action=argparse.BooleanOptionalAction, default=False,
        help="Use DHCP instead of a static IP. --no-dhcp overrides a DHCP profile.",
    )
    net.add_argument(
        "--backend", choices=configgen.LINUX_BACKENDS,
        help=f"Linux network stack (default: {DEFAULT_LINUX_BACKEND}); must match the "
             "base image. Invalid for windows.",
    )

    extra = parser.add_argument_group("extra first-boot content")
    extra.add_argument(
        "--reset-password", type=arg_validator(parse_accounts), metavar="USER[:PASS][,...]",
        help="Reset these local accounts' passwords on first boot (as gen-password -u). "
             "A bare USER is prompted for. Passwords are stored in plain text on the ISO.",
    )
    extra.add_argument(
        "--install", action="append", default=[], type=_csv, metavar="PKG[,PKG...]",
        help="apt package(s) to install on first boot, as 50-packages.sh (Linux; repeatable). "
             "PKG=VERSION and PKG/RELEASE work.",
    )
    extra.add_argument(
        "--run", action="append", default=[], metavar="CMD",
        help="Shell command to run as root on first boot, as 90-run.sh, after every other "
             "script (Linux; repeatable, run in order in one shell).",
    )
    extra.add_argument(
        "--add-user", action="append", default=[], type=arg_validator(parse_accounts),
        metavar="USER[:PASS][,...]",
        help="Create these accounts in the sudo group, as 40-users.sh (Linux; repeatable). "
             "A bare USER with an --ssh-key is key-only with passwordless sudo; without "
             "a key it is prompted for. An existing account is only added to sudo.",
    )
    extra.add_argument(
        "--ssh-key", action="append", default=[], metavar="FILE|KEY",
        help="SSH public key (a file, or the key itself) to authorize for every --add-user "
             "and for --ssh-user (Linux; repeatable). Also a config key, one or a list.",
    )
    extra.add_argument(
        "--ssh-user", metavar="USER",
        help="An account that already exists on the image and also gets the --ssh-key "
             "keys (e.g. the one the base was installed with). Also a config key.",
    )
    extra.add_argument(
        "--script", action="append", default=[], metavar="FILE",
        help="Extra first-boot script to run after the generated ones (repeatable).",
    )
    extra.add_argument(
        "--file", action="append", default=[], dest="payload", metavar="FILE",
        help="Payload file to stage on the guest, never executed (repeatable).",
    )

    vm = parser.add_argument_group("VM and ESXi")
    add_connection_args(vm)
    vm.add_argument("-d", "--datastore", default="datastore1", metavar="DS",
                    help="Datastore name (default: datastore1).")
    vm.add_argument("-b", "--base", default=DEFAULT_BASE, metavar="BASE",
                    help=f"Base VM to clone (default: {DEFAULT_BASE}).")
    vm.add_argument("--network", default=DEFAULT_NETWORK, metavar="PORTGROUP",
                    help=f"Port group for ethernet0 (default: {DEFAULT_NETWORK!r}).")
    vm.add_argument("-c", "--cpus", default=2, type=arg_validator(validate_cpus), metavar="N",
                    help="vCPUs (power of 2). Default: 2.")
    vm.add_argument("-r", "--ram", default=4096, type=arg_validator(validate_memory),
                    metavar="MB", help="RAM in MB. Default: 4096.")
    vm.add_argument("-m", "--mac-address", type=arg_validator(validate_mac), metavar="MAC",
                    help="Static MAC for ethernet0. Defaults to a random one.")
    vm.add_argument("--guest-os", metavar="ID",
                    help="VMware guestOS id. Defaults to the base VM's.")
    vm.add_argument("--max-usage", type=float, default=80.0, metavar="PCT",
                    help="Abort if the datastore would pass this %% full (default: 80).")
    vm.add_argument("--skip-disk-check", action="store_true",
                    help="Skip the datastore free-space check.")

    batch = parser.add_argument_group("many VMs at once")
    batch.add_argument(
        "--range", metavar="SPEC",
        help="Deploy one VM per number, substituted for {n} in NAME, --ip and --keep-iso: "
             "91-96, 91,92,95 or 1-3,7. A leading zero pads: 01-06. The batch is checked "
             "as a whole (names, IPs, datastore space) before any VM starts.",
    )
    batch.add_argument(
        "-j", "--jobs", type=int, default=recipes.DEFAULT_JOBS, metavar="N",
        help=f"With --range: VMs deployed at a time (default: {recipes.DEFAULT_JOBS}). "
             "A failed VM does not stop the others.",
    )

    run = parser.add_argument_group("run")
    run.add_argument("--no-power-on", dest="power_on", action="store_false",
                     help="Register the VM but leave it powered off.")
    run.add_argument("--keep-iso", type=Path, metavar="FILE",
                     help="Also save the config ISO here (default: temporary, deleted). "
                          "With --range, must contain {n}.")
    run.add_argument("--dry-run", action="store_true",
                     help="Validate and print the equivalent single-step commands; "
                          "change nothing.")
    run.add_argument("-v", "--verbose", action="store_true",
                     help="Verbose (DEBUG) console output.")

    add_wait_args(parser)
    add_config_args(parser)
    return parser


def _network_config(
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
    ip_value: tuple[str, int | None] | None,
) -> NetworkConfig:
    ip, cidr_prefix = ip_value or (None, None)
    dhcp, prefix, gateway = args.dhcp, args.prefix, args.gateway
    # Profile values must not fight what was typed: --ip beats a DHCP profile,
    # and --dhcp drops a static profile's prefix and gateway.
    if ip is not None and "dhcp" in args.from_config:
        dhcp = False
    if dhcp:
        prefix = None if "prefix" in args.from_config else prefix
        gateway = None if "gateway" in args.from_config else gateway
    if cidr_prefix is not None:
        if prefix is not None and prefix != cidr_prefix and "prefix" not in args.from_config:
            parser.error(f"--ip has /{cidr_prefix} but --prefix is {prefix}.")
        prefix = cidr_prefix
    try:
        return NetworkConfig(
            mode="dhcp" if dhcp else "static",
            ip=ip, prefix=prefix, gateway=gateway,
            dns1=args.dns1, dns2=args.dns2, dns_suffix=args.dns_suffix,
        )
    except ValidationError as exc:
        parser.error(str(exc))


def _backend(args: argparse.Namespace, parser: argparse.ArgumentParser) -> str | None:
    if args.platform == "windows":
        if args.backend is not None and "backend" not in args.from_config:
            parser.error("--backend is a Linux-only option; Windows has a single network stack.")
        return None
    return args.backend or DEFAULT_LINUX_BACKEND


def _equivalent_commands(
    args: argparse.Namespace,
    spec: recipes.DeploySpec,
    usernames: list[str],
    keep_iso: Path | None,
) -> list[list[str]]:
    """The single-step commands this deploy stands for (no passwords)."""
    plat, cfg = spec.platform, spec.network
    sfx = recipes.SCRIPT_SUFFIX[plat]
    iso = str(keep_iso or f"isos/{spec.name}-config.iso")

    cmds = [["gen-hostname", "--platform", plat, "-n", spec.name, "-o", f"10-hostname{sfx}"]]

    net = ["gen-network", "--platform", plat]
    if spec.backend:
        net += ["--backend", spec.backend]
    if cfg.mode == "dhcp":
        net.append("--dhcp")
    else:
        net += ["--ip", cfg.ip, "--prefix", str(cfg.prefix), "--gateway", cfg.gateway]
    for flag, value in (("--dns1", cfg.dns1), ("--dns2", cfg.dns2),
                        ("--dns-suffix", cfg.dns_suffix)):
        if value is not None:
            net += [flag, value]
    cmds.append(net + ["-o", f"20-network{sfx}"])

    scripts = [f"10-hostname{sfx}", f"20-network{sfx}"]
    for user in usernames:
        out = f"30-password-{user}{sfx}"
        cmds.append(["gen-password", "--platform", plat, "-u", user, "-o", out])
        scripts.append(out)

    # 40-users / 50-packages / 90-run have no single-step command; the dry run
    # prints them. On the disc the caller's scripts sit between 50 and 90.
    before, after = recipes.render_script_phases(spec)
    scripts += [name for name, _ in before[len(scripts):]]
    pack = ["pack-iso", *scripts, *args.script, *(name for name, _ in after)]
    for payload in args.payload:
        pack += ["--file", payload]
    cmds.append(pack + ["-o", iso])

    clone = ["clone-vm", "-n", spec.name, "-s", args.server, "-u", args.user]
    if args.port != 443:
        clone += ["-P", str(args.port)]
    clone += ["-d", args.datastore, "-b", args.base, "--network", args.network,
              "-c", str(args.cpus), "-r", str(args.ram)]
    if args.mac_address:
        clone += ["-m", args.mac_address]
    if args.guest_os:
        clone += ["--guest-os", args.guest_os]
    if args.max_usage != 80.0:
        clone += ["--max-usage", f"{args.max_usage:g}"]
    if args.skip_disk_check:
        clone.append("--skip-disk-check")
    clone += ["--iso", iso]
    if args.power_on:
        clone.append("--power-on")
    cmds.append(clone)
    return cmds


def _targets(
    args: argparse.Namespace, parser: argparse.ArgumentParser
) -> list[tuple[str, str | None, Path | None]]:
    """``(name, ip_text, keep_iso)`` per VM: one, or one per --range number."""
    placeholder = recipes.PLACEHOLDER
    keep = str(args.keep_iso) if args.keep_iso else None
    if args.range is None:
        for flag, value in (("NAME", args.name), ("--ip", args.ip), ("--keep-iso", keep)):
            if value and placeholder in value:
                parser.error(f"{flag} contains {placeholder} but --range was not given.")
        return [(args.name, args.ip, args.keep_iso)]

    if placeholder not in args.name:
        parser.error(f"--range needs {placeholder} in NAME, e.g. 'web-{placeholder}'.")
    if args.ip and placeholder not in args.ip:
        parser.error(f"--ip has no {placeholder}: every VM in the batch would get the same "
                     "address. Use e.g. '192.168.4.{n}/24', or --dhcp.")
    if args.mac_address:
        parser.error("--mac-address cannot be used with --range: VMs would share it.")
    if keep and placeholder not in keep:
        parser.error(f"--keep-iso needs {placeholder} with --range, or every VM's ISO "
                     "would overwrite the last.")
    if args.jobs < 1:
        parser.error("--jobs must be at least 1.")
    return [
        (recipes.expand(args.name, n),
         recipes.expand(args.ip, n) if args.ip else None,
         Path(recipes.expand(keep, n)) if keep else None)
        for n in batch_range(args, parser)
    ]


def _spec(
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
    name: str,
    ip_text: str | None,
    backend: str | None,
    accounts: tuple[tuple[str, str], ...],
    users: list[tuple[str, str | None]],
    keys: tuple[str, ...],
) -> recipes.DeploySpec:
    """Validate one VM's name and address and build its spec."""
    try:
        configgen.validate_hostname_rfc(name)
        ip_value = _ip_or_cidr(ip_text) if ip_text else None
    except ValueError as exc:
        parser.error(f"{name}: {exc}" if args.range else str(exc))
    return recipes.DeploySpec(
        name=name, platform=args.platform, network=_network_config(args, parser, ip_value),
        backend=backend, accounts=accounts,
        scripts=tuple(Path(p) for p in args.script),
        files=tuple(Path(p) for p in args.payload),
        setup=_setup(args, users, keys),
    )


@dataclass
class Plan:
    """What the arguments ask for, validated, before any prompt or connection.

    Shared by deploy-vm and deploy-stack so both validate a VM the same way.
    ``previews`` are the specs with placeholder passwords, enough to render and
    print; ``specs`` builds the real ones once passwords are known.
    """

    args: argparse.Namespace
    #: ``(name, ip_text, keep_iso)`` per VM: one, or one per --range number.
    targets: list[tuple[str, str | None, Path | None]]
    backend: str | None
    #: ``--reset-password`` accounts; ``None`` means prompt.
    reset: list[tuple[str, str | None]]
    #: ``--add-user`` accounts; ``None`` means key-only, or prompt if there is no key.
    users: list[tuple[str, str | None]]
    keys: tuple[str, ...]
    previews: list[recipes.DeploySpec]
    #: Per-VM settings for ``vmkit.clone_workflow``, minus the name and ISO.
    clone_options: dict

    def ssh_user(self) -> str | None:
        """Who the ``ssh`` line should name: the first --add-user, else --ssh-user
        (which only has access if there are keys)."""
        if self.users:
            return self.users[0][0]
        return self.args.ssh_user if self.keys else None

    def specs(
        self, parser: argparse.ArgumentParser, prompt: Callable[[str], str]
    ) -> list[recipes.DeploySpec]:
        """The real specs: bare passwords are filled in by ``prompt(username)``."""
        reset = tuple((user, pw if pw is not None else prompt(user)) for user, pw in self.reset)
        users = [(user, pw if pw is not None or self.keys else prompt(user))
                 for user, pw in self.users]
        return [
            _spec(self.args, parser, name, ip, self.backend, reset, users, self.keys)
            for name, ip, _ in self.targets
        ]


def parse_args(
    parser: argparse.ArgumentParser, argv: list[str] | None = None
) -> argparse.Namespace:
    """Apply the config file, parse ``argv``, and note which values came from the config."""
    from_config = apply_config(parser, CONFIG_KEYS, argv)
    args = parser.parse_args(argv)
    args.from_config = {k for k, v in from_config.items() if getattr(args, k) == v}
    return args


def _check_platform(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    """Refuse Linux-only features on Windows, naming the flag."""
    if args.platform != "windows":
        return
    for flag, given in (("--install", args.install), ("--run", args.run),
                        ("--add-user", args.add_user), ("--wait", getattr(args, "wait", False))):
        if given:
            parser.error(f"{flag} is Linux-only (a Windows VM has no apt or sudo); "
                         "use --script for a PowerShell script.")
    # A key or ssh-user from a shared config is not the user's request: skip it.
    for flag, key, given in (("--ssh-key", "ssh_key", args.ssh_key),
                             ("--ssh-user", "ssh_user", args.ssh_user)):
        if given and key not in args.from_config:
            parser.error(f"{flag} is Linux-only (a Windows VM has no sshd to authorize keys for).")
    args.ssh_key, args.ssh_user = [], None


def _setup(
    args: argparse.Namespace,
    users: list[tuple[str, str | None]],
    keys: tuple[str, ...],
) -> recipes.SetupSpec | None:
    return recipes.build_setup(
        packages=[pkg for group in args.install for pkg in group], run=args.run,
        users=users, ssh_keys=keys, ssh_user=args.ssh_user,
    )


def plan_deploy(args: argparse.Namespace, parser: argparse.ArgumentParser) -> Plan:
    """Validate everything renderable and work out the VMs to deploy.

    Exits via ``parser.error`` on a bad combination. Passwords are checked as
    they are parsed or prompted for, so a placeholder stands in here.
    """
    for path in [*args.script, *args.payload]:
        if not Path(path).is_file():
            parser.error(f"file not found: {path}")
    _check_platform(args, parser)
    if args.wait and not args.power_on:
        parser.error("--wait needs the VM powered on; drop --no-power-on.")
    if args.timeout < 1:
        parser.error("--timeout must be at least 1 minute.")

    targets = _targets(args, parser)
    backend = _backend(args, parser)
    reset = args.reset_password or []
    users = [pair for group in args.add_user for pair in group]
    dupes = sorted({u for u, _ in users if [n for n, _ in users].count(u) > 1})
    if dupes:
        parser.error(f"--add-user names {', '.join(dupes)} more than once.")
    try:
        keys = recipes.read_ssh_keys(args.ssh_key)
    except ValidationError as exc:
        parser.error(str(exc))

    placeholder_reset = tuple((user, "placeholder") for user, _ in reset)
    placeholder_users = [(user, "placeholder" if pw is not None or not keys else None)
                         for user, pw in users]
    previews = [_spec(args, parser, name, ip, backend, placeholder_reset, placeholder_users, keys)
                for name, ip, _ in targets]
    for preview in previews:
        try:
            recipes.render_scripts(preview)
        except ValidationError as exc:
            parser.error(f"{preview.name}: {exc}" if args.range else str(exc))

    clone_options = dict(
        base=args.base, datastore=args.datastore, cpus=args.cpus, mem_mb=args.ram,
        guest_os=args.guest_os, network=args.network, max_usage_pct=args.max_usage,
        skip_disk_check=args.skip_disk_check, power_on=args.power_on,
    )
    return Plan(args, targets, backend, reset, users, keys, previews, clone_options)


def _print_dry_run(args: argparse.Namespace, plan: Plan) -> None:
    usernames = [user for user, _ in plan.reset]
    if args.range:
        print(f"Dry run: deploy {len(plan.targets)} VMs from base '{args.base}' on "
              f"{args.server}, {min(args.jobs, len(plan.targets))} at a time. Each is "
              "equivalent to:")
    for preview, (_, _, keep_iso) in zip(plan.previews, plan.targets):
        if args.range:
            print(f"\n  # {preview.name}")
        else:
            print(f"Dry run: deploy '{preview.name}' from base '{args.base}' on "
                  f"{args.server}.")
            print("Equivalent commands:")
        for cmd in _equivalent_commands(args, preview, usernames, keep_iso):
            print("  " + shlex.join(cmd))
        print_setup_scripts(preview)


def print_setup_scripts(spec: recipes.DeploySpec) -> None:
    """Print the 40/50/90 scripts a dry run would pack (they have no single-step command)."""
    before, after = recipes.render_script_phases(spec)
    for name, text in [*before, *after]:
        if name.startswith(("10-", "20-", "30-")):
            continue
        print(f"  # --- {name} ---")
        print("".join(f"  {line}\n" if line.strip() else "\n" for line in text.splitlines()),
              end="")


def main() -> None:
    parser = build_parser()
    args = parse_args(parser)
    plan = plan_deploy(args, parser)

    if args.dry_run:
        _print_dry_run(args, plan)
        return

    specs = plan.specs(parser, lambda user: prompt_new_password(user, parser))
    targets, clone_options = plan.targets, plan.clone_options

    if args.range:
        _deploy_batch(args, plan, specs, targets, clone_options)
        return

    (spec,) = specs
    cfg = spec.network
    setup_cli_logging(spec.name, args.verbose)
    log.info("=" * 60)
    log.info("Deploy VM: %s  (base: %s, datastore: %s, network: %s)",
             spec.name, args.base, args.datastore, args.network)
    if cfg.mode == "static":
        log.info("Guest network: %s/%s via %s (%s)", cfg.ip, cfg.prefix, cfg.gateway,
                 plan.backend or args.platform)
    else:
        log.info("Guest network: DHCP (%s)", plan.backend or args.platform)
    log.info("=" * 60)

    password = resolve_password(args)

    with exit_on_error(log, "Deploy"):
        conn = vmkit.open_connection(args.server, args.user, password, args.port)
        result = recipes.deploy(
            conn, spec, keep_iso=args.keep_iso, mac=args.mac_address, **clone_options,
        )

    clone = result.clone
    log.info("Done. VM '%s' registered (MAC %s)%s.", clone.name, clone.mac,
             ", powering through first boot" if clone.powered_on else ", powered off")
    if result.iso_path:
        log.info("Config ISO kept at %s.", result.iso_path)

    if args.wait:
        code = run_wait(log, batch_connector(args, password), wait_targets(plan, [spec]),
                        timeout_min=args.timeout, batch=False)
        if code:
            sys.exit(code)


def wait_targets(plan: Plan, specs: list[recipes.DeploySpec]) -> list[WaitTarget]:
    return [
        WaitTarget(spec.name, spec.network.ip if spec.network.mode == "static" else None,
                   plan.ssh_user())
        for spec in specs
    ]


def _deploy_batch(
    args: argparse.Namespace,
    plan: Plan,
    specs: list[recipes.DeploySpec],
    targets: list[tuple[str, str | None, Path | None]],
    clone_options: dict,
) -> None:
    """``deploy-vm --range``: one template, many VMs."""
    deploy_many(
        args, specs,
        label=args.name.replace(recipes.PLACEHOLDER, "N"),
        headline=f"Deploy {len(specs)} VMs: {specs[0].name} .. {specs[-1].name}  "
                 f"(base: {args.base}, datastore: {args.datastore}, %d at a time)",
        jobs=args.jobs, shared=clone_options,
        keep_isos={name: keep for name, _, keep in targets if keep},
        wait=wait_targets(plan, specs) if args.wait else None, timeout_min=args.timeout,
    )


def deploy_many(
    args: argparse.Namespace,
    specs: list[recipes.DeploySpec],
    *,
    label: str,
    headline: str,
    jobs: int,
    shared: dict,
    per_vm: dict[str, dict] | None = None,
    keep_isos: dict[str, Path] | None = None,
    wait: list[WaitTarget] | None = None,
    timeout_min: int = DEFAULT_WAIT_TIMEOUT_MIN,
) -> None:
    """Deploy ``specs`` as one checked batch, log the summary, optionally wait for
    first boot, and exit with the batch's code. Shared by ``--range`` and deploy-stack.

    ``args`` supplies the connection (server, user, port, password) and ``verbose``;
    ``headline`` has one ``%d`` for the number of VMs run at a time. ``wait`` lists
    the VMs to wait for; any that failed to deploy are left out.
    """
    setup_cli_logging(label, args.verbose)
    tag_batch_log_lines()
    jobs = min(jobs, len(specs))
    log.info("=" * 60)
    log.info(headline, jobs)
    log.info("=" * 60)

    password = resolve_password(args)

    def on_plan(plan: vmkit.CapacityPlan) -> None:
        log.info("Batch fits: datastore %.1f%% -> %.1f%% after %d clones.",
                 plan.pct_now, plan.pct_after, plan.vm_count)
        for warning in plan.warnings:
            log.warning("%s", warning)

    def on_outcome(outcome: recipes.Outcome) -> None:
        if outcome.ok:
            log.info("Deployed (MAC %s).", outcome.result.clone.mac)

    with exit_on_error(log, "Deploy batch"):
        result = recipes.deploy_batch(
            batch_connector(args, password), specs,
            jobs=jobs, keep_isos=keep_isos, per_vm=per_vm,
            on_plan=on_plan, on_outcome=on_outcome,
            **shared,
        )

    log_batch_summary(log, result, lambda r: f"MAC {r.clone.mac}"
                      + (", powering through first boot" if r.clone.powered_on else ""))
    code = batch_exit_code(result)
    if wait and not result.cancelled:
        # Waiting happens after the whole batch: it must not hold -j worker slots.
        # Failures elsewhere in the batch don't stop us waiting for the rest.
        deployed = {o.name for o in result.succeeded}
        targets = [t for t in wait if t.name in deployed]
        if targets:
            wait_code = run_wait(log, batch_connector(args, password), targets,
                                 timeout_min=timeout_min, batch=True)
            code = code or wait_code
    sys.exit(code)


if __name__ == "__main__":
    main()
