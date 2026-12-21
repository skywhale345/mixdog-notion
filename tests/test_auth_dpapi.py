import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from server import auth  # noqa: E402
from server.client import NotionAuthError  # noqa: E402

DUMMY = "ntn_dummy_test_value_123"
DUMMY2 = "ntn_dummy_second_value_456"
DPAPI_HEADER_HEX = "01000000d08c9ddf0115d1118c7a00c04fc297eb"


def _load_cli():
    spec = importlib.util.spec_from_file_location("mixdog_notion_auth_cli", PLUGIN_ROOT / "scripts" / "auth.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _powershell(script: str, env_extra: dict) -> str:
    env = dict(os.environ, **env_extra)
    proc = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                          capture_output=True, text=True, env=env, timeout=60)
    if proc.returncode != 0:
        raise AssertionError(f"powershell failed: {proc.stderr.strip()[:500]}")
    return proc.stdout.strip()


def _bump_mtime(path: Path) -> None:
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))


@unittest.skipUnless(sys.platform == "win32", "Windows DPAPI required")
class DpapiFormatTests(unittest.TestCase):
    def test_round_trip(self):
        hex_text = auth.encrypt_token_hex(DUMMY)
        self.assertEqual(hex_text, hex_text.lower())
        self.assertTrue(hex_text.startswith(DPAPI_HEADER_HEX))
        self.assertNotIn(DUMMY, hex_text)
        self.assertEqual(auth.decrypt_token_hex(hex_text), DUMMY)

    def test_powershell_output_decrypts_in_python(self):
        hex_text = _powershell(
            "$s = ConvertTo-SecureString $env:MN_TEST_PLAIN -AsPlainText -Force; ConvertFrom-SecureString -SecureString $s",
            {"MN_TEST_PLAIN": DUMMY})
        self.assertTrue(hex_text.startswith(DPAPI_HEADER_HEX))
        self.assertEqual(auth.decrypt_token_hex(hex_text), DUMMY)

    def test_python_output_decrypts_in_powershell(self):
        hex_text = auth.encrypt_token_hex(DUMMY)
        plain = _powershell(
            "$s = ConvertTo-SecureString $env:MN_TEST_HEX; [System.Net.NetworkCredential]::new('', $s).Password",
            {"MN_TEST_HEX": hex_text})
        self.assertEqual(plain, DUMMY)

    def test_read_token_file_formats(self):
        with tempfile.TemporaryDirectory() as tmp:
            dpapi_file = Path(tmp) / "a.dpapi"
            dpapi_file.write_text(auth.encrypt_token_hex(DUMMY) + "\r\n", encoding="ascii")
            self.assertEqual(auth.read_token_file(dpapi_file), DUMMY)
            plain = Path(tmp) / "plain.txt"
            plain.write_text(f"  {DUMMY}\n", encoding="utf-8")
            self.assertEqual(auth.read_token_file(plain), DUMMY)
            utf16 = Path(tmp) / "utf16.txt"
            utf16.write_bytes(b"\xff\xfe" + auth.encrypt_token_hex(DUMMY).encode("utf-16-le"))
            self.assertEqual(auth.read_token_file(utf16), DUMMY)
            bad = Path(tmp) / "bad.txt"
            bad.write_text("not a token", encoding="utf-8")
            with self.assertRaises(auth.TokenError):
                auth.read_token_file(bad)
            corrupt = Path(tmp) / "corrupt.dpapi"
            corrupt.write_text("0100deadbeef", encoding="ascii")
            with self.assertRaises(auth.DPAPIError):
                auth.read_token_file(corrupt)


class PluginDataDirTests(unittest.TestCase):
    def test_resolution_order(self):
        self.assertEqual(auth.resolve_plugin_data_dir({"MIXDOG_PLUGIN_DATA": r"C:\pd"}), Path(r"C:\pd"))
        self.assertEqual(auth.resolve_plugin_data_dir({"MIXDOG_PLUGIN_DATA": "${MIXDOG_PLUGIN_DATA}",
                                                       "MIXDOG_DATA_DIR": r"C:\dd"}),
                         Path(r"C:\dd") / "plugins" / "data" / "mixdog-notion")
        self.assertEqual(auth.resolve_plugin_data_dir({"MIXDOG_HOME": r"C:\mh"}),
                         Path(r"C:\mh") / "data" / "plugins" / "data" / "mixdog-notion")
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            reg_dir = data / "plugins"
            reg_dir.mkdir(parents=True)
            (reg_dir / "registry.json").write_text(
                __import__("json").dumps({
                    "version": 1,
                    "plugins": [{"id": "mixdog-notion-deadbeef", "root": str(PLUGIN_ROOT)}],
                }),
                encoding="utf-8",
            )
            self.assertEqual(
                auth.resolve_plugin_data_dir({"MIXDOG_DATA_DIR": str(data)}),
                data / "plugins" / "data" / "mixdog-notion-deadbeef",
            )

class TokenManagerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.data_dir = self.tmp / "data"
        self.data_dir.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def _write(self, name: str, token: str) -> Path:
        path = self.tmp / name
        path.write_text(token, encoding="utf-8")
        return path

    def test_priority_order(self):
        explicit = self._write("explicit.txt", "ntn_explicit_aaaaaa")
        store = self.data_dir / auth.TOKEN_FILE_NAME
        store.write_text("ntn_store_bbbbbb", encoding="utf-8")
        env = {"NOTION_TOKEN_FILE": str(explicit), "NOTION_TOKEN": "ntn_envvalue_dddddd"}
        expected = [
            (auth.SOURCE_NOTION_TOKEN_FILE, "ntn_explicit_aaaaaa", explicit),
            (auth.SOURCE_PLUGIN_STORE, "ntn_store_bbbbbb", store),
            (auth.SOURCE_NOTION_TOKEN, "ntn_envvalue_dddddd", None),
        ]
        for source, token, path in expected:
            manager = auth.TokenManager(self.data_dir, env)
            self.assertEqual(manager.get_token(), token)
            self.assertEqual(manager.info.source, source)
            self.assertEqual(manager.info.path, str(path) if path else None)
            if path is not None:
                path.unlink()
        with self.assertRaises(auth.TokenError):
            auth.TokenManager(self.data_dir, {}).get_token()

    def test_missing_explicit_file_falls_through(self):
        store = self.data_dir / auth.TOKEN_FILE_NAME
        store.write_text("ntn_store_bbbbbb", encoding="utf-8")
        env = {"NOTION_TOKEN_FILE": str(self.tmp / "missing.txt")}
        manager = auth.TokenManager(self.data_dir, env)
        self.assertEqual(manager.get_token(), "ntn_store_bbbbbb")
        self.assertEqual(manager.source, auth.SOURCE_PLUGIN_STORE)

    def test_mtime_change_reloads(self):
        store = self.data_dir / auth.TOKEN_FILE_NAME
        store.write_text("ntn_first_value_111", encoding="utf-8")
        manager = auth.TokenManager(self.data_dir, {})
        self.assertEqual(manager.get_token(), "ntn_first_value_111")
        first_mtime = manager.info.mtime_ns
        store.write_text("ntn_second_value_222", encoding="utf-8")
        _bump_mtime(store)
        self.assertEqual(manager.get_token(), "ntn_second_value_222")
        self.assertNotEqual(manager.info.mtime_ns, first_mtime)

    def test_higher_priority_file_appearing_takes_over(self):
        manager = auth.TokenManager(self.data_dir, {"NOTION_TOKEN": "ntn_envvalue_cccccc"})
        self.assertEqual(manager.get_token(), "ntn_envvalue_cccccc")
        (self.data_dir / auth.TOKEN_FILE_NAME).write_text("ntn_store_bbbbbb", encoding="utf-8")
        self.assertEqual(manager.get_token(), "ntn_store_bbbbbb")
        self.assertEqual(manager.source, auth.SOURCE_PLUGIN_STORE)
    def test_invalidate_forces_reload(self):
        store = self.data_dir / auth.TOKEN_FILE_NAME
        store.write_text("ntn_first_value_111", encoding="utf-8")
        manager = auth.TokenManager(self.data_dir, {})
        manager.get_token()
        manager.invalidate()
        self.assertIsNone(manager.info)
        self.assertEqual(manager.get_token(), "ntn_first_value_111")

    def test_no_secret_in_repr_or_errors(self):
        store = self.data_dir / auth.TOKEN_FILE_NAME
        store.write_text(DUMMY, encoding="utf-8")
        manager = auth.TokenManager(self.data_dir, {})
        manager.get_token()
        self.assertNotIn(DUMMY, repr(manager))
        self.assertNotIn(DUMMY, repr(auth.StaticTokenProvider(DUMMY)))
        store.write_text(DUMMY + " extra words", encoding="utf-8")
        _bump_mtime(store)
        with self.assertRaises(auth.TokenError) as ctx:
            manager.get_token()
        self.assertNotIn(DUMMY, str(ctx.exception))

    def test_error_formatters(self):
        msg = auth.format_auth_error("plugin-store", plugin_root=r"C:\plug")
        self.assertEqual(msg, "AUTH_ERROR: Notion API token missing or invalid (source=plugin-store). "
                              "Run 'python C:/plug/scripts/auth.py set' in terminal.")
        self.assertNotIn("\n", msg)
        nf = auth.format_not_found_error("a1b2c3d4e5f640008000000000000001", "MyBot")
        self.assertTrue(nf.startswith('NOT_FOUND_OR_UNSHARED: Page a1b2c3d4e5f640008000000000000001 '
                                      'not accessible by bot "MyBot".'))
        self.assertIn("mcp__notion__notion-fetch", nf)

    def test_redact_secrets(self):
        text = (f"token {DUMMY} Bearer abc.def secret_ABCDEFGHIJ "
                "https://s3.amazonaws.com/x/y.png?X-Amz-Credential=AKIA123&X-Amz-Signature=deadbeef"
                "&x-notion-signing-id=sig42&ok=1#notion_record=block.b.s")
        red = auth.redact_secrets(text, secrets=[DUMMY])
        for leaked in (DUMMY, "abc.def", "secret_ABCDEFGHIJ", "AKIA123", "deadbeef", "sig42"):
            self.assertNotIn(leaked, red)
        self.assertIn("ok=1", red)
        self.assertIn("#notion_record=block.b.s", red)


