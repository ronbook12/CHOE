#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
publish.py — 0원 크립토 시황 파이프라인 / 3단계: 발행 레이어

`output/<slot>/draft.json`(generate.py 산출물)을 읽어 3채널에 발행합니다.
  · 텔레그램 : Bot API sendMessage/sendPhoto (무료)
  · X(트위터) : API v2 POST /2/tweets, OAuth 1.0a 사용자 컨텍스트 (종량 과금)
  · 유튜브   : Data API videos.insert (선택, --video 파일 필요)

안전장치
  · 발행 직전에 초안을 '다시' 검증합니다(수치 대조·금지어). 파일이 손으로 바뀌었어도 막힙니다.
  · 검증 실패(status=blocked)면 기본은 발행 거부. 정말 필요하면 --force.
  · 같은 slot에 이미 발행한 기록이 있으면 건너뜁니다(중복 발행 방지). --force로 무시.
  · --dry-run 이면 아무것도 전송하지 않고, 전송될 내용·글자수·가중치만 보여줍니다.

환경변수
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID          (쉼표로 여러 chat_id 가능)
  X_API_KEY, X_API_SECRET, X_ACCESS_TOKEN, X_ACCESS_SECRET
  YOUTUBE_CLIENT_ID, YOUTUBE_CLIENT_SECRET, YOUTUBE_REFRESH_TOKEN  (선택)
  AFFILIATE_LINK, AFFILIATE_LABEL               (선택 — 텔레그램 인라인 버튼)

사용법
  python3 publish.py --dry-run
  python3 publish.py --dry-run --draft output/2026-12-15_1145/draft.json
  TELEGRAM_BOT_TOKEN=... TELEGRAM_CHAT_ID=... python3 publish.py --channels telegram
  python3 publish.py --channels telegram,x --draft ...
  python3 publish.py --channels youtube --video shorts.mp4 --privacy private
  python3 publish.py --alert "파이프라인 실패: collect 단계"   # 실패 알림만 전송

종료 코드
  0 = 성공(또는 dry-run 성공)
  2 = 검증 차단으로 발행 거부
  3 = 설정·입력 오류(키 없음, 파일 없음)
  4 = 발행 중 하나 이상 실패
