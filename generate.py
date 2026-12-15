#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
generate.py — 0원 크립토 시황 파이프라인 / 2단계: 가공 레이어

`output/latest_raw.json`(collect.py 산출물)을 근거로 3채널 초안을 만듭니다.
  · 텔레그램 본문 (마크다운)
  · X 2트윗 스레드 (가중치 280 자동 검증)
  · 유튜브 쇼츠 대본 (내레이션·자막 큐·제목·설명)

안전장치 (LLM이 우회할 수 없게 전부 코드로 강제)
  1) 수치 대조 검증기 : 생성문의 가격·등락률을 원본 API 값과 대조, ±0.5% 이상 어긋나면 차단
  2) 금지어 필터     : 매수/매도/목표가/수익보장/리딩방 등 → 발견 시 재생성 1회 → 그래도 남으면 차단
  3) 면책 문구 자동 부착 (텔레그램·X·쇼츠 각각)
  4) 금액·퍼센트로 볼 수 없는 기타 숫자는 '경고'로 남겨 검수자가 확인 (차단은 가격·등락률만)

모드
  --mock            : API 키 없이 동작. 수집 데이터만으로 결정론적 초안을 만듭니다(파이프라인 검증용).
  (기본)            : GEMINI_API_KEY로 gemini-2.5-flash 호출 (GEMINI_MODEL로 교체 가능)
  --selftest        : 검증기 자체를 단위 테스트 (키 불필요)

사용법
  python3 generate.py --mock
  python3 generate.py --mock --raw output/latest_raw.json --out-dir output
  GEMINI_API_KEY=... python3 generate.py
  GEMINI_API_KEY=... python3 generate.py --model gemini-2.5-flash-lite
  python3 generate.py --selftest

종료 코드
  0 = 초안 생성 + 검증 통과
  2 = 차단(금지어/수치 불일치) — 초안은 output/<slot>/draft.json에 status="blocked"로 남김
  3 = 입력·환경 문제 (raw 없음, 키 없음, API 오류)
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))
GEMINI_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
DEFAULT_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")

# ── 면책 문구 (pipeline_plan.md §6-2) ─────────────────────────────
DISCLAIMER_TG = (
    "※ 본 콘텐츠는 시장 정보 제공 목적이며, 특정 자산의 매수·매도 권유 또는 투자자문이 아닙니다.\n"
    "※ 원금 손실이 발생할 수 있으며, 투자 판단과 책임은 이용자 본인에게 있습니다.\n"
    "※ 본 채널은 개별 투자 상담을 제공하지 않습니다."
)
DISCLAIMER_X = "※ 투자 조언 아님"
DISCLAIMER_SHORTS = (
    "※ 본 영상은 시장 정보 제공 목적이며 투자자문·매매 권유가 아닙니다. "
    "투자 판단의 책임은 본인에게 있습니다.\n"
    "※ AI 음성 및 자동 생성 이미지를 사용해 제작되었습니다."
)

# ── 금지어 (pipeline_plan.md §2-3 + §6-1) ────────────────────────
# HARD: 발견 즉시 차단 (리딩방 오인·수익 보장·매매 지시)
HARD_BANNED = [
    "매수하세요", "매도하세요", "매수 추천", "매도 추천", "매수하시", "매도하시",
    "목표가", "목표 수익", "손절가", "손절하", "익절하",
    "수익 보장", "수익보장", "원금 보장", "원금보장", "100% 보장", "무조건 오른", "무조건 수익",
    "수익 인증", "수익인증", "적중률", "따라오세요", "따라오십", "따라하면",
    "리딩방", "리딩룸", "VIP방", "비공개방 입장", "급등주", "세력",
    "풀매수", "풀매도", "몰빵", "떡상", "떡락", "가즈아", "존버",
]
# SOFT: 경고만 (시장 기사에 흔히 쓰이지만 단정·선동으로 읽힐 수 있는 표현)
SOFT_BANNED = [
    "확정", "폭락", "급등", "임박", "대박", "간다", "무조건", "반드시 오른",
    "지금이 기회", "마지막 기회", "역대급",
]

X_LIMIT = 280


# ─────────────────────────────────────────────────────────────
# 0. 공용 유틸
# ─────────────────────────────────────────────────────────────
def now_kst() -> datetime:
    return datetime.now(KST)


def load_raw(path: str) -> dict:
    if not os.path.exists(path):
        print(f"[입력 오류] {path} 가 없습니다. 먼저 `python3 collect.py` 를 실행하세요.", file=sys.stderr)
        raise SystemExit(3)
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    if not raw.get("assets"):
        print(f"[입력 오류] {path} 에 가격 데이터가 없습니다. 수집을 다시 실행하세요.", file=sys.stderr)
        raise SystemExit(3)
    return raw


def fmt_money(v, digits=2):
    return f"{v:,.{digits}f}" if isinstance(v, (int, float)) else "확인되지 않음"


# ─────────────────────────────────────────────────────────────
# 1. X 가중치 계산 (한글·CJK·이모지 = 2, 라틴·숫자·기본 기호 = 1)
# ─────────────────────────────────────────────────────────────
def x_weight(text: str) -> int:
    total = 0
    for ch in text:
        cp = ord(ch)
        if cp in (0x200D, 0xFE0E, 0xFE0F, 0x20E3):     # ZWJ·변형선택자: 0
            continue
        if cp < 0x1100:                                  # 라틴·숫자·기본 구두점
            total += 1
        elif 0x2000 <= cp <= 0x25FF:                     # 일반 기호(·, —, ※ 등)
            total += 1
        else:                                            # 한글·CJK·이모지·전각
            total += 2
    return total


def trim_to_weight(text: str, limit: int = X_LIMIT) -> str:
    """가중치 초과 시 뒤에서 잘라 limit 이내로. (마지막 줄 우선 제거, 말줄임표 포함)"""
    if x_weight(text) <= limit:
        return text
    lines = text.split("\n")
    while len(lines) > 1 and x_weight("\n".join(lines)) > limit:
        lines.pop()
    text = "\n".join(lines)
    while text and x_weight(text + "…") > limit:
        text = text[:-1]
    while text and x_weight(text) > limit:
        text = text[:-1]
    return text.rstrip(" ,·-") + "…"


# ─────────────────────────────────────────────────────────────
# 2. 수치 대조 검증기
# ─────────────────────────────────────────────────────────────
SPOKEN_UNITS = {"억": 1e8, "만": 1e4, "천": 1e3, "백": 1e2, "십": 10.0}
# "4만 5천 4백" 같은 한국어 구어 숫자 묶음
SPOKEN_RE = re.compile(r"(?:\d+(?:\.\d+)?\s*(?:억|만|천|백|십)\s*)+")
NUM_RE = re.compile(r"(?<![\d.,])(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?")
TIME_RE = re.compile(r"\d{1,2}:\d{2}(?::\d{2})?")
DATE_RE = re.compile(r"\d{4}\s*[-./]\s*\d{1,2}\s*[-./]\s*\d{1,2}|(?<!\d)\d{1,2}\s*[-/]\s*\d{1,2}(?!\d)")
TIMEFRAME_RE = re.compile(r"^\s*(h|hr|hrs|hour|hours|d|day|days)(?![\w가-힣])", re.I)
SKIP_SUFFIX = re.compile(
    r"^\s*(년|월|일|시|분|초|주일|개월|시간|번째|번|회|개|건|명|곳|종목|종|배|위|타임|단계|pt|p\b)"
)
TOLERANCE = 0.005  # ±0.5%


