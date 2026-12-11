"""Replace a wet echo window with a beat-matched dry phrase from the same take.

Deck echo (Rekordbox, a send, a room) prints a tail into an otherwise dry
recording. ``splice_file`` cuts that window on the beat grid and drops in an
earlier phrase whose per-beat loudness matches, with equal-power fades at
both edges. The cut is quantized to whole 4-beat bars.

Nothing in here assumes a track name, a folder, or a clock time. Pass the
source, the destination, the tempo, and the wet window.

Needs ``ffmpeg`` on ``PATH`` and ``numpy``. Output is 16-bit PCM AIFF.
Metadata title is written only when ``title`` is set.

Run from the repo root::

    python3 -m music_migration.audio.splice take.aiff take-spliced.aiff \\
        --bpm 126 --wet-start 4:12 --wet-end 4:28
"""

from __future__ import annotations

import argparse
import subprocess
from dataclasses import dataclass
from pathlib import Path

DEFAULT_SAMPLE_RATE = 44_100
BAR_BEATS = 4


@dataclass(frozen=True)
class SpliceResult:
    """Where the dry phrase came from and where it landed."""

    score: float
    source_start_s: float
    cut_start_s: float
    cut_end_s: float


def parse_clock(text: str) -> float:
    """Seconds, ``M:SS``, or ``H:MM:SS``."""
    raw = text.strip()
    if ":" not in raw:
        return float(raw)
    parts = raw.split(":")
    if len(parts) == 2:
        minutes, seconds = parts
        return float(minutes) * 60.0 + float(seconds)
    if len(parts) == 3:
        hours, minutes, seconds = parts
        return float(hours) * 3600.0 + float(minutes) * 60.0 + float(seconds)
    raise ValueError(f"clock must be seconds, M:SS, or H:MM:SS, got {text!r}")


def beat_samples(bpm: float, sample_rate: int) -> int:
    if bpm <= 0:
        raise ValueError("bpm must be positive")
    if sample_rate <= 0:
        raise ValueError("sample_rate must be positive")
    return max(1, int(round(60.0 / bpm * sample_rate)))


def _np():
    try:
        import numpy as np
    except ImportError as exc:
        raise SystemExit("splice needs numpy: pip install numpy") from exc
    return np


def load_stereo(path: Path, sample_rate: int = DEFAULT_SAMPLE_RATE):
    """Decode any ffmpeg input to float32 stereo at ``sample_rate``."""
    np = _np()
    raw = subprocess.check_output(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(path),
            "-f",
            "f32le",
            "-ac",
            "2",
            "-ar",
            str(sample_rate),
            "pipe:1",
        ]
    )
    samples = np.frombuffer(raw, dtype=np.float32)
    n = len(samples) // 2
    return samples[0::2][:n].copy(), samples[1::2][:n].copy()


def save_aiff(path: Path, left, right, sample_rate: int = DEFAULT_SAMPLE_RATE, title: str | None = None) -> None:
    """Write 16-bit PCM AIFF. ``title`` is omitted when empty."""
    np = _np()
    interleaved = np.empty(len(left) * 2, dtype=np.float32)
    interleaved[0::2] = np.clip(left, -1, 1)
    interleaved[1::2] = np.clip(right, -1, 1)
    cmd = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "f32le",
        "-ar",
        str(sample_rate),
        "-ac",
        "2",
        "-i",
        "pipe:0",
        "-c:a",
        "pcm_s16be",
    ]
    if title:
        cmd.extend(["-metadata", f"title={title}"])
    cmd.append(str(path))
    subprocess.run(cmd, input=interleaved.tobytes(), check=True)


def mono(left, right):
    return (left + right) * 0.5


