import io
import os
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace as N
from unittest.mock import Mock, patch

import oci
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

import diagnostics as diag
import recovery
from test_recovery import request, page, reply


class DiagnosticTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        cls.pub = cls.key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()

    def setUp(self):
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(patch.dict(os.environ, OCI_DIAGNOSTIC_PUBLIC_KEY=self.pub))
        self.client = Mock()
        self.client.list_work_requests.return_value = page(request())
        self.errors = self.client.list_work_request_errors

    def confirm(self):
        return recovery.confirm(self.client, "test", recovery.from_response(9, reply()),
                                "vm-secret", name="test-arm")

    def test_pages_only_decrypt_locally(self):
        self.errors.side_effect = [
            page(N(code="InternalError", message="secret text"), more="cursor"),
            page(N(code="secret code\n::warning::bad", message="secret detail"))]
        self.assertEqual(self.confirm(), "FAILED")
        text = self.output.getvalue()
        self.assertNotIn("secret", text)
        self.assertIn("InternalError", text)
        self.assertIn("Other", text)
        self.assertEqual(self.errors.call_args.args, ("work-secret",))
        self.assertEqual(self.errors.call_args.kwargs, {"page": "cursor"})
        reports = [diag.decrypt(self.key, row[len(diag.MARKER):])
                   for row in text.splitlines() if row.startswith(diag.MARKER)]
        self.assertEqual([r["message"] for r in reports], ["secret text", "secret detail"])
        self.assertEqual(reports[0]["work_request_id"], "work-secret")
        self.assertEqual(reports[0]["instance_id"], "vm-secret")
        self.assertEqual(reports[0]["generation"], 9)

    def test_no_diagnostic_on_unmatched_or_nonterminal(self):
        for wr in (request(finished=None), request(key="unrelated"), request(dest="other"),
                   request(status="SUCCEEDED"), request(status="IN_PROGRESS")):
            self.client.list_work_requests.return_value = page(wr)
            self.assertNotEqual(self.confirm(), "FAILED")
        self.errors.assert_not_called()

    def test_detail_access_or_transport_failure_cannot_change_proven_status(self):
        for err in (oci.exceptions.ServiceError(404, "unknown", {}, "secret"), TimeoutError("secret")):
            self.errors.side_effect = err
            self.assertEqual(self.confirm(), "FAILED")
        self.assertNotIn("secret", self.output.getvalue())
        self.errors.side_effect = oci.exceptions.ServiceError(429, "limited", {}, "secret")
        with self.assertRaises(oci.exceptions.ServiceError):
            self.confirm()

    def test_bad_key_never_falls_back_to_plaintext(self):
        self.errors.return_value = page(N(code="secret", message="secret detail"))
        with patch.dict(os.environ, OCI_DIAGNOSTIC_PUBLIC_KEY="bad key"):
            self.assertEqual(self.confirm(), "FAILED")
        self.assertNotIn("secret", self.output.getvalue())