def build_allowed(raw: dict):
    """원본 JSON에서 '허용 숫자' 목록을 만든다. (값, 라벨, 종류)"""
    allowed = []

    def add(v, label, kind):
        if v is None or isinstance(v, bool):
            return
        try:
            fv = float(v)
        except (TypeError, ValueError):
            return
        if math.isnan(fv) or math.isinf(fv):
            return
        allowed.append({"value": fv, "label": label, "kind": kind})

    for coin, a in (raw.get("assets") or {}).items():
        add(a.get("price"), f"{coin}.price", "price")
        add(a.get("high_24h"), f"{coin}.high_24h", "price")
        add(a.get("low_24h"), f"{coin}.low_24h", "price")
        add(a.get("weighted_avg_price"), f"{coin}.weighted_avg_price", "price")
        add(a.get("change_pct_24h"), f"{coin}.change_pct_24h", "pct")
        add(a.get("krw_price"), f"{coin}.krw_price", "price")
        qv = a.get("quote_volume_24h_usd")
        add(qv, f"{coin}.quote_volume_24h_usd", "money")
        if qv:
            add(qv / 1e9, f"{coin}.quote_volume_24h_usd_bn", "money")
            add(qv / 1e8, f"{coin}.quote_volume_24h_usd_eok", "money")

    for coin, d in (raw.get("derivatives") or {}).items():
        add(d.get("mark_price"), f"{coin}.mark_price", "price")
        add(d.get("index_price"), f"{coin}.index_price", "price")
        add(d.get("funding_rate_pct"), f"{coin}.funding_rate_pct", "pct")
        add(d.get("open_interest_base"), f"{coin}.open_interest_base", "count")
        add(d.get("open_interest_usd"), f"{coin}.open_interest_usd", "money")
        add(d.get("oi_change_pct_7h"), f"{coin}.oi_change_pct_7h", "pct")
        for row in d.get("oi_series") or []:
            add(row.get("oi_base"), f"{coin}.oi_series", "count")

    for coin, dv in (raw.get("derived") or {}).items():
        add(dv.get("from_high_pct"), f"{coin}.from_high_pct", "pct")
        add(dv.get("from_low_pct"), f"{coin}.from_low_pct", "pct")
        add(dv.get("oi_change_pct_7h"), f"{coin}.oi_change_pct_7h", "pct")
        add(dv.get("quote_volume_24h_usd_bn"), f"{coin}.quote_volume_24h_usd_bn", "money")
        for lv in dv.get("round_levels") or []:
            add(lv.get("level"), f"{coin}.round_level", "price")
            add(abs(lv.get("distance_pct") or 0), f"{coin}.round_level_distance_pct", "pct")

    for coin, k in (raw.get("kimchi") or {}).items():
        add(k.get("premium_pct"), f"{coin}.kimchi_premium_pct", "pct")
        add(k.get("upbit_krw"), f"{coin}.upbit_krw", "price")
        add(k.get("global_krw_equiv"), f"{coin}.global_krw_equiv", "price")

    fx = (raw.get("fx") or {}).get("usd_krw")
    add(fx, "fx.usd_krw", "price")

    fg = ((raw.get("sentiment") or {}).get("fear_greed") or {}).get("value")
    add(fg, "fear_greed.value", "count")

    g = raw.get("global") or {}
    add(g.get("total_mcap_usd"), "global.total_mcap_usd", "money")
    if g.get("total_mcap_usd"):
        add(g["total_mcap_usd"] / 1e12, "global.total_mcap_usd_tn", "money")
        add(g["total_mcap_usd"] / 1e8, "global.total_mcap_usd_eok", "money")
    add(g.get("mcap_change_pct_24h"), "global.mcap_change_pct_24h", "pct")
    add(g.get("btc_dominance"), "global.btc_dominance", "pct")
    add(g.get("eth_dominance"), "global.eth_dominance", "pct")

    # 뉴스 헤드라인 안의 숫자는 '출처가 있는 숫자'로 허용 (억/조 단위 포함)
    for n in raw.get("news") or []:
        title = n.get("title") or ""
        for m in NUM_RE.finditer(title):
            try:
                base = float(m.group(1).replace(",", "") + ("." + m.group(2) if m.group(2) else ""))
            except ValueError:
                continue
            tail = title[m.end(): m.end() + 1]
            mult = {"억": 1e8, "조": 1e12, "만": 1e4, "천": 1e3}.get(tail)
            label = f"news:{n.get('source')}"
            allowed.append({"value": base * mult if mult else base, "label": label, "kind": "news"})
            if mult:
                allowed.append({"value": base, "label": label, "kind": "news"})
    return allowed


def _nearest(value, allowed, kind=None):
    best, best_rel = None, 1e9
    for a in allowed:
        if kind and a["kind"] != kind:
            continue
        av = abs(a["value"])
        if av == 0:
            rel = 0.0 if value == 0 else 1e9
        else:
            rel = abs(abs(value) - av) / av
        if rel < best_rel:
            best, best_rel = a, rel
    return best, best_rel


def _matches(value, decimals, allowed):
    """±0.5% 이내이거나, 표기한 소수 자릿수로 반올림하면 원본과 같은 값."""
    for a in allowed:
        av = abs(a["value"])
        v = abs(value)
        if av == 0:
            if v == 0:
                return a
            continue
        if abs(v - av) / av <= TOLERANCE:
            return a
        if decimals is not None:
            d = min(decimals, 6)
            if round(av, d) == round(v, d):
                return a
    return None


def extract_numbers(text: str):
    """텍스트에서 (표시문자열, 값, 소수자릿수, 종류추정, 문맥) 목록을 뽑는다. 구조적 숫자는 제외."""
    found = []
    spans = []
    # ① 한국어 구어 숫자 묶음("4만 5천 4백") → 하나의 값으로 합산
    for m in SPOKEN_RE.finditer(text):
        chunk = m.group(0)
        total = 0.0
        for num_s, unit in re.findall(r"(\d+(?:\.\d+)?)\s*(억|만|천|백|십)", chunk):
            total += float(num_s) * SPOKEN_UNITS[unit]
        if total:
            found.append({
                "text": chunk.strip(), "value": total,
                "decimals": len(chunk.split(".")[1].strip().split()[0]) if "." in chunk else 0,
                "kind": "spoken", "context": text[max(0, m.start() - 18): m.end() + 18],
            })
        spans.append((m.start(), m.end()))
    # ② "22:30" 같은 시각·"2026-12-15" 같은 날짜는 통째로 제외
    for m in TIME_RE.finditer(text):
        spans.append((m.start(), m.end()))
    for m in DATE_RE.finditer(text):
        spans.append((m.start(), m.end()))

    def masked(i):
        return any(s <= i < e for s, e in spans)

    for m in NUM_RE.finditer(text):
        if masked(m.start()):
            continue
        raw_tok = m.group(0)
        try:
            value = float(raw_tok.replace(",", ""))
        except ValueError:
            continue
        decimals = len(m.group(2)) if m.group(2) else 0
        after = text[m.end(): m.end() + 8]
        before = text[max(0, m.start() - 3): m.start()]
        ctx = text[max(0, m.start() - 22): m.end() + 22]

        # 구조적 숫자(날짜·시각·시간·개수)는 검증 대상에서 제외
        if re.match(r"^\s*:\d", after):                       # 22:30
            continue
        if SKIP_SUFFIX.match(after):
            continue
        if TIMEFRAME_RE.match(after):
            continue
        if before.endswith("#"):
            continue
        if value <= 31 and re.match(r"^\s*[./]\s*\d", after):  # 12/15
            continue
        if 2020 <= value <= 2035 and re.match(r"^\s*년?", after):
            continue

        is_pct = bool(re.match(r"^\s*(%|퍼센트|프로|%)", after)) or "퍼센트" in after
        is_cur = bool(re.search(r"(달러|불|원|USD|\$|달러어치|弗)", ctx))
        kind = "pct" if is_pct else ("price" if is_cur else "plain")
        found.append({
            "text": raw_tok, "value": value, "decimals": decimals,
            "kind": kind, "context": ctx,
        })
    return found


