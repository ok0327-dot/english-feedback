#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
🎚️ 주간 라디오 믹싱 / radio post-production.

build_radio_audio.py 가 만든 목소리(PCM)에 방송용 소리를 입힌다:
  - 배경음악(bed)  : 코너마다 곡을 바꿔 아주 작게 깔고, 시작·코너 사이·끝에서만 커진다
  - 코너 징글(sting): Rewind · 게임 · Why · Clinic · Culture · Topic Talk · 마무리 앞
  - 정답 '딩'(ding) : "Three, two, one." 이 끝난 직후 + 숫자마다 작은 '틱'(tick)

효과음 자리는 음성 인식(faster-whisper, 무료·로컬)의 단어별 시각을 대본과 맞춰 찾는다.
인식이 안 되면 자리를 확실히 아는 곳(TTS 조각 경계)에만 넣고, 애매한 자리는 건너뛴다 — 말 위에 겹치지 않는다.

소리 파일: assets/radio/*.ogg (전부 CC0, 출처는 assets/radio/README.md)
의존성: numpy + ffmpeg. 효과음 자리 찾기는 faster-whisper(없으면 자동으로 건너뜀).
"""
import difflib
import os
import re
import subprocess

import numpy as np

SR = 24000  # Gemini TTS 출력과 같은 24kHz mono
ASSETS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "assets", "radio")
BEDS = ("bed-chill", "bed-again", "bed-lobby")

VOICE_DB = -19.0                                        # 말하는 구간의 평균 음량(dBFS)
BED_DB = float(os.environ.get("RADIO_BED_DB", "-19"))   # 말할 때 배경음악: 목소리보다 이만큼 작게(dB)
SWELL_DB = -5.0                                         # 시작·끝에 음악만 나올 때(목소리 기준 dB)
STING_DB, DING_DB, TICK_DB = -3.0, -8.0, -15.0          # 효과음(목소리 기준 dB)
INTRO_SEC, OUTRO_SEC = 3.5, 6.0                         # 첫마디 전 / 끝인사 뒤 음악만 나오는 길이
GAP_SEC = {"segment": 1.7, "game": 1.7, "answer": 0.8}  # 효과음을 넣으려고 벌리는 길이

# 코너의 첫 줄 찾기. 예고("Coming up after the game…")는 코너 시작이 아니므로 뺀다.
TEASER = re.compile(r"coming up|stay with us|stay tuned|after this|before the game|is next", re.I)
SEGMENTS = [
    ("segment", re.compile(r"^(\w+,? )?rewind (to|number one)\b", re.I)),
    ("game", re.compile(r"\bgame time\b|\bchart[- ](show )?time\b", re.I)),
    ("segment", re.compile(r"\bwhy it happens\b", re.I)),
    ("segment", re.compile(r"\bcorrection clinic\b", re.I)),
    ("segment", re.compile(r"\bculture corner\b", re.I)),
    ("segment", re.compile(r"\btopic talk\b", re.I)),
    ("segment", re.compile(r"\bbefore we sign off\b|\bmission for next week\b", re.I)),
]
COUNTDOWN = re.compile(r"\bthree\W+two\W+one\W*$", re.I)  # 줄 끝의 카운트다운만 = 바로 다음 줄이 정답


def find_segments(lines, skip=4, apart=4):
    """대본에서 코너 첫 줄 → [(줄 번호, 종류)]. 오프닝(skip줄)과 너무 붙은 코너(apart줄 미만)는 제외."""
    out = []
    for kind, pat in SEGMENTS:
        for i, (_, lang, txt) in enumerate(lines):
            if i < skip or lang != "en" or TEASER.search(txt) or not pat.search(txt):
                continue
            out.append((i, kind))
            break
    out.sort()
    keep = []
    for i, kind in out:
        if not keep or i - keep[-1][0] >= apart:
            keep.append((i, kind))
    return keep


# ───────── 소리 기본 도구 ─────────
def _db(x):
    return 10 ** (x / 20.0)


def to_float(pcm, rate=SR):
    """16-bit mono PCM → float32(SR)."""
    x = np.frombuffer(pcm[:len(pcm) // 2 * 2], dtype="<i2").astype(np.float32) / 32768.0
    return x if rate == SR else _ffmpeg(x, rate, SR)


def _ffmpeg(x, sr_in, sr_out, filters=None):
    cmd = ["ffmpeg", "-v", "error", "-f", "f32le", "-ac", "1", "-ar", str(sr_in), "-i", "-"]
    if filters:
        cmd += ["-af", filters]
    r = subprocess.run(cmd + ["-f", "f32le", "-ac", "1", "-ar", str(sr_out), "-"],
                       input=x.astype("<f4").tobytes(), capture_output=True, check=True)
    return np.frombuffer(r.stdout, dtype="<f4").copy()


def load_asset(name):
    r = subprocess.run(["ffmpeg", "-v", "error", "-i", os.path.join(ASSETS, name + ".ogg"),
                        "-f", "f32le", "-ac", "1", "-ar", str(SR), "-"], capture_output=True, check=True)
    x = np.frombuffer(r.stdout, dtype="<f4").copy()
    return x * (_db(VOICE_DB) / max(active_rms(x), 1e-6))  # 목소리와 같은 크기로 맞춘 뒤 *_DB 로 줄여 쓴다


def _frame_rms(x, sec=0.05):
    n = int(SR * sec)
    if len(x) < n:
        return np.array([np.sqrt(np.mean(x ** 2)) if len(x) else 0.0])
    return np.sqrt((x[:len(x) // n * n].reshape(-1, n) ** 2).mean(1))


def active_rms(x):
    """쉬는 구간을 뺀 실제 소리 구간의 RMS (가장 큰 구간보다 30dB 넘게 작은 조각은 무시)."""
    f = _frame_rms(x)
    return float(np.sqrt((f[f > f.max() * _db(-30)] ** 2).mean())) if f.max() > 0 else 0.0


def level_voice(x):
    """조각(모델·호출)마다 다른 목소리 크기를 VOICE_DB 로 맞춘다."""
    return x * (_db(VOICE_DB) / max(active_rms(x), 1e-6))


def quiet_point(x, lo, hi, limit_db=-38.0):
    """[lo, hi]초 안에서 가장 조용한 80ms 의 가운데(초). 말이 안 끊기는 곳이면 None."""
    win, step = int(0.08 * SR), int(0.01 * SR)
    a, b = max(0, int(lo * SR)), min(len(x), int(hi * SR))
    best, at = None, None
    for s in range(a, b - win + 1, step):
        v = float(np.sqrt(np.mean(x[s:s + win] ** 2)))
        if best is None or v < best:
            best, at = v, s
    if best is None or best > _db(limit_db):
        return None
    return (at + win / 2) / SR


# ───────── 효과음 자리 찾기 ─────────
NUM = {"1": "one", "2": "two", "3": "three"}


def _norm(s):
    return [NUM.get(w, w) for w in re.sub(r"[^a-z0-9']", " ", s.lower()).split()]


def transcribe_words(voice):
    """faster-whisper → [(시작, 끝, 단어)]. 패키지·모델이 없으면 예외."""
    from faster_whisper import WhisperModel
    model = WhisperModel(os.environ.get("RADIO_ASR_MODEL", "base.en"), device="cpu", compute_type="int8")
    segs, _ = model.transcribe(_ffmpeg(voice, SR, 16000), word_timestamps=True, beam_size=1)
    return [(float(w.start), float(w.end), w.word) for s in segs for w in (s.words or [])]


def match_words(lines, words):
    """대본 영어 단어 ↔ 인식된 단어 → ({(줄, 몇 번째 단어): (시작, 끝)}, 맞은 비율)."""
    sw, idx = [], []
    for i, (_, lang, txt) in enumerate(lines):
        if lang == "en":
            for k, w in enumerate(_norm(txt)):
                sw.append(w)
                idx.append((i, k))
    hw, ht = [], []
    for s, e, w in words:
        for t in _norm(w):
            hw.append(t)
            ht.append((s, e))
    hit, n_hit = {}, 0
    for a, b, n in difflib.SequenceMatcher(None, sw, hw, autojunk=False).get_matching_blocks():
        n_hit += n
        if n >= 3:  # 한두 단어짜리 우연한 일치는 자리로 쓰지 않는다
            for j in range(n):
                hit[idx[a + j]] = ht[b + j]
    return hit, n_hit / max(1, len(sw))


def find_cues(voice, lines, starts, words=None):
    """효과음 자리 → [(초, 종류)]. starts = {줄 번호: 시작 초}(확실히 아는 것 — 조각 경계 등), words = 음성 인식 결과."""
    hit = match_words(lines, words)[0] if words else {}
    cues = []

    def line_start(i):
        if i in starts:
            return quiet_point(voice, starts[i] - 0.3, starts[i] + 0.3)
        for k in (0, 1):
            if (i, k) in hit:
                return quiet_point(voice, hit[(i, k)][0] - 0.7, hit[(i, k)][0] + 0.06)
        return None

    for i, kind in find_segments(lines):
        t = line_start(i)
        if t is not None:
            cues.append((t, kind))
    for i, (_, lang, txt) in enumerate(lines):
        if lang != "en" or not COUNTDOWN.search(txt) or i + 1 >= len(lines) or lines[i + 1][1] != "en":
            continue  # 바로 뒤에 정답을 말하는 영어 줄이 있을 때만
        toks = _norm(txt)
        nums = [hit.get((i, len(toks) - 3 + j)) for j in range(3)]
        if all(nums):
            t = quiet_point(voice, nums[2][1] - 0.1, nums[2][1] + 0.7)
            cues += [(n[0], "tick") for n in nums] if t is not None else []
        else:
            t = quiet_point(voice, starts[i + 1] - 0.3, starts[i + 1] + 0.3) if i + 1 in starts else None
        if t is not None:
            cues.append((t, "answer"))
    return sorted(cues)


# ───────── 믹싱 ─────────
def _loop(bed, n, fade=SR // 2):
    """배경음악을 n 샘플 길이로 반복(이음새는 0.5초 크로스페이드)."""
    out = np.zeros(n, np.float32)
    up = np.sqrt(np.linspace(0, 1, fade, dtype=np.float32))
    pos = 0
    while pos < n:
        b = bed.copy()
        if pos:
            b[:fade] *= up
        b[-fade:] *= up[::-1]
        m = min(len(b), n - pos)
        out[pos:pos + m] += b[:m]
        pos += len(bed) - fade
    return out


def mix(voice, cues):
    """목소리(float, SR) + 효과음 자리 → 완성 트랙(float, SR)."""
    beds = [load_asset(b) for b in BEDS]
    fx = {"segment": load_asset("sting-segment") * _db(STING_DB), "game": load_asset("sting-game") * _db(STING_DB),
          "answer": load_asset("ding-answer") * _db(DING_DB), "tick": load_asset("tick") * _db(TICK_DB)}
    sec = lambda s: int(s * SR)

    # 1) 목소리 사이를 벌려 효과음 자리를 만든다 (코너 경계가 우선 — 0.5초 안에 겹치는 '딩'은 뺀다)
    edges = [t for t, k in cues if k in ("segment", "game")]
    cues = [(t, k) for t, k in cues if k != "answer" or all(abs(t - e) > 0.5 for e in edges)]
    parts, at, done, length = [np.zeros(sec(INTRO_SEC), np.float32)], [], 0, sec(INTRO_SEC)
    for t, kind in cues:
        p = min(len(voice), sec(t))
        parts.append(voice[done:p])
        length += p - done
        done = p
        at.append((length, kind))
        if kind in GAP_SEC:
            parts.append(np.zeros(sec(GAP_SEC[kind]), np.float32))
            length += sec(GAP_SEC[kind])
    parts += [voice[done:], np.zeros(sec(OUTRO_SEC), np.float32)]
    out = np.concatenate(parts)
    total, voice_end = len(out), len(out) - sec(OUTRO_SEC)

    # 2) 배경음악: 코너마다 다음 곡. 말할 때는 작게, 시작·코너 사이·끝에서만 크게
    secs = [0] + [p for p, k in at if k in ("segment", "game")] + [total]
    under, swell = _db(BED_DB), _db(SWELL_DB)
    for j, (s, e) in enumerate(zip(secs, secs[1:])):
        n = e - s
        if j == 0:
            pts = [(0, 0), (0.3, swell), (INTRO_SEC - 0.7, swell), (INTRO_SEC + 0.5, under)]
        else:
            gap = GAP_SEC["segment"]
            pts = [(0, 0), (0.8, 0), (gap - 0.2, under * 2.5), (gap + 0.8, under)]
        if e == total:
            v = (voice_end - s) / SR
            pts += [(v - 0.2, under), (v + 0.8, swell), (v + OUTRO_SEC - 3.5, swell), (v + OUTRO_SEC, 0)]
        else:
            pts += [(n / SR - 0.6, under), (n / SR, 0)]
        xs = np.maximum.accumulate([p[0] * SR for p in pts])
        out[s:e] += _loop(beds[j % len(beds)], n) * np.interp(np.arange(n), xs, [p[1] for p in pts]).astype(np.float32)

    # 3) 효과음
    for p, kind in at:
        x = fx[kind]
        p += sec(0.12) if kind in GAP_SEC else 0
        m = min(len(x), total - p)
        out[p:p + m] += x[:m]
    return out


def to_mp3(x, out, bitrate="64k"):
    """리미터(-1dBFS 쪽으로 넘치는 순간만 눌러 줌) → MP3."""
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "f32le", "-ac", "1", "-ar", str(SR), "-i", "-",
                    "-af", "volume=3dB,alimiter=limit=0.85:level=disabled", "-codec:a", "libmp3lame", "-b:a", bitrate, out],
                   input=x.astype("<f4").tobytes(), check=True, capture_output=True)


def produce(pieces, rate, lines, out, line_times=None):
    """목소리 조각 [(첫 줄 번호, pcm)] → 배경음악·효과음 입힌 MP3. 반환: 로그용 요약 dict.
    line_times = {줄 번호: 초} 를 주면(gTTS) 음성 인식 없이 그 시각을 쓴다(조각은 하나여야 한다)."""
    gap = np.zeros(int(0.3 * SR), np.float32)
    parts, starts, n = [], dict(line_times or {}), 0
    for j, (first, pcm) in enumerate(pieces):
        if j:
            starts[first] = (n + len(gap) / 2) / SR
            parts.append(gap)
            n += len(gap)
        x = level_voice(to_float(pcm, rate))
        parts.append(x)
        n += len(x)
    voice = np.concatenate(parts)
    words, cover = None, None
    if line_times is None:
        try:
            words = transcribe_words(voice)
            cover = match_words(lines, words)[1]
        except Exception as e:
            print(f"  ⚠️ 음성 인식 생략 ({type(e).__name__}: {str(e)[:120]}) — 효과음은 조각 경계에만 넣음")
    cues = find_cues(voice, lines, starts, words)
    to_mp3(mix(voice, cues), out)
    count = {k: sum(1 for _, c in cues if c == k) for k in ("segment", "game", "answer")}
    return {"stings": count["segment"] + count["game"], "dings": count["answer"], "coverage": cover,
            "want_stings": len(find_segments(lines)),
            "want_dings": sum(1 for a, b in zip(lines, lines[1:]) if a[1] == b[1] == "en" and COUNTDOWN.search(a[2]))}
