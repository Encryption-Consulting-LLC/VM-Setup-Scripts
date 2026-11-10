"""Stack files (recipes._stack), per-VM batch settings, and deploy-stack."""

from types import SimpleNamespace

import pytest
import vmkit
from configgen import NetworkConfig

import recipes
from cli import deploy_stack

KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEPs2XdrZbNUbofSRpJKPPCVZLjl/6OUp9tc79xzPuih me@host"

STACK = f"""
profile = "ubuntu"
wait = true
timeout = 40
jobs = 2
install = ["curl"]
ssh-key = ["{KEY}", "keys/id.pub"]
add-user = ["alice"]
ram = 2048

[vm.web01]
ip = "192.168.1.50"
install = ["nginx"]
run = ["systemctl enable --now nginx"]
ram = 8192

[vm.db01]
ip = "192.168.1.60/24"
script = ["scripts/db.sh", "~/x.sh"]
file = "files/schema.sql"
dns_suffix = "corp.example.com"

[vm."k8s-{{n}}"]
range = "61-63"
ip = "192.168.1.{{n}}"
install = ["containerd"]
"""

CONFIG = """
[defaults]
server = "esxi"
user = "root"
[profile.ubuntu]
platform = "linux"
base = "ub-base"
prefix = 24
gateway = "192.168.1.1"
dns1 = "192.168.1.10"
"""


@pytest.fixture
def stack_file(tmp_path):
    (tmp_path / "lab").mkdir()
    path = tmp_path / "lab" / "lab.toml"
    path.write_text(STACK)
    return path


def write(tmp_path, body):
    path = tmp_path / "s.toml"
    path.write_text(body)
    return path


# --------------------------------------------------------------------------- #
# Parsing and merging                                                         #
# --------------------------------------------------------------------------- #
def test_stack_level_keys_are_separate_from_vm_keys(stack_file):
    stack = recipes.load_stack(stack_file)
    assert (stack.profile, stack.wait, stack.timeout, stack.jobs) == ("ubuntu", True, 40, 2)
    assert [vm.name for vm in stack.vms] == ["web01", "db01", "k8s-{n}"]
    assert "profile" not in stack.vms[0].settings and "wait" not in stack.vms[0].settings


def test_lists_concatenate_and_scalars_override(stack_file):
    web, db, _ = recipes.load_stack(stack_file).vms
    assert web.settings["install"] == ["curl", "nginx"]
    assert web.settings["ram"] == 8192 and db.settings["ram"] == 2048
    assert web.settings["add-user"] == ["alice"] and db.settings["install"] == ["curl"]


def test_a_string_where_a_list_is_expected_is_one_item(stack_file):
    assert recipes.load_stack(stack_file).vms[1].settings["file"] == [
        str(stack_file.parent / "files/schema.sql")]


def test_paths_are_relative_to_the_stack_file_with_tilde_expanded(stack_file, monkeypatch):
    monkeypatch.setenv("HOME", "/home/test")
    db = recipes.load_stack(stack_file).vms[1]
    assert db.settings["script"] == [str(stack_file.parent / "scripts/db.sh"), "/home/test/x.sh"]
    # a literal key stays; a key file is resolved
    assert db.settings["ssh-key"] == [KEY, str(stack_file.parent / "keys/id.pub")]


def test_underscore_spellings_are_accepted(stack_file):
    assert recipes.load_stack(stack_file).vms[1].settings["dns-suffix"] == "corp.example.com"


def test_range_expansion_and_names(stack_file):
    stack = recipes.load_stack(stack_file)
    assert stack.names() == ["web01", "db01", "k8s-61", "k8s-62", "k8s-63"]


def test_select_keeps_only_asked_for_names_and_narrows_ranges(stack_file):
    stack = recipes.select_vms(recipes.load_stack(stack_file), ["k8s-63", "web01", "k8s-61"])
    assert stack.names() == ["web01", "k8s-61", "k8s-63"]
    assert stack.vms[1].settings["range"] == "61,63"


