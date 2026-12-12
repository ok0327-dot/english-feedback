#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
🎧 주간 라디오 오디오(MP3) 생성기 / Weekly radio audio.

docs/radio.html 의 <pre id="radio-src"> 대본(진행자|lang|문장)을 읽어
실제 음성 MP3를 만든다:
  1) 목소리: Gemini 멀티스피커 TTS(두 진행자 다른 목소리, 한/영 자동).
     기본 모델이 중간에 막히면(일일 한도 등) 만든 조각은 그대로 두고 남은 조각만 대체 모델로 이어 만든다(목소리 이름은 같음).
     (2026-12-12 실제 사고: 7조각 중 6개를 두 번 만들고도 다 버려 기계음 gTTS 로 나갔다.)
  2) 믹싱: radio_mix.py — 배경음악·코너 징글·정답음. 믹싱이 실패하면 목소리만으로 낸다.
  3) Gemini 가 끝까지 안 되면 기본은 '발행 보류'(다음 날 자동 재시도). --allow-gtts 일 때만 gTTS 폴백(두 사람 목소리 높이를 다르게).
→ docs/radio/ep-YYYY-Www.mp3 저장 + docs/radio/episodes.json 갱신.

자격증명: GEMINI_API_KEY(env, 기존 시크릿 재사용).
모델: GEMINI_TTS_MODEL(기본 gemini-3.8-flash-tts) → 실패 시 GEMINI_TTS_FALLBACK_MODELS(쉼표, 기본 gemini-3.8-flash-lite-tts).
의존성: requests, gTTS, numpy, faster-whisper + ffmpeg.

CLI:  python3 scripts/build_radio_audio.py                # 현재 주(docs/radio.html)
      python3 scripts/build_radio_audio.py --if-needed    # 이번 주 회차가 이미 제대로(gemini) 있으면 아무것도 안 함
      python3 scripts/build_radio_audio.py --allow-gtts   # Gemini 실패 시 보류하지 않고 gTTS 로라도 발행
      python3 scripts/build_radio_audio.py --week 2026-W25  # 아카이브 특정 주
      python3 scripts/build_radio_audio.py --backfill       # MP3 없는 아카이브 전 주차 (Gemini 전용, 실패 주는 건너뜀)
      python3 scripts/build_radio_audio.py --sample 20 --start 14 --models a,b --out-dir DIR
            # 🧪 모델 비교: 같은 대본 일부(N줄)를 모델마다 합성해 DIR/sample-<모델>.mp3(+ -mix.mp3 = 배경음악·효과음 입힌 것) + 길이·음량·무음 지표.
            #    episodes.json·docs/ 는 건드리지 않고 gTTS 폴백도 없다.
