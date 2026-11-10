"""recipes — multi-step workflows composed from vmkit, configgen and isokit.

The libraries stay independent of each other (vmkit knows nothing about
configgen), so the workflows that chain them live here. Same contract as the
libraries: parameters in, results or exceptions out, no prompting, printing or
``sys.exit`` — the CLIs (deploy-vm, bake-base) and a future API share them.

    deploy(conn, spec, ...)  hostname + network (+ password, users, packages, commands)
                             scripts -> config ISO -> clone
    install(conn, name=..., installer=..., seed=...)  autoinstall a -base-pre VM from scratch
    deploy_batch(connect, specs, ...) / update_batch(connect, names, ...)  many VMs, -j at a time
    load_stack(path) / argv_for(vm)  a stack file -> the deploy-vm arguments of each VM
    wait_for_firstboot(conn, names, ...)  poll deployed VMs' first-boot status (guestinfo)
    bake(conn, name=..., pre=..., setup_dir=...)  generalize a -base-pre clone into a base
"""

from recipes._bake import (
    DEFAULT_TIMEOUT_S as DEFAULT_BAKE_TIMEOUT_S,
    RUNNER_SCRIPT,
    SETUP_SCRIPT,
    BakeResult,
    bake,
    build_bake_iso,
    wait_for_power_off,
)
from recipes._batch import (
    DEFAULT_JOBS,
    MAX_BATCH,
    PLACEHOLDER,
    BatchResult,
    Outcome,
    current_item,
    expand,
    parse_range,
    run_batch,
)
from recipes._deploy import (
    SCRIPT_SUFFIX,
    DeployResult,
    DeploySpec,
    build_deploy_iso,
    deploy,
    deploy_batch,
    preflight_deploy_batch,
    render_script_phases,
    render_scripts,
)
from recipes._setup import (
    SetupSpec,
    UserSpec,
    build_setup,
    read_ssh_keys,
    render_setup_scripts,
    validate_setup,
)
from recipes._stack import Stack, StackError, StackVm, argv_for, load_stack, select_vms
from recipes._update import update_batch
from recipes._wait import FirstbootStatus, wait_for_firstboot
from recipes._install import (
    DEFAULT_DISK_GB,
    DEFAULT_GUEST_OS as DEFAULT_INSTALL_GUEST_OS,
    DEFAULT_TIMEOUT_S as DEFAULT_INSTALL_TIMEOUT_S,
    InstallResult,
    install,
)
from recipes.errors import (
    BakeTimeoutError,
    BatchPreflightError,
    InstallTimeoutError,
    PowerOffTimeoutError,
    RecipeError,
    SetupFilesNotFoundError,
)

__all__ = [
    "DEFAULT_JOBS",
    "MAX_BATCH",
    "PLACEHOLDER",
    "BatchPreflightError",
    "BatchResult",
    "Outcome",
    "current_item",
    "deploy_batch",
    "expand",
    "parse_range",
    "preflight_deploy_batch",
    "run_batch",
    "update_batch",
    "DEFAULT_BAKE_TIMEOUT_S",
    "DEFAULT_DISK_GB",
    "DEFAULT_INSTALL_GUEST_OS",
    "DEFAULT_INSTALL_TIMEOUT_S",
    "RUNNER_SCRIPT",
    "SCRIPT_SUFFIX",
    "SETUP_SCRIPT",
    "SetupSpec",
    "Stack",
    "StackError",
    "StackVm",
    "UserSpec",
    "BakeResult",
    "BakeTimeoutError",
    "DeployResult",
    "DeploySpec",
    "FirstbootStatus",
    "InstallResult",
    "InstallTimeoutError",
    "PowerOffTimeoutError",
    "RecipeError",
    "SetupFilesNotFoundError",
    "bake",
    "build_bake_iso",
    "build_deploy_iso",
    "argv_for",
    "build_setup",
    "deploy",
    "install",
    "load_stack",
    "read_ssh_keys",
    "render_script_phases",
    "render_scripts",
    "render_setup_scripts",
    "select_vms",
    "validate_setup",
    "wait_for_firstboot",
    "wait_for_power_off",
]
