"""Private real-tmux fixture and source-derived daemon command contracts."""

import ast
import atexit
import importlib
import os
from dataclasses import dataclass
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile


REPO_ROOT = Path(__file__).resolve().parents[1]
DAEMON_SOURCE = REPO_ROOT / "daemon" / "subswitchd.py"


@dataclass(frozen=True)
class TmuxResult:
    """Raw subprocess result: keep stdout/stderr byte-exact for contracts."""

    returncode: int
    stdout: bytes
    stderr: bytes


def tmux_available():
    return shutil.which("tmux") is not None


class PrivateTmuxServer:
    """One tmux -L server, never the caller's default tmux socket."""

    def __init__(self):
        self.name = "subswitch-test-%d-%s" % (os.getpid(), secrets.token_hex(4))
        self.environment = os.environ.copy()
        self.environment.pop("TMUX", None)
        parent = self.environment.get("TMUX_TMPDIR")
        self._socket_root = tempfile.TemporaryDirectory(
            prefix="t-", dir=parent,
        )
        self.environment["TMUX_TMPDIR"] = self._socket_root.name
        atexit.register(self.kill_server)

    @property
    def prefix(self):
        return ("tmux", "-L", self.name, "-f", "/dev/null")

    def command(self, *arguments):
        return list(self.prefix + tuple(arguments))

    def run(self, *arguments):
        completed = subprocess.run(
            self.command(*arguments),
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self.environment,
        )
        return TmuxResult(
            completed.returncode, completed.stdout, completed.stderr,
        )

    def kill_server(self):
        # ``kill-server`` is idempotent for fixture cleanup.  Do not remember
        # a closed state: the restart contract deliberately starts this same
        # private server name again and __exit__ must still kill that server.
        self.run("kill-server")

    def __enter__(self):
        if not tmux_available():
            raise RuntimeError("tmux unavailable")
        return self

    def __exit__(self, _type, _value, _traceback):
        self.kill_server()
        self._socket_root.cleanup()


@dataclass
class _FixturePane:
    pane_id: str
    pid: str = "0"
    current_command: str = "bash"
    history_size: str = "0"
    current_path: str = ""
    start_command: str = ""
    dead: str = "0"
    dead_status: str = ""
    height: int = 24


@dataclass
class _FixtureWindow:
    window_id: str
    session_id: str
    name: str
    panes: list
    options: dict


@dataclass
class _FixtureSession:
    session_id: str
    name: str
    windows: list
    options: dict


