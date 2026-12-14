#!/usr/bin/env python3
"""Antares-only extension of the existing Janus watcher and Telegram route.

Other v13 topics, state, schedule, sender and ownership rules remain unchanged.
Old publication dates are never treated as new events. Receipt state is separate
from historical observations and is persisted before/after each actual send.
"""
from __future__ import annotations
import argparse
import datetime as dt
import html
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
UPSTREAM = ROOT / "upstream"
OUT = UPSTREAM / "out"
CANDIDATES = OUT / "janus_antares_candidates.json"
STATUS = OUT / "janus_antares_status.json"
LEDGER = ROOT / "nuclear_janus_antares_delivery.json"
NEWSROOM = "https://www.antaresindustries.com/newsroom"
NEWSROOM_FALLBACKS = ("https://antaresindustries.com/updates", "https://www.antaresindustries.com/updates", "https://antaresindustries.com/newsroom")
HOSTS = {"antaresindustries.com", "www.antaresindustries.com"}
UTC = dt.timezone.utc
KST = dt.timezone(dt.timedelta(hours=9))
# Last article on the official listing confirmed during the 2026-12-14 audit.
# Historical facts are NOT fabricated delivery receipts.
BASELINE = dt.date(2026, 12, 2)
HISTORY = {
    "antares-raises-470m-series-c-to-deploy-nuclear-microreactors-for-critical-missions": "2026-07-27",
    "antares-awarded-army-janus-agreement-at-fort-bragg": "2026-08-26",
    "antares-announces-multi-year-triso-fuel-supply-agreement-with-standard-nuclear": "2026-08-27",
    "antares-and-centrus-sign-multi-year-haleu-supply-contract": "2026-09-17",
    "bwxt-fuel-agreement": "2026-10-27",
    "roadmap-update-jordan": "2026-11-06",
    "converdyn-agreement": "2026-12-02",
}
# The six links in the user's confirmed December 14 batch; do not replay.
USER_REPORTED_BATCH = set(HISTORY) - {"roadmap-update-jordan"}
MONTH = r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
DATE_RE = re.compile(r"\b(" + MONTH + r")\.?\s+(\d{1,2}),?\s+(20\d{2})\b", re.I)


def iso_now():
    return dt.datetime.now(UTC).isoformat(timespec="seconds")


