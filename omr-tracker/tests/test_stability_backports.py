import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
TRACKER = ROOT / "omr-tracker/files/usr/share/omr/lib/common-post-tracking.sh"
SQM = ROOT / "sqm-autorate/files/etc/init.d/sqm-autorate"
TEMPLATE = ROOT / "sqm-autorate/files/usr/share/sqm-autorate/config_template.sh"
INITIALIZE = TRACKER.parents[1] / "post-tracking.d/001-initialize"
DNS_DEFAULTS = ROOT / "openmptcprouter/files/etc/uci-defaults/1940-omr-dns"


def shell_function(file, name):
    return re.search(rf"^{name}\(\) \{{\n.*?^\}}", file.read_text(), re.M | re.S).group()


def run_shell(source, env=None, netns=False):
    runner = ["unshare", "-n", "sh"] if netns else ["sh"]
    result = subprocess.run(runner, text=True, input=source, env=env, capture_output=True)
    if result.returncode:
        raise AssertionError(result.stdout + result.stderr)
    return result.stdout


class StabilityBackportsTest(unittest.TestCase):
    def test_sqm_keeps_unchanged_files_and_prunes_stale_instances(self):
        init = "\n".join(line for line in SQM.read_text().splitlines() if not line.startswith(". "))
        setup = r"""
config_load() { :; }
config_foreach() { "$1" wan1; "$1" wan2; }
config_get() {
    case "$3" in
      enabled|autorate) result=1; [ "$2" != wan2 ] || result=0;;
      download|upload|max_download|max_upload) result=10000;;
      *) result=0;;
    esac
    eval "$1=\$result"
}
_launch_autorate() { echo launch; }
start_service
"""
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            (folder / "config_template.sh").write_bytes(TEMPLATE.read_bytes())
            (folder / "config.stale.sh").touch()
            env = dict(os.environ, SQM_AUTORATE_DIR=work)
            self.assertEqual(run_shell(init + setup, env), "launch\n")
            self.assertFalse((folder / "config.stale.sh").exists())
            self.assertFalse((folder / "config.wan2.sh").exists())
            wan = folder / "config.wan1.sh"
            self.assertIn("global_ping_response_timeout_s=10.0", wan.read_text())
            before = wan.stat()
            self.assertEqual(run_shell(init + setup, env), "launch\n")
            self.assertEqual((wan.stat().st_ino, wan.stat().st_mtime_ns),
                             (before.st_ino, before.st_mtime_ns))

    def test_unbound_flush_commands_and_opt_out(self):
        function = shell_function(TRACKER, "dns_flush")
        with tempfile.TemporaryDirectory() as work:
            log = Path(work) / "control.log"
            executable = Path(work) / "unbound-control"
            executable.write_text('#!/bin/sh\necho "$*" >> "$FLUSH_LOG"\n')
            executable.chmod(0o755)
            env = dict(os.environ, FLUSH_LOG=str(log), PATH=work + ":" + os.environ["PATH"])
            setup = """
pidof() { [ "$RUNNING" = 1 ]; }
uci() { echo "$CONTROL"; }
_log() { echo "$*"; }
"""
            run_shell(setup + function + "\nRUNNING=1 CONTROL=1 dns_flush", env)
            self.assertEqual(log.read_text().splitlines(),
                             ["flush_negative", "flush_bogus", "flush_infra all"])
            run_shell(setup + function + "\nRUNNING=1 CONTROL=0 dns_flush\nRUNNING=0 CONTROL=1 dns_flush", env)
            self.assertEqual(len(log.read_text().splitlines()), 3)

    def test_tracker_does_not_change_resolver_protocol_after_route_changes(self):
        setup = """
OMR_TRACKER_INTERFACE=wan1 OMR_TRACKER_DEVICE=eth1 OMR_TRACKER_DEVICE_IP=192.0.2.2
uci() {
    case "$2:$3" in
      get:network.wan1.metric) echo 1;;
      set:unbound.*|commit:unbound) echo changing-resolver-unexpectedly;;
      show:unbound) echo unbound;;
    esac
}
ip() {
    if [ "$1" = route ]; then echo '192.0.2.0/24 dev eth1'; fi
    if [ "$1" = -6 ]; then echo '2001:db8:1::/64 dev eth1'; fi
}
omr_state_get() { echo 1; }
omr_state_set() { :; }
omr_state_migrate() { :; }
"""
        source = "\n".join(line for line in INITIALIZE.read_text().splitlines() if not line.startswith(". "))
        self.assertEqual(run_shell(setup + source + "\necho complete"), "complete\n")

    def test_upgrade_restores_only_the_managed_ipv4_resolver(self):
        source = DNS_DEFAULTS.read_text().split("# Older trackers", 1)[1]
        source = "# Older trackers" + source.split('[ "$_unbound_restart" = "1" ] && pidof', 1)[0]
        setup = """
_unbound_restart=0
uci() {
    case "$2:$3" in
      get:openmptcprouter.settings.disable_ipv6) echo "$OMR_DISABLE_IPV6";;
      get:unbound.ub_main) echo unbound;;
      get:unbound.ub_main.manual_conf) echo "$UNBOUND_MANUAL";;
      get:unbound.ub_main.protocol) echo "$UNBOUND_PROTOCOL";;
      set:unbound.ub_main.protocol=ip4_only) echo set-ipv4;;
      commit:unbound) echo commit;;
    esac
}
"""
        for ipv6_disabled, manual, protocol, expected in (
            ("1", "0", "mixed", "set-ipv4\ncommit\n1\n"),
            ("1", "0", "default", "set-ipv4\ncommit\n1\n"),
            ("1", "0", "ip4_only", "0\n"),
            ("1", "1", "mixed", "0\n"),
            ("0", "0", "mixed", "0\n"),
        ):
            with self.subTest(ipv6_disabled=ipv6_disabled, manual=manual, protocol=protocol):
                env = dict(os.environ, OMR_DISABLE_IPV6=ipv6_disabled,
                           UNBOUND_MANUAL=manual, UNBOUND_PROTOCOL=protocol)
                self.assertEqual(run_shell(setup + source + 'echo "$_unbound_restart"', env), expected)

    @unittest.skipUnless(os.environ.get("OMR_TEST_NETNS") == "1", "requires isolated network namespace")
    def test_tracker_installs_routes_at_its_own_metric_even_when_mqvpn_pins_the_server(self):
        setup = """
set -e
ip link add wan0 type veth peer name peer0
ip link set wan0 up
ip link set peer0 up
ip addr add 192.0.2.2/24 dev wan0
ip -6 addr add 2001:db8:1::2/64 dev wan0 nodad
ip route add 198.51.100.10 via 192.0.2.1 dev wan0 metric 223
ip -6 route add 2001:db8:2::10 via 2001:db8:1::1 dev wan0 metric 223
OMR_TRACKER_INTERFACE=wan1 OMR_TRACKER_DEVICE=wan0
OMR_TRACKER_DEVICE_GATEWAY=192.0.2.1 OMR_TRACKER_DEVICE_GATEWAY6=2001:db8:1::1
config_get() { disabled=0; }
config_list_foreach() { "$3" "$SERVER" 63; }
_omr_resolve_var() { serverip="$SERVER"; }
_omr_get_multipath_config_var() { multipath_config_route=on; }
_omr_get_interface_device_var() { interface_if=wan0; }
_omr_if_up() { return 0; }
_omr_uci_get_var() {
    case "$2" in
      *.state) interface_current_config=up;;
      *.metric) metric=63;;
      *.defaultgw) default_gw_enabled=0;;
    esac
}
"""
        functions = "\n".join(shell_function(TRACKER, name) for name in
                              ("_set_server_default_route_common", "_set_server_route_common"))
        checks = """
SERVER=198.51.100.10
_set_server_default_route_common server1 false
_set_server_route_common server1 false || :
for metric in 1 63 223; do
    ip route show "$SERVER" metric "$metric" | grep -q 'via 192.0.2.1 dev wan0'
done
SERVER=2001:db8:2::10
_set_server_default_route_common server1 true
_set_server_route_common server1 true || :
for metric in 1 63 223; do
    ip -6 route show "$SERVER" metric "$metric" | grep -q 'via 2001:db8:1::1 dev wan0'
done
echo passed
"""
        self.assertEqual(run_shell(setup + functions + checks, netns=True), "passed\n")
