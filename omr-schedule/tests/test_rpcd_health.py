import os
import subprocess
import tempfile
import unittest
from pathlib import Path


HOOK = Path(__file__).parents[1] / 'files/usr/share/omr/schedule.d/006-rpcd'


class RpcdHealthTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.directory = Path(scratch.name)
        source = HOOK.read_text()
        for old, new in {
            '/etc/init.d/rpcd': self.directory / 'rpcd',
            '/var/run/omr-rpcd-health': self.directory / 'state',
            '/usr/share/rpcd/ucode/luci': self.directory / 'luci',
            '/proc/uptime': self.directory / 'uptime',
        }.items():
            self.assertIn(old, source)
            source = source.replace(old, str(new))
        (self.directory / 'hook').write_text(source)
        (self.directory / 'luci').touch()
        self.stub('rpcd', 'case "$1" in enabled) test "$ENABLED" = yes;; restart) echo restart >> "$ACTIONS";; esac')
        self.stub('ubus', 'printf "%s\\n" "$OBJECTS"; exit "$BUS_STATUS"')
        self.stub('uci', 'exit 1')
        self.stub('logger', 'exit 0')

    def stub(self, name, body):
        script = self.directory / name
        script.write_text('#!/bin/sh\n' + body + '\n')
        script.chmod(0o755)

    def check(self, objects, seconds=1000, enabled='yes', bus_status=0):
        (self.directory / 'uptime').write_text(f'{seconds}.00 0.00\n')
        env = dict(os.environ, PATH=f'{self.directory}:{os.environ["PATH"]}',
                   OBJECTS=objects, ENABLED=enabled, BUS_STATUS=str(bus_status),
                   ACTIONS=str(self.directory / 'actions'))
        subprocess.run(['sh', self.directory / 'hook'], env=env, check=True)
        log = self.directory / 'actions'
        return log.read_text().splitlines() if log.exists() else []

    def test_missing_rpc_objects_restart_after_two_passes_and_respect_cooldown(self):
        unhealthy = 'service\nnetwork\nsystem'
        self.assertEqual(self.check(unhealthy), [])
        self.assertEqual(self.check(unhealthy, 1060), ['restart'])
        self.assertEqual(self.check(unhealthy, 1300), ['restart'])
        self.assertEqual(self.check(unhealthy, 1360), ['restart', 'restart'])

    def test_health_and_bus_failure_reset_the_sequence(self):
        self.assertEqual(self.check('service\nsession\nuci'), [])
        self.assertEqual(self.check('service\nsession\nuci\nluci'), [])
        self.assertEqual(self.check('service\nsession\nuci'), [])
        self.assertEqual(self.check('service', bus_status=1), [])
        self.assertEqual(self.check('service\nsession\nuci'), [])
        self.assertEqual(self.check('service\nsession\nuci', 1060), ['restart'])

    def test_no_restart_if_bus_or_service_is_disabled(self):
        for seconds in (1000, 1060):
            self.assertEqual(self.check('system', seconds), [])
            self.assertEqual(self.check('service', seconds, enabled='no'), [])

    def test_luci_is_optional_when_not_installed(self):
        (self.directory / 'luci').unlink()
        for seconds in (1000, 1060):
            self.assertEqual(self.check('service\nsession\nuci', seconds), [])