def test_select_keeps_zero_padding():
    # zero-padded numbers stay padded after narrowing
    vm = recipes.StackVm("w-{n}", "[vm.w]", {"range": "01-03"})
    stack = recipes.Stack(path="x", vms=(vm,))
    assert recipes.select_vms(stack, ["w-02", "w-03"]).vms[0].names() == ["w-02", "w-03"]


def test_select_unknown_name(stack_file):
    with pytest.raises(recipes.StackError, match="no VM named nope.*web01, db01"):
        recipes.select_vms(recipes.load_stack(stack_file), ["nope"])


@pytest.mark.parametrize("body, message", [
    ('[vm.a]\nbogus = 1\n', r"s.toml \[vm.a\]: unknown key 'bogus'"),
    ('bogus = 1\n[vm.a]\nip = "1.1.1.1"\n', r"top level\): unknown key 'bogus'"),
    ('[vm.a]\nprofile = "x"\n', r"\[vm.a\]: unknown key 'profile'"),
    ('', "no VMs"),
    ('[vm.a]\nrange = "1-2"\nmac-address = "00:50:56:00:00:01"\n', "mac-address cannot be used"),
    ('[vm.a]\nrange = "3-1"\n', "backwards"),
    ('[vm.a]\nip = ["x"]\n', "takes a single value"),
    ('[vm.a]\ninstall = [1]\n', "string or a list of strings"),
    ('timeout = "soon"\n[vm.a]\nip = "1.1.1.1"\n', "'timeout' must be"),
    ('wait = 1\n[vm.a]\nip = "1.1.1.1"\n', "'wait' must be"),
    ('vm = 3\n', "no VMs"),
    ('[vm]\na = 3\n', r"\[vm.a\] must be a table"),
    ('[vm.a\n', "Invalid TOML"),
])
def test_bad_stack_files(tmp_path, body, message):
    stack_error = None
    try:
        stack = recipes.load_stack(write(tmp_path, body))
        stack.names()
    except recipes.StackError as exc:
        stack_error = exc
    assert stack_error is not None and __import__("re").search(message, str(stack_error))


def test_missing_file(tmp_path):
    with pytest.raises(recipes.StackError, match="Cannot read stack file"):
        recipes.load_stack(tmp_path / "nope.toml")


def test_argv_for_uses_long_options_with_equals(stack_file, monkeypatch):
    monkeypatch.setenv("HOME", "/home/test")
    web = recipes.load_stack(stack_file).vms[0]
    argv = recipes.argv_for(web)
    assert argv[0] == "web01"
    assert "--ip=192.168.1.50" in argv and "--ram=8192" in argv
    assert argv.count("--install=curl") == 1 and "--install=nginx" in argv
    assert "--run=systemctl enable --now nginx" in argv


def test_argv_for_booleans_and_dash_values_and_one_reset_password():
    vm = recipes.StackVm("a", "[vm.a]", {"dhcp": False, "run": ["-x"],
                                         "reset-password": ["root:S3cret!x", "svc"]})
    argv = recipes.argv_for(vm)
    assert "--no-dhcp" in argv and "--run=-x" in argv
    assert argv.count("--reset-password=root:S3cret!x,svc") == 1


# --------------------------------------------------------------------------- #
# Per-VM clone settings in the batch                                          #
# --------------------------------------------------------------------------- #
class Conn:
    content = None

    def close(self):
        pass


def spec(name, ip):
    net = NetworkConfig(mode="static", ip=ip, prefix=24, gateway="192.168.1.1", dns1="192.168.1.1")
    return recipes.DeploySpec(name=name, platform="linux", network=net, backend="netplan")