def beat_grid_phase(i_anchor: int, envelope, beat_n: int, sample_rate: int, beats_search: int = 8) -> int:
    """Snap ``i_anchor`` back to the strongest onset in the previous few beats."""
    np = _np()
    hop = max(1, sample_rate // 200)
    win = max(1, sample_rate // 80)
    start = max(0, i_anchor - int(beats_search * beat_n))
    best_i, best_e = i_anchor, -1.0
    for i in range(start, i_anchor, hop):
        e = float(np.sqrt(np.mean(envelope[i : i + win] ** 2)))
        if e > best_e:
            best_e, best_i = e, i
    phase = (i_anchor - best_i) % beat_n
    return i_anchor - phase


def per_beat_env(envelope, i0: int, i1: int, beat_n: int):
    np = _np()
    vals = []
    b = i0
    while b < i1:
        e = float(np.sqrt(np.mean(envelope[b : min(i1, b + beat_n)] ** 2)))
        vals.append(e)
        b += beat_n
    return np.array(vals, dtype=np.float32)


def find_best_source(envelope, wet_i0: int, wet_i1: int, beat_n: int, search_start: int) -> tuple[float, int]:
    """Pick the earlier window whose per-beat loudness best matches the wet cut.

    Search runs from ``search_start`` up to the cut. Candidates step by half a beat.
    """
    np = _np()
    wet_len = wet_i1 - wet_i0
    if wet_len <= 0:
        raise ValueError("wet window is empty")
    wet_be = per_beat_env(envelope, wet_i0, wet_i1, beat_n)
    wet_be = wet_be / (np.linalg.norm(wet_be) + 1e-9)
    search_end = wet_i0
    if search_start < 0:
        search_start = 0
    if search_start >= search_end - wet_len:
        raise ValueError(
            "dry-phrase search is shorter than the cut; move the search start earlier or shorten the wet window"
        )
    best: tuple[float, int] | None = None
    step = max(1, beat_n // 2)
    for cand_start in range(search_start, search_end - wet_len, step):
        be = per_beat_env(envelope, cand_start, cand_start + wet_len, beat_n)
        mlen = min(len(be), len(wet_be))
        be_n = be[:mlen] / (np.linalg.norm(be[:mlen]) + 1e-9)
        score = float(np.dot(be_n, wet_be[:mlen]))
        if best is None or score > best[0]:
            best = (score, cand_start)
    if best is None:
        raise ValueError("no dry phrase found before the wet window")
    return best


def linear_stretch(left, right, target_len: int):
    np = _np()
    x = np.linspace(0, 1, len(left), endpoint=False)
    xi = np.linspace(0, 1, target_len, endpoint=False)
    return (
        np.interp(xi, x, left).astype(np.float32),
        np.interp(xi, x, right).astype(np.float32),
    )


def eq_power_blend(dst_l, dst_r, src_l, src_r, i0: int, xf: int) -> None:
    """Fade ``src`` in over ``dst`` across ``xf`` samples starting at ``i0``."""
    np = _np()
    w = np.linspace(0, 1, xf, dtype=np.float32)
    fade_in = np.sin(w * np.pi / 2)
    fade_out = np.cos(w * np.pi / 2)
    dst_l[i0 : i0 + xf] = dst_l[i0 : i0 + xf] * fade_out + src_l[:xf] * fade_in
    dst_r[i0 : i0 + xf] = dst_r[i0 : i0 + xf] * fade_out + src_r[:xf] * fade_in


def splice_cut_dry(
    left,
    right,
    orig_l,
    orig_r,
    *,
    wet_start_s: float,
    wet_end_s: float,
    bpm: float,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    search_start_s: float = 0.0,
    xfade_beats: int = BAR_BEATS,
) -> SpliceResult:
    """Mute ``[wet_start_s, wet_end_s)`` and lay a matched dry phrase in its place.

    ``left`` / ``right`` are edited in place. ``orig_*`` is the untouched take
    the dry phrase and the exit fade are read from. The cut grows to a whole
    number of bars and snaps to the local beat grid.
    """
    if wet_end_s <= wet_start_s:
        raise ValueError("wet end must be after wet start")
    if xfade_beats < 1:
        raise ValueError("xfade_beats must be at least 1")
    beat_n = beat_samples(bpm, sample_rate)
    envelope = mono(orig_l, orig_r)
    i_raw0 = int(wet_start_s * sample_rate)
    i_raw1 = int(wet_end_s * sample_rate)
    if i_raw0 < 0 or i_raw1 > len(left):
        raise ValueError("wet window falls outside the file")
    bars = max(1, round((i_raw1 - i_raw0) / (BAR_BEATS * beat_n)))
    cut_len = bars * BAR_BEATS * beat_n
    i0 = beat_grid_phase(i_raw0, envelope, beat_n, sample_rate)
    i1 = min(len(left), i0 + cut_len)
    need_len = i1 - i0
    if need_len <= 0:
        raise ValueError("quantized cut is empty")

    score, src_start = find_best_source(
        envelope,
        i0,
        i1,
        beat_n,
        search_start=int(search_start_s * sample_rate),
    )
    patch_l = orig_l[src_start : src_start + need_len].copy()
    patch_r = orig_r[src_start : src_start + need_len].copy()
    if len(patch_l) != need_len:
        patch_l, patch_r = linear_stretch(patch_l, patch_r, need_len)

    xf = min(xfade_beats * beat_n, need_len // 3)
    if xf < 1:
        raise ValueError("cut is too short to fade")

    left[i0:i1] = 0.0
    right[i0:i1] = 0.0
    eq_power_blend(left, right, patch_l, patch_r, i0, xf)
    left[i0 + xf : i1 - xf] = patch_l[xf:-xf]
    right[i0 + xf : i1 - xf] = patch_r[xf:-xf]
    tail_l, tail_r = orig_l[i1 - xf : i1], orig_r[i1 - xf : i1]
    np = _np()
    w = np.linspace(0, 1, xf, dtype=np.float32)
    fade_in = np.sin(w * np.pi / 2)
    fade_out = np.cos(w * np.pi / 2)
    left[i1 - xf : i1] = patch_l[-xf:] * fade_out + tail_l * fade_in
    right[i1 - xf : i1] = patch_r[-xf:] * fade_out + tail_r * fade_in
    return SpliceResult(
        score=score,
        source_start_s=src_start / sample_rate,
        cut_start_s=i0 / sample_rate,
        cut_end_s=i1 / sample_rate,
    )


def splice_file(
    src: Path,
    out: Path,
    *,
    bpm: float,
    wet_start_s: float,
    wet_end_s: float,
    search_start_s: float = 0.0,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    xfade_beats: int = BAR_BEATS,
    title: str | None = None,
) -> SpliceResult:
    """Load ``src``, splice, write ``out``. See ``splice_cut_dry``."""
    if not src.is_file():
        raise FileNotFoundError(src)
    orig_l, orig_r = load_stereo(src, sample_rate)
    left, right = orig_l.copy(), orig_r.copy()
    result = splice_cut_dry(
        left,
        right,
        orig_l,
        orig_r,
        wet_start_s=wet_start_s,
        wet_end_s=wet_end_s,
        bpm=bpm,
        sample_rate=sample_rate,
        search_start_s=search_start_s,
        xfade_beats=xfade_beats,
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    save_aiff(out, left, right, sample_rate, title=title)
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m music_migration.audio.splice",
        description=(
            "Replace a wet echo window with a beat-matched dry phrase from the same file. "
            "Needs ffmpeg and numpy. Writes 16-bit PCM AIFF."
        ),
    )
    parser.add_argument("src", help="Recording to read (any format ffmpeg can decode)")
    parser.add_argument("out", help="AIFF to write")
    parser.add_argument("--bpm", type=float, required=True, help="Tempo of the take, for the beat grid")
    parser.add_argument("--wet-start", required=True, help="Start of the echo window: seconds, M:SS, or H:MM:SS")
    parser.add_argument("--wet-end", required=True, help="End of the echo window (same clock forms)")
    parser.add_argument(
        "--search-start",
        default="0",
        help="Earliest time to look for the dry phrase (default: start of file)",
    )
    parser.add_argument("--sample-rate", type=int, default=DEFAULT_SAMPLE_RATE)
    parser.add_argument(
        "--xfade-beats",
        type=int,
        default=BAR_BEATS,
        help="Equal-power fade length at each edge of the cut (default: 1 bar)",
    )
    parser.add_argument("--title", default=None, help="Optional AIFF title metadata")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        wet_start = parse_clock(args.wet_start)
        wet_end = parse_clock(args.wet_end)
        search_start = parse_clock(args.search_start)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    try:
        result = splice_file(
            Path(args.src),
            Path(args.out),
            bpm=args.bpm,
            wet_start_s=wet_start,
            wet_end_s=wet_end,
            search_start_s=search_start,
            sample_rate=args.sample_rate,
            xfade_beats=args.xfade_beats,
            title=args.title,
        )
    except (FileNotFoundError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc
    print(
        f"Cut {result.cut_start_s:.2f}s–{result.cut_end_s:.2f}s, "
        f"dry phrase @ {result.source_start_s:.2f}s "
        f"score={result.score:.3f} → {args.out}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
