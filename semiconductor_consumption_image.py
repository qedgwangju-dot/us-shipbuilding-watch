"""Deterministic, mobile-readable Korean image reports for this monitor only.

No AI inference, external fonts downloaded at runtime, or synthetic numbers.
Each production alert is one image and one clickable source caption.
"""
from dataclasses import dataclass
from functools import lru_cache
import hashlib
import io
import json
import re
import subprocess
from urllib.parse import urlsplit

# Treat a percentage or count only as meaningful together with its sentence.
METRIC = re.compile(r"[+-]?\d[\d,]*(?:\.\d+)?\s*(?:%\s*(?:p|포인트)?|퍼센트포인트|조\s*원|조(?=\d|\s)|억\s*원|억(?=\d|\s)|만\s*(?:원|명|대|건)|천\s*(?:원|명|대|건)|건|명|대|배|곳|개사|개월|원)")
METRIC_TOPIC = re.compile(r"수출|수입차|설비투자|생산|소비|소매판매|매출|고용|임금|소득|공실|폐업|상가|주택|아파트|부가가치|저축|금융자산|성과급|등록|가격|영업이익|배당|법인세|투자|거래량|미분양|인도량|성장률|금리|도소매|음식점|숙박|서비스")
SEPARATOR = re.compile(r"={5,}|[-─━_]{8,}")
REFERENCE = re.compile(r"^(?:종합기사\s*출처|출처\s*[:：]|기관[·ㆍ/]언론|기사\s*제공처|관련\s*기사|추천\s*기사|기자\s*문의|저작권|무단\s*전재|원문\s*자료|확인\s*분야\s*주요\s*점검)")
COMPLETE = re.compile(r"[.!?。！？](?:[”’\"')」】]*)$")
SENTENCE_END = re.compile(r"(?<=[.!?。！？])\s+(?=[^\d\s])|(?<=[.!?。！？][”’\"')」】])\s+")
HEADING = re.compile(r"^(?:결론적으로|앞으로 확인해야 할 주요 경제지표|핵심 내용|핵심 수치|실제 검증 사례.{0,50})$")
 
def clean(value):
    return " ".join(str(value or "").replace("\u00a0", " ").split())

def is_debris(value):
    return not value or bool(SEPARATOR.search(value) or REFERENCE.search(value) or HEADING.fullmatch(value))

def meaningful_blocks(raw_blocks):
    """Join publisher hard-wrapped paragraphs before selecting facts.

    Decorative pseudo-tables and bibliographies are never treated as prose.
    A complete short sentence is kept; incomplete fragments are joined to the
    immediately following block, not printed on their own.
    """
    result = []
    buffer = ""
    for raw in raw_blocks:
        value = clean(raw)
        if is_debris(value):
            # Do not join prose across a table or reference list.
            buffer = ""
            continue
        if buffer:
            value = buffer + " " + value
        if not COMPLETE.search(value):
            # Avoid joining a heading or unrelated list indefinitely.
            if len(value) <= 650:
                buffer = value
                continue
            buffer = ""
            continue
        buffer = ""
        for sentence in SENTENCE_END.split(value):
            sentence = clean(sentence)
            if len(sentence) >= 15 and not is_debris(sentence) and sentence not in result:
                result.append(sentence)
    # Incomplete final fragments are not displayed as finished claims.
    return result

def fact_lines(sentences):
    """Retain contextual source claims, never a list of unlabelled numbers."""
    facts = []
    for raw in sentences:
        value = clean(raw)
        if is_debris(value):
            continue
        for sentence in SENTENCE_END.split(value):
            sentence = clean(sentence)
            if len(sentence) < 12 or is_debris(sentence):
                continue
            if not COMPLETE.search(sentence) and not re.search(r"(?:증가|감소|확대|축소|전망|추정|미확인|유지|상승|하락|개선|둔화|부진|호조|확인|가능성|집중|기준|기록|집계|제한|확산|발표|보도)$", sentence):
                continue
            if sentence not in facts:
                facts.append(sentence)
    return facts

