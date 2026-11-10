"""wait_for_firstboot (recipes._wait) and the --wait CLI plumbing, with fake VMs."""

from types import SimpleNamespace

import pytest
import vmkit

import recipes
from cli import _common, deploy_vm
from recipes import _wait


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def props(status=None, step=None, detail=None, ip=None, tools=True):
    extra = [SimpleNamespace(key=f"guestinfo.firstboot.{k}", value=v)
             for k, v in (("status", status), ("step", step), ("detail", detail)) if v]
    extra.append(SimpleNamespace(key="guestinfo.other", value="ignored"))
    return SimpleNamespace(
        config=SimpleNamespace(extraConfig=extra),
        guest=SimpleNamespace(ipAddress=ip, net=[],
                              toolsRunningStatus="guestToolsRunning" if tools else "guestToolsNotRunning"),
    )


class FakeHost:
    """VMs whose properties follow a timeline of ``(from_second, props)``."""

    def __init__(self, clock, monkeypatch):
        self.clock, self.timelines = clock, {}
        monkeypatch.setattr(_wait, "get_vm_by_name", self.get)

    def get(self, content, name):
        frames = self.timelines.get(name)
        if frames is None:
            return None
        return [p for t, p in frames if t <= self.clock.now][-1]


@pytest.fixture
def host(monkeypatch):
    clock = Clock()
    fake = FakeHost(clock, monkeypatch)
    fake.wait = lambda names, **kw: recipes.wait_for_firstboot(
        SimpleNamespace(content=None), names, poll=kw.pop("poll", 10), clock=clock,
        sleep=clock.sleep, **{"timeout": 1800, **kw})
    return fake


def test_running_to_done_reports_the_ip_after_the_reboot(host):
    host.timelines["web01"] = [
        (0, props(tools=False)),
        (20, props("running", "10-hostname.sh")),
        (40, props("running", "50-packages.sh", ip="192.168.1.50")),
        (70, props("done", "90-run.sh", ip="192.168.1.50")),
        (80, props("done", "90-run.sh", tools=False)),      # rebooting
        (100, props("done", "90-run.sh", ip="192.168.1.50")),
    ]
    seen = []
    result = host.wait(["web01"], on_change=lambda n, s: seen.append((s.state, s.step)))
    status = result["web01"]
    assert status.state == "done" and status.ip == "192.168.1.50" and status.ready
    assert 100 <= status.elapsed <= 110
    assert seen == [("waiting", None), ("running", "10-hostname.sh"), ("running", "50-packages.sh"),
                    ("rebooting", "90-run.sh"), ("done", "90-run.sh")]


def test_done_is_not_ready_until_the_reboot_has_passed(host):
    # Tools never visibly drop, so the pre-reboot address must wait out the settle time.
    host.timelines["a"] = [(0, props("done", "90-run.sh", ip="10.0.0.5"))]
    status = host.wait(["a"])["a"]
    assert status.state == "done" and status.ip == "10.0.0.5"
    assert status.elapsed >= _wait.REBOOT_SETTLE_S


def test_done_without_an_ip_is_reported_after_the_grace(host):
    host.timelines["a"] = [(0, props("done", "90-run.sh", tools=False))]
    status = host.wait(["a"])["a"]
    assert status.state == "done" and status.ip is None
    assert _wait.POST_DONE_WAIT_S <= status.elapsed < _wait.POST_DONE_WAIT_S + 20


def test_ipv6_and_link_local_are_not_reported(host):
    vm = props("done", "90-run.sh", ip="fe80::1")
    vm.guest.net = [SimpleNamespace(ipAddress=["169.254.3.3", "fe80::2", "10.1.1.1"])]
    host.timelines["a"] = [(0, vm)]
    assert host.wait(["a"])["a"].ip == "10.1.1.1"


def test_failure_carries_step_and_detail(host):
    host.timelines["web01"] = [
        (0, props("running", "10-hostname.sh")),
        (30, props("failed", "50-packages.sh", "50-packages.sh exited with code 100\nE: no such pkg")),
    ]
    status = host.wait(["web01"])["web01"]
    assert status.state == "failed" and status.step == "50-packages.sh"
    assert "E: no such pkg" in status.detail and not status.ready


