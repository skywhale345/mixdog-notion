"""mixdog-notion token CLI.

    python scripts/auth.py set     # hidden prompt -> verify -> save DPAPI token to <plugin_data_dir>/token.dpapi
    python scripts/auth.py status  # active source, path, validity, token type and name
    python scripts/auth.py clear   # remove <plugin_data_dir>/token.dpapi only

Output never contains the token.
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys
import tempfile
from pathlib import Path
from typing import Callable, Mapping, Optional, TextIO

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from server.auth import (  # noqa: E402
    SOURCE_PLUGIN_STORE,
    TOKEN_FILE_NAME,
    TOKEN_PREFIXES,
    TokenError,
    TokenManager,
    encrypt_token_hex,
    resolve_plugin_data_dir,
    summarize_identity,
    token_candidates,
)
from server.client import NotionAPIError, NotionAuthError, verify_token  # noqa: E402

Verifier = Callable[[str], Mapping]


def _describe_failure(exc: NotionAPIError) -> str:
    if isinstance(exc, NotionAuthError):
        return "401 unauthorized: Notion rejected the token"
    return str(exc)


def _print_identity(me: Mapping, out: TextIO) -> None:
    ident = summarize_identity(me)
    print(f"type: {ident['type']}", file=out)
    print(f"name: {ident['name'] or '-'}", file=out)
    if ident["workspace"]:
        print(f"workspace: {ident['workspace']}", file=out)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".token.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="ascii", newline="") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def cmd_set(data_dir: Path, env: Mapping[str, str], prompt: Callable[[str], str], verifier: Verifier,
            out: TextIO) -> int:
    token = "".join((prompt("Paste the Notion API token (input hidden) and press Enter: ") or "").split())
    if not token:
        print("No token entered. Nothing was saved.", file=out)
        return 1
    if not token.startswith(TOKEN_PREFIXES):
        print("warning: token does not start with ntn_ or secret_; verifying anyway.", file=out)
    if sys.platform != "win32":
        print("error: auth.py set stores tokens with Windows DPAPI and requires Windows.", file=out)
        return 1
    try:
        me = verifier(token)
    except NotionAPIError as exc:
        print(f"verified: no ({_describe_failure(exc)})", file=out)
        print("Nothing was saved.", file=out)
        return 1
    store_path = data_dir / TOKEN_FILE_NAME
    _atomic_write_text(store_path, encrypt_token_hex(token))
    print(f"saved: {store_path}", file=out)
    print("verified: yes", file=out)
    _print_identity(me, out)
    if (env.get("NOTION_TOKEN_FILE") or "").strip():
        print("note: NOTION_TOKEN_FILE is set and takes priority over the plugin store.", file=out)
    return 0


def cmd_status(data_dir: Path, env: Mapping[str, str], verifier: Verifier, out: TextIO) -> int:
    manager = TokenManager(data_dir, env)
    try:
        token = manager.get_token()
    except TokenError as exc:
        print("source: none", file=out)
        print(f"error: {exc}", file=out)
        print(f"hint: run 'python {(PLUGIN_ROOT / 'scripts' / 'auth.py').as_posix()} set' in a terminal.", file=out)
        return 1
    info = manager.info
    print(f"source: {info.source}", file=out)
    print(f"path: {info.path or '(environment variable)'}", file=out)
    try:
        me = verifier(token)
    except NotionAPIError as exc:
        print(f"valid: no ({_describe_failure(exc)})", file=out)
        return 1
    print("valid: yes", file=out)
    _print_identity(me, out)
    return 0


def cmd_clear(data_dir: Path, env: Mapping[str, str], out: TextIO) -> int:
    store_path = data_dir / TOKEN_FILE_NAME
    if store_path.exists():
        store_path.unlink()
        print(f"removed: {store_path}", file=out)
    else:
        print(f"no plugin-store token at {store_path}", file=out)
    for source, path in token_candidates(data_dir, env):
        if source == SOURCE_PLUGIN_STORE:
            continue
        where = f" ({path}{'' if path.exists() else ', file missing'})" if path is not None else ""
        print(f"note: fallback source still configured: {source}{where}", file=out)
    return 0


def main(argv: Optional[list[str]] = None, *, data_dir: Optional[os.PathLike | str] = None,
         env: Optional[Mapping[str, str]] = None, prompt: Callable[[str], str] = getpass.getpass,
         verifier: Optional[Verifier] = None, out: Optional[TextIO] = None) -> int:
    parser = argparse.ArgumentParser(prog="auth.py", description="Manage the mixdog-notion Notion API token.")
    parser.add_argument("command", choices=["set", "status", "clear"])
    args = parser.parse_args(argv)
    env = os.environ if env is None else env
    resolved_dir = Path(data_dir) if data_dir is not None else resolve_plugin_data_dir(env)
    out = sys.stdout if out is None else out
    verifier = verifier or (lambda token: verify_token(token))
    if args.command == "set":
        return cmd_set(resolved_dir, env, prompt, verifier, out)
    if args.command == "status":
        return cmd_status(resolved_dir, env, verifier, out)
    return cmd_clear(resolved_dir, env, out)


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    sys.exit(main())