def verify_numbers(text: str, allowed, assets: dict) -> dict:
    """가격·등락률 불일치는 차단(blocking), 그 밖의 미확인 숫자는 경고(warnings)."""
    blocking, warnings, ok_count = [], [], 0
    price_scale = [abs(a["value"]) for a in allowed if a["kind"] == "price" and a["value"]]
    pct_scale = [abs(a["value"]) for a in allowed if a["kind"] == "pct" and a["value"]]

    for item in extract_numbers(text):
        m = _matches(item["value"], item["decimals"], allowed)
        if m:
            ok_count += 1
            continue
        v = abs(item["value"])
        near, rel = _nearest(v, allowed)
        hint = {"nearest_value": near["value"], "nearest_label": near["label"],
                "diff_pct": round(rel * 100, 2)} if near else None

        looks_price = (item["kind"] in ("price", "money") and v >= 100) or any(
            0.5 <= v / p <= 2 for p in price_scale if p > 0)
        looks_pct = item["kind"] == "pct" and v <= 1000

        if looks_price:
            blocking.append({
                "text": item["text"], "value": item["value"],
                "reason": "가격이 원본 API 값과 ±0.5% 이상 다름",
                "context": item["context"].strip(), **({"hint": hint} if hint else {}),
            })
        elif looks_pct and pct_scale and any(0.3 <= v / p <= 3 for p in pct_scale if p > 0):
            blocking.append({
                "text": item["text"], "value": item["value"],
                "reason": "등락률이 원본 API 값과 ±0.5% 이상 다름",
                "context": item["context"].strip(), **({"hint": hint} if hint else {}),
            })
        else:
            warnings.append({
                "text": item["text"], "value": item["value"],
                "reason": "원본 스냅샷에 없는 숫자 — 출처 확인 필요(차단은 아님)",
                "context": item["context"].strip(), **({"hint": hint} if hint else {}),
            })
    return {"checked": ok_count + len(blocking) + len(warnings), "matched": ok_count,
            "blocking": blocking, "warnings": warnings}


def direction_warnings(text: str, raw: dict):
    """가격이 하락인데 '상승'으로 서술하는 등 방향 오류를 경고."""
    out = []
    for coin, a in (raw.get("assets") or {}).items():
        chg = a.get("change_pct_24h")
        if chg is None:
            continue
        up = re.search(r"(상승|올랐|오른|반등|강세|높아)", text)
        down = re.search(r"(하락|내렸|빠졌|약세|낮아|밀렸)", text)
        if chg < -0.3 and up and not down:
            out.append(f"{coin} 24h {chg:+.2f}% (하락)인데 본문에 '상승' 계열 표현이 있습니다.")
        if chg > 0.3 and down and not up:
            out.append(f"{coin} 24h {chg:+.2f}% (상승)인데 본문에 '하락' 계열 표현이 있습니다.")
    return out


# ─────────────────────────────────────────────────────────────
# 3. 금지어 필터 · 면책 부착
# ─────────────────────────────────────────────────────────────
def banned_scan(*texts) -> dict:
    blob = "\n".join(t for t in texts if t)
    hard = [w for w in HARD_BANNED if w in blob]
    soft = [w for w in SOFT_BANNED if w in blob]
    return {"hard": sorted(set(hard)), "soft": sorted(set(soft))}


def ensure_disclaimer(text: str, disclaimer: str, anchor: str | None = None) -> str:
    """면책 문구가 없으면 붙이고, 이미 있으면 중복 삽입하지 않는다."""
    first = disclaimer.split("\n")[0]
    if first in text:
        return text
    if anchor and anchor in text:
        return text.replace(anchor, f"{anchor}\n\n{disclaimer}", 1).rstrip()
    return text.rstrip() + "\n\n" + disclaimer


