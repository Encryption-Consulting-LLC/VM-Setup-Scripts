#!/usr/bin/env python3
"""deploy-stack — Deploy a whole lab of VMs described in one TOML file.

Thin CLI over ``recipes.deploy_batch``. Each ``[vm.X]`` table (merged with the
file's top-level values) becomes the arguments of an equivalent ``deploy-vm``
command and is validated by deploy-vm's own parser, so a VM is valid in a stack
file exactly when it is valid on the command line. Then the whole stack is
checked as one batch (unique names and IPs, not already on the host, room on
the datastore for every clone together) and deployed -j at a time; with --wait
the first boots are waited for together afterwards. See stack.example.toml.
"""

import argparse
import logging
import shlex
from pathlib import Path

import recipes
from cli import deploy_vm
from cli._common import (
    DEFAULT_WAIT_TIMEOUT_MIN,
    add_connection_args,
    add_wait_args,
    prompt_new_password,
)
from cli._config import CONNECTION_KEYS, add_config_args, apply_config

log = logging.getLogger("deploy-stack")


class StackUsageError(Exception):
    """A usage error found while validating one VM, raised instead of exiting."""


class _RaisingParser(argparse.ArgumentParser):
    """deploy-vm's parser, but ``error()`` raises so the stack can say which VM."""

    def error(self, message: str):
        raise StackUsageError(message)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="deploy-stack",
        description=(
            "Deploy every VM of a stack file as one batch: all of it is checked first "
            "(names, IPs, datastore space), then VMs are deployed -j at a time and a "
            "per-VM summary is printed."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  %(prog)s lab.toml --dry-run\n"
            "  %(prog)s lab.toml --wait\n"
            "  %(prog)s lab.toml --only web01,k8s-62 -j 2\n\n"
            "Each VM takes the deploy-vm long options as keys (see stack.example.toml);\n"
            "install, run, script, file, add-user, ssh-key and reset-password are lists\n"
            "that add up across the top level and the VM; the rest, the VM overrides."
        ),
    )
    parser.add_argument("file", metavar="FILE", type=Path, help="The stack file (TOML).")

    vm = parser.add_argument_group("ESXi")
    add_connection_args(vm)
    vm.add_argument("-d", "--datastore", default="datastore1", metavar="DS",
                    help="Datastore for every VM (default: datastore1).")
    vm.add_argument("--max-usage", type=float, default=80.0, metavar="PCT",
                    help="Abort if the datastore would pass this %% full (default: 80).")
    vm.add_argument("--skip-disk-check", action="store_true",
                    help="Skip the datastore free-space check.")

    run = parser.add_argument_group("run")
    run.add_argument("-j", "--jobs", type=int, default=None, metavar="N",
                     help="VMs deployed at a time (default: the file's jobs, else "
                          f"{recipes.DEFAULT_JOBS}). A failed VM does not stop the others.")
    run.add_argument("--only", metavar="NAME[,NAME...]",
                     help="Deploy only these VMs (names after {n} is expanded).")
    run.add_argument("--dry-run", action="store_true",
                     help="Validate and print each VM's settings and equivalent commands; "
                          "change nothing.")
    run.add_argument("-v", "--verbose", action="store_true",
                     help="Verbose (DEBUG) console output.")
    add_wait_args(parser, stack=True)
    add_config_args(parser)
    return parser


