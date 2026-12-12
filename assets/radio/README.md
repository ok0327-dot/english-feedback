# 라디오 배경음악·효과음 / radio music & SFX

`scripts/radio_mix.py` 가 쓰는 소리 파일. **전부 CC0**(저작권 포기 — 공개·상업 사용 가능, 출처 표기 의무 없음)이고
24kHz mono Ogg 로 줄여 담았다. 받은 날짜: 2026-12-12.

| 파일 | 원본 | 만든 이 | 받은 곳 |
|---|---|---|---|
| `bed-chill.ogg` | Chill lofi inspired [loop edit] | omfgdude (loop: qubodup) | https://opengameart.org/content/chill-lofi-inspired-loop-edit |
| `bed-again.ogg` | Lofi again | omfgdude | https://opengameart.org/content/lofi-again |
| `bed-lobby.ogg` | In the Lobby | Umplix | https://opengameart.org/content/in-the-lobby |
| `sting-segment.ogg` | 85 Short music jingles — `jingles_STEEL10` | Kenney | https://opengameart.org/content/85-short-music-jingles |
| `sting-game.ogg` | 85 Short music jingles — `jingles_PIZZA10` | Kenney | 위와 같음 |
| `ding-answer.ogg` | Interface Sounds — `confirmation_001` | Kenney | https://opengameart.org/content/interface-sounds |
| `tick.ogg` | Interface Sounds — `tick_002` | Kenney | 위와 같음 |

바꾸려면 같은 이름으로 파일만 갈아 끼우면 된다(음량은 코드가 자동으로 맞춘다).
배경음악 크기는 환경변수 `RADIO_BED_DB`(기본 -19 = 목소리보다 19dB 작게)로 조절한다.