def test_no_status_means_the_base_predates_reporting(host):
    host.timelines["old"] = [(0, props(tools=False)), (20, props())]
    status = host.wait(["old"], timeout=3600)["old"]
    assert status.state == "no-status"
    assert "bake-base" in status.detail
    assert status.elapsed > 300 + 20


def test_no_status_clock_starts_when_tools_do(host):
    # Tools down for 400 s (slow boot) must not count against the grace.
    host.timelines["slow"] = [(0, props(tools=False)), (400, props("running", "10-a.sh"))]
    status = host.wait(["slow"], timeout=500)["slow"]
    assert status.state == "timeout" and status.step == "10-a.sh"


def test_timeout_names_the_step(host):
    host.timelines["a"] = [(0, props("running", "50-packages.sh"))]
    status = host.wait(["a"], timeout=100)["a"]
    assert status.state == "timeout" and "50-packages.sh" in status.detail
    assert 100 <= status.elapsed < 120


def test_cancel_ends_every_unfinished_vm(host):
    host.timelines["a"] = [(0, props("running", "10-a.sh"))]
    host.timelines["b"] = [(0, props("failed", "20-b.sh", "x"))]
    calls = []
    result = host.wait(["a", "b"], should_cancel=lambda: bool(calls.append(1)) or len(calls) > 2)
    assert result["a"].state == "cancelled" and result["b"].state == "failed"


def test_missing_vm_is_a_failure_not_an_exception(host):
    assert host.wait(["ghost"])["ghost"].state == "failed"


def test_repeated_read_errors_give_up(host, monkeypatch):
    def boom(content, name):
        raise RuntimeError("session expired")

    monkeypatch.setattr(_wait, "get_vm_by_name", boom)
    status = host.wait(["a"])["a"]
    assert status.state == "failed" and "session expired" in status.detail


def test_a_batch_is_polled_together_and_ends_independently(host):
    host.timelines["a"] = [(0, props("done", "90-run.sh", tools=False)), (50, props("done", "x", ip="10.0.0.1"))]
    host.timelines["b"] = [(0, props("failed", "10-h.sh", "bad"))]
    host.timelines["c"] = [(0, props("running", "10-h.sh"))]
    result = host.wait(["a", "b", "c"], timeout=200)
    assert {n: s.state for n, s in result.items()} == {"a": "done", "b": "failed", "c": "timeout"}


# --------------------------------------------------------------------------- #
# CLI plumbing                                                                #
# --------------------------------------------------------------------------- #
def status(state, **kw):
    return recipes.FirstbootStatus(state, **kw)


def test_ready_line_has_time_ip_and_ssh():
    target = _common.WaitTarget("web01", ip="192.168.1.50", ssh_user="alice")
    (line,) = _common.describe_wait(target, status("done", ip="192.168.1.60", elapsed=372), 5)
    assert line == "web01  ready in 6m12s  192.168.1.60  ssh alice@192.168.1.60"


def test_ready_line_falls_back_to_the_static_ip_and_omits_ssh_without_a_user():
    target = _common.WaitTarget("web01", ip="192.168.1.50")
    (line,) = _common.describe_wait(target, status("done", elapsed=45))
    assert line == "web01  ready in 45s  192.168.1.50"


def test_failed_lines_show_detail_and_log_hint():
    lines = _common.describe_wait(
        _common.WaitTarget("web01"),
        status("failed", step="50-packages.sh", detail="50-packages.sh exited with code 100\nE: nope"), 0)
    assert lines == ["web01  FAILED at 50-packages.sh",
                     "    50-packages.sh exited with code 100", "    E: nope",
                     "    full log: /var/log/firstboot.log on the VM"]