class FixtureTmuxServer:
    """In-memory tmux 3.4 contract fixture for the conformance command deck."""

    def __init__(self):
        self.sessions = {}
        self.windows = {}
        self.panes = {}
        self._next_session = 0
        self._next_window = 0
        self._next_pane = 0

    @staticmethod
    def _result(returncode=0, stdout=b"", stderr=b""):
        return TmuxResult(returncode, stdout, stderr)

    @staticmethod
    def _argument(arguments, flag):
        try:
            return arguments[arguments.index(flag) + 1]
        except (ValueError, IndexError):
            raise AssertionError("fixture command lacks %s: %r" % (flag, arguments))

    def _new_ids(self):
        session = "$%d" % self._next_session
        window = "@%d" % self._next_window
        pane = "%%%d" % self._next_pane
        self._next_session += 1
        self._next_window += 1
        self._next_pane += 1
        return session, window, pane

    def _find_target(self, target):
        if target.startswith("%"): return self.panes.get(target)
        if target.startswith("@"): return self.windows.get(target)
        if target.startswith("$"): return self.sessions.get(target)
        return None

    def _window_for(self, value):
        if isinstance(value, _FixtureWindow): return value
        if isinstance(value, _FixturePane):
            return next((window for window in self.windows.values() if value in window.panes), None)
        if isinstance(value, _FixtureSession):
            return self.windows.get(value.windows[0]) if value.windows else None
        return None

    def _session_for(self, value):
        if isinstance(value, _FixtureSession): return value
        window = self._window_for(value)
        return self.sessions.get(window.session_id) if window else None

    def _owner(self, value):
        window = self._window_for(value)
        session = self._session_for(value)
        # A session-format user option prefers its strict session value.  If
        # absent, tmux evaluates in that session's active-window context.
        if isinstance(value, _FixtureSession) and _CLAUDE_OWNER in value.options:
            return value.options[_CLAUDE_OWNER]
        if window and _CLAUDE_OWNER in window.options:
            return window.options[_CLAUDE_OWNER]
        return session.options.get(_CLAUDE_OWNER, "") if session else ""

    def _format(self, value, format_value):
        window = self._window_for(value)
        session = self._session_for(value)
        pane = value if isinstance(value, _FixturePane) else (
            window.panes[0] if window and window.panes else None
        )
        fields = {
            "#{session_id}": session.session_id if session else "",
            "#{session_name}": session.name if session else "",
            "#{window_id}": window.window_id if window else "",
            "#{window_name}": window.name if window else "",
            "#{pane_id}": pane.pane_id if pane else "",
            "#{pane_pid}": pane.pid if pane else "",
            "#{pane_current_command}": pane.current_command if pane else "",
            "#{history_size}": pane.history_size if pane else "",
            "#{pane_current_path}": pane.current_path if pane else "",
            "#{pane_start_command}": pane.start_command if pane else "",
            "#{pane_dead}": pane.dead if pane else "",
            "#{pane_dead_status}": pane.dead_status if pane else "",
            "#{@subswitch_owner}": self._owner(value),
        }
        rendered = format_value
        for key, replacement in fields.items():
            rendered = rendered.replace(key, replacement)
        return (rendered + "\n").encode()

    def _delete_window(self, window):
        session = self.sessions[window.session_id]
        session.windows.remove(window.window_id)
        for pane in window.panes:
            self.panes.pop(pane.pane_id, None)
        self.windows.pop(window.window_id, None)
        if not session.windows:
            self.sessions.pop(session.session_id, None)

    def _global_windows(self):
        return [
            self.windows[window_id]
            for session in self.sessions.values()
            for window_id in session.windows
        ]

    def _global_panes(self):
        return [pane for window in self._global_windows() for pane in window.panes]

    def apply_pane_facts(self, facts):
        """Seed host-dependent pane facts so fixture bytes match the real server."""

        for pane_id, values in facts.items():
            pane = self.panes.get(pane_id)
            if pane is None:
                raise AssertionError("real fixture fact has unknown pane %s" % pane_id)
            pane.pid = values["pid"]
            pane.current_command = values["command"]
            pane.history_size = values["history"]
            pane.current_path = values["path"]
            pane.start_command = values["start"]
            pane.height = int(values.get("height", 24))

    def run(self, *arguments):
        command = arguments[0]
        if command == "new-session":
            session_id, window_id, pane_id = self._new_ids()
            session = _FixtureSession(
                session_id, self._argument(arguments, "-s"), [window_id], {},
            )
            window = _FixtureWindow(
                window_id, session_id, self._argument(arguments, "-n"),
                [_FixturePane(pane_id)], {},
            )
            self.sessions[session_id] = session
            self.windows[window_id] = window
            self.panes[pane_id] = window.panes[0]
            if "-P" in arguments:
                return self._result(stdout=self._format(session, self._argument(arguments, "-F")))
            return self._result()
        if command == "new-window":
            session = self.sessions.get(self._argument(arguments, "-t"))
            if session is None:
                return self._result(1, stderr=b"can't find session\n")
            window_id = "@%d" % self._next_window
            pane_id = "%%%d" % self._next_pane
            self._next_window += 1
            self._next_pane += 1
            window = _FixtureWindow(
                window_id, session.session_id, self._argument(arguments, "-n"),
                [_FixturePane(pane_id)], {},
            )
            session.windows.append(window_id)
            self.windows[window_id] = window
            self.panes[pane_id] = window.panes[0]
            if "-P" in arguments:
                return self._result(stdout=self._format(window, self._argument(arguments, "-F")))
            return self._result()
        if command == "split-window":
            window = self.windows.get(self._argument(arguments, "-t"))
            if window is None:
                return self._result(1, stderr=b"can't find window\n")
            pane = _FixturePane("%%%d" % self._next_pane)
            self._next_pane += 1
            window.panes.append(pane)
            self.panes[pane.pane_id] = pane
            return self._result()
        if command == "respawn-pane":
            pane = self.panes.get(self._argument(arguments, "-t"))
            if pane is None:
                return self._result(1, stderr=b"can't find pane\n")
            pane.dead = "0"
            pane.dead_status = ""
            pane.start_command = arguments[-1]
            return self._result()
        if command == "set-option":
            target = self._argument(arguments, "-t")
            option_index = arguments.index(target) + 1
            option = arguments[option_index]
            window_scope = "-w" in arguments or "-uw" in arguments
            target_object = self.windows.get(target) if window_scope else self.sessions.get(target)
            if target_object is None:
                noun = "window" if window_scope else "session"
                return self._result(1, stderr=("no such %s: %s\n" % (noun, target)).encode())
            if "-u" in arguments or "-uw" in arguments:
                target_object.options.pop(option, None)
                return self._result()
            value = arguments[option_index + 1]
            target_object.options[option] = value
            return self._result()
        if command == "show-options":
            target = self._argument(arguments, "-t")
            option = arguments[-1]
            target_object = self.windows.get(target) if "-w" in arguments else self.sessions.get(target)
            if target_object is None:
                noun = "window" if "-w" in arguments else "session"
                return self._result(
                    1, stderr=("no such %s: %s\n" % (noun, target)).encode(),
                )
            if option not in target_object.options:
                return self._result(1, stderr=("invalid option: %s\n" % option).encode())
            return self._result(stdout=(target_object.options[option] + "\n").encode())
        if command == "list-windows":
            target = self._argument(arguments, "-t") if "-t" in arguments else ""
            if target and target not in self.sessions and target not in self.windows:
                return self._result(1, stderr=("can't find session: %s\n" % target).encode())
            if "-a" in arguments:
                windows = self._global_windows()
            elif target.startswith("$"):
                windows = [self.windows[window_id] for window_id in self.sessions[target].windows]
            else:
                windows = [self.windows[target]]
            format_value = self._argument(arguments, "-F")
            return self._result(stdout=b"".join(self._format(item, format_value) for item in windows))
        if command == "list-sessions":
            format_value = self._argument(arguments, "-F")
            return self._result(stdout=b"".join(
                self._format(session, format_value) for session in self.sessions.values()
            ))
        if command == "list-panes":
            target = self._argument(arguments, "-t") if "-t" in arguments else ""
            if target:
                object_value = self._find_target(target)
                if object_value is None:
                    noun = "pane" if target.startswith("%") else "window"
                    return self._result(1, stderr=("can't find %s: %s\n" % (noun, target)).encode())
                if isinstance(object_value, _FixturePane): panes = [object_value]
                elif isinstance(object_value, _FixtureWindow): panes = object_value.panes
                else: panes = [pane for window_id in object_value.windows for pane in self.windows[window_id].panes]
            else:
                panes = self._global_panes()
            format_value = self._argument(arguments, "-F")
            return self._result(stdout=b"".join(self._format(pane, format_value) for pane in panes))
        if command == "display-message":
            target = self._argument(arguments, "-t")
            target_object = self._find_target(target)
            if target_object is None:
                return self._result(stdout=b"\n")
            return self._result(stdout=self._format(target_object, arguments[-1]))
        if command == "capture-pane":
            target = self._argument(arguments, "-t")
            if self._find_target(target) is None:
                noun = "pane" if target.startswith("%") else "window"
                return self._result(1, stderr=("can't find %s: %s\n" % (noun, target)).encode())
            pane = self._find_target(target)
            if not isinstance(pane, _FixturePane):
                window = self._window_for(pane)
                pane = window.panes[0] if window and window.panes else None
            if pane is None:
                return self._result(1, stderr=b"can't find pane\n")
            return self._result(stdout=b"\n" * pane.height)
        if command == "send-keys":
            target = self._argument(arguments, "-t")
            if self._find_target(target) is None:
                return self._result(1, stderr=("can't find pane: %s\n" % target).encode())
            return self._result()
        if command == "move-window":
            window = self.windows.get(self._argument(arguments, "-s"))
            target_session = self._argument(arguments, "-t").rstrip(":")
            if window is None or target_session not in self.sessions:
                return self._result(1, stderr=b"can't find window\n")
            old_session = self.sessions[window.session_id]
            old_session.windows.remove(window.window_id)
            window.session_id = target_session
            self.sessions[target_session].windows.append(window.window_id)
            if not old_session.windows:
                self.sessions.pop(old_session.session_id, None)
            return self._result()
        if command == "rename-window":
            window = self.windows.get(self._argument(arguments, "-t"))
            if window is None: return self._result(1, stderr=b"can't find window\n")
            window.name = arguments[-1]
            return self._result()
        if command == "rename-session":
            session = self.sessions.get(self._argument(arguments, "-t"))
            if session is None: return self._result(1, stderr=b"can't find session\n")
            session.name = arguments[-1]
            return self._result()
        if command == "resize-window":
            window = self.windows.get(self._argument(arguments, "-t"))
            if window is None:
                return self._result(1, stderr=b"can't find window\n")
            window.options["window-size"] = "manual"
            return self._result()
        if command == "swap-window":
            first = self.windows.get(self._argument(arguments, "-s"))
            second = self.windows.get(self._argument(arguments, "-t"))
            if first is None or second is None: return self._result(1, stderr=b"can't find window\n")
            session = self.sessions[first.session_id]
            first_index, second_index = session.windows.index(first.window_id), session.windows.index(second.window_id)
            session.windows[first_index], session.windows[second_index] = session.windows[second_index], session.windows[first_index]
            return self._result()
        if command == "kill-window":
            window = self.windows.get(self._argument(arguments, "-t"))
            if window is None: return self._result(1, stderr=b"can't find window\n")
            self._delete_window(window)
            return self._result()
        if command == "kill-pane":
            target = self._argument(arguments, "-t")
            pane = self.panes.get(target)
            if pane is None:
                return self._result(1, stderr=("can't find pane: %s\n" % target).encode())
            window = self._window_for(pane)
            window.panes.remove(pane)
            self.panes.pop(pane.pane_id, None)
            if not window.panes:
                self._delete_window(window)
            return self._result()
        if command == "kill-session":
            target = self._argument(arguments, "-t")
            session = self.sessions.get(target)
            if session is None:
                return self._result(1, stderr=("can't find session: %s\n" % target).encode())
            for window_id in list(session.windows):
                self._delete_window(self.windows[window_id])
            return self._result()
        raise AssertionError("unsupported fixture tmux command: %r" % (arguments,))


