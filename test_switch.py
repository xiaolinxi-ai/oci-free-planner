"""The runner must see a fresh, authoritative response before it can launch."""
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock
from oci._vendor.requests import exceptions

from workflow_switch import WorkflowSwitch, SwitchReadError


def reply(code=200, state="active", tag='W/"v1"', path=".github/workflows/provision.yml"):
    return SimpleNamespace(status_code=code, headers={"ETag":tag} if tag else {},
                           json=Mock(return_value={"state":state, "path":path}))


class SwitchChecks(TestCase):
    def setUp(self):
        self.switch = WorkflowSwitch("owner/name", "test-only")
        self.addCleanup(self.switch.session.close)
        self.get = self.switch.session.get = Mock()

    def test_304_requires_confirmed_active_state_and_disable_wins(self):
        self.get.side_effect = [reply(), reply(304), reply(state="disabled_manually"), reply(304)]
        self.assertTrue(self.switch.active())
        self.assertTrue(self.switch.active())
        self.assertTrue(self.switch.unchanged)
        self.assertEqual(self.get.call_args.kwargs["headers"], {"If-None-Match":'W/"v1"'})
        self.assertFalse(self.switch.active())
        with self.assertRaises(SwitchReadError):
            self.switch.active()
        self.assertEqual(self.get.call_count, 4)
        self.assertEqual(self.get.call_args.kwargs["headers"], {})

    def test_no_redirect_or_unverified_response_can_enable(self):
        for result in [reply(302), reply(500), reply(path="other"), reply(304)]:
            self.get.return_value = result
            with self.assertRaises(SwitchReadError):
                self.switch.active()
            self.assertFalse(self.get.call_args.kwargs["allow_redirects"])
        self.get.return_value = reply()
        self.get.return_value.json.side_effect = ValueError()
        with self.assertRaises(SwitchReadError):
            self.switch.active()

    def test_error_never_reuses_old_state(self):
        self.get.side_effect = [reply(), exceptions.ReadTimeout(), reply(304)]
        self.assertTrue(self.switch.active())
        with self.assertRaises(exceptions.ReadTimeout):
            self.switch.active()
        with self.assertRaises(SwitchReadError):
            self.switch.active()

    def test_fallback_until_valid_304(self):
        self.get.side_effect = [reply(tag=None), reply(), reply(tag='"different"'), reply(304)]
        for floor in [5, 5, 5, 0]:
            self.assertTrue(self.switch.active())
            self.assertEqual(self.switch.floor, floor)

    def test_auth_and_throttling_errors_stop_the_batch(self):
        for code in (401,403,404,429):
            self.get.return_value = reply(code)
            with self.assertRaisesRegex(RuntimeError, str(code)):
                self.switch.active()
