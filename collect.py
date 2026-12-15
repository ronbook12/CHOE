#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
collect.py — 0원 크립토 시황 파이프라인 / 1단계: 수집 레이어

무료 공개 API만 사용해 시세·파생지표·심리지수·뉴스 헤드라인을 모아
`output/latest_raw.json` 하나로 저장합니다. LLM은 여기서 쓰지 않습니다.
(숫자는 이 파일이 만든 값만 신뢰하고, generate.py의 수치 검증기가 원본과 대조합니다.)

수집 소스 (전부 무료, 키 불필요)
  · 바이낸스 USDⓈ-M 선물 공개 API : ticker/24hr, premiumIndex, openInterestHist
  · 바이낸스 현물 공개 미러(data-api.binance.vision) : 선물 API가 막힐 때 24h 가격 대체
  · CoinGecko 공개 API : 시총·도미넌스, 가격 대체 소스
  · 업비트 공개 API : 원화 시세 (김치 프리미엄 계산용)
  · Alternative.me : 공포탐욕지수
  · 환율(open.er-api.com) : 김치 프리미엄 계산용 USD/KRW
  · RSS : Cointelegraph, CoinDesk, Decrypt, Bitcoin Magazine, NewsBTC, CoinGape,
          블록미디어, 코인데스크코리아

원칙
  · 소스 하나가 실패(타임아웃·HTTP 451·429 등)해도 그 소스만 건너뛰고 계속 진행합니다.
  · 모든 실패는 `source_status`에 이유와 함께 남기고, 끝에 요약을 출력합니다.
  · 한국 IP에서 fapi.binance.com은 HTTP 451(지역차단)입니다. 이때는 현물 미러로
    가격을 채우고 파생지표만 비웁니다. GitHub Actions(해외 러너)에서는 그대로 수집됩니다.

사용법
  python3 collect.py                        # 기본: BTC,ETH
  python3 collect.py --symbols BTCUSDT,ETHUSDT,SOLUSDT
  python3 collect.py --out output/latest_raw.json --timeout 10
  python3 collect.py --quiet                # 요약 출력 최소화 (Actions 로그용)

종료 코드
  0 = 정상 (일부 소스 실패 포함, 가격 데이터 1개 이상 확보)
  2 = 가격 데이터를 하나도 못 얻음 (파이프라인 중단)
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

KST = timezone(timedelta(hours=9))
UA = "crypto-media-auto/1.0 (+personal research bot; contact: repo owner)"

FAPI = "https://fapi.binance.com"              # USDⓈ-M 선물 (한국 IP 451)
SPOT_MIRROR = "https://data-api.binance.vision"  # 현물 공개 데이터 미러
COINGECKO = "https://api.coingecko.com/api/v3"
UPBIT = "https://api.upbit.com"
FNG = "https://api.alternative.me/fng/"
FX_URL = "https://open.er-api.com/v6/latest/USD"

COINGECKO_IDS = {
    "BTC": "bitcoin", "ETH": "ethereum", "SOL": "solana", "XRP": "ripple",
    "BNB": "binancecoin", "DOGE": "dogecoin", "ADA": "cardano",
    "AVAX": "avalanche-2", "LINK": "chainlink", "TON": "the-open-network",
}

RSS_FEEDS = [
    ("CoinTelegraph", "https://cointelegraph.com/rss"),
    ("CoinDesk", "https://www.coindesk.com/arc/outboundfeeds/rss/"),
    ("Decrypt", "https://decrypt.co/feed"),
    ("Bitcoin Magazine", "https://bitcoinmagazine.com/feed"),
    ("NewsBTC", "https://www.newsbtc.com/feed/"),
    ("CoinGape", "https://coingape.com/feed/"),
    ("블록미디어", "https://www.blockmedia.co.kr/feed/"),
    ("코인데스크코리아", "https://www.coindeskkorea.com/feed"),
]


# ──────────────────────────────────────────────────────────────
# HTTP helpers (표준 라이브러리만 사용 → requirements.txt 설치 부담 없음)
# ──────────────────────────────────────────────────────────────
class SourceError(Exception):
    """소스 하나의 실패. 파이프라인은 이 예외를 잡아 해당 소스만 건너뜁니다."""

    def __init__(self, message, *, status=None, url=None, blocked_region=False):
        super().__init__(message)
        self.message = message
        self.status = status
        self.url = url
        self.blocked_region = blocked_region


