from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

# Whole-operation budget for the lifecycle fixtures. It covers repeated file
# identity captures (sha256 + lstat), fsync and receipt writes, so a loaded
# runner must not exhaust it before the assertions under test are reached.
# The deadline semantics themselves are covered separately below with a
# deliberately tiny budget.
LIFECYCLE_TIMEOUT_SECS = 30


def _schema_validate(payload: dict) -> None:
    from dcc_mcp_core.deployment import load_install_sop_schema
    from jsonschema import Draft202012Validator

    Draft202012Validator(load_install_sop_schema()).validate(payload)


def _fake_openscad(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    import dcc_mcp_openscad.doctor as lifecycle

    executable = tmp_path / ("openscad.com" if os.name == "nt" else "openscad")
    executable.write_bytes(b"official-openscad-fixture-v1")

    def fake_run(command, *, timeout, cwd=None, env=None):
        del cwd, env
        assert 0 < timeout <= LIFECYCLE_TIMEOUT_SECS
        if "--version" in command:
            return {
                "success": True,
                "returncode": 0,
                "stdout": "OpenSCAD version 2026.09.29\n",
                "stderr": "",
                "truncated": False,
            }
        if "--help" in command:
            return {
                "success": True,
                "returncode": 0,
                "stdout": "--hardwarnings --render -p -P\n",
                "stderr": "",
                "truncated": False,
            }
        raise AssertionError("unexpected OpenSCAD probe")

    monkeypatch.setattr(lifecycle, "_run_bounded_command", fake_run)
    return executable


def _run_json(arguments: list[str], capsys) -> tuple[int, dict]:
    from dcc_mcp_openscad import server

    exit_code = server.main(arguments)
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    _schema_validate(payload)
    return exit_code, payload


def test_uses_only_the_official_core_install_contract() -> None:
    from dcc_mcp_core.deployment import load_install_sop_schema

    import dcc_mcp_openscad.doctor as lifecycle

    assert lifecycle.MINIMUM_CORE_VERSION == "0.22.2"
    assert lifecycle.load_install_sop_schema() == load_install_sop_schema()
    assert lifecycle.SCHEMA_VERSION == 1
    assert lifecycle.LIFECYCLE_COMMANDS == frozenset(
        {"doctor", "install", "status", "verify", "uninstall", "upgrade"}
    )
    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    project = pyproject.read_text(encoding="utf-8")
    assert '"dcc-mcp-core>=0.22.2,<1.0.0"' in project
    assert "\"importlib-metadata>=4.13,<7; python_version<'3.8'\"" in project


def test_core_identity_binds_the_resolved_managed_python_entrypoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dcc_mcp_openscad.doctor as lifecycle

    real_python = Path(sys.executable).resolve(strict=True)
    managed_entrypoint = tmp_path / ("python.exe" if os.name == "nt" else "python")
    managed_entrypoint.symlink_to(real_python)
    monkeypatch.setattr(lifecycle.sys, "executable", str(managed_entrypoint))

    identity = lifecycle._capture_core_identity()

    assert identity["python"]["path"] == str(real_python)


def test_every_lifecycle_verb_emits_the_official_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    executable = _fake_openscad(tmp_path, monkeypatch)
    receipt = tmp_path / "receipts" / "openscad.json"

    for command in ("doctor", "install", "status", "verify", "uninstall", "upgrade"):
        arguments = [
            command,
            "--json",
            "--dry-run",
            "--executable",
            str(executable),
            "--receipt-path",
            str(receipt),
            "--timeout-secs",
            str(LIFECYCLE_TIMEOUT_SECS),
        ]
        exit_code, payload = _run_json(arguments, capsys)
        assert exit_code in {0, 10, 40}
        assert payload["schema_version"] == 1
        assert payload["dcc_type"] == "openscad"
        assert payload["command"] == command
        assert payload["receipt_path"] in {None, "configured"}


def test_install_uses_one_caller_entry_deadline_across_both_identity_captures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    import dcc_mcp_openscad.doctor as lifecycle

    executable = tmp_path / ("openscad.com" if os.name == "nt" else "openscad")
    executable.write_bytes(b"deadline-fixture")
    observed: list[float] = []

    def fake_run(command, *, timeout, cwd=None, env=None):
        del cwd, env
        observed.append(timeout)
        time.sleep(0.03)
        output = (
            "OpenSCAD version 2026.09.29\n"
            if "--version" in command
            else "--hardwarnings --render -p -P\n"
        )
        return {
            "success": True,
            "returncode": 0,
            "stdout": output,
            "stderr": "",
            "truncated": False,
        }

    monkeypatch.setattr(lifecycle, "_run_bounded_command", fake_run)
    exit_code, payload = _run_json(
        [
            "install",
            "--yes",
            "--json",
            "--executable",
            str(executable),
            "--receipt-path",
            str(tmp_path / "receipt.json"),
            "--timeout-secs",
            "1",
        ],
        capsys,
    )

    assert exit_code == 0
    assert payload["verify"]["directly_usable"] is True
    assert len(observed) == 4
    assert all(later < earlier for earlier, later in zip(observed, observed[1:])), observed


def test_install_verify_uninstall_are_receipted_owned_and_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    executable = _fake_openscad(tmp_path, monkeypatch)
    receipt = tmp_path / "receipts" / "openscad.json"
    common = [
        "--json",
        "--executable",
        str(executable),
        "--receipt-path",
        str(receipt),
        "--timeout-secs",
        str(LIFECYCLE_TIMEOUT_SECS),
    ]

    exit_code, plan = _run_json(["install", "--dry-run", *common], capsys)
    assert exit_code == 0, (
        plan["verify"]["failure_stage"],
        plan["verify"]["failure_reason"],
    )
    assert plan["status"] == "planned"
    assert not receipt.exists()

    exit_code, installed = _run_json(["install", "--yes", *common], capsys)
    assert exit_code == 0, (
        installed["verify"]["failure_stage"],
        installed["verify"]["failure_reason"],
    )
    assert installed["status"] == "ok"
    local_receipt = json.loads(receipt.read_text(encoding="utf-8"))
    assert local_receipt["receipt_version"] == 1
    assert local_receipt["dcc_type"] == "openscad"
    assert local_receipt["openscad"]["sha256"]
    assert local_receipt["python"]["sha256"]
    # Compared as a version tuple, not as a string, so a future 0.100.0 does
    # not satisfy the 0.22.2 floor by lexicographic accident.
    from dcc_mcp_openscad.doctor import MINIMUM_CORE_VERSION, _version_tuple

    assert _version_tuple(local_receipt["core"]["version"]) >= _version_tuple(MINIMUM_CORE_VERSION)

    exit_code, verified = _run_json(["verify", *common], capsys)
    assert exit_code == 0, (
        verified["verify"]["failure_stage"],
        verified["verify"]["failure_reason"],
    )
    assert verified["verify"]["directly_usable"] is True

    exit_code, removed = _run_json(["uninstall", "--yes", *common], capsys)
    assert exit_code == 0, (
        removed["verify"]["failure_stage"],
        removed["verify"]["failure_reason"],
    )
    assert removed["status"] == "ok"
    assert not receipt.exists()
    exit_code, repeated = _run_json(["uninstall", "--yes", *common], capsys)
    assert exit_code == 0, (
        repeated["verify"]["failure_stage"],
        repeated["verify"]["failure_reason"],
    )
    assert repeated["steps"][0]["status"] == "skipped"


def test_upgrade_and_uninstall_accept_a_receipt_from_an_older_core(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """Raising the live Core floor must not strand owned historical receipts."""
    executable = _fake_openscad(tmp_path, monkeypatch)
    receipt = tmp_path / "receipts" / "openscad.json"
    common = [
        "--json",
        "--executable",
        str(executable),
        "--receipt-path",
        str(receipt),
        "--timeout-secs",
        str(LIFECYCLE_TIMEOUT_SECS),
    ]
    assert _run_json(["install", "--yes", *common], capsys)[0] == 0

    payload = json.loads(receipt.read_text(encoding="utf-8"))
    payload["core"]["version"] = "0.20.41"
    receipt.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    # status and verify still read the historical receipt.
    exit_code, status = _run_json(["status", *common], capsys)
    assert exit_code == 0
    assert status["status"] == "ok"

    # uninstall of a historical receipt still works without an upgrade first.
    # (Re-install the same historical receipt so the upgrade case below is
    # independent and both commands are covered against the exact fixture.)
    exit_code, removed = _run_json(["uninstall", "--yes", *common], capsys)
    assert exit_code == 0, (
        removed["verify"]["failure_stage"],
        removed["verify"]["failure_reason"],
    )
    assert removed["status"] == "ok"
    assert not receipt.exists()
    receipt.parent.mkdir(parents=True, exist_ok=True)
    receipt.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    # upgrade replaces it with a receipt recorded at the current Core version,
    # and the live floor is still enforced when capturing Core identity.
    import dcc_mcp_openscad.doctor as lifecycle

    exit_code, upgraded = _run_json(["upgrade", "--yes", *common], capsys)
    assert exit_code == 0, (
        upgraded["verify"]["failure_stage"],
        upgraded["verify"]["failure_reason"],
    )
    assert upgraded["status"] == "ok"
    from dcc_mcp_openscad.doctor import MINIMUM_CORE_VERSION, _version_tuple

    upgraded_receipt = json.loads(receipt.read_text(encoding="utf-8"))
    assert _version_tuple(upgraded_receipt["core"]["version"]) >= _version_tuple(
        MINIMUM_CORE_VERSION
    )
    assert (
        lifecycle._read_receipt(receipt)["core"]["version"] == upgraded_receipt["core"]["version"]
    )

    # uninstall still removes the (now current) owned receipt.
    exit_code, removed = _run_json(["uninstall", "--yes", *common], capsys)
    assert exit_code == 0
    assert removed["status"] == "ok"
    assert not receipt.exists()


def test_install_cannot_replace_a_changed_owned_receipt_without_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    executable = _fake_openscad(tmp_path, monkeypatch)
    receipt = tmp_path / "receipt.json"
    common = [
        "--json",
        "--executable",
        str(executable),
        "--receipt-path",
        str(receipt),
        "--timeout-secs",
        str(LIFECYCLE_TIMEOUT_SECS),
    ]
    exit_code, installed = _run_json(["install", "--yes", *common], capsys)
    assert exit_code == 0, (
        installed["verify"]["failure_stage"],
        installed["verify"]["failure_reason"],
    )
    previous = receipt.read_bytes()
    executable.write_bytes(b"official-openscad-fixture-v2")

    exit_code, refused = _run_json(["install", "--yes", *common], capsys)

    assert exit_code == 30
    assert refused["verify"]["failure_stage"] == "receipt"
    assert refused["verify"]["failure_reason"] == "upgrade_required"
    assert receipt.read_bytes() == previous


def test_runtime_identity_swap_and_symlink_fail_before_receipt_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    import dcc_mcp_openscad.doctor as lifecycle

    executable = _fake_openscad(tmp_path, monkeypatch)
    receipt = tmp_path / "receipt.json"
    original_capture = lifecycle._capture_file_identity
    calls = 0

    def swap_after_probe(path: Path):
        nonlocal calls
        identity = original_capture(path)
        if Path(path).absolute() == executable.absolute():
            calls += 1
        # Selection performs one lexical identity check; mutate only when the
        # version probe performs its fresh post-I/O recapture.
        if Path(path).absolute() == executable.absolute() and calls == 3:
            executable.write_bytes(b"foreign-runtime-after-probe")
            identity = original_capture(path)
        return identity

    monkeypatch.setattr(lifecycle, "_capture_file_identity", swap_after_probe)
    exit_code, payload = _run_json(
        [
            "install",
            "--yes",
            "--json",
            "--executable",
            str(executable),
            "--receipt-path",
            str(receipt),
            "--timeout-secs",
            str(LIFECYCLE_TIMEOUT_SECS),
        ],
        capsys,
    )
    assert exit_code == 40
    assert payload["verify"]["failure_reason"] == "runtime_identity_changed"
    assert not receipt.exists()

    target = tmp_path / "real-openscad"
    target.write_bytes(b"official-openscad-fixture-v2")
    alias = tmp_path / "alias-openscad"
    alias.symlink_to(target)
    with pytest.raises(lifecycle.LifecycleFailure, match="reparse"):
        lifecycle._capture_file_identity(alias)


def test_receipt_commit_failure_rolls_back_the_prior_owned_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    import dcc_mcp_openscad.doctor as lifecycle

    executable = _fake_openscad(tmp_path, monkeypatch)
    receipt = tmp_path / "receipt.json"
    common = [
        "--json",
        "--executable",
        str(executable),
        "--receipt-path",
        str(receipt),
        "--timeout-secs",
        str(LIFECYCLE_TIMEOUT_SECS),
    ]
    assert _run_json(["install", "--yes", *common], capsys)[0] == 0
    previous = receipt.read_bytes()
    executable.write_bytes(b"official-openscad-fixture-v2")
    original_replace = lifecycle._replace_path

    def fail_staged_commit(source: Path, destination: Path) -> None:
        if destination == receipt.resolve() and ".stage-" in source.name:
            raise OSError("private path C:/secret/token.txt")
        original_replace(source, destination)

    monkeypatch.setattr(lifecycle, "_replace_path", fail_staged_commit)
    exit_code, payload = _run_json(["upgrade", "--yes", *common], capsys)

    assert exit_code == 30
    assert payload["verify"]["failure_reason"] == "receipt_commit_failed"
    assert receipt.read_bytes() == previous
    serialized = json.dumps(payload)
    assert "secret" not in serialized
    assert "token.txt" not in serialized


def test_post_commit_validation_failure_restores_the_prior_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    import dcc_mcp_openscad.doctor as lifecycle

    executable = _fake_openscad(tmp_path, monkeypatch)
    receipt = tmp_path / "receipt.json"
    common = [
        "--json",
        "--executable",
        str(executable),
        "--receipt-path",
        str(receipt),
        "--timeout-secs",
        str(LIFECYCLE_TIMEOUT_SECS),
    ]
    assert _run_json(["install", "--yes", *common], capsys)[0] == 0
    previous = receipt.read_bytes()
    executable.write_bytes(b"official-openscad-fixture-v3")
    new_sha = lifecycle._capture_file_identity(executable)["sha256"]
    original_read = lifecycle._read_receipt

    def corrupt_only_the_new_commit(path: Path):
        value = original_read(path)
        if value is not None and value["openscad"]["sha256"] == new_sha:
            value = dict(value)
            value["adapter_version"] = "9.9.9"
        return value

    monkeypatch.setattr(lifecycle, "_read_receipt", corrupt_only_the_new_commit)
    exit_code, payload = _run_json(["upgrade", "--yes", *common], capsys)

    assert exit_code == 30
    assert payload["verify"]["failure_reason"] == "receipt_commit_invalid"
    assert receipt.read_bytes() == previous


def test_malformed_foreign_receipts_and_reparse_parents_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    import dcc_mcp_openscad.doctor as lifecycle

    executable = _fake_openscad(tmp_path, monkeypatch)
    receipt = tmp_path / "receipt.json"
    common = [
        "--json",
        "--executable",
        str(executable),
        "--receipt-path",
        str(receipt),
        "--timeout-secs",
        str(LIFECYCLE_TIMEOUT_SECS),
    ]
    assert _run_json(["install", "--yes", *common], capsys)[0] == 0
    payload = json.loads(receipt.read_text(encoding="utf-8"))
    payload["openscad"]["product"] = "ForeignCAD"
    payload["openscad"]["raw_secret"] = "token-value"
    receipt.write_text(json.dumps(payload), encoding="utf-8")

    exit_code, failed = _run_json(["status", *common], capsys)
    assert exit_code == 10
    assert failed["verify"]["failure_reason"] == "receipt_openscad_invalid"
    assert "ForeignCAD" not in json.dumps(failed)
    assert "token-value" not in json.dumps(failed)

    real_parent = tmp_path / "real-parent"
    real_parent.mkdir()
    linked_parent = tmp_path / "linked-parent"
    linked_parent.symlink_to(real_parent, target_is_directory=True)
    linked_executable = linked_parent / "openscad"
    (real_parent / "openscad").write_bytes(b"runtime")
    with pytest.raises(lifecycle.LifecycleFailure, match="reparse"):
        lifecycle._capture_file_identity(linked_executable)
    with pytest.raises(lifecycle.LifecycleFailure, match="reparse"):
        lifecycle._assert_safe_receipt_parent(linked_parent / "receipt.json")

    dangling_receipt = tmp_path / "dangling-receipt.json"
    dangling_receipt.symlink_to(tmp_path / "missing-receipt.json")
    with pytest.raises(lifecycle.LifecycleFailure, match="reparse"):
        lifecycle._read_receipt(dangling_receipt)


def test_receipt_identity_change_during_read_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    executable = _fake_openscad(tmp_path, monkeypatch)
    receipt = tmp_path / "receipt.json"
    common = [
        "--json",
        "--executable",
        str(executable),
        "--receipt-path",
        str(receipt),
        "--timeout-secs",
        str(LIFECYCLE_TIMEOUT_SECS),
    ]
    assert _run_json(["install", "--yes", *common], capsys)[0] == 0
    original_read_text = Path.read_text
    changed = False

    def replace_after_read(path: Path, *args, **kwargs):
        nonlocal changed
        value = original_read_text(path, *args, **kwargs)
        if path == receipt and not changed:
            changed = True
            receipt.write_bytes(receipt.read_bytes() + b" ")
        return value

    monkeypatch.setattr(Path, "read_text", replace_after_read)
    exit_code, failed = _run_json(["status", *common], capsys)

    assert exit_code == 40
    assert failed["verify"]["failure_stage"] == "receipt"
    assert failed["verify"]["failure_reason"] == "receipt_identity_changed"


def test_receipt_mutations_use_one_nonblocking_owner_lock(tmp_path: Path) -> None:
    import dcc_mcp_openscad.doctor as lifecycle

    receipt = tmp_path / "receipt.json"
    with lifecycle._mutation_lock(receipt):
        with pytest.raises(lifecycle.LifecycleFailure) as raised:
            with lifecycle._mutation_lock(receipt):
                raise AssertionError("a second mutation must never enter")
        assert raised.value.exit_code == 20
        assert raised.value.stage == "lock"
        assert raised.value.reason == "lifecycle_lock_busy"

    with lifecycle._mutation_lock(receipt):
        pass


def test_malformed_core_schema_and_version_cli_are_stable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    import dcc_mcp_openscad.doctor as lifecycle
    from dcc_mcp_openscad import server
    from dcc_mcp_openscad.__version__ import __version__

    executable = _fake_openscad(tmp_path, monkeypatch)
    monkeypatch.setattr(lifecycle, "load_install_sop_schema", lambda: {"type": "object"})
    exit_code = server.main(["doctor", "--json", "--executable", str(executable)])
    failed = json.loads(capsys.readouterr().out)
    assert exit_code == 10
    assert failed["verify"] == {
        "directly_usable": False,
        "failure_stage": "schema",
        "failure_reason": "core_schema_invalid",
    }

    assert server.main(["--version"]) == 0
    assert capsys.readouterr().out.strip() == __version__


def test_invalid_arguments_and_host_failures_are_stable_redacted_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    import dcc_mcp_openscad.doctor as lifecycle

    exit_code, malformed = _run_json(["verify", "--json", "--timeout-secs", "not-a-number"], capsys)
    assert exit_code == 10
    assert malformed["verify"]["failure_stage"] == "arguments"
    assert "usage:" not in json.dumps(malformed).lower()

    executable = tmp_path / "openscad"
    executable.write_bytes(b"fixture")

    def fail_probe(*_args, **_kwargs):
        raise RuntimeError("C:/private/operator/token=super-secret")

    monkeypatch.setattr(lifecycle, "_run_bounded_command", fail_probe)
    exit_code, failed = _run_json(
        ["doctor", "--json", "--executable", str(executable), "--timeout-secs", "1"], capsys
    )
    assert exit_code == 40
    serialized = json.dumps(failed)
    assert "private" not in serialized
    assert "super-secret" not in serialized
    assert "RuntimeError" not in serialized


def test_nonfinite_timeout_is_rejected_before_runtime_io(
    monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    import dcc_mcp_openscad.doctor as lifecycle

    def unexpected_probe(*_args, **_kwargs):
        raise AssertionError("runtime I/O must not run")

    monkeypatch.setattr(lifecycle, "_run_bounded_command", unexpected_probe)
    exit_code, failed = _run_json(["doctor", "--json", "--timeout-secs", "nan"], capsys)

    assert exit_code == 10
    assert failed["verify"]["failure_stage"] == "arguments"
    assert failed["verify"]["failure_reason"] == "timeout_invalid"


@pytest.mark.parametrize("timeout", [float("nan"), float("inf"), float("-inf")])
def test_bounded_probe_rejects_nonfinite_deadlines_before_temp_or_launch(
    timeout: float, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dcc_mcp_openscad._process as process_module

    monkeypatch.setattr(
        process_module.tempfile,
        "mkdtemp",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("temp setup must not run")),
    )

    with pytest.raises(ValueError, match="timeout must be finite"):
        process_module.run_bounded_command([sys.executable, "-c", "pass"], timeout=timeout)


def _pid_alive(pid: int) -> bool:
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        proc_stat = Path("/proc") / str(pid) / "stat"
        try:
            if proc_stat.read_text(encoding="utf-8").split()[2] == "Z":
                return False
        except (OSError, IndexError):
            pass
        return True
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.OpenProcess(0x00100000, False, pid)
    if not handle:
        return False
    try:
        return kernel32.WaitForSingleObject(handle, 0) == 0x00000102
    finally:
        kernel32.CloseHandle(handle)


def test_probe_timeout_owns_the_full_process_tree_and_leaves_no_orphan(tmp_path: Path) -> None:
    from dcc_mcp_openscad._process import run_bounded_command

    identities = tmp_path / "owned-tree.txt"
    ready = tmp_path / "descendant-ready.txt"
    identities_text = identities.as_posix()
    ready_text = ready.as_posix()
    descendant = (
        "import os,pathlib,time; "
        f"pathlib.Path({ready_text!r}).write_text(str(os.getpid()), encoding='utf-8'); "
        "time.sleep(60)"
    )
    root = (
        "import os,pathlib,subprocess,sys,time; "
        f"child=subprocess.Popen([sys.executable,'-c',{descendant!r}]); "
        f"pathlib.Path({identities_text!r}).write_text("
        "str(os.getpid())+' '+str(child.pid), encoding='utf-8'); "
        f"deadline=time.monotonic()+3; "
        f'exec("while not pathlib.Path({ready_text!r}).is_file() '
        'and time.monotonic()<deadline: time.sleep(0.01)"); '
        "time.sleep(60)"
    )

    outcome = run_bounded_command([sys.executable, "-c", root], timeout=5.0)

    assert outcome == {
        "success": False,
        "reason": "probe_timeout",
        "returncode": None,
        "stdout": "",
        "stderr": "",
        "truncated": False,
    }
    assert ready.is_file()
    root_pid, child_pid = (int(value) for value in identities.read_text().split())
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and (_pid_alive(root_pid) or _pid_alive(child_pid)):
        time.sleep(0.02)
    assert not _pid_alive(root_pid)
    assert not _pid_alive(child_pid)


def test_probe_root_first_exit_reaps_descendant_with_inherited_output_handles(
    tmp_path: Path,
) -> None:
    from dcc_mcp_openscad._process import run_bounded_command

    identities = tmp_path / "root-first-identities.txt"
    ready = tmp_path / "root-first-ready.txt"
    descendant = (
        "import os,pathlib,time; "
        f"pathlib.Path({ready.as_posix()!r}).write_text(str(os.getpid()), encoding='utf-8'); "
        "time.sleep(60)"
    )
    root = (
        "import os,pathlib,subprocess,sys,time; "
        f"child=subprocess.Popen([sys.executable,'-c',{descendant!r}]); "
        f"pathlib.Path({identities.as_posix()!r}).write_text("
        "str(os.getpid())+' '+str(child.pid), encoding='utf-8'); "
        f"deadline=time.monotonic()+3; "
        f'exec("while not pathlib.Path({ready.as_posix()!r}).is_file() '
        'and time.monotonic()<deadline: time.sleep(0.01)"); '
        "print('root completed', flush=True)"
    )

    outcome = run_bounded_command([sys.executable, "-c", root], timeout=3.0)

    assert outcome["success"] is True
    assert outcome["returncode"] == 0
    assert outcome["stdout"].splitlines() == ["root completed"]
    assert outcome["stderr"] == ""
    assert ready.is_file()
    root_pid, descendant_pid = (
        int(value) for value in identities.read_text(encoding="utf-8").split()
    )
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and any(
        _pid_alive(pid) for pid in (root_pid, descendant_pid)
    ):
        time.sleep(0.02)
    assert not _pid_alive(root_pid)
    assert not _pid_alive(descendant_pid)


@pytest.mark.skipif(os.name != "posix", reason="POSIX terminal-record cleanup")
def test_probe_status_write_failure_reaps_a_ready_descendant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dcc_mcp_openscad._process as process_module

    identities = tmp_path / "status-failure-identities.txt"
    ready = tmp_path / "status-failure-ready.txt"
    descendant = (
        "import os,pathlib,time; "
        f"pathlib.Path({ready.as_posix()!r}).write_text(str(os.getpid()), encoding='utf-8'); "
        "time.sleep(60)"
    )
    root = (
        "import os,pathlib,subprocess,sys,time; "
        f"child=subprocess.Popen([sys.executable,'-c',{descendant!r}]); "
        f"pathlib.Path({identities.as_posix()!r}).write_text("
        "str(os.getpid())+' '+str(child.pid), encoding='utf-8'); "
        "deadline=time.monotonic()+3; "
        f'exec("while not pathlib.Path({ready.as_posix()!r}).is_file() '
        'and time.monotonic()<deadline: time.sleep(0.01)")'
    )
    original_start = process_module._start_owned_process

    def fail_terminal_status(command, *, env, cwd, deadline):
        Path(command[4]).with_suffix(".tmp").mkdir()
        return original_start(command, env=env, cwd=cwd, deadline=deadline)

    monkeypatch.setattr(process_module, "_start_owned_process", fail_terminal_status)
    owned_pids: tuple[int, int] | None = None
    try:
        outcome = process_module.run_bounded_command([sys.executable, "-c", root], timeout=3.0)

        assert ready.is_file()
        owned_pids = tuple(int(value) for value in identities.read_text(encoding="utf-8").split())
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and any(_pid_alive(pid) for pid in owned_pids):
            time.sleep(0.02)
        assert outcome["success"] is False
        assert outcome["reason"] == "probe_timeout"
        assert not any(_pid_alive(pid) for pid in owned_pids)
    finally:
        if owned_pids is not None:
            for pid in owned_pids:
                if _pid_alive(pid):
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except OSError:
                        pass


def test_probe_cancellation_cleans_tree_and_private_directory_before_reraising(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dcc_mcp_openscad._process as process_module

    identities = tmp_path / "cancelled-tree.txt"
    ready = tmp_path / "cancelled-ready.txt"
    private_root = tmp_path / "private-probe-root"
    descendant = (
        "import os,pathlib,time; "
        f"pathlib.Path({ready.as_posix()!r}).write_text(str(os.getpid()), encoding='utf-8'); "
        "time.sleep(60)"
    )
    root = (
        "import os,pathlib,subprocess,sys,time; "
        f"child=subprocess.Popen([sys.executable,'-c',{descendant!r}]); "
        f"pathlib.Path({identities.as_posix()!r}).write_text("
        "str(os.getpid())+' '+str(child.pid), encoding='utf-8'); "
        "time.sleep(60)"
    )
    cancellation = KeyboardInterrupt("private cancellation detail")

    def controlled_root(prefix: str) -> str:
        assert prefix == "dcc-mcp-openscad-probe-"
        private_root.mkdir()
        return str(private_root)

    def cancel_after_ready() -> None:
        if ready.is_file():
            raise cancellation

    monkeypatch.setattr(process_module.tempfile, "mkdtemp", controlled_root)
    monkeypatch.setattr(process_module, "check_dcc_cancelled", cancel_after_ready)

    with pytest.raises(KeyboardInterrupt) as raised:
        process_module.run_bounded_command([sys.executable, "-c", root], timeout=5.0)

    assert raised.value is cancellation
    assert not private_root.exists()
    root_pid, child_pid = (int(value) for value in identities.read_text().split())
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and (_pid_alive(root_pid) or _pid_alive(child_pid)):
        time.sleep(0.02)
    assert not _pid_alive(root_pid)
    assert not _pid_alive(child_pid)


def test_probe_supervisor_ignores_hostile_python_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dcc_mcp_openscad._process as process_module

    marker = tmp_path / "sitecustomize-ran.txt"
    (tmp_path / "sitecustomize.py").write_text(
        "from pathlib import Path\nPath(%r).write_text('ran', encoding='utf-8')\n" % str(marker),
        encoding="utf-8",
    )
    captured: list[str] = []
    original_start = process_module._start_owned_process

    def capture_start(command, *, env, cwd, deadline):
        captured.extend(command)
        return original_start(command, env=env, cwd=cwd, deadline=deadline)

    monkeypatch.setattr(process_module, "_start_owned_process", capture_start)
    outcome = process_module.run_bounded_command(
        [sys.executable, "-I", "-S", "-c", "print('ok')"],
        timeout=3.0,
        env={**os.environ, "PYTHONPATH": str(tmp_path)},
    )

    assert outcome["success"] is True
    assert captured[:3] == [sys.executable, "-I", "-S"]
    assert not marker.exists()


def test_probe_supervisor_expired_deadline_has_zero_launch_or_output_side_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dcc_mcp_openscad._probe_supervisor as supervisor

    status = tmp_path / "status.json"
    stdout = tmp_path / "stdout.bin"
    stderr = tmp_path / "stderr.bin"
    marker = tmp_path / "child-launched.txt"
    launched = False

    def unexpected_launch(*_args, **_kwargs):
        nonlocal launched
        launched = True
        marker.write_text("launched", encoding="utf-8")
        raise AssertionError("an expired supervisor must not launch a child")

    monkeypatch.setattr(supervisor.subprocess, "Popen", unexpected_launch)
    expired = time.monotonic() - 1.0

    exit_code = supervisor.main(
        [
            str(status),
            str(stdout),
            str(stderr),
            repr(expired),
            repr(expired),
            str(os.getppid()),
            "--",
            sys.executable,
            "-c",
            "raise SystemExit(99)",
        ]
    )

    assert exit_code == 72
    assert launched is False
    assert not marker.exists()
    assert not status.exists()
    assert not stdout.exists()
    assert not stderr.exists()


def test_probe_supervisor_refuses_an_adopted_controller_before_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dcc_mcp_openscad._probe_supervisor as supervisor

    status = tmp_path / "status.json"
    stdout = tmp_path / "stdout.bin"
    stderr = tmp_path / "stderr.bin"
    marker = tmp_path / "child-launched.txt"

    def unexpected_launch(*_args, **_kwargs):
        marker.write_text("launched", encoding="utf-8")
        raise AssertionError("an adopted supervisor must not launch a child")

    monkeypatch.setattr(supervisor.subprocess, "Popen", unexpected_launch)
    expected_controller_pid = 42_424
    monkeypatch.setattr(supervisor, "_IS_POSIX", True)
    monkeypatch.setattr(supervisor.os, "getppid", lambda: expected_controller_pid + 1)
    deadline = time.monotonic() + 1.0

    exit_code = supervisor.main(
        [
            str(status),
            str(stdout),
            str(stderr),
            repr(deadline),
            repr(deadline),
            str(expected_controller_pid),
            "--",
            sys.executable,
            "-c",
            "raise SystemExit(99)",
        ]
    )

    assert exit_code == 70
    assert not marker.exists()
    assert not status.exists()
    assert not stdout.exists()
    assert not stderr.exists()


def test_probe_supervisor_rechecks_controller_identity_at_the_launch_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dcc_mcp_openscad._probe_supervisor as supervisor

    marker = tmp_path / "child-launched.txt"
    expected_controller_pid = 42_424
    parent_checks = 0

    def controller_parent() -> int:
        nonlocal parent_checks
        parent_checks += 1
        return expected_controller_pid if parent_checks == 1 else expected_controller_pid + 1

    def unexpected_launch(*_args, **_kwargs):
        marker.write_text("launched", encoding="utf-8")
        raise AssertionError("a supervisor with a dead controller must not launch")

    monkeypatch.setattr(supervisor, "_IS_POSIX", True)
    monkeypatch.setattr(supervisor.os, "getppid", controller_parent)
    monkeypatch.setattr(supervisor.subprocess, "Popen", unexpected_launch)
    monkeypatch.setattr(supervisor, "_fail_closed", lambda *_args: 70)
    deadline = time.monotonic() + 1.0

    exit_code = supervisor.main(
        [
            str(tmp_path / "status.json"),
            str(tmp_path / "stdout.bin"),
            str(tmp_path / "stderr.bin"),
            repr(deadline),
            repr(deadline),
            str(expected_controller_pid),
            "--",
            sys.executable,
            "-c",
            "raise SystemExit(99)",
        ]
    )

    assert exit_code == 70
    assert parent_checks >= 2
    assert not marker.exists()


def test_probe_delayed_launch_cannot_receive_a_second_timeout_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dcc_mcp_openscad._process as process_module

    original_start = process_module._start_owned_process
    wait_budgets: list[float] = []

    def delayed_start(command, *, env, cwd, deadline):
        process, owner = original_start(command, env=env, cwd=cwd, deadline=deadline)
        original_wait_empty = owner.wait_empty

        def recording_wait_empty(wait_timeout):
            wait_budgets.append(wait_timeout)
            return original_wait_empty(wait_timeout)

        owner.wait_empty = recording_wait_empty
        time.sleep(0.2)
        return process, owner

    monkeypatch.setattr(process_module, "_start_owned_process", delayed_start)

    outcome = process_module.run_bounded_command(
        [sys.executable, "-I", "-S", "-c", "print('completed after launch delay')"],
        timeout=0.05,
    )

    assert outcome == {
        "success": False,
        "reason": "probe_cleanup_failed",
        "returncode": None,
        "stdout": "",
        "stderr": "",
        "truncated": False,
    }
    assert wait_budgets
    assert 0 <= wait_budgets[0] <= 0.05


def test_probe_delayed_output_read_cannot_return_success_after_deadline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dcc_mcp_openscad._process as process_module

    output = tmp_path / "stdout.bin"
    output.write_bytes(b"owned-output")
    original_read = process_module.os.read

    def delayed_read(fd: int, size: int) -> bytes:
        value = original_read(fd, size)
        time.sleep(0.08)
        return value

    monkeypatch.setattr(process_module.os, "read", delayed_read)

    outcome = process_module._read_bounded_output(
        output,
        time.monotonic() + 0.03,
    )

    assert outcome == (b"", True, False)


def test_probe_oversized_output_is_never_read_without_a_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dcc_mcp_openscad._process as process_module

    original_read = process_module.os.read
    original_open_bound_output = process_module._open_bound_output
    read_sizes = []
    output_fds = set()

    def track_output_fd(path: Path, expected, deadline: float):
        fd, snapshot = original_open_bound_output(path, expected, deadline)
        if path.name in {"stdout.bin", "stderr.bin"}:
            output_fds.add(fd)
        return fd, snapshot

    def reject_unbounded_read(fd: int, size: int) -> bytes:
        if fd in output_fds:
            read_sizes.append(size)
            assert 0 <= size <= process_module._MAX_OUTPUT_BYTES + 1
        return original_read(fd, size)

    monkeypatch.setattr(process_module, "_open_bound_output", track_output_fd)
    monkeypatch.setattr(process_module.os, "read", reject_unbounded_read)
    output_bytes = process_module._MAX_OUTPUT_BYTES + 8_192

    outcome = process_module.run_bounded_command(
        [
            sys.executable,
            "-I",
            "-S",
            "-c",
            "import sys; sys.stdout.buffer.write(b'x' * %d); sys.stdout.flush()" % output_bytes,
        ],
        timeout=5.0,
    )

    assert outcome["success"] is False
    assert outcome["reason"] == "probe_output_limit"
    assert outcome["truncated"] is True
    assert outcome["stdout"] == ""
    assert read_sizes == [process_module._MAX_OUTPUT_BYTES + 1] * 2


def test_missing_probe_output_fails_closed_instead_of_becoming_empty_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dcc_mcp_openscad._process as process_module

    private_root = tmp_path / "missing-output-root"
    original_cleanup = process_module._cleanup_owned_process

    def controlled_root(prefix: str) -> str:
        assert prefix == "dcc-mcp-openscad-probe-"
        private_root.mkdir()
        return str(private_root)

    def cleanup_then_remove_stdout(process, owner, deadline):
        cleaned = original_cleanup(process, owner, deadline)
        (private_root / "stdout.bin").unlink()
        return cleaned

    monkeypatch.setattr(process_module.tempfile, "mkdtemp", controlled_root)
    monkeypatch.setattr(process_module, "_cleanup_owned_process", cleanup_then_remove_stdout)

    outcome = process_module.run_bounded_command(
        [sys.executable, "-I", "-S", "-c", "print('must not become empty success')"],
        timeout=3.0,
    )

    assert outcome == {
        "success": False,
        "reason": "probe_cleanup_failed",
        "returncode": None,
        "stdout": "",
        "stderr": "",
        "truncated": False,
    }
    assert not private_root.exists()


@pytest.mark.parametrize("kind", ["missing", "directory"])
def test_read_bounded_output_rejects_missing_and_non_regular_paths(
    tmp_path: Path, kind: str
) -> None:
    import dcc_mcp_openscad._process as process_module

    output = tmp_path / "stdout.bin"
    if kind == "directory":
        output.mkdir()

    value, valid, in_budget = process_module._read_bounded_output(output, time.monotonic() + 1.0)

    assert value == b""
    assert valid is False
    assert in_budget is True


def test_read_bounded_output_rejects_symlink_or_reparse_without_foreign_bytes(
    tmp_path: Path,
) -> None:
    import dcc_mcp_openscad._process as process_module

    foreign = tmp_path / "foreign-output.bin"
    foreign.write_bytes(b"foreign-private-output")
    output = tmp_path / "stdout.bin"
    output.symlink_to(foreign)

    value, valid, in_budget = process_module._read_bounded_output(output, time.monotonic() + 1.0)

    assert value == b""
    assert b"foreign-private-output" not in value
    assert valid is False
    assert in_budget is True


def test_read_bounded_output_rejects_same_bytes_path_swap_before_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dcc_mcp_openscad._process as process_module

    output = tmp_path / "stdout.bin"
    replacement = tmp_path / "replacement.bin"
    output.write_bytes(b"same-bytes")
    replacement.write_bytes(b"same-bytes")
    original_is_file = Path.is_file
    original_lstat = process_module.os.lstat
    swapped = False

    def swap_once() -> None:
        nonlocal swapped
        if not swapped:
            process_module.os.replace(str(replacement), str(output))
            swapped = True

    def is_file_then_swap(path: Path) -> bool:
        result = original_is_file(path)
        if path == output:
            swap_once()
        return result

    def lstat_then_swap(path):
        result = original_lstat(path)
        if Path(path) == output:
            swap_once()
        return result

    monkeypatch.setattr(Path, "is_file", is_file_then_swap)
    monkeypatch.setattr(process_module.os, "lstat", lstat_then_swap)

    value, valid, in_budget = process_module._read_bounded_output(output, time.monotonic() + 1.0)

    assert swapped is True
    assert value == b""
    assert valid is False
    assert in_budget is True


@pytest.mark.parametrize("mutation", ["grow", "shrink", "replace"])
def test_read_bounded_output_rejects_file_mutation_during_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutation: str
) -> None:
    import dcc_mcp_openscad._process as process_module

    output = tmp_path / "stdout.bin"
    replacement = tmp_path / "replacement.bin"
    output.write_bytes(b"owned-output")
    replacement.write_bytes(b"owned-output")
    original_open = Path.open
    original_os_read = process_module.os.read
    mutated = False

    def mutate_once() -> None:
        nonlocal mutated
        if mutated:
            return
        mutated = True
        if mutation == "grow":
            with original_open(output, "ab") as stream:
                stream.write(b"-foreign-growth")
        elif mutation == "shrink":
            with original_open(output, "wb") as stream:
                stream.write(b"x")
        else:
            process_module.os.replace(str(replacement), str(output))

    class MutatingReader:
        def __init__(self, stream) -> None:
            self._stream = stream

        def __enter__(self):
            self._stream.__enter__()
            return self

        def __exit__(self, *args):
            return self._stream.__exit__(*args)

        def read(self, size: int = -1):
            mutate_once()
            return self._stream.read(size)

    def open_with_mutation(path: Path, *args, **kwargs):
        stream = original_open(path, *args, **kwargs)
        mode = str(args[0] if args else kwargs.get("mode", "r"))
        if path == output and "r" in mode and "b" in mode:
            return MutatingReader(stream)
        return stream

    def os_read_with_mutation(fd: int, size: int) -> bytes:
        mutate_once()
        return original_os_read(fd, size)

    monkeypatch.setattr(Path, "open", open_with_mutation)
    monkeypatch.setattr(process_module.os, "read", os_read_with_mutation)

    value, valid, in_budget = process_module._read_bounded_output(output, time.monotonic() + 1.0)

    assert mutated is True
    assert value == b""
    assert valid is False
    assert in_budget is True


def test_read_bounded_output_delayed_pre_stat_consumes_the_same_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dcc_mcp_openscad._process as process_module

    output = tmp_path / "stdout.bin"
    output.write_bytes(b"owned-output")
    original_is_file = Path.is_file
    original_lstat = process_module.os.lstat

    def delayed_is_file(path: Path) -> bool:
        result = original_is_file(path)
        if path == output:
            time.sleep(0.08)
        return result

    def delayed_lstat(path):
        result = original_lstat(path)
        if Path(path) == output:
            time.sleep(0.08)
        return result

    monkeypatch.setattr(Path, "is_file", delayed_is_file)
    monkeypatch.setattr(process_module.os, "lstat", delayed_lstat)

    value, valid, in_budget = process_module._read_bounded_output(output, time.monotonic() + 0.03)

    assert value == b""
    assert valid is True
    assert in_budget is False


def test_read_bounded_output_delayed_post_stat_cannot_return_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dcc_mcp_openscad._process as process_module

    output = tmp_path / "stdout.bin"
    output.write_bytes(b"owned-output")
    original_fstat = process_module.os.fstat
    calls = 0

    def delayed_second_fstat(fd: int):
        nonlocal calls
        calls += 1
        result = original_fstat(fd)
        if calls == 2:
            time.sleep(0.08)
        return result

    monkeypatch.setattr(process_module.os, "fstat", delayed_second_fstat)

    value, valid, in_budget = process_module._read_bounded_output(output, time.monotonic() + 0.03)

    assert value == b""
    assert valid is True
    assert in_budget is False
    assert calls >= 2


def test_read_bounded_output_enforces_limit_plus_one_identity_bound(
    tmp_path: Path,
) -> None:
    import dcc_mcp_openscad._process as process_module

    at_limit = tmp_path / "at-limit.bin"
    limit_sentinel = tmp_path / "limit-sentinel.bin"
    over_sentinel = tmp_path / "over-sentinel.bin"
    at_limit.write_bytes(b"a" * process_module._MAX_OUTPUT_BYTES)
    limit_sentinel.write_bytes(b"b" * (process_module._MAX_OUTPUT_BYTES + 1))
    over_sentinel.write_bytes(b"c" * (process_module._MAX_OUTPUT_BYTES + 2))
    deadline = time.monotonic() + 2.0

    at_limit_result = process_module._read_bounded_output(at_limit, deadline)
    sentinel_result = process_module._read_bounded_output(limit_sentinel, deadline)
    over_result = process_module._read_bounded_output(over_sentinel, deadline)

    assert at_limit_result == (b"a" * process_module._MAX_OUTPUT_BYTES, True, True)
    assert sentinel_result == (
        b"b" * (process_module._MAX_OUTPUT_BYTES + 1),
        True,
        True,
    )
    assert over_result == (
        b"c" * (process_module._MAX_OUTPUT_BYTES + 1),
        True,
        True,
    )


@pytest.mark.skipif(os.name != "nt", reason="Windows launch cleanup deadline")
def test_windows_job_assignment_failure_terminates_and_reaps_suspended_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dcc_mcp_openscad._process as process_module

    class FakeProcess:
        pid = 42_424

        def __init__(self) -> None:
            self.kill_calls = 0
            self.wait_timeouts: list[float] = []

        def poll(self):
            return None

        def kill(self):
            self.kill_calls += 1

        def wait(self, *, timeout):
            self.wait_timeouts.append(timeout)
            return 1

    class FakeOwner:
        def assign(self, process) -> None:
            assert process is fake_process
            raise OSError("synthetic assignment failure")

        def terminate(self) -> None:
            return None

        def close(self) -> None:
            return None

    fake_process = FakeProcess()
    monkeypatch.setattr(process_module, "_WindowsProcessTreeOwner", FakeOwner)
    monkeypatch.setattr(
        process_module.subprocess,
        "Popen",
        lambda *_args, **_kwargs: fake_process,
    )
    monkeypatch.setattr(
        process_module,
        "_resume_windows_process",
        lambda _process: (_ for _ in ()).throw(AssertionError("process must remain suspended")),
    )
    started_at = time.monotonic()
    deadline = started_at + 0.1

    with pytest.raises(OSError, match="synthetic assignment failure"):
        process_module._start_owned_process(
            [sys.executable, "-I", "-S", "-c", "pass"],
            env=None,
            cwd=None,
            deadline=deadline,
        )

    assert fake_process.kill_calls == 1
    assert fake_process.wait_timeouts
    assert 0 <= fake_process.wait_timeouts[0] <= deadline - started_at


@pytest.mark.skipif(os.name != "nt", reason="Windows suspended-process cleanup")
def test_windows_job_assignment_failure_leaves_no_real_suspended_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dcc_mcp_openscad._process as process_module

    class RejectingOwner:
        def assign(self, _process) -> None:
            raise OSError("synthetic assignment failure")

        def terminate(self) -> None:
            return None

        def close(self) -> None:
            return None

    original_popen = process_module.subprocess.Popen
    captured_process = None

    def capture_process(*args, **kwargs):
        nonlocal captured_process
        captured_process = original_popen(*args, **kwargs)
        return captured_process

    monkeypatch.setattr(process_module, "_WindowsProcessTreeOwner", RejectingOwner)
    monkeypatch.setattr(process_module.subprocess, "Popen", capture_process)
    try:
        with pytest.raises(OSError, match="synthetic assignment failure"):
            process_module._start_owned_process(
                [sys.executable, "-I", "-S", "-c", "import time; time.sleep(60)"],
                env=None,
                cwd=None,
                deadline=time.monotonic() + 1.0,
            )

        assert captured_process is not None
        assert captured_process.poll() is not None
        assert not _pid_alive(captured_process.pid)
    finally:
        if captured_process is not None and captured_process.poll() is None:
            captured_process.kill()
            captured_process.wait(timeout=3)


@pytest.mark.skipif(os.name != "nt", reason="Windows launch cleanup deadline")
def test_windows_launch_failure_reap_uses_only_remaining_caller_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dcc_mcp_openscad._process as process_module

    wait_timeouts = []

    class FakeProcess:
        pid = 42_424

        def poll(self):
            return None

        def kill(self):
            return None

        def wait(self, *, timeout):
            wait_timeouts.append(timeout)
            return 1

    class FakeOwner:
        def assign(self, process) -> None:
            assert process.pid == FakeProcess.pid

        def terminate(self) -> None:
            return None

        def close(self) -> None:
            return None

    def delayed_resume(_process) -> None:
        time.sleep(0.05)
        raise OSError("synthetic resume failure")

    monkeypatch.setattr(process_module, "_WindowsProcessTreeOwner", FakeOwner)
    monkeypatch.setattr(process_module.subprocess, "Popen", lambda *_args, **_kwargs: FakeProcess())
    monkeypatch.setattr(process_module, "_resume_windows_process", delayed_resume)
    deadline = time.monotonic() + 0.01

    with pytest.raises(OSError, match="synthetic resume failure"):
        process_module._start_owned_process(
            [sys.executable, "-I", "-S", "-c", "pass"],
            env=None,
            cwd=None,
            deadline=deadline,
        )

    assert wait_timeouts
    assert 0 <= wait_timeouts[0] <= 0.01


def test_probe_expired_temp_setup_does_not_start_a_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dcc_mcp_openscad._process as process_module

    private_root = tmp_path / "expired-before-launch"
    start_called = False

    def delayed_root(prefix: str) -> str:
        assert prefix == "dcc-mcp-openscad-probe-"
        private_root.mkdir()
        time.sleep(0.1)
        return str(private_root)

    def unexpected_start(*_args, **_kwargs):
        nonlocal start_called
        start_called = True
        raise AssertionError("expired setup must not launch a process")

    monkeypatch.setattr(process_module.tempfile, "mkdtemp", delayed_root)
    monkeypatch.setattr(process_module, "_start_owned_process", unexpected_start)

    outcome = process_module.run_bounded_command(
        [sys.executable, "-I", "-S", "-c", "raise SystemExit(99)"],
        timeout=0.05,
    )

    assert start_called is False
    assert outcome["success"] is False
    assert outcome["reason"] == "probe_timeout"
    assert not private_root.exists()


def test_probe_process_accounting_error_is_stable_and_redacted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dcc_mcp_openscad._process as process_module

    original_start = process_module._start_owned_process

    def unobservable_owner(command, *, env, cwd, deadline):
        process, owner = original_start(command, env=env, cwd=cwd, deadline=deadline)

        def fail_accounting(_timeout):
            raise OSError("private/operator/process-accounting")

        owner.wait_empty = fail_accounting
        return process, owner

    monkeypatch.setattr(process_module, "_start_owned_process", unobservable_owner)

    outcome = process_module.run_bounded_command(
        [sys.executable, "-I", "-S", "-c", "print('ok')"],
        timeout=2.0,
    )

    assert outcome == {
        "success": False,
        "reason": "probe_cleanup_failed",
        "returncode": None,
        "stdout": "",
        "stderr": "",
        "truncated": False,
    }
    assert "private" not in json.dumps(outcome)


@pytest.mark.skipif(os.name != "posix", reason="POSIX controller ownership")
def test_probe_controller_sigkill_after_descendant_ready_leaves_no_owned_process(
    tmp_path: Path,
) -> None:
    identities = tmp_path / "controller-death-identities.txt"
    ready = tmp_path / "controller-death-ready.txt"
    completed = tmp_path / "controller-returned.txt"
    descendant = (
        "import os,pathlib,socket,time; "
        "listener=socket.socket(); listener.bind(('127.0.0.1',0)); listener.listen(1); "
        f"pathlib.Path({ready.as_posix()!r}).write_text("
        "str(os.getpid())+' '+str(listener.getsockname()[1]), encoding='utf-8'); "
        "time.sleep(60)"
    )
    root = (
        "import os,pathlib,subprocess,sys,time; "
        f"child=subprocess.Popen([sys.executable,'-c',{descendant!r}]); "
        f"pathlib.Path({identities.as_posix()!r}).write_text("
        "str(os.getppid())+' '+str(os.getpid())+' '+str(child.pid), encoding='utf-8'); "
        "time.sleep(60)"
    )
    controller_source = (
        "import pathlib,sys; "
        "from dcc_mcp_openscad._process import run_bounded_command; "
        f"run_bounded_command([sys.executable,'-c',{root!r}], timeout=30.0); "
        f"pathlib.Path({completed.as_posix()!r}).write_text('returned', encoding='utf-8')"
    )
    repo_src = Path(__file__).resolve().parents[1] / "src"
    controller_env = dict(os.environ)
    controller_env["PYTHONPATH"] = str(repo_src)
    controller = subprocess.Popen(
        [sys.executable, "-c", controller_source],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        env=controller_env,
    )
    supervisor_pid = None
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not (identities.is_file() and ready.is_file()):
            time.sleep(0.01)
        assert identities.is_file()
        assert ready.is_file()
        supervisor_pid, root_pid, descendant_pid = (
            int(value) for value in identities.read_text(encoding="utf-8").split()
        )
        ready_pid, listener_port = (
            int(value) for value in ready.read_text(encoding="utf-8").split()
        )
        assert ready_pid == descendant_pid
        assert os.getpgid(supervisor_pid) == supervisor_pid
        assert os.getsid(supervisor_pid) == supervisor_pid
        with socket.create_connection(("127.0.0.1", listener_port), timeout=1):
            pass

        os.kill(controller.pid, signal.SIGKILL)
        controller.wait(timeout=3)

        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and any(
            _pid_alive(pid) for pid in (supervisor_pid, root_pid, descendant_pid)
        ):
            time.sleep(0.02)
        assert not completed.exists()
        assert not _pid_alive(supervisor_pid)
        assert not _pid_alive(root_pid)
        assert not _pid_alive(descendant_pid)
        with pytest.raises(OSError):
            socket.create_connection(("127.0.0.1", listener_port), timeout=0.2)
    finally:
        if controller.poll() is None:
            controller.kill()
            controller.wait(timeout=3)
        if supervisor_pid is not None and _pid_alive(supervisor_pid):
            try:
                if (
                    os.getpgid(supervisor_pid) == supervisor_pid
                    and os.getsid(supervisor_pid) == supervisor_pid
                ):
                    os.killpg(supervisor_pid, signal.SIGKILL)
            except OSError:
                pass


@pytest.mark.skipif(os.name != "posix", reason="POSIX process-group accounting")
def test_posix_wait_empty_fails_closed_while_owned_group_has_a_live_member() -> None:
    import dcc_mcp_openscad._process as process_module

    process, owner = process_module._start_owned_process(
        [sys.executable, "-I", "-S", "-c", "import time; time.sleep(60)"],
        env=None,
        cwd=None,
        deadline=time.monotonic() + 3.0,
    )
    try:
        assert owner.wait_empty(0.05) is False
    finally:
        owner.terminate()
        process.wait(timeout=3)
        owner.close()


@pytest.mark.skipif(os.name != "posix", reason="POSIX process-group accounting")
def test_posix_wait_empty_treats_an_unreaped_zombie_as_non_live() -> None:
    import dcc_mcp_openscad._process as process_module

    process, owner = process_module._start_owned_process(
        [sys.executable, "-I", "-S", "-c", "pass"],
        env=None,
        cwd=None,
        deadline=time.monotonic() + 3.0,
    )
    try:
        time.sleep(0.1)
        assert owner.wait_empty(1.0) is True
    finally:
        process.wait(timeout=3)
        owner.close()


@pytest.mark.skipif(os.name != "posix", reason="POSIX process-group accounting")
def test_posix_wait_empty_fails_closed_when_process_accounting_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dcc_mcp_openscad._process as process_module

    process, owner = process_module._start_owned_process(
        [sys.executable, "-I", "-S", "-c", "import time; time.sleep(60)"],
        env=None,
        cwd=None,
        deadline=time.monotonic() + 3.0,
    )
    try:
        monkeypatch.setattr(
            process_module,
            "_posix_live_members",
            lambda *_args, **_kwargs: None,
        )
        assert owner.wait_empty(0.1) is False
    finally:
        owner.terminate()
        process.wait(timeout=3)
        owner.close()


@pytest.mark.skipif(os.name != "posix", reason="POSIX process-group identity")
def test_posix_terminate_never_signals_a_changed_session_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dcc_mcp_openscad._process as process_module

    process, owner = process_module._start_owned_process(
        [sys.executable, "-I", "-S", "-c", "import time; time.sleep(60)"],
        env=None,
        cwd=None,
        deadline=time.monotonic() + 3.0,
    )
    signalled: list[tuple[int, int]] = []
    try:
        with monkeypatch.context() as scoped:
            scoped.setattr(process_module.os, "getpgid", lambda _pid: process.pid + 1)
            scoped.setattr(
                process_module.os,
                "killpg",
                lambda pgid, sig: signalled.append((pgid, sig)),
            )
            with pytest.raises(ProcessLookupError):
                owner.terminate()
        assert signalled == []
    finally:
        owner.terminate()
        process.wait(timeout=3)
        owner.close()


def test_status_and_capabilities_share_one_caller_deadline(tmp_path: Path) -> None:
    from dcc_mcp_openscad.bridge import OpenscadCli

    executable = tmp_path / "openscad"
    executable.write_bytes(b"fixture")

    class RecordingCli(OpenscadCli):
        def __init__(self) -> None:
            self.executable = str(executable)
            self.allowed_roots = (tmp_path,)
            self.max_source_bytes = 1024
            self.max_timeout_secs = 1.0
            self.timeouts: list[float] = []

        def _run(self, args, timeout_secs, cwd=None):
            del cwd
            self.timeouts.append(timeout_secs)
            time.sleep(0.02)
            output = "OpenSCAD version 2026.09.29\n" if "--version" in args else "--render -p -P\n"
            return {
                "returncode": 0,
                "stdout": output,
                "stderr": "",
                "diagnostics": [],
                "stdout_truncated": False,
                "stderr_truncated": False,
            }

    cli = RecordingCli()
    capabilities = cli.capabilities(timeout_secs=0.2)

    assert capabilities["ready"] is True
    assert len(cli.timeouts) == 2
    assert 0 < cli.timeouts[1] < cli.timeouts[0] <= 0.2