"""
import os, sys, re, html, json, base64, wave, io, glob, hashlib, math, time, subprocess, tempfile, datetime
import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DOCS = os.path.join(ROOT, "docs")
RADIO_DIR = os.path.join(DOCS, "radio")
KST = datetime.timezone(datetime.timedelta(hours=9))

GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
# 빈 문자열(env는 설정됐지만 값이 없음 — 워크플로우 dispatch 기본값)도 기본 모델로 처리.
# 2026-11-19: gemini-3.1-flash-tts-preview 는 공식 폐기표(ai.google.dev/gemini-api/docs/deprecations)상
# 가장 이른 종료일 2026-12-18, 대체 = gemini-3.8-flash-tts / gemini-3.8-flash-lite-tts → 3.8 로 이전.
MODEL_FORCED = bool((os.environ.get("GEMINI_TTS_MODEL") or "").strip())  # 사람이 모델을 직접 골랐나
TTS_MODEL = (os.environ.get("GEMINI_TTS_MODEL") or "").strip() or "gemini-3.8-flash-tts"
# 기본 모델이 실패하면 차례로 시도할 대체 모델. 일일 한도는 모델마다 따로라 lite 는 기본 모델 한도와 별개다.
TTS_FALLBACK_MODELS = [m.strip() for m in (os.environ.get("GEMINI_TTS_FALLBACK_MODELS")
                                           or "gemini-3.8-flash-lite-tts").split(",") if m.strip()]
# 진행자 → (TTS용 ASCII 라벨, Gemini 프리빌트 보이스)
SPEAKERS = {"민지": ("Minji", "Kore"), "알렉스": ("Alex", "Puck")}


def parse_radio_html(path=None):
    """radio.html 또는 아카이브(radio-YYYY-Www.html)에서 (week, 대사 lines) 추출."""
    path = path or os.path.join(DOCS, "radio.html")
    t = open(path, encoding="utf-8").read()
    m = re.search(r'<pre id="radio-src"[^>]*>(.*?)</pre>', t, re.S)
    if not m:
        sys.exit(f"❌ {os.path.basename(path)} 에서 <pre id=\"radio-src\"> 를 찾지 못함")
    raw = html.unescape(m.group(1)).strip()
    lines = []
    for ln in raw.splitlines():
        ln = ln.strip()
        if not ln:
            continue
        parts = ln.split("|", 2)
        if len(parts) == 3 and parts[0] and parts[1]:
            lines.append((parts[0], parts[1], parts[2]))
    mw = re.search(r"(20\d\d-W\d\d)", os.path.basename(path)) or re.search(r"(20\d\d-W\d\d)", t)
    week = mw.group(1) if mw else "latest"
    return week, lines


# 한 TTS 호출당 최대 대사 줄 수. 무료 한도가 하루 10회/모델뿐이라 호출 수를 줄인다(120줄 = 5회, 200줄 = 9회).
CHUNK_LINES = int(os.environ.get("TTS_CHUNK_LINES", "24"))


def plan_chunks(lines):
    """대본 → [(시작 줄, 끝 줄)]. 호출 수는 최소로, 길이는 고르게, 되도록 코너 경계에서 자른다
    (이음새가 코너 징글에 가려지고, 징글 자리도 정확해진다)."""
    n, k = len(lines), math.ceil(len(lines) / CHUNK_LINES)
    if k <= 1:
        return [(0, n)] if n else []
    try:
        from radio_mix import find_segments
        seg = {i for i, _ in find_segments(lines)}
    except ImportError:  # numpy 없음
        seg = set()
    avg = n / k
    best = {0: (0.0, [])}  # 끝 줄 → (비용, 자른 자리들)
    for _ in range(k):
        nxt = {}
        for s0, (c, cuts) in best.items():
            for e in range(s0 + 1, min(n, s0 + CHUNK_LINES) + 1):
                v = c + ((e - s0 - avg) / avg) ** 2 + (0 if e in seg or e == n else 0.15)
                if e not in nxt or v < nxt[e][0]:
                    nxt[e] = (v, cuts + [e])
        best = nxt
    cuts = best[n][1]
    return list(zip([0] + cuts, cuts))


class DailyQuotaExceeded(RuntimeError):
    """모델의 '하루' 요청 한도 소진(429 · PerDay). 기다려도 오늘은 안 풀리므로 재시도하지 않는다."""


class TTSBudgetExceeded(RuntimeError):
    """Gemini 합성에 쓸 전체 시간 예산 소진 → 더 재시도·다른 모델 없이 gTTS 로 넘어간다."""


# Gemini 합성(모든 모델·재시도 합계) 시간 예산. 응답 없이 멈추는 최악의 경우에도
# 준비 + 이 예산 + gTTS 가 워크플로 제한(40분) 안에 끝나게 한다. 정상 9청크 ≈ 9분, lite 다시 합성 포함 ≈ 18분.
GEMINI_BUDGET_SEC = float(os.environ.get("GEMINI_TTS_BUDGET_SEC", "1500"))
_deadline = None  # gemini_tts_ladder 가 설정. None = 예산 없음(샘플 모드·단독 호출)


def _remaining():
    return float("inf") if _deadline is None else _deadline - time.monotonic()


class NonRetryable(RuntimeError):
    """다시 보내도 같은 결과인 요청 오류(400·401·403·404 등) — 재시도하지 않고 다음 모델로."""


# 대본 전체에 거는 말투 지시. 옛 모델(대본 한 덩어리)은 맨 앞 안내문으로, 3.8+ 는 대사마다 style 로 붙인다.
STYLE_EN = ("warm, lively two-host learning podcast; natural and expressive, genuine back-and-forth energy; "
            "relaxed and clear pace for an English learner (A2-B1 level)")
STYLE_KO = "warm and clear; speak this short Korean reminder line natively in Korean"


def _legacy_tts_format(model):
    """3.1·2.5 TTS = 대본 한 덩어리('이름: 대사' 줄) 형식. 3.8+ 는 대사마다 part + speechMetadata.speaker 필수
    (안 붙이면 400 'Multi-speaker generation requests must specify speech_metadata.speaker…', 2026-11-19 실측)."""
    return re.search(r"gemini-(2\.5|3\.1)-", model) is not None


def _tts_body(chunk, cfgs, model):
    speech = {"responseModalities": ["AUDIO"],
              "speechConfig": {"multiSpeakerVoiceConfig": {"speakerVoiceConfigs": cfgs}}}
    if _legacy_tts_format(model):
        transcript = ("Read this radio dialogue as a " + STYLE_EN + ". "
                      "Mostly English, with short Korean reminder lines spoken natively in Korean:\n" +
                      "\n".join(f"{SPEAKERS.get(sp, (sp, 'Kore'))[0]}: {txt}" for sp, _, txt in chunk))
        return {"contents": [{"parts": [{"text": transcript}]}], "generationConfig": speech}
    parts = [{"text": txt, "speechMetadata": {"speaker": SPEAKERS.get(sp, (sp, "Kore"))[0],
                                              "style": STYLE_KO if lang == "ko" else STYLE_EN}}
             for sp, lang, txt in chunk]
    return {"contents": [{"role": "user", "parts": parts}], "generationConfig": speech}


def _audio_to_pcm(data, mime):
    """응답 오디오 → (16-bit mono PCM, rate). 3.1 은 헤더 없는 PCM(audio/L16;rate=…), 3.8 은 기본이 WAV(RIFF 헤더)."""
    if data[:4] == b"RIFF":
        with wave.open(io.BytesIO(data)) as w:
            if w.getsampwidth() != 2 or w.getnchannels() != 1:
                raise RuntimeError(f"예상 밖 WAV 형식 ({w.getnchannels()}ch · {8 * w.getsampwidth()}bit)")
            return w.readframes(w.getnframes()), w.getframerate()
    mm = re.search(r"rate=(\d+)", mime or "")
    return data, int(mm.group(1)) if mm else 24000


def _tts_chunk(chunk, cfgs, model=None):
    """대사 청크 하나 → (pcm_bytes, rate). Gemini 멀티스피커 TTS 단일 호출."""
    model = model or TTS_MODEL
    body = _tts_body(chunk, cfgs, model)
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    left = _remaining()
    if left < 10:
        raise TTSBudgetExceeded(f"Gemini TTS 시간 예산 소진 [{model}]")
    r = requests.post(url, headers={"x-goog-api-key": GEMINI_KEY, "Content-Type": "application/json"},
                      json=body, timeout=min(240, left))
    if r.status_code == 429 and "PerDay" in r.text:
        lim = re.search(r"limit: (\d+)", r.text)
        # 한도가 어떻게 세어지는지 로그로 남긴다(2026-12-12: 6회 만에 막혔다가 한 시간 안에 3회 더 풀림 — 원인 미확인)
        ids = ", ".join(sorted(set(re.findall(r'"quotaId":\s*"([^"]+)"', r.text))))
        wait = re.search(r'"retryDelay":\s*"([^"]+)"', r.text)
        print(f"  ℹ️ 429 상세 [{model}]: {ids or '?'} · retryDelay {wait.group(1) if wait else '?'}")
        raise DailyQuotaExceeded(f"Gemini TTS 429 일일 한도 소진 [{model}]"
                                 + (f" (하루 {lim.group(1)}회)" if lim else ""))
    if r.status_code != 200:
        detail = " ".join(r.text.split())[:300]  # f-string 안 백슬래시는 3.11 문법 오류 → 밖에서 정리
        msg = f"Gemini TTS {r.status_code} [{model}]: {detail}"
        raise (NonRetryable if r.status_code in (400, 401, 403, 404) else RuntimeError)(msg)
    j = r.json()
    parts = (j.get("candidates") or [{}])[0].get("content", {}).get("parts", [])
    for part in parts:
        inl = part.get("inlineData") or part.get("inline_data")
        if inl and inl.get("data"):
            return _audio_to_pcm(base64.b64decode(inl["data"]), inl.get("mimeType") or inl.get("mime_type"))
    raise RuntimeError("Gemini TTS 응답에 오디오(inlineData) 없음")


TTS_PACE_SEC = float(os.environ.get("TTS_PACE_SEC", "12"))  # 청크 사이 최소 간격(RPM 한도 회피)


def _tts_chunk_retry(chunk, cfgs, model=None, tries=4):
    """청크 TTS + 재시도(429 속도제한·일시 오류에 backoff). 실패 시 마지막 예외 전파.
    일일 한도 소진(DailyQuotaExceeded)은 기다려도 안 풀리므로 바로 전파 → 대체 모델로 넘어간다."""
    for attempt in range(tries):
        try:
            return _tts_chunk(chunk, cfgs, model)
        except (DailyQuotaExceeded, TTSBudgetExceeded, NonRetryable):
            raise
        except Exception as e:
            if attempt == tries - 1:
                raise
            wait = 30 * (attempt + 1)
            if _remaining() < wait + 10:  # 기다렸다 다시 해 볼 시간이 예산에 없음
                raise TTSBudgetExceeded(f"Gemini TTS 시간 예산 소진 — 재시도 중단 ({str(e)[:120]})") from e
            print(f"  ⚠️ TTS 재시도 {attempt + 1}/{tries - 1} ({str(e)[:160]}) — {wait}s 대기")
            time.sleep(wait)


def _voice_cfgs(lines):
    order = list(dict.fromkeys(sp for sp, _, _ in lines))
    return [{"speaker": SPEAKERS.get(sp, (sp, "Kore"))[0],
             "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": SPEAKERS.get(sp, (sp, "Kore"))[1]}}}
            for sp in order[:2]]


# 만든 목소리 조각을 보관하는 폴더(워크플로가 actions/cache 로 실행 사이에 이어 준다). 비우면 보관 안 함.
# 한도에 막혀도 다음 실행은 남은 조각만 만들고, 대본이 같으면 믹싱만 다시 할 때 한도를 쓰지 않는다.
PARTS_DIR = os.environ.get("RADIO_PARTS_DIR", "").strip()


def _part_path(chunk, cfgs):
    """대사·목소리 설정이 같을 때만 같은 파일 → 대본을 고치면 바뀐 조각만 새로 만든다."""
    key = json.dumps([chunk, cfgs, STYLE_EN, STYLE_KO], ensure_ascii=False)
    return os.path.join(PARTS_DIR, hashlib.sha256(key.encode()).hexdigest()[:24])


def load_parts(lines):
    """보관된 조각 → {(시작, 끝): (pcm, rate, 모델)}. 깨진 파일은 없는 것으로 친다.
    모델을 직접 지정한 실행은 그 모델이 만든 조각만, 평소 실행은 기본·대체 모델이 만든 조각만 쓴다."""
    done, keep = {}, set()
    allowed = {TTS_MODEL} if MODEL_FORCED else {TTS_MODEL, *TTS_FALLBACK_MODELS}
    for s, e in plan_chunks(lines) if PARTS_DIR else []:
        p = _part_path(lines[s:e], _voice_cfgs(lines))
        keep |= {p + ".json", p + ".pcm"}
        try:
            meta = json.load(open(p + ".json", encoding="utf-8"))
            pcm = open(p + ".pcm", "rb").read()
            if pcm and len(pcm) == meta["bytes"] and meta["model"] in allowed:
                done[(s, e)] = (pcm, meta["rate"], meta["model"])
        except (OSError, ValueError, KeyError):
            continue
    for p in glob.glob(os.path.join(PARTS_DIR, "*")) if PARTS_DIR else []:
        if p not in keep:  # 지난 주·고치기 전 대본의 조각은 버려 보관함이 커지지 않게
            os.remove(p)
    if done:
        print(f"♻️ 지난 실행에서 만든 조각 {len(done)}개 재사용")
    return done


def save_part(chunk, cfgs, pcm, rate, model):
    if not PARTS_DIR:
        return
    os.makedirs(PARTS_DIR, exist_ok=True)
    p = _part_path(chunk, cfgs)
    open(p + ".pcm", "wb").write(pcm)
    json.dump({"rate": rate, "model": model, "bytes": len(pcm)}, open(p + ".json", "w", encoding="utf-8"))


def _synth(lines, model, done):
    """아직 없는 조각만 합성해 done[(시작, 끝)] = (pcm, rate, 모델) 에 채운다. 중간에 실패해도 만든 조각은 남는다."""
    if not GEMINI_KEY:
        raise RuntimeError("GEMINI_API_KEY 미설정")
    cfgs, plan = _voice_cfgs(lines), plan_chunks(lines)
    for i, (s, e) in enumerate(plan):
        if (s, e) in done:
            continue
        if done:
            time.sleep(TTS_PACE_SEC)  # 속도 제한(RPM) 회피용 페이싱
        pcm, rate = _tts_chunk_retry(lines[s:e], cfgs, model)
        done[(s, e)] = (pcm, rate, model or TTS_MODEL)
        save_part(lines[s:e], cfgs, pcm, rate, model or TTS_MODEL)
        print(f"  …TTS 청크 {i + 1}/{len(plan)} ({len(pcm)//1024}KB · {s}~{e - 1}줄 · {model or TTS_MODEL})")


def _join(done):
    """조각들 → (pcm, rate). 사이에 300ms 무음."""
    rate = next(iter(done.values()))[1]
    return (b"\x00\x00" * int(0.3 * rate)).join(done[k][0] for k in sorted(done)), rate


def gemini_tts(lines, model=None):
    """한 모델로만 합성 → (pcm_bytes, rate). 샘플 비교용."""
    done = {}
    _synth(lines, model, done)
    return _join(done)


def gemini_tts_ladder(lines):
    """기본 모델 → 대체 모델 순으로 합성 → {(시작 줄, 끝 줄): (pcm, rate, 모델)}.
    한 모델이 중간에 막히면 만든 조각은 그대로 두고 남은 조각만 다음 모델로 이어 만든다."""
    global _deadline
    models = list(dict.fromkeys([TTS_MODEL] + TTS_FALLBACK_MODELS))
    last, done = None, load_parts(lines)
    _deadline = time.monotonic() + GEMINI_BUDGET_SEC
    try:
        for i, model in enumerate(models):
            try:
                _synth(lines, model, done)
                if len({r for _, r, _ in done.values()}) != 1:
                    raise RuntimeError("조각마다 sample rate 가 다름")
                return done
            except Exception as e:
                last = e
                if isinstance(e, TTSBudgetExceeded) or _remaining() < 60:
                    print(f"⚠️ {model} 실패 ({str(e)[:160]}) — Gemini 시간 예산이 남지 않아 대체 모델은 건너뜀")
                    break
                if i + 1 < len(models):
                    print(f"⚠️ {model} 실패 ({str(e)[:160]}) → 남은 조각만 대체 모델 {models[i + 1]} 로 이어 합성 (완성 {len(done)}개 유지)")
    finally:
        _deadline = None
    raise last


def pcm_to_mp3(pcm, rate, out):
    """PCM(16-bit mono) → MP3(48k mono, 믹싱 없이 목소리만). ffmpeg 우선, 없으면 lameenc(순수 파이썬) 폴백."""
    try:
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
            w = wave.open(tf, "wb")
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate); w.writeframes(pcm); w.close()
            wavpath = tf.name
        subprocess.run(["ffmpeg", "-y", "-i", wavpath, "-ac", "1", "-codec:a", "libmp3lame", "-b:a", "48k", out],
                       check=True, capture_output=True)
        os.remove(wavpath)
    except FileNotFoundError:  # ffmpeg 없음 (로컬 실행 등)
        import lameenc
        enc = lameenc.Encoder()
        enc.set_bit_rate(48); enc.set_in_sample_rate(rate); enc.set_channels(1); enc.set_quality(2)
        data = enc.encode(pcm) + enc.flush()
        open(out, "wb").write(bytes(data))


def gtts_voice(lines):
    """gTTS 로 줄마다 합성 → (pcm, rate, {줄 번호: 시작 초}). gTTS 는 언어마다 목소리가 하나뿐이라
    그대로 쓰면 한 사람이 두 역할을 하는 것처럼 들린다 → 알렉스는 목소리를 낮춰 두 사람으로 구분한다."""
    from gtts import gTTS
    rate, out, at = 24000, [b"\x00\x00" * 7200], {}
    for i, (sp, lang, txt) in enumerate(lines):
        if not txt.strip():
            continue
        buf = io.BytesIO()
        gTTS(text=txt, lang=("ko" if lang == "ko" else "en")).write_to_fp(buf)
        low = ["-af", f"aresample={rate},asetrate={rate}*0.78,aresample={rate},atempo=1.28"] if sp == "알렉스" else []
        pcm = subprocess.run(["ffmpeg", "-v", "error", "-i", "-", *low, "-f", "s16le", "-ac", "1", "-ar", str(rate), "-"],
                             input=buf.getvalue(), capture_output=True, check=True).stdout
        at[i] = sum(map(len, out)) / 2 / rate - 0.125  # 앞 쉼(250ms)의 가운데
        out += [pcm, b"\x00\x00" * (rate // 4)]
    return b"".join(out), rate, at


def finish(pieces, rate, lines, out, line_times=None):
    """목소리 조각 → 배경음악·효과음 입힌 MP3. 믹싱이 안 되면 목소리만이라도 낸다(합성 한도를 다시 쓰지 않게)."""
    try:
        import radio_mix
        r = radio_mix.produce(pieces, rate, lines, out, line_times)
        cover = "" if r["coverage"] is None else f" · 대본 일치 {r['coverage']:.0%}"
        print(f"🎚️ 믹싱: 배경음악 + 징글 {r['stings']}/{r['want_stings']} · 정답음 {r['dings']}/{r['want_dings']}{cover}")
        if r["coverage"] is not None and r["coverage"] < 0.85:
            print("⚠️ 대본 일치가 낮음 — 빠지거나 잘못 읽은 대사가 있을 수 있으니 들어 보고 확인")
        return True
    except Exception as e:
        print(f"⚠️ 믹싱 실패 ({type(e).__name__}: {str(e)[:200]}) → 배경음악·효과음 없이 목소리만")
        pcm_to_mp3((b"\x00\x00" * int(0.3 * rate)).join(p for _, p in pieces), rate, out)
        return False


def update_episodes(week, engine, nlines, model=None):
    """episodes.json 에 항목 추가/교체(최신순) + 오래된 mp3 정리. model = 실제로 쓴 TTS 모델(gTTS 면 None)."""
    epf = os.path.join(RADIO_DIR, "episodes.json")
    eps = []
    if os.path.exists(epf):
        try:
            eps = json.load(open(epf, encoding="utf-8"))
        except Exception:
            eps = []
    eps = [e for e in eps if e.get("week") != week]
    ep = {"week": week, "date": datetime.datetime.now(KST).strftime("%Y-%m-%d"),
          "file": f"ep-{week}.mp3", "engine": engine, "lines": nlines}
    if model:
        ep["model"] = model
    eps.append(ep)
    eps.sort(key=lambda e: e.get("week", ""), reverse=True)

    KEEP = int(os.environ.get("RADIO_KEEP", "16"))
    keep_files = {e["file"] for e in eps[:KEEP]}
    eps = eps[:KEEP]
    for fn in os.listdir(RADIO_DIR):
        if fn.endswith(".mp3") and fn not in keep_files:
            try:
                os.remove(os.path.join(RADIO_DIR, fn))
                print(f"  🗑 오래된 에피소드 정리: {fn}")
            except OSError:
                pass
    json.dump(eps, open(epf, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


def build_episode(html_path, allow_fallback):
    """한 주차 페이지 → MP3. 성공 시 (week, engine, 줄수), 실패 시 None(기존 파일은 그대로)."""
    week, lines = parse_radio_html(html_path)
    if not lines:
        print(f"⚠️ {week}: 대본 라인 없음 — 건너뜀")
        return None
    out = os.path.join(RADIO_DIR, f"ep-{week}.mp3")
    try:
        done = gemini_tts_ladder(lines)
        engine, model = "gemini", "+".join(dict.fromkeys(done[k][2] for k in sorted(done)))
        rate = next(iter(done.values()))[1]
        finish([(k[0], done[k][0]) for k in sorted(done)], rate, lines, out)
    except Exception as e:
        if not allow_fallback:
            print(f"⚠️ {week}: Gemini TTS 실패 ({str(e)[:160]}) — 기계음으로 대신하지 않고 보류")
            return None
        print(f"⚠️ Gemini TTS 실패 ({e}) → gTTS 폴백")
        engine, model = "gtts", None
        pcm, rate, at = gtts_voice(lines)
        finish([(0, pcm)], rate, lines, out, at)
    update_episodes(week, engine, len(lines), model)
    size_kb = os.path.getsize(out) // 1024
    print(f"✅ {engine} TTS{' (' + model + ')' if model else ''} · docs/radio/ep-{week}.mp3 · {size_kb}KB · {len(lines)}줄")
    return week, engine, len(lines)


def episode_ready(week):
    """그 주 회차가 이미 Gemini 목소리로 만들어져 있나 (gTTS 로 나간 회차는 '다시 만들 대상')."""
    try:
        eps = json.load(open(os.path.join(RADIO_DIR, "episodes.json"), encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return any(e.get("week") == week and e.get("engine") == "gemini"
               and os.path.exists(os.path.join(RADIO_DIR, e.get("file", ""))) for e in eps)


def audio_stats(pcm, rate):
    """16-bit mono PCM → 비교용 지표: 길이(초)·평균 음량(RMS dBFS)·최대 음량(peak dBFS)·
    무음 비율(%)·가장 긴 무음(초). 무음 = 50ms 구간 RMS 가 -40 dBFS 미만."""
    import array, math
    a = array.array("h")
    a.frombytes(pcm[:len(pcm) // 2 * 2])
    if sys.byteorder == "big":
        a.byteswap()
    n = len(a)
    if not n:
        return {"sec": 0.0, "rms_dbfs": -120.0, "peak_dbfs": -120.0, "silence_pct": 100.0, "longest_silence": 0.0}

    def db(v):
        return round(20 * math.log10(max(v, 1e-9) / 32768.0), 1)

    win = max(1, int(rate * 0.05))
    thr = 32768.0 * 10 ** (-40 / 20)
    silent = longest = run = frames = 0
    for i in range(0, n, win):
        seg = a[i:i + win]
        frames += 1
        if math.sqrt(sum(x * x for x in seg) / len(seg)) < thr:
            silent += 1
            run += 1
            longest = max(longest, run)
        else:
            run = 0
    return {"sec": round(n / rate, 1),
            "rms_dbfs": db(math.sqrt(sum(x * x for x in a) / n)),
            "peak_dbfs": db(max(abs(min(a)), abs(max(a)))),
            "silence_pct": round(silent * 100 / frames, 1),
            "longest_silence": round(longest * win / rate, 2)}


def build_samples(html_path, models, n, start, out_dir):
    """🧪 모델 비교: 대본 lines[start:start+n] 을 모델마다 합성 → out_dir/sample-<모델>.mp3 + 지표 출력.
    episodes.json·docs/ 는 건드리지 않고 gTTS 폴백도 없다. 한 모델이 실패해도 나머지는 계속.
    반환: [(모델, 지표 dict 또는 None, 오류 문자열 또는 None)]"""
    week, lines = parse_radio_html(html_path)
    window = lines[start:start + n]
    if not window:
        sys.exit(f"❌ 샘플 구간이 비었음 (대본 {len(lines)}줄, start={start}, n={n})")
    os.makedirs(out_dir, exist_ok=True)
    ko = sum(1 for _, lang, _ in window if lang == "ko")
    chars = sum(len(t) for _, _, t in window)
    print(f"🧪 {week} 대본 {start}~{start + len(window) - 1}줄 ({len(window)}줄 · ko {ko}줄 · {chars}자) × 모델 {len(models)}개")
    results = []
    for i, model in enumerate(models):
        if i:
            time.sleep(TTS_PACE_SEC)
        try:
            pcm, rate = gemini_tts(window, model)
            out = os.path.join(out_dir, f"sample-{re.sub(r'[^A-Za-z0-9._-]', '_', model)}.mp3")
            pcm_to_mp3(pcm, rate, out)
            finish([(0, pcm)], rate, window, out[:-4] + "-mix.mp3")  # 실제 방송처럼 배경음악·효과음까지
            st = audio_stats(pcm, rate)
            st.update(rate=rate, sec_per_line=round(st["sec"] / len(window), 2),
                      chars_per_sec=round(chars / st["sec"], 1) if st["sec"] else 0.0,
                      kb=os.path.getsize(out) // 1024, file=os.path.basename(out))
            results.append((model, st, None))
            print(f"SAMPLE {model} · {st['sec']}초 · 줄당 {st['sec_per_line']}초 · 초당 {st['chars_per_sec']}자 · "
                  f"RMS {st['rms_dbfs']}dBFS · peak {st['peak_dbfs']}dBFS · 무음 {st['silence_pct']}% · "
                  f"최장 무음 {st['longest_silence']}초 · {st['kb']}KB")
        except Exception as e:
            results.append((model, None, str(e)[:300]))
            print(f"SAMPLE {model} · ❌ 실패: {str(e)[:300]}")
    base = next((st for _, st, _ in results if st), None)
    if base:
        for model, st, _ in results:
            if st and base["sec"]:
                print(f"  길이 비율 {model}: {st['sec'] / base['sec']:.2f} (첫 성공 모델 = 1.00)")
    return results


def main():
    args = sys.argv[1:]

    def opt(name, default):
        return args[args.index(name) + 1] if name in args else default

    if "--sample" in args:  # 🧪 모델 비교 — docs/radio/ 를 만들거나 건드리지 않는다
        models = [m.strip() for m in opt("--models", TTS_MODEL).split(",") if m.strip()]
        res = build_samples(os.path.join(DOCS, "radio.html"), models, int(opt("--sample", "20")),
                            int(opt("--start", "0")), opt("--out-dir", "radio-samples"))
        if not any(st for _, st, _ in res):
            sys.exit("❌ 모든 모델 샘플 실패")
        return

    os.makedirs(RADIO_DIR, exist_ok=True)
    targets = []  # (html_path, allow_fallback)
    if "--backfill" in args:
        # 아카이브 전 주차 중 MP3 없는 것만. 품질 보장 위해 gTTS 폴백 없이 Gemini 전용.
        for p in sorted(glob.glob(os.path.join(DOCS, "radio-20??-W??.html"))):
            wk = re.search(r"(20\d\d-W\d\d)", os.path.basename(p)).group(1)
            if not os.path.exists(os.path.join(RADIO_DIR, f"ep-{wk}.mp3")):
                targets.append((p, False))
        if not targets:
            print("백필 대상 없음 — 모든 아카이브에 MP3 존재"); return
        if "--limit" in args:  # 일일 무료 쿼터(10회/모델)에 맞춰 하루 N개 주차만
            targets = targets[:int(args[args.index("--limit") + 1])]
    elif "--week" in args:
        wk = args[args.index("--week") + 1]
        p = os.path.join(DOCS, f"radio-{wk}.html")
        targets.append((p if os.path.exists(p) else os.path.join(DOCS, "radio.html"), False))
    else:
        hub = os.path.join(DOCS, "radio.html")
        if "--if-needed" in args:
            wk = parse_radio_html(hub)[0]
            if episode_ready(wk):
                print(f"RADIO_STATUS=exists\nℹ️ {wk} 회차가 이미 있음 — 새로 만들지 않음")
                return
        targets.append((hub, "--allow-gtts" in args))

    done, last = 0, None
    for html_path, allow_fb in targets:
        r = build_episode(html_path, allow_fb)
        if r:
            done += 1; last = r
    if not last:
        print("RADIO_STATUS=deferred")
        sys.exit("❌ 생성된 에피소드 없음")
    # 워크플로우 호환 출력(마지막 에피소드 기준)
    print("RADIO_STATUS=built")
    print(f"EPISODE_FILE=radio/ep-{last[0]}.mp3")
    print(f"EPISODE_WEEK={last[0]}")
    print(f"🏁 총 {done}/{len(targets)}개 에피소드 생성 완료")


if __name__ == "__main__":
    main()
