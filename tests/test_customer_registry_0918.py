"""A customer/deal identifier is not a Claude conversation identifier."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest


class CustomerRegistryTests(unittest.TestCase):
    def test_explicit_upsert_does_not_rescan_unrelated_live_processes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'bin').mkdir()
            tmux = root / 'bin/tmux'
            tmux.write_text('#!/bin/sh\nif [ "$1" = list-panes ]; then touch "$HOME/unwanted-scan"; fi\n')
            tmux.chmod(0o700)
            (root / '.local/bin').mkdir(parents=True)
            namesync = root / '.local/bin/forge-namesync'
            namesync.write_text('#!/bin/sh\ntouch "$HOME/unwanted-namesync"\n')
            namesync.chmod(0o700)
            env = dict(os.environ, HOME=str(root), PATH=str(root / 'bin') + ':' + os.environ['PATH'])
            repo = Path(__file__).resolve().parents[1]
            subprocess.run(['bash', str(repo / 'integration/forge/forge-registry-update'), '--upsert',
                            'owned', 'agent', '/work', '123e4567-0fd1-43ec-8ad7-28035954837f'],
                           env=env, check=True, capture_output=True, timeout=10)
            self.assertFalse((root / 'unwanted-scan').exists())
            self.assertFalse((root / 'unwanted-namesync').exists())
            self.assertIn('owned\tagent\t/work\t', (root / '.config/forge/registry.tsv').read_text())

    def test_scan_uses_native_session_receipt_not_positional_deal_uuid(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            proc = root / "proc"
            process = proc / "777"
            process.mkdir(parents=True)
            (root / "bin").mkdir()
            (root / ".claude/sessions").mkdir(parents=True)
            (root / ".config/forge").mkdir(parents=True)
            deal = "11111111-1111-4111-8111-111111111111"
            conversation = "123e4567-0fd1-43ec-8ad7-28035954837f"
            (process / "comm").write_text("claude\n")
            (process / "cmdline").write_bytes(b"claude\0--model\0claude-opus-5\0" + deal.encode() + b"\0")
            (process / "environ").write_bytes(b"")
            fields = ["S"] + ["0"] * 19
            fields[19] = "100"
            (process / "stat").write_text("777 (claude) " + " ".join(fields))
            (proc / "stat").write_text("btime %d\n" % (time.time() - 100))
            receipt = root / ".claude/sessions/777.json"
            receipt.write_text(json.dumps({"pid": 777, "sessionId": conversation,
                                           "startedAt": (time.time() - 10) * 1000}))
            tmux = root / "bin/tmux"
            tmux.write_text("#!/bin/sh\nif [ \"$1\" = list-panes ]; then printf 'customer-a\\tclaude\\t777\\t/work\\n'; fi\n")
            tmux.chmod(0o700)
            repo = Path(__file__).resolve().parents[1]
            env = dict(os.environ, HOME=str(root), FORGE_PROC_ROOT=str(proc),
                       PATH=str(root / "bin") + ":" + os.environ["PATH"])
            result = subprocess.run(["bash", str(repo / "integration/forge/forge-registry-update")],
                                    env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(0, result.returncode, result.stderr)
            registry = (root / ".config/forge/registry.tsv").read_text()
            self.assertIn(conversation, registry)
            self.assertNotIn(deal, registry)
            # Equivalent casing is not a conflict.
            (process / "cmdline").write_bytes(b"claude\0--resume\0" + conversation.encode() + b"\0")
            receipt.write_text(json.dumps({"pid": 777, "sessionId": conversation.upper(),
                                           "startedAt": (time.time() - 10) * 1000}))
            subprocess.run(["bash", str(repo / "integration/forge/forge-registry-update")], env=env,
                           check=True, capture_output=True, timeout=10)
            self.assertIn(conversation, (root / ".config/forge/registry.tsv").read_text())
            # Conflicting explicit/session identities remain unresolved.
            (process / "cmdline").write_bytes(b"claude\0--resume\0" + deal.encode() + b"\0")
            (root / ".config/forge/registry.tsv").write_text(
                "customer-a\tclaude\t/work\t" + deal + "\n"
                "unrelated\tclaude\t/other\t" + conversation + "\n")
            subprocess.run(["bash", str(repo / "integration/forge/forge-registry-update")], env=env,
                           check=True, capture_output=True, timeout=10)
            self.assertEqual("unrelated\tclaude\t/other\t" + conversation + "\n",
                             (root / ".config/forge/registry.tsv").read_text())
            # The scanner itself heals a resolved conflict, including short
            # resume flags; it does not depend on daemon argv parsing.
            for flag in (b"-r", b"--session-id"):
                (process / "cmdline").write_bytes(b"claude\0" + flag + b"\0" + deal.encode() + b"\0")
                subprocess.run(["bash", str(repo / "integration/forge/forge-registry-update")], env=env,
                               check=True, capture_output=True, timeout=10)
                self.assertNotIn("customer-a", (root / ".config/forge/registry.tsv").read_text())
                (process / "cmdline").write_bytes(b"claude\0" + flag + b"\0" + conversation.encode() + b"\0")
                subprocess.run(["bash", str(repo / "integration/forge/forge-registry-update")], env=env,
                               check=True, capture_output=True, timeout=10)
                self.assertIn("customer-a\tclaude\t/work\t" + conversation,
                              (root / ".config/forge/registry.tsv").read_text())
            (process / "cmdline").write_bytes(b"claude\0" + deal.encode() + b"\0")
            # An invalid native receipt plus a positional UUID is no authority.
            receipt.write_text("{}")
            (root / ".config/forge/registry.tsv").write_text("")
            subprocess.run(["bash", str(repo / "integration/forge/forge-registry-update")], env=env,
                           check=True, capture_output=True, timeout=10)
            self.assertEqual("", (root / ".config/forge/registry.tsv").read_text())
            # A PID reused after receipt validation cannot bind the old pane.
            race_dir = root / "race"
            race_dir.mkdir()
            race_updater = race_dir / "forge-registry-update"
            shutil.copyfile(repo / "integration/forge/forge-registry-update", race_updater)
            resolver_source = (repo / "integration/forge/forge-resolve").read_text()
            (race_dir / "forge-resolve").write_text(resolver_source + "\n" +
                "_original_session_id_of = session_id_of\n"
                "def session_id_of(pid):\n"
                "    result = _original_session_id_of(pid)\n"
                "    stat = PROC_ROOT / pid / 'stat'\n"
                "    stat.write_text(stat.read_text().replace('100', '200'))\n"
                "    return result\n")
            receipt.write_text(json.dumps({"pid": 777, "sessionId": conversation,
                                           "startedAt": (time.time() - 10) * 1000}))
            subprocess.run(["bash", str(race_updater)], env=env, check=True,
                           capture_output=True, timeout=10)
            self.assertEqual("", (root / ".config/forge/registry.tsv").read_text())
            # A missing scan helper must not discard an explicit proved upsert.
            isolated = root / "isolated"
            isolated.mkdir()
            updater = isolated / "forge-registry-update"
            shutil.copyfile(repo / "integration/forge/forge-registry-update", updater)
            result = subprocess.run(
                ["bash", str(updater), "--upsert", "explicit", "window", "/work", conversation],
                env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertEqual("explicit\twindow\t/work\t" + conversation + "\n",
                             (root / ".config/forge/registry.tsv").read_text())


if __name__ == "__main__":
    unittest.main()
