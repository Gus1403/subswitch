"""Install test-only network and delivery isolation for one Python process."""

import atexit
import builtins
import io
import os
from pathlib import Path
import pwd
import re
import shlex
import subprocess
import tempfile
import traceback
from unittest.mock import patch

from tests.provider_network_guard import (
    ProviderNetworkBypassError,
    install_provider_network_guard,
)


_PATCHERS = []
_GUARDED_ACCESSES = []
_TESTS_DIR = Path(__file__).resolve().parent
_FAKE_BIN = _TESTS_DIR / "fake-delivery-bin"
_REAL_PATH_ITERDIR = Path.iterdir
_REAL_PATH_OPEN = Path.open
_REAL_PATH_STAT = Path.stat
_REAL_PATH_LSTAT = Path.lstat
_REAL_PATH_READ_TEXT = Path.read_text
_REAL_PATH_READ_BYTES = Path.read_bytes
_REAL_PATH_IS_FILE = Path.is_file
_REAL_BUILTIN_OPEN = builtins.open
_REAL_IO_OPEN = io.open
_REAL_OS_OPEN = os.open
_REAL_OS_STAT = os.stat
_REAL_OS_LSTAT = os.lstat
_REAL_OS_READLINK = os.readlink
_REAL_OS_ACCESS = os.access
_REAL_SUBPROCESS_RUN = subprocess.run
_REAL_SUBPROCESS_POPEN = subprocess.Popen


class ProcessInventoryBypassError(AssertionError):
    """Raised when a test reads the host process inventory."""


class CredentialAccessBypassError(ProviderNetworkBypassError):
    """Raised when a test attempts to read a live provider credential."""


def clear_guarded_accesses():
    del _GUARDED_ACCESSES[:]


def guarded_accesses():
    return tuple(_GUARDED_ACCESSES)


def _process_inventory_bypass(message):
    """Keep the offending test call site in every hygiene-guard failure."""

    return ProcessInventoryBypassError(
        "%s\nPython stack:\n%s" % (message, "".join(traceback.format_stack()))
    )


def _real_proc_process_path(path):
    """Whether ``path`` reaches a real host process directory or below it."""

    try:
        parts = Path(path).parts
    except TypeError:
        return False
    return (
        len(parts) >= 3
        and parts[0] == "/"
        and parts[1] == "proc"
        and (parts[2].isdigit() or parts[2] == "self")
    )


def _process_inventory_command(arguments):
    if isinstance(arguments, str):
        candidates = [arguments]
    else:
        try:
            candidates = list(arguments)
        except TypeError:
            return False
    words = []
    pending = list(candidates)
    while pending:
        candidate = pending.pop(0)
        text = str(candidate)
        words.append(text)
        if not any(character.isspace() for character in text):
            continue
        try:
            pending.extend(shlex.split(text))
        except ValueError:
            pending.extend(text.split())
    return any(Path(word).name == "ps" for word in words)


def _provider_local_command(arguments):
    """Classify host-local provider tools that tests must fixture."""

    # Real-tmux conformance is the sole exception: it is deliberately run
    # against a newly named private server with tmux's user configuration
    # disabled.  Keep the exception syntactically narrow so a test cannot
    # accidentally reach the user's default server/socket.
    if _private_tmux_conformance_command(arguments):
        return False

    if isinstance(arguments, str):
        candidates = [arguments]
    else:
        try:
            candidates = list(arguments)
        except TypeError:
            return False
    words = []
    pending = list(candidates)
    while pending:
        candidate = pending.pop(0)
        text = str(candidate)
        words.append(text)
        if not any(character.isspace() for character in text):
            continue
        try:
            pending.extend(shlex.split(text))
        except ValueError:
            pending.extend(text.split())
    return any(Path(word).name in {"tmux", "security"} for word in words)


def _private_tmux_conformance_command(arguments):
    """Whether *arguments* can only address a private conformance server."""

    if isinstance(arguments, str):
        return False
    try:
        words = [str(item) for item in arguments]
    except TypeError:
        return False
    if not words or Path(words[0]).name != "tmux":
        return False
    if words.count("-L") != 1 or words.count("-f") != 1:
        return False
    socket_index = words.index("-L")
    config_index = words.index("-f")
    if (
        socket_index + 1 >= len(words)
        or config_index + 1 >= len(words)
        or not re.fullmatch(
            r"subswitch-test-[A-Za-z0-9_-]+", words[socket_index + 1],
        )
        or words[config_index + 1] != "/dev/null"
    ):
        return False

    # Only the two mandatory global options may precede the tmux command.
    cursor = 1
    while cursor < len(words) and words[cursor] in {"-L", "-f"}:
        cursor += 2
    return (
        cursor < len(words)
        and not words[cursor].startswith("-")
        and socket_index < cursor
        and config_index < cursor
        # `capture-pane -S <history-start>` is a subcommand flag, not the
        # top-level `tmux -S <socket>` selector.  Only reject the latter.
        and "-S" not in words[:cursor]
    )


