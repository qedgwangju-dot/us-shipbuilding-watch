"""Existing Golden Dome news watch: scope-specific factual dedupe and delivery journal."""
from __future__ import annotations

import copy
import hashlib
import html
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse, urlsplit, urlunsplit, parse_qsl, urlencode

import requests
from bs4 import BeautifulSoup
from googlenewsdecoder import gnewsdecoder

import space_control_golden_dome_watch as base
import space_control_golden_dome_watch_v3 as v3
import space_control_golden_dome_watch_v4 as v4

STATE = Path("space_control_golden_dome_state.json")
KST = base.KST
# The two received alerts refer to one historical procurement news story.
# This alias is not a Telegram receipt, and does not assert a government decision.
CASE_KEY = "reported:golden-dome:2026-11-30:competition-exclusion"
CASE_PREFIXES = (
    "CBMi7gFBVV95cUxQdURtNjZ0VS1DOUZJ",
    "CBMitgFBVV95cUxPTnJJQnpDXzUtVnpT",
)
CASE_URL = ("https://businessupturn.com/usa/money/us-markets/"
            "spacex-eliminated-from-key-golden-dome-software-race-as-pentagon-narrows-185-billion-missile-defense-program/")
TARGET_FILES = ("space_control_golden_dome_watch_v5.py", ".github/workflows/space-control-golden-dome.yml")
MAX_SEND = 8
AGE = v4.MAX_RSS_AGE_DAYS
MOCK_MODE = False


def now():
    return datetime.now(KST)


def load_state():
    try:
        st = json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise RuntimeError("Existing Golden Dome state unreadable: stop without reinitializing or replaying") from None
    if not isinstance(st, dict) or st.get("initialized") is not True or not isinstance(st.get("sources"), dict) or not isinstance(st.get("semantic_keys"), list):
        raise RuntimeError("Existing Golden Dome baseline not verified: no automatic bootstrap")
    for key, cls in (("delivery_queue", list), ("delivery_receipts", dict), ("delivery_uncertain", dict), ("historical_aliases", dict)):
        if key in st and not isinstance(st[key], cls):
            raise RuntimeError("Invalid existing Golden Dome delivery state: "+key)
    return st


def save_local(st):
    temp = STATE.with_suffix(".json.tmp")
    try:
        temp.write_text(json.dumps(st, ensure_ascii=False, indent=2, sort_keys=True)+"\n",encoding="utf-8")
        os.replace(temp,STATE)
    finally:
        temp.unlink(missing_ok=True)


def git(*args, check=True):
    result=subprocess.run(["git", *args],capture_output=True,text=True,timeout=90)
    if check and result.returncode:
        raise RuntimeError("Golden Dome state Git operation failed: "+args[0])
    return result


def remote_state():
    git("fetch","--no-tags","origin","+refs/heads/main:refs/remotes/origin/main")
    return json.loads(git("show","origin/main:"+str(STATE)).stdout)


def checkpoint(before, after):
    """Only the existing state file; remote equality guard, no forced push."""
    if before == after:
        return after
    current=remote_state()
    if current!=before:
        raise RuntimeError("Golden Dome state changed concurrently; stop without overwrite")
    for path in TARGET_FILES:
        if git("rev-parse","HEAD:"+path).stdout.strip()!=git("rev-parse","origin/main:"+path).stdout.strip():
            raise RuntimeError("Golden Dome code changed concurrently; stop before send")
    git("config","user.name","github-actions[bot]")
    git("config","user.email","41898282+github-actions[bot]@users.noreply.github.com")
    save_local(after)
    git("add","--",str(STATE))
    git("commit","--only","-m","Checkpoint Golden Dome monitor state [skip ci]","--",str(STATE))
    for _ in range(3):
        actual=remote_state()
        if actual==after:
            return after
        if actual!=before:
            raise RuntimeError("Golden Dome checkpoint conflict; no overwrite or automatic send")
        for path in TARGET_FILES:
            if git("rev-parse","HEAD:"+path).stdout.strip()!=git("rev-parse","origin/main:"+path).stdout.strip():
                raise RuntimeError("Golden Dome code changed during checkpoint")
        if git("rebase","origin/main",check=False).returncode:
            git("rebase","--abort",check=False)
            raise RuntimeError("Golden Dome checkpoint rebase conflict")
        if not git("push","origin","HEAD:main",check=False).returncode:
            if remote_state()==after:
                return after
            raise RuntimeError("Golden Dome checkpoint could not be independently confirmed")
    if remote_state()==after:
        return after
    raise RuntimeError("Golden Dome checkpoint not confirmed; do not send or replay")


