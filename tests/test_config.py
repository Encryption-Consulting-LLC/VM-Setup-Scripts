"""Config-file defaults and profiles (cli/_config.py)."""

import argparse

import pytest

from cli import clone_vm, deploy_vm, gen_network, update_vm
from cli._config import (
    CLONE_KEYS,
    CONNECTION_KEYS,
    NETWORK_KEYS,
    ConfigError,
    apply_config,
    load_settings,
)

CONFIG = """
[defaults]
server = "esxi.example.com"
user = "root"
datastore = "datastore2"
cpus = 4

[profile.ubuntu]
platform = "linux"
base = "ub-24.04-base"
gateway = "192.168.1.1"
dns1 = "192.168.1.10"
dns-suffix = "corp.example.com"
prefix = 24
datastore = "fast-ssd"

[profile.lab]
platform = "linux"
dhcp = true
"""


@pytest.fixture
def config(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text(CONFIG)
    monkeypatch.setenv("VMSETUP_CONFIG", str(path))
    monkeypatch.delenv("VMSETUP_PROFILE", raising=False)
    return path


def parse(module, keys, argv):
    parser = module.build_parser()
    applied = apply_config(parser, keys, argv)
    return parser.parse_args(argv), applied


def test_defaults_satisfy_required_connection_args(config):
    args, _ = parse(clone_vm, CLONE_KEYS, ["-n", "web01"])
    assert (args.server, args.user, args.datastore, args.cpus) == (
        "esxi.example.com", "root", "datastore2", 4,
    )


def test_profile_overrides_defaults_and_flags_override_profile(config):
    args, _ = parse(clone_vm, CLONE_KEYS, ["-n", "web01", "--profile", "ubuntu", "-u", "admin"])
    assert args.datastore == "fast-ssd"  # profile beats [defaults]
    assert args.base == "ub-24.04-base"
    assert args.user == "admin"  # flag beats config


def test_profile_from_environment(config, monkeypatch):
    monkeypatch.setenv("VMSETUP_PROFILE", "ubuntu")
    args, _ = parse(clone_vm, CLONE_KEYS, ["-n", "web01"])
    assert args.base == "ub-24.04-base"


def test_hyphenated_keys_map_to_options(config):
    args, _ = parse(gen_network, NETWORK_KEYS, ["--profile", "ubuntu"])
    assert args.dns_suffix == "corp.example.com"
    assert args.prefix == 24


def test_update_vm_only_takes_connection_keys(config):
    # cpus in [defaults] must not resize a VM that update-vm touches.
    args, _ = parse(update_vm, CONNECTION_KEYS, ["-n", "web01"])
    assert args.cpus is None
    assert args.server == "esxi.example.com"


def test_boolean_from_profile_can_be_overridden(config):
    args, _ = parse(gen_network, NETWORK_KEYS, ["--profile", "lab"])
    assert args.dhcp is True
    args, _ = parse(gen_network, NETWORK_KEYS, ["--profile", "lab", "--no-dhcp"])
    assert args.dhcp is False


def test_required_still_enforced_without_config(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("VMSETUP_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)
    parser = clone_vm.build_parser()
    apply_config(parser, CLONE_KEYS, ["-n", "web01"])
    with pytest.raises(SystemExit):
        parser.parse_args(["-n", "web01"])


def test_project_file_overrides_user_file(tmp_path, monkeypatch):
    user_dir = tmp_path / "xdg" / "vm-setup"
    user_dir.mkdir(parents=True)
    (user_dir / "config.toml").write_text('[defaults]\nserver = "user-host"\nuser = "root"\n')
    project = tmp_path / "project"
    project.mkdir()
    (project / "vm-setup.toml").write_text('[defaults]\nserver = "project-host"\n')
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("VMSETUP_CONFIG", raising=False)
    monkeypatch.chdir(project)
    settings = load_settings()
    assert settings["server"][0] == "project-host"
    assert settings["user"][0] == "root"


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ('[defaults]\npassword = "x"\n', "not allowed"),
        ('[defaults]\nservr = "x"\n', "unknown key 'servr'"),
        ('[esxi]\nserver = "x"\n', "unknown table"),
        ("[defaults\n", "Invalid TOML"),
    ],
)
def test_bad_files_are_rejected(tmp_path, body, message):
    path = tmp_path / "c.toml"
    path.write_text(body)
    with pytest.raises(ConfigError, match=message):
        load_settings(paths=[path])


def test_unknown_profile_lists_available(config):
    with pytest.raises(ConfigError, match="Available: lab, ubuntu"):
        load_settings("nope", paths=[config])


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("[defaults]\ncpus = 3\n", "power of 2"),
        ('[defaults]\nplatform = "bsd"\n', "invalid choice"),
        ('[defaults]\ndhcp = "yes"\n', "expected true or false"),
        ('[defaults]\ngateway = "300.1.1.1"\n', "gateway"),
    ],
)
def test_invalid_values_fail_like_flags(tmp_path, monkeypatch, capsys, body, message):
    path = tmp_path / "c.toml"
    path.write_text(body)
    monkeypatch.setenv("VMSETUP_CONFIG", str(path))
    parser = deploy_vm.build_parser()
    with pytest.raises(SystemExit):
        apply_config(parser, CLONE_KEYS | NETWORK_KEYS, ["web01"])
    assert message in capsys.readouterr().err


