"""Exercise the real tracker hook and CLI with local command/API fixtures."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
HOOK = ROOT / 'omr-tracker/files/usr/share/omr/post-tracking.d/007-mqvpn-dscp'
CLI = ROOT / 'mqvpn/files/usr/bin/mqvpn-path'
STUB = r'''#!/usr/bin/env python3
import json, os, subprocess, sys
from pathlib import Path
name = Path(sys.argv[0]).name
args = sys.argv[1:]
state_path = Path(os.environ['TEST_STATE'])
state = json.loads(state_path.read_text())
if name == 'uci':
    state['uci'].append(args)
    state_path.write_text(json.dumps(state))
    if args[-1] == 'network':
        print('network.pin=dscp_pin')
    elif args[-1] == 'network.pin.upload_interface': print('wan1')
    elif args[-1] == 'network.pin.dscp': print('ef')
    elif args[-1] == 'mqvpn.settings.enable': print('1')
    elif args[-1].endswith('.multipath'): print('master')
    elif args[-1].endswith('.vpn'): print('0')
    else: sys.exit(1)
elif name == 'pidof': print(os.environ['TEST_PID'])
elif name == 'nc':
    req = json.load(sys.stdin)
    cmd = req['cmd']
    ok = not (cmd == 'set_path_dscp_mask' and os.environ.get('FAIL_DSCP') == '1')
    state['calls'].append(req)
    if ok and cmd == 'add_path': state['mask'] = 0
    if ok and cmd == 'remove_path': state['mask'] = None
    if ok and cmd == 'set_path_dscp_mask': state['mask'] = req['mask']
    state_path.write_text(json.dumps(state))
    if ok and cmd == 'set_path_dscp_mask' and os.environ.get('RECREATE_DURING_SET') == '1':
        subprocess.run(['mqvpn-path', 'add', req['iface']], check=True, stdout=subprocess.DEVNULL)
    print(json.dumps({'ok': ok}, separators=(',', ':')))
elif name == 'jsonfilter':
    try: print('true' if json.load(sys.stdin)['ok'] else 'false')
    except Exception: sys.exit(1)
elif name == 'logger': pass
'''


class DscpLifecycle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.bin = root / 'bin'
        self.bin.mkdir()
        for name in ('uci', 'pidof', 'nc', 'jsonfilter', 'logger'):
            path = self.bin / name
            path.write_text(STUB)
            path.chmod(0o755)
        (self.bin / 'mqvpn-path').symlink_to(CLI)
        self.state = root / 'state.json'
        self.state.write_text(json.dumps({'calls': [], 'uci': [], 'mask': 0}))
        self.daemons = []
        self.env = dict(os.environ, PATH=str(self.bin) + ':' + os.environ['PATH'],
                        TEST_STATE=str(self.state), OMR_MQVPN_STATE_DIR=str(root / 'runtime'),
                        OMR_TRACKER_DEVICE='eth1', OMR_TRACKER_INTERFACE='wan1',
                        OMR_TRACKER_STATUS='OK')
        self.restart()

    def tearDown(self):
        for daemon in self.daemons:
            daemon.terminate()
            daemon.wait()
        self.tmp.cleanup()

    def restart(self):
        daemon = subprocess.Popen(['sleep', '300'])
        self.daemons.append(daemon)
        self.env['TEST_PID'] = str(daemon.pid)

    def run_hook(self, **extra):
        env = dict(self.env, **extra)
        result = subprocess.run(['sh', '-c', '_log() { :; }; . "$1"', 'test', str(HOOK)],
                                env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def cli(self, *args):
        result = subprocess.run(['sh', str(CLI), *args], env=self.env,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def read(self):
        return json.loads(self.state.read_text())

    def dscp_calls(self):
        return [x for x in self.read()['calls'] if x['cmd'] == 'set_path_dscp_mask']

    def test_recreated_path_and_daemon_reapply_without_periodic_spam(self):
        self.run_hook()
        self.assertEqual(self.read()['mask'], 1 << 46)
        self.run_hook()
        self.assertEqual(len(self.dscp_calls()), 1)
        self.cli('remove', 'eth1')
        self.cli('add', 'eth1')
        self.assertEqual(self.read()['mask'], 0)
        self.run_hook()
        self.run_hook()
        self.assertEqual(self.read()['mask'], 1 << 46)
        self.assertEqual(len(self.dscp_calls()), 2)
        self.restart()
        self.run_hook()
        self.run_hook()
        self.assertEqual(len(self.dscp_calls()), 3)
        self.assertFalse(any('set' in args or 'commit' in args for args in self.read()['uci']))

    def test_failed_write_is_retried(self):
        self.run_hook(FAIL_DSCP='1')
        self.assertEqual(self.read()['mask'], 0)
        self.run_hook()
        self.run_hook()
        self.assertEqual(self.read()['mask'], 1 << 46)
        self.assertEqual(len(self.dscp_calls()), 2)

    def test_recreation_during_set_invalidates_late_cache_write(self):
        self.run_hook(RECREATE_DURING_SET='1')
        self.assertEqual(self.read()['mask'], 0)
        self.run_hook()
        self.run_hook()
        self.assertEqual(self.read()['mask'], 1 << 46)
        self.assertEqual(len(self.dscp_calls()), 2)


if __name__ == '__main__':
    unittest.main()