def publication(item):
    value=str(item.get("published_date") or "")
    for fmt in ("%Y-%m-%d %H:%M KST","%Y-%m-%d"):
        try:
            return datetime.strptime(value,fmt).replace(tzinfo=KST)
        except ValueError:
            pass
    return None


def headline(item):
    title=base.clean(item.get("title",""))
    publisher=base.clean(item.get("source",""))
    if publisher and title.lower().endswith(" - "+publisher.lower()):
        title=title[:-(len(publisher)+3)].strip()
    return title


def case_alias(item):
    url=str(item.get("url",""))
    if any(p in url for p in CASE_PREFIXES):
        return item.get("stage")!="공식"
    if item.get("stage")=="공식":
        return False
    h=headline(item).lower()
    date=publication(item)
    if not date or not datetime(2026,11,30,tzinfo=KST).date()<=date.date()<=datetime(2026,12,5,tzinfo=KST).date():
        return False
    return ("golden dome" in h and "spacex" in h and
            any(x in h for x in ("eliminated","cut from","cut out","removed","underperforming","trims spacex")) and
            not any(x in h for x in ("reinstated","appeal granted","new contract awarded","rejoins")))


def preserve_historical_aliases(st):
    aliases=st.setdefault("historical_aliases",{})
    urls=[u for values in st.get("sources",{}).values() for u in values]
    if all(any(p in u for u in urls) for p in CASE_PREFIXES):
        aliases.setdefault(CASE_KEY,{"status":"historical_seen_without_api_receipt",
            "evidence":"2026-12-02 KST received alerts and existing source history; no new send",
            "original_report_date":"2026-11-30"})
    return aliases


def direct_https(url):
    try:
        u=urlparse(url)
        return bool(u.scheme=="https" and u.hostname and "." in u.hostname and
                    not u.username and not u.password and u.port in (None,443) and
                    u.hostname.lower() not in ("news.google.com","google.com","www.google.com") and
                    not re.fullmatch(r"\d+(?:\.\d+)+",u.hostname))
    except ValueError:
        return False


def normalized_title(s):
    return " ".join(re.findall(r"[a-z0-9가-힣]+",s.lower()))


def event_key(item):
    if case_alias(item):
        return CASE_KEY
    # Publication source and mutable background budget are not event identifiers.
    # Official release and reporting about it have separate evidence stages.
    stage="official" if item.get("stage")=="공식" else "reported"
    title=headline(item)
    # Remove only a background program-cost modifier, not a new award amount
    # or actual amount revision. Known reports also use the explicit alias.
    if not re.search(r"\b(?:raised|increased|reduced|revised|cut budget|budget change)\b",title,re.I):
        title=re.sub(r"\$\s*\d[\d,.]*\s*(?:billion|million|bn|mn)\s+(?=golden dome\b|missile defense program\b|missile shield\b)","",title,flags=re.I)
    title=normalized_title(title)
    return stage+":"+hashlib.sha256(title.encode()).hexdigest()[:24]