def test_apply_config_reports_applied_values(config):
    _, applied = parse(clone_vm, CLONE_KEYS, ["-n", "web01", "--profile", "ubuntu"])
    assert applied["base"] == "ub-24.04-base"
    assert "platform" not in applied  # clone-vm has no --platform


def test_parser_without_config_args_is_untouched(config):
    parser = argparse.ArgumentParser()
    parser.add_argument("--server")
    apply_config(parser, CONNECTION_KEYS, [])
    assert parser.parse_args([]).server == "esxi.example.com"


# --------------------------------------------------------------------------- #
# Repeatable options: ssh-key takes a string or a list                        #
# --------------------------------------------------------------------------- #
KEY_A = "ssh-ed25519 AAAA a@x"
KEY_B = "ssh-rsa BBBB b@x"


def deploy_args(tmp_path, monkeypatch, body, argv):
    path = tmp_path / "keys.toml"
    path.write_text(body)
    monkeypatch.setenv("VMSETUP_CONFIG", str(path))
    monkeypatch.delenv("VMSETUP_PROFILE", raising=False)
    parser = deploy_vm.build_parser()
    return deploy_vm.parse_args(parser, argv)


def test_ssh_key_list_from_config_and_flags_append(tmp_path, monkeypatch):
    body = f'[defaults]\nserver = "s"\nuser = "u"\nplatform = "linux"\nssh-key = ["{KEY_A}", "{KEY_B}"]\nssh-user = "ubuntu"\n'
    args = deploy_args(tmp_path, monkeypatch, body, ["web01", "--dhcp", "--ssh-key", "/k.pub"])
    assert args.ssh_key == [KEY_A, KEY_B, "/k.pub"]
    assert args.ssh_user == "ubuntu"


def test_ssh_key_single_string_is_a_one_item_list(tmp_path, monkeypatch):
    body = f'[defaults]\nserver = "s"\nuser = "u"\nplatform = "linux"\nssh-key = "{KEY_A}"\n'
    assert deploy_args(tmp_path, monkeypatch, body, ["web01", "--dhcp"]).ssh_key == [KEY_A]


def test_defaults_do_not_leak_between_parses(tmp_path, monkeypatch):
    body = f'[defaults]\nserver = "s"\nuser = "u"\nplatform = "linux"\nssh-key = "{KEY_A}"\n'
    first = deploy_args(tmp_path, monkeypatch, body, ["web01", "--dhcp", "--ssh-key", "x"])
    second = deploy_args(tmp_path, monkeypatch, body, ["web01", "--dhcp"])
    assert first.ssh_key == [KEY_A, "x"] and second.ssh_key == [KEY_A]


