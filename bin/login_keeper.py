"""Isolated, retrying browser-assisted login for configured subswitch homes.

The timer is the only production caller. No credential contents enter argv, logs,
or the persistent state. Browser authorization is delegated to the owner's Mac.
"""
from __future__ import annotations

import argparse
import base64
import fcntl
import html
import json
import os
import re
import secrets
import subprocess
import tempfile
import time
import shutil
import threading
import shlex
import sys
from urllib.parse import parse_qs
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "daemon"))
import addons

def _host():
    return addons.hook("browser_profiles").get("ssh_host")
URL = re.compile(r"https://(?:claude\.com/cai/oauth/authorize|auth\.openai\.com/[^\s]+)\S*")
MAGIC = re.compile(r"https://claude\.ai/magic-link[^\s\"'<>]+")
CODE = re.compile(r"(?:code|c[oó]digo)[^A-Za-z0-9]{0,40}\b([A-Z0-9]{6,8}|\d{6})\b", re.I)
BACKOFF = (600, 1200, 2400, 3600)


class Failure(Exception):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


def private_write(path: Path, value: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, value.encode())
    finally:
        os.close(fd)


def safe_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def run(argv: list[str], *, timeout: int = 30, input: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(argv, input=input, text=True, capture_output=True, timeout=timeout, check=False)


def account_homes(config: dict, roster: dict, daemon: dict, keeper: dict, now: float) -> list[dict]:
    settings = config.get("loginKeeper") or {}
    if not isinstance(settings, dict) or settings.get("enabled", True) is False:
        return []
    homes = [str(Path(p).expanduser().resolve()) for p in (config.get("claude") or {}).get("homes", []) if isinstance(p, str)]
    allowed = settings.get("homes")
    allowed = {str(Path(p).expanduser().resolve()) for p in allowed} if isinstance(allowed, list) else set(homes)
    incidents = daemon.get("incidents") or {}
    bindings = daemon.get("claudeLaneBindings") or {}
    result = []
    for item in roster.get("accounts") or []:
        if not isinstance(item, dict) or not item.get("email"):
            continue
        number = item.get("number")
        if not isinstance(number, int) or number < 1 or number > len(homes):
            continue
        home = homes[number - 1]
        if home not in allowed:
            continue
        status = str(item.get("usageStatus") or "")
        reasons = []
        if status in ("missing-access-token", "invalid-credential", "expired-access-token"):
            reasons.append(status)
        binding = bindings.get(home) or {}
        digest = str(binding.get("digest") or "")
        # The cached roster reports "unknown" for a new managed slot with no
        # login. A transient usage failure reports the same value, so require
        # both missing local credential metadata and no earlier token proof.
        # stat() observes presence only; the keeper never opens the file.
        if status == "unknown" and not binding.get("accessTokenDigest"):
            try:
                (Path(home) / ".credentials.json").stat()
            except FileNotFoundError:
                reasons.append("missing-login")
            except OSError:
                pass
        for incident in incidents.values():
            if not isinstance(incident, dict) or incident.get("status") != "open" or incident.get("provider") != "claude":
                continue
            if incident.get("subject") not in (home, digest if digest else home):
                continue
            kind = str(incident.get("kind") or "")
            if kind in ("token-refresh-login", "auth-dead", "refresh-expiring-24h"):
                reasons.append(kind)
        if reasons:
            reset = ((item.get("usage") or {}).get("sevenDay") or {}).get("resetsAt")
            result.append(dict(provider="claude", home=home, number=number, email=item["email"],
                               reason=sorted(set(reasons)), reset=reset, status=status))
    for item in settings.get("codexHomes") or []:
        if not isinstance(item, dict) or not isinstance(item.get("home"), str) or not isinstance(item.get("email"), str):
            continue
        if Path(item["home"]).expanduser().name == ".codex-3":
            continue
        home = str(Path(item["home"]).expanduser().resolve())
        if Path(home).name == ".codex-3" or not Path(home).name.startswith(".codex"):
            continue
        incident = any(isinstance(x, dict) and x.get("status") == "open" and x.get("provider") == "codex"
                       and x.get("subject") == home and x.get("kind") == "auth-dead" for x in incidents.values())
        if incident:
            result.append(dict(provider="codex", home=home, email=item["email"], reason=["auth-dead"], reset=None))
    return result


def due(target: dict, state: dict, now: float) -> bool:
    return now >= float((state.get("homes") or {}).get(target["home"], {}).get("nextAt") or 0)


def _mail_body(payload: dict) -> str:
    chunks = []
    def walk(part: dict) -> None:
        data = (part.get("body") or {}).get("data")
        if data:
            try:
                chunks.append(base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace"))
            except ValueError:
                pass
        for child in part.get("parts") or []:
            walk(child)
    walk(payload)
    return "\n".join(chunks)


class Transport:
    def command(self, argv: list[str], timeout: int = 30) -> str:
        try:
            result = run(argv, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired):
            raise Failure("transport") from None
        if result.returncode:
            raise Failure("transport")
        return result.stdout

    def mail(self, since: int, deadline: float, expected: str, stop: threading.Event | None = None) -> str:
        # The account email is never placed in a command or in a log. The
        # mailbox identity is the locally configured gws account.
        seen = set()
        while time.time() < deadline and not (stop and stop.is_set()):
            query = json.dumps({"userId": "me", "q": "from:(anthropic.com OR claude.ai OR claude.com) newer_than:1h", "maxResults": 10})
            try:
                listing = json.loads(self.command(["gws", "gmail", "users", "messages", "list", "--params", query], 60))
            except (Failure, ValueError):
                raise Failure("mailbox") from None
            for item in listing.get("messages") or []:
                mid = item.get("id")
                if not mid or mid in seen:
                    continue
                seen.add(mid)
                try:
                    full = json.loads(self.command(["gws", "gmail", "users", "messages", "get", "--params",
                                                    json.dumps({"userId": "me", "id": mid, "format": "full"})], 60))
                except (Failure, ValueError):
                    raise Failure("mailbox") from None
                if int(full.get("internalDate") or 0) // 1000 < since:
                    continue
                payload = full.get("payload") or {}
                text = html.unescape(_mail_body(payload))
                # A mailbox with multiple identities must not hand a link for
                # another address to this attempt. Header/body recipient proof.
                headers = " ".join(str(h.get("value") or "") for h in payload.get("headers") or []
                                 if str(h.get("name") or "").lower() in ("to", "delivered-to", "x-original-to"))
                if expected.casefold() not in headers.casefold():
                    continue
                link = MAGIC.search(text)
                plain = re.sub(r"<[^>]+>", " ", text)
                code = CODE.search(plain)
                subject = next((str(h.get("value") or "") for h in payload.get("headers") or []
                                if str(h.get("name") or "").lower() == "subject"), "")
                subject_code = re.search(r"\b(\d{6})\b", subject)
                if link or code:
                    return link.group(0) if link else code.group(1)
                if subject_code:
                    return subject_code.group(1)
            if stop:
                stop.wait(10)
            else:
                time.sleep(10)
        raise Failure("mail-late")

    def lane(self, macdir: str, provider: str, profile: str) -> str:
        brief = _brief(macdir, provider, profile)
        # Remote stdin carries instructions only; secret inputs live in 0600
        # files. The lane's output is reduced to an outcome token.
        mac_bin = str(Path("/opt") / "homebrew" / "bin")
        command = ('export PATH="' + mac_bin + ':$HOME/.local/bin:$PATH"; cd /tmp; '
                   'CODEX_HOME="$HOME/.codex" SUBSWITCH_CODEX_HOME_PIN=1 ' + mac_bin + '/codex exec '
                   '-c model="gpt-6-sol" -c model_reasoning_effort="high" '
                   '--dangerously-bypass-approvals-and-sandbox --skip-git-repo-check '
                   '-o ' + macdir + '/answer.txt -')
        try:
            result = run(["ssh", _host(), command], timeout=360, input=brief)
        except (OSError, subprocess.TimeoutExpired):
            raise Failure("lane") from None
        if result.returncode:
            raise Failure("lane")
        answer = self.command(["ssh", _host(), "cat " + macdir + "/answer.txt"])
        if "MISMATCH" in answer:
            raise Failure("mismatch")
        if re.search(r"password|2fa|phone|two.factor", answer, re.I):
            raise Failure("needs-owner")
        proof = "code written" if provider == "claude" else "callback complete"
        if "MATCH" not in answer or proof not in answer:
            raise Failure("lane")
        return "ok"


def _brief(macdir: str, provider: str, profile: str) -> str:
    profile_hook = addons.hook("browser_profiles")
    excluded = profile_hook.get("chrome_exclusion_name", "primary")
    client_base = profile_hook.get("client_base", "/home/user/.codex/plugins/cache/openai-bundled/chrome")
    host = "claude.com" if provider == "claude" else "auth.openai.com"
    return f'''Use the Chrome browser extension through node_repl js in ONE call, with try/finally closing only your own new tab. Bootstrap first:
const fs = await import("node:fs");
const base = "{client_base}";
const versions = fs.readdirSync(base).filter(v => /^\\d/.test(v)).sort();
const {{ setupBrowserRuntime }} = await import(`${{base}}/${{versions.at(-1)}}/scripts/browser-client.mjs`);
const agent = await setupBrowserRuntime();
const chrome = await agent.browsers.get((await agent.browsers.list()).find(b => b.family === "chrome" && b.profileName === "{profile}").id);
Never use the {excluded} profile, type a password, or use phone/2FA. Never click Log out/Sign out anywhere, with one exception for Claude: if the dedicated profile you were given (never the {excluded} profile) is already signed in to claude.ai as a DIFFERENT account, open https://claude.ai/logout in your own tab of that profile, wait, then open the URL again and continue with email. Read secret inputs via node:fs from {macdir}/url and {macdir}/expected; never print either. Open the URL on {host}. For Claude click Continue with email, read {macdir}/mail when it appears (poll 5 seconds for up to 240 seconds), open magic link or enter code. For Codex choose the exact expected Google account only; stop if the flow asks for password, phone or 2FA. On the consent page compare the shown full account email to expected; if unequal and the profile is not {excluded}, apply the claude.ai sign-out exception once and retry; if still unequal report MISMATCH and stop. Only on MATCH click Authorize/Allow. Read callback code from DOM for Claude and write to {macdir}/code mode 0600. For Codex allow the localhost callback to complete. Report only MATCH and code written for Claude, or MATCH and callback complete for Codex; otherwise report a short reason without URLs, codes or emails. Close your tab in finally. This is authorized by the owner.'''


def _codex_verified(target: dict, state: dict, since: float) -> bool:
    home = target["home"]
    identity = (state.get("codexIdentities") or {}).get(home) or {}
    if str(identity.get("email") or "").casefold() != target["email"].casefold() or not identity.get("accountId"):
        return False
    accounts = (((state.get("snapshots") or {}).get("codex") or {}).get("accounts") or [])
    return any(row.get("account_id") == home and row.get("credential_usable") is True
               and row.get("valid_observation") is True and not row.get("error") and not row.get("probe_error")
               and isinstance(row.get("probe_succeeded_at"), (int, float))
               and row["probe_succeeded_at"] >= since and bool(row.get("windows"))
               for row in accounts if isinstance(row, dict))


def attempt(target: dict, transport: Transport, root: Path, state_path: Path | None = None) -> None:
    if not _host():
        raise Failure("browser-host-unconfigured")
    if target["provider"] == "codex":
        if "auth-dead" not in target.get("reason", ()) or Path(target["home"]).name == addons.hook("browser_profiles").get("excluded_codex_home"):
            raise Failure("codex-not-auth-dead")
        if state_path is None:
            raise Failure("verify-usage")
    name = "lk-" + secrets.token_hex(6)
    macdir = "/tmp/subswitch-keeper-" + secrets.token_hex(8)
    with tempfile.TemporaryDirectory(prefix="subswitch-keeper-", dir="/tmp") as tmp:
        local = Path(tmp)
        local.chmod(0o700)
        session = None
        mac_locked = False
        tunnel = None
        try:
            try:
                transport.command(["ssh", _host(), "true"])
            except Failure:
                raise Failure("mac-unreachable") from None
            try:
                transport.command(["ssh", _host(), "find /tmp/subswitch-login-keeper-lane.lock -maxdepth 0 -mmin +30 -exec rmdir {} \\; 2>/dev/null; mkdir /tmp/subswitch-login-keeper-lane.lock"])
                mac_locked = True
            except Failure:
                raise Failure("mac-busy") from None
            transport.command(["ssh", _host(), "mkdir -m 700 " + macdir])
            script = root / "bin" / ("claude-relogin.sh" if target["provider"] == "claude" else "codex-relogin.sh")
            arg = str(target["number"]) if target["provider"] == "claude" else target["home"]
            # Only an open, current daemon incident permits destructive Codex login.
            if target["provider"] == "codex" and not any(
                item["home"] == target["home"] for item in account_homes(
                    safe_json(state_path.parent / "config.json"), {}, safe_json(state_path), {}, time.time())
                if item["provider"] == "codex"
            ):
                raise Failure("codex-not-auth-dead")
            transport.command(["tmux", "new-session", "-d", "-s", name,
                               shlex.quote(str(script)) + " " + shlex.quote(arg)])
            session = name
            login_started = time.time()
            url = None
            for _ in range(30):
                captured = transport.command(["tmux", "capture-pane", "-pt", name, "-J"])
                match = URL.search(captured)
                if match:
                    url = match.group(0)
                    break
                time.sleep(1)
            if not url:
                raise Failure("authorize-url")
            if target["provider"] == "codex":
                redirect = parse_qs(urlparse(url).query).get("redirect_uri", [""])[0]
                callback = urlparse(redirect)
                if callback.scheme != "http" or callback.hostname not in ("127.0.0.1", "localhost") or callback.port != 1455:
                    raise Failure("codex-callback")
                # Existing forge -> example-host SSH authentication. -R binds only
                # Mac loopback and forwards the browser callback to forge.
                tunnel = subprocess.Popen(
                    ["ssh", "-N", "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes", "-R",
                     "127.0.0.1:%d:127.0.0.1:%d" % (callback.port, callback.port), _host()],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                time.sleep(1)
                if tunnel.poll() is not None:
                    raise Failure("codex-tunnel")
            private_write(local / "url", url)
            private_write(local / "expected", target["email"])
            transport.command(["scp", "-q", str(local / "url"), str(local / "expected"), _host() + ":" + macdir + "/"])
            since = int(time.time())
            # A lane waits for the mail file while this process polls the inbox.
            import concurrent.futures
            stop_mail = threading.Event()
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                lane = pool.submit(_try_routes, transport, macdir, target["provider"], target["email"])
                if target["provider"] == "claude":
                    mailbox = pool.submit(transport.mail, since, time.time() + 240, target["email"], stop_mail)
                    while not mailbox.done():
                        if lane.done():
                            try:
                                lane.result()
                            except Failure:
                                stop_mail.set()
                                raise
                        time.sleep(1)
                    try:
                        mail = mailbox.result()
                    except Failure as error:
                        stop_mail.set()
                        try:
                            lane.result()
                        except Failure:
                            pass
                        raise error
                    private_write(local / "mail", mail)
                    transport.command(["scp", "-q", str(local / "mail"), _host() + ":" + macdir + "/mail"])
                lane.result()
            if target["provider"] == "claude":
                transport.command(["scp", "-q", _host() + ":" + macdir + "/code", str(local / "code")])
                code = (local / "code").read_text().strip()
                if not re.fullmatch(r"[A-Za-z0-9_-]{8,4096}", code):
                    raise Failure("callback-code")
                private_write(local / "code", code)
                transport.command(["tmux", "load-buffer", "-b", name, str(local / "code")])
                transport.command(["tmux", "paste-buffer", "-b", name, "-t", name])
                transport.command(["tmux", "send-keys", "-t", name, "Enter"])
            for _ in range(30):
                captured = transport.command(["tmux", "capture-pane", "-pt", name, "-J"])
                if "Login successful." in captured or (target["provider"] == "codex" and "No duplicate across homes. Safe." in captured):
                    if target["provider"] == "claude":
                        try:
                            fresh = json.loads(transport.command([str(root / "bin/cswap"), "list", "--json"], 90))
                        except (Failure, ValueError):
                            raise Failure("verify-usage") from None
                        row = next((item for item in fresh.get("accounts") or []
                                    if item.get("number") == target["number"]), {})
                        if (row.get("usageStatus") != "ok" or
                                str(row.get("email") or "").casefold() != target["email"].casefold()):
                            raise Failure("verify-usage")
                    if target["provider"] == "codex":
                        for _ in range(90):
                            if _codex_verified(target, safe_json(state_path), login_started):
                                return
                            time.sleep(1)
                        raise Failure("verify-usage")
                    return
                time.sleep(1)
            raise Failure("verify")
        finally:
            if tunnel is not None:
                tunnel.terminate()
                try:
                    tunnel.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    tunnel.kill()
            if session:
                run(["tmux", "delete-buffer", "-b", session])
                run(["tmux", "kill-session", "-t", session])
            # The entire directory, including copied secrets, is removed on Mac.
            run(["ssh", _host(), "find " + macdir + " -maxdepth 1 -type f -delete; rmdir " + macdir], timeout=30)
            if mac_locked:
                run(["ssh", _host(), "rmdir /tmp/subswitch-login-keeper-lane.lock"], timeout=30)


def _try_routes(transport: Transport, macdir: str, provider: str, email: str) -> None:
    routes = addons.hook("browser_profiles").get("profile_routes")
    if not callable(routes):
        raise Failure("browser-profiles-unconfigured")
    routes = routes(email, provider)
    for profile, directory in routes:
        transport.command(["ssh", _host(), "open -na 'Google Chrome' --args --profile-directory=" + shlex.quote(directory)])
        try:
            transport.lane(macdir, provider, profile)
            return
        except Failure as error:
            if error.reason in ("mismatch", "needs-owner"):
                raise
    raise Failure("browser-routes")


def update_state(state: dict, target: dict, now: float, failure: str | None) -> None:
    homes = state.setdefault("homes", {})
    row = homes.setdefault(target["home"], {})
    row["attempts"] = int(row.get("attempts") or 0) + 1
    state["attempts"] = int(state.get("attempts") or 0) + 1
    if failure:
        row["failures"] = int(row.get("failures") or 0) + 1
        row["lastFailure"] = failure
        counts = state.setdefault("failuresByReason", {})
        counts[failure] = int(counts.get(failure) or 0) + 1
        row["nextAt"] = now + (86400 if failure == "needs-owner" else
                               600 if failure == "mac-unreachable" else
                               BACKOFF[min(row["failures"] - 1, 3)])
    else:
        row["renewed"] = int(row.get("renewed") or 0) + 1
        state["renewed"] = int(state.get("renewed") or 0) + 1
        row["failures"] = 0
        row["lastFailure"] = None
        row["nextAt"] = now + 600


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".login-keeper-", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump(state, handle, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _epoch(value: str | None) -> float | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def alert_if_needed(target: dict, state: dict, daemon: dict, roster: dict, now: float, path: Path) -> None:
    reset = _epoch(target.get("reset"))
    other_accounts = [a for a in roster.get("accounts") or [] if isinstance(a, dict)
                      and a.get("number") != target.get("number")]
    no_quota = (target.get("status") in ("missing-access-token", "invalid-credential", "expired-access-token")
                and bool(other_accounts)
                and all(a.get("usageStatus") == "ok" and
                        isinstance(((a.get("usage") or {}).get("sevenDay") or {}).get("pct"), (int, float)) and
                        ((a.get("usage") or {}).get("sevenDay") or {})["pct"] >= 100
                        for a in other_accounts))
    if not ((reset is not None and 0 < reset - now <= 21600) or no_quota):
        return
    row = state.setdefault("homes", {}).setdefault(target["home"], {})
    day = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")
    if row.get("alertDay") == day or os.environ.get("SUBSWITCH_TEST_SUITE"):
        return
    row["alertDay"] = day  # durable before sending; no duplicate on crash
    save_state(path, state)
    message = "subswitch login keeper: managed %s home %s still needs login; attempts=%d. Check the login keeper state." % (
        target["provider"], Path(target["home"]).name, int(row.get("attempts") or 0))
    command = addons.hook("browser_profiles").get("notice_command")
    if command:
        run([command, message], timeout=30)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    root = Path(os.environ.get("SUBSWITCH_CONFIG_HOME", "~/.config/subswitch")).expanduser()
    config = safe_json(root / "config.json")
    daemon = safe_json(root / "state.json")
    path = root / "login-keeper-state.json"
    keeper = safe_json(path)
    # Admission needs cached login status and the daemon's auth incidents.
    # A live list would probe every account on each ten-minute keeper tick.
    # The post-login verification below still makes its own live read.
    command = "roster"
    try:
        if args.dry_run:
            # cswap's cached renderer can update its cache. Point it at a
            # private copy so the host dry run never writes in config root.
            with tempfile.TemporaryDirectory(prefix="subswitch-keeper-dry-", dir="/tmp") as tmp:
                for filename in ("config.json", "state.json", "claude-usage-cache.json", "claude-current"):
                    source = root / filename
                    if source.is_file() and not source.is_symlink():
                        destination = Path(tmp) / filename
                        shutil.copyfile(source, destination)
                        destination.chmod(0o600)
                env = dict(os.environ, SUBSWITCH_CONFIG_HOME=tmp, SUBSWITCH_NETWORK_GUARD="1")
                result = subprocess.run([str(ROOT / "bin" / "cswap"), command, "--json"],
                                        env=env, text=True, capture_output=True, timeout=90)
                if result.returncode:
                    raise ValueError("roster")
                roster = json.loads(result.stdout)
        else:
            result = run([str(ROOT / "bin" / "cswap"), command, "--json"], timeout=90)
            if result.returncode:
                raise ValueError("roster")
            roster = json.loads(result.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        print("login-keeper: roster unavailable")
        return 1
    now = time.time()
    targets = account_homes(config, roster, daemon, keeper, now)
    if args.dry_run:
        for target in targets:
            print("%s %s: %s%s" % (target["provider"], target["home"], ",".join(target["reason"]),
                                  " (backoff)" if not due(target, keeper, now) else ""))
        if not targets:
            print("login-keeper: no managed home currently needs login")
        return 0
    if os.environ.get("SUBSWITCH_NETWORK_GUARD") == "1":
        print("login-keeper: offline guard")
        return 75
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root / "login-keeper.lock").open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        active_homes = {target["home"] for target in targets}
        for home, row in (keeper.get("homes") or {}).items():
            if home not in active_homes and isinstance(row, dict) and isinstance(row.get("withoutLoginSince"), (int, float)):
                row["minutesWithoutLogin"] = int(row.get("minutesWithoutLogin") or 0) + max(0, int((now - row.pop("withoutLoginSince")) / 60))
        for target in targets:
            row = keeper.setdefault("homes", {}).setdefault(target["home"], {})
            if row.get("withoutLoginSince") is None and target.get("status") != "ok":
                row["withoutLoginSince"] = now
            if not due(target, keeper, now):
                alert_if_needed(target, keeper, daemon, roster, now, path)
                continue
            try:
                attempt(target, Transport(), ROOT, root / "state.json")
                failure = None
            except Failure as error:
                failure = error.reason
            update_state(keeper, target, now, failure)
            if failure is None and row.get("withoutLoginSince") is not None:
                row["minutesWithoutLogin"] = int(row.get("minutesWithoutLogin") or 0) + int((time.time() - row.pop("withoutLoginSince")) / 60)
            alert_if_needed(target, keeper, daemon, roster, now, path) if failure else None
            save_state(path, keeper)
        save_state(path, keeper)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