def verify_article(item):
    row=dict(item)
    link=str(row["url"])
    if "news.google.com" in urlparse(link).netloc.lower():
        if CASE_PREFIXES[0] in link:
            link=CASE_URL
        else:
            decoded=gnewsdecoder(link,interval=0)
            link=str(decoded.get("decoded_url") or "") if decoded.get("status") else ""
    if not direct_https(link):
        raise ValueError("Publisher direct link unverified")
    response=requests.get(link,headers=base.HEADERS,timeout=base.TIMEOUT)
    response.raise_for_status()
    direct=response.url
    if not direct_https(direct):
        raise ValueError("Publisher redirect not verified")
    if row.get("stage")=="공식" and not (urlparse(direct).hostname or "").endswith(".mil"):
        raise ValueError("Official article host unverified")
    soup=BeautifulSoup(response.text,"html.parser")
    # Preserve the exact publication metadata before removing navigation.
    published_node=soup.find("meta",attrs={"property":"article:published_time"})
    published_time=(published_node.get("content","") if published_node else "")
    if not published_time:
        published_meta=re.search(r'"datePublished"\s*:\s*"([^"]+)"',response.text)
        if published_meta:
            published_time=published_meta.group(1)
    if not published_time:
        node=soup.find("time",attrs={"itemprop":"datePublished"})
        published_time=node.get("datetime","") if node else ""
    title_node=soup.find("meta",attrs={"property":"og:title"})
    h1=soup.find("h1")
    original=base.clean((title_node.get("content","") if title_node else "") or (h1.get_text(" ",strip=True) if h1 else ""))
    for tag in soup.find_all(["script","style","header","footer","nav","aside"]):
        tag.decompose()
    article=soup.find("article") or soup.find("main")
    body=base.clean(str(article)) if article else ""
    if len(body)<180 or not original:
        raise ValueError("Publisher article body or headline unverified")
    # Reject unrelated redirects and landing pages rather than using their text.
    first=set(normalized_title(headline(row)).split())
    second=set(normalized_title(original).split())
    if len(first & second)<3 or len(first & second)/max(1,min(len(first),len(second)))<0.45:
        raise ValueError("Publisher headline does not match discovery item")
    row["direct_url"]=direct
    row["verified_title"]=original
    row["article_text"]=body[:15000]
    host=(urlparse(direct).hostname or "").lower()
    if host.endswith(".mil") or host in ("defense.gov","www.defense.gov","war.gov","www.war.gov"):
        row["stage"]="공식"
    row["rss_published_date"]=row.get("published_date","")
    row["publication_basis"]="RSS 공개시각 · 원문 게시일 미확인"
    if published_time:
        try:
            dt=datetime.fromisoformat(str(published_time).replace("Z","+00:00"))
            if dt.tzinfo is not None:
                row["published_date"]=dt.astimezone(KST).strftime("%Y-%m-%d %H:%M KST")
                row["publication_basis"]="원문 게시일(한국시간)"
            else:
                row["published_date"]=dt.date().isoformat()
                row["publication_basis"]="원문 게시일(현지 날짜·시각 미확인)"
        except ValueError:
            pass
    if row.get("stage")=="공식" and row["publication_basis"].startswith("RSS"):
        raise ValueError("Official publication date unverified")
    if publication(row) is None:
        raise ValueError("Publication date unverified")
    return row


def material(row):
    # Keep the previously configured subject/source scope. For news, require
    # an actual headline change rather than a background budget or keyword.
    h=normalized_title(headline(row))
    body=row.get("article_text","").lower()
    combined=h+" "+body
    if v3._contains_baseline_event(combined) and not v3._has_material_delta(combined):
        return False
    if case_alias(row):
        return True
    if row.get("stage")!="공식":
        if any(x in combined for x in v4.REACTION_ONLY_TERMS) and not any(x in h for x in ("contract","award","selected","launch","deployment")):
            return False
        # Generic cost references and recap headlines are not new transactions.
        terms=("award","contract","task order","selected","selection","cut","eliminat","removed",
               "cancel","terminated","delayed","postpon","approved","appropriation","funding",
               "budget request","launch","deployed","deployment","operational","test","prototype","milestone")
        return any(t in h for t in terms) and any(x in combined for x in v4.MATERIAL_EVENT_TERMS)
    return base.relevant(h+" "+body)


