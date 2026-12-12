#!/usr/bin/env python3
"""
주간 라디오 오디오(TTS) 검사 / tests for scripts/build_radio_audio.py (2026-11-19 TTS 모델 3.8 이전).

검사 내용 / what is checked:
  - 기본 모델 = gemini-3.8-flash-tts (3.1-flash-tts-preview 는 2026-12-18 이후 종료 예정), 대체 = lite
  - TTS 호출 주소에 넘긴 모델이 그대로 들어간다
  - 429 '하루 한도(PerDay)' → 재시도 없이 바로 DailyQuotaExceeded(한도 숫자 포함) / 분당 429 → 재시도
  - 조각 나누기(plan_chunks): 호출 수 최소 · 최대 줄 수 지킴 · 빠지는 줄 없음 · 코너 경계 우선
  - 대체 단계: 기본 모델이 중간에 막히면 만든 조각은 유지하고 남은 조각만 대체 모델로(2026-12-12 gTTS 사고 재현)
  - episodes.json 에 실제로 쓴 모델 기록 · 모든 Gemini 모델 실패 + 폴백 금지면 보류(기존 회차 안 건드림)
  - 실행 사이 조각 보관(RADIO_PARTS_DIR): 다음 실행은 남은 조각만, 대본이 바뀐 조각은 새로
  - --if-needed: 이번 주 회차가 있으면 안 만들고, gTTS 회차면 다시 만든다
  - 믹싱 실패 시 목소리만이라도 발행
  - 샘플 모드: 지정 구간만 모델마다 합성, 한 모델 실패해도 계속, episodes.json·docs/radio 는 안 건드림
  - audio_stats: 길이·음량·무음 지표가 합성 신호에서 기대값
실행 / run:  python3 tests/test_radio_audio.py   (pytest 불필요, 네트워크 미사용)
"""
import array
import base64
import contextlib
import io
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import build_radio_audio as A  # noqa: E402

failures = []


def check(name, ok):
    print(("  ✅ " if ok else "  ❌ ") + name)
    if not ok:
        failures.append(name)


class FakeResp:
    def __init__(self, status, payload=None, text=""):
        self.status_code = status
        self._payload = payload
        self.text = text or json.dumps(payload or {})

    def json(self):
        return self._payload


def audio_payload(pcm=b"\x01\x00" * 8, rate=24000):
    return {"candidates": [{"content": {"parts": [{"inlineData": {
        "mimeType": f"audio/L16;codec=pcm;rate={rate}", "data": base64.b64encode(pcm).decode()}}]}}]}


def write_radio(td, n):
    lines = [f"{'민지' if i % 2 else '알렉스'}|{'ko' if i % 5 == 0 else 'en'}|Line number {i}." for i in range(n)]
    fp = os.path.join(td, "radio.html")
    open(fp, "w", encoding="utf-8").write(
        '<html><body>2026-W46<pre id="radio-src" hidden>' + "\n".join(lines) + "</pre></body></html>")
    return fp, [tuple(x.split("|", 2)) for x in lines]