@pytest.fixture
def host(monkeypatch):
    state = SimpleNamespace(clones=[], plans=[])
    monkeypatch.setattr(vmkit, "list_vm_names", lambda content: set())

    def plan(content, datastore, specs, max_usage_pct):
        state.plans.append(list(specs))
        p = SimpleNamespace(pct_now=1.0, pct_after=2.0, vm_count=len(specs), warnings=())
        p.raise_if_insufficient = lambda: p
        return p

    monkeypatch.setattr(vmkit, "plan_capacity", plan)

    def clone(conn, **kw):
        state.clones.append(kw)
        return vmkit.CloneResult(name=kw["name"], mac=kw["mac"], guest_os="x", total_vms=2,
                                 powered_on=kw.get("power_on", False))

    monkeypatch.setattr(vmkit, "clone_workflow", clone)
    monkeypatch.setattr(vmkit, "cleanup_partial_clone",
                        lambda conn, name, ds: vmkit.CleanupResult(name=name, deleted=True))
    return state


def test_per_vm_settings_override_the_shared_ones_in_clone_and_capacity_plan(host):
    specs = [spec("a", "192.168.1.1"), spec("b", "192.168.1.2")]
    result = recipes.deploy_batch(
        Conn, specs, base="small", datastore="ds", cpus=2, mem_mb=4096, network="Shared",
        power_on=True,
        per_vm={"b": {"base": "big", "cpus": 8, "mem_mb": 16384, "network": "Lab",
                      "mac": "00:50:56:aa:bb:cc"}},
    )
    assert result.ok
    by_name = {c["name"]: c for c in host.clones}
    assert (by_name["a"]["base"], by_name["a"]["cpus"], by_name["a"]["mem_mb"],
            by_name["a"]["network"]) == ("small", 2, 4096, "Shared")
    assert (by_name["b"]["base"], by_name["b"]["cpus"], by_name["b"]["mem_mb"],
            by_name["b"]["network"], by_name["b"]["mac"]) == ("big", 8, 16384, "Lab",
                                                              "00:50:56:aa:bb:cc")
    assert by_name["a"]["mac"] != "00:50:56:aa:bb:cc" and by_name["a"]["power_on"] is True
    planned = {s.name: (s.base, s.cpus, s.mem_mb) for s in host.plans[0]}
    assert planned == {"a": ("small", 2, 4096), "b": ("big", 8, 16384)}


def test_without_per_vm_the_batch_is_as_before(host):
    recipes.deploy_batch(Conn, [spec("a", "192.168.1.1")], base="b", datastore="ds", cpus=2,
                         mem_mb=4096)
    assert host.clones[0]["base"] == "b" and host.clones[0]["cpus"] == 2


def test_two_vms_with_the_same_fixed_mac_are_a_preflight_problem(host):
    with pytest.raises(recipes.BatchPreflightError, match="MAC 00:50:56:aa:bb:cc is given to 2"):
        recipes.deploy_batch(
            Conn, [spec("a", "192.168.1.1"), spec("b", "192.168.1.2")], base="b", datastore="ds",
            cpus=2, mem_mb=4096,
            per_vm={n: {"mac": "00:50:56:AA:BB:CC"} for n in "ab"})
    assert host.clones == []


# --------------------------------------------------------------------------- #
# deploy-stack                                                                #
# --------------------------------------------------------------------------- #
@pytest.fixture
def lab(tmp_path, monkeypatch):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "files").mkdir()
    (tmp_path / "keys").mkdir()
    (tmp_path / "scripts/db.sh").write_text("#!/bin/sh\n")
    (tmp_path / "files/schema.sql").write_text("select 1;\n")
    (tmp_path / "keys/id.pub").write_text(KEY + "\n")
    (tmp_path / "lab.toml").write_text(
        STACK.replace('"~/x.sh"', '"scripts/db.sh"').replace('"scripts/db.sh", "scripts/db.sh"', '"scripts/db.sh"'))
    cfg = tmp_path / "cfg.toml"
    cfg.write_text(CONFIG)
    monkeypatch.setenv("VMSETUP_CONFIG", str(cfg))
    monkeypatch.delenv("VMSETUP_PROFILE", raising=False)
    monkeypatch.setenv("VMSETUP_PASSWORD", "pw")
    monkeypatch.chdir(tmp_path)  # vmkit's logging writes ./logs
    return tmp_path