def amount_context(row):
    """Retain the previous monetary reporting feature; do not call a program
    total or a potential ceiling a new confirmed order."""
    text= str(row.get("verified_title") or headline(row)) + ". " + str(row.get("article_text") or "")
    parts=re.split(r"(?<=[.!?])\s+(?=[A-Z0-9])",text)
    found={}
    for sentence in parts:
        low=sentence.lower()
        values=base.money_mentions(sentence)
        if not values:
            continue
        if ("expected to cost" in low or "estimated cost" in low or "program cost" in low or
            "projected cost" in low or "total cost" in low or
            re.search(r"\$\s*\d[\d,.]*\s*(?:billion|million|bn|mn)\s+(?:golden dome|missile defense program|missile shield)",low)):
            label="전체 사업 예상 비용"
        elif any(x in low for x in ("up to","potential combined","ceiling","maximum potential")):
            label="잠재 상한·확정 집행액 아님"
        elif any(x in low for x in ("contract","award","agreement","funding","budget","appropriation")):
            label="원문 계약·예산 언급액(신규 확정 수주액 여부 별도)"
        else:
            label="원문 금액(성격 미확인)"
        for raw,value in values:
            # A context-specific amount is stronger than an unspecified one.
            if value not in found or found[value][0].startswith("원문 금액"):
                found[value]=(label,raw)
    return [(label,raw,value) for value,(label,raw) in list(found.items())[:4]]


def format_amounts(row):
    items=amount_context(row)
    if not items:
        return []
    rate=None;fx_date=""
    try:
        r,d=base.usd_krw()
        if r>0 and 0<=(now().date()-datetime.strptime(d,"%Y-%m-%d").date()).days<=7:
            rate=r;fx_date=d
    except Exception:
        pass
    lines=[]
    for label,raw,value in items:
        money=raw+(" ("+base.krw_text(value,rate)+")" if rate is not None else " (원화 환산 미확인)")
        lines.append(label+": "+money)
    if rate is not None:
        lines.append(f"환산 기준: 1달러={rate:,.2f}원 · ECB {fx_date}")
    return lines


def build_verified_message(row):
    # The source headline is the change; do not replace it with a generic
    # category label or imply a full-program contract cancellation.
    title=str(row.get("verified_title") or headline(row))
    try:
        translated=base.monitor.translate_piece(title)
        title=base.monitor.compact_korean(translated or title,190)
    except Exception:
        pass
    source=html.escape(str(row.get("source") or "공식자료"))
    link=html.escape(row["direct_url"],quote=True)
    evidence="정부 공식 원문" if row.get("stage")=="공식" else "언론 보도 · 정부 공식 확인 별도"
    lines=["<b>미국 우주통제·골든돔 중요 변화</b>","",
           "<b>"+html.escape(title)+"</b>",
           "• 단계: "+evidence,
           "• "+html.escape(row.get("publication_basis","공개일"))+": "+html.escape(str(row.get("published_date") or "미확인")),
           "• 확인시각: "+now().strftime("%Y-%m-%d %H:%M KST")]
    if case_alias(row):
        lines.extend(["• 범위: 일부 개발 경쟁 제외 보도이며 전체 사업 탈락이나 기존 계약 해지로 확정하지 않음",
                      "• 금액: 전체 사업 예상 비용과 이번 신규 계약액은 별개"])
    else:
        lines.append("• 계약·예산: 보도에 언급된 총사업비·계약 상한·확정 발주를 구분하며 미공개 금액을 추정하지 않음")
    # Preserve financial amounts and involved-company fields; their roles
    # remain those of the article, not automatically confirmed contract parties.
    names=base.companies(str(row.get("verified_title") or headline(row))+" "+str(row.get("article_text") or ""))
    if names:
        lines.append("• 기사 언급 기업: "+html.escape("·".join(names)))
    for value in format_amounts(row):
        lines.append("• "+html.escape(value))
    lines.append('• <a href="'+link+'">원문 · '+source+'</a>')
    message="\n".join(lines)
    if len(message.encode("utf-16-le"))//2>4096:
        raise ValueError("Telegram message exceeds limit; no truncation")
    return message


