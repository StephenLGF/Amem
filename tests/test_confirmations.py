from unittest.mock import Mock, patch
import unittest
import test_conflicts
from amem.conflicts import notify
from amem.confirmations import apply_reply, submit

class CallbackTest(unittest.TestCase):
    def setUp(self):
        source = test_conflicts.Admission()
        self.addCleanup(source.doCleanups)
        source.setUp()
        self.fixture = source
        self.repo = source.repo
        source.dispute()
        capture = Mock()
        notify(self.repo, capture)
        self.request = capture.call_args.args[0]
        self.ref = self.request["items"][0]["id"]

    def test_round_trip(self):
        data = dict(id=self.ref, choice="new")
        ack = apply_reply(self.repo, data)
        self.assertEqual(ack, dict(data,ok=True,pending=False))
        self.assertEqual(self.fixture.facts(), {self.fixture.new})
        self.assertEqual(apply_reply(self.repo, data), ack)
        with self.assertRaises(ValueError):
            apply_reply(self.repo, dict(data,choice="old"))

    def test_unregistered_and_invalid(self):
        for result in [dict(id=self.fixture.case,choice="new"),dict(id=self.ref,choice="other"),
                       dict(id=self.ref,choice="old",target="override")]:
            with self.assertRaises(ValueError):
                apply_reply(self.repo, result)
        self.assertEqual(self.fixture.facts(), {self.fixture.old})

    def test_invalid_receipt(self):
        with patch("amem.confirmations.subprocess.run") as run:
            run.return_value.stdout = '{"ok":true,"accepted":1,"dry_run":true}'
            with self.assertRaises(RuntimeError):
                submit(self.request)
            submit(self.request, dry_run=True)