def main() -> None:
    parser = build_parser()
    apply_config(parser, CONNECTION_KEYS)
    args = parser.parse_args()

    try:
        stack = recipes.load_stack(args.file)
        if args.only:
            stack = recipes.select_vms(stack, [n.strip() for n in args.only.split(",") if n.strip()])
        stack.names()  # surfaces a malformed range before anything else
    except recipes.StackError as exc:
        parser.error(str(exc))
    if not stack.vms:
        parser.error("--only selected no VMs.")

    jobs = args.jobs if args.jobs is not None else stack.jobs or recipes.DEFAULT_JOBS
    timeout = args.timeout if args.timeout is not None else stack.timeout or DEFAULT_WAIT_TIMEOUT_MIN
    wait = args.wait if args.wait is not None else bool(stack.wait)
    profile = args.profile or stack.profile
    if jobs < 1:
        parser.error("--jobs must be at least 1.")
    if timeout < 1:
        parser.error("--timeout must be at least 1 minute.")

    # What every VM's deploy-vm command shares: the connection and where config comes from.
    common = [f"--server={args.server}", f"--user={args.user}", f"--port={args.port}",
              f"--datastore={args.datastore}", f"--max-usage={args.max_usage}"]
    if args.skip_disk_check:
        common.append("--skip-disk-check")
    if profile:
        common.append(f"--profile={profile}")
    if args.config:
        common.append(f"--config={args.config}")

    plans: list[tuple[recipes.StackVm, list[str], deploy_vm.Plan]] = []
    for vm in stack.vms:
        argv = [*recipes.argv_for(vm), *common]
        try:
            vm_parser = deploy_vm.build_parser(_RaisingParser)
            vm_args = deploy_vm.parse_args(vm_parser, argv)
            plan = deploy_vm.plan_deploy(vm_args, vm_parser)
            if wait and vm_args.platform == "windows":
                raise StackUsageError("--wait is Linux-only; first-boot status needs the "
                                      "Linux runner and open-vm-tools.")
        except StackUsageError as exc:
            parser.error(f"{stack.where(vm)}: {exc}")
        plans.append((vm, argv, plan))

    if args.dry_run:
        _dry_run(args, stack, plans, jobs, wait)
        return

    prompted: dict[str, str] = {}

    def prompt(user: str) -> str:
        # One question per account for the whole stack, not one per VM.
        if user not in prompted:
            prompted[user] = prompt_new_password(user, parser)
        return prompted[user]

    specs: list[recipes.DeploySpec] = []
    per_vm: dict[str, dict] = {}
    wait_targets = []
    for vm, _, plan in plans:
        try:
            vm_specs = plan.specs(_RaisingParser(prog="deploy-vm"), prompt)
        except StackUsageError as exc:
            parser.error(f"{stack.where(vm)}: {exc}")
        for spec, (_, _, keep) in zip(vm_specs, plan.targets):
            options = {k: plan.clone_options[k]
                       for k in ("base", "cpus", "mem_mb", "guest_os", "network")}
            if plan.args.mac_address:  # only without --range (checked by plan_deploy)
                options["mac"] = plan.args.mac_address
            per_vm[spec.name] = options
        wait_targets += deploy_vm.wait_targets(plan, vm_specs)
        specs += vm_specs

    shared = {k: v for k, v in plans[0][2].clone_options.items()
              if k in ("base", "cpus", "mem_mb", "datastore", "max_usage_pct",
                       "skip_disk_check", "power_on")}
    deploy_vm.deploy_many(
        args, specs,
        label=args.file.stem,
        headline=f"Deploy stack {args.file}: {len(specs)} VMs "
                 f"(datastore: {args.datastore}, %d at a time)",
        jobs=jobs, shared=shared, per_vm=per_vm,
        wait=wait_targets if wait else None, timeout_min=timeout,
    )


def _dry_run(args, stack, plans, jobs: int, wait: bool) -> None:
    total = sum(len(plan.targets) for _, _, plan in plans)
    print(f"Dry run: deploy stack {stack.path}: {total} VMs from {len(plans)} tables on "
          f"{args.server}, {min(jobs, total)} at a time"
          + (", then wait for first boot." if wait else "."))
    for vm, argv, plan in plans:
        print(f"\n# {vm.table}  ->  {', '.join(n for n, _, _ in plan.targets)}")
        print("  deploy-vm " + shlex.join(argv))
        for key, value in vm.settings.items():
            shown = ", ".join(value) if isinstance(value, list) else value
            print(f"    {key} = {shown}")
        deploy_vm._print_dry_run(plan.args, plan)


if __name__ == "__main__":
    main()
