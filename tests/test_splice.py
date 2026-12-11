"""Beat-matched splice: grid math and the dry-phrase search. No ffmpeg."""

from __future__ import annotations

import numpy as np
import pytest

from music_migration.audio.splice import (
    beat_samples,
    eq_power_blend,
    find_best_source,
    main,
    parse_clock,
    splice_cut_dry,
)


def test_parse_clock_accepts_seconds_and_colon_forms() -> None:
    assert parse_clock("90") == 90.0
    assert parse_clock("1:30") == 90.0
    assert parse_clock("1:02:03") == 3723.0


def test_parse_clock_rejects_junk() -> None:
    with pytest.raises(ValueError):
        parse_clock("1:2:3:4")


def test_beat_samples_at_one_hertz_grid() -> None:
    assert beat_samples(60.0, 1000) == 1000


def test_eq_power_blend_ramps_from_destination_to_source() -> None:
    dst_l = np.ones(8, dtype=np.float32)
    dst_r = np.ones(8, dtype=np.float32)
    src_l = np.zeros(8, dtype=np.float32)
    src_r = np.zeros(8, dtype=np.float32)
    eq_power_blend(dst_l, dst_r, src_l, src_r, 0, 8)
    assert dst_l[0] == pytest.approx(1.0)
    assert dst_l[-1] == pytest.approx(0.0, abs=1e-5)


def test_find_best_source_picks_the_matching_phrase() -> None:
    beat_n = 4
    pattern = np.array([1.0, 0.1, 0.8, 0.2], dtype=np.float32)
    quiet = np.zeros(beat_n * 4, dtype=np.float32)
    env = np.concatenate([pattern.repeat(beat_n), quiet, pattern.repeat(beat_n)])
    wet_i0 = len(pattern.repeat(beat_n)) + len(quiet)
    wet_i1 = len(env)
    score, start = find_best_source(env, wet_i0, wet_i1, beat_n, search_start=0)
    assert start == 0
    assert score > 0.99


def test_splice_cut_dry_lays_the_earlier_phrase_into_the_window() -> None:
    sample_rate = 200
    bpm = 60.0
    beat_n = beat_samples(bpm, sample_rate)
    bar = 4 * beat_n
    phrase = np.linspace(0.2, 0.8, bar, dtype=np.float32)
    gap = np.full(bar, 0.05, dtype=np.float32)
    wet = np.full(bar, 0.9, dtype=np.float32)
    mono = np.concatenate([phrase, gap, wet])
    left = mono.copy()
    right = mono.copy()
    result = splice_cut_dry(
        left,
        right,
        mono,
        mono,
        wet_start_s=(2 * bar) / sample_rate,
        wet_end_s=(3 * bar) / sample_rate,
        bpm=bpm,
        sample_rate=sample_rate,
        xfade_beats=1,
    )
    i0 = int(result.cut_start_s * sample_rate)
    i1 = int(result.cut_end_s * sample_rate)
    body = left[i0 + beat_n : i1 - beat_n]
    assert float(np.mean(body)) < 0.75
    assert result.source_start_s < result.cut_start_s
    assert result.score > 0.9


def test_splice_help_has_no_personal_path_or_title(capsys) -> None:
    with pytest.raises(SystemExit) as ei:
        main(["--help"])
    assert ei.value.code == 0
    out = capsys.readouterr().out
    assert "--bpm" in out
    assert "--wet-start" in out
    assert "Runway" not in out
    assert "/Users/" not in out
