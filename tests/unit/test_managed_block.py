"""Unit tests for kelva.core.managed_block."""

from __future__ import annotations

import unittest

from kelva.core.managed_block import (
    build_managed_block,
    compute_block_sha256,
    inspect_managed_block,
    replace_managed_block,
)
from kelva.core.models import (
    EXIT_ABORTED_OR_TAMPERED,
    EXIT_BLOCK_OR_PROTOCOL,
    KelvaError,
    ManagedBlockError,
)


class ManagedBlockTests(unittest.TestCase):
    def test_build_and_deterministic_digest(self) -> None:
        b1 = build_managed_block(["- rule one", "- rule two"], version="1.0.0", profile_label="lite")
        b2 = build_managed_block(["- rule one", "- rule two"], version="1.0.0", profile_label="lite")
        self.assertEqual(b1, b2)
        self.assertEqual(b1.line_count, 4)
        self.assertEqual(b1.sha256, compute_block_sha256("- rule one\n- rule two", version="1.0.0", profile_label="lite"))
        self.assertEqual(inspect_managed_block(b1.text).status, "CLEAN")

    def test_over_budget_and_privacy_and_invalid_body_rejected(self) -> None:
        with self.assertRaises(KelvaError) as ctx:
            build_managed_block([f"- line {i}" for i in range(29)], version="1.0.0", profile_label="full")
        self.assertEqual(ctx.exception.code, "MF_BLOCK_OVER_BUDGET")
        self.assertEqual(ctx.exception.exit_code, EXIT_BLOCK_OR_PROTOCOL)

        with self.assertRaises(KelvaError) as ctx_priv:
            build_managed_block(["- see /Users/alice/secret.md"], version="1.0.0", profile_label="lite")
        self.assertEqual(ctx_priv.exception.code, "MF_PRIVACY_LEAK")

        with self.assertRaises(KelvaError) as ctx_nl:
            build_managed_block(["line1\nline2"], version="1.0.0", profile_label="lite")
        self.assertEqual(ctx_nl.exception.code, "MF_SCHEMA_INVALID")

        with self.assertRaises(KelvaError) as ctx_sent:
            build_managed_block(["<!-- kelva:managed:end -->"], version="1.0.0", profile_label="lite")
        self.assertEqual(ctx_sent.exception.code, "MF_BLOCK_MALFORMED")

    def test_append_replace_remove_preserve_outer_bytes(self) -> None:
        block = build_managed_block(["- active"], version="1.0.0", profile_label="lite")
        block_v2 = build_managed_block(["- active v2"], version="1.1.0", profile_label="lite")

        # Empty file round-trip.
        self.assertEqual(replace_managed_block("", None), "")
        installed_empty = replace_managed_block("", block)
        self.assertEqual(replace_managed_block(installed_empty, None), "")

        # No trailing newline round-trip.
        orig_no_nl = "# Personal Rules\n- keep me"
        installed_no_nl = replace_managed_block(orig_no_nl, block)
        self.assertEqual(replace_managed_block(installed_no_nl, block_v2), replace_managed_block(orig_no_nl, block_v2))
        self.assertEqual(replace_managed_block(installed_no_nl, None), orig_no_nl)

        # Preserves extra trailing blank lines.
        orig_blank = "# Rules\n- keep\n\n\n"
        installed_blank = replace_managed_block(orig_blank, block)
        self.assertEqual(replace_managed_block(installed_blank, None), orig_blank)

        # Preserves CRLF line endings.
        orig_crlf = "# Rules\r\n- keep\r\n"
        installed_crlf = replace_managed_block(orig_crlf, block)
        self.assertIn("\r\n", installed_crlf)
        self.assertEqual(inspect_managed_block(installed_crlf).status, "CLEAN")
        self.assertEqual(replace_managed_block(installed_crlf, None), orig_crlf)

        # Removing a managed block located between user content preserves line boundary (LF and CRLF).
        middle_lf = f"前文\n{block.text}\n后文"
        self.assertEqual(replace_managed_block(middle_lf, None), "前文\n后文")

        block_crlf = block.text.replace("\n", "\r\n")
        middle_crlf = f"前文\r\n{block_crlf}\r\n后文"
        self.assertEqual(replace_managed_block(middle_crlf, None), "前文\r\n后文")

        leading_lf = f"{block.text}\n后文"
        self.assertEqual(replace_managed_block(leading_lf, None), "后文")

    def test_tampered_body_and_header_raise_exit_3(self) -> None:
        block = build_managed_block(["- untouched"], version="1.0.0", profile_label="lite")
        tampered_body = block.text.replace("- untouched", "- edited")
        insp_body = inspect_managed_block(tampered_body)
        self.assertEqual(insp_body.status, "TAMPERED")
        with self.assertRaises(ManagedBlockError) as ctx_b:
            replace_managed_block(tampered_body, block)
        self.assertEqual(ctx_b.exception.code, "MF_BLOCK_TAMPERED")
        self.assertEqual(ctx_b.exception.exit_code, EXIT_ABORTED_OR_TAMPERED)

        tampered_version = block.text.replace("version=1.0.0", "version=1.9.0")
        self.assertEqual(inspect_managed_block(tampered_version).status, "TAMPERED")

        tampered_profile = block.text.replace("profile=lite", "profile=full")
        self.assertEqual(inspect_managed_block(tampered_profile).status, "TAMPERED")

    def test_malformed_sentinels_raise_exit_3(self) -> None:
        block = build_managed_block(["- line"], version="1.0.0", profile_label="lite")
        cases = [
            block.text + "\n" + block.text,
            block.text.split("\n")[0] + "\n- unclosed",
            "<!-- kelva:managed:end -->\n" + block.text.split("\n")[0],
            "<!-- kelva:managed:begin broken -->\n<!-- kelva:managed:end -->",
            "random kelva:managed:begin fragment",
        ]
        for content in cases:
            insp = inspect_managed_block(content)
            self.assertEqual(insp.status, "MALFORMED", msg=content)
            with self.assertRaises(ManagedBlockError) as ctx:
                replace_managed_block(content, block)
            self.assertEqual(ctx.exception.code, "MF_BLOCK_MALFORMED")
            self.assertEqual(ctx.exception.exit_code, EXIT_ABORTED_OR_TAMPERED)


if __name__ == "__main__":
    unittest.main()