def daemon_module():
    """Import the production builders; the contract never reconstructs argv."""

    daemon_directory = str(DAEMON_SOURCE.parent)
    if daemon_directory not in sys.path:
        sys.path.insert(0, daemon_directory)
    return importlib.import_module("subswitchd")


def daemon_owner_option():
    return daemon_module()._CLAUDE_REPLACEMENT_OWNER_OPTION


def daemon_tmux_contract():
    """Materialize every Claude executor/reconciler command from builders."""

    d = daemon_module()
    owner = d._CLAUDE_REPLACEMENT_OWNER_OPTION
    handoff = "subswitch conformance handoff"
    return (
        ("create-session", "tmux_argv_new_session", "cwd=absent", d.tmux_argv_new_session("alpha", "alpha", "sleep 300")),
        ("create-session-cwd", "tmux_argv_new_session", "cwd=present", d.tmux_argv_new_session("beta", "beta", "sleep 300", "/tmp")),
        ("create-window", "tmux_argv_new_window", "cwd=absent", d.tmux_argv_new_window("$0", "third", "sleep 300")),
        ("create-window-cwd", "tmux_argv_new_window", "cwd=present", d.tmux_argv_new_window("$0", "fourth", "sleep 300", "/tmp")),
        ("respawn-owned-pane", "tmux_argv_inplace_respawn", "default",
         d.tmux_argv_inplace_respawn("%3", "/tmp", "sleep 300")),
        ("scan", "tmux_argv_scan_claude_panes", "default", d.tmux_argv_scan_claude_panes()),
        ("set-owner-window", "tmux_argv_set_owner", "kind=window", d.tmux_argv_set_owner("window", "@0", owner)),
        ("set-owner-session", "tmux_argv_set_owner", "kind=session", d.tmux_argv_set_owner("session", "$1", owner)),
        ("read-owner-window", "tmux_argv_read_owner", "kind=window", d.tmux_argv_read_owner("window", "@0")),
        ("read-owner-session", "tmux_argv_read_owner", "kind=session", d.tmux_argv_read_owner("session", "$1")),
        ("capture-minus-60", "tmux_argv_capture_pane", "start=-60", d.tmux_argv_capture_pane("%0", -d.CLAUDE_WALL_CAPTURE_LINES)),
        ("capture-minus-40", "tmux_argv_capture_pane", "start=-40", d.tmux_argv_capture_pane("%0", -40)),
        ("capture-minus-15", "tmux_argv_capture_pane", "start=-15", d.tmux_argv_capture_pane("%0", -15)),
        ("action-metadata", "tmux_argv_action_metadata", "default", d.tmux_argv_action_metadata("%0")),
        ("inplace-pane-status", "tmux_argv_codex_resume_status", "default",
         d.tmux_argv_codex_resume_status("%0")),
        ("action-capture", "tmux_argv_nudge_capture", "default", d.tmux_argv_nudge_capture("%0")),
        ("send-modal-down", "tmux_argv_send_key", "key=Down", d.tmux_argv_send_key("%0", "Down")),
        ("send-modal-enter", "tmux_argv_send_key", "key=Enter", d.tmux_argv_send_key("%0", "Enter")),
        ("send-handoff", "tmux_argv_nudge_text", "default", d.tmux_argv_nudge_text("%0", handoff)),
        ("send-enter", "tmux_argv_nudge_enter", "default", d.tmux_argv_nudge_enter("%0")),
        ("pane-status", "tmux_argv_display_pane_status", "pane=live", d.tmux_argv_display_pane_status("%0")),
        ("uuid-pane-tree", "tmux_argv_uuid_pane_tree", "target=window", d.tmux_argv_uuid_pane_tree("@0")),
        ("uuid-pane-tree-session", "tmux_argv_uuid_pane_tree", "target=session", d.tmux_argv_uuid_pane_tree("$1")),
        ("replacement-windows", "tmux_argv_replacement_inventory", "kind=window", d.tmux_argv_replacement_inventory("window")),
        ("replacement-sessions", "tmux_argv_replacement_inventory", "kind=session", d.tmux_argv_replacement_inventory("session")),
        ("original-pane-inventory", "tmux_argv_original_pane_inventory", "default", d.tmux_argv_original_pane_inventory()),
        ("orphan-pane-identity", "tmux_argv_orphan_pane_identity", "default", d.tmux_argv_orphan_pane_identity("%0")),
        ("replacement-geometry-identity", "tmux_argv_replacement_geometry_identity", "default", d.tmux_argv_replacement_geometry_identity("%0")),
        ("exact-window-miss", "tmux_argv_exact_absence", "kind=window", d.tmux_argv_exact_absence("window", "@999999")),
        ("exact-session-miss", "tmux_argv_exact_absence", "kind=session", d.tmux_argv_exact_absence("session", "$999999")),
        ("exact-pane-miss", "tmux_argv_exact_absence", "kind=pane", d.tmux_argv_exact_absence("pane", "%999999")),
        ("rename-window", "tmux_argv_rename_window", "default", d.tmux_argv_rename_window("@0", "renamed")),
        ("rename-session", "tmux_argv_rename_session", "default", d.tmux_argv_rename_session("$1", "renamed-session")),
        ("resize-owned-window", "tmux_argv_resize_window", "default", d.tmux_argv_resize_window("@0")),
        ("unset-owned-window-size", "tmux_argv_unset_window_size", "default", d.tmux_argv_unset_window_size("@0")),
        ("kill-pane", "tmux_argv_kill_pane", "pane=last", d.tmux_argv_kill_pane("%2")),
        ("kill-window", "tmux_argv_cleanup", "kind=window", d.tmux_argv_cleanup("window", "@3")),
        ("kill-session", "tmux_argv_cleanup", "kind=session", d.tmux_argv_cleanup("session", "$1")),
        ("pane-status-dead", "tmux_argv_display_pane_status", "pane=dead", d.tmux_argv_display_pane_status("%4")),
        ("kill-pane-sibling", "tmux_argv_kill_pane", "pane=sibling", d.tmux_argv_kill_pane("%0")),
    )


