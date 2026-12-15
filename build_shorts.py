#!/usr/bin/env python3
"""Shorts sample builder: 1080x1920 mp4 from background image + Korean TTS + burned subtitles.
Cue timing derived from silencedetect of the actual narration audio.
All text goes through textfile= + expansion=none so Korean, %, spaces and commas are literal."""

import os, subprocess

BG = "crypto-media-auto/shorts_bg.png"
VOICE = "crypto-media-auto/sample_shorts_voice.mp3"
OUT = "crypto-media-auto/sample_shorts.mp4"
FONT = "/usr/share/fonts/pickle-hwp/NotoSansCJKkr-Regular.ttf"
TMP = "crypto-media-auto/build"
DUR = 37.75

os.makedirs(TMP, exist_ok=True)

def tf(name, text):
    p = os.path.abspath(os.path.join(TMP, name))
    with open(p, "w", encoding="utf-8") as f:
        f.write(text)
    return p

def dt(path, size, color, x, y, enable=None, extra=""):
    s = (f"drawtext=fontfile={FONT}:textfile={path}:expansion=none:fontsize={size}:"
         f"fontcolor={color}:x={x}:y={y}:borderw={max(2, size//14)}:bordercolor=black@0.85{extra}")
    if enable:
        s += f":enable='between(t,{enable[0]},{enable[1]})'"
    return s

# (start, end, subtitle text, fontsize, y, color)
CUES = [
    (0.00, 3.20, "BTC  -4.34%\n하루 만에 4만 5천선", 92, 1385, "0xFF4D4D"),
    (3.25, 6.55, "45,623 달러\n지지선 45,000 바로 위", 72, 1410, "0xFFFFFF"),
    (6.59, 10.95, "연준 +0.25%p (12/9)\n오늘 22:30 미 PPI", 66, 1415, "0xFFFFFF"),
    (10.96, 14.40, "공포탐욕지수 5\n= 극단적 공포", 70, 1410, "0xFFFFFF"),
    (14.43, 19.70, "가격은 빠지는데\n미결제약정 +2.2%", 70, 1410, "0xFFFFFF"),
    (19.75, 23.85, "그런데 온체인은\n정반대였습니다", 72, 1410, "0xFFFFFF"),
    (23.86, 27.70, "양자 취약 주소에서\n$30B 이탈", 78, 1405, "0xFFFFFF"),
    (27.73, 30.10, "10년 잠든 물량도 이동", 66, 1430, "0xFFFFFF"),
    (30.12, 32.82, "거래소로 간 건\n3% 뿐", 78, 1405, "0x4DD0FF"),
    (32.84, 35.95, "공포는 가격에\n준비는 지갑에", 72, 1410, "0xFFFFFF"),
    (36.00, DUR, "수치·출처는 고정 댓글에\n※ 투자 조언 아님", 54, 1450, "0xD9D9D9"),
]

filters = [
    "scale=1080:1920:force_original_aspect_ratio=increase",
    "crop=1080:1920",
    "zoompan=z='min(1+0.00055*on,1.09)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s=1080x1920:fps=30",
    "drawbox=x=0:y=980:w=1080:h=740:color=black@0.18:t=fill",
    "drawbox=x=0:y=1180:w=1080:h=740:color=black@0.45:t=fill",
    dt(tf("top.txt", "BTCUSDT 무기한선물  45,623.30   -4.34%"), 34, "white@0.92", 54, 64),
    dt(tf("date.txt", "2026-12-15 11:30 KST · Binance"), 26, "white@0.62", 54, 112),
    dt(tf("chan.txt", "코인 한 스푼"), 32, "white@0.85", "(w-text_w-54)", 64),
]

for i, (a, b, txt, fs, y, color) in enumerate(CUES):
    filters.append(dt(tf(f"cue{i:02d}.txt", txt), fs, color, "(w-text_w)/2", y, (a, b), ":line_spacing=18"))

filters.append(dt(tf("credit.txt", "출처: Binance API · Chainalysis · Galaxy Research · Glassnode"),
                  24, "white@0.55", 54, 1836))
filters.append("drawbox=x=0:y=1912:w='iw*t/37.75':h=8:color=0xFF3B3B@0.9:t=fill")

cmd = [
    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
    "-loop", "1", "-framerate", "30", "-i", BG,
    "-i", VOICE,
    "-filter_complex", "[0:v]" + ",".join(filters) + "[v];[1:a]loudnorm=I=-16:TP=-1.5:LRA=11[a]",
    "-map", "[v]", "-map", "[a]",
    "-t", str(DUR + 0.25),
    "-c:v", "libx264", "-preset", "medium", "-crf", "21", "-pix_fmt", "yuv420p",
    "-c:a", "aac", "-b:a", "128k", "-shortest",
    OUT,
]
print("running ffmpeg...")
r = subprocess.run(cmd, capture_output=True, text=True)
if r.returncode != 0:
    open("/tmp/ff_err.txt", "w").write(r.stderr)
    print("FAILED rc", r.returncode)
else:
    print("ok ->", OUT)