def run_cli(argv, monkeypatch):
    monkeypatch.setattr("sys.argv", ["deploy-stack", *argv])
    deploy_stack.main()


def test_dry_run_lists_every_vm_with_its_command_and_scripts(lab, monkeypatch, capsys):
    run_cli(["lab.toml", "--dry-run"], monkeypatch)
    out = capsys.readouterr().out
    assert "5 VMs from 3 tables" in out and "2 at a time" in out and "then wait" in out
    for name in ("web01", "db01", "k8s-61", "k8s-62", "k8s-63"):
        assert f"-n {name} " in out
    assert "--ip 192.168.1.62 --prefix 24" in out
    assert "-c 2 -r 8192" in out and "-c 2 -r 2048" in out  # per-VM ram
    assert "# --- 90-run.sh ---" in out and "install 'curl' 'nginx'" in out
    assert "--ssh-key=" in out and "deploy-vm web01 " in out


def test_only_deploys_a_subset(lab, monkeypatch, capsys):
    run_cli(["lab.toml", "--dry-run", "--only", "k8s-62"], monkeypatch)
    out = capsys.readouterr().out
    assert "1 VMs from 1 tables" in out and "-n k8s-62 " in out and "web01" not in out


@pytest.mark.parametrize("extra, message", [
    (["--only", "nope"], "no VM named nope"),
    (["-j", "0"], "--jobs must be at least 1"),
    (["--timeout", "0"], "at least 1 minute"),
])
def test_cli_usage_errors(lab, monkeypatch, capsys, extra, message):
    with pytest.raises(SystemExit) as info:
        run_cli(["lab.toml", "--dry-run", *extra], monkeypatch)
    assert info.value.code == 2 and message in capsys.readouterr().err


def bad_vm(lab, monkeypatch, capsys, body, message, extra=()):
    (lab / "bad.toml").write_text('profile = "ubuntu"\n' + body)
    with pytest.raises(SystemExit) as info:
        run_cli(["bad.toml", "--dry-run", *extra], monkeypatch)
    err = capsys.readouterr().err
    assert info.value.code == 2 and message in err
    return err


def test_a_bad_value_names_the_file_and_vm_table(lab, monkeypatch, capsys):
    err = bad_vm(lab, monkeypatch, capsys,
                 '[vm.web01]\nip = "300.1.1.1"\n', "web01")
    assert "bad.toml [vm.web01]:" in err


def test_deploy_vm_validation_applies_to_stack_vms(lab, monkeypatch, capsys):
    bad_vm(lab, monkeypatch, capsys, '[vm.a]\nip = "192.168.1.5"\nssh-key = "keys/id.pub"\n',
           "--ssh-key needs --add-user or --ssh-user")
    bad_vm(lab, monkeypatch, capsys, '[vm.a]\nip = "192.168.1.5"\ninstall = "Bad Pkg"\n',
           "Invalid package")
    bad_vm(lab, monkeypatch, capsys, '[vm.a]\nip = "192.168.1.5"\ngateway = "999.1.1.1"\n', "gateway")
    bad_vm(lab, monkeypatch, capsys, '[vm."w-{n}"]\nrange = "1-2"\nip = "192.168.1.5"\n',
           "same address")
    bad_vm(lab, monkeypatch, capsys, '[vm.a]\nip = "192.168.1.5"\nscript = "missing.sh"\n',
           "file not found")


def test_linux_only_features_on_a_windows_vm_name_the_vm(lab, monkeypatch, capsys):
    err = bad_vm(lab, monkeypatch, capsys,
                 '[vm.dc01]\nplatform = "windows"\nip = "192.168.1.9"\ninstall = "x"\n',
                 "--install is Linux-only")
    assert "[vm.dc01]" in err
    err = bad_vm(lab, monkeypatch, capsys,
                 '[vm.dc01]\nplatform = "windows"\nip = "192.168.1.9"\nscript = "scripts/db.sh"\n'
                 , "--wait is Linux-only", ["--wait"])
    assert "[vm.dc01]" in err


