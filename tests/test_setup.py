"""First-boot setup scripts: users, packages, commands, SSH keys (recipes._setup)."""

import os
import stat
import subprocess

import pytest
from configgen import NetworkConfig, ValidationError

import recipes
from cli import deploy_vm

STATIC = NetworkConfig(
    mode="static", ip="192.168.1.50", prefix=24, gateway="192.168.1.1", dns1="192.168.1.10"
)
KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEPs2XdrZbNUbofSRpJKPPCVZLjl/6OUp9tc79xzPuih me@host"


def spec(setup, platform="linux"):
    return recipes.DeploySpec(name="web01", platform=platform, network=STATIC,
                              backend="netplan", setup=setup)


def scripts(setup):
    return dict(recipes.render_scripts(spec(setup)))


def bash_n(text):
    subprocess.run(["bash", "-n"], input=text, text=True, check=True)


# --------------------------------------------------------------------------- #
# Rendering and order                                                         #
# --------------------------------------------------------------------------- #
def test_no_setup_changes_nothing():
    names = [n for n, _ in recipes.render_scripts(spec(None))]
    assert names == ["10-hostname.sh", "20-network.sh"]
    assert recipes.build_setup() is None


def test_only_non_empty_scripts_are_rendered():
    setup = recipes.build_setup(packages=["nginx"])
    assert list(scripts(setup)) == ["10-hostname.sh", "20-network.sh", "50-packages.sh"]


def test_script_order_on_the_iso(tmp_path, monkeypatch):
    setup = recipes.build_setup(packages=["nginx"], run=["true"], users=[("alice", None)],
                                ssh_keys=[KEY])
    mine = tmp_path / "mine.sh"
    mine.write_text("#!/bin/sh\ntrue\n")
    s = recipes.DeploySpec(
        name="web01", platform="linux", network=STATIC, backend="netplan",
        accounts=(("root", "S3cret!x"),), scripts=(mine,), setup=setup,
    )
    captured = {}
    monkeypatch.setattr(recipes._deploy, "build_config_iso",
                        lambda path, scripts, files, volume_id: captured.update(scripts=scripts))
    recipes.build_deploy_iso(s, tmp_path / "x.iso")
    names = [e[0] if isinstance(e, tuple) else e.name for e in captured["scripts"]]
    assert names == ["10-hostname.sh", "20-network.sh", "30-password-root.sh", "40-users.sh",
                     "50-packages.sh", "mine.sh", "90-run.sh"]


def test_every_rendered_script_parses():
    setup = recipes.build_setup(
        packages=["nginx", "curl=7.81.0-1", "foo/noble-backports"],
        run=["cd /tmp && ls", "echo \"it's $(date)\"", "x=1\necho $x"],
        users=[("alice", None), ("bob", "p'w\"d$(x)")], ssh_keys=[KEY], ssh_user="ubuntu",
    )
    rendered = scripts(setup)
    assert {"40-users.sh", "50-packages.sh", "90-run.sh"} <= set(rendered)
    for text in rendered.values():
        bash_n(text)


# --------------------------------------------------------------------------- #
# 90-run: quoting, echo, shared shell                                         #
# --------------------------------------------------------------------------- #
def run_script(tmp_path, text):
    path = tmp_path / "90-run.sh"
    path.write_text(text)
    return subprocess.run(["bash", str(path)], cwd=tmp_path, capture_output=True, text=True)


def test_run_commands_share_one_shell_and_are_echoed(tmp_path):
    setup = recipes.build_setup(run=["cd sub", "export V=hi", "echo \"$V from $(basename $PWD)\""])
    (tmp_path / "sub").mkdir()
    out = run_script(tmp_path, scripts(setup)["90-run.sh"])
    assert out.returncode == 0
    assert "+ cd sub\n" in out.stdout and "hi from sub\n" in out.stdout


def test_hostile_run_text_is_echoed_literally_but_runs_as_written(tmp_path):
    nasty = "echo 'a'\"b\"; echo $(echo sub)"
    setup = recipes.build_setup(run=[nasty])
    out = run_script(tmp_path, scripts(setup)["90-run.sh"])
    assert out.stdout.splitlines()[0] == f"+ {nasty}"  # echoed, not expanded
    assert out.stdout.splitlines()[1:] == ["ab", "sub"]  # executed