@pytest.mark.parametrize("states, batch, code", [
    (["done"], False, 0), (["done", "done"], True, 0),
    (["failed"], False, 9), (["no-status"], False, 10), (["timeout"], False, 7),
    (["done", "failed"], True, 8), (["timeout", "done"], True, 8),
    (["cancelled"], False, 130), (["cancelled", "failed"], True, 130),
])
def test_wait_exit_codes(states, batch, code):
    statuses = {f"vm{i}": status(s) for i, s in enumerate(states)}
    assert _common.wait_exit_code(statuses, batch=batch) == code


@pytest.mark.parametrize("seconds, text", [(5, "5s"), (60, "1m00s"), (372, "6m12s"), (3725, "1h02m05s")])
def test_format_duration(seconds, text):
    assert _common.format_duration(seconds) == text


BASE = ["web01", "--platform", "linux", "--ip", "192.168.1.50/24", "--gateway", "192.168.1.1",
        "--dns1", "192.168.1.10", "-s", "esxi", "-u", "root"]


@pytest.fixture
def no_config(tmp_path, monkeypatch):
    empty = tmp_path / "empty.toml"
    empty.write_text("")
    monkeypatch.setenv("VMSETUP_CONFIG", str(empty))
    monkeypatch.delenv("VMSETUP_PROFILE", raising=False)
    monkeypatch.setenv("VMSETUP_PASSWORD", "pw")


def run_cli(argv, monkeypatch):
    monkeypatch.setattr("sys.argv", ["deploy-vm", *argv])
    deploy_vm.main()


@pytest.mark.parametrize("argv, message", [
    (["--wait", "--no-power-on"], "--wait needs the VM powered on"),
    (["--wait", "--platform", "windows"], "--wait is Linux-only"),
    (["--wait", "--timeout", "0"], "at least 1 minute"),
])
def test_wait_usage_errors(no_config, monkeypatch, capsys, argv, message):
    with pytest.raises(SystemExit) as info:
        run_cli([*BASE, *argv], monkeypatch)
    assert info.value.code == 2 and message in capsys.readouterr().err


class FakeConn:
    content = None

    def close(self):
        pass


@pytest.fixture
def fake_deploy(no_config, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)  # vmkit's logging writes ./logs
    calls = SimpleNamespace(wait=None)
    monkeypatch.setattr(vmkit, "open_connection", lambda *a, **k: FakeConn())
    monkeypatch.setattr(
        recipes, "deploy",
        lambda conn, spec, **kw: recipes.DeployResult(
            clone=vmkit.CloneResult(name=spec.name, mac="00:50:56:00:00:01", guest_os="x",
                                    total_vms=1, powered_on=True),
            iso=None, iso_path=None))

    def fake_wait(conn, names, **kw):
        calls.wait = (list(names), kw["timeout"])
        return {n: calls.outcome(n) for n in names}

    calls.outcome = lambda n: status("done", ip="192.168.1.50", elapsed=61)
    monkeypatch.setattr(recipes, "wait_for_firstboot", fake_wait)
    return calls


def test_deploy_vm_wait_reports_ready_and_exits_zero(fake_deploy, monkeypatch, capsys):
    run_cli([*BASE, "--add-user", "alice", "--ssh-key",
             "ssh-ed25519 AAAA a@x", "--wait", "--timeout", "5"], monkeypatch)
    assert fake_deploy.wait == (["web01"], 300)
    assert "web01  ready in 1m01s  192.168.1.50  ssh alice@192.168.1.50" in capsys.readouterr().out


@pytest.mark.parametrize("state, code", [("failed", 9), ("no-status", 10), ("timeout", 7)])
def test_deploy_vm_wait_exit_codes(fake_deploy, monkeypatch, state, code):
    fake_deploy.outcome = lambda n: status(state, step="50-packages.sh", detail="x")
    with pytest.raises(SystemExit) as info:
        run_cli([*BASE, "--wait"], monkeypatch)
    assert info.value.code == code


def test_without_wait_nothing_is_polled(fake_deploy, monkeypatch):
    run_cli(BASE, monkeypatch)
    assert fake_deploy.wait is None
