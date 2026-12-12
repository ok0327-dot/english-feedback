#!/usr/bin/env python3
"""
라디오 믹싱 검사 / tests for scripts/radio_mix.py.

검사 내용 / what is checked:
  - 코너 찾기: 첫 줄만, 예고("Coming up after the game")는 제외, 실제 대본 전 주차에서 오류 없음
  - 효과음 자리: 쉬는 곳에만 넣고, 말이 이어지는 곳이면 건너뛴다(말을 자르지 않음)
  - 믹싱: 목소리 샘플이 하나도 빠지지 않음, 시작·끝 음악, 길이 = 목소리 + 정해진 빈칸
  - 음성 인식이 없어도(또는 실패해도) 조각 경계 징글로 완성
실행 / run:  python3 tests/test_radio_mix.py   (numpy·ffmpeg 필요, 네트워크·faster-whisper 불필요)
"""
import glob
import os
import sys
import tempfile

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import build_radio_audio as A  # noqa: E402
import radio_mix as M  # noqa: E402

failures = []


def check(name, ok):
    print(("  ✅ " if ok else "  ❌ ") + name)
    if not ok:
        failures.append(name)


def speech(sec):
    """말소리 대신 쓰는 신호(300Hz, 무음 없음)."""
    t = np.arange(int(sec * M.SR)) / M.SR
    return (0.2 * np.sin(2 * np.pi * 300 * t)).astype(np.float32)


def main():
    print("1) 코너 찾기")
    L = [("민지", "en", f"Hi {i}.") for i in range(5)] + [
        ("알렉스", "en", "Rewind to Monday. You were talking about home."), ("민지", "en", "Rewind to Tuesday."),
        ("민지", "en", "a"), ("민지", "en", "Coming up after the game time: Why It Happens. Stay with us."),
        ("민지", "en", "Game time! Ready?"), ("알렉스", "en", "Think. Three, two, one."), ("민지", "en", "The fix."),
        ("민지", "ko", "중간 정리예요. Topic Talk"), ("민지", "en", "Now, Why It Happens.")]
    check("첫 Rewind·게임·Why 만(예고·한국어 줄 제외)", M.find_segments(L) == [(5, "segment"), (9, "game"), (13, "segment")])
    pages = sorted(glob.glob(os.path.join(ROOT, "docs", "radio-20*.html"))) + [os.path.join(ROOT, "docs", "radio.html")]
    n = {os.path.basename(p): len(M.find_segments(A.parse_radio_html(p)[1])) for p in pages}
    check(f"이번 주 대본에서 코너 5개 이상 ({n['radio.html']}개)", n["radio.html"] >= 5)

    print("2) 효과음 자리")
    gap = np.zeros(int(0.4 * M.SR), np.float32)
    x = np.concatenate([speech(2), gap, speech(2)])
    t = M.quiet_point(x, 1.7, 2.6)
    check("쉬는 구간 안을 고른다", t is not None and 2.0 <= t <= 2.4)
    check("말이 이어지면 None", M.quiet_point(x, 0.5, 1.5) is None)
    lines = [("민지", "en", "Think about it. Three, two, one."), ("알렉스", "en", "The answer is simple today.")]
    words = [(0.1, 0.3, "Think"), (0.3, 0.5, "about"), (0.5, 0.7, "it."), (0.8, 1.0, "3,"), (1.2, 1.4, "2,"), (1.7, 2.0, "1.")]
    cues = M.find_cues(x, lines, {}, words)
    check("카운트다운(숫자로 인식돼도) → 틱 3 + 정답음 1", [k for _, k in cues] == ["tick", "tick", "tick", "answer"])
    check("정답음은 'one' 뒤 쉬는 곳", 2.0 <= cues[-1][0] <= 2.4)
    check("인식 결과가 없으면 추측하지 않는다", M.find_cues(x, lines, {}, None) == [])
    check("줄 중간 카운트다운엔 정답음 없음", M.find_cues(x, [("민지", "en", "Three, two, one. What did you catch?")], {}, words[3:]) == [])

    cd = ("민지", "en", "Three, two, one.")
    check("카운트다운 뒤에 영어 줄이 없으면 정답음 없음(코덱스 리뷰 2026-12-12)",
          M.find_cues(x, [cd], {}, words[3:]) == [] and M.find_cues(x, [cd, ("민지", "ko", "메모")], {}, words[3:]) == [])

    print("3) 믹싱")
    y = M.mix(x, [(2.2, "segment")])
    want = len(x) / M.SR + M.INTRO_SEC + M.OUTRO_SEC + M.GAP_SEC["segment"]
    check("길이 = 목소리 + 시작 + 끝 + 징글 자리", abs(len(y) / M.SR - want) < 0.01)
    real_load = M.load_asset
    M.load_asset = lambda name: np.zeros(M.SR * 2, np.float32)  # 음악을 끄면 목소리만 남아야 한다
    try:
        z = M.mix(x, [(2.2, "segment"), (2.21, "answer")])
    finally:
        M.load_asset = real_load
    check("목소리 샘플이 하나도 안 빠진다", np.array_equal(z[np.abs(z) > 0], x[np.abs(x) > 0]))
    rms = lambda a, b: float(np.sqrt(np.mean(y[int(a * M.SR):int(b * M.SR)] ** 2)))
    check("시작·끝에 음악이 들린다", rms(1, 2.5) > 0.01 and rms(want - 5, want - 4) > 0.01)
    check("끝은 조용히 사라진다", rms(want - 0.1, want) < 0.005)

    print("4) 전체 제작(음성 인식 없이)")
    real_tr = M.transcribe_words
    M.transcribe_words = lambda v: (_ for _ in ()).throw(ImportError("no faster_whisper"))
    try:
        with tempfile.TemporaryDirectory() as td:
            pcm = (speech(3) * 32767).astype("<i2").tobytes()
            quiet = (speech(3) * 3276).astype("<i2").tobytes()  # 20dB 작은 조각(다른 모델)
            out = os.path.join(td, "o.mp3")
            script = [("민지", "en", f"L{i}") for i in range(8)] + [("민지", "en", "Game time!")] + [("민지", "en", "x")] * 3
            r = M.produce([(0, pcm), (8, quiet)], 24000, script, out)
            check("조각 경계의 게임 징글은 들어간다", r["stings"] == 1 and r["coverage"] is None)
            check("MP3 생성", os.path.getsize(out) > 10000)
            check("조각마다 다른 음량을 맞춘다",
                  abs(M.active_rms(M.level_voice(M.to_float(pcm))) - M.active_rms(M.level_voice(M.to_float(quiet)))) < 0.002)
    finally:
        M.transcribe_words = real_tr

    print(f"\n{'ALL PASS' if not failures else 'FAILED: ' + ', '.join(failures)}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
