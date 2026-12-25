"""Unit tests for kelva.core.host_schema (including Py3.10 TOML fallback parity)."""

from __future__ import annotations

import json
import sys
import unittest

from kelva.core.host_schema import (
    parse_agy_config,
    parse_claude_config,
    parse_codex_config,
    parse_delegate_config,
)

GOLDEN_CODEX_TOML = """
# Top-level scalars
approval_policy = "on-request"
sandbox_mode = "workspace-write"
ignored_flag = true
ignored_nums = [
  1,
  2,
  3, # trailing comment
]
ignored_ml = \"\"\"
multi line text with [brackets] and # hashes
still inside
\"\"\"

[mcp_servers.sample]
command = "node"
args = [
  "server.js",
  "--port=3000"
]
notes = '''
literal multiline
with [plugins.fake]
'''

[plugins."delegate@haigeerlab"]
enabled = true
version = "0.24.1"
source = "marketplace"

[plugins.'kb@haigeerlab']
enabled = false
meta = { nested = "ok", count = 2 }

[plugins.inline-one]
enabled = true # inline comment
"""


class HostSchemaTests(unittest.TestCase):
    def test_missing_configs_are_optional_clean(self) -> None:
        self.assertEqual(parse_agy_config(None).schema_status, "OPTIONAL")
        self.assertEqual(parse_claude_config(None).schema_status, "OPTIONAL")
        self.assertEqual(parse_codex_config(None).schema_status, "OPTIONAL")
        self.assertEqual(parse_delegate_config(None).schema_status, "OPTIONAL")

    def test_agy_config_whitelist_and_fail_closed(self) -> None:
        raw = json.dumps(
            {
                "userSettings": {"token": "MUST_NOT_BE_READ"},
                "plugins": {
                    "delegate": {"enabled": True, "version": "0.24.1", "source": "git"},
                    "bad-load": {"enabled": False, "status": "failed to load"},
                },
            }
        )
        res = parse_agy_config(raw)
        self.assertEqual(res.schema_status, "PASS")
        self.assertEqual(res.plugins["delegate"].enabled, True)
        self.assertTrue(res.plugins["bad-load"].load_error)

        # Corrupted JSON.
        corr = parse_agy_config("{bad json")
        self.assertEqual(corr.findings[0].code, "P2_CONFIG_CORRUPTED")

        # Unknown schema shapes.
        for bad in (
            "[]",
            json.dumps({"plugins": []}),
            json.dumps({"plugins": {"a": "str"}}),
            json.dumps({"plugins": {"a": {"enabled": "yes"}}}),
            json.dumps({"plugins": {"a": {"version": [1, 0]}}}),
            json.dumps({"plugins": {"a": {"source": 123}}}),
        ):
            r = parse_agy_config(bad)
            self.assertEqual(r.schema_status, "FAIL", msg=bad)
            self.assertEqual(r.findings[0].code, "P2_HOST_SCHEMA_UNKNOWN", msg=bad)

    def test_claude_config_whitelist_and_jsonc_corrupted(self) -> None:
        raw = json.dumps(
            {
                "apiKey": "MUST_NOT_LEAK",
                "enabledPlugins": {
                    "delegate@hub": True,
                    "kb@hub": {"enabled": False, "loadError": "missing entry"},
                },
                "permissions": {"deny": ["Bash(git:*)"], "allow": ["Read(*)"]},
            }
        )
        res = parse_claude_config(raw)
        self.assertEqual(res.schema_status, "PASS")
        self.assertEqual(res.plugins["delegate@hub"].enabled, True)
        self.assertTrue(res.plugins["kb@hub"].load_error)
        self.assertEqual(res.deny_rules, ("Bash(git:*)",))

        # JSONC comments/trailing commas fail closed as corrupted.
        self.assertEqual(parse_claude_config("{\n // comment\n}").findings[0].code, "P2_CONFIG_CORRUPTED")
        self.assertEqual(parse_claude_config('{"a": 1,}').findings[0].code, "P2_CONFIG_CORRUPTED")

        for bad in (
            "123",
            json.dumps({"enabledPlugins": []}),
            json.dumps({"enabledPlugins": {"x": 42}}),
            json.dumps({"permissions": []}),
            json.dumps({"permissions": {"deny": "git"}}),
            json.dumps({"permissions": {"deny": [1, 2]}}),
            json.dumps({"enabledPlugins": {"bad": {"enabled": "nope"}}}),
        ):
            r = parse_claude_config(bad)
            self.assertEqual(r.findings[0].code, "P2_HOST_SCHEMA_UNKNOWN", msg=bad)

        self.assertEqual(parse_claude_config(json.dumps({"permissions": {"allow": []}})).schema_status, "PASS")
        self.assertEqual(parse_claude_config(json.dumps({"enabledPlugins": {"a": True}})).schema_status, "PASS")
        self.assertEqual(parse_agy_config(json.dumps({"other": 1})).schema_status, "PASS")
        self.assertEqual(parse_delegate_config(json.dumps({"other": 1})).schema_status, "PASS")

    def test_codex_fallback_edge_cases(self) -> None:
        # Escaped quotes, single-line multiline string, array-of-tables outside plugins, inline arrays/dicts.
        toml = r'''
approval_policy = "on-\"req\""
sandbox_mode = 'read-only'
other_arr = ["a", "b"]
other_dict = { x = "1" }
other_ml = """single"""
[[other_list]]
name = "item"
[plugins.p1]
enabled = true
source = "a\\b"
meta = { "k" = [1, 2.5, false], 'nested' = { ok = true } }
empty = {}
empty_arr = []
'''
        res = parse_codex_config(toml, force_py310_fallback=True)
        self.assertEqual(res.schema_status, "PASS")
        self.assertEqual(res.approval_policy, 'on-"req"')
        self.assertEqual(res.plugins["p1"].source, "a\\b")

        # Additional syntax errors across helper paths.
        for bad in (
            'approval_policy = ""\n',
            'x = "unclosed\n',
            "x = 'unclosed\n",
            "[plugins..bad]\nenabled = true",
            "[plugins.bad.]\nenabled = true",
            "[plugins.bad$]\nenabled = true",
            '[plugins."unclosed]\nenabled = true',
            '[plugins.a]\nbad = unquoted_bare',
            '[plugins.a]\nbad = ""extra',
            '[plugins.a]\nbad = { a = 1',
            '[plugins.a]\nbad = { a = 1 }}',
            '[plugins.a]\nbad = ',
            'other = { a = "x" ',
            'approval_policy = "x"\n[approval_policy.b]\nc = 2',
            '[[other]]\nx = 1\n',
            'other = """\nline\n""" trailing',
            'other = """single""" trailing',
            'other = [\n1\n]]',
            '[plugins.a]\nmeta = {\nk = 1',
        ):
            r = parse_codex_config(bad, force_py310_fallback=True)
            if bad == 'approval_policy = ""\n' or bad == '[[other]]\nx = 1\n':
                self.assertEqual(r.schema_status, "PASS", msg=bad)
            elif bad in ('[plugins.a]\nmeta = {\nk = 1', '[plugins.a]\nbad = { a = 1'):
                self.assertEqual(r.findings[0].code, "P2_HOST_SCHEMA_UNKNOWN", msg=bad)
            else:
                self.assertEqual(r.schema_status, "FAIL", msg=bad)
                self.assertEqual(r.findings[0].code, "P2_CONFIG_CORRUPTED", msg=bad)

        # Native tomllib fallback check via ModuleNotFoundError patch.
        from unittest import mock
        with mock.patch("kelva.core.host_schema.importlib.import_module", side_effect=ModuleNotFoundError("tomllib")):
            r_mod = parse_codex_config('sandbox_mode = "read-only"\n', force_py310_fallback=False)
            self.assertEqual(r_mod.sandbox_mode, "read-only")

        # Non-table conflict under nested key assignment.
        r_conf = parse_codex_config('[plugins.a]\nx = 1\n[plugins.a.x]\ny = 2\n', force_py310_fallback=True)
        self.assertEqual(r_conf.findings[0].code, "P2_CONFIG_CORRUPTED")
        r_conf2 = parse_codex_config('[plugins.a]\nx = 1\nx.y = 2\n', force_py310_fallback=True)
        self.assertEqual(r_conf2.findings[0].code, "P2_CONFIG_CORRUPTED")

        # Escaped triple quote inside ignored multiline string.
        r_esc_ml = parse_codex_config('other = """\nline \\""" still\n"""\n', force_py310_fallback=True)
        self.assertEqual(r_esc_ml.schema_status, "PASS")

        # Duplicate leaf key and duplicate table header (including unicode-escaped equivalents) must fail closed.
        dup_cases = (
            "[plugins.delegate]\nenabled = true\nenabled = false\n",
            "[plugins.delegate]\nenabled = true\n[plugins.delegate]\nversion = \"1.0.0\"\n",
            '[plugins.delegate]\nenabled = true\n"enabl\\u0065d" = false\n',
            '[plugins."delegate"]\nenabled = true\n[plugins."deleg\\u0061te"]\nversion = "1.0.0"\n',
            'approval_policy = "\\q"\n',
            'approval_policy = "\\uD800"\n',
            'approval_policy = "\\u12Z"\n',
            'approval_policy = "\\U00110000"\n',
        )
        for dup in dup_cases:
            r_fb = parse_codex_config(dup, force_py310_fallback=True)
            self.assertEqual(r_fb.schema_status, "FAIL", msg=dup)
            self.assertEqual(r_fb.findings[0].code, "P2_CONFIG_CORRUPTED", msg=dup)
            if sys.version_info >= (3, 11):
                r_nat = parse_codex_config(dup, force_py310_fallback=False)
                self.assertEqual(r_nat.findings[0].code, "P2_CONFIG_CORRUPTED", msg=dup)

        # Valid TOML 1.0 basic-string escapes must decode identically to tomllib.
        esc_toml = 'approval_policy = "a\\tb\\nc\\bd\\fe\\r\\"f\\\\g\\u0041\\U00000042"\n'
        r_esc_fb = parse_codex_config(esc_toml, force_py310_fallback=True)
        self.assertEqual(r_esc_fb.schema_status, "PASS")
        self.assertEqual(r_esc_fb.approval_policy, 'a\tb\nc\bd\fe\r"f\\gAB')
        if sys.version_info >= (3, 11):
            self.assertEqual(r_esc_fb, parse_codex_config(esc_toml, force_py310_fallback=False))

    def test_codex_golden_toml_fallback_and_tomllib_parity(self) -> None:
        fallback_res = parse_codex_config(GOLDEN_CODEX_TOML, force_py310_fallback=True)
        self.assertEqual(fallback_res.schema_status, "PASS")
        self.assertEqual(fallback_res.approval_policy, "on-request")
        self.assertEqual(fallback_res.sandbox_mode, "workspace-write")
        self.assertEqual(fallback_res.plugins["delegate@haigeerlab"].enabled, True)
        self.assertEqual(fallback_res.plugins["delegate@haigeerlab"].version, "0.24.1")
        self.assertEqual(fallback_res.plugins["kb@haigeerlab"].enabled, False)
        self.assertEqual(fallback_res.plugins["inline-one"].enabled, True)
        self.assertNotIn("fake", fallback_res.plugins)

        if sys.version_info >= (3, 11):
            native_res = parse_codex_config(GOLDEN_CODEX_TOML, force_py310_fallback=False)
            self.assertEqual(native_res, fallback_res)

    def test_codex_corrupted_and_unknown_schema(self) -> None:
        # Syntax errors.
        for bad_syn in (
            'approval_policy = "unclosed',
            "[plugins.broken\nenabled = true",
            "just_a_line_without_equals",
            'ignored = """\nnever closed',
            "ignored = [\n  1,\n  2",
        ):
            r = parse_codex_config(bad_syn, force_py310_fallback=True)
            self.assertEqual(r.schema_status, "FAIL", msg=bad_syn)
            self.assertEqual(r.findings[0].code, "P2_CONFIG_CORRUPTED", msg=bad_syn)

        # Unsupported or invalid whitelisted schema shapes.
        for bad_schema in (
            "approval_policy = 123",
            "sandbox_mode = true",
            "plugins = []",
            '[plugins]\nfoo = "bar"',
            '[plugins.a]\nenabled = "true"',
            '[[plugins.arr]]\nenabled = true',
            '[plugins.a]\nnote = """\nmulti\n"""',
            '[plugins.a]\nitems = [\n "x"\n]',
        ):
            r = parse_codex_config(bad_schema, force_py310_fallback=True)
            self.assertEqual(r.schema_status, "FAIL", msg=bad_schema)
            self.assertEqual(r.findings[0].code, "P2_HOST_SCHEMA_UNKNOWN", msg=bad_schema)

    def test_codex_inline_dict_and_array_edges(self) -> None:
        toml = """
[plugins.dot.nested]
enabled = true
version = '1.2.3'
[other]
inline_empty = {}
inline_arr = ["a", 1, 2.5, false]
"""
        r = parse_codex_config(toml, force_py310_fallback=True)
        self.assertEqual(r.schema_status, "PASS")
        self.assertEqual(r.plugins["dot"].enabled, None)
        if sys.version_info >= (3, 11):
            self.assertEqual(r, parse_codex_config(toml, force_py310_fallback=False))

    def test_delegate_config_whitelist_and_errors(self) -> None:
        raw = json.dumps(
            {
                "review_backend": "codex",
                "review_backend_by_host": {"agy": "codex", "codex": "agy"},
                "extra": {"ignored": True},
            }
        )
        res = parse_delegate_config(raw)
        self.assertEqual(res.schema_status, "PASS")
        self.assertEqual(res.review_backend, "codex")
        self.assertEqual(res.review_backend_by_host["agy"], "codex")

        self.assertEqual(parse_delegate_config("{bad").findings[0].code, "P2_CONFIG_CORRUPTED")
        self.assertEqual(parse_delegate_config("[]").findings[0].code, "P2_HOST_SCHEMA_UNKNOWN")
        self.assertEqual(parse_delegate_config('{"review_backend": 1}').findings[0].code, "P2_HOST_SCHEMA_UNKNOWN")
        self.assertEqual(
            parse_delegate_config('{"review_backend_by_host": {"agy": 1}}').findings[0].code,
            "P2_HOST_SCHEMA_UNKNOWN",
        )


if __name__ == "__main__":
    unittest.main()