@unittest.skipUnless(sys.platform == "win32", "Windows DPAPI required")
class AuthCliTests(unittest.TestCase):
    ME_BOT = {"object": "user", "type": "bot", "name": "TestBot", "bot": {"workspace_name": "Test WS"}}

    def setUp(self):
        self.cli = _load_cli()
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.data_dir = self.tmp / "plugin-data"
        self.calls = []

    def tearDown(self):
        self._tmp.cleanup()

    def _verifier(self, token):
        self.calls.append(token)
        return self.ME_BOT

    def _run(self, *argv, env=None, prompt=None, verifier=None):
        out = io.StringIO()
        code = self.cli.main(list(argv), data_dir=self.data_dir, env=env or {},
                             prompt=prompt or (lambda _msg: f"  {DUMMY} \n"),
                             verifier=verifier or self._verifier, out=out)
        return code, out.getvalue()

    def test_set_verifies_and_saves_dpapi(self):
        code, output = self._run("set")
        self.assertEqual(code, 0, output)
        self.assertEqual(self.calls, [DUMMY])
        store = self.data_dir / auth.TOKEN_FILE_NAME
        content = store.read_text(encoding="ascii")
        self.assertTrue(content.startswith(DPAPI_HEADER_HEX))
        self.assertEqual(auth.read_token_file(store), DUMMY)
        self.assertEqual(list(self.data_dir.glob("*.tmp")), [])
        self.assertNotIn(DUMMY, output)
        self.assertIn("verified: yes", output)
        self.assertIn("type: bot", output)
        self.assertIn("name: TestBot", output)
        self.assertIn(str(store), output)

    def test_set_rejected_token_is_not_saved(self):
        def reject(token):
            raise NotionAuthError(f"AUTH_ERROR for {token}", status=401)
        code, output = self._run("set", verifier=reject)
        self.assertEqual(code, 1)
        self.assertFalse((self.data_dir / auth.TOKEN_FILE_NAME).exists())
        self.assertNotIn(DUMMY, output)
        self.assertIn("verified: no", output)

    def test_set_empty_input(self):
        code, output = self._run("set", prompt=lambda _msg: "   ")
        self.assertEqual(code, 1)
        self.assertEqual(self.calls, [])
        self.assertFalse((self.data_dir / auth.TOKEN_FILE_NAME).exists())

    def test_set_replaces_token_and_running_manager_reloads(self):
        self._run("set")
        manager = auth.TokenManager(self.data_dir, {})
        self.assertEqual(manager.get_token(), DUMMY)
        store = self.data_dir / auth.TOKEN_FILE_NAME
        before = store.stat().st_mtime_ns
        self._run("set", prompt=lambda _msg: DUMMY2)
        if store.stat().st_mtime_ns == before:
            _bump_mtime(store)
        self.assertEqual(manager.get_token(), DUMMY2)

    def test_status_reports_without_secret(self):
        self._run("set")
        self.calls.clear()
        code, output = self._run("status")
        self.assertEqual(code, 0, output)
        self.assertEqual(self.calls, [DUMMY])
        self.assertIn("source: plugin-store", output)
        self.assertIn(f"path: {self.data_dir / auth.TOKEN_FILE_NAME}", output)
        self.assertIn("valid: yes", output)
        self.assertIn("type: bot", output)
        self.assertIn("name: TestBot", output)
        self.assertNotIn(DUMMY, output)

    def test_status_env_source_and_missing(self):
        code, output = self._run("status", env={"NOTION_TOKEN": DUMMY})
        self.assertEqual(code, 0)
        self.assertIn("source: NOTION_TOKEN", output)
        self.assertNotIn(DUMMY, output)
        code, output = self._run("status")
        self.assertEqual(code, 1)
        self.assertIn("source: none", output)

    def test_clear_removes_only_plugin_store(self):
        self._run("set")
        explicit = self.tmp / "explicit.txt"
        explicit.write_text("ntn_explicit_cccccc", encoding="utf-8")
        env = {"NOTION_TOKEN_FILE": str(explicit), "NOTION_TOKEN": DUMMY}
        code, output = self._run("clear", env=env)
        self.assertEqual(code, 0)
        self.assertFalse((self.data_dir / auth.TOKEN_FILE_NAME).exists())
        self.assertTrue(explicit.exists())
        self.assertIn("removed:", output)
        self.assertIn("NOTION_TOKEN_FILE", output)
        self.assertIn("NOTION_TOKEN", output)
        self.assertNotIn(DUMMY, output)

if __name__ == "__main__":
    unittest.main()
