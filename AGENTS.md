# Repository Guidelines

## Project Structure & Module Organization

AllProtocol is a Windows desktop industrial protocol workbench using Python 3.12 and PySide6.

- `src/all_protocol/`: application package; `__main__.py` starts the desktop app.
- `adapters/`: Modbus TCP, Modbus RTU, S7, and OPC UA implementations within the package.
- `application/`: sessions, scheduling, simulation, recovery, and protocol contracts; `ui/`: Qt windows, dialogs, and I/O bridges.
- Package-level modules handle projects, SQLite storage, reports, and scenario extensions; `assets/` holds application icons.
- `tests/unit/` and `tests/integration/`: logic, protocol, persistence, and desktop tests.
- `docs/`: guides, requirements, architecture plans, and screenshots; `docs/archive/` contains historical material.

## Build, Test, and Development Commands

Run from the repository root in PowerShell:

```powershell
uv python install 3.12
uv sync --locked --group dev
uv run --locked python -m all_protocol
uv run --locked pytest tests/unit tests/integration -q
uv run --locked --group release pyinstaller --noconfirm AllProtocol.spec
```

These install Python and development dependencies, launch the app, run regression tests, and build `dist/AllProtocol/AllProtocol.exe`. Packaging replaces the existing output; distribute the complete directory, including `_internal`.

## Coding Style & Naming Conventions

Use four-space indentation, `snake_case` modules/functions, `PascalCase` classes, and `UPPER_SNAKE_CASE` constants. Follow surrounding code, including type annotations, dataclasses, and enums for structured contracts. Keep protocol work outside widget handlers and deliver UI updates through the existing Qt bridges. No formatter or linter is configured in `pyproject.toml`; avoid unrelated formatting changes.

## Testing Guidelines

Use pytest with `test_*.py` files and `test_*` functions. Add regression tests beside the relevant subsystem; use integration tests for wire behavior, storage round trips, and desktop interactions. `tests/conftest.py` supplies a shared offscreen Qt application and widget cleanup. Reuse it and close connections/listeners in teardown. Run a focused file during development, then the full suite before submitting. No numeric coverage threshold is configured; hardware acceptance remains separate from automated tests.

## Commit & Pull Request Guidelines

Use `codex/` feature branches and concise, imperative commit subjects with established prefixes such as `feat:`, `fix:`, or `docs:`. History retains feature commits through merge commits. PRs should describe behavior changes, link relevant issues or requirements, record validation commands/results, and include screenshots for UI changes. Update affected guides when behavior or file compatibility changes. Keep generated builds and local databases out of commits; sanitize diagnostic captures and never commit private keys.