def _canonical_path(path):
    """Canonicalize an already-addressed path without consulting live HOME."""

    return os.path.normcase(os.path.realpath(os.path.abspath(os.fspath(path))))


def _fixture_credential_path(path, fixture_root):
    """Credential fixtures may live only below the install-time fixture root."""

    try:
        candidate = _canonical_path(path)
        return os.path.commonpath((candidate, fixture_root)) == fixture_root
    except (TypeError, ValueError):
        return False


def _live_credential_path(path, protected_homes, fixture_root):
    """Recognize provider credentials rooted at immutable install-time homes."""

    if _fixture_credential_path(path, fixture_root):
        return False
    try:
        candidate = _canonical_path(path)
    except (TypeError, ValueError):
        return False
    parent = os.path.dirname(candidate)
    if os.path.dirname(parent) not in protected_homes:
        return False
    directory = os.path.basename(parent)
    filename = os.path.basename(candidate)
    return bool(
        (filename == ".credentials.json" and directory.startswith(".claude"))
        or (filename == "auth.json" and directory.startswith(".codex"))
    )


def install_process_inventory_guard():
    """Reject real host process, provider-tool, and credential reads."""

    # Capture all roots before the primitives below are patched.  Tests may
    # override HOME or tempfile.tempdir afterwards, but that must never change
    # which on-host credentials or fixture paths the guard recognizes.
    install_home = os.environ.get("HOME")
    try:
        passwd_home = pwd.getpwuid(os.getuid()).pw_dir
    except (KeyError, OSError):
        passwd_home = None
    protected_homes = frozenset(
        _canonical_path(home)
        for home in (passwd_home, install_home)
        if isinstance(home, str) and home
    )
    fixture_root = _canonical_path(tempfile.gettempdir())

    def reject_live_credential(path):
        if _live_credential_path(path, protected_homes, fixture_root):
            _GUARDED_ACCESSES.append("credential:%s" % path)
            raise CredentialAccessBypassError(
                "live credential path reached from a test: %s\nPython stack:\n%s"
                % (path, "".join(traceback.format_stack()))
            )

    def guarded_iterdir(path):
        if path == Path("/proc") or _real_proc_process_path(path):
            raise _process_inventory_bypass("real /proc iteration reached from a test")
        return _REAL_PATH_ITERDIR(path)

    def guarded_open(path, *args, **kwargs):
        reject_live_credential(path)
        if _real_proc_process_path(path):
            raise _process_inventory_bypass("real /proc/<pid> read reached from a test")
        return _REAL_PATH_OPEN(path, *args, **kwargs)

    def guarded_stat(path, *args, **kwargs):
        reject_live_credential(path)
        if _real_proc_process_path(path):
            raise _process_inventory_bypass("real /proc/<pid> stat reached from a test")
        return _REAL_PATH_STAT(path, *args, **kwargs)

    def guarded_lstat(path, *args, **kwargs):
        if _real_proc_process_path(path):
            raise _process_inventory_bypass("real /proc/<pid> lstat reached from a test")
        return _REAL_PATH_LSTAT(path, *args, **kwargs)

    def guarded_builtin_open(path, *args, **kwargs):
        reject_live_credential(path)
        if _real_proc_process_path(path):
            raise _process_inventory_bypass("real /proc/<pid> read reached from a test")
        return _REAL_BUILTIN_OPEN(path, *args, **kwargs)

    def guarded_io_open(path, *args, **kwargs):
        reject_live_credential(path)
        return _REAL_IO_OPEN(path, *args, **kwargs)

    def guarded_os_open(path, *args, **kwargs):
        reject_live_credential(path)
        return _REAL_OS_OPEN(path, *args, **kwargs)

    def guarded_os_stat(path, *args, **kwargs):
        reject_live_credential(path)
        if _real_proc_process_path(path):
            raise _process_inventory_bypass("real /proc/<pid> stat reached from a test")
        return _REAL_OS_STAT(path, *args, **kwargs)

    def guarded_read_text(path, *args, **kwargs):
        reject_live_credential(path)
        return _REAL_PATH_READ_TEXT(path, *args, **kwargs)

    def guarded_read_bytes(path, *args, **kwargs):
        reject_live_credential(path)
        return _REAL_PATH_READ_BYTES(path, *args, **kwargs)

    def guarded_os_lstat(path, *args, **kwargs):
        if _real_proc_process_path(path):
            raise _process_inventory_bypass("real /proc/<pid> lstat reached from a test")
        return _REAL_OS_LSTAT(path, *args, **kwargs)

    def guarded_readlink(path, *args, **kwargs):
        if _real_proc_process_path(path):
            raise _process_inventory_bypass("real /proc/<pid> readlink reached from a test")
        return _REAL_OS_READLINK(path, *args, **kwargs)

    def guarded_run(arguments, *args, **kwargs):
        if _process_inventory_command(arguments):
            _GUARDED_ACCESSES.append("inventory:%r" % (arguments,))
            raise _process_inventory_bypass("real ps reached from a test")
        if _provider_local_command(arguments):
            _GUARDED_ACCESSES.append("subprocess:%r" % (arguments,))
            raise ProviderNetworkBypassError(
                "real provider subprocess reached from a test: %r\nPython stack:\n%s"
                % (arguments, "".join(traceback.format_stack()))
            )
        return _REAL_SUBPROCESS_RUN(arguments, *args, **kwargs)

    def guarded_popen(arguments, *args, **kwargs):
        if _process_inventory_command(arguments):
            _GUARDED_ACCESSES.append("inventory:%r" % (arguments,))
            raise _process_inventory_bypass("real ps reached from a test")
        if _provider_local_command(arguments):
            _GUARDED_ACCESSES.append("subprocess:%r" % (arguments,))
            raise ProviderNetworkBypassError(
                "real provider subprocess reached from a test: %r\nPython stack:\n%s"
                % (arguments, "".join(traceback.format_stack()))
            )
        return _REAL_SUBPROCESS_POPEN(arguments, *args, **kwargs)

    patchers = [
        patch.object(Path, "iterdir", guarded_iterdir),
        patch.object(Path, "open", guarded_open),
        patch.object(Path, "stat", guarded_stat),
        patch.object(Path, "lstat", guarded_lstat),
        patch.object(builtins, "open", guarded_builtin_open),
        patch.object(io, "open", guarded_io_open),
        patch.object(os, "open", guarded_os_open),
        patch.object(os, "stat", guarded_os_stat),
        patch.object(os, "lstat", guarded_os_lstat),
        patch.object(os, "readlink", guarded_readlink),
        patch.object(subprocess, "run", guarded_run),
        patch.object(subprocess, "Popen", guarded_popen),
        patch.object(Path, "read_text", guarded_read_text),
        patch.object(Path, "read_bytes", guarded_read_bytes),
    ]
    for patcher in patchers:
        patcher.start()
    return patchers


