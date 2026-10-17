"""Run: python3 -I test_gate.py (from this directory's parent: python3 -I sudo-approval-gate/test_gate.py)."""

import importlib.util
import pathlib
import sys

spec = importlib.util.spec_from_file_location(
    "gate", pathlib.Path(__file__).with_name("__init__.py")
)
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)

ASK = [
    ("terminal", {"command": "sudo -n true"}),
    ("terminal", {"command": "apt list --upgradable && sudo apt-get update"}),
    ("terminal", {"command": "bash -c 'sudo systemctl restart lightdm'"}),
    ("terminal", {"command": "/usr/bin/sudo -n true"}),
    ("terminal", {"command": "pkexec true"}),
    ("terminal", {"command": "su -c true root"}),
    ("execute_code", {"code": "import subprocess; subprocess.run(['sudo', 'true'])"}),
    ("process_manage", {"action": "write", "data": "sudo -n true\n"}),
]
PASS = [
    ("terminal", {"command": "echo hello"}),
    ("terminal", {"command": "systemctl --user status hermes-gateway"}),
    ("terminal", {"command": "cat ~/.config/sudo-notes/pseudo.txt | wc -l"}),
    ("terminal", {"command": "ls /usr/share/doc/sudo-ldap"}),
    ("execute_code", {"code": "print('subtotal')"}),
    ("read_file", {"path": "/etc/sudoers"}),
]
fail = 0
for tool, args in ASK:
    r = gate.check(tool, args)
    if not (
        r
        and r["action"] == "approve"
        and r["rule_key"].startswith("sudo-approval-gate:")
    ):
        print("FAIL should ask:", tool, args)
        fail += 1
for tool, args in PASS:
    if gate.check(tool, args) is not None:
        print("FAIL should pass:", tool, args)
        fail += 1
a = gate.check("terminal", {"command": "sudo -n true"})["rule_key"]
b = gate.check("terminal", {"command": "sudo -n false"})["rule_key"]
if a == b:
    print("FAIL rule_key must differ per command")
    fail += 1
fake_deny = lambda text: "*sudo*passwd*" if "passwd" in text else None
r = gate.check("terminal", {"command": "sudo passwd sp00f"}, deny_rule=fake_deny)
if not (r and r["action"] == "block" and "*sudo*passwd*" in r["message"]):
    print("FAIL deny match must block, got", r)
    fail += 1
r = gate.check("terminal", {"command": "sudo -n true"}, deny_rule=fake_deny)
if not (r and r["action"] == "approve"):
    print("FAIL non-matching sudo must still ask, got", r)
    fail += 1
r = gate.check("terminal", {"command": "echo passwd"}, deny_rule=fake_deny)
if r is not None:
    print("FAIL a plain command must pass even if it names a denied word, got", r)
    fail += 1
print(f"{len(ASK) + len(PASS) + 4} cases, {fail} failures")
sys.exit(1 if fail else 0)
