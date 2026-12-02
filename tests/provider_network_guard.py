"""Process-wide fail-closed guard for provider network primitives in tests."""

import http.client
import os
import shlex
import socket
import subprocess
import sys
import urllib.request
import unittest.mock
from unittest.mock import patch


class ProviderNetworkBypassError(AssertionError):
    pass


def _gate_active():
    daemon = sys.modules.get("subswitchd")
    checker = getattr(daemon, "_provider_gate_context_active", None)
    return bool(checker and checker())


def _provider_command(arguments):
    if isinstance(arguments, str):
        try:
            words = shlex.split(arguments)
        except ValueError:
            words = arguments.split()
    else:
        try:
            words = list(arguments)
        except TypeError:
            return False
    if not words:
        return False
    expanded = []
    for word in words:
        text = str(word)
        expanded.append(text)
        if any(character.isspace() for character in text):
            try:
                expanded.extend(shlex.split(text))
            except ValueError:
                expanded.extend(text.split())
    names = {os.path.basename(word) for word in expanded}
    return names & {"cswap", "codex", "codexbar", "curl"}


_DELIVERY_COMMANDS = {"wacli", "osascript", "forge-alert"}


def _expanded_command_words(arguments):
    """Parse argv and embedded shell command strings without executing either."""

    if isinstance(arguments, str):
        pending = [arguments]
    else:
        try:
            pending = list(arguments)
        except TypeError:
            return []
    words = []
    while pending:
        text = str(pending.pop(0))
        words.append(text)
        if any(character.isspace() for character in text):
            try:
                pending.extend(shlex.split(text))
            except ValueError:
                pending.extend(text.split())
    return words


def _delivery_command(arguments):
    words = _expanded_command_words(arguments)
    names = {os.path.basename(str(word)) for word in words}
    configured = os.environ.get("SUBSWITCH_ALERT_COMMAND", "").strip()
    if configured:
        try:
            names_to_guard = {os.path.basename(_expanded_command_words(configured)[0])}
        except (IndexError, ValueError):
            names_to_guard = set()
    else:
        names_to_guard = set()
    return bool(names & (_DELIVERY_COMMANDS | names_to_guard))


def install_provider_network_guard():
    """Keep the gate above both real primitives and later test fakes."""

    originals = {
        "urlopen": urllib.request.urlopen,
        "http_request": http.client.HTTPConnection.request,
        "create_connection": socket.create_connection,
        "run": subprocess.run,
        "popen": subprocess.Popen,
    }

    def require_gate(name):
        if not _gate_active():
            raise ProviderNetworkBypassError(
                "%s escaped provider_call gate context" % name
            )

    def wrap(target, attribute, operation):
        if target is urllib.request and attribute == "urlopen":
            def guarded_urlopen(*args, **kwargs):
                require_gate("urllib.request.urlopen")
                return operation(*args, **kwargs)
            return guarded_urlopen
        if target is http.client.HTTPConnection and attribute == "request":
            def guarded_http_request(connection, *args, **kwargs):
                require_gate("http.client.HTTPConnection.request")
                return operation(connection, *args, **kwargs)
            return guarded_http_request
        if target is socket and attribute == "create_connection":
            def guarded_create_connection(*args, **kwargs):
                require_gate("socket.create_connection")
                return operation(*args, **kwargs)
            return guarded_create_connection
        if target is subprocess and attribute == "run":
            real_primitive = operation is originals["run"]

            def guarded_run(arguments, *args, **kwargs):
                if real_primitive and _delivery_command(arguments):
                    raise ProviderNetworkBypassError(
                        "real notification transport reached from a test: %r"
                        % (arguments,)
                    )
                commands = _provider_command(arguments)
                if commands & {"curl", "codexbar"}:
                    require_gate("subprocess.run provider command")
                elif commands & {"cswap", "codex"}:
                    env = dict(kwargs.get("env") or os.environ)
                    env["SUBSWITCH_NETWORK_GUARD"] = "1"
                    kwargs["env"] = env
                return operation(arguments, *args, **kwargs)
            return guarded_run
        if target is subprocess and attribute == "Popen":
            real_primitive = operation is originals["popen"]

            def guarded_popen(arguments, *args, **kwargs):
                if real_primitive and _delivery_command(arguments):
                    raise ProviderNetworkBypassError(
                        "real notification transport reached from a test: %r"
                        % (arguments,)
                    )
                commands = _provider_command(arguments)
                if commands & {"curl", "codexbar"}:
                    require_gate("subprocess.Popen provider command")
                elif commands & {"cswap", "codex"}:
                    env = dict(kwargs.get("env") or os.environ)
                    env["SUBSWITCH_NETWORK_GUARD"] = "1"
                    kwargs["env"] = env
                return operation(arguments, *args, **kwargs)
            return guarded_popen
        return operation

    watched = (
        (urllib.request, "urlopen", originals["urlopen"]),
        (http.client.HTTPConnection, "request", originals["http_request"]),
        (socket, "create_connection", originals["create_connection"]),
        (subprocess, "run", originals["run"]),
        (subprocess, "Popen", originals["popen"]),
    )

    patchers = [
        patch.object(target, attribute, wrap(target, attribute, operation))
        for target, attribute, operation in watched
    ]
    for patcher in patchers:
        patcher.start()

    # unittest.mock.patch normally replaces the guard itself. Intercept every
    # later patch installation of a watched primitive and put that fake beneath
    # a fresh guard wrapper while still returning the fake to `as mock` callers.
    original_patch_enter = unittest.mock._patch.__enter__

    def guarded_patch_enter(patcher):
        entered = original_patch_enter(patcher)
        try:
            target = patcher.getter()
            attribute = patcher.attribute
        except (AttributeError, TypeError):
            return entered
        replacement = getattr(target, attribute, None)
        guarded = wrap(target, attribute, replacement)
        if guarded is not replacement:
            setattr(target, attribute, guarded)
        return entered

    patch_enter_patcher = patch.object(
        unittest.mock._patch, "__enter__", guarded_patch_enter
    )
    patch_enter_patcher.start()
    patchers.append(patch_enter_patcher)
    return patchers


def remove_provider_network_guard(patchers):
    for patcher in reversed(patchers):
        patcher.stop()