def source_material_variants():
    """Enumerate the source's material builder axes, not merely names."""

    tree = ast.parse(DAEMON_SOURCE.read_text(encoding="utf-8"))
    capture_starts = set()
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id == "tmux_argv_capture_pane" and len(node.args) == 2
        ):
            continue
        start = node.args[1]
        if isinstance(start, ast.UnaryOp) and isinstance(start.op, ast.USub):
            if isinstance(start.operand, ast.Constant):
                capture_starts.add(-start.operand.value)
            elif (
                isinstance(start.operand, ast.Name)
                and start.operand.id == "CLAUDE_WALL_CAPTURE_LINES"
            ):
                capture_starts.add(-daemon_module().CLAUDE_WALL_CAPTURE_LINES)

    variants = {
        "tmux_argv_new_session[cwd=absent]",
        "tmux_argv_new_session[cwd=present]",
        "tmux_argv_new_window[cwd=absent]",
        "tmux_argv_new_window[cwd=present]",
        "tmux_argv_inplace_respawn[default]",
        "tmux_argv_scan_claude_panes[default]",
        "tmux_argv_set_owner[kind=window]",
        "tmux_argv_set_owner[kind=session]",
        "tmux_argv_read_owner[kind=window]",
        "tmux_argv_read_owner[kind=session]",
        "tmux_argv_action_metadata[default]",
        "tmux_argv_codex_resume_status[default]",
        "tmux_argv_nudge_capture[default]",
        "tmux_argv_send_key[key=Down]",
        "tmux_argv_send_key[key=Enter]",
        "tmux_argv_nudge_text[default]",
        "tmux_argv_nudge_enter[default]",
        "tmux_argv_display_pane_status[pane=live]",
        "tmux_argv_display_pane_status[pane=dead]",
        "tmux_argv_uuid_pane_tree[target=window]",
        "tmux_argv_uuid_pane_tree[target=session]",
        "tmux_argv_replacement_inventory[kind=window]",
        "tmux_argv_replacement_inventory[kind=session]",
        "tmux_argv_original_pane_inventory[default]",
        "tmux_argv_orphan_pane_identity[default]",
        "tmux_argv_replacement_geometry_identity[default]",
        "tmux_argv_exact_absence[kind=window]",
        "tmux_argv_exact_absence[kind=session]",
        "tmux_argv_exact_absence[kind=pane]",
        "tmux_argv_rename_window[default]",
        "tmux_argv_rename_session[default]",
        "tmux_argv_resize_window[default]",
        "tmux_argv_unset_window_size[default]",
        "tmux_argv_kill_pane[pane=last]",
        "tmux_argv_kill_pane[pane=sibling]",
        "tmux_argv_cleanup[kind=window]",
        "tmux_argv_cleanup[kind=session]",
    }
    variants.update(
        "tmux_argv_capture_pane[start=%d]" % start
        for start in capture_starts
    )
    return variants