def http_get(url, *, timeout=12, retries=2, accept=None, max_bytes=4_000_000):
    """GET 요청. 실패 시 SourceError. 429/5xx/타임아웃은 지수 백오프로 재시도."""
    headers = {"User-Agent": UA, "Accept-Encoding": "gzip, deflate"}
    if accept:
        headers["Accept"] = accept
    last = None
    for attempt in range(retries + 1):
        started = time.time()
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read(max_bytes)
                if resp.headers.get("Content-Encoding") == "gzip":
                    import gzip
                    raw = gzip.decompress(raw)
                return raw, {"http": resp.status, "ms": int((time.time() - started) * 1000)}
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read(400).decode("utf-8", "replace")
            except Exception:
                pass
            blocked = e.code == 451 or "restricted location" in body
            last = SourceError(
                f"HTTP {e.code}" + (" (지역차단/451 — 해외 러너에서 실행하면 해결)" if blocked else
                                    (f" {body[:120]}" if body else "")),
                status=e.code, url=url, blocked_region=blocked,
            )
            if e.code in (451, 403, 404, 410):     # 재시도 무의미
                raise last
            if e.code == 429 and attempt < retries:  # 호출 제한 → 좀 더 길게 쉬었다 재시도
                time.sleep(8 * (attempt + 1))
                continue
            if attempt == retries:
                raise last
        except (urllib.error.URLError, socket.timeout, TimeoutError, ssl.SSLError, ConnectionError) as e:
            last = SourceError(f"연결 실패: {type(e).__name__}: {str(e)[:120]}", url=url)
            if attempt == retries:
                raise last
        except Exception as e:                      # noqa: BLE001 - 어떤 예외도 소스 1개 실패로 격리
            raise SourceError(f"예외: {type(e).__name__}: {str(e)[:120]}", url=url)
        time.sleep(min(2 ** attempt + random.random(), 8))
    raise last or SourceError("알 수 없는 오류", url=url)


def get_json(url, **kw):
    raw, meta = http_get(url, accept="application/json", **kw)
    try:
        return json.loads(raw.decode("utf-8", "replace")), meta
    except json.JSONDecodeError as e:
        raise SourceError(f"JSON 파싱 실패: {e}", url=url)