def gather(st, reader=verify_article):
    """Collect existing lanes, without consuming failed or unacknowledged items."""
    result=copy.deepcopy(st)
    sources=result["sources"]
    aliases=preserve_historical_aliases(result)
    queue=result.setdefault("delivery_queue",[])
    receipts=result.setdefault("delivery_receipts",{})
    uncertain=result.setdefault("delivery_uncertain",{})
    retry=result.get("source_deferred",{})
    if not isinstance(retry,dict):
        raise RuntimeError("Source retry state invalid")
    deferred={}
    health={}
    all_items={}
    for key,entry in retry.items():
        if isinstance(entry,dict) and isinstance(entry.get("item"),dict):
            all_items[key]=entry["item"]
    groups=[(base.OFFICIAL_SOURCES,"공식"),(base.REPORT_SOURCES,"전문매체 보도")]
    providers=[]
    for group,stage in groups:
        for src in group:
            providers.append((src["name"],src,stage))
    for src in base.NEWS_RSS:
        providers.append((src["name"]+"::"+hashlib.sha1(src["url"].encode()).hexdigest()[:8],src,"RSS"))
    seen_urls={u for values in sources.values() for u in values}
    for name,src,kind in providers:
        try:
            # Raw existing fetchers: validate only new article originals, not
            # every stale RSS result or the Google relay page.
            current=v3._RAW_RSS(src) if kind=="RSS" else v3._RAW_HTML(src,kind)
            health[name]={"status":"retrieved" if current else "zero_extraction_unverified","candidates":len(current)}
            previous=set(sources.get(name,[]))
            if name not in sources:
                sources[name]=sorted(current.keys())
                continue
            for url,item in current.items():
                if url in seen_urls or url in previous:
                    continue
                all_items.setdefault(url,dict(item,_source_group=name))
        except Exception as exc:
            health[name]={"status":"fetch_failed","error_type":type(exc).__name__}
    existing_keys=set(st.get("semantic_keys",[]))|set(receipts)|set(uncertain)|set(aliases)
    existing_keys.update(x["key"] for x in queue)
    urls_confirmed={x.get("direct_url") for x in receipts.values() if isinstance(x,dict)}
    urls_confirmed.update(x.get("direct_url") for x in queue)
    urls_confirmed.update(x.get("direct_url") for x in uncertain.values() if isinstance(x,dict))
    for url,item in all_items.items():
        group=item.get("_source_group")
        if not group or group not in sources:
            deferred[url]={"item":item,"reason":"source_group_missing"}
            continue
        def consume():
            sources[group]=sorted(set(sources[group])|{url})
        if case_alias(item) and CASE_KEY in aliases:
            consume()
            continue
        stamp=publication(item)
        if item.get("stage")=="보도":
            if stamp is None:
                deferred[url]={"item":item,"reason":"publication_unverified"}
                continue
            if stamp>now()+timedelta(hours=2):
                deferred[url]={"item":item,"reason":"future_publication_unverified"}
                continue
            if now()-stamp>timedelta(days=AGE):
                consume()
                continue
        try:
            row=reader(item)
            day=publication(row)
            if not day:
                raise ValueError("Publication missing")
            if day>now()+timedelta(hours=2):
                raise ValueError("Publication date in future")
            if now()-day>timedelta(days=AGE):
                # Older official/listing discoveries are preserved for review,
                # rather than automatically replayed as newly published.
                if item.get("stage")=="공식":
                    deferred[url]={"item":item,"reason":"older_official_discovery_review"}
                else:
                    consume()
                continue
            if not material(row):
                consume()
                continue
            key=event_key(row)
            if key in existing_keys or row["direct_url"] in urls_confirmed:
                consume()
                continue
            entry={"key":key,"source_url":url,"direct_url":row["direct_url"],
                   "title":headline(row),"stage":row.get("stage","보도"),
                   "message":build_verified_message(row),"published_date":row["published_date"]}
            queue.append(entry)
            existing_keys.add(key)
            urls_confirmed.add(row["direct_url"])
            consume()
        except Exception as exc:
            deferred[url]={"item":item,"reason":"article_unverified:"+type(exc).__name__}
    result["source_deferred"]=deferred
    result["source_health"]=health
    result["last_checked_kst"]=now().isoformat(timespec="seconds")
    print("space_source_health="+json.dumps(health,ensure_ascii=False,sort_keys=True))
    print("space_candidates queued="+str(len(queue))+" deferred="+str(len(deferred))+
          " legacy_case_suppressed="+str(CASE_KEY in aliases).lower())
    return result