def main():
    real_post, real_sleep = A.requests.post, A.time.sleep
    sleeps = []
    A.time.sleep = lambda s: sleeps.append(s)
    A.GEMINI_KEY = "test-key"
    try:
        # 1) 기본 모델
        print("1) 기본 모델")
        if not (os.environ.get("GEMINI_TTS_MODEL") or "").strip():
            check("기본 = gemini-3.8-flash-tts", A.TTS_MODEL == "gemini-3.8-flash-tts")
        if not (os.environ.get("GEMINI_TTS_FALLBACK_MODELS") or "").strip():
            check("대체 기본 = gemini-3.8-flash-lite-tts", A.TTS_FALLBACK_MODELS == ["gemini-3.8-flash-lite-tts"])
        check("종료 예정 모델(3.1 preview)은 기본/대체에 없음",
              all("3.1-flash-tts-preview" not in m for m in [A.TTS_MODEL] + A.TTS_FALLBACK_MODELS))

        # 2) 호출 주소에 모델이 들어간다
        print("2) 호출 주소")
        seen = {}

        def post_ok(url, **kw):
            seen["url"] = url
            seen["speakers"] = [c["speaker"] for c in kw["json"]["generationConfig"]["speechConfig"]
                                ["multiSpeakerVoiceConfig"]["speakerVoiceConfigs"]]
            return FakeResp(200, audio_payload())
        A.requests.post = post_ok
        cfgs = [{"speaker": "Minji", "voiceConfig": {}}, {"speaker": "Alex", "voiceConfig": {}}]
        pcm, rate = A._tts_chunk([("민지", "en", "Hi.")], cfgs, "m-test")
        check("주소 = models/m-test:generateContent", seen["url"].endswith("/models/m-test:generateContent"))
        check("PCM·rate 복원", pcm == b"\x01\x00" * 8 and rate == 24000)
        A._tts_chunk([("민지", "en", "Hi.")], cfgs)
        check("모델 생략 시 기본 모델 주소", seen["url"].endswith(f"/models/{A.TTS_MODEL}:generateContent"))

        # 3) 하루 한도 429 → 재시도 없음 / 분당 429 → 재시도
        print("3) 429 처리")
        calls = []
        day_body = ('{"error":{"code":429,"message":"You exceeded your current quota. * Quota exceeded for metric: '
                    'generativelanguage.googleapis.com/generate_content_free_tier_requests, limit: 10, model: x",'
                    '"details":[{"violations":[{"quotaId":"GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]}]}}')
        A.requests.post = lambda url, **kw: calls.append(url) or FakeResp(429, text=day_body)
        sleeps.clear()
        try:
            A._tts_chunk_retry([("민지", "en", "Hi.")], cfgs, "m-day")
            check("하루 한도 → DailyQuotaExceeded", False)
        except A.DailyQuotaExceeded as e:
            check("하루 한도 → DailyQuotaExceeded(한도 숫자 포함)", "하루 10회" in str(e) and "m-day" in str(e))
        check("하루 한도는 재시도 안 함(호출 1번·대기 0)", len(calls) == 1 and not sleeps)
        calls.clear()
        minute_body = '{"error":{"code":429,"quotaId":"GenerateRequestsPerMinutePerProjectPerModel-FreeTier"}}'
        A.requests.post = lambda url, **kw: calls.append(url) or FakeResp(429, text=minute_body)
        try:
            A._tts_chunk_retry([("민지", "en", "Hi.")], cfgs, "m-min", tries=3)
        except A.DailyQuotaExceeded:
            check("분당 429 는 일일 한도로 오인하지 않음", False)
        except RuntimeError:
            pass
        check("분당 429 는 재시도(3번 호출)", len(calls) == 3)

        # 3-1) 요청 형식: 3.8+ = 대사마다 part + speechMetadata.speaker (2026-11-19 실측 400 대응) / 3.1 = 한 덩어리
        print("3-1) 요청 형식·응답 오디오")
        chunk = [("민지", "en", "Hello, hello!"), ("알렉스", "en", "Hi Minji."), ("민지", "ko", "한 줄 정리예요.")]
        new = A._tts_body(chunk, cfgs, "gemini-3.8-flash-tts")
        parts = new["contents"][0]["parts"]
        check("3.8: 대사 수 = part 수", len(parts) == 3)
        check("3.8: part 마다 speaker(Minji/Alex) + style", [p["speechMetadata"]["speaker"] for p in parts] == ["Minji", "Alex", "Minji"]
              and all(p["speechMetadata"]["style"] for p in parts))
        check("3.8: 대사 글자는 그대로(지시문 섞지 않음)", [p["text"] for p in parts] == [t for _, _, t in chunk])
        check("3.8: 한국어 줄은 한국어 style", parts[2]["speechMetadata"]["style"] == A.STYLE_KO)
        check("3.8-lite 도 새 형식", "speechMetadata" in A._tts_body(chunk, cfgs, "gemini-3.8-flash-lite-tts")["contents"][0]["parts"][0])
        old = A._tts_body(chunk, cfgs, "gemini-3.1-flash-tts-preview")["contents"][0]["parts"]
        check("3.1: 한 덩어리('Minji: …' 줄)", len(old) == 1 and "Minji: Hello, hello!" in old[0]["text"] and "speechMetadata" not in old[0])
        check("목소리 설정은 두 형식 공통", new["generationConfig"]["speechConfig"]["multiSpeakerVoiceConfig"]["speakerVoiceConfigs"] == cfgs)
        import io as _io
        import wave as _wave
        buf = _io.BytesIO()
        with _wave.open(buf, "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(24000); w.writeframes(b"\x05\x00" * 100)
        pcm, rate = A._audio_to_pcm(buf.getvalue(), "audio/wav")
        check("WAV(RIFF) 응답 → 헤더 뺀 PCM·rate", pcm == b"\x05\x00" * 100 and rate == 24000)
        pcm, rate = A._audio_to_pcm(b"\x07\x00" * 10, "audio/L16;codec=pcm;rate=16000")
        check("헤더 없는 PCM 응답 → 그대로·mime 의 rate", pcm == b"\x07\x00" * 10 and rate == 16000)
        calls.clear()
        A.requests.post = lambda url, **kw: calls.append(url) or FakeResp(400, text='{"error":{"code":400,"message":"bad"}}')
        try:
            A._tts_chunk_retry(chunk, cfgs, "m-400")
            check("400 → NonRetryable", False)
        except A.NonRetryable:
            check("400 → NonRetryable", True)
        check("400 은 재시도 안 함(호출 1번)", len(calls) == 1)

        # 4-0) 조각 나누기
        print("4-0) 조각 나누기")
        for n in (1, 24, 25, 121, 180, 200):
            plan = A.plan_chunks([("민지", "en", "x")] * n)
            check(f"{n}줄: 빠짐·겹침 없음, 최대 {A.CHUNK_LINES}줄, 호출 수 최소",
                  [i for a, b in plan for i in range(a, b)] == list(range(n))
                  and max(b - a for a, b in plan) <= A.CHUNK_LINES and len(plan) == -(-n // A.CHUNK_LINES))
        seg_lines = [("민지", "en", "Game time! Ready?" if i == 22 else f"L{i}") for i in range(40)]
        check("코너 첫 줄에서 자른다", A.plan_chunks(seg_lines) == [(0, 22), (22, 40)])

        # 4) 대체 단계: 만든 조각은 살리고 남은 조각만 대체 모델로
        print("4) 대체 모델 단계")
        real_chunk = A._tts_chunk
        old_main, old_fb, old_chunk_lines = A.TTS_MODEL, A.TTS_FALLBACK_MODELS, A.CHUNK_LINES
        A.TTS_MODEL, A.TTS_FALLBACK_MODELS, A.CHUNK_LINES = "main-m", ["lite-m"], 2
        order = []

        def fake_chunk(chunk, cfgs, model=None):
            order.append((model, chunk[0][2]))
            if model == "main-m" and sum(m == "main-m" for m, _ in order) == 3:
                raise A.DailyQuotaExceeded("하루 한도")
            return (b"M" if model == "main-m" else b"L") * 4, 24000
        A._tts_chunk = fake_chunk
        lines6 = [("민지", "en", f"L{i}") for i in range(6)]
        done = A.gemini_tts_ladder(lines6)
        check("마지막 조각에서 막혀도 앞 조각 유지 + 남은 조각만 대체 모델",
              [(k, done[k][2]) for k in sorted(done)] == [((0, 2), "main-m"), ((2, 4), "main-m"), ((4, 6), "lite-m")])
        check("대체 모델은 남은 조각만 호출(한도 절약)", order == [("main-m", "L0"), ("main-m", "L2"), ("main-m", "L4"), ("lite-m", "L4")])
        # 4-1) 실행 사이 조각 보관: 1차 실행이 마지막 조각에서 두 모델 다 막힘 → 2차 실행은 그 조각만 (2026-12-12 두 번째 사고)
        with tempfile.TemporaryDirectory() as td:
            A.PARTS_DIR = os.path.join(td, "parts")
            try:
                calls2 = []

                def blocked_last(chunk, cfgs, model=None):
                    calls2.append((model, chunk[0][2]))
                    if chunk[0][2] == "L4":
                        raise A.DailyQuotaExceeded("하루 한도")
                    return b"P" * 4, 24000
                A._tts_chunk = blocked_last
                try:
                    A.gemini_tts_ladder(lines6)
                    check("1차 실행은 실패", False)
                except A.DailyQuotaExceeded:
                    check("1차 실행은 실패(조각 2개 보관)", len(os.listdir(A.PARTS_DIR)) == 4)
                calls2.clear()
                A._tts_chunk = lambda chunk, cfgs, model=None: calls2.append((model, chunk[0][2])) or (b"Q" * 4, 24000)
                done = A.gemini_tts_ladder(lines6)
                check("2차 실행은 남은 조각만 호출", calls2 == [("main-m", "L4")])
                check("보관 조각 + 새 조각이 제자리", [done[k][0] for k in sorted(done)] == [b"PPPP", b"PPPP", b"QQQQ"])
                calls2.clear()
                A.gemini_tts_ladder(lines6)
                check("같은 대본을 다시 만들면 호출 0번", calls2 == [])
                A.MODEL_FORCED, A.TTS_MODEL = True, "other-m"
                done = A.gemini_tts_ladder(lines6)
                check("모델을 직접 지정하면 다른 모델의 보관 조각은 안 씀(코덱스 리뷰)",
                      [m for m, _ in calls2] == ["other-m"] * 3 and {v[2] for v in done.values()} == {"other-m"})
                A.MODEL_FORCED, A.TTS_MODEL = False, "main-m"
                calls2.clear()
                A.gemini_tts_ladder(lines6)
                check("지정 없이 돌리면 기본·대체 모델이 아닌 조각은 안 씀", calls2 == [("main-m", "L0"), ("main-m", "L2"), ("main-m", "L4")])
                calls2.clear()
                edited = lines6[:2] + [("민지", "en", "바뀐 줄")] + lines6[3:]
                A.gemini_tts_ladder(edited)
                check("대본을 고치면 바뀐 조각만 새로 만들고 옛 조각은 지움",
                      calls2 == [("main-m", "바뀐 줄")] and len(os.listdir(A.PARTS_DIR)) == 6)
                with open(next(os.path.join(A.PARTS_DIR, f) for f in os.listdir(A.PARTS_DIR) if f.endswith(".pcm")), "wb") as f:
                    f.write(b"x")
                check("깨진 보관 파일은 쓰지 않음", len(A.load_parts(edited)) == 2)
            finally:
                A.PARTS_DIR, A.MODEL_FORCED = "", False
        A._tts_chunk = lambda chunk, cfgs, model=None: (_ for _ in ()).throw(RuntimeError(f"down {model}"))
        try:
            A.gemini_tts_ladder(lines6)
            check("전부 실패면 예외", False)
        except RuntimeError as e:
            check("전부 실패면 마지막 모델 예외 전파", "lite-m" in str(e))

        # 5) build_episode: episodes.json 에 쓴 모델 기록 / 폴백 금지면 보류 / --if-needed
        print("5) 에피소드 기록")
        with tempfile.TemporaryDirectory() as td:
            fp, _ = write_radio(td, 6)
            old_dir, old_mp3, old_docs, old_argv, old_gtts = A.RADIO_DIR, A.pcm_to_mp3, A.DOCS, sys.argv, A.gtts_voice
            A.RADIO_DIR, A.DOCS = os.path.join(td, "radio"), td
            os.makedirs(A.RADIO_DIR)
            import radio_mix
            old_produce = radio_mix.produce
            radio_mix.produce = lambda *a: (_ for _ in ()).throw(RuntimeError("mix down"))
            A.pcm_to_mp3 = lambda pcm, rate, out: open(out, "wb").write(b"voice-only")
            A._tts_chunk = fake_chunk
            order.clear()
            mp3 = os.path.join(A.RADIO_DIR, "ep-2026-W46.mp3")
            eps = lambda: json.load(open(os.path.join(A.RADIO_DIR, "episodes.json"), encoding="utf-8"))
            try:
                r = A.build_episode(fp, allow_fallback=False)
                check("회차 생성", r == ("2026-W46", "gemini", 6))
                check("episodes.json 에 실제 모델(둘 다) 기록", eps()[0].get("model") == "main-m+lite-m" and eps()[0]["engine"] == "gemini")
                check("믹싱이 실패해도 목소리만으로 발행", open(mp3, "rb").read() == b"voice-only")
                down = lambda chunk, cfgs, model=None: (_ for _ in ()).throw(RuntimeError("down"))
                A._tts_chunk = down
                check("모든 Gemini 실패 + 폴백 금지 → None", A.build_episode(fp, allow_fallback=False) is None)
                check("보류해도 기존 회차·목록은 그대로", open(mp3, "rb").read() == b"voice-only" and eps()[0]["engine"] == "gemini")

                def run(*argv):
                    buf = io.StringIO()
                    sys.argv = ["x", *argv]
                    with contextlib.redirect_stdout(buf):
                        try:
                            A.main()
                        except SystemExit:
                            pass
                    return buf.getvalue()
                check("--if-needed: gemini 회차가 있으면 안 만듦", "RADIO_STATUS=exists" in run("--if-needed"))
                check("보류 → RADIO_STATUS=deferred, 파일 줄 없음",
                      "RADIO_STATUS=deferred" in (o := run()) and "EPISODE_FILE" not in o)
                A.gtts_voice = lambda lines: (b"\x00\x00" * 10, 24000, {})
                check("--allow-gtts 면 gTTS 로라도 발행", "RADIO_STATUS=built" in run("--allow-gtts") and eps()[0]["engine"] == "gtts")
                A._tts_chunk = fake_chunk
                order.clear()
                o = run("--if-needed")
                check("--if-needed: gTTS 회차는 Gemini 로 다시 만듦",
                      "RADIO_STATUS=built" in o and "EPISODE_FILE=radio/ep-2026-W46.mp3" in o and eps()[0]["engine"] == "gemini")
            finally:
                A.RADIO_DIR, A.pcm_to_mp3, A.DOCS, sys.argv, A.gtts_voice = old_dir, old_mp3, old_docs, old_argv, old_gtts
                radio_mix.produce = old_produce
        A._tts_chunk = real_chunk
        A.TTS_MODEL, A.TTS_FALLBACK_MODELS, A.CHUNK_LINES = old_main, old_fb, old_chunk_lines

        # 6) audio_stats: 1초 무음 + 1초 사각파(진폭 16384)
        print("6) audio_stats")
        rate = 24000
        a = array.array("h", [0] * rate + [16384 if (i // 20) % 2 else -16384 for i in range(rate)])
        if sys.byteorder == "big":
            a.byteswap()
        st = A.audio_stats(a.tobytes(), rate)
        check("길이 2.0초", st["sec"] == 2.0)
        check("무음 50%·최장 무음 1.0초", st["silence_pct"] == 50.0 and st["longest_silence"] == 1.0)
        check("peak -6.0 dBFS · RMS -9.0 dBFS", st["peak_dbfs"] == -6.0 and st["rms_dbfs"] == -9.0)
        check("빈 PCM 도 안전", A.audio_stats(b"", rate)["sec"] == 0.0)

        # 7) 샘플 모드: 구간·모델별 파일·실패 격리·docs 안 건드림
        print("7) 샘플 모드")
        with tempfile.TemporaryDirectory() as td:
            fp, lines = write_radio(td, 30)
            out_dir = os.path.join(td, "samples")
            got = []

            def fake_tts(window, model=None):
                got.append((model, list(window)))
                if model == "b-fail":
                    raise RuntimeError("Gemini TTS 404 [b-fail]: not found")
                return b"\x00\x10" * 24000, 24000
            real_tts, old_mp3, old_dir, old_finish = A.gemini_tts, A.pcm_to_mp3, A.RADIO_DIR, A.finish
            A.finish = lambda *a: None
            A.gemini_tts, A.RADIO_DIR = fake_tts, os.path.join(td, "radio-should-not-exist")
            A.pcm_to_mp3 = lambda pcm, rate, out: open(out, "wb").write(b"mp3")
            try:
                res = A.build_samples(fp, ["a", "b-fail", "c/x"], 10, 5, out_dir)
            finally:
                A.gemini_tts, A.pcm_to_mp3, A.finish = real_tts, old_mp3, old_finish
            check("모델마다 같은 구간(5~14줄)", all(w == lines[5:15] for _, w in got) and [m for m, _ in got] == ["a", "b-fail", "c/x"])
            check("실패 모델은 오류로 기록·나머지 계속", res[1][1] is None and "404" in res[1][2] and res[2][1] is not None)
            check("모델별 파일(이름 안전 처리)", sorted(os.listdir(out_dir)) == ["sample-a.mp3", "sample-c_x.mp3"])
            check("지표: 길이 1.0초·줄당 0.1초", res[0][1]["sec"] == 1.0 and res[0][1]["sec_per_line"] == 0.1)
            check("docs/radio·episodes.json 안 건드림", not os.path.exists(A.RADIO_DIR))
            A.RADIO_DIR = old_dir

        # 8-0) 시간 예산: 응답 없이 멈추는(timeout) 최악의 경우에도 예산 안에서 멈추고 대체 모델은 건너뜀
        #      (코덱스 리뷰 2026-11-19: 예산 없으면 두 모델 × (4×240초 + 180초) = 38분 > 작업 제한 40분 - 준비)
        print("8-0) 시간 예산")
        clock = [0.0]
        real_mono = A.time.monotonic
        A.time.monotonic = lambda: clock[0]
        A.time.sleep = lambda s: clock.__setitem__(0, clock[0] + s)
        urls = []

        def post_hang(url, **kw):
            urls.append(url)
            clock[0] += kw["timeout"]  # 응답 없이 timeout 까지 멈춤
            raise A.requests.exceptions.Timeout("read timed out")
        A.requests.post = post_hang
        old_main, old_fb, old_budget = A.TTS_MODEL, A.TTS_FALLBACK_MODELS, A.GEMINI_BUDGET_SEC
        A.TTS_MODEL, A.TTS_FALLBACK_MODELS, A.GEMINI_BUDGET_SEC = "main-m", ["lite-m"], 600
        try:
            A.gemini_tts_ladder([("민지", "en", "Hi.")] * 3)
            check("멈춤 → 예외", False)
        except A.TTSBudgetExceeded:
            check("멈춤 → TTSBudgetExceeded", True)
        except Exception as e:
            check(f"멈춤 → TTSBudgetExceeded (실제: {type(e).__name__})", False)
        check("예산(600초) 안에서 끝남", clock[0] <= 600)
        check("예산 소진 뒤 대체 모델은 부르지 않음", urls and all("/models/main-m:" in u for u in urls))
        check("예산은 호출이 끝나면 해제", A._deadline is None)
        A.TTS_MODEL, A.TTS_FALLBACK_MODELS, A.GEMINI_BUDGET_SEC = old_main, old_fb, old_budget
        A.time.monotonic = real_mono
        A.time.sleep = lambda s: sleeps.append(s)

        # 8) CLI --sample: 전부 실패면 종료 코드 ≠ 0
        print("8) CLI")
        with tempfile.TemporaryDirectory() as td:
            fp, _ = write_radio(td, 5)
            old_docs, real_tts = A.DOCS, A.gemini_tts
            A.DOCS = td
            A.gemini_tts = lambda window, model=None: (_ for _ in ()).throw(RuntimeError("down"))
            old_argv = sys.argv
            sys.argv = ["x", "--sample", "3", "--models", "a,b", "--out-dir", os.path.join(td, "s")]
            try:
                A.main()
                check("전부 실패 → SystemExit", False)
            except SystemExit as e:
                check("전부 실패 → SystemExit(메시지)", "모든 모델 샘플 실패" in str(e.code))
            finally:
                sys.argv, A.DOCS, A.gemini_tts = old_argv, old_docs, real_tts
    finally:
        A.requests.post, A.time.sleep = real_post, real_sleep

    print(f"\n{'ALL PASS' if not failures else 'FAILED: ' + ', '.join(failures)}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
