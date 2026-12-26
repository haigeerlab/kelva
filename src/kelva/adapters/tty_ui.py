"""Pure stdlib interactive TTY checkbox UI with plain numbered fallback."""

from __future__ import annotations

import os
import select
import sys
from typing import Any, Mapping, TextIO

from kelva.core.host_schema import HostConfigResult
from kelva.core.manage_models import SetupDiff, StatusReport
from kelva.core.models import DoctorReport, HostId, KitManifest
from kelva.core.setup_state import (
    SetupSessionState,
    apply_numbered_input,
    apply_setup_key,
    compute_setup_diff,
    render_setup_confirm,
    render_setup_screen,
)

_termios: Any
_tty: Any
try:
    import termios as _termios
    import tty as _tty
except ImportError:
    _termios = None
    _tty = None


def is_interactive_tty(stdin: TextIO | None = None, stdout: TextIO | None = None, *, plain: bool = False) -> bool:
    """Return True iff raw ANSI checkbox UI is supported (never stores TERM value)."""
    if plain or _termios is None or _tty is None:
        return False
    in_stream = stdin if stdin is not None else sys.stdin
    out_stream = stdout if stdout is not None else sys.stdout
    try:
        if not in_stream.isatty() or not out_stream.isatty():
            return False
    except (AttributeError, ValueError, OSError):
        return False
    # Check TERM as a boolean only (do not log or persist env var per C06).
    is_dumb = os.environ.get("TERM", "").strip().lower() in ("", "dumb")
    return not is_dumb


def _read_raw_key(fd: int) -> str:
    raw = os.read(fd, 1)
    if not raw:
        return "ctrl_c"
    if raw == b"\x03":
        return "ctrl_c"
    if raw in (b"\r", b"\n"):
        return "enter"
    if raw == b" ":
        return "space"
    if raw == b"\x1b":
        # Wait briefly for CSI arrow sequence; standalone Esc cancels.
        if select.select([fd], [], [], 0.05)[0]:
            nxt = os.read(fd, 1)
            if nxt == b"[" and select.select([fd], [], [], 0.05)[0]:
                code = os.read(fd, 1)
                if code == b"A":
                    return "up"
                if code == b"B":
                    return "down"
        return "esc"
    return raw.decode("utf-8", errors="ignore")


def _run_plain_loop(
    manifest: KitManifest,
    state: SetupSessionState,
    status_report: StatusReport,
    doctor_report: DoctorReport,
    host_configs: Mapping[HostId, HostConfigResult],
    cli_versions: Mapping[str, str | None],
    in_stream: TextIO,
    out_stream: TextIO,
) -> tuple[SetupSessionState, SetupDiff]:
    diff = compute_setup_diff(manifest, state, doctor_report, host_configs, cli_versions)
    while not state.confirmed and not state.cancelled:
        if state.mode == "confirm":
            diff = compute_setup_diff(manifest, state, doctor_report, host_configs, cli_versions)
            out_stream.write("\n" + render_setup_confirm(diff, use_ansi=False) + "\n> ")
        else:
            out_stream.write("\n" + render_setup_screen(manifest, state, status_report, use_ansi=False) + "\n> ")
        out_stream.flush()
        try:
            line = in_stream.readline()
        except KeyboardInterrupt:
            return apply_setup_key(manifest, state, "ctrl_c"), diff
        if line == "":
            return apply_setup_key(manifest, state, "ctrl_c"), diff
        state = apply_numbered_input(manifest, state, line)
    return state, diff


def _run_ansi_loop(
    manifest: KitManifest,
    state: SetupSessionState,
    status_report: StatusReport,
    doctor_report: DoctorReport,
    host_configs: Mapping[HostId, HostConfigResult],
    cli_versions: Mapping[str, str | None],
    in_stream: TextIO,
    out_stream: TextIO,
) -> tuple[SetupSessionState, SetupDiff]:
    assert _termios is not None and _tty is not None
    fd = in_stream.fileno()
    saved = _termios.tcgetattr(fd)
    diff = compute_setup_diff(manifest, state, doctor_report, host_configs, cli_versions)
    try:
        _tty.setcbreak(fd)
        while not state.confirmed and not state.cancelled:
            if state.mode == "confirm":
                diff = compute_setup_diff(manifest, state, doctor_report, host_configs, cli_versions)
                frame = render_setup_confirm(diff, use_ansi=True)
            else:
                frame = render_setup_screen(manifest, state, status_report, use_ansi=True)
            out_stream.write("\033[2J\033[H" + frame + "\n")
            out_stream.flush()
            try:
                key = _read_raw_key(fd)
            except KeyboardInterrupt:
                return apply_setup_key(manifest, state, "ctrl_c"), diff
            state = apply_setup_key(manifest, state, key)
    finally:
        _termios.tcsetattr(fd, _termios.TCSADRAIN, saved)
    return state, diff


def run_setup_interactive(
    manifest: KitManifest,
    state: SetupSessionState,
    status_report: StatusReport,
    doctor_report: DoctorReport,
    host_configs: Mapping[HostId, HostConfigResult],
    cli_versions: Mapping[str, str | None],
    *,
    plain: bool = False,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
) -> tuple[SetupSessionState, SetupDiff]:
    """Run interactive setup using raw ANSI TTY when available, else numbered plain mode."""
    in_stream = stdin if stdin is not None else sys.stdin
    out_stream = stdout if stdout is not None else sys.stdout
    if is_interactive_tty(in_stream, out_stream, plain=plain):
        return _run_ansi_loop(manifest, state, status_report, doctor_report, host_configs, cli_versions, in_stream, out_stream)
    return _run_plain_loop(manifest, state, status_report, doctor_report, host_configs, cli_versions, in_stream, out_stream)
