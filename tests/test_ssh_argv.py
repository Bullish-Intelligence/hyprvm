"""The ssh argv of hyprvm: it must not read the host ssh config, and it must set every option it needs."""

from pathlib import Path

from hyprvm.vm import SSH_BASE, Guest


def _pairs(argv: list[str]) -> list[tuple[str, str]]:
    return list(zip(argv, argv[1:], strict=False))


def test_ssh_ignores_the_host_config() -> None:
    argv = Guest(2222, Path("/k/key"), Path("/c/ctl"))._argv("host")
    assert argv[0] == "ssh"
    assert argv[1:3] == ["-F", "/dev/null"]
    assert SSH_BASE[1:3] == ["-F", "/dev/null"]


def test_ssh_sets_every_option_on_the_command_line() -> None:
    argv = Guest(2222, Path("/k/key"), Path("/c/ctl"))._argv("-o", "ControlMaster=no", "guest@127.0.0.1", "true")
    pairs = _pairs(argv)
    for option in (
        "BatchMode=yes",
        "IdentitiesOnly=yes",
        "StrictHostKeyChecking=no",
        "UserKnownHostsFile=/dev/null",
        "LogLevel=ERROR",
        "ConnectTimeout=5",
        "ControlPath=/c/ctl",
        "ControlMaster=no",
    ):
        assert ("-o", option) in pairs, option
    assert ("-i", "/k/key") in pairs
    assert ("-p", "2222") in pairs
    assert argv[-2:] == ["guest@127.0.0.1", "true"]