def test_ssh_key_list_must_hold_strings(tmp_path, monkeypatch, capsys):
    with pytest.raises(SystemExit):
        deploy_args(tmp_path, monkeypatch, "[defaults]\nssh-key = [[1]]\n", ["web01"])
    assert "expected a single string" in capsys.readouterr().err


def test_a_list_is_still_refused_for_a_scalar_option(tmp_path, monkeypatch, capsys):
    with pytest.raises(SystemExit):
        deploy_args(tmp_path, monkeypatch, '[defaults]\nbase = ["a", "b"]\n', ["web01"])
    assert "expected a single string" in capsys.readouterr().err


@pytest.mark.parametrize("key", ["install", "run", "add-user"])
def test_per_vm_content_is_not_a_config_key(tmp_path, key):
    path = tmp_path / "c.toml"
    path.write_text(f'[defaults]\n{key} = "x"\n')
    with pytest.raises(ConfigError, match=f"unknown key '{key}'"):
        load_settings(paths=[path])


def test_windows_ignores_the_shared_ssh_key(tmp_path, monkeypatch):
    body = (f'[defaults]\nserver = "s"\nuser = "u"\nssh-key = "{KEY_A}"\nssh-user = "ubuntu"\n'
            '[profile.win]\nplatform = "windows"\n')
    args = deploy_args(tmp_path, monkeypatch, body, ["dc01", "--dhcp", "--profile", "win"])
    deploy_vm._check_platform(args, deploy_vm.build_parser())  # no error
    assert args.ssh_key == [] and args.ssh_user is None


# --------------------------------------------------------------------------- #
# [defaults] profile                                                          #
# --------------------------------------------------------------------------- #
DEFAULT_PROFILE = CONFIG.replace('cpus = 4\n', 'cpus = 4\nprofile = "ubuntu"\n', 1)


@pytest.fixture
def default_profile_config(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text(DEFAULT_PROFILE)
    monkeypatch.setenv("VMSETUP_CONFIG", str(path))
    monkeypatch.delenv("VMSETUP_PROFILE", raising=False)
    return path


def test_default_profile_applies_when_none_is_asked_for(default_profile_config):
    args, applied = parse(clone_vm, CLONE_KEYS, ["-n", "web01"])
    assert args.base == "ub-24.04-base" and args.datastore == "fast-ssd"
    assert "profile" not in applied  # not an option key


def test_profile_flag_beats_environment_beats_default(default_profile_config, monkeypatch):
    monkeypatch.setenv("VMSETUP_PROFILE", "lab")
    args, _ = parse(gen_network, NETWORK_KEYS, [])
    assert args.dhcp is True  # $VMSETUP_PROFILE beat [defaults] profile
    args, _ = parse(gen_network, NETWORK_KEYS, ["--profile", "ubuntu"])
    assert args.dhcp is False and args.gateway == "192.168.1.1"  # --profile beat both


def test_default_profile_is_not_returned_as_a_setting(default_profile_config):
    assert "profile" not in load_settings(paths=[default_profile_config])


def test_unknown_default_profile_fails_like_an_unknown_profile(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text('[defaults]\nprofile = "nope"\n[profile.a]\nbase = "b"\n')
    with pytest.raises(ConfigError, match=r"Profile 'nope' not found.*Available: a"):
        load_settings(paths=[path])


def test_profile_key_inside_a_profile_is_an_error(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text('[profile.a]\nprofile = "b"\n')
    with pytest.raises(ConfigError, match="cannot be set inside a profile"):
        load_settings("a", paths=[path])


def test_default_profile_must_be_a_name(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text("[defaults]\nprofile = 3\n")
    with pytest.raises(ConfigError, match="must be a profile name"):
        load_settings(paths=[path])


def test_later_file_can_change_the_default_profile(tmp_path):
    user, project = tmp_path / "user.toml", tmp_path / "project.toml"
    user.write_text('[defaults]\nprofile = "a"\n[profile.a]\nbase = "A"\n[profile.b]\nbase = "B"\n')
    project.write_text('[defaults]\nprofile = "b"\n')
    assert load_settings(paths=[user, project])["base"][0] == "B"