def _called_name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _is_tmux_argv_literal(node):
    return (
        isinstance(node, (ast.List, ast.Tuple)) and bool(node.elts)
        and isinstance(node.elts[0], ast.Constant)
        and node.elts[0].value == "tmux"
    )


def raw_tmux_literal_violations():
    """Reject a raw tmux argv literal anywhere outside pure argv builders."""

    tree = ast.parse(DAEMON_SOURCE.read_text(encoding="utf-8"))
    parents = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    violations = []
    for node in ast.walk(tree):
        if not _is_tmux_argv_literal(node):
            continue
        parent = node
        function = None
        while parent in parents:
            parent = parents[parent]
            if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
                function = parent
                break
        if function is None or not function.name.startswith("tmux_argv_"):
            violations.append("daemon/subswitchd.py:%d" % node.lineno)
    return sorted(violations)


def _function_parameters(function):
    return [
        argument.arg for argument in (
            list(function.args.posonlyargs) + list(function.args.args)
            + list(function.args.kwonlyargs)
        )
    ]


ARGV_CLEAN = "clean"
ARGV_MUTATED = "mutated"
ARGV_UNRESOLVED = "unresolved"
UNRESOLVED_TMUX_VERB = "<unresolved-tmux-verb>"


@dataclass(frozen=True)
class ArgvProvenance:
    """Static provenance for one argv value at a reachable call site."""

    builders: frozenset = frozenset()
    verbs: frozenset = frozenset()
    state: str = ARGV_CLEAN

    def merge(self, other):
        states = {self.state, other.state}
        state = (
            ARGV_UNRESOLVED if ARGV_UNRESOLVED in states else
            ARGV_MUTATED if ARGV_MUTATED in states else ARGV_CLEAN
        )
        return ArgvProvenance(
            self.builders | other.builders, self.verbs | other.verbs, state,
        )

    def with_state(self, state):
        return ArgvProvenance(self.builders, self.verbs, state)


