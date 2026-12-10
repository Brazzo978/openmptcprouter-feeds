"""Exercise the init helpers using regular temporary files and a fake bpftool."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

INIT = Path(__file__).resolve().parents[1] / 'files/etc/init.d/mptcp'
FAKE = r'''#!/usr/bin/env python3
import os, pathlib, sys
a = sys.argv[1:]
with open(os.environ['CALLS'], 'a') as f: f.write(' '.join(a) + '\n')
if a[:2] != ['struct_ops', 'register']:
    sys.exit(5)
if os.environ.get('FAIL_REGISTER') == '1':
    if os.environ.get('PARTIAL') == '1': (pathlib.Path(a[3]) / 'partial').touch()
    sys.exit(1)
if os.environ.get('NO_PIN') != '1':
    name = pathlib.Path(a[2]).stem.removeprefix('mptcp_bpf_')
    (pathlib.Path(a[3]) / name).write_text('pinned link')
if os.environ.get('NO_AVAILABLE') != '1':
    name = pathlib.Path(a[2]).stem.removeprefix('mptcp_')
    pathlib.Path(os.environ['AVAILABLE']).write_text('default ' + name + '\n')
'''


class SchedulerLifecycle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.base = root / 'bpf/mptcp'
        self.base.mkdir(parents=True)
        self.objects = root / 'objects'
        self.objects.mkdir()
        self.available = root / 'available'
        self.available.write_text('default\n')
        self.state = root / 'run/mptcp-bpf-scheduler'
        self.state.parent.mkdir()
        self.calls = root / 'calls'
        bindir = root / 'bin'
        bindir.mkdir()
        tool = bindir / 'bpftool'
        tool.write_text(FAKE)
        tool.chmod(0o755)
        logger = bindir / 'logger'
        logger.write_text('#!/bin/sh\nexit 0\n')
        logger.chmod(0o755)
        script = INIT.read_text()
        script = script.replace('. /usr/lib/unbound/iptools.sh', ':')
        script = script.replace('. /lib/functions/network.sh', ':')
        script = script.replace('/sys/fs/bpf/mptcp', str(self.base))
        script = script.replace('/var/run/mptcp-bpf-scheduler', str(self.state))
        script = script.replace('/usr/share/bpf/scheduler', str(self.objects))
        script = script.replace('/proc/sys/net/mptcp/available_schedulers', str(self.available))
        self.script = root / 'mptcp.sh'
        self.script.write_text(script)
        self.env = dict(os.environ, PATH=str(bindir) + ':' + os.environ['PATH'],
                        CALLS=str(self.calls), AVAILABLE=str(self.available))
        self.object('bpf_dscp', 'version one')
        self.object('bpf_red', 'another object')

    def tearDown(self): self.tmp.cleanup()
    def object(self, name, content): (self.objects / ('mptcp_' + name + '.o')).write_text(content)
    def run_helper(self, sched='bpf_dscp', prev='default', **extra):
        env = dict(self.env, **extra)
        return subprocess.run(['sh', '-c', '. "$1"; _mptcp_bpf_scheduler "$2" "$3"',
                               'test', str(self.script), sched, prev], env=env,
                              capture_output=True, text=True, timeout=5)
    def count(self): return len(self.calls.read_text().splitlines()) if self.calls.exists() else 0
    def pins(self): return self.base / 'omr-managed'

    def test_same_object_preserved_upgrade_and_missing_pin_recovered(self):
        self.assertEqual(self.run_helper().returncode, 0)
        first = self.state.read_text()
        self.assertTrue((self.pins() / 'dscp').exists())
        self.assertEqual(self.run_helper(prev='bpf_dscp').returncode, 0)
        self.assertEqual(self.count(), 1)
        self.object('bpf_dscp', 'version two')
        self.assertEqual(self.run_helper(prev='bpf_dscp').returncode, 0)
        self.assertNotEqual(first, self.state.read_text())
        self.assertEqual(self.count(), 2)
        (self.pins() / 'dscp').unlink()
        self.assertEqual(self.run_helper(prev='bpf_dscp').returncode, 0)
        self.assertTrue((self.pins() / 'dscp').exists())
        self.assertEqual(self.count(), 3)

    def test_failure_does_not_stamp_existing_kernel_name_and_retries(self):
        self.available.write_text('default bpf_dscp\n')
        self.assertNotEqual(self.run_helper(FAIL_REGISTER='1', PARTIAL='1').returncode, 0)
        self.assertFalse(self.state.exists())
        self.assertFalse((self.pins() / 'partial').exists())
        self.assertEqual(self.run_helper().returncode, 0)
        self.assertEqual(self.count(), 2)
        self.assertTrue(self.state.exists())

    def test_missing_pin_or_kernel_registration_is_not_acknowledged(self):
        for extra in ({'NO_PIN': '1'}, {'NO_AVAILABLE': '1'}):
            self.available.write_text('default\n')
            self.assertNotEqual(self.run_helper(**extra).returncode, 0)
            self.assertFalse(self.state.exists())

    def test_missing_kernel_scheduler_recovers_and_stop_cleans_only_managed(self):
        (self.base / 'other_owner').touch()
        self.assertEqual(self.run_helper().returncode, 0)
        self.available.write_text('default\n')
        self.assertEqual(self.run_helper(prev='bpf_dscp').returncode, 0)
        self.assertEqual(self.count(), 2)
        result = subprocess.run(['sh', '-c', '. "$1"; stop_service', 'test', str(self.script)],
                                env=self.env, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.state.exists())
        self.assertFalse((self.pins() / 'dscp').exists())
        self.assertTrue((self.base / 'other_owner').exists())

    def test_switch_only_cleans_owned_and_known_legacy_pins(self):
        (self.base / 'other_owner').touch()
        (self.base / 'dscp').touch()
        (self.base / 'red').touch()
        self.assertEqual(self.run_helper().returncode, 0)
        self.assertFalse((self.base / 'dscp').exists())
        self.assertTrue((self.base / 'red').exists())
        self.assertNotEqual(self.run_helper('bpf_red', 'bpf_dscp').returncode, 0)
        self.assertTrue((self.pins() / 'dscp').exists())
        self.assertTrue((self.base / 'red').exists())
        (self.base / 'red').unlink()
        self.assertEqual(self.run_helper('bpf_red', 'bpf_dscp').returncode, 0)
        self.assertTrue((self.base / 'other_owner').exists())
        self.assertFalse((self.base / 'red').exists())
        self.assertTrue((self.pins() / 'red').exists())
        self.assertFalse((self.pins() / 'dscp').exists())
        self.assertEqual(self.run_helper('default', 'bpf_red').returncode, 0)
        self.assertFalse(self.state.exists())
        self.assertTrue((self.base / 'other_owner').exists())


if __name__ == '__main__': unittest.main()
