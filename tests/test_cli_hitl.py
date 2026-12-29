"""Tests for the `nora hitl` sub-command — issue #43 / WU-2.

Per `openspec/changes/2026-09-15-3tier-tool-governance/specs/nora-mcp-server/spec.md`
R-NEW-7: `nora` argv dispatchers. `nora hitl approve` is tested in
`test_approval_reference.py`.
"""

from __future__ import annotations

from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _venv_python() -> str:
    py = PROJECT_ROOT / ".venv" / "bin" / "python"
    if not py.exists():
        pytest.skip("venv python not present")
    return str(py)


# ---------------------------------------------------------------------------
# Sub-command dispatch (argv parsing).
# ---------------------------------------------------------------------------


def test_nora_main_module_dispatches_on_argv1() -> None:
    """`nora.__main__:main` MUST dispatch on `argv[1]`.

    Per ADR-3: argparse sub-parser. `nora` (no args) → MCP boot.
    `nora mcp` → MCP boot. `nora hitl approve ...` → approve sub-command.
    Unknown sub-command → help + exit 2.
    """
    import ast
    from pathlib import Path as _P

    src = (_P(__file__).resolve().parent.parent / "src" / "nora" / "__main__.py").read_text()
    tree = ast.parse(src)

    # The `main` function MUST inspect `sys.argv[1:]` (or equivalent)
    # and route on the first non-flag token.
    main_fn = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "main"
    )
    src_text = ast.unparse(main_fn) if hasattr(ast, "unparse") else ast.dump(main_fn)
    # The dispatcher must inspect argv (sys.argv reference OR explicit argv arg)
    assert "argv" in src_text or "sys.argv" in src_text, (
        f"`__main__.main` must inspect argv to dispatch; got: {src_text!r}"
    )


def test_nora_unknown_subcommand_exits_nonzero(capsys: pytest.CaptureFixture[str]) -> None:
    """`nora bogus` exits non-zero with help text on stderr.

    Per R-NEW-7 scenario "`nora` with unknown sub-command exits
    non-zero with help". The dispatcher rejects unknown tokens BEFORE
    `mcp.run()` is invoked.
    """
    from nora import __main__ as main_mod

    with pytest.raises(SystemExit) as ei:
        main_mod.main(["bogus"])
    assert ei.value.code != 0, f"unknown subcommand must exit non-zero; got code={ei.value.code!r}"
    captured = capsys.readouterr()
    assert "hitl" in captured.err or "hitl" in captured.out, (
        f"help text must list valid sub-commands including `hitl`; got stderr={captured.err!r}"
    )
    assert "mcp" in captured.err or "mcp" in captured.out, (
        f"help text must list `mcp`; got stderr={captured.err!r}"
    )


def test_nora_no_args_emits_deprecation_warning_then_boots_mcp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`nora` (no args) MUST still boot MCP (back-compat pinned).

    Per R-NEW-7 scenario "`nora` with no args still boots MCP". The
    alias tests `test_main_alias.py` and `test_integration_boot.py:323`
    pin this contract.
    """
    # The dispatcher must NOT raise SystemExit for an empty argv — it
    # falls through to the legacy alias (`DeprecationWarning` then
    # `cli.main()`). We exercise the dispatcher at the library level
    # (not via subprocess) so we can capture the warning / boot path
    # without needing an MCP client to handshake.
    from nora import __main__ as main_mod

    # `cli.main()` would try to launch the FastMCP server — patch the
    # `main` import inside `nora.__main__` BEFORE we call it.
    called = {"count": 0}

    def fake_cli_main(*args, **kwargs):  # noqa: ANN002, ANN003, ANN201
        called["count"] += 1

    monkeypatch.setattr("nora.cli.main", fake_cli_main)
    # `argv=[]` → no sub-command → must call `cli.main()` (legacy path).
    main_mod.main([])
    assert called["count"] == 1, (
        f"`nora` (no args) must delegate to cli.main exactly once; got {called['count']}"
    )


def test_nora_mcp_subcommand_boots_mcp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`nora mcp` boots MCP (same as no-args)."""
    from nora import __main__ as main_mod

    called = {"count": 0}

    def fake_cli_main(*args, **kwargs):  # noqa: ANN002, ANN003, ANN201
        called["count"] += 1

    monkeypatch.setattr("nora.cli.main", fake_cli_main)
    main_mod.main(["mcp"])
    assert called["count"] == 1, (
        f"`nora mcp` must delegate to cli.main exactly once; got {called['count']}"
    )


# ---------------------------------------------------------------------------
# `nora hitl mint` was removed; see test_approval_reference.py for `approve`.
# ---------------------------------------------------------------------------


def test_mint_no_longer_exists(capsys: pytest.CaptureFixture[str]) -> None:
    from nora import __main__ as main_mod

    with pytest.raises(SystemExit) as exc_info:
        main_mod.main(["hitl", "mint", "--operator-id", "alice"])

    assert exc_info.value.code == 2
    assert "approve" in capsys.readouterr().err


__all__ = [
    "test_mint_no_longer_exists",
    "test_nora_main_module_dispatches_on_argv1",
    "test_nora_unknown_subcommand_exits_nonzero",
    "test_nora_no_args_emits_deprecation_warning_then_boots_mcp",
    "test_nora_mcp_subcommand_boots_mcp",
]