# ─────────────────────────────────────────────────────────────
# 4. mock 초안 (키 없이 파이프라인 전체를 검증하기 위한 결정론 생성기)
# ─────────────────────────────────────────────────────────────
def build_mock(raw: dict) -> dict:
    a = raw["assets"]
    coins = list(a.keys())
    main = "BTC" if "BTC" in a else coins[0]
    m = a[main]
    alt = next((c for c in coins if c != main), None)
    der = (raw.get("derivatives") or {}).get(main) or {}
    dv = (raw.get("derived") or {}).get(main) or {}
    fg = ((raw.get("sentiment") or {}).get("fear_greed") or {})
    g = raw.get("global") or {}
    kimchi = (raw.get("kimchi") or {}).get(main) or {}
    news = raw.get("news") or []
    # 시세·코인 관련 헤드라인을 앞으로 (mock 템플릿의 기본 선택)
    KEY = ("비트코인", "BTC", "이더리움", "ETH", "가상자산", "크립토", "코인", "거래소", "시세", "가격")
    relevant = [n for n in news if any(k in (n.get("title") or "") for k in KEY)]
    news = relevant + [n for n in news if n not in relevant]
    kst = raw.get("captured_at_kst", "")
    price = m.get("price") or 0
    chg = m.get("change_pct_24h")
    chg_s = f"{chg:+.2f}%" if chg is not None else "확인되지 않음"
    arrow = "🔴" if (chg or 0) < 0 else ("🟢" if (chg or 0) > 0 else "⚪")
    levels = dv.get("round_levels") or []
    near = min(levels, key=lambda x: abs(x["distance_pct"])) if levels else None

    # ── 텔레그램 ──────────────────────────────────────────────
    lines = []
    head = f"{arrow} **{main} {fmt_money(price)}달러 · 24h {chg_s}**"
    if near:
        head += f" — {int(near['level']):,}선 {abs(near['distance_pct']):.2f}% {'위' if near['distance_pct']>0 else '아래'}"
    lines.append(head)
    lines.append(f"\n`{kst} KST` | 바이낸스 {main}USDT 공개 시세 기준\n")

    lines.append("📊 **시세 스냅샷**")
    lines.append(f"▪️ {main} {fmt_money(price)} ({chg_s})")
    if m.get("high_24h") and m.get("low_24h"):
        lines.append(f"▪️ 24h 고가 {fmt_money(m['high_24h'])} / 저가 {fmt_money(m['low_24h'])}")
    if alt:
        av = a[alt]
        avc = av.get("change_pct_24h")
        lines.append(f"▪️ {alt} {fmt_money(av.get('price'))} ({avc:+.2f}%)" if avc is not None
                     else f"▪️ {alt} {fmt_money(av.get('price'))}")
    if g.get("total_mcap_usd"):
        lines.append(f"▪️ 전체 시총 {g['total_mcap_usd']/1e12:.2f}조 달러 ({g.get('mcap_change_pct_24h'):+.2f}%)"
                     f" · {main} 도미넌스 {g.get('btc_dominance')}%")
    if fg.get("value") is not None:
        lines.append(f"▪️ 공포탐욕지수 **{fg['value']} ({fg.get('label_ko')})**")
    if kimchi.get("premium_pct") is not None:
        lines.append(f"▪️ 김치 프리미엄 {kimchi['premium_pct']:+.2f}% (업비트 {fmt_money(kimchi.get('upbit_krw'),0)}원)")
    lines.append("\n---\n")

    # ① 가격·위치
    p = [f"**① 가격은 어디에 있나**"]
    if m.get("low_24h") and dv.get("from_low_pct") is not None:
        p.append(f"24h 저가 {fmt_money(m['low_24h'])}보다 {abs(dv['from_low_pct']):.2f}% 높고, "
                 f"고가 {fmt_money(m.get('high_24h'))}보다 {abs(dv.get('from_high_pct') or 0):.2f}% 낮은 자리입니다.")
    if near:
        p.append(f"가장 가까운 라운드 넘버는 {int(near['level']):,}달러로, 현재가에서 {abs(near['distance_pct']):.2f}% 거리입니다.")
    lines.append(p[0] + "\n" + " ".join(p[1:]))

    # ② 수급
    if der.get("oi_change_pct_7h") is not None:
        lines.append(
            f"\n**② 수급 — 미결제약정 {'증가' if der['oi_change_pct_7h']>0 else '감소'}**\n"
            f"바이낸스 {main}USDT 미결제약정은 최근 7시간 {der['oi_change_pct_7h']:+.2f}% "
            f"({fmt_money(der.get('open_interest_base'),0)} {main}), "
            f"펀딩비는 {der.get('funding_rate_pct')}%입니다. "
            f"가격 방향과 겹쳐 보면 **{dv.get('flow_read','수급 해석 보류')}** 쪽으로 읽힙니다.")
    elif kimchi.get("premium_pct") is not None:
        lines.append(
            f"\n**② 수급 — 국내외 가격차**\n"
            f"업비트 원화가는 글로벌 환산가({fmt_money(kimchi.get('global_krw_equiv'),0)}원)보다 "
            f"{kimchi['premium_pct']:+.2f}% 높습니다. 국내 수요가 상대적으로 강한 자리입니다.")

    # ③ 심리 + 뉴스
    if fg.get("value") is not None:
        lines.append(f"\n**③ 심리**\n공포탐욕지수는 {fg['value']}로 '{fg.get('label_ko')}' 구간입니다. "
                     f"가격과 심리가 같은 방향으로 눌린 상태입니다.")
    if news:
        picks = news[:2]
        lines.append("\n**④ 오늘 헤드라인**")
        for n in picks:
            lines.append(f"▪️ [{n['source']}] {n['title']} ({n.get('published_kst') or '시각 미상'})")

    # ⑤ 관전 포인트
    lines.append("\n---\n\n🔎 **오늘의 관전 포인트**")
    for lv in levels:
        lines.append(f"▪️ {int(lv['level']):,}달러 — 현재가에서 {abs(lv['distance_pct']):.2f}% "
                     f"{'위' if lv['distance_pct'] > 0 else '아래'}")
    if fg.get("value") is not None and fg["value"] <= 25:
        lines.append(f"▪️ 공포탐욕지수 {fg['value']} 구간에서는 지표 발표 전후 변동성 확대에 유의")

    lines.append("\n📌 **한 줄 요약**\n" + (
        f"{main}는 24h {chg_s}, 심리는 '{fg.get('label_ko')}' 구간입니다. "
        f"가격·수급·헤드라인을 함께 보면 방향보다 '속도'가 문제인 자리입니다." if fg.get("value") is not None
        else f"{main}는 24h {chg_s}. 가격·수급·헤드라인을 함께 보는 자리입니다."))

    lines.append("\n---\n\n📚 출처")
    lines.append(f"▪️ 바이낸스 공개 API ({m.get('source')}, {kst} KST)")
    if fg:
        lines.append(f"▪️ Alternative.me 공포탐욕지수 ({fg.get('as_of_kst')})")
    if kimchi:
        lines.append(f"▪️ 업비트 공개 API · 환율 open.er-api.com (USD/KRW {raw['fx']['usd_krw']})")
    lines.append("▪️ 위 헤드라인은 각 매체 RSS 제목(원문 링크는 채널 고정 댓글)")
    body = "\n".join(lines)

    # ── X 2트윗 ───────────────────────────────────────────────
    t1 = f"{arrow} {main} {fmt_money(price)}달러 · 24h {chg_s}"
    if near:
        t1 += (f"\n{int(near['level']):,}선 {abs(near['distance_pct']):.2f}% "
               f"{'위' if near['distance_pct'] > 0 else '아래'}")
    t1_parts = [t1]
    if fg.get("value") is not None:
        t1_parts.append(f"· 공포탐욕지수 {fg['value']} ({fg.get('label_ko')})")
    if g.get("btc_dominance"):
        t1_parts.append(f"· 전체 시총 {g['total_mcap_usd']/1e12:.2f}조 달러 ({g.get('mcap_change_pct_24h'):+.2f}%)")
    t1_parts.append("숫자 뒤에 무엇이 있었는지 👇")
    tweet1 = "\n".join(t1_parts)

    t2_parts = []
    if der.get("oi_change_pct_7h") is not None:
        t2_parts.append(f"가격은 {chg_s}인데 미결제약정은 7시간 {der['oi_change_pct_7h']:+.2f}% "
                        f"({fmt_money(der.get('open_interest_base'),0)} {main}), 펀딩 {der.get('funding_rate_pct')}%.")
        t2_parts.append(f"수급만 보면 '{dv.get('flow_read','해석 보류')}' 쪽입니다.")
    elif kimchi.get("premium_pct") is not None:
        t2_parts.append(f"업비트는 글로벌 환산가보다 {kimchi['premium_pct']:+.2f}% 높습니다. 국내 수요가 상대적으로 강합니다.")
    if news:
        t2_parts.append(f"[{news[0]['source']}] {news[0]['title']}")
    t2_parts.append("가격은 심리에, 준비는 지갑에.")
    t2_parts.append(DISCLAIMER_X)
    tweet2 = "\n\n".join(t2_parts)

    # ── 쇼츠 ─────────────────────────────────────────────────
    hook = f"{main}, 하루 만에 {abs(chg):.2f}퍼센트" if chg is not None else f"{main} 오늘의 숫자"
    narration_parts = []
    if chg is not None:
        move = "내렸습니다" if chg < 0 else "올랐습니다"
        narration_parts.append(f"{main}가 하루 만에 {abs(chg):.2f}퍼센트 {move}. 현재 {fmt_money(price)}달러입니다.")
    if near:
        narration_parts.append(f"가장 가까운 라운드 넘버인 {int(near['level']):,}달러에서 "
                               f"{abs(near['distance_pct']):.2f}퍼센트 떨어진 자리입니다.")
    if fg.get("value") is not None:
        narration_parts.append(f"공포탐욕지수는 {fg['value']}, {fg.get('label_ko')} 구간입니다.")
    if der.get("oi_change_pct_7h") is not None:
        narration_parts.append(
            f"가격은 밀리는데 미결제약정은 {der['oi_change_pct_7h']:+.2f}퍼센트, 수급은 다른 이야기를 합니다.")
    elif kimchi.get("premium_pct") is not None:
        narration_parts.append(
            f"국내 가격은 글로벌 환산가보다 {abs(kimchi['premium_pct']):.2f}퍼센트 "
            f"{'높습니다' if kimchi['premium_pct'] > 0 else '낮습니다'}.")
    if news:
        narration_parts.append(f"오늘 헤드라인은 {news[0]['source']}에서 확인됩니다.")
    narration_parts.append("라운드 넘버와 24시간 고저 범위를 함께 보면, 오늘은 방향보다 속도가 문제인 자리입니다.")
    narration_parts.append("수치와 출처는 고정 댓글에 있습니다.")
    narration = " ".join(narration_parts)
    narration_chars = len(re.sub(r"\s", "", narration))
    duration = round(narration_chars / 5.8 + len(narration_parts) * 0.7, 1)

    def at(frac):
        return round(duration * frac, 1)

    cues = [
        {"t": at(0.00), "text": f"{main} {chg_s}"},
        {"t": at(0.10), "text": f"{fmt_money(price)}달러" + (f"\n{int(near['level']):,}선 근처" if near else "")},
        {"t": at(0.28), "text": f"공포탐욕지수 {fg['value']}" if fg.get("value") is not None else "심리 지표"},
        {"t": at(0.45), "text": (f"미결제약정 {der['oi_change_pct_7h']:+.2f}%"
                                  if der.get("oi_change_pct_7h") is not None else "수급 점검")},
        {"t": at(0.62), "text": "방향보다\n속도의 문제"},
        {"t": at(0.82), "text": "수치·출처는\n고정 댓글에"},
        {"t": at(0.93), "text": DISCLAIMER_X},
    ]

    return {
        "topic": f"{main} 24h {chg_s} · 심리 '{fg.get('label_ko','—')}' 구간 점검",
        "telegram": {"title": head.replace("**", ""),
                     "body_md": body,
                     "source_lines": [f"바이낸스 공개 API {m.get('source')}",
                                      f"Alternative.me F&G {fg.get('as_of_kst','')}".strip()]},
        "x": {"tweet1": tweet1, "tweet2": tweet2,
              "hashtags": ["#비트코인", "#BTC", "#크립토", "#시황"] if main == "BTC"
              else [f"#{main}", "#크립토", "#시황"]},
        "shorts": {"hook_sub3s": hook, "narration": narration, "cues": cues,
                   "narration_chars": narration_chars, "estimated_duration_s": duration,
                   "title": f"{main} {chg_s} — {fg.get('label_ko','오늘의 숫자')} 구간에서 본 수급",
                   "description": f"{kst} KST 기준 바이낸스 공개 시세입니다.\n"
                                  f"{main} {fmt_money(price)} ({chg_s})"
                                  + (f", 미결제약정 {der.get('open_interest_base')} ({der.get('oi_change_pct_7h')}%/7h)"
                                     if der.get("oi_change_pct_7h") is not None else "")
                                  + f"\n출처: 바이낸스 공개 API, Alternative.me, 각 매체 RSS\n\n{DISCLAIMER_SHORTS}",
                   "hashtags": ["#비트코인", "#BTC", "#가상자산", "#shorts"]},
        "risk_flags": [] if der else ["바이낸스 선물 API 미수집(451 등) → 펀딩비·OI 서술 제외"],
    }