def report_sections(item, sentences):
    facts = fact_lines(sentences)
    if not facts:
        raise ValueError("No complete source fact for image report")
    metrics, other = [], []
    for fact in facts:
        if METRIC.search(fact) and METRIC_TOPIC.search(fact):
            metrics.append(fact)
        else:
            other.append(fact)
    sections = []
    if metrics:
        sections.append(("핵심 수치 · 변화", metrics))
    if other:
        sections.append(("핵심 내용", other))
    joined = " ".join(facts)
    checks = []
    if re.search(r"소득|저축|금융자산|분배|성과급|실질임금", joined):
        checks.append("소득 증가가 저축·자산 매입에서 실제 소비와 투자로 이어지는지")
    if re.search(r"소비|내수|상권|공실|폐업|고용|도소매|음식점|서비스", joined):
        checks.append("지역 상권 매출·공실률·고용 및 생활소비의 변화")
    if re.search(r"주택|아파트|부동산|수입차|테슬라|백화점|명품", joined):
        checks.append("고가 소비·주택 거래가 생활소비로 확산되는지")
    if re.search(r"설비투자|데이터센터|공장|수출|제조업", joined):
        checks.append("수출·설비투자 호조가 가계 구매력과 지역경제로 파급되는지")
    sections.append(("다음 확인", checks or ["지역별 생활소비와 고가 소비의 차이가 달라지는지"]))
    return sections

@dataclass(frozen=True)
class PhotoReport:
    image: bytes
    caption: str

    def digest(self):
        # Bind exactly the uploaded image bytes and caption to the existing
        # durable send-intent barrier. No new state store or delivery channel.
        return hashlib.sha256(b"sendPhoto\0" + len(self.image).to_bytes(8, "big")
                              + self.image + self.caption.encode("utf-8")).hexdigest()

@lru_cache(maxsize=24)
def font(size, bold=False):
    from PIL import ImageFont
    style = "Bold" if bold else "Regular"
    found = subprocess.run(
        ["fc-match", "-f", "%{family}\n%{file}\n%{index}\n", "Noto Sans CJK KR:style=" + style],
        check=True, capture_output=True, text=True, timeout=10).stdout.splitlines()
    if len(found) != 3 or "Noto Sans CJK" not in found[0]:
        raise RuntimeError("Korean report font unavailable")
    return ImageFont.truetype(found[1], size, index=int(found[2] or "0"))

def wrap(draw, text, f, width):
    # Wrap Korean by measured glyph widths; prefer spaces, never cut content.
    lines, line = [], ""
    for word in text.split():
        candidate = (line + " " + word).strip()
        if draw.textlength(candidate, font=f) <= width:
            line = candidate
            continue
        if line:
            lines.append(line)
            line = ""
        for char in word:
            if line and draw.textlength(line + char, font=f) > width:
                lines.append(line)
                line = ""
            line += char
    if line:
        lines.append(line)
    return lines