def chat_matches(actual,target):
    target=str(target).strip()
    if not isinstance(actual,dict):
        return False
    if target.lstrip("-").isdigit():
        return str(actual.get("id"))==target
    return target.startswith("@") and str(actual.get("username") or "").lower()==target[1:].lower()


def route():
    token=os.environ.get("TELEGRAM_BOT_TOKEN","").strip()
    target=os.environ.get("TELEGRAM_CHAT_ID","").strip()
    if not token or not target:
        raise RuntimeError("Existing Telegram route secrets unavailable")
    endpoint="https://api.telegram.org/bot"+token+"/"
    try:
        resp=requests.get(endpoint+"getMe",timeout=20)
        resp.raise_for_status()
        me=resp.json()
        username=str((me.get("result") or {}).get("username") or "")
        if me.get("ok") is not True or not username:
            raise RuntimeError("Bot identity unverified")
        resp=requests.post(endpoint+"getChat",json={"chat_id":target},timeout=20)
        resp.raise_for_status()
        info=resp.json()
        if info.get("ok") is not True or not chat_matches(info.get("result") or {},target):
            raise RuntimeError("Telegram configured recipient mismatch")
    except requests.RequestException:
        raise RuntimeError("Telegram route read-only probe failed") from None
    print("space_telegram_route_verified bot=@"+username+" chat_id_match=true")
    return endpoint,target,username


def receipt(payload,target):
    item=payload.get("result") or {}
    mid=item.get("message_id")
    if payload.get("ok") is not True or type(mid) is not int or mid<=0 or not chat_matches(item.get("chat") or {},target):
        raise RuntimeError("Telegram acknowledgement incomplete or recipient mismatch")
    return mid


