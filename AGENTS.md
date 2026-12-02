# AGENTS.md — fishball7020-mcp (fishball-sdr-mcp)

An **MCP server** (protocol 2025-06-18) that drives the PlutoSky R1 and R2 SDRs over **libiio** — 21 tools to tune, scan, measure, capture IQ as SigMF and transmit. Sibling of `fishball7020-fpga-devkit` (R1) and `plutosky-r2-fpga-devkit` (R2), which build the firmware this runs against. Public, **GPL-2.0**, **Python ≥3.10**. `README.md` is authoritative.

## Stack
- `pyproject.toml` — package `fishball-sdr-mcp`, dependency `mcp>=2.0`; driver code in `fishball_sdr_mcp/`.
- `evaluation/` — tool evals.  `docs/` — tool reference + quick start.

## Commands
- Dev install: `uv pip install -e .` (or `pip install -e .`).
- Run the server: via the MCP client config (Claude Desktop / Claude Code) pointing at the package entry point — see the README Quick start.
- Tests/evals: `pytest` (if present) and the `evaluation/` harness.

## Conventions
- Talks to real hardware over libiio — tools must fail safe when no board is reachable (no hangs; return a clear error).
- Transmit tools touch RF: keep power/attenuation guards; don't remove safety clamps.
- Two boards, one server: anything that differs between the R1 and the R2 (header pins and voltage, assumed transmit power, probe thresholds) lives in `fishball_sdr_mcp/boards.py` and is looked up from the board's `hw_model`. Never hard-code one board's value in a tool.
- Keep tool schemas typed and minimal; update `docs/` when adding/renaming a tool.
- GPL-2.0 headers; keep parity with the devkit's `mcp-server` walkthrough.
