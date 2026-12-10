"""Exercise proxy firewall transitions with mocked fw4, UCI and dnsmasq."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SOURCES = {
    "xray": ROOT / "xray-core/files/etc/init.d/xray",
    "v2ray": ROOT / "v2ray-core/files/etc/init.d/v2ray",
    "rust": ROOT / "shadowsocks-rust/files/shadowsocks-rust.init-nft",
}
SHELL = shutil.which("sh")


def shell_function(source, name):
    start = source.index(name + "() {")
    end = source.index("\n}\n", start) + len("\n}\n")
    return source[start:end].replace("/etc/init.d/dnsmasq", '"$MOCK_DNSMASQ"')


@unittest.skipUnless(SHELL, "POSIX shell unavailable")
class RehydrationTests(unittest.TestCase):
    def run_script(self, source, body, dhcp="", fw_rc=0, dns_rc=0):
        with tempfile.TemporaryDirectory() as temp:
            temp = Path(temp)
            log = temp / "events"
            mock = temp / "dnsmasq"
            mock.write_text('#!/bin/sh\nprintf "dns:%s\\n" "$*" >> "$EVENTS"\nexit "$DNS_RC"\n')
            mock.chmod(0o755)
            env = dict(os.environ, EVENTS=log.as_posix(), MOCK_DNSMASQ=mock.as_posix(),
                       UCI_DHCP=dhcp, FW_RC=str(fw_rc), DNS_RC=str(dns_rc),
                       TEST_DIR=temp.as_posix())
            harness = r'''
fw4() { printf 'fw:%s\n' "$*" >> "$EVENTS"; return "$FW_RC"; }
uci() { case "$*" in *'show dhcp'*) printf '%s\n' "$UCI_DHCP";; *'.main.enabled'*) printf '1\n';; esac; }
logger() { printf 'logger:%s\n' "$*" >> "$EVENTS"; }
conntrack() { printf 'conntrack\n' >> "$EVENTS"; }
nft() { printf '%s\n' "$NFT_RULES"; }
NAME=test
''' + shell_function(source, "_proxy_fw4_restart") + "\n" + body
            result = subprocess.run([SHELL, "-c", harness], env=env, text=True,
                                    capture_output=True, timeout=15)
            return result.returncode, log.read_text().splitlines() if log.exists() else [], result.stderr

    def test_restart_reloads_only_for_domains_and_preserves_failure(self):
        cases = [
            ("", 0, 0, ["fw:-q restart"]),
            ("dhcp.example=ipset\ndhcp.example.domain='example.test'", 0, 0,
             ["fw:-q restart", "dns:reload"]),
            ("dhcp.example=ipset\ndhcp.example.domain=''", 0, 0, ["fw:-q restart"]),
            ("dhcp.other=dnsmasq\ndhcp.other.domain='example.test'", 0, 0,
             ["fw:-q restart"]),
            ("dhcp.example=ipset\ndhcp.example.domain='example.test'", 7, 0,
             ["fw:-q restart"]),
        ]
        for name, path in SOURCES.items():
            source = path.read_text(encoding="utf-8")
            for dhcp, fw_rc, dns_rc, events in cases:
                with self.subTest(package=name, dhcp=dhcp, fw_rc=fw_rc):
                    rc, actual, err = self.run_script(source, "_proxy_fw4_restart\nexit $?", dhcp, fw_rc, dns_rc)
                    self.assertEqual((rc, actual), (fw_rc, events), err)

    def test_dns_reload_failure_is_logged_not_reported_as_firewall_failure(self):
        dhcp = "dhcp.cfg1=ipset\ndhcp.cfg1.domain='example.test'"
        for name, path in SOURCES.items():
            with self.subTest(package=name):
                rc, events, err = self.run_script(path.read_text(encoding="utf-8"),
                                                  "_proxy_fw4_restart\nexit $?", dhcp, dns_rc=1)
                self.assertEqual(rc, 0, err)
                self.assertEqual(events[:2], ["fw:-q restart", "dns:reload"])
                self.assertTrue(events[2].startswith("logger:"))

    def test_xray_and_v2ray_actual_transitions_and_steady_state(self):
        dhcp = "dhcp.cfg1=ipset\ndhcp.cfg1.domain='example.test'"
        for name, variable, marker in (("xray", "xrrules_nft", "xr"), ("v2ray", "v2rrules_nft", "v2r")):
            source = SOURCES[name].read_text(encoding="utf-8")
            funcs = shell_function(source, "rules_up") + shell_function(source, "rules_down")
            for operation, setup, expected in (
                ("rules_up", 'touch "$TEST_DIR/rules.down"', ["fw:-q restart", "dns:reload", "conntrack"]),
                ("rules_down", 'touch "$TEST_DIR/rules"', ["fw:-q restart", "dns:reload"]),
                ("rules_up", 'touch "$TEST_DIR/rules"', []),
            ):
                with self.subTest(package=name, operation=operation, setup=setup):
                    body = funcs + f'\n{variable}="$TEST_DIR/rules"\nNFT_RULES="goto {marker}_rules_pre_src_tcp"\n' + setup + f"\n{operation}\nexit $?\n"
                    rc, events, err = self.run_script(source, body, dhcp)
                    self.assertEqual((rc, events), (0, expected), err)
            for operation, setup in (("rules_up", 'touch "$TEST_DIR/rules.down"'),
                                     ("rules_down", 'touch "$TEST_DIR/rules"')):
                with self.subTest(package=name, operation=operation, fw_failure=True):
                    body = funcs + f'\n{variable}="$TEST_DIR/rules"\n' + setup + f"\n{operation}\nexit $?\n"
                    rc, events, err = self.run_script(source, body, dhcp, fw_rc=7)
                    self.assertEqual((rc, events), (7, ["fw:-q restart"]), err)

    def test_rust_generated_rules_restart_only_on_change_and_propagate_failure(self):
        source = SOURCES["rust"].read_text(encoding="utf-8")
        generator = shell_function(source, "ss_rules_nft_gen").replace(
            'local tmp="/tmp/ssrrules"', 'local tmp="$TEST_DIR/ssrrules"')
        functions = generator + shell_function(source, "ss_rules")
        setup = r'''
config_get() { case "$1" in cfgtype) cfgtype=ss_rules;; server) server=s1;; esac; }
config_load() { :; }
config_foreach() { case "$1" in ss_redir_ports) min_ss_redir_ports=1000; max_ss_redir_ports=1000; ss_redir_tcp_ports=1000;; esac; }
validate_ss_rules_section() { [ "$2" = ss_validate_mklocal ] && printf 'disabled=0\nredir_tcp=all\nredir_udp=all\n'; return 0; }
json_init() { :; }
json_add_string() { :; }
json_dump() { printf '{}\n'; }
utpl() { printf 'generated nft rules\n'; }
ss_rules_nft_reset() { printf 'reset\n' >> "$EVENTS"; }
ssrules_uc="$TEST_DIR/template"; ssrules_nft="$TEST_DIR/rules"
printf 'template\n' > "$ssrules_uc"
'''
        dhcp = "dhcp.cfg1=ipset\ndhcp.cfg1.domain='example.test'"
        for fw_rc, expected_rc, expected in (
            (0, 0, ["fw:-q restart", "dns:reload"]),
            (7, 1, ["fw:-q restart"]),
        ):
            with self.subTest(fw_rc=fw_rc):
                body = functions + setup + "\nss_rules || exit $?\nss_rules\nexit $?\n"
                rc, events, err = self.run_script(source, body, dhcp, fw_rc)
                self.assertEqual((rc, events), (expected_rc, expected), err)

        # A failed firewall replacement restores the old include and permits
        # the same new rules to be attempted again on the next invocation.
        body = (functions + setup + r'''
printf 'old rules\n' > "$ssrules_nft"
ss_rules && exit 99
[ "$(cat "$ssrules_nft")" = 'old rules' ] || exit 98
FW_RC=0
ss_rules
exit $?
''')
        rc, events, err = self.run_script(source, body, dhcp, fw_rc=7)
        self.assertEqual((rc, events), (0, ["fw:-q restart", "fw:-q restart", "dns:reload"]), err)


if __name__ == "__main__":
    unittest.main()