@dataclass(frozen=True)
class ReachableTmuxCall:
    """One reachable terminal runner call and its argv provenance."""

    function: object
    call: object
    runner: str
    provenance: ArgvProvenance
    source_lines: tuple


def _direct_nodes(function):
    """Yield executable AST belonging to function, excluding nested bodies."""

    pending = list(reversed(function.body))
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        yield node
        pending.extend(reversed(list(ast.iter_child_nodes(node))))


def _static_strings(expression, assignments=None, resolving=()):
    """Constant-fold string expressions, including simple assigned locals."""

    assignments = assignments or {}
    if isinstance(expression, ast.Constant) and isinstance(expression.value, str):
        return {expression.value}
    if isinstance(expression, ast.Name):
        if expression.id in resolving:
            return None
        values = assignments.get(expression.id, ())
        if not values:
            return None
        resolved = set()
        for value in values:
            item = _static_strings(
                value, assignments, resolving + (expression.id,),
            )
            if item is None:
                return None
            resolved.update(item)
        return resolved
    if isinstance(expression, ast.IfExp):
        left = _static_strings(expression.body, assignments, resolving)
        right = _static_strings(expression.orelse, assignments, resolving)
        return None if left is None or right is None else left | right
    if isinstance(expression, ast.BinOp) and isinstance(expression.op, ast.Add):
        left = _static_strings(expression.left, assignments, resolving)
        right = _static_strings(expression.right, assignments, resolving)
        if left is not None and right is not None:
            return {
                left_value + right_value
                for left_value in left for right_value in right
            }
    if isinstance(expression, ast.JoinedStr):
        parts = []
        for value in expression.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append({value.value})
            elif isinstance(value, ast.FormattedValue):
                resolved = _static_strings(value.value, assignments, resolving)
                if resolved is None:
                    return None
                parts.append(resolved)
            else:
                return None
        values = {""}
        for part in parts:
            values = {
                prefix + suffix for prefix in values for suffix in part
            }
        return values
    if (
        isinstance(expression, ast.Call)
        and isinstance(expression.func, ast.Attribute)
        and expression.func.attr == "join"
        and isinstance(expression.func.value, ast.Constant)
        and isinstance(expression.func.value.value, str)
        and len(expression.args) == 1
        and isinstance(expression.args[0], (ast.List, ast.Tuple))
    ):
        parts = [
            _static_strings(item, assignments, resolving)
            for item in expression.args[0].elts
        ]
        if all(item is not None for item in parts):
            values = {""}
            separator = expression.func.value.value
            for part in parts:
                values = {
                    prefix + (separator if prefix else "") + suffix
                    for prefix in values for suffix in part
                }
            return values
    return None


def _function_assignments(function):
    values = {}
    for node in _direct_nodes(function):
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        for target in targets:
            if isinstance(target, ast.Name):
                values.setdefault(target.id, []).append(node.value)
                continue
            if not isinstance(target, (ast.Tuple, ast.List)):
                continue
            candidates = []
            if isinstance(node.value, (ast.Tuple, ast.List)):
                candidates = [node.value]
            elif (
                isinstance(node.value, ast.Subscript)
                and isinstance(node.value.value, ast.Name)
            ):
                for assigned in values.get(node.value.value.id, ()):
                    if isinstance(assigned, ast.Dict):
                        candidates.extend(
                            item for item in assigned.values
                            if isinstance(item, (ast.Tuple, ast.List))
                        )
            for index, item in enumerate(target.elts):
                if not isinstance(item, ast.Name):
                    continue
                for candidate in candidates:
                    if index < len(candidate.elts):
                        values.setdefault(item.id, []).append(
                            candidate.elts[index]
                        )
    return values


def _tmux_literal_verbs(expression, assignments=None):
    if not isinstance(expression, (ast.List, ast.Tuple)) or not expression.elts:
        return None
    first = _static_strings(expression.elts[0], assignments)
    if first != {"tmux"}:
        return None
    if len(expression.elts) < 2:
        return {UNRESOLVED_TMUX_VERB}
    verbs = _static_strings(expression.elts[1], assignments)
    return verbs if verbs is not None else {UNRESOLVED_TMUX_VERB}


def _builder_verbs(function):
    """Infer every tmux command verb materialized by one argv builder."""

    assignments = _function_assignments(function)
    verbs = set()
    for node in _direct_nodes(function):
        literal_verbs = _tmux_literal_verbs(node, assignments)
        if literal_verbs is not None:
            verbs.update(literal_verbs)
    return verbs or {UNRESOLVED_TMUX_VERB}