def deliver(st, endpoint, target, username):
    # A durable intent left by a crash may already have reached Telegram.
    # Never retransmit it automatically; retain it separately from confirmed.
    if st.get("delivery_inflight"):
        nxt=copy.deepcopy(st)
        entry=nxt.pop("delivery_inflight")
        nxt.setdefault("delivery_uncertain",{})[entry["key"]]=entry
        nxt["delivery_queue"]=[x for x in nxt.get("delivery_queue",[]) if x["key"]!=entry["key"]]
        st=checkpoint(st,nxt)
        print("space_delivery_held prior_inflight=true")
    for entry in list(st.get("delivery_queue",[]))[:MAX_SEND]:
        if entry["key"] in st.get("delivery_receipts",{}) or entry["key"] in st.get("delivery_uncertain",{}):
            nxt=copy.deepcopy(st)
            nxt["delivery_queue"]=[x for x in nxt["delivery_queue"] if x["key"]!=entry["key"]]
            st=checkpoint(st,nxt)
            continue
        nxt=copy.deepcopy(st)
        nxt["delivery_inflight"]={**entry,"status":"outcome_unconfirmed",
                "run_id":os.getenv("GITHUB_RUN_ID",""),"prepared_kst":now().isoformat(timespec="seconds")}
        st=checkpoint(st,nxt)
        try:
            res=requests.post(endpoint+"sendMessage",json={"chat_id":target,"text":entry["message"],
                "parse_mode":"HTML","link_preview_options":{"is_disabled":True}},timeout=base.TIMEOUT)
            res.raise_for_status()
            mid=receipt(res.json(),target)
        except Exception:
            # Keep remote inflight record intact. No blind retry, no seen key.
            raise RuntimeError("Golden Dome send unconfirmed; durable intent held, no automatic replay") from None
        nxt=copy.deepcopy(st)
        nxt.setdefault("delivery_receipts",{})[entry["key"]]={
            "status":"confirmed","message_id":mid,"chat_id_match":True,"bot_username":username,
            "direct_url":entry["direct_url"],"title":entry["title"],
            "confirmed_at_kst":now().isoformat(timespec="seconds"),"run_id":os.getenv("GITHUB_RUN_ID","")}
        nxt["semantic_keys"]=sorted(set(nxt["semantic_keys"])|{entry["key"]})
        nxt["delivery_queue"]=[x for x in nxt["delivery_queue"] if x["key"]!=entry["key"]]
        del nxt["delivery_inflight"]
        st=checkpoint(st,nxt)
        if MOCK_MODE:
            print("space_mock_receipt message_id="+str(mid)+" simulated_checkpoint=true")
        else:
            print("space_telegram_confirmed message_id="+str(mid)+" chat_id_match=true state_committed=true")
    return st


def main(probe=False):
    st=load_state()
    endpoint,target,username=route()
    if st.get("verified_bot_username") and st["verified_bot_username"]!=username:
        raise RuntimeError("Previously verified bot differs; no automatic route change")
    nxt=gather(st)
    nxt["verified_bot_username"]=username
    if probe:
        print("space_probe no_telegram=true no_state_write=true queue="+str(len(nxt.get("delivery_queue",[]))))
        return
    st=checkpoint(st,nxt)
    st=deliver(st,endpoint,target,username)
    if any(x["status"]!="retrieved" for x in st.get("source_health",{}).values()) or st.get("source_deferred") or st.get("delivery_uncertain"):
        print("space_status=partial_coverage_or_delivery_hold; not confirmed absence of news")
    else:
        print("space_status=checked")
    print("space_delivery_queue_remaining="+str(len(st.get("delivery_queue",[]))))


