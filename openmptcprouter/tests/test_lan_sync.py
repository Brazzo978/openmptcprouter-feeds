"""Run actual LAN synchronization functions with isolated UCI/API fixtures.

Linux Python 3; exercises Bash and Dash, never touches live network/configuration.
"""
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import unittest

INIT = Path(__file__).resolve().parents[1] / 'files/etc/init.d/openmptcprouter-vps'


def extract(name):
    return re.search(r'^' + name + r'\(\) \{\n.*?^\}', INIT.read_text(), re.M | re.S).group()


class LanSyncTests(unittest.TestCase):
    def check_payload(self, interfaces, expected, *, zone='lan', current=None):
        for shell in ('bash', 'dash'):
            with self.subTest(shell=shell), tempfile.TemporaryDirectory() as td:
                capture = Path(td) / 'request.json'
                cases = {'firewall.zone_lan.network': zone}
                for name, (address, netmask) in interfaces.items():
                    cases['network.' + name + '.ipaddr'] = address
                    cases['network.' + name + '.netmask'] = netmask
                uci = 'uci() { case "$3" in\n'
                for key, value in cases.items():
                    uci += shlex.quote(key) + ') printf "%s\\n" ' + shlex.quote(value) + ';;\n'
                uci += '*) return 1;; esac; }\n'
                # jsonfilter's array rendering is the value consumed by the
                # production setter; all API calls are captured locally.
                stored = current if current is not None else ['192.168.100.1/255.255.255.0']
                rendering = json.dumps(stored)
                script = uci + '\n' + extract('_get_lan_ip') + '\n' + extract('_set_lan_ip')
                script += '\njsonfilter() { printf "%s\\n" ' + shlex.quote(rendering) + '; }\n'
                script += '_set_json() { printf "%s\\n" "$2" > "$CAPTURE"; printf "%s\\n" \'{"result":"done"}\'; }\n'
                script += 'lanips=""; vps_config=fixture\n'
                script += '\n'.join('_get_lan_ip ' + shlex.quote(name) for name in interfaces)
                script += '\nprintf "[%s]\\n" "$lanips"\n_set_lan_ip\n'
                result = subprocess.run([shell, '-c', script], env=dict(os.environ, CAPTURE=str(capture)), capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), expected)
                for prefix in expected:
                    ipaddress.IPv4Network(prefix, strict=False)
                if expected and stored != expected:
                    self.assertEqual(json.loads(capture.read_text()), {'lanips': expected})
                else:
                    self.assertFalse(capture.exists())

    def test_cidr_with_retained_mask(self):
        self.check_payload({'lan': ('10.1.1.1/23', '255.255.254.0')}, ['10.1.1.1/23'])

    def test_cidr_without_mask(self):
        self.check_payload({'lan': ('10.1.1.1/23', '')}, ['10.1.1.1/23'])

    def test_cidr_takes_precedence_over_stale_mask(self):
        self.check_payload({'lan': ('10.1.1.1/23', '255.255.255.0')}, ['10.1.1.1/23'])

    def test_legacy_ip_and_dotted_mask(self):
        self.check_payload({'lan': ('192.168.100.1', '255.255.255.0')}, ['192.168.100.1/255.255.255.0'])

    def test_legacy_ip_and_numeric_mask(self):
        self.check_payload({'lan': ('10.1.1.1', '23')}, ['10.1.1.1/23'])

    def test_multiple_cidr_addresses(self):
        self.check_payload({'lan': ('10.1.1.1/23 172.16.4.1/24', '')}, ['10.1.1.1/23', '172.16.4.1/24'])

    def test_multiple_mixed_addresses(self):
        self.check_payload({'lan': ('10.1.1.1/23 192.168.8.1', '255.255.255.0')}, ['10.1.1.1/23', '192.168.8.1/255.255.255.0'])

    def test_multiple_lan_interfaces(self):
        self.check_payload({'lan': ('10.1.1.1/23', ''), 'guest': ('172.16.4.1', '255.255.255.0')}, ['10.1.1.1/23', '172.16.4.1/255.255.255.0'], zone='lan guest')

    def test_wan_not_advertised(self):
        self.check_payload({'wan': ('198.51.100.2/24', '')}, [])

    def test_zone_membership_is_exact(self):
        self.check_payload({'lan': ('10.1.1.1/23', '')}, [], zone='otherlan')

    def test_empty_address_not_advertised(self):
        self.check_payload({'lan': ('', '255.255.255.0')}, [])

    def test_ipv6_is_not_sent_to_ipv4_lan_api(self):
        self.check_payload({'lan': ('fd00::1/64 10.1.1.1/23', '')}, ['10.1.1.1/23'])

    def test_unchanged_prefix_does_not_post(self):
        self.check_payload({'lan': ('10.1.1.1/23', '')}, ['10.1.1.1/23'], current=['10.1.1.1/23'])

    def test_changed_prefix_posts_new_lan(self):
        self.check_payload({'lan': ('10.1.1.1/23', '')}, ['10.1.1.1/23'], current=['192.168.100.1/255.255.255.0'])

    def test_slash23_network_is_normalized_without_losing_half(self):
        self.assertEqual(str(ipaddress.IPv4Network('10.1.1.1/23', strict=False)), '10.1.0.0/23')


if __name__ == '__main__':
    unittest.main(verbosity=2)