# ─────────────────────────────────────────────────────────────
# 5. Gemini 호출
# ─────────────────────────────────────────────────────────────
SYSTEM_PROMPT = """너는 한국어 크립토 시장 '데이터 큐레이터'다. 독자는 한국 개인 투자자다.
너의 일은 숫자를 정리하고 맥락을 붙이는 것이며, 투자 판단을 대신하는 것이 아니다.

절대 규칙
1. [SNAPSHOT]에 있는 숫자만 쓴다. 계산이 필요하면 [DERIVED] 값을 그대로 쓴다. 없는 숫자는 만들지 않는다.
2. 숫자는 반드시 아라비아 숫자로 쓴다(예: 45,443.81). '4만 5천' 같은 구어 표기는 쓰지 않는다.
3. 매수·매도·목표가·손절가·수익 보장·적중률·'따라오세요'·'간다/폭락/급등 확정' 같은 표현을 쓰지 않는다.
4. 방향을 단정하지 않는다. '가능성/구간/자리'로 서술하고, 확인되지 않은 것은 '확인되지 않음'으로 쓴다.
5. [HEADLINES]는 제목과 매체명만 인용한다. 본문을 전재하거나 추정해 쓰지 않는다.
6. 출력은 요구된 JSON 객체 하나뿐이다. 설명·코드펜스·머리말 금지."""


def _strip_noise(obj):
    """프롬프트 토큰을 아끼기 위해 ms 같은 수집 메타값을 제거."""
    if isinstance(obj, dict):
        return {k: _strip_noise(v) for k, v in obj.items() if k not in ("ms", "source", "weighted_avg_price")}
    if isinstance(obj, list):
        return [_strip_noise(v) for v in obj]
    return obj


def build_prompt(raw: dict) -> str:
    snapshot = _strip_noise({
        "captured_at_kst": raw.get("captured_at_kst"),
        "assets": raw.get("assets"),
        "derivatives": raw.get("derivatives"),
        "derived": raw.get("derived"),
        "sentiment": raw.get("sentiment"),
        "global": raw.get("global"),
        "kimchi": raw.get("kimchi"),
        "fx": raw.get("fx"),
    })
    headlines = [{"source": n["source"], "title": n["title"], "time_kst": n.get("published_kst")}
                 for n in (raw.get("news") or [])[:10]]
    schema = {
        "topic": "한 줄 주제",
        "telegram": {"title": "제목(40자 이내)", "body_md": "700~1200자 마크다운 본문",
                     "source_lines": ["출처 1", "출처 2"]},
        "x": {"tweet1": "훅+핵심 숫자 (한글 120자 이내)", "tweet2": "해석+마무리 (한글 120자 이내)",
              "hashtags": ["#비트코인", "#BTC", "#크립토"]},
        "shorts": {"hook_sub3s": "3초 훅 한 줄", "narration": "180~240자 내레이션(아라비아 숫자)",
                   "cues": [{"t": 0.0, "text": "자막 1"}], "title": "쇼츠 제목(40자 이내)",
                   "description": "설명란", "hashtags": ["#shorts"]},
        "risk_flags": ["검증 필요 항목"],
    }
    return f"""[SNAPSHOT]
{json.dumps(snapshot, ensure_ascii=False, indent=1)}

[HEADLINES]
{json.dumps(headlines, ensure_ascii=False, indent=1)}

[작성 지시]
- 축은 2~3개만: ① 가격 위치(24h 등락·고저·라운드 넘버) ② 수급(펀딩·OI·김치 프리미엄 중 있는 것만) ③ 심리(공포탐욕) ④ 헤드라인 중 임팩트 큰 1~2개.
- 텔레그램: 첫 줄에 핵심 숫자, 그 아래 '시세 스냅샷' 불릿, 이어서 축별 짧은 문단, 마지막에 '오늘의 관전 포인트'와 '한 줄 요약', 출처 목록. 이모지는 절제해서.
- X: 트윗1 = 훅 + 숫자 2~3개, 트윗2 = 해석 + 마무리. 두 트윗 모두 한글 120자 이내(가중치 280 이내). 링크 넣지 않는다.
- 쇼츠: narration은 180~240자, 문장은 짧게, 숫자는 아라비아 숫자, 마지막 문장은 '수치와 출처는 고정 댓글에'. cues는 5~7개(t는 0부터 초 단위).
- risk_flags: 데이터가 비어 확인할 수 없는 항목을 적는다.

[출력 JSON 스키마 — 이 키만, 이 구조로]
{json.dumps(schema, ensure_ascii=False, indent=1)}"""