def _provenance_fingerprint(provenance):
    return (
        tuple(sorted(provenance.builders)),
        tuple(sorted(provenance.verbs)),
        provenance.state,
    )


def reachable_tmux_calls(
    roots, terminal_runners, *, source_path=None, include_imports=True,
):
    """Walk one reachable call graph with argv provenance and mutation state.

    `roots` and `terminal_runners` make completeness and authorization ask
    different policy questions over exactly the same reachability machinery.
    Builder values remain valid only while clean.  In-place edits and unknown
    reassignment fail closed when that value reaches a direct or wrapped runner.
    """

    source_path = Path(source_path or DAEMON_SOURCE)
    source = source_path.read_text(encoding="utf-8")
    module_sources = [(source, ast.parse(source))]
    if include_imports:
        for imported in (
            node for node in module_sources[0][1].body
            if isinstance(node, ast.ImportFrom)
        ):
            imported_path = source_path.parent.joinpath(
                *(imported.module or "").split(".")
            ).with_suffix(".py")
            if imported.module and imported_path.is_file():
                imported_source = imported_path.read_text(encoding="utf-8")
                module_sources.append((imported_source, ast.parse(imported_source)))

    functions_by_name = {}
    source_lines_by_function = {}
    for module_source, module_tree in module_sources:
        for function in (
            node for node in ast.walk(module_tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        ):
            functions_by_name.setdefault(function.name, []).append(function)
            source_lines_by_function[id(function)] = tuple(
                module_source.splitlines()
            )
    builders = {
        name: frozenset().union(*(_builder_verbs(item) for item in functions))
        for name, functions in functions_by_name.items()
        if name.startswith("tmux_argv_")
    }

    def expression_provenance(expression, environment):
        if isinstance(expression, ast.Name):
            return environment.get(expression.id)
        if isinstance(expression, ast.Call):
            name = _called_name(expression.func)
            if name in builders:
                verbs = builders[name]
                state = (
                    ARGV_UNRESOLVED
                    if UNRESOLVED_TMUX_VERB in verbs else ARGV_CLEAN
                )
                return ArgvProvenance(
                    frozenset((name,)), frozenset(verbs), state,
                )
            return None
        literal_verbs = _tmux_literal_verbs(expression)
        if literal_verbs is not None:
            state = (
                ARGV_UNRESOLVED
                if UNRESOLVED_TMUX_VERB in literal_verbs else ARGV_CLEAN
            )
            return ArgvProvenance(
                frozenset(), frozenset(literal_verbs), state,
            )
        if isinstance(expression, ast.IfExp):
            left = expression_provenance(expression.body, environment)
            right = expression_provenance(expression.orelse, environment)
            if left is None:
                return right
            if right is None:
                return left
            return left.merge(right)
        if isinstance(expression, ast.BinOp):
            left = expression_provenance(expression.left, environment)
            right = expression_provenance(expression.right, environment)
            if left is None:
                value = right
            elif right is None:
                value = left
            else:
                value = left.merge(right)
            return value.with_state(ARGV_MUTATED) if value is not None else None
        if isinstance(expression, (ast.List, ast.Tuple, ast.Set, ast.Dict)):
            # Not a tmux argv itself (that is handled above), but a container
            # that may HOLD one.  One level of indirection -- `parts =
            # [["tmux", "kill-pane", ...]]` then `wrapper(parts[0])` -- used to
            # erase provenance entirely.  The container carries the merged
            # provenance of whatever argv it holds, whichever container it is:
            # a dict value launders exactly as well as a list element.
            items = (
                expression.values if isinstance(expression, ast.Dict)
                else expression.elts
            )
            merged = None
            for item in items:
                value = expression_provenance(item, environment)
                if value is not None:
                    merged = value if merged is None else merged.merge(value)
            return merged
        if isinstance(expression, ast.Subscript):
            # Indexing a container never launders what the container holds.
            return expression_provenance(expression.value, environment)
        return None

    def target_names(target):
        if isinstance(target, ast.Name):
            return (target.id,)
        if isinstance(target, (ast.Tuple, ast.List)):
            return tuple(
                name for item in target.elts for name in target_names(item)
            )
        return ()

    def base_name(target):
        value = target
        while isinstance(value, (ast.Subscript, ast.Attribute)):
            value = value.value
        return value.id if isinstance(value, ast.Name) else ""

    def mark(environment, name, state):
        if name in environment:
            environment[name] = environment[name].with_state(state)

    pending = [
        (function, {})
        for root in roots for function in functions_by_name.get(root, ())
    ]
    visited = set()
    terminal_calls = []
    while pending:
        function, bindings = pending.pop()
        fingerprint = (
            id(function),
            tuple(sorted(
                (name, _provenance_fingerprint(value))
                for name, value in bindings.items()
            )),
        )
        if fingerprint in visited:
            continue
        visited.add(fingerprint)
        environment = dict(bindings)
        events = [
            node for node in _direct_nodes(function)
            if isinstance(node, (
                ast.Call, ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Delete,
            ))
        ]
        events.sort(key=lambda node: (
            node.lineno, node.col_offset,
            1 if isinstance(node, (ast.Assign, ast.AnnAssign)) else 0,
        ))
        for node in events:
            if isinstance(node, ast.Call):
                called = _called_name(node.func)
                if (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr in {
                        "append", "extend", "insert", "clear", "pop",
                        "remove", "reverse", "sort",
                    }
                ):
                    mark(environment, base_name(node.func.value), ARGV_MUTATED)
                first_argument = node.args[0] if node.args else next(
                    (
                        keyword.value for keyword in node.keywords
                        if keyword.arg in {"arguments", "argv", "command"}
                    ),
                    None,
                )
                argument = expression_provenance(
                    first_argument, environment,
                ) if first_argument is not None else None
                if called in terminal_runners and argument is not None:
                    terminal_calls.append(ReachableTmuxCall(
                        function, node, called, argument,
                        source_lines_by_function[id(function)],
                    ))
                    continue
                if called.startswith("tmux_argv_"):
                    continue
                for callee in functions_by_name.get(called, ()):
                    parameters = _function_parameters(callee)
                    callee_bindings = {}
                    for name, value in zip(parameters, node.args):
                        provenance = expression_provenance(value, environment)
                        if provenance is not None:
                            callee_bindings[name] = provenance
                    for keyword in node.keywords:
                        if keyword.arg not in parameters:
                            continue
                        provenance = expression_provenance(
                            keyword.value, environment,
                        )
                        if provenance is not None:
                            callee_bindings[keyword.arg] = provenance
                    pending.append((callee, callee_bindings))
                continue

            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                value = expression_provenance(node.value, environment)
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    if isinstance(target, ast.Subscript):
                        mark(environment, base_name(target), ARGV_MUTATED)
                        continue
                    for name in target_names(target):
                        if value is not None:
                            environment[name] = value
                        elif name in environment:
                            environment[name] = environment[name].with_state(
                                ARGV_UNRESOLVED
                            )
                continue

            if isinstance(node, ast.AugAssign):
                mark(environment, base_name(node.target), ARGV_MUTATED)
                continue

            for target in node.targets:
                if isinstance(target, ast.Name):
                    mark(environment, target.id, ARGV_UNRESOLVED)
                else:
                    mark(environment, base_name(target), ARGV_MUTATED)
    return terminal_calls


def reachable_tmux_builder_calls():
    """Return only pristine builders reaching the production tmux runners."""

    violations = raw_tmux_literal_violations()
    if violations:
        raise AssertionError(
            "raw tmux argv literal(s) outside tmux_argv_* builders: %s"
            % ", ".join(violations)
        )
    calls = reachable_tmux_calls(
        (
            "scan_claude_panes", "resume_claude_panes",
            "reconcile_claude_replacement_reservations",
        ),
        {"run_command", "_claude_tmux_ok", "_daemon_results",
         "_run_authorized_claude_action"},
    )
    invalid = [
        "%s:%s %s builder=%s argv=%s" % (
            call.function.name, call.call.lineno, call.runner,
            ",".join(sorted(call.provenance.builders)) or "unknown",
            call.provenance.state,
        )
        for call in calls
        if call.provenance.builders
        and call.provenance.state != ARGV_CLEAN
    ]
    if invalid:
        raise AssertionError(
            "mutated or unresolved builder-derived tmux argv reached runner: %s"
            % "; ".join(sorted(invalid))
        )
    return set().union(*(
        set(call.provenance.builders) for call in calls
        if call.provenance.state == ARGV_CLEAN
    )) if calls else set()


_CLAUDE_OWNER = daemon_owner_option()


# Compatibility accessors keep the pre-existing targeted tmux 3.4 tests while
# sourcing their argv from the production builders rather than test tuples.
def daemon_global_list_argvs():
    return tuple(
        tuple(argv) for _label, _builder, _variant, argv in daemon_tmux_contract()
        if argv[1] in {"list-panes", "list-windows", "list-sessions"}
        and "-F" in argv and (argv[1] != "list-panes" or "-a" in argv)
    )


def daemon_exact_absence_argvs():
    d = daemon_module()
    return tuple(
        tuple(d.tmux_argv_exact_absence(kind, object_id))
        for kind, object_id in (("window", "@999999"), ("session", "$999999"), ("pane", "%999999"))
    )


def daemon_owner_read_argvs():
    d = daemon_module()
    return (
        tuple(d.tmux_argv_read_owner("window", "@0")),
        tuple(d.tmux_argv_read_owner("session", "$0")),
    )


def daemon_owner_set_argvs():
    d = daemon_module()
    return (
        tuple(d.tmux_argv_set_owner("window", "@0", "owner")),
        tuple(d.tmux_argv_set_owner("session", "$0", "owner")),
    )


def daemon_destructive_argvs():
    d = daemon_module()
    return (
        tuple(d.tmux_argv_cleanup("window", "@0")),
        tuple(d.tmux_argv_cleanup("session", "$0")),
        tuple(d.tmux_argv_kill_pane("%0")),
    )