def num(v):
    """문자열/None → float 또는 None. 숫자가 아니면 None."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def rnd(v, digits=2):
    return None if v is None else round(v, digits)


# ──────────────────────────────────────────────────────────────
# 소스별 수집기 — 각각 실패해도 예외를 밖으로 던지지 않고 status만 남김
# ──────────────────────────────────────────────────────────────
def fetch_binance_futures(symbols, timeout, notes):
    """선물 24h 시세 + 펀딩비 + 미결제약정(OI) 추이."""
    out = {"tickers": {}, "derivatives": {}}
    for sym in symbols:
        t, meta = get_json(f"{FAPI}/fapi/v1/ticker/24hr?symbol={sym}", timeout=timeout)
        out["tickers"][sym] = {
            "price": num(t.get("lastPrice")),
            "change_pct_24h": num(t.get("priceChangePercent")),
            "high_24h": num(t.get("highPrice")),
            "low_24h": num(t.get("lowPrice")),
            "quote_volume_24h_usd": num(t.get("quoteVolume")),
            "weighted_avg_price": num(t.get("weightedAvgPrice")),
            "source": "binance_futures.ticker/24hr",
            "ms": meta["ms"],
        }

        pre, _ = get_json(f"{FAPI}/fapi/v1/premiumIndex?symbol={sym}", timeout=timeout)
        d = {
            "mark_price": num(pre.get("markPrice")),
            "index_price": num(pre.get("indexPrice")),
            "last_funding_rate": num(pre.get("lastFundingRate")),
            "next_funding_time_kst": None,
        }
        if d["last_funding_rate"] is not None:
            d["funding_rate_pct"] = rnd(d["last_funding_rate"] * 100, 5)
        nft = num(pre.get("nextFundingTime"))
        if nft:
            d["next_funding_time_kst"] = datetime.fromtimestamp(nft / 1000, KST).strftime("%Y-%m-%d %H:%M")

        # OI 추이 (period=1h, limit=8 → 최근 7시간 변화율)
        oi, _ = get_json(f"{FAPI}/futures/data/openInterestHist?symbol={sym}&period=1h&limit=8",
                         timeout=timeout)
        series = []
        for row in oi or []:
            v = num(row.get("sumOpenInterest"))
            if v is not None:
                series.append({
                    "ts_kst": datetime.fromtimestamp(int(row["timestamp"]) / 1000, KST).strftime("%m-%d %H:%M"),
                    "oi_base": rnd(v, 2),
                    "oi_usd": rnd(num(row.get("sumOpenInterestValue")), 0),
                })
        if series:
            d["oi_series"] = series
            d["open_interest_base"] = series[-1]["oi_base"]
            d["open_interest_usd"] = series[-1]["oi_usd"]
            if series[0]["oi_base"]:
                d["oi_change_pct_7h"] = rnd((series[-1]["oi_base"] / series[0]["oi_base"] - 1) * 100, 2)
        out["derivatives"][sym] = d
    return out


def fetch_binance_spot(symbols, timeout):
    """선물 API가 지역차단일 때 쓰는 현물 미러. 24h 가격·등락·고저·거래대금."""
    out = {}
    for sym in symbols:
        t, meta = get_json(f"{SPOT_MIRROR}/api/v3/ticker/24hr?symbol={sym}", timeout=timeout)
        out[sym] = {
            "price": num(t.get("lastPrice")),
            "change_pct_24h": num(t.get("priceChangePercent")),
            "high_24h": num(t.get("highPrice")),
            "low_24h": num(t.get("lowPrice")),
            "quote_volume_24h_usd": num(t.get("quoteVolume")),
            "weighted_avg_price": num(t.get("weightedAvgPrice")),
            "source": "binance_spot_public.ticker/24hr",
            "ms": meta["ms"],
        }
    return out


def fetch_coingecko(coins, timeout):
    """가격 대체 소스 + 전체 시총/도미넌스."""
    out = {"prices": {}, "global": None}
    ids = [COINGECKO_IDS[c] for c in coins if c in COINGECKO_IDS]
    if ids:
        q = urllib.parse.urlencode({
            "ids": ",".join(ids), "vs_currencies": "usd,krw",
            "include_24hr_change": "true", "include_24hr_vol": "true",
        })
        data, _ = get_json(f"{COINGECKO}/simple/price?{q}", timeout=timeout)
        for coin in coins:
            cid = COINGECKO_IDS.get(coin)
            row = (data or {}).get(cid or "", {})
            if row.get("usd") is not None:
                out["prices"][coin] = {
                    "price": num(row.get("usd")),
                    "krw_price": num(row.get("krw")),
                    "change_pct_24h": rnd(num(row.get("usd_24h_change")), 2),
                    "quote_volume_24h_usd": rnd(num(row.get("usd_24h_vol")), 0),
                    "source": "coingecko.simple/price",
                }
    g, _ = get_json(f"{COINGECKO}/global", timeout=timeout)
    gd = (g or {}).get("data") or {}
    if gd:
        out["global"] = {
            "total_mcap_usd": rnd(num((gd.get("total_market_cap") or {}).get("usd")), 0),
            "total_volume_usd": rnd(num((gd.get("total_volume") or {}).get("usd")), 0),
            "mcap_change_pct_24h": rnd(num(gd.get("market_cap_change_percentage_24h_usd")), 2),
            "btc_dominance": rnd(num((gd.get("market_cap_percentage") or {}).get("btc")), 2),
            "eth_dominance": rnd(num((gd.get("market_cap_percentage") or {}).get("eth")), 2),
            "source": "coingecko.global",
        }
    return out


def fetch_upbit(coins, timeout):
    """원화 시세 (김치 프리미엄)."""
    markets = [f"KRW-{c}" for c in coins]
    if not markets:
        return {}
    q = urllib.parse.urlencode({"markets": ",".join(markets)})
    data, _ = get_json(f"{UPBIT}/v1/ticker?{q}", timeout=timeout)
    out = {}
    for row in data or []:
        coin = str(row.get("market", "")).replace("KRW-", "")
        out[coin] = {
            "krw_price": rnd(num(row.get("trade_price")), 4),
            "change_pct_24h": rnd((num(row.get("signed_change_rate")) or 0) * 100, 2),
            "source": "upbit.ticker",
        }
    return out


def fetch_fx(timeout):
    data, _ = get_json(FX_URL, timeout=timeout)
    krw = num(((data or {}).get("rates") or {}).get("KRW"))
    if krw is None:
        raise SourceError("USD/KRW 환율이 응답에 없음")
    return {"usd_krw": rnd(krw, 2), "source": "open.er-api.com", "updated_utc": data.get("time_last_update_utc")}


def fetch_fng(timeout):
    data, _ = get_json(f"{FNG}?limit=1", timeout=timeout)
    row = ((data or {}).get("data") or [{}])[0]
    val = num(row.get("value"))
    if val is None:
        raise SourceError("공포탐욕지수 값이 없음")
    klass = row.get("value_classification") or ""
    ko = {
        "Extreme Fear": "극단적 공포", "Fear": "공포", "Neutral": "중립",
        "Greed": "탐욕", "Extreme Greed": "극단적 탐욕",
    }.get(klass, klass)
    ts = num(row.get("timestamp"))
    return {
        "value": int(val),
        "label_en": klass,
        "label_ko": ko,
        "as_of_kst": datetime.fromtimestamp(ts, KST).strftime("%Y-%m-%d") if ts else None,
        "source": "alternative.me/fng",
    }


def _clean(text):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", text or "")).strip()


def fetch_news(timeout, per_feed=4):
    """RSS 헤드라인만. (본문 전재 금지 — 제목·링크·시각만 저장)"""
    items, status = [], {}
    for name, url in RSS_FEEDS:
        try:
            raw, meta = http_get(url, timeout=timeout, accept="application/rss+xml, application/xml, text/xml")
            root = ET.fromstring(raw)
            count = 0
            for it in root.iter("item"):
                title = _clean(it.findtext("title"))
                link = (it.findtext("link") or "").strip()
                if not title or not link:
                    continue
                published = None
                pd = (it.findtext("pubDate") or "").strip()
                if pd:
                    try:
                        published = parsedate_to_datetime(pd)
                        if published.tzinfo is None:
                            published = published.replace(tzinfo=timezone.utc)
                    except (TypeError, ValueError):
                        published = None
                items.append({
                    "title": title,
                    "source": name,
                    "link": link,
                    "published_utc": published.astimezone(timezone.utc).isoformat() if published else None,
                    "published_kst": published.astimezone(KST).strftime("%m-%d %H:%M") if published else None,
                })
                count += 1
                if count >= per_feed:
                    break
            status[name] = {"ok": True, "items": count, "ms": meta["ms"]}
        except Exception as e:                      # noqa: BLE001 - 피드 1개 실패는 무시
            status[name] = {"ok": False, "error": getattr(e, "message", str(e))[:160]}
    # 제목 중복 제거 + 최신순
    seen, uniq = set(), []
    for it in sorted(items, key=lambda x: x["published_utc"] or "", reverse=True):
        key = re.sub(r"[^0-9a-z가-힣]", "", it["title"].lower())[:60]
        if key in seen:
            continue
        seen.add(key)
        uniq.append(it)
    return uniq, status


# ──────────────────────────────────────────────────────────────
# 파생 계산 — LLM이 만들지 않고 코드가 계산하는 값
# ──────────────────────────────────────────────────────────────
def round_levels(price):
    """심리적 라운드 넘버(지지/저항 후보)와 현재가로부터의 거리(%)."""
    if not price:
        return []
    if price >= 10000:
        step = 1000
    elif price >= 1000:
        step = 100
    elif price >= 100:
        step = 10
    elif price >= 10:
        step = 1
    else:
        step = 0.1
    low = (price // step) * step
    levels = [low, low + step]
    return [{"level": rnd(lv, 4), "distance_pct": rnd((price / lv - 1) * 100, 2)} for lv in levels if lv]


def derive(assets, derivatives, coins):
    out = {}
    for coin in coins:
        a = assets.get(coin)
        if not a or not a.get("price"):
            continue
        price = a["price"]
        d = {"round_levels": round_levels(price)}
        if a.get("high_24h"):
            d["from_high_pct"] = rnd((price / a["high_24h"] - 1) * 100, 2)
        if a.get("low_24h"):
            d["from_low_pct"] = rnd((price / a["low_24h"] - 1) * 100, 2)
        if a.get("quote_volume_24h_usd"):
            d["quote_volume_24h_usd_bn"] = rnd(a["quote_volume_24h_usd"] / 1e9, 2)
        der = derivatives.get(coin)
        if der and der.get("oi_change_pct_7h") is not None:
            d["oi_change_pct_7h"] = der["oi_change_pct_7h"]
            # 가격↓ + OI↑ = 신규 숏 유입 / 가격↑ + OI↑ = 신규 롱 유입 (해석 라벨만 코드가 부여)
            chg = a.get("change_pct_24h") or 0
            d["flow_read"] = ("신규 숏 유입 우세" if chg < 0 else "신규 롱 유입 우세") \
                if der["oi_change_pct_7h"] > 0 else ("숏 청산 우세" if chg > 0 else "포지션 정리 우세")
        out[coin] = d
    return out


# ──────────────────────────────────────────────────────────────
# main
# ──────────────────────────────────────────────────────────────
def build(args):
    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    coins = [re.sub(r"(USDT|USDC|BUSD|PERP)$", "", s) for s in symbols]
    now_utc = datetime.now(timezone.utc)
    now_kst = now_utc.astimezone(KST)
    status, warnings_ = {}, []

    raw = {
        "schema": "crypto_auto.raw.v1",
        "generated_by": "collect.py",
        "captured_at_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "captured_at_kst": now_kst.strftime("%Y-%m-%d %H:%M"),
        "slot": now_kst.strftime("%Y-%m-%d_%H%M"),
        "symbols": symbols,
        "assets": {},
        "derivatives": {},
        "sentiment": {},
        "global": None,
        "fx": None,
        "kimchi": {},
        "news": [],
        "derived": {},
        "source_status": status,
        "warnings": warnings_,
    }

    # 1) 선물 (가격 + 펀딩 + OI)
    fut_prices = {}
    try:
        fut = fetch_binance_futures(symbols, args.timeout, warnings_)
        fut_prices = fut["tickers"]
        raw["derivatives"] = fut["derivatives"]
        status["binance_futures"] = {"ok": True, "tickers": list(fut_prices), "note": "선물 24h·펀딩·OI"}
    except Exception as e:                          # noqa: BLE001
        status["binance_futures"] = {
            "ok": False, "error": getattr(e, "message", str(e))[:200],
            "blocked_region": getattr(e, "blocked_region", False),
        }
        warnings_.append("바이낸스 선물 API 실패 → 현물/CoinGecko로 가격만 대체, 파생지표 없음")

    # 2) 현물 미러 (선물 실패 시 가격 대체)
    if not fut_prices:
        try:
            spot = fetch_binance_spot(symbols, args.timeout)
            fut_prices = spot
            status["binance_spot_public"] = {"ok": True, "tickers": list(spot)}
        except Exception as e:                      # noqa: BLE001
            status["binance_spot_public"] = {"ok": False, "error": getattr(e, "message", str(e))[:200]}
    else:
        status["binance_spot_public"] = {"ok": True, "skipped": "선물 API 성공으로 불필요"}

    # 3) CoinGecko (가격 보완 + 시총)
    cg = {"prices": {}, "global": None}
    try:
        cg = fetch_coingecko(coins, args.timeout)
        status["coingecko"] = {"ok": True, "prices": list(cg["prices"]), "global": bool(cg["global"])}
        raw["global"] = cg["global"]
    except Exception as e:                          # noqa: BLE001
        status["coingecko"] = {"ok": False, "error": getattr(e, "message", str(e))[:200]}

    # 4) 업비트 + 환율 (김치 프리미엄)
    upbit = {}
    try:
        upbit = fetch_upbit(coins, args.timeout)
        status["upbit"] = {"ok": True, "markets": list(upbit)}
    except Exception as e:                          # noqa: BLE001
        status["upbit"] = {"ok": False, "error": getattr(e, "message", str(e))[:200]}
    try:
        raw["fx"] = fetch_fx(args.timeout)
        status["fx"] = {"ok": True, "usd_krw": raw["fx"]["usd_krw"]}
    except Exception as e:                          # noqa: BLE001
        status["fx"] = {"ok": False, "error": getattr(e, "message", str(e))[:200]}

    # 5) 자산 통합 (선물 → 현물 → CoinGecko 우선순위)
    for coin, sym in zip(coins, symbols):
        a = None
        if fut_prices.get(sym):
            a = dict(fut_prices[sym])
        if (not a or not a.get("price")) and cg["prices"].get(coin):
            c = cg["prices"][coin]
            a = {
                "price": c.get("price"),
                "change_pct_24h": c.get("change_pct_24h"),
                "high_24h": (a or {}).get("high_24h"),
                "low_24h": (a or {}).get("low_24h"),
                "quote_volume_24h_usd": c.get("quote_volume_24h_usd") or (a or {}).get("quote_volume_24h_usd"),
                "source": "coingecko.simple/price",
            }
            warnings_.append(f"{coin}: 24h 고가/저가는 바이낸스 실패로 확인 불가(null)")
        if not a or not a.get("price"):
            warnings_.append(f"{coin}: 가격 확보 실패 — 발행 시 이 자산은 제외 권장")
            continue
        a["krw_price"] = upbit.get(coin, {}).get("krw_price")
        a["coin"] = coin
        raw["assets"][coin] = a

        # 김치 프리미엄 = (업비트 원화가 / (글로벌 달러가 × 환율) - 1) × 100
        if a.get("krw_price") and raw["fx"] and a.get("price"):
            fair = a["price"] * raw["fx"]["usd_krw"]
            raw["kimchi"][coin] = {
                "premium_pct": rnd((a["krw_price"] / fair - 1) * 100, 2),
                "upbit_krw": a["krw_price"],
                "global_krw_equiv": rnd(fair, 0),
            }

    # 6) 심리지수
    try:
        raw["sentiment"]["fear_greed"] = fetch_fng(args.timeout)
        status["fng"] = {"ok": True, "value": raw["sentiment"]["fear_greed"]["value"]}
    except Exception as e:                          # noqa: BLE001
        status["fng"] = {"ok": False, "error": getattr(e, "message", str(e))[:200]}

    # 7) 뉴스 헤드라인
    try:
        news, feed_status = fetch_news(args.timeout)
        raw["news"] = news[: args.news_limit]
        status["rss"] = {"ok": any(v.get("ok") for v in feed_status.values()), "feeds": feed_status}
    except Exception as e:                          # noqa: BLE001
        status["rss"] = {"ok": False, "error": getattr(e, "message", str(e))[:200]}

    # 8) 파생값
    raw["derived"] = derive(raw["assets"], raw["derivatives"], coins)
    raw["news_count"] = len(raw["news"])
    return raw


def print_summary(raw):
    def yn(b):
        return "OK " if b else "FAIL"

    print("\n── 수집 요약 ─────────────────────────────────────────")
    for name, st in raw["source_status"].items():
        line = f"  [{yn(st.get('ok'))}] {name}"
        if st.get("error"):
            line += f"  ← {st['error']}"
        if st.get("skipped"):
            line += f"  ({st['skipped']})"
        print(line)
    print("\n── 시세 ────────────────────────────────────────────")
    for coin, a in raw["assets"].items():
        print(f"  {coin:<5} {a.get('price'):>12,.2f} USD  ({a.get('change_pct_24h'):+.2f}%)  "
              f"source={a.get('source')}")
        der = raw["derivatives"].get(coin) or {}
        if der:
            print(f"        펀딩 {der.get('funding_rate_pct')}%  OI {der.get('open_interest_base')} "
                  f"({der.get('oi_change_pct_7h')}%/7h)")
        k = raw["kimchi"].get(coin)
        if k:
            print(f"        김치 프리미엄 {k['premium_pct']:+.2f}%")
    fg = raw["sentiment"].get("fear_greed")
    if fg:
        print(f"  공포탐욕지수 {fg['value']} ({fg['label_ko']})")
    if raw["global"]:
        g = raw["global"]
        print(f"  전체 시총 ${(g['total_mcap_usd'] or 0)/1e12:.2f}T ({g['mcap_change_pct_24h']:+.2f}%)"
              f" · BTC 도미넌스 {g['btc_dominance']}%")
    print(f"  뉴스 헤드라인 {len(raw['news'])}건")
    for n in raw["news"][:5]:
        print(f"    · [{n['source']}] {n['title'][:70]}")
    if raw["warnings"]:
        print("\n── 경고 ────────────────────────────────────────────")
        for w in raw["warnings"]:
            print(f"  ! {w}")
    print("────────────────────────────────────────────────────")


def main(argv=None):
    ap = argparse.ArgumentParser(description="0원 크립토 시세·뉴스 수집기 (무료 공개 API만)")
    ap.add_argument("--symbols", default=os.environ.get("SYMBOLS", "BTCUSDT,ETHUSDT"))
    ap.add_argument("--out", default="output/latest_raw.json")
    ap.add_argument("--timeout", type=float, default=12)
    ap.add_argument("--news-limit", type=int, default=14)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)

    raw = build(args)
    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(raw, f, ensure_ascii=False, indent=2)

    if not args.quiet:
        print_summary(raw)
    ok_sources = sum(1 for s in raw["source_status"].values() if s.get("ok"))
    print(f"\n저장: {args.out}  (소스 {ok_sources}/{len(raw['source_status'])} 정상, "
          f"{raw['captured_at_kst']} KST)")
    if not raw["assets"]:
        print("가격 데이터를 하나도 확보하지 못했습니다.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