def call_gemini(prompt: str, model: str, api_key: str, *, timeout=120, retries=3,
                temperature=0.4) -> str:
    body = {
        "system_instruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": temperature,
            "maxOutputTokens": 8192,
            "responseMimeType": "application/json",
        },
    }
    data = json.dumps(body).encode("utf-8")
    url = GEMINI_ENDPOINT.format(model=model)
    last = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(
            url, data=data, method="POST",
            headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            parts = ((payload.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
            text = "".join(p.get("text", "") for p in parts).strip()
            if not text:
                feedback = (payload.get("candidates") or [{}])[0].get("finishReason", "?")
                raise RuntimeError(f"빈 응답 (finishReason={feedback})")
            return text
        except urllib.error.HTTPError as e:
            msg = e.read(600).decode("utf-8", "replace")
            last = RuntimeError(f"HTTP {e.code}: {msg[:400]}")
            if e.code in (429, 500, 503) and attempt < retries:
                wait = 8 * (attempt + 1)
                print(f"  · Gemini {e.code} — {wait}초 후 재시도 ({attempt+1}/{retries})", file=sys.stderr)
                time.sleep(wait)
                continue
            raise last
        except (urllib.error.URLError, TimeoutError, RuntimeError) as e:
            last = RuntimeError(str(e))
            if attempt < retries:
                time.sleep(4 * (attempt + 1))
                continue
            raise
    raise last or RuntimeError("Gemini 호출 실패")


def extract_json(text: str) -> dict:
    """코드펜스·앞뒤 설명이 섞여 와도 JSON 객체만 뽑아낸다."""
    t = text.strip()
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z]*\s*", "", t)
        t = re.sub(r"\s*```$", "", t)
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        pass
    start = t.find("{")
    depth, in_str, esc = 0, False, False
    for i, ch in enumerate(t[start:], start):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return json.loads(t[start:i + 1])
    raise ValueError("응답에서 JSON 객체를 찾지 못했습니다")


# ─────────────────────────────────────────────────────────────
# 6. 정규화 · 검증
# ─────────────────────────────────────────────────────────────
def normalize_draft(d: dict) -> tuple[dict, list]:
    """스키마 보정 + 누락 필드 채우기. (초안, 스키마 오류 목록)"""
    errs = []
    if not isinstance(d, dict):
        return {}, ["최상위가 JSON 객체가 아님"]
    out = {"topic": str(d.get("topic") or "").strip(), "risk_flags": []}

    tg = d.get("telegram") if isinstance(d.get("telegram"), dict) else {}
    body = str(tg.get("body_md") or "").strip()
    if not body:
        errs.append("telegram.body_md 누락")
    out["telegram"] = {
        "title": str(tg.get("title") or "").strip(),
        "body_md": body,
        "source_lines": [str(x) for x in (tg.get("source_lines") or []) if str(x).strip()],
    }

    x = d.get("x") if isinstance(d.get("x"), dict) else {}
    t1, t2 = str(x.get("tweet1") or "").strip(), str(x.get("tweet2") or "").strip()
    if not t1 or not t2:
        errs.append("x.tweet1/tweet2 누락")
    tags = [str(t).strip() for t in (x.get("hashtags") or []) if str(t).strip()]
    tags = [t if t.startswith("#") else f"#{t}" for t in tags][:4]
    out["x"] = {"tweet1": t1, "tweet2": t2, "hashtags": tags}

    s = d.get("shorts") if isinstance(d.get("shorts"), dict) else {}
    narration = str(s.get("narration") or "").strip()
    if not narration:
        errs.append("shorts.narration 누락")
    cues = []
    for c in (s.get("cues") or []):
        if isinstance(c, dict) and c.get("text"):
            try:
                cues.append({"t": float(c.get("t") or 0), "text": str(c["text"])[:60]})
            except (TypeError, ValueError):
                continue
    out["shorts"] = {
        "hook_sub3s": str(s.get("hook_sub3s") or "").strip(),
        "narration": narration,
        "narration_chars": len(re.sub(r"\s", "", narration)),
        "estimated_duration_s": round(
            len(re.sub(r"\s", "", narration)) / 5.8 + max(1, len(re.findall(r"[.!?]\s|$", narration))) * 0.7, 1),
        "cues": cues,
        "title": str(s.get("title") or "").strip(),
        "description": str(s.get("description") or "").strip(),
        "hashtags": [str(t) for t in (s.get("hashtags") or [])][:6],
    }
    out["risk_flags"] = [str(x) for x in (d.get("risk_flags") or [])][:8]
    return out, errs


def finalize(draft: dict, raw: dict) -> dict:
    """면책 부착 · X 가중치 검증/자동 트림 · 수치·금지어 검증."""
    allowed = build_allowed(raw)
    notes = []

    # 면책
    draft["telegram"]["body_md"] = ensure_disclaimer(draft["telegram"]["body_md"], DISCLAIMER_TG)
    title = draft["telegram"]["title"]
    body = draft["telegram"]["body_md"]
    # 본문이 이미 같은 제목으로 시작하면 중복 삽입하지 않는다
    draft["telegram"]["text"] = body if (not title or title[:30] in body.replace("**", "")[:200]) \
        else f"**{title}**\n\n{body}"
    draft["shorts"]["description"] = ensure_disclaimer(draft["shorts"]["description"], DISCLAIMER_SHORTS, None)

    # X: 해시태그를 트윗2 끝에 붙이고 가중치 검증 → 초과 시 트림
    t1, t2 = draft["x"]["tweet1"], draft["x"]["tweet2"]
    tags = " ".join([t for t in draft["x"]["hashtags"] if t not in t2])   # 본문에 이미 쓴 태그는 제외
    w1 = x_weight(t1)
    t2_full = f"{t2}\n\n{tags}".strip() if tags else t2
    if x_weight(t2_full) > X_LIMIT:
        t2_full = t2 if x_weight(t2) <= X_LIMIT else trim_to_weight(t2)
        notes.append("트윗2가 해시태그 포함 280 초과 → 본문만 발행(해시태그 생략)")
    w2 = x_weight(t2_full)
    for name, w in (("tweet1", w1), ("tweet2", w2)):
        if w > X_LIMIT:
            notes.append(f"{name} 가중치 {w} > 280 → 자동 트림")
    if w1 > X_LIMIT:
        t1 = trim_to_weight(t1)
        w1 = x_weight(t1)
    draft["x"]["tweet1"], draft["x"]["tweet2"] = t1, t2_full
    draft["x"]["weights"] = {"tweet1": w1, "tweet2": w2, "limit": X_LIMIT,
                            "ok": w1 <= X_LIMIT and w2 <= X_LIMIT}

    # 검증
    body = draft["telegram"]["body_md"]
    banned = banned_scan(body, draft["x"]["tweet1"], draft["x"]["tweet2"],
                         draft["shorts"]["narration"], draft["shorts"]["title"])
    num = verify_numbers("\n".join([body, draft["x"]["tweet1"], draft["x"]["tweet2"],
                                    draft["shorts"]["narration"], draft["shorts"]["title"],
                                    draft["shorts"]["description"]]), allowed, raw["assets"])
    lenient = []
    if not (180 <= draft["shorts"]["narration_chars"] <= 280):
        lenient.append(f"쇼츠 내레이션 {draft['shorts']['narration_chars']}자 (권장 180~280자)")
    if draft["shorts"]["estimated_duration_s"] > 50:
        lenient.append(f"예상 길이 {draft['shorts']['estimated_duration_s']}초 (권장 35~45초)")
    if len(body) < 400:
        lenient.append(f"텔레그램 본문 {len(body)}자 (권장 700자 이상)")
    if not draft["x"]["weights"]["ok"]:
        lenient.append("X 가중치 초과")

    status = "passed" if not banned["hard"] and not num["blocking"] else "blocked"
    draft["validation"] = {
        "status": status,
        "banned": banned,
        "numbers": num,
        "direction_warnings": direction_warnings(body + "\n" + draft["x"]["tweet1"] + draft["x"]["tweet2"], raw),
        "style_warnings": lenient,
        "notes": notes,
        "blocking_reasons": (
            ([f"금지어: {', '.join(banned['hard'])}"] if banned["hard"] else [])
            + [f"수치 불일치: '{b['text']}' — {b['reason']}" for b in num["blocking"]]
        ),
    }
    return draft


# ─────────────────────────────────────────────────────────────
# 7. 출력 파일 쓰기
# ─────────────────────────────────────────────────────────────
def write_outputs(draft: dict, out_dir: str, slot: str) -> str:
    d = os.path.join(out_dir, slot)
    os.makedirs(d, exist_ok=True)

    tg = draft["telegram"]
    tg_md = (f"# 텔레그램 발행문 — {draft.get('topic','')}\n\n"
             f"<!-- chat_id: $TELEGRAM_CHAT_ID / 본문 {len(tg['body_md'])}자 / 검증 {draft['validation']['status']} -->\n\n"
             f"{tg['text']}\n")
    with open(os.path.join(d, "telegram.md"), "w", encoding="utf-8") as f:
        f.write(tg_md)

    w = draft["x"]["weights"]
    x_md = (f"# X 스레드 (2트윗) — {draft.get('topic','')}\n\n"
            f"## 트윗 1 — 가중치 {w['tweet1']}/{w['limit']}\n```\n{draft['x']['tweet1']}\n```\n\n"
            f"## 트윗 2 — 가중치 {w['tweet2']}/{w['limit']}\n```\n{draft['x']['tweet2']}\n```\n")
    with open(os.path.join(d, "x_thread.md"), "w", encoding="utf-8") as f:
        f.write(x_md)

    with open(os.path.join(d, "shorts_script.json"), "w", encoding="utf-8") as f:
        json.dump(draft["shorts"], f, ensure_ascii=False, indent=2)

    s = draft["shorts"]
    s_md = [f"# 쇼츠 대본 — {s['title']}\n",
            f"- 내레이션 {s['narration_chars']}자 / 예상 {s['estimated_duration_s']}초",
            f"- 훅(3초): {s['hook_sub3s']}\n",
            "## 내레이션 (TTS 원문)\n```", s["narration"], "```\n",
            "## 자막 큐"]
    s_md += [f"| {c['t']:>4.1f}s | {c['text'].replace(chr(10), ' / ')} |" for c in s["cues"]]
    s_md += ["\n## 업로드 메타\n", f"**제목**: {s['title']}\n", f"**설명**\n```\n{s['description']}\n```",
             f"**해시태그**: {' '.join(s['hashtags'])}"]
    with open(os.path.join(d, "shorts_script.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(s_md) + "\n")

    with open(os.path.join(d, "draft.json"), "w", encoding="utf-8") as f:
        json.dump(draft, f, ensure_ascii=False, indent=2)
    with open(os.path.join(d, "validation.json"), "w", encoding="utf-8") as f:
        json.dump(draft["validation"], f, ensure_ascii=False, indent=2)

    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "latest_draft.json"), "w", encoding="utf-8") as f:
        json.dump({**draft, "slot": slot, "dir": d}, f, ensure_ascii=False, indent=2)
    return d


def print_report(draft: dict, path: str):
    v = draft["validation"]
    w = draft["x"]["weights"]
    print(f"\n── 초안 요약 ────────────────────────────────────────")
    print(f"  주제      : {draft.get('topic')}")
    print(f"  모드      : {draft.get('mode')} / 모델 {draft.get('model')}")
    print(f"  텔레그램  : {len(draft['telegram']['body_md'])}자")
    print(f"  X         : 트윗1 {w['tweet1']}/{w['limit']}, 트윗2 {w['tweet2']}/{w['limit']}"
          f" ({'OK' if w['ok'] else '초과'})")
    print(f"  쇼츠      : {draft['shorts']['narration_chars']}자 · 예상 {draft['shorts']['estimated_duration_s']}초 · 큐 {len(draft['shorts']['cues'])}개")
    n = v["numbers"]
    print(f"  수치 검증 : 통과 {n['matched']}/{n['checked']} · 차단 {len(n['blocking'])} · 경고 {len(n['warnings'])}")
    print(f"  금지어    : 하드 {len(v['banned']['hard'])} · 소프트 {len(v['banned']['soft'])}")
    if v["banned"]["soft"]:
        print(f"             소프트 히트: {', '.join(v['banned']['soft'])}")
    for b in n["blocking"]:
        print(f"  ✗ {b['text']} — {b['reason']} (원본 근접값: {b.get('hint')})")
    for wmsg in v["style_warnings"]:
        print(f"  ! {wmsg}")
    for wmsg in v["direction_warnings"]:
        print(f"  ! {wmsg}")
    if n["warnings"]:
        print(f"  · 미확인 숫자 {len(n['warnings'])}개: " +
              ", ".join(sorted({x['text'] for x in n['warnings']})[:8]))
    print(f"\n  검증 결과 : {v['status'].upper()}")
    print(f"  저장 위치 : {path}")
    print("────────────────────────────────────────────────────")


# ─────────────────────────────────────────────────────────────
# 8. selftest
# ─────────────────────────────────────────────────────────────
def selftest():
    cases = []

    def t(name, cond, detail=""):
        cases.append((name, bool(cond), detail))

    # X 가중치
    t("x_weight 한글 3자 = 6", x_weight("가나다") == 6, x_weight("가나다"))
    t("x_weight 라틴 3자 = 3", x_weight("abc") == 3, x_weight("abc"))
    t("x_weight 이모지 = 2", x_weight("🔴") == 2, x_weight("🔴"))
    t("trim_to_weight 결과 ≤ 280", x_weight(trim_to_weight("가" * 400)) <= 280,
      x_weight(trim_to_weight("가" * 400)))

    # 수치 검증
    raw = {
        "assets": {"BTC": {"price": 45443.81, "high_24h": 47893.75, "low_24h": 45055.0,
                           "change_pct_24h": -4.963, "quote_volume_24h_usd": 1.1507e9,
                           "krw_price": 61361000.0}},
        "derivatives": {"BTC": {"funding_rate_pct": -0.0012, "open_interest_base": 107980.4,
                                "oi_change_pct_7h": 2.21}},
        "derived": {"BTC": {"from_high_pct": -5.12, "from_low_pct": 0.86,
                            "round_levels": [{"level": 45000.0, "distance_pct": 0.99},
                                             {"level": 46000.0, "distance_pct": -1.21}]}},
        "sentiment": {"fear_greed": {"value": 5}}, "kimchi": {}, "global": {}, "news": [],
    }
    allowed = build_allowed(raw)

    ok_text = "BTC는 45,443.81달러, 24h -4.96%, 저가 45,055, 45,000선 0.99% 위입니다. 공포탐욕지수 5."
    r = verify_numbers(ok_text, allowed, raw["assets"])
    t("정확한 수치는 차단 없음", not r["blocking"], r["blocking"])

    bad = "BTC는 46,500달러, 24h -4.96%입니다."
    r = verify_numbers(bad, allowed, raw["assets"])
    t("틀린 가격(46,500)은 차단", any("46,500" in b["text"] for b in r["blocking"]), r["blocking"])

    bad2 = "BTC는 45,443달러, 24h -2.10%입니다."
    r = verify_numbers(bad2, allowed, raw["assets"])
    t("틀린 등락률(-2.10%)은 차단", any("2.10" in b["text"] for b in r["blocking"]), r["blocking"])

    r = verify_numbers("BTC는 45,444달러입니다.", allowed, raw["assets"])
    t("반올림 표기(45,444) 허용", not r["blocking"], r["blocking"])

    r = verify_numbers("거래대금 11.5억 달러, OI 107,980", allowed, raw["assets"])
    t("억/콤마 단위 정상 인식", not r["blocking"], r["blocking"])

    r = verify_numbers("4만 5천 4백 달러입니다.", allowed, raw["assets"])
    t("구어 숫자(4만 5천 4백=45,400) 허용", not r["blocking"], r["blocking"])

    r = verify_numbers("발표는 22:30 KST, 12월 15일 11:30 기준입니다.", allowed, raw["assets"])
    t("시각·날짜는 검증 제외", r["checked"] == 0, r)

    r = verify_numbers("연준이 0.25%p 올렸습니다.", allowed, raw["assets"])
    t("출처 없는 금리 숫자는 경고(차단 아님)", not r["blocking"] and r["warnings"], r)

    # 금지어
    t("금지어 '목표가' 검출", banned_scan("목표가는 5만입니다")["hard"] == ["목표가"])
    t("금지어 '수익 보장' 검출", "수익 보장" in banned_scan("수익 보장합니다")["hard"])
    t("정상 문장은 금지어 없음", not banned_scan("미결제약정이 늘었습니다")["hard"])

    # 면책
    d = ensure_disclaimer("본문", DISCLAIMER_TG)
    t("면책 1회 부착", d.count(DISCLAIMER_TG.split('\n')[0]) == 1)
    t("면책 중복 부착 없음", ensure_disclaimer(d, DISCLAIMER_TG).count(DISCLAIMER_TG.split('\n')[0]) == 1)

    # LLM 응답 파싱
    t("코드펜스 JSON 파싱", extract_json('```json\n{"a": 1}\n```') == {"a": 1})
    t("앞뒤 잡설이 섞인 JSON 파싱", extract_json('설명입니다.\n{"a": {"b": 2}}\n이상입니다.') == {"a": {"b": 2}})
    try:
        extract_json("JSON 없음")
        t("JSON 없으면 예외", False)
    except ValueError:
        t("JSON 없으면 예외", True)

    print("\n── selftest ────────────────────────────────────────")
    fails = 0
    for name, ok, detail in cases:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + ("" if ok else f"  ← {detail}"))
        fails += 0 if ok else 1
    print(f"  결과: {len(cases)-fails}/{len(cases)} 통과")
    return 0 if fails == 0 else 1


# ─────────────────────────────────────────────────────────────
# 9. main
# ─────────────────────────────────────────────────────────────
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="3채널 초안 생성 + 수치·금지어 검증")
    ap.add_argument("--raw", default="output/latest_raw.json")
    ap.add_argument("--out-dir", default="output")
    ap.add_argument("--slot", default=None, help="출력 폴더명 (기본: 수집 시각)")
    ap.add_argument("--mock", action="store_true", help="API 없이 결정론 초안 생성")
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--no-retry", action="store_true", help="검증 실패 시 재생성하지 않음")
    args = ap.parse_args(argv)

    if args.selftest:
        return selftest()

    raw = load_raw(args.raw)
    slot = args.slot or raw.get("slot") or now_kst().strftime("%Y-%m-%d_%H%M")

    mode = "mock"
    if args.mock:
        draft = build_mock(raw)
    else:
        key = os.environ.get("GEMINI_API_KEY", "").strip()
        if not key:
            print("[환경 오류] GEMINI_API_KEY가 없습니다.\n"
                  "  · 키 없이 구조만 확인하려면: python3 generate.py --mock\n"
                  "  · 키 발급: https://aistudio.google.com/apikey (무료 티어)", file=sys.stderr)
            return 3
        mode = "gemini"
        prompt = build_prompt(raw)
        attempt = 0
        while True:
            attempt += 1
            print(f"  · Gemini 호출 ({args.model}, 시도 {attempt}) ...", file=sys.stderr)
            try:
                text = call_gemini(prompt, args.model, key)
            except Exception as e:                     # noqa: BLE001
                hint = ""
                if "404" in str(e) or "not found" in str(e).lower():
                    hint = "\n  → 모델명이 잘못됐을 수 있습니다. --model gemini-2.5-flash 로 다시 실행해 보세요."
                elif "429" in str(e):
                    hint = "\n  → 무료 티어 분당/일일 한도 초과. 잠시 뒤 다시 실행하세요."
                elif "401" in str(e) or "403" in str(e):
                    hint = "\n  → API 키가 유효하지 않거나 Generative Language API가 비활성입니다."
                print(f"[Gemini 오류] {e}{hint}", file=sys.stderr)
                return 3
            try:
                draft = extract_json(text)
            except Exception as e:                     # noqa: BLE001
                print(f"  · JSON 파싱 실패({e}) — 재요청", file=sys.stderr)
                if attempt >= 2 or args.no_retry:
                    with open(os.path.join(args.out_dir or ".", f"raw_llm_{slot}.txt"), "w",
                              encoding="utf-8") as f:
                        f.write(text)
                    print("[중단] LLM 응답이 JSON이 아닙니다. raw 응답을 저장했습니다.", file=sys.stderr)
                    return 2
                prompt = prompt + "\n\n[재요청] 이전 응답이 JSON이 아니었습니다. JSON 객체 하나만 출력하세요."
                continue
            draft, schema_errs = normalize_draft(draft)
            if schema_errs and attempt < 2:
                prompt = prompt + f"\n\n[재요청] 누락된 필드: {', '.join(schema_errs)}. 스키마를 정확히 지켜라."
                continue
            break

    draft, schema_errs = normalize_draft(draft)
    draft["mode"] = mode
    draft["model"] = args.model if mode == "gemini" else "mock-template"
    draft["raw_path"] = args.raw
    draft["slot"] = slot
    draft["created_at_kst"] = now_kst().strftime("%Y-%m-%d %H:%M")
    if schema_errs:
        draft.setdefault("risk_flags", []).extend([f"스키마 경고: {e}" for e in schema_errs])

    draft = finalize(draft, raw)

    # 검증 실패 시 1회 재생성 (gemini 모드만; mock은 템플릿이라 재시도 무의미)
    if draft["validation"]["status"] == "blocked" and mode == "gemini" and not args.no_retry:
        reasons = draft["validation"]["blocking_reasons"]
        print(f"  · 검증 차단 {len(reasons)}건 — 교정 지시와 함께 1회 재생성", file=sys.stderr)
        fix_prompt = build_prompt(raw) + (
            "\n\n[교정 요청] 이전 초안이 아래 이유로 반려됐다. 같은 오류를 반복하지 말고 다시 작성하라.\n"
            + "\n".join(f"- {r}" for r in reasons)
            + "\n숫자는 [SNAPSHOT]의 값만 쓰고, 금지 표현은 쓰지 말 것."
        )
        try:
            text = call_gemini(fix_prompt, args.model, os.environ.get("GEMINI_API_KEY", ""))
            draft2, _ = normalize_draft(extract_json(text))
            draft2.update({"mode": mode, "model": args.model, "raw_path": args.raw,
                           "slot": slot, "created_at_kst": draft["created_at_kst"]})
            draft2 = finalize(draft2, raw)
            if draft2["validation"]["status"] == "passed":
                draft = draft2
                print("  · 재생성 초안이 검증을 통과했습니다.", file=sys.stderr)
        except Exception as e:                          # noqa: BLE001
            print(f"  · 재생성 실패: {e}", file=sys.stderr)

    path = write_outputs(draft, args.out_dir, slot)
    print_report(draft, path)
    return 0 if draft["validation"]["status"] == "passed" else 2


if __name__ == "__main__":
    sys.exit(main())