def test_windows_vm_with_a_script_is_fine_without_wait(lab, monkeypatch, capsys):
    (lab / "ok.toml").write_text(
        'profile = "ubuntu"\n[vm.dc01]\nplatform = "windows"\nip = "192.168.1.9"\nscript = "scripts/db.sh"\n')
    run_cli(["ok.toml", "--dry-run"], monkeypatch)
    assert "10-hostname.ps1" in capsys.readouterr().out


def test_cli_profile_beats_the_files_profile(lab, monkeypatch, capsys):
    (lab / "cfg.toml").write_text(CONFIG + '[profile.other]\nplatform = "linux"\nbase = "other-base"\n'
                                  'prefix = 24\ngateway = "192.168.1.1"\ndns1 = "192.168.1.10"\n')
    run_cli(["lab.toml", "--dry-run", "--only", "web01", "--profile", "other"], monkeypatch)
    assert "-b other-base" in capsys.readouterr().out
    run_cli(["lab.toml", "--dry-run", "--only", "web01"], monkeypatch)
    assert "-b ub-base" in capsys.readouterr().out


def test_stack_runs_as_one_batch_with_per_vm_settings(lab, monkeypatch, capsys, host):
    monkeypatch.setattr(vmkit, "open_connection", lambda *a, **k: Conn())
    waited = {}

    def fake_wait(conn, names, **kw):
        waited.update(names=list(names), timeout=kw["timeout"])
        return {n: recipes.FirstbootStatus("done", ip="10.0.0.1", elapsed=61) for n in names}

    monkeypatch.setattr(recipes, "wait_for_firstboot", fake_wait)
    with pytest.raises(SystemExit) as info:
        run_cli(["lab.toml"], monkeypatch)
    assert info.value.code == 0
    out = capsys.readouterr().out
    by_name = {c["name"]: c for c in host.clones}
    assert sorted(by_name) == ["db01", "k8s-61", "k8s-62", "k8s-63", "web01"]
    assert by_name["web01"]["mem_mb"] == 8192 and by_name["db01"]["mem_mb"] == 2048
    assert all(c["base"] == "ub-base" and c["power_on"] for c in host.clones)
    assert len(host.plans) == 1 and len(host.plans[0]) == 5  # one capacity plan for the stack
    assert waited == {"names": ["web01", "db01", "k8s-61", "k8s-62", "k8s-63"], "timeout": 40 * 60}
    assert "web01   ready in 1m01s  10.0.0.1  ssh alice@10.0.0.1" in out  # names aligned


def test_one_failed_vm_gives_exit_8_but_the_rest_are_waited_for(lab, monkeypatch, host):
    monkeypatch.setattr(vmkit, "open_connection", lambda *a, **k: Conn())
    real = vmkit.clone_workflow

    def flaky(conn, **kw):
        if kw["name"] == "db01":
            raise vmkit.TaskFailedError("copy failed", label="copy")
        return real(conn, **kw)

    monkeypatch.setattr(vmkit, "clone_workflow", flaky)
    waited = []
    monkeypatch.setattr(recipes, "wait_for_firstboot",
                        lambda conn, names, **kw: waited.extend(names) or {
                            n: recipes.FirstbootStatus("done", elapsed=1) for n in names})
    with pytest.raises(SystemExit) as info:
        run_cli(["lab.toml", "--no-wait"], monkeypatch)
    assert info.value.code == 8 and waited == []  # --no-wait beats the file's wait = true
    with pytest.raises(SystemExit) as info:
        run_cli(["lab.toml"], monkeypatch)
    assert info.value.code == 8 and "db01" not in waited and len(waited) == 4
