"""Offline regression tests for the maintainer's component pin check."""

import io
import subprocess
import unittest
from unittest.mock import patch

from kelva.core.models import ComponentSource
from scripts import check_component_pins as pins

SHA = "a" * 40
OTHER = "b" * 40
SOURCE = ComponentSource("example/plugin", SHA, "0.6.21")
REF = "refs/tags/0.6.21"


class ComponentPinTests(unittest.TestCase):
    def check(self, refs: str, latest: str = "0.6.21") -> str:
        with (
            patch.object(pins.subprocess, "check_output", return_value=refs),
            patch.object(pins, "latest_release", return_value=latest),
        ):
            return pins.check_pin(SOURCE)

    def test_exact_tag_without_v_and_annotated_tag(self) -> None:
        self.assertEqual(self.check(f"{SHA}\t{REF}\n"), "OK")
        refs = f"{SHA}\t{REF}^{{}}\n{OTHER}\t{REF}\n"
        self.assertEqual(self.check(refs), "OK")

    def test_tag_object_cannot_substitute_for_commit(self) -> None:
        with self.assertRaisesRegex(ValueError, "mismatch"):
            self.check(f"{OTHER}\t{REF}\n")
        with self.assertRaisesRegex(ValueError, "mismatch"):
            self.check(f"{SHA}\t{REF}\n{OTHER}\t{REF}^{{}}\n")

    def test_missing_or_different_ref_is_not_a_match(self) -> None:
        for refs in ("", f"{SHA}\trefs/tags/v0.6.21\n"):
            with self.subTest(refs=refs), self.assertRaisesRegex(ValueError, "missing"):
                self.check(refs)
        with self.assertRaisesRegex(ValueError, "missing"):
            pins.check_pin(ComponentSource("example/plugin", SHA))

    def test_release_difference_requires_review_without_replacing_pin(self) -> None:
        for latest in ("0.6.20", "0.6.22"):
            with self.subTest(latest=latest):
                self.assertIn("REVIEW", self.check(f"{SHA}\t{REF}\n", latest))

    def test_release_metadata_is_required(self) -> None:
        with patch.object(pins, "urlopen", return_value=io.BytesIO(b'{"tag_name":"0.6.21"}')):
            self.assertEqual(pins.latest_release(SOURCE.repo), SOURCE.tag)
        with patch.object(pins, "urlopen", return_value=io.BytesIO(b"{}")):
            with self.assertRaisesRegex(ValueError, "missing"):
                pins.latest_release(SOURCE.repo)

    def test_unknown_remote_state_fails_the_command(self) -> None:
        for error in (OSError(), subprocess.TimeoutExpired("git", 1), subprocess.CalledProcessError(1, "git")):
            with (
                self.subTest(error=error),
                patch.object(pins, "check_pin", side_effect=error),
                patch("builtins.print"),
            ):
                self.assertEqual(pins.main(), 1)