def install_test_network_guard():
    """Install once, before test modules import code that can deliver alerts."""

    os.environ["SUBSWITCH_TEST_SUITE"] = "1"
    if not os.environ.get("SUBSWITCH_COORD_LOG"):
        descriptor, coord_log = tempfile.mkstemp(
            prefix="subswitch-test-coord-", suffix=".log"
        )
        os.close(descriptor)
        os.environ["SUBSWITCH_COORD_LOG"] = coord_log
        atexit.register(lambda path=coord_log: Path(path).unlink(missing_ok=True))
    if _PATCHERS:
        return _PATCHERS

    delivery_log = os.environ.get("SUBSWITCH_TEST_DELIVERY_LOG")
    if not delivery_log:
        descriptor, delivery_log = tempfile.mkstemp(
            prefix="subswitch-test-deliveries-", suffix=".log"
        )
        os.close(descriptor)
        os.environ["SUBSWITCH_TEST_DELIVERY_LOG"] = delivery_log

    fake_bin = str(_FAKE_BIN)
    path_entries = os.environ.get("PATH", "").split(os.pathsep)
    if not path_entries or path_entries[0] != fake_bin:
        os.environ["PATH"] = os.pathsep.join(
            [fake_bin] + [entry for entry in path_entries if entry != fake_bin]
        )
    os.environ["SUBSWITCH_WACLI_BIN"] = str(_FAKE_BIN / "wacli")
    _PATCHERS.extend(install_process_inventory_guard())
    _PATCHERS.extend(install_provider_network_guard())
    # Synthetic mover fixtures name this absolute launcher. The host updater
    # can replace its symlink between checks; fixture authorization must not
    # depend on that unrelated installation window.
    def fixture_is_file(path):
        return str(path) == "/usr/bin/claude" or _REAL_PATH_IS_FILE(path)

    def fixture_access(path, mode, *args, **kwargs):
        return (str(path) == "/usr/bin/claude"
                or _REAL_OS_ACCESS(path, mode, *args, **kwargs))

    for patcher in (patch.object(Path, "is_file", fixture_is_file),
                    patch.object(os, "access", fixture_access)):
        patcher.start()
        _PATCHERS.append(patcher)
    return _PATCHERS


# Keep direct ``python -m unittest discover -s tests`` guarded too: its first
# Linux test modules already import this bootstrap during discovery.
install_test_network_guard()