"""

from __future__ import annotations

import argparse
import base64
import binascii
import csv
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))
TG_API = "https://api.telegram.org/bot{token}/{method}"
X_POST_URL = "https://api.x.com/2/tweets"
YT_TOKEN_URL = "https://oauth2.googleapis.com/token"
YT_UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=multipart&part=snippet,status"
LOG_PATH = "logs/publish_log.csv"

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:                                  # 같은 폴더의 generate.py 재사용(검증 로직 단일화)
    from generate import (banned_scan, build_allowed, verify_numbers, x_weight,
                          DISCLAIMER_TG, DISCLAIMER_X)
except Exception as e:                # noqa: BLE001
    print(f"[경고] generate.py 를 불러오지 못해 재검증을 건너뜁니다: {e}", file=sys.stderr)
    banned_scan = build_allowed = verify_numbers = x_weight = None


# ─────────────────────────────────────────────────────────────
# 공용
# ─────────────────────────────────────────────────────────────
def now_kst_str():
    return datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")


def http_json(url, *, method="POST", data=None, headers=None, timeout=30):
    body = None
    if data is not None:
        body = json.dumps(data).encode("utf-8") if not isinstance(data, bytes) else data
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            try:
                return json.loads(raw.decode("utf-8")), resp.status
            except json.JSONDecodeError:
                return {"raw": raw.decode("utf-8", "replace")}, resp.status
    except urllib.error.HTTPError as e:
        detail = e.read(1200).decode("utf-8", "replace")
        raise RuntimeError(f"HTTP {e.code}: {detail[:800]}")
    except (urllib.error.URLError, TimeoutError) as e:
        raise RuntimeError(f"연결 실패: {e}")


def mask(s: str) -> str:
    """공개 저장소 로그에 chat_id 같은 식별자가 그대로 남지 않게 가린다."""
    s = str(s)
    return s if len(s) <= 4 else "*" * (len(s) - 4) + s[-4:]


def log_row(slot, channel, status, ref="", note=""):
    os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
    new = not os.path.exists(LOG_PATH)
    with open(LOG_PATH, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["timestamp_kst", "slot", "channel", "status", "reference", "note"])
        w.writerow([now_kst_str(), slot, channel, status, ref, note[:300]])


def marker_path(draft_dir):
    return os.path.join(draft_dir, ".published.json")


def load_marker(draft_dir):
    p = marker_path(draft_dir)
    if os.path.exists(p):
        try:
            with open(p, encoding="utf-8") as f:
                return json.load(f)
        except json.JSONDecodeError:
            return {}
    return {}


def save_marker(draft_dir, marker):
    with open(marker_path(draft_dir), "w", encoding="utf-8") as f:
        json.dump(marker, f, ensure_ascii=False, indent=2)


# ─────────────────────────────────────────────────────────────
# selftest — OAuth 서명·HTML 변환·분할을 키 없이 검증
# ─────────────────────────────────────────────────────────────
def selftest() -> int:
    cases = []

    def t(name, cond, detail=""):
        cases.append((name, bool(cond), detail))

    # X 개발자 문서의 서명 예제(test vector)와 비교
    sig_header = oauth1_header(
        "POST", "https://api.twitter.com/1.1/statuses/update.json",
        "xvz1evFS4wEEPTGEFPHBog", "kAcSOqF21Fu85e7zjz7ZN2U4ZRhfV3WpwPAoE3Z7kBw",
        "370773112-GmHxMAgYyLbNEtIKZeRNFsMKPR9EyMZeS9weJAEb",
        "LswwdoUaIvS8ltyTt5jkRh4J50vUPVVHtR2YPi5kE",
        extra_params={"status": "Hello Ladies + Gentlemen, a signed OAuth request!",
                      "include_entities": "true"},
        nonce="kYjzVBB8Y0ZFabxSWbWovY3uYSQ2pTgmZeNu2VS4cg", timestamp="1318622958",
    )
    t("OAuth1.0a 서명이 공식 예제와 일치", "hCtSmYh%2BiHYCEqBWrE7C7hYmtUk%3D" in sig_header, sig_header[:160])

    html = md_to_tg_html("**굵게** & <b> 및 `코드`")
    t("HTML 변환·이스케이프", "<b>굵게</b> &amp; &lt;b&gt; 및 <code>코드</code>" == html, html)

    long = "\n\n".join(["가" * 500] * 10)
    parts = split_for_telegram(md_to_tg_html(long))
    t("4096자 초과 시 분할", len(parts) > 1 and all(len(p) <= 3800 for p in parts), [len(p) for p in parts])

    t("_enc 가 RFC3986 준수", _enc("a b!*'()~") == "a%20b%21%2A%27%28%29~", _enc("a b!*'()~"))

    print("\n── publish selftest ───────────────────────────────")
    fails = 0
    for name, ok, detail in cases:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + ("" if ok else f"  ← {detail}"))
        fails += 0 if ok else 1
    print(f"  결과: {len(cases)-fails}/{len(cases)} 통과")
    return 0 if fails == 0 else 1


# ─────────────────────────────────────────────────────────────
# 텔레그램
# ─────────────────────────────────────────────────────────────
def md_to_tg_html(text: str) -> str:
    """우리 초안의 마크다운 부분집합(**굵게**, `코드`)만 HTML로 변환하고 나머지는 이스케이프."""
    t = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    t = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", t, flags=re.S)
    t = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", t)
    return t


def split_for_telegram(html: str, limit: int = 3800):
    """4096자 제한 → 문단 경계에서 분할."""
    if len(html) <= limit:
        return [html]
    parts, buf = [], ""
    for para in html.split("\n\n"):
        cand = (buf + "\n\n" + para) if buf else para
        if len(cand) > limit:
            if buf:
                parts.append(buf)
            buf = para
        else:
            buf = cand
    if buf:
        parts.append(buf)
    return parts


def publish_telegram(draft, *, dry_run, image=None, force=False):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chats = [c.strip() for c in os.environ.get("TELEGRAM_CHAT_ID", "").split(",") if c.strip()]
    text = draft["telegram"]["text"]
    html = md_to_tg_html(text)
    chunks = split_for_telegram(html)
    buttons = None
    link = os.environ.get("AFFILIATE_LINK", "").strip()
    if link:
        buttons = {"inline_keyboard": [[{"text": os.environ.get("AFFILIATE_LABEL", "거래소 수수료 안내"),
                                         "url": link}]]}

    print(f"\n[텔레그램] 본문 {len(text)}자 → {len(chunks)}개 메시지"
          f"{' + 인라인 버튼' if buttons else ''}")
    if dry_run:
        print("  ── 전송 예정(HTML 변환 후 첫 600자) ──")
        print("  " + chunks[0][:600].replace("\n", "\n  "))
        if len(chunks) > 1:
            print(f"  … 이후 {len(chunks)-1}개 메시지 계속")
        return {"status": "dry-run", "messages": len(chunks), "chars": len(text)}

    if not token or not chats:
        raise RuntimeError("TELEGRAM_BOT_TOKEN 또는 TELEGRAM_CHAT_ID 가 없습니다. "
                           "README_SETUP.md 3단계를 참고하세요.")

    results = []
    for chat in chats:
        for i, chunk in enumerate(chunks):
            payload = {
                "chat_id": chat, "text": chunk, "parse_mode": "HTML",
                "link_preview_options": {"is_disabled": True},
                "disable_notification": i > 0,
            }
            if i == len(chunks) - 1 and buttons:
                payload["reply_markup"] = buttons
            res, _ = http_json(TG_API.format(token=token, method="sendMessage"),
                               data=payload, headers={"Content-Type": "application/json"})
            if not res.get("ok"):
                raise RuntimeError(f"telegram sendMessage 실패: {res}")
            mid = (res.get("result") or {}).get("message_id")
            results.append((chat, mid))
            print(f"  · 전송 완료 chat={mask(chat)} message_id={mid}")
            time.sleep(1.5)

    if image and os.path.exists(image):
        with open(image, "rb") as f:
            img = f.read()
        for chat in chats:
            boundary = "----cryptoauto" + secrets.token_hex(8)
            fields = {"chat_id": chat, "caption": md_to_tg_html(draft["telegram"]["body_md"])[:1000],
                      "parse_mode": "HTML"}
            body = b""
            for k, v in fields.items():
                body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n").encode()
            body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; "
                     f"filename=\"{os.path.basename(image)}\"\r\n"
                     f"Content-Type: {mimetypes.guess_type(image)[0] or 'image/png'}\r\n\r\n").encode()
            body += img + f"\r\n--{boundary}--\r\n".encode()
            res, _ = http_json(TG_API.format(token=token, method="sendPhoto"), data=body,
                               headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
            print(f"  · 카드 이미지 전송 {'완료' if res.get('ok') else '실패: ' + str(res)[:200]}")
    return {"status": "sent", "messages": len(chunks), "chats": [mask(c) for c in chats],
            "message_ids": [m for _, m in results]}


# ─────────────────────────────────────────────────────────────
# X (OAuth 1.0a — 표준 라이브러리로 직접 서명)
# ─────────────────────────────────────────────────────────────
def _enc(s) -> str:
    return urllib.parse.quote(str(s), safe="-._~")


def oauth1_header(method: str, url: str, consumer_key: str, consumer_secret: str,
                  token: str, token_secret: str, extra_params: dict | None = None,
                  nonce: str | None = None, timestamp: str | None = None) -> str:
    """OAuth 1.0a HMAC-SHA1 서명. JSON 본문은 서명 대상 파라미터에 포함하지 않는다(스펙대로)."""
    oauth = {
        "oauth_consumer_key": consumer_key,
        "oauth_nonce": nonce or secrets.token_hex(16),
        "oauth_signature_method": "HMAC-SHA1",
        "oauth_timestamp": timestamp or str(int(time.time())),
        "oauth_token": token,
        "oauth_version": "1.0",
    }
    params = dict(oauth)
    params.update(extra_params or {})
    param_str = "&".join(f"{_enc(k)}={_enc(v)}" for k, v in sorted(params.items()))
    base = "&".join([method.upper(), _enc(url), _enc(param_str)])
    key = f"{_enc(consumer_secret)}&{_enc(token_secret)}"
    sig = base64.b64encode(hmac.new(key.encode(), base.encode(), hashlib.sha1).digest()).decode()
    oauth["oauth_signature"] = sig
    return "OAuth " + ", ".join(f'{_enc(k)}="{_enc(v)}"' for k, v in sorted(oauth.items()))


def x_credentials():
    keys = {
        "consumer_key": os.environ.get("X_API_KEY", "").strip(),
        "consumer_secret": os.environ.get("X_API_SECRET", "").strip(),
        "token": os.environ.get("X_ACCESS_TOKEN", "").strip(),
        "token_secret": os.environ.get("X_ACCESS_SECRET", "").strip(),
    }
    return keys if all(keys.values()) else None


def publish_x(draft, *, dry_run, force=False):
    t1 = draft["x"]["tweet1"]
    t2 = draft["x"]["tweet2"]
    w1, w2 = x_weight(t1), x_weight(t2)
    print(f"\n[X] 트윗1 {w1}/280, 트윗2 {w2}/280")
    if dry_run:
        print("  ── 트윗1 ──\n  " + t1.replace("\n", "\n  "))
        print("  ── 트윗2(트윗1에 답글로 연결) ──\n  " + t2.replace("\n", "\n  "))
        return {"status": "dry-run", "weights": [w1, w2]}
    if w1 > 280 or w2 > 280:
        raise RuntimeError(f"가중치 초과(트윗1 {w1}, 트윗2 {w2}) — generate.py를 다시 실행하세요.")

    creds = x_credentials()
    if not creds:
        raise RuntimeError("X_API_KEY/X_API_SECRET/X_ACCESS_TOKEN/X_ACCESS_SECRET 중 일부가 없습니다.")
    headers = {
        "Authorization": oauth1_header("POST", X_POST_URL, **creds),
        "Content-Type": "application/json",
    }
    res, status = http_json(X_POST_URL, data={"text": t1}, headers=headers)
    if not (res.get("data") or {}).get("id"):
        raise RuntimeError(f"X 트윗1 실패: {res}")
    id1 = res["data"]["id"]
    print(f"  · 트윗1 게시 id={id1}")
    time.sleep(3)
    headers = {
        "Authorization": oauth1_header("POST", X_POST_URL, **creds),
        "Content-Type": "application/json",
    }
    res2, _ = http_json(X_POST_URL, data={"text": t2, "reply": {"in_reply_to_tweet_id": id1}},
                        headers=headers)
    id2 = (res2.get("data") or {}).get("id")
    if not id2:
        raise RuntimeError(f"트윗2 실패(트윗1은 게시됨 id={id1}): {res2}")
    print(f"  · 트윗2 게시 id={id2}")
    return {"status": "sent", "tweet1_id": id1, "tweet2_id": id2,
            "url": f"https://x.com/i/status/{id1}"}


# ─────────────────────────────────────────────────────────────
# 유튜브 (선택)
# ─────────────────────────────────────────────────────────────
def youtube_token():
    cid = os.environ.get("YOUTUBE_CLIENT_ID", "").strip()
    csec = os.environ.get("YOUTUBE_CLIENT_SECRET", "").strip()
    rt = os.environ.get("YOUTUBE_REFRESH_TOKEN", "").strip()
    if not (cid and csec and rt):
        return None
    body = urllib.parse.urlencode({
        "client_id": cid, "client_secret": csec, "refresh_token": rt,
        "grant_type": "refresh_token",
    }).encode()
    res, _ = http_json(YT_TOKEN_URL, data=body,
                       headers={"Content-Type": "application/x-www-form-urlencoded"})
    tok = res.get("access_token")
    if not tok:
        raise RuntimeError(f"YouTube 토큰 갱신 실패: {res}")
    return tok


def publish_youtube(draft, *, dry_run, video=None, privacy="private"):
    s = draft["shorts"]
    title = (s["title"] or "오늘의 크립토 시황")[:100]
    desc = (s["description"] or "")[:4900] + "\n\n" + " ".join(s.get("hashtags") or [])
    tags = [t.lstrip("#") for t in (s.get("hashtags") or [])] or ["비트코인", "BTC", "크립토"]
    print(f"\n[유튜브] 제목: {title}")
    print(f"  공개범위: {privacy} / 태그: {', '.join(tags)}")
    if dry_run:
        print(f"  ── 설명 미리보기 ──\n  {desc[:500].replace(chr(10), chr(10) + '  ')}")
        if video:
            print(f"  업로드 파일: {video} ({os.path.getsize(video)/1e6:.1f}MB)" if os.path.exists(video)
                  else f"  ! 파일 없음: {video}")
        else:
            print("  ! --video 로 mp4를 지정하지 않아 업로드는 생략됩니다.")
        return {"status": "dry-run", "title": title}

    tok = youtube_token()
    if not tok:
        print("  · YOUTUBE_* 키가 없어 업로드를 건너뜁니다.")
        print("    → README_SETUP.md 4-C의 '수동 업로드' 절차를 쓰거나, 키 3개를 Secrets에 추가하세요.")
        return {"status": "skipped", "reason": "no credentials"}
    if not video or not os.path.exists(video):
        raise RuntimeError(f"업로드할 영상 파일이 없습니다: {video}")

    meta = {
        "snippet": {
            "title": title, "description": desc, "tags": tags,
            "categoryId": "28", "defaultLanguage": "ko", "defaultAudioLanguage": "ko",
        },
        "status": {
            "privacyStatus": privacy, "selfDeclaredMadeForKids": False, "madeForKids": False,
        },
    }
    boundary = "====cryptoauto" + secrets.token_hex(8)
    with open(video, "rb") as f:
        vid = f.read()
    body = (f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n"
            f"{json.dumps(meta, ensure_ascii=False)}\r\n"
            f"--{boundary}\r\nContent-Type: video/mp4\r\n\r\n").encode()
    body += vid + f"\r\n--{boundary}--\r\n".encode()
    res, _ = http_json(YT_UPLOAD_URL, data=body, timeout=300, headers={
        "Authorization": f"Bearer {tok}",
        "Content-Type": f"multipart/related; boundary={boundary}",
    })
    yid = res.get("id")
    if not yid:
        raise RuntimeError(f"업로드 실패: {str(res)[:500]}")
    print(f"  · 업로드 완료 https://youtu.be/{yid} ({privacy})")
    return {"status": "sent", "video_id": yid, "url": f"https://youtu.be/{yid}", "privacy": privacy}


# ─────────────────────────────────────────────────────────────
# 재검증
# ─────────────────────────────────────────────────────────────
def reverify(draft, draft_dir):
    if not (verify_numbers and build_allowed):
        return {"status": "unverified", "note": "generate.py 없음"}
    raw_path = draft.get("raw_path") or "output/latest_raw.json"
    if not os.path.isabs(raw_path):
        # draft_dir 기준 상대경로도 시도
        cand = os.path.join(os.path.dirname(draft_dir.rstrip("/")), os.path.basename(raw_path))
        raw_path = cand if os.path.exists(cand) else raw_path
    if not os.path.exists(raw_path):
        return {"status": "unverified", "note": f"raw 파일 없음({raw_path})"}
    with open(raw_path, encoding="utf-8") as f:
        raw = json.load(f)
    allowed = build_allowed(raw)
    text = "\n".join([
        draft["telegram"]["body_md"], draft["x"]["tweet1"], draft["x"]["tweet2"],
        draft["shorts"]["narration"], draft["shorts"]["title"],
    ])
    num = verify_numbers(text, allowed, raw.get("assets") or {})
    banned = banned_scan(text)
    ok = not num["blocking"] and not banned["hard"]
    return {"status": "passed" if ok else "blocked", "blocking": num["blocking"],
            "hard_banned": banned["hard"]}


# ─────────────────────────────────────────────────────────────
# main
# ─────────────────────────────────────────────────────────────
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="3채널 발행 (dry-run 기본 지원)")
    ap.add_argument("--draft", default="output/latest_draft.json")
    ap.add_argument("--channels", default="telegram,x", help="telegram,x,youtube (쉼표)")
    ap.add_argument("--dry-run", action="store_true", help="아무것도 전송하지 않고 미리보기만")
    ap.add_argument("--force", action="store_true", help="검증 차단/중복 발행 기록 무시")
    ap.add_argument("--image", default=None, help="텔레그램 카드 이미지 경로(선택)")
    ap.add_argument("--video", default=None, help="유튜브 업로드할 mp4 경로(선택)")
    ap.add_argument("--privacy", default=os.environ.get("YOUTUBE_PRIVACY", "private"),
                    choices=["private", "unlisted", "public"])
    ap.add_argument("--alert", default=None, help="이 문구를 텔레그램으로 보내고 종료(실패 알림용)")
    ap.add_argument("--selftest", action="store_true", help="서명·변환 로직 자체 검증")
    args = ap.parse_args(argv)

    if args.selftest:
        return selftest()

    # 실패 알림 모드
    if args.alert:
        token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        chats = [c.strip() for c in os.environ.get("TELEGRAM_CHAT_ID", "").split(",") if c.strip()]
        msg = f"⚠️ 크립토 자동화 파이프라인 알림\n{args.alert}\n({now_kst_str()} KST)"
        if not token or not chats or args.dry_run:
            print(f"[알림 미전송] {msg}")
            return 0
        for chat in chats:
            http_json(TG_API.format(token=token, method="sendMessage"),
                      data={"chat_id": chat, "text": msg}, headers={"Content-Type": "application/json"})
        print("알림 전송 완료")
        return 0

    if not os.path.exists(args.draft):
        print(f"[입력 오류] 초안 파일이 없습니다: {args.draft}\n"
              f"  → 먼저 `python3 generate.py --mock` 또는 `python3 generate.py` 를 실행하세요.", file=sys.stderr)
        return 3
    with open(args.draft, encoding="utf-8") as f:
        draft = json.load(f)
    draft_dir = draft.get("dir") or os.path.dirname(args.draft) or "."
    slot = draft.get("slot") or os.path.basename(draft_dir)

    print(f"── 발행 준비 ────────────────────────────────────────")
    print(f"  초안   : {args.draft}")
    print(f"  slot   : {slot} / 모드 {draft.get('mode')}")
    print(f"  채널   : {args.channels}" + ("  [DRY-RUN]" if args.dry_run else ""))

    # 1) 재검증 (+ generate.py가 차단한 초안은 그대로 거부)
    rv = reverify(draft, draft_dir)
    print(f"  재검증 : {rv['status']}")
    gen_blocked = (draft.get("validation") or {}).get("status") == "blocked"
    if gen_blocked:
        print("  ! generate.py 단계에서 이미 차단된 초안입니다:")
        for r in ((draft.get("validation") or {}).get("blocking_reasons") or [])[:5]:
            print(f"    ✗ {r}")
    if rv["status"] == "blocked":
        for b in rv.get("blocking") or []:
            print(f"    ✗ '{b['text']}' — {b['reason']}")
        for w in rv.get("hard_banned") or []:
            print(f"    ✗ 금지어: {w}")
        if not args.force:
            print("\n[발행 거부] 검증을 통과하지 못했습니다. (--force 로 무시 가능하지만 권장하지 않습니다.)",
                  file=sys.stderr)
            log_row(slot, "-", "blocked", note=f"reverify: {len(rv.get('blocking') or [])} numeric")
            return 2
        print("  ! --force 로 검증 실패를 무시합니다.")
    elif gen_blocked and not args.force:
        print("\n[발행 거부] generate.py가 차단한 초안입니다. 초안을 고치거나 다시 생성하세요.", file=sys.stderr)
        log_row(slot, "-", "blocked", note="draft.validation.status=blocked")
        return 2

    # 2) 중복 발행 방지
    marker = load_marker(draft_dir)
    channels = [c.strip().lower() for c in args.channels.split(",") if c.strip()]
    if not args.dry_run and not args.force:
        already = [c for c in channels if marker.get(c, {}).get("status") == "sent"]
        if already:
            print(f"\n[건너뜀] 이미 발행된 채널: {', '.join(already)} (--force 로 재발행)")
            channels = [c for c in channels if c not in already]
            if not channels:
                return 0

    # 3) 채널별 발행
    results, failed = {}, []
    for ch in channels:
        try:
            if ch == "telegram":
                results[ch] = publish_telegram(draft, dry_run=args.dry_run, image=args.image)
            elif ch == "x":
                results[ch] = publish_x(draft, dry_run=args.dry_run)
            elif ch == "youtube":
                results[ch] = publish_youtube(draft, dry_run=args.dry_run, video=args.video,
                                              privacy=args.privacy)
            else:
                raise RuntimeError(f"알 수 없는 채널: {ch}")
        except Exception as e:                       # noqa: BLE001
            results[ch] = {"status": "failed", "error": str(e)}
            failed.append(ch)
            print(f"  ✗ {ch} 실패: {e}", file=sys.stderr)
            log_row(slot, ch, "failed", note=str(e))

    if not args.dry_run:
        for ch, r in results.items():
            if r.get("status") == "sent":
                marker[ch] = {"status": "sent", "at": now_kst_str(), **r}
                log_row(slot, ch, "sent", ref=r.get("url") or str(r.get("message_ids") or r.get("video_id") or ""))
            elif r.get("status") == "skipped":
                log_row(slot, ch, "skipped", note=r.get("reason", ""))
        if marker:
            save_marker(draft_dir, marker)
        print(f"\n  기록: {LOG_PATH}, {marker_path(draft_dir)}")

    print("\n── 결과 ────────────────────────────────────────────")
    for ch, r in results.items():
        print(f"  {ch:<9}: {r.get('status')}" + (f" ({r.get('error')[:80]})" if r.get("error") else ""))
    print(f"  {'[DRY-RUN — 실제 전송 없음]' if args.dry_run else now_kst_str() + ' KST'}")
    return 0 if not failed else 4


if __name__ == "__main__":
    sys.exit(main())