def test_a_failing_command_stops_the_script(tmp_path):
    setup = recipes.build_setup(run=["false", "touch after"])
    out = run_script(tmp_path, scripts(setup)["90-run.sh"])
    assert out.returncode != 0 and not (tmp_path / "after").exists()


# --------------------------------------------------------------------------- #
# 50-packages                                                                 #
# --------------------------------------------------------------------------- #
def fake_bin(tmp_path, apt_body):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("apt-get", apt_body), ("sleep", "exit 0")):
        path = bin_dir / name
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}


def test_packages_retry_update_then_one_install(tmp_path):
    env = fake_bin(tmp_path, f'echo "$@" >> {tmp_path}/calls\n'
                             f'[ "$1" = update ] && [ "$(grep -c "^update" {tmp_path}/calls)" -lt 3 ] && exit 1\n'
                             "exit 0")
    path = tmp_path / "50.sh"
    path.write_text(scripts(recipes.build_setup(packages=["nginx", "curl=7.1"]))["50-packages.sh"])
    assert subprocess.run(["bash", str(path)], env=env).returncode == 0
    calls = (tmp_path / "calls").read_text().splitlines()
    assert calls.count("update") == 3
    assert calls[-1] == "-y -o DPkg::Lock::Timeout=600 install nginx curl=7.1"


def test_packages_script_fails_when_update_never_works(tmp_path):
    env = fake_bin(tmp_path, "exit 100")
    path = tmp_path / "50.sh"
    path.write_text(scripts(recipes.build_setup(packages=["nginx"]))["50-packages.sh"])
    assert subprocess.run(["bash", str(path)], env=env, capture_output=True).returncode == 1


@pytest.mark.parametrize("bad", ["Nginx", "a", "ng inx", "x;rm -rf /", "$(id)", "nginx=", "-y", "a/b/c"])
def test_bad_package_names_are_rejected(bad):
    with pytest.raises(ValidationError, match="Invalid package"):
        scripts(recipes.build_setup(packages=[bad]))


# --------------------------------------------------------------------------- #
# 40-users                                                                    #
# --------------------------------------------------------------------------- #
def test_password_user_gets_chpasswd_and_no_sudoers_file():
    text = scripts(recipes.build_setup(users=[("bob", "S3cret!x")]))["40-users.sh"]
    assert "chpasswd" in text and "bob:S3cret!x" in text
    assert "sudoers.d" not in text and "usermod -p" not in text


def test_key_only_user_is_locked_with_star_and_gets_checked_nopasswd_sudo():
    text = scripts(recipes.build_setup(users=[("alice", None)], ssh_keys=[KEY]))["40-users.sh"]
    assert "usermod -p '*'" in text and "chpasswd" not in text
    assert "alice ALL=(ALL) NOPASSWD:ALL" in text
    assert "visudo -cf" in text and "chmod 0440" in text and "90-vmsetup-alice" in text
    assert "grep -qxF" in text and "install -d -m 700" in text and "chmod 600" in text


def test_a_dotted_username_gets_a_sudoers_filename_sudo_will_read():
    text = scripts(recipes.build_setup(users=[("a.b", None)], ssh_keys=[KEY]))["40-users.sh"]
    assert "90-vmsetup-a_b" in text  # sudo ignores /etc/sudoers.d files with a dot


def test_ssh_user_gets_keys_and_must_exist():
    text = scripts(recipes.build_setup(ssh_keys=[KEY], ssh_user="ubuntu"))["40-users.sh"]
    assert "does not exist on this image" in text and "install_keys 'ubuntu'" in text
    assert "useradd" not in text


def test_ssh_user_without_keys_renders_nothing():
    assert recipes.build_setup(ssh_user="ubuntu") is None


# --------------------------------------------------------------------------- #
# Validation                                                                  #
# --------------------------------------------------------------------------- #
def test_keys_without_a_target_user_are_an_error():
    with pytest.raises(ValidationError, match="--ssh-key needs --add-user or --ssh-user"):
        scripts(recipes.build_setup(ssh_keys=[KEY]))


@pytest.mark.parametrize("bad", ["1bad", "has space", "x;y", ""])
def test_bad_usernames(bad):
    with pytest.raises(ValidationError):
        scripts(recipes.build_setup(users=[(bad, "S3cret!x")]))


def test_duplicate_users_are_rejected():
    with pytest.raises(ValidationError, match="Duplicate"):
        scripts(recipes.build_setup(users=[("a", "S3cret!x"), ("a", None)]))