def selftest():
    global MOCK_MODE
    MOCK_MODE=True
    a={"url":"https://news.google.com/rss/articles/"+CASE_PREFIXES[0],"title":"SpaceX eliminated from key Golden Dome software race as Pentagon narrows $185 billion missile defense program","source":"Business Upturn","stage":"보도","published_date":"2026-12-01 21:44 KST"}
    b={"url":"https://news.google.com/rss/articles/"+CASE_PREFIXES[1],"title":"Even SpaceX Rated Underperforming? New Developments Emerge for U.S. Golden Dome Space-Based Interceptor Network","source":"Moomoo","stage":"보도","published_date":"2026-12-01 20:00 KST"}
    assert event_key(a)==event_key(b)==CASE_KEY
    mirror={**a,"url":"https://publisher.example/story","title":"SpaceX cut from Golden Dome software contracts","summary":""}
    assert event_key(mirror)==CASE_KEY
    assert event_key({**mirror,"stage":"공식"})!=CASE_KEY
    assert event_key({**mirror,"published_date":"2027-01-05"})!=CASE_KEY
    assert event_key({**mirror,"title":"SpaceX reinstated in Golden Dome competition"})!=CASE_KEY
    assert event_key({**mirror,"title":"Company awarded Golden Dome contract A"})!=event_key({**mirror,"title":"Company awarded Golden Dome contract B"})
    st={"sources":{"old":[a["url"],b["url"]]},"semantic_keys":["prior"]}
    assert preserve_historical_aliases(st)[CASE_KEY]["status"]=="historical_seen_without_api_receipt"
    assert st["semantic_keys"]==["prior"] and "delivery_receipts" not in st
    assert event_key({"title":"Company dropped from $185 billion Golden Dome program","stage":"보도"})==event_key({"title":"Company dropped from Golden Dome program","stage":"보도"})
    vals=amount_context({"title":"SpaceX excluded from $185 billion Golden Dome program","article_text":"The agreements were worth up to $3.2 billion."})
    assert any(label=="전체 사업 예상 비용" and amount==185e9 for label,raw,amount in vals), vals
    assert any(label=="잠재 상한·확정 집행액 아님" and amount==3.2e9 for label,raw,amount in vals), vals
    assert not direct_https("https://news.google.com/rss/articles/x")
    assert not direct_https("javascript:alert(1)")
    assert chat_matches({"id":-100123},"-100123")
    assert receipt({"ok":True,"result":{"message_id":123,"chat":{"id":-100123}}},"-100123")==123
    for ack in ({"ok":False},{"ok":True,"result":{"message_id":True,"chat":{"id":-100123}}},
                {"ok":True,"result":{"message_id":123,"chat":{"id":-100124}}}):
        try:
            receipt(ack,"-100123")
        except RuntimeError:
            pass
        else:
            raise AssertionError("Invalid Telegram receipt accepted")
    from unittest.mock import patch
    from tempfile import TemporaryDirectory
    with TemporaryDirectory() as tmp:
        with patch(__name__+".STATE",Path(tmp)/"missing.json"):
            try:
                load_state()
            except RuntimeError:
                pass
            else:
                raise AssertionError("Missing state must never bootstrap")
    # Simulated send failure and success; no HTTP calls or actual git writes.
    from unittest.mock import Mock
    entry={"key":"reported:test","message":"example","direct_url":"https://example.com/a","title":"Example"}
    initial={"semantic_keys":["prior"],"delivery_queue":[entry],"delivery_receipts":{},"delivery_uncertain":{}}
    saved=[]
    def memory_checkpoint(before,after):
        saved.append(copy.deepcopy(after))
        return copy.deepcopy(after)
    with patch(__name__+".checkpoint",side_effect=memory_checkpoint),patch.object(requests,"post",side_effect=requests.Timeout):
        try:
            deliver(initial,"https://example.com/","-100123","testbot")
        except RuntimeError:
            pass
        else:
            raise AssertionError("Uncertain send did not stop")
    assert saved[-1]["delivery_inflight"]["key"]==entry["key"]
    assert saved[-1]["semantic_keys"]==["prior"]
    held=saved[-1]
    with patch(__name__+".checkpoint",side_effect=memory_checkpoint),patch.object(requests,"post") as post:
        after=deliver(held,"https://example.com/","-100123","testbot")
        assert not post.called and entry["key"] in after["delivery_uncertain"]
    response=Mock()
    response.json.return_value={"ok":True,"result":{"message_id":123,"chat":{"id":-100123}}}
    with patch(__name__+".checkpoint",side_effect=memory_checkpoint),patch.object(requests,"post",return_value=response):
        done=deliver(initial,"https://example.com/","-100123","testbot")
    assert entry["key"] in done["semantic_keys"] and not done["delivery_queue"] and not done.get("delivery_inflight")
    assert done["delivery_receipts"][entry["key"]]["message_id"]==123
    MOCK_MODE=False
    print("space_scoped_regressions=passed mock_only_no_telegram=true")


if __name__=="__main__":
    if "--selftest" in sys.argv:
        selftest()
    elif "--probe" in sys.argv:
        main(probe=True)
    else:
        main()
