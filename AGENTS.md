# Repository Guidelines

## Project Structure

- `src/computertestsuite/` contains the CLI (`cli.py`), terminal interface (`tui.py`), and framebuffer display test (`lcd.py`).
- `core/` handles test discovery, execution, monitoring, reporting, and disk safety. Hardware checks live in `suites/` within the same package.
- `tests/` contains pytest tests, and `tests/fixtures/` stores sample output from tools such as `smartctl`, `fio`, and `iw`.
- `iso/` holds the Arch live-image configuration and filesystem overlay. `scripts/` builds the image, patches boot entries, and launches QEMU.

## Build, Test, and Development

- `uv sync` sets up the Python 3.14+ development environment.
- `uv run cts list` checks test discovery and shows skip reasons without root.
- `uv run pytest` runs the automated suite. To focus on disk safeguards and runner behavior, use `uv run pytest tests/test_safety_and_runner.py`.
- `sudo scripts/build-iso.sh` builds `out/cts-<version>-x86_64.iso` on an Arch-based host with `archiso` installed.
- `scripts/run-qemu.sh` boots the newest ISO in UEFI mode. Pass `bios` to check legacy boot as well.

## Coding Style and Safety

Use four-space Python indentation, `snake_case` for functions and modules, and `PascalCase` for classes. Keep runtime Python dependencies in the standard library. The project configures no formatter or linter.

Add hardware checks as `StressTest` subclasses in `suites/`. Set `name`, `subsystem`, `required_tools`, and `order`, then record findings through `result.add()` in `run(ctx, result)`. Discovery is automatic. Keep storage reads read-only and preserve the explicit opt-in, device confirmation, and protected-disk checks for writes.

## Testing Guidelines

Place tests in `tests/test_*.py` and name functions `test_<behavior>`. Use fixtures for parser inputs and `tmp_path` for simulated files or devices so pytest can run without root or target hardware. Add regression cases for changed verdicts, skip reasons, and safety checks. The project sets no minimum coverage percentage.

## Commits and Pull Requests

Follow recent commits with short, imperative subjects such as “Limit the resources the ISO build may use.” In pull requests, describe the behavior change and checks run, link related issues when available, and include a terminal capture for visible interface changes.