def load(path, default=None):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def save(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temp.replace(path)


def slug_for(url):
    try:
        p = urllib.parse.urlsplit(url)
    except ValueError:
        return ""
    if p.scheme != "https" or p.hostname not in HOSTS:
        return ""
    m = re.fullmatch(r"/(?:newsroom|updates)/([a-z0-9-]+)/?", p.path, re.I)
    if not m:
        return ""
    return m.group(1).lower()


def canonical(slug):
    return NEWSROOM + "/" + slug


def parse_date(value):
    value = str(value or "").strip()
    m = DATE_RE.search(value)
    if m:
        try:
            return dt.date(int(m.group(3)), dt.datetime.strptime(m.group(1)[:3].title(), "%b").month, int(m.group(2)))
        except ValueError:
            return None
    m = re.fullmatch(r"(20\d{2}-\d{2}-\d{2})(?:[T ].*)?", value)
    if m:
        try:
            return dt.date.fromisoformat(m.group(1))
        except ValueError:
            return None
    return None


def published_date(soup, listing_date=None):
    values = set()
    for node in soup.select('meta[property="article:published_time"], meta[name="datePublished"], meta[itemprop="datePublished"]'):
        value = parse_date(node.get("content"))
        if value:
            values.add(value)
    for node in soup.select('time[datetime], [itemprop="datePublished"]'):
        value = parse_date(node.get("datetime") or node.get("content") or node.get_text(" ", strip=True))
        if value:
            values.add(value)
    # Only explicit date near article H1; never scan body for quoted old dates.
    h1 = soup.find("h1")
    if h1:
        for node in list(h1.previous_elements)[:30] + list(h1.next_elements)[:30]:
            if getattr(node, "name", None) not in ("p", "span", "div", "time"):
                continue
            value = node.get_text(" ", strip=True)
            if len(value) <= 28 and DATE_RE.fullmatch(value):
                day = parse_date(value)
                if day:
                    values.add(day)
    if len(values) > 1:
        raise ValueError("publication date conflict")
    day = next(iter(values), None)
    if day and listing_date and day != listing_date:
        raise ValueError("listing/detail publication date conflict")
    # The list's explicitly dated card is also first-party publication evidence.
    return day or listing_date


def listing_items(raw, source_url=NEWSROOM):
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(raw, "html.parser")
    rows = {}
    for a in soup.find_all("a", href=True):
        target = urllib.parse.urljoin(source_url.rstrip("/") + "/", a["href"])
        slug = slug_for(target)
        if not slug:
            continue
        day = None
        # Look only at this card (not a whole news grid containing many dates).
        for node in (a, a.parent, getattr(a.parent, "parent", None)):
            if node is None:
                continue
            value = node.get_text(" ", strip=True)
            if len(value) > 600:
                continue
            dates = set(parse_date(m.group(0)) for m in DATE_RE.finditer(value))
            dates.discard(None)
            if len(dates) == 1:
                day = next(iter(dates))
                break
        existing = rows.get(slug)
        if existing and day and existing["day"] and existing["day"] != day:
            raise ValueError("conflicting duplicate publication cards")
        rows[slug] = {"url": target, "day": day or (existing or {}).get("day"),
                      "title": a.get_text(" ", strip=True)}
    if not rows:
        raise ValueError("official newsroom contains no article links")
    return rows


def fetch(url):
    import requests
    r = requests.get(url, timeout=(5, 12), headers={"User-Agent":"KHS-Janus-Antares/2.0", "Accept-Language":"en-US,en;q=0.9"})
    r.raise_for_status()
    final = urllib.parse.urlsplit(r.url)
    if final.hostname not in HOSTS or not r.text.strip():
        raise ValueError("unexpected official source response")
    return r.text


def fetch_listing():
    errors=[]
    for url in (NEWSROOM, *NEWSROOM_FALLBACKS):
        try:
            rows=listing_items(fetch(url),url)
            print("antares_official_listing_verified="+url+" articles="+str(len(rows)))
            return rows
        except Exception as exc:
            errors.append(f"{url}: {type(exc).__name__}: {str(exc)[:160]}")
    raise RuntimeError(" | ".join(errors))


def fetch_detail(slug,row):
    errors=[]
    for url in dict.fromkeys((canonical(slug), row["url"], "https://antaresindustries.com/updates/"+slug,
                              "https://www.antaresindustries.com/updates/"+slug)):
        try:
            value=detail(slug,row,fetch(url))
            value["url"]=url
            return value
        except Exception as exc:
            errors.append(f"{url}: {type(exc).__name__}: {str(exc)[:120]}")
    raise RuntimeError(" | ".join(errors))


def detail(slug, row, raw):
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(raw, "html.parser")
    day = published_date(soup, row.get("day"))
    if not day or day > dt.datetime.now(KST).date():
        raise ValueError("official publication date missing/invalid")
    h1 = soup.find("h1")
    title = h1.get_text(" ", strip=True) if h1 else ""
    if not title:
        node = soup.select_one('meta[property="og:title"]')
        title = str(node.get("content", "")) if node else ""
    if len(title) < 10 or re.search(r"access denied|not found|captcha|server error", title, re.I):
        raise ValueError("official article title missing/invalid")
    for node in soup.select("nav, footer, header, script, style, noscript, form"):
        node.decompose()
    scope = soup.find("article") or soup.find("main") or soup.body
    if scope is None:
        raise ValueError("article body missing")
    paras = list(dict.fromkeys(" ".join(x.get_text(" ", strip=True).split()) for x in scope.find_all(["p", "li"])))
    paras = [x for x in paras if len(x) >= 60 and not re.search(r"subscribe|cookie policy|privacy policy|sign up for", x, re.I)]
    if len(" ".join(paras)) < 180 or "antares" not in (" ".join(paras) + title).lower():
        raise ValueError("article body/issuer verification failed")
    return {"slug": slug, "day": day.isoformat(), "title": title, "url": canonical(slug), "paras": paras}


def category(title, body):
    low = title.lower()
    if re.search(r"\b(?:raises?|financing|funding|series [a-z]|equity|debt)\b", low):
        return "자금조달", "자금 확보에 긍정적일 수 있으나 차입·지분희석 및 실제 집행을 분리", "자금 납입·차입 조건·설비투자 집행"
    if re.search(r"\b(?:fuel|haleu|triso|uranium|converdyn|enrichment)\b", low):
        return "핵연료 공급망", "연료 확보 위험 완화 가능; 최소 구매량·납기·개별 발주 및 실제 인도와 구분", "계약 당사자·확정 물량·납기·선수금·검수"
    if re.search(r"\b(?:janus|army|air force|space force|award|contract|agreement|selected|customer)\b", low):
        return "고객·계약", "실제 계약 조건 충족 시 사업화 가시성 개선; 선정·계약 상한·기성 지급·매출을 구분", "확정 물량·지급 조건·기술 목표 및 실제 수령"
    if re.search(r"\b(?:criticality|license|approval|safety|test|milestone|roadmap|deploy|power|manufactur|factory|reactor)\w*\b", low):
        return "실증·인허가·일정", "실증 진전은 상업화 위험을 낮출 수 있으나 시험·허가·운전·매출은 별개", "실제 완료 단계·실패 요인·다음 시험/허가 일정"
    return None


def facts_for(article):
    # Select actual article-body sentences, not menu/card headlines.
    # No invented counterparty, amount, capacity or direction.
    sentences = []
    for para in article["paras"]:
        sentences.extend(re.split(r"(?<=[.!?])\s+(?=[A-Z“])", para))
    patterns = (
        r"\b(?:has|have)\s+(?:signed|executed|raised|secured|completed|achieved|selected|awarded)\b|\b(?:entered into|binding|prepayments?|minimum purchase|task orders?)\b",
        r"\b(?:million|billion|MTU|metric ton|MW|MWe|GW|reactors?|years?)\b|\b20\d{2}\b",
        r"\b(?:subject to|conditional|deliver|fabricat|milestone|payment|target|planned|approval|risk|permit|delay|cancel|terminat)\w*",
    )
    ranked = []
    for i, sentence in enumerate(sentences):
        sentence = " ".join(sentence.split())
        if not 45 <= len(sentence) <= 520 or sentence.startswith(("“", '"', "‘")):
            continue
        score = sum(bool(re.search(p, sentence, re.I)) for p in patterns)
        if score >= 2:
            ranked.append((-score, i, sentence))
    ranked.sort()
    selected = sorted(ranked[:6], key=lambda x:x[1])
    return [v[2] for v in selected]


def translated(text):
    sys.path.insert(0, str(UPSTREAM / "scripts"))
    import janus_watch_v2 as j2
    value = j2._translate_ko(text)
    if not isinstance(value, str) or not re.search(r"[가-힣]", value) or j2._BAD_TITLE_RE.search(value):
        raise ValueError("Korean translation not verified")
    return value


def render(article, translate=translated):
    kind = category(article["title"], " ".join(article["paras"]))
    if kind is None:
        return None
    facts = facts_for(article)
    if len(facts) < 2:
        raise ValueError("material article body facts not sufficiently extracted")
    title = translate(article["title"])
    category_name, direction, follow = kind
    if re.search(r"\b(?:terminat|cancel|delay|postpon|failed|suspend|withdraw)\w*\b", article["title"], re.I):
        direction = "부정적 가능성 또는 일정 악화; 본문상 실제 변경 조건 확인"
    if re.search(r"\b(?:plans?|targets?|expects?|proposes?|aims?)\b", article["title"], re.I):
        direction = "계획·목표 단계 — 확정 계약·완료·매출로 승격 금지"
    esc = lambda x:html.escape(str(x))
    body = [
        "<b>[원전·Janus | Antares]</b>",
        f"<b>{esc(title)}</b>",
        f"발표일: {esc(article['day'])} · 확인일: {dt.datetime.now(KST):%Y-%m-%d %H:%M} KST",
        f"분류: {esc(category_name)}",
        f"<b>판정: {esc(direction)}</b>",
        "",
        "<b>■ 원문에서 확인한 사실</b>",
    ]
    for fact in facts:
        ko = translate(fact)
        body.append("• " + esc(ko))
        # Keep material original units/amounts if translation may alter them.
        nums = re.findall(r"\$\s*[\d,.]+\s*(?:million|billion)?|\b[\d,.]+\s*(?:MTUs?|metric tons?|MW[e|t]?|GW|reactors?|years?)\b", fact, re.I)
        if nums:
            body.append("  원문 수치: " + esc(" / ".join(dict.fromkeys(nums))))
    body += ["", "<b>■ 실적·시장 영향</b>", "• " + esc(direction),
             "• 이번 발표만으로 별도 확정 매출·실제 주가 반응을 단정하지 않음.",
             "", "<b>■ 다음 확인·실패 경로</b>", "• " + esc(follow),
             "• 인허가·실증·자금 및 실제 발주/납품 여부를 분리 확인.",
             f'<a href="{html.escape(article["url"], quote=True)}">공식 원문 보기</a>']
    result = "\n".join(body)
    # Atomic one-event message. Never truncate an article or split an HTML tag.
    if len(result) > 3800:
        raise ValueError("verified report exceeds one-message limit; review required, no truncation")
    return result


def initial_state():
    return {"version":1, "events":{}, "pending":{}, "last_source_success":None}


def state():
    obj = load(LEDGER, initial_state())
    if obj.get("version") != 1 or not isinstance(obj.get("events"),dict) or not isinstance(obj.get("pending"),dict):
        raise ValueError("Antares ledger malformed; never reset")
    return obj


def collect():
    st = state()
    result = {"candidates":[], "historical":{}, "errors":[], "source_status":"unknown"}
    try:
        rows = fetch_listing()
        result["source_status"] = "checked"
        for slug, row in rows.items():
            if slug in st["events"] or slug in st["pending"]:
                continue
            known = parse_date(HISTORY.get(slug))
            if known:
                result["historical"][slug] = {"published":known.isoformat(), "status":"historical_baseline_not_delivery",
                                              "prior_user_reported_batch":slug in USER_REPORTED_BATCH}
                continue
            if row["day"] and row["day"] <= BASELINE:
                result["historical"][slug] = {"published":row["day"].isoformat(),"status":"historical_baseline_not_delivery"}
                continue
            try:
                article = fetch_detail(slug,row)
                if dt.date.fromisoformat(article["day"]) <= BASELINE:
                    result["historical"][slug] = {"published":article["day"],"status":"historical_baseline_not_delivery"}
                    continue
                report = render(article)
                if report is None:
                    result["historical"][slug] = {"published":article["day"],"status":"nonmaterial_classified_not_delivery"}
                    continue
                result["candidates"].append({"slug":slug,"published":article["day"],"url":article["url"],"text":report})
            except Exception as exc:
                result["errors"].append({"slug":slug,"reason":str(exc)[:200]})
        if result["errors"]:
            result["source_status"]="partial"
    except Exception as exc:
        result["errors"].append({"source":"Antares official newsroom","reason":str(exc)[:200]})
    for error in result["errors"]:
        print("antares_source_error="+json.dumps(error,ensure_ascii=False))
    result["candidates"].sort(key=lambda x:(x["published"],x["slug"]))
    save(CANDIDATES,result)
    save(STATUS,{"source_status":result["source_status"],"historical":len(result["historical"]),
                 "candidates":len(result["candidates"]),"errors":result["errors"]})
    print("antares_source_status="+result["source_status"]+" historical="+str(len(result["historical"]))+
          " candidates="+str(len(result["candidates"]))+" errors="+str(len(result["errors"])))
    return 0


def legacy_check():
    # Keep the same v13 watcher, its other sources and its existing state.
    sys.path.insert(0,str(UPSTREAM/"scripts"))
    import janus_watch_v13 as j13
    base=j13.j2.base
    for src in base.SOURCES:
        if src.get("name")=="Antares Nuclear 업데이트":
            # Retain the previously operational legacy listing URL for base
            # health counts. Antares-only collection tries current and legacy URLs.
            pass
    prev=base.extract_items
    def extract(source, page):
        # The dedicated Antares branch owns official Antares URLs only.
        # All other vendor/agency/Janus topics retain their existing rules.
        if source.get("name")=="Antares Nuclear 업데이트":
            return []
        return [e for e in prev(source,page) if not slug_for(e.get("url",""))]
    base.extract_items=extract
    return base.run_check()


def git(*args):
    return subprocess.run(["git",*args],cwd=ROOT,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)


def persist(st, message):
    save(LEDGER,st)
    for args in (("config","user.name","nuclear-janus-watch[bot]"),
                 ("config","user.email","nuclear-janus-watch[bot]@users.noreply.github.com"),
                 ("add","--",LEDGER.name)):
        if git(*args).returncode:
            raise RuntimeError("Antares ledger git staging failed")
    if git("diff","--cached","--quiet","--",LEDGER.name).returncode:
        if git("commit","-m",message,"--",LEDGER.name).returncode:
            raise RuntimeError("Antares ledger commit failed")
    for attempt in range(3):
        if git("pull","--rebase","origin","main").returncode==0 and git("push","origin","HEAD:main").returncode==0:
            return
        git("rebase","--abort")
        time.sleep(2+attempt)
    raise RuntimeError("Antares ledger push failed; no send without durable intent")


class Rejected(RuntimeError):
    pass


def api(token, method, params=None):
    try:
        url=f"https://api.telegram.org/bot{token}/{method}"
        req=urllib.request.Request(url,data=urllib.parse.urlencode(params).encode() if params is not None else None)
        with urllib.request.urlopen(req,timeout=25) as response:
            obj=json.loads(response.read())
    except urllib.error.HTTPError as exc:
        try:
            obj=json.loads(exc.read())
        except Exception:
            raise RuntimeError("Telegram response unknown") from None
        if exc.code in (400,401,403,404,429) and isinstance(obj,dict) and obj.get("ok") is False:
            raise Rejected("Telegram explicitly rejected request") from None
        raise RuntimeError("Telegram response unknown") from None
    except Exception:
        raise RuntimeError("Telegram response unknown") from None
    if not isinstance(obj,dict) or obj.get("ok") is not True:
        if isinstance(obj,dict) and obj.get("ok") is False:
            raise Rejected("Telegram explicitly rejected request")
        raise RuntimeError("Telegram response unknown")
    return obj.get("result")


def receipt(result, chat_id):
    if not isinstance(result,dict) or str((result.get("chat") or {}).get("id")) != str(chat_id):
        raise RuntimeError("Telegram destination receipt mismatch")
    mid=result.get("message_id")
    if type(mid) is not int or mid <= 0:
        raise RuntimeError("Telegram message_id not verified")
    return mid


def deliver():
    st=state()
    batch=load(CANDIDATES,{"candidates":[],"historical":{},"source_status":"unknown"})
    before=json.dumps(st,sort_keys=True)
    for slug, record in batch.get("historical",{}).items():
        if slug not in st["events"] and slug not in st["pending"]:
            st["events"][slug]=record
    for row in batch.get("candidates",[]):
        slug=row["slug"]
        if slug not in st["events"] and slug not in st["pending"]:
            st["pending"][slug]={**row,"status":"ready","created_at":iso_now()}
    if batch.get("source_status")=="checked":
        st["last_source_success"]=iso_now()
    if json.dumps(st,sort_keys=True)!=before:
        persist(st,"Persist Antares historical observations and pending Janus events")
    sendable=[(k,v) for k,v in st["pending"].items() if v.get("status") in {"ready","rejected"}]
    for k,v in st["pending"].items():
        if v.get("status")=="inflight":
            print("antares_delivery_unconfirmed=true event="+k+" automatic_retry=false")
    if not sendable:
        print("antares_new_send_count=0")
        return
    token=os.environ["BOT_TOKEN"].strip()
    configured=os.environ["CHAT_ID"].strip()
    expected=os.environ["EXPECTED_BOT_USERNAME"].lstrip("@").casefold()
    me=api(token,"getMe")
    if not isinstance(me,dict) or str(me.get("username","")).casefold()!=expected:
        raise RuntimeError("Antares bot identity mismatch")
    chat=api(token,"getChat",{"chat_id":configured})
    if not isinstance(chat,dict) or type(chat.get("id")) is not int:
        raise RuntimeError("Antares destination not verified")
    cid=chat["id"]
    if configured.startswith("@"):
        if str(chat.get("username","")).casefold()!=configured[1:].casefold():
            raise RuntimeError("Antares destination username mismatch")
    elif str(cid)!=configured:
        raise RuntimeError("Antares destination id mismatch")
    for slug,row in sendable:
        row["status"]="inflight"
        row["attempted_at"]=iso_now()
        persist(st,"Record Antares Telegram send intent")
        try:
            mid=receipt(api(token,"sendMessage",{"chat_id":cid,"text":row["text"],"parse_mode":"HTML","disable_web_page_preview":"true"}),cid)
        except Rejected:
            row["status"]="rejected"
            persist(st,"Record Antares explicit Telegram rejection")
            continue
        except Exception:
            # Intent already saved remotely. Ambiguous response cannot replay.
            print("antares_delivery_unconfirmed=true event="+slug+" automatic_retry=false")
            continue
        st["events"][slug]={"published":row["published"],"url":row["url"],"status":"confirmed_delivery",
                            "message_id":mid,"receiver_verified":True,"sent_at":iso_now()}
        del st["pending"][slug]
        persist(st,"Finalize verified Antares Telegram receipt")
        print("antares_delivery_confirmed=true receiver_verified=true event="+slug)


def self_test():
    assert slug_for("https://antaresindustries.com/updates/bwxt-fuel-agreement?x=1")=="bwxt-fuel-agreement"
    assert slug_for("https://www.antaresindustries.com/newsroom/bwxt-fuel-agreement")== "bwxt-fuel-agreement"
    assert not slug_for("https://antaresindustries.com.fake.example/updates/bwxt-fuel-agreement")
    assert parse_date("Dec 2, 2026")==BASELINE and parse_date("unknown") is None
    assert all(parse_date(v)<=BASELINE for v in HISTORY.values()) and len(USER_REPORTED_BATCH)==6
    sample='<main><a href="/updates/bwxt-fuel-agreement">Oct 27, 2026 Antares BWXT agreement</a><a href="/newsroom/bwxt-fuel-agreement">Oct 27, 2026 Updated title</a></main>'
    rows=listing_items(sample)
    assert len(rows)==1 and rows["bwxt-fuel-agreement"]["day"]==dt.date(2026,10,27)
    assert category("Antares Raises $470M Series C","")[0]=="자금조달"
    assert category("Antares Signs TRISO Fuel Agreement","")[0]=="핵연료 공급망"
    assert receipt({"chat":{"id":123},"message_id":9},123)==9
    for bad in ({"chat":{"id":124},"message_id":9},{"chat":{"id":123},"message_id":True}):
        try:
            receipt(bad,123)
        except RuntimeError:
            pass
        else:
            raise AssertionError("invalid receipt accepted")
    article={"slug":"sample","title":"Antares signs binding fuel agreement","day":"2026-12-14",
             "url":canonical("sample"),"paras":["Antares has signed a binding agreement for TRISO fuel supply with a named supplier through 2035.",
                 "The contract includes prepayments and delivery of 2 MTU under future task orders in 2028."]}
    report=render(article,translate=lambda x:"한국어 시험 본문 "+x)
    assert "원문 수치: 2 MTU" in report and "공식 원문 보기" in report and "실적·시장 영향" in report
    print("janus_antares_date_identity_body_receipt_regression=passed")


if __name__=="__main__":
    ap=argparse.ArgumentParser()
    ap.add_argument("--mode",required=True,choices=["self-test","collect","legacy-check","deliver"])
    mode=ap.parse_args().mode
    if mode=="self-test": self_test()
    elif mode=="collect": sys.exit(collect())
    elif mode=="legacy-check": sys.exit(legacy_check())
    else: deliver()