def test_windows_rejects_setup_content():
    with pytest.raises(ValidationError, match="Linux-only"):
        recipes.render_scripts(spec(recipes.build_setup(run=["dir"]), platform="windows"))


def test_read_ssh_keys_from_file_and_literal(tmp_path):
    pub = tmp_path / "id.pub"
    pub.write_text(f"# comment\n{KEY}\n\n")
    other = "ecdsa-sha2-nistp256 AAAA other"
    assert recipes.read_ssh_keys([str(pub), other, KEY]) == (KEY, other)


@pytest.mark.parametrize("bad", [
    "-----BEGIN OPENSSH PRIVATE KEY-----", "ssh-dss AAAA", "command=\"x\" " + KEY,
    KEY + "\nssh-rsa AAAA", "justtext",
])
def test_bad_keys_are_rejected(bad):
    with pytest.raises(ValidationError):
        recipes.read_ssh_keys([bad])


def test_private_key_file_is_rejected(tmp_path):
    priv = tmp_path / "id"
    priv.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----\n")
    with pytest.raises(ValidationError, match="private key"):
        recipes.read_ssh_keys([str(priv)])


# --------------------------------------------------------------------------- #
# deploy-vm CLI                                                               #
# --------------------------------------------------------------------------- #
BASE = ["web01", "--platform", "linux", "--ip", "192.168.1.50/24", "--gateway", "192.168.1.1",
        "--dns1", "192.168.1.10", "-s", "esxi", "-u", "root", "--dry-run"]


@pytest.fixture
def no_config(tmp_path, monkeypatch):
    empty = tmp_path / "empty.toml"
    empty.write_text("")
    monkeypatch.setenv("VMSETUP_CONFIG", str(empty))
    monkeypatch.delenv("VMSETUP_PROFILE", raising=False)


def run_cli(argv, monkeypatch):
    monkeypatch.setattr("sys.argv", ["deploy-vm", *argv])
    deploy_vm.main()


def test_dry_run_prints_setup_scripts_and_names_them_in_pack_iso(no_config, monkeypatch, capsys):
    run_cli([*BASE, "--install", "nginx,curl", "--install", "htop", "--run", "echo hi",
             "--add-user", "alice", "--ssh-key", KEY, "--script", __file__], monkeypatch)
    out = capsys.readouterr().out
    assert ("pack-iso 10-hostname.sh 20-network.sh 40-users.sh 50-packages.sh "
            f"{__file__} 90-run.sh -o isos/web01-config.iso") in out
    for name in ("40-users.sh", "50-packages.sh", "90-run.sh"):
        assert f"# --- {name} ---" in out
    assert "install 'nginx' 'curl' 'htop'" in out


def test_dry_run_never_prints_a_password(no_config, monkeypatch, capsys):
    run_cli([*BASE, "--add-user", "bob:S3cret!x", "--reset-password", "root:Other1!x"],
            monkeypatch)
    out = capsys.readouterr().out
    assert "S3cret" not in out and "Other1" not in out and "bob:placeholder" in out


@pytest.mark.parametrize("argv, message", [
    (["--ssh-key", KEY], "--ssh-key needs --add-user or --ssh-user"),
    (["--install", "Bad Pkg"], "Invalid package"),
    (["--add-user", "1x:S3cret!x"], "Invalid username"),
    (["--add-user", "a:S3cret!x", "--add-user", "a:S3cret!x"], "more than once"),
    (["--ssh-user", "u", "--ssh-key", "ssh-dss AAAA"], "SSH public key"),
    (["--platform", "windows", "--install", "nginx"], "--install is Linux-only"),
    (["--platform", "windows", "--run", "dir"], "--run is Linux-only"),
    (["--platform", "windows", "--add-user", "a:S3cret!x"], "--add-user is Linux-only"),
    (["--platform", "windows", "--ssh-user", "u"], "--ssh-user is Linux-only"),
])
def test_deploy_vm_setup_usage_errors(no_config, monkeypatch, capsys, argv, message):
    with pytest.raises(SystemExit) as info:
        run_cli([*BASE, *argv], monkeypatch)
    assert info.value.code == 2
    assert message in capsys.readouterr().err


def test_script_still_works_on_windows(no_config, monkeypatch, capsys):
    run_cli([*BASE, "--platform", "windows", "--script", __file__], monkeypatch)
    assert "pack-iso 10-hostname.ps1 20-network.ps1" in capsys.readouterr().out
