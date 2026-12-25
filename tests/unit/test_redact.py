"""Unit tests for kelva.core.redact."""

from __future__ import annotations

import unittest

from kelva.core.models import EXIT_BLOCK_OR_PROTOCOL, KelvaError
from kelva.core.redact import assert_no_private_leak, find_private_leaks, redact_text, redact_value


class RedactTests(unittest.TestCase):
    def test_detects_local_paths_and_tokens_without_echoing(self) -> None:
        secret = "ghp_" + "A1b2C3d4E5f6G7h8I9j0"
        sample = f"path=/Users/alice/work/repo token={secret} win=C:\\Users\\bob\\cfg"
        rules = find_private_leaks(sample)
        self.assertIn("unix_users_path", rules)
        self.assertIn("windows_abs_path", rules)
        self.assertIn("github_token", rules)
        with self.assertRaises(KelvaError) as ctx:
            assert_no_private_leak(sample, context="unit_test")
        self.assertEqual(ctx.exception.code, "MF_PRIVACY_LEAK")
        self.assertEqual(ctx.exception.exit_code, EXIT_BLOCK_OR_PROTOCOL)
        self.assertNotIn(secret, ctx.exception.message)
        self.assertNotIn("/Users/alice", ctx.exception.message)

    def test_clean_text_passes(self) -> None:
        clean = "Kelva uses <HOME>/.gemini/GEMINI.md and sha256=0123456789abcdef."
        self.assertEqual(find_private_leaks(clean), ())
        assert_no_private_leak(clean)
        self.assertEqual(redact_text(clean), clean)

    def test_redact_text_and_nested_values(self) -> None:
        payload = {
            "path": "/home/tester/project/AGENTS.md",
            "items": ["Bearer AbCdEfGhIjKlMnOpQrSt", 42, ("password=supersecretval",)],
            "ok": True,
        }
        redacted = redact_value(payload)
        self.assertEqual(redacted["path"], "<HOME>")
        self.assertEqual(redacted["items"][0], "Bearer <REDACTED_TOKEN>")
        self.assertEqual(redacted["items"][1], 42)
        self.assertEqual(redacted["items"][2], ("password=<REDACTED>",))
        self.assertTrue(redacted["ok"])


if __name__ == "__main__":
    unittest.main()