def render(title, source, date, sections, recovery=False):
    from PIL import Image, ImageDraw
    W, margin = 1080, 48
    body_f, title_f, header_f, small_f = font(35), font(48, True), font(39, True), font(30)
    # Layout is measured before drawing. Dynamic height: never silently cut
    # a fact or shrink Korean text to unreadable sizes.
    probe = ImageDraw.Draw(Image.new("RGB", (W, 8)))
    title_lines = wrap(probe, title, title_f, W - 2*margin - 48)
    meta = clean(date + "  |  " + source)
    meta_lines = wrap(probe, meta, small_f, W - 2*margin - 48)
    header_h = 98 + len(title_lines)*68 + len(meta_lines)*44 + (60 if recovery else 0) + 34
    prepared = []
    total = header_h + 34
    for name, facts in sections:
        lines = [wrap(probe, s, body_f, W-2*margin-100) for s in facts]
        h = 84 + sum(50*len(ll)+26 for ll in lines) + 14
        prepared.append((name, lines, h))
        total += h + 25
    total += 80
    if total + W > 9900 or total > W*19:
        raise ValueError("Image report exceeds safe Telegram dimensions; retain for review")
    img = Image.new("RGB", (W, total), "#F1F5F9")
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((margin, 24, W-margin, header_h), radius=28, fill="#142B43")
    d.text((margin+25, 48), "반도체 수혜지역 소비 웹감시", font=header_f, fill="#D5E8F6")
    y = 110
    for line in title_lines:
        d.text((margin+25,y), line, font=title_f, fill="#FFFFFF")
        y += 68
    for line in meta_lines:
        d.text((margin+25,y+6), line, font=small_f, fill="#D5E8F6")
        y += 44
    if recovery:
        d.text((margin+25,y+9), "누락 복구 · 과거 발표 (신규 발표 아님)", font=small_f, fill="#F9D58B")
    y = header_h + 34
    for name, lines, h in prepared:
        d.rounded_rectangle((margin,y,W-margin,y+h), radius=24, fill="#FFFFFF", outline="#DCE4EC", width=2)
        d.rounded_rectangle((margin+22,y+20,margin+32,y+65),radius=5,fill="#287A78" if name.startswith("핵심 수치") else "#42658A")
        d.text((margin+47,y+17),name,font=header_f,fill="#17334C")
        row_y=y+88
        for ll in lines:
            d.ellipse((margin+28,row_y+17,margin+40,row_y+29),fill="#527389")
            for line in ll:
                # Emphasize values inline with their subject and period.
                xpos = margin+55
                end = 0
                for match in METRIC.finditer(line):
                    before = line[end:match.start()]
                    d.text((xpos,row_y),before,font=body_f,fill="#24364A")
                    xpos += d.textlength(before,font=body_f)
                    val=match.group()
                    d.text((xpos,row_y),val,font=body_f,fill="#126963")
                    xpos += d.textlength(val,font=body_f)
                    end=match.end()
                d.text((xpos,row_y),line[end:],font=body_f,fill="#24364A")
                row_y+=50
            row_y+=26
        y+=h+25
    d.text((margin,y+4),"기사·자료의 핵심 문장 | 상세 출처는 하단 원문 링크",font=small_f,fill="#50677B")
    out=io.BytesIO()
    img.save(out, format="PNG", optimize=True)
    result=out.getvalue()
    if len(result)>9_500_000:
        raise ValueError("Image report exceeds safe Telegram upload size")
    return result

def build_photo_report(item, url, sentences):
    import semiconductor_consumption_watch_v2 as base
    import semiconductor_consumption_watch_v4 as v4
    if urlsplit(url).scheme not in {"http","https"} or not urlsplit(url).hostname:
        raise ValueError("Missing source URL")
    title=base.to_korean(v4.display_title(item.get("title",""),item.get("source","")))
    source=clean(item.get("source") or urlsplit(url).hostname)
    date=item.get("pub_kst","")
    try:
        parsed=base.dt.datetime.fromisoformat(date).astimezone(base.KST)
        date=parsed.strftime("%Y-%m-%d (발표일, 시각 미확인)" if item.get("pub_precision")=="date" else "%Y-%m-%d %H:%M KST")
    except (ValueError,TypeError):
        date="발표시각 미확인"
    sections=report_sections(item,[base.to_korean(s) for s in sentences])
    caption="원문: "+url
    if len(caption.encode("utf-16-le"))//2>1024:
        raise ValueError("Source URL exceeds photo caption limit")
    return PhotoReport(render(title,source,date,sections,bool(item.get("recovery_id"))),caption)

def send_photo(token, chat_id, report):
    import semiconductor_consumption_watch_v2 as base
    if not isinstance(report,PhotoReport):
        raise TypeError("Production image delivery requires PhotoReport")
    try:
        data=base.tg_api(token,"sendPhoto",{"chat_id":chat_id,"caption":report.caption},
                        files={"photo":("semiconductor-consumption.png",report.image,"image/png")})
        result=data.get("result") or {}
        message_id=result.get("message_id")
        dest=(result.get("chat") or {}).get("id")
        photos=result.get("photo")
        if (type(message_id) is not int or message_id<=0 or str(dest)!=str(chat_id)
                or not isinstance(photos,list) or not photos
                or not any(isinstance(p,dict) and p.get("file_id") for p in photos)):
            raise base.TelegramDeliveryUnknown("Photo delivery acknowledgement incomplete")
        return {"message_id":message_id,"bot_username":base.EXPECTED_BOT,
                "confirmed_at_kst":base.now_kst().isoformat(timespec="seconds"),
                "delivery_format":"image","payload_sha256":report.digest()}
    except base.TelegramRejected:
        raise
    except Exception as exc:
        raise base.TelegramDeliveryUnknown("Photo send outcome unverified: "+type(exc).__name__) from None
