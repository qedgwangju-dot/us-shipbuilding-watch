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
    # Retain source sequence for an adjacent sentence that continues a metric.
    sections.append(("_source_order", facts))
    return sections

@dataclass(frozen=True)
class PhotoReport:
    image: bytes
    caption: str
    extra_images: tuple = ()

    @property
    def images(self):
        return (self.image, *self.extra_images)

    def digest(self):
        # Bind exactly the uploaded image bytes and caption to the existing
        # durable send-intent barrier. No new state store or delivery channel.
        if not self.extra_images:
            return hashlib.sha256(b"sendPhoto\0" + len(self.image).to_bytes(8, "big")
                                  + self.image + self.caption.encode("utf-8")).hexdigest()
        payload = b"sendMediaGroup\0" + len(self.images).to_bytes(2, "big")
        for page in self.images:
            payload += len(page).to_bytes(8, "big") + page
        return hashlib.sha256(payload + self.caption.encode("utf-8")).hexdigest()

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

# Dashboard data is derived only from contextual statements. Do not infer
# trend, units, periods, or percentages from unrelated figures.
VALUE = re.compile(r"(?<![\d.])([+-]?\d[\d,]*(?:\.\d+)?)\s*(%p|%\s*포인트(?:\(p\))?|퍼센트포인트|%|조\s*원|억\s*달러|만\s*달러|억\s*원|만\s*원|만\s*대|만\s*명|만\s*건|천\s*명|천\s*대|천\s*건|건|명|대|배|곳|개사|개월|원)(?![\d])")
TOPIC = re.compile(r"저축[·ㆍ\s]*투자\s*차액|경상수지\s*흑자|기업\s*순대출\s*비율|실질임금|소매판매|소비파급률|인도량|신규등록|등록대수|설비투자|주택\s*매입|상가\s*공실률|공실률|영업이익|초과\s*부가가치|금융자산|기업저축|수출|수입|생산|소비|매출|고용률|고용|임금|소득|폐업|주택|아파트|저축|성과급|등록|가격|배당|법인세|투자|거래량|미분양|성장률|금리|도소매|음식점|숙박|서비스")
PERIOD = re.compile(r"(?:20\d{2}년\s*)?(?:\d{1,2}\s*[~∼～–-]\s*\d{1,2}월|\d{1,2}월|\d분기)|20\d{2}년|전년\s*동[월기]\s*대비|전월\s*대비|전분기\s*대비|전년\s*대비|올해|지난해")
ARROW_WORDS = re.compile(r"증가|감소|상승|하락|확대|축소|개선|둔화|증가세|감소세|높아|낮아|늘어|줄어|늘었|줄었")
N = r"([+-]?\d[\d,]*(?:\.\d+)?)"
 
def num(raw):
    return float(raw.replace(",", ""))
 
def formatted(raw, unit):
    # Preserve source precision, explicit sign and unit; no float rounding.
    from decimal import Decimal
    value=Decimal(raw.replace(",", ""))
    return ("+" if raw.startswith("+") else "")+format(value,",f")+unit
 
def compact(value):
    value = clean(value)
    value = re.sub(r"^[◆◇■▶●]\s*", "", value)
    return value
 
def direction(fact):
    # Direction is not a positive/negative investment judgement.
    terms = set(ARROW_WORDS.findall(fact))
    up = terms & {"증가","상승","확대","높아","늘어","늘었","증가세"}
    down = terms & {"감소","하락","축소","낮아","줄어","줄었","감소세"}
    if up and not down:
        return "↑ 증가·상승"
    if down and not up:
        return "↓ 감소·하락"
    if "둔화" in terms:
        return "↘ 둔화"
    return ""
 
def status_note(fact):
    if re.search(r"전망|예상|추정|가능성", fact):
        return "전망·추정"
    if re.search(r"계획|예정|목표", fact):
        return "계획·목표"
    if re.search(r"집계|기록|확인|공식", fact):
        return "발표·집계"
    return "기사·자료 기준"
 
# Only promote numbers whose meaning is explicitly identifiable. An income
# quintile, a proportion of respondents or a year is not an income change.
TOPIC_GROUPS = (
    ("경제 성장·수출·제조업", r"경제성장|성장률|국내총생산|GDP|GNI|국민소득|경상수지|수출|수입|생산|반도체 단가|IT 산업|정보기술"),
    ("가계 소득·소비·고용", r"실질소득|실질임금|가처분|저소득|소득|구매력|소비|고용|취업자|임금|생활비|양극화|자산 격차"),
    ("자영업·골목상권", r"자영업|소상공인|폐업|공실|상권|상가|임대료|음식점|영업비용|경영비용"),
    ("정부 대책·일자리·서민금융", r"정부|정책|민생 프로젝트|일자리|훈련|서민금융|채무조정|지원|공공|대출|금융"),
    ("주거·세제·생활비 지원", r"주거|주택|아파트|월세|양도세|세액공제|중위소득|육아|세제"),
    ("산업 투자·자금 흐름", r"설비투자|공장|전력|국부펀드|SEED|SMR|연구개발|기업저축|금융자산|배당|투자"),
)
def topic_group(fact):
    # Concrete policy/sector subjects outrank incidental references to growth.
    if re.search(r"정책금융|서민금융|채무조정|국민역량계좌|공공일자리|민간 일자리|직업훈련|민생 프로젝트",fact):
        return "정부 대책·일자리·서민금융"
    if re.search(r"중위소득|월세 세액공제|육아수당|양도세|공적주택|임대아파트|기축주택|주택공급",fact):
        return "주거·세제·생활비 지원"
    if re.search(r"국부펀드|7대\s*SEED|SMR|반도체 일반산단|연구개발|생산시설|설비투자",fact):
        return "산업 투자·자금 흐름"
    if re.search(r"폐업|공실률|소상공인|자영업|골목상권|상가 공실",fact):
        return "자영업·골목상권"
    if re.search(r"실질소득|실질임금|저소득|가계|소비여력|고용률|취업자",fact):
        return "가계 소득·소비·고용"
    for label,pattern in TOPIC_GROUPS:
        if re.search(pattern,fact):
            return label
    return "원인·파급효과·남은 과제"

def safe_generic_card(fact,m,topic,year):
    # An explicit bound (over/under) must survive. A population quantile
    # must never be converted into a metric. Retain unparsed facts as prose.
    before,after=fact[:m.start()],fact[m.end():]
    if re.search(r"(?:하위|상위|중위|소득\s*하위|소득\s*상위)\s*$",before) or re.match(r"\s*(?:계층|분위|구간|이내의\s*가구)",after):
        return None
    unit=re.sub(r"\s+","",m[2])
    if re.search(r"\d+\s*조\s*\d",fact) and unit in {"억원","원"}:
        return None
    value=formatted(m[1],unit)
    prefix=re.search(r"([+-]?\d[\d,]*(?:\.\d+)?)\s*[~∼～–-]\s*$",before)
    if prefix:
        value=formatted(prefix[1],"")+"~"+value
    bound=re.match(r"\s*(넘게|이상|이하|미만|초과|가량|정도|수준|가까이|가까운|여)",after)
    if bound:
        value+= " "+bound[1]
    elif re.search(r"약\s*$",before):
        value="약 "+value
    label=None
    if "반도체" in before and "수출" in before and re.search(r"비중|차지하는",fact) and unit=="%":
        label="전체 수출 중 반도체 비중"
    elif re.search(r"가계\s*실질소득",before):
        label="가계 실질소득"
    elif "실질임금" in before:
        label="실질임금"
    elif "소매판매" in before:
        label="소매판매"
    elif "소비자물가" in before:
        label="소비자물가 상승률"
    elif "공실률" in before:
        label="상가 공실률" if "상가" in before else "공실률"
    elif "반도체" in before and "생산" in before:
        label="반도체 생산"
    elif "소비파급률" in before:
        label="소비파급률"
    elif "성과급" in before and "기본급" in before:
        label="성과급 규모(기본급 대비)"
    elif "영업이익" in before:
        label="영업이익"
    elif "설비투자" in before:
        label="설비투자"
    elif "인도량" in before or "신규등록" in before:
        label="테슬라 인도량" if "테슬라" in before else "신규등록·인도량"
    elif "성장률" in before:
        label="경제성장률" if re.search(r"경제|GDP",before) else "성장률"
    else:
        return None
    tr=direction(fact)
    # Only signed changes when direction is explicitly linked to the value.
    change=re.match(r"\s*(?:넘게|이상|가량|정도)?\s*(?:씩\s*)?(감소|줄어|줄었|하락|증가|늘어|늘었|상승)",after)
    if change and unit in {"%","%p"} and not prefix and "비중" not in label and "공실률" not in label and "성장률" not in label:
        down=change[1] in {"감소","줄어","줄었","하락"}
        label+=" 감소폭" if down else " 증가폭"
        if "넘게" in value:
            value=value.replace(" 넘게"," 초과")
        tr="↓ 감소" if down else "↑ 증가"
    else:
        # A level is not necessarily a change. Do not infer from distant clauses.
        tr=""
    period=" · ".join(dict.fromkeys(p[0] for p in PERIOD.finditer(fact)))
    note=" · ".join(x for x in (period,status_note(fact)) if x)
    return label,value,note,tr

def dashboard_model(sections, year=None):
    groups = dict(sections)
    original = groups.get("_source_order") or [s for name in ("핵심 수치 · 변화","핵심 내용") for s in groups.get(name,[])]
    facts = list(dict.fromkeys(compact(s) for s in original if compact(s)))
    used, cards, charts, details = set(), [], [], []
    def card(label, value, note="", trend="", context="", index=None):
        cards.append({"label":label,"value":value,"note":note,"trend":trend,"context":context})
        if index is not None: used.add(index)
    def chart(label, rows, note="", index=None):
        # All rows must use the same unit and measure, explicitly sourced.
        charts.append({"label":label,"rows":rows,"note":note})
        if index is not None:
            used.update(index if isinstance(index,(list,tuple,set)) else [index])
    def row(label,raw,unit,display=None):
        return {"label":label,"value":num(raw),"display":display or formatted(raw,unit)}
    prev_year = str(year-1)+"년" if year else "지난해"
    this_year = str(year)+"년" if year else "올해"
    for i,fact in enumerate(facts):
        if i in used: continue
        if re.search(r"저축\s*[·ㆍ\-–]\s*투자\s*차액",fact) and "삼성전자" in fact and "하이닉스" in fact:
            m=re.search(r"차액(?:이|은|는)?\s*(?:약\s*)?"+N+r"\s*조\s*원",fact)
            if m:
                card("삼성전자·SK하이닉스 저축−투자 차액",("약 " if "약" in m[0] else "")+formatted(m[1],"조원"),
                     this_year+" · 한국은행 추정" if "한은" in fact or "한국은행" in fact else status_note(fact),index=i)
                continue
        m=re.search(r"영업이익\s*합계(?:가|는)?\s*(?:약\s*)?"+N+r"\s*조\s*원",fact)
        if m and re.search(r"두\s*기업|양사|두\s*회사|삼성전자.*하이닉스",fact):
            approximate=bool(re.search(r"가까|약\s*\d",fact))
            card("두 기업 합산 영업이익",("약 " if approximate else "")+formatted(m[1],"조원"),
                 this_year+" · 전망기관 예상" if "전망기관" in fact and ("예상" in fact or "전망" in fact) else status_note(fact),index=i)
            continue
        m=re.search(r"올해\s*(\d{1,2}\s*[~∼～–-]\s*\d{1,2}월)\s*누적\s*경상수지\s*흑자(?:액)?(?:는|가|은)?\s*(?:약\s*)?"+N+r"\s*억\s*달러",fact)
        old=re.search(r"지난해\s*연간\s*흑자\s*규모\s*\(\s*"+N+r"\s*억\s*달러\s*\)",fact)
        if m and old:
            chart("경상수지 흑자 규모",[
                row(prev_year+" 연간",old[1],"억달러"),
                row(this_year+" "+m[1]+" 누적",m[2],"억달러","약 "+formatted(m[2],"억달러"))],
                ("세 배 초과 · " if "세 배" in fact or "3배" in fact else "")+"누적 기간이 다름 · 동일 기간 성장률 아님",index=i)
            continue
        if "기업 순대출 비율" in fact and ("OECD" in fact or "경제협력개발기구" in fact):
            # A continuation may omit the subject; only the next explicit
            # period sentence is joined, never an unrelated later paragraph.
            series=fact
            indices=[i]
            if i+1<len(facts) and re.match(r"^20\d{2}\s*[~∼～–-]\s*20\d{2}년에도",facts[i+1]):
                series += " "+facts[i+1];indices.append(i+1)
            pairs=re.findall(r"((?:19|20)\d{2}\s*[~∼～–-]\s*(?:19|20)\d{2})년(?:\s*연평균|에도|에|은|는)?\s*"+N+r"\s*%(?!p|포인트)",series)
            if len(pairs)>=2:
                denom="GDP 대비" if "GDP" in fact or "국내총생산" in fact else "자료 기준"
                population=re.search(r"(\d+)개국",fact)
                note=(population[1]+"개국 · " if population else "")+denom+" · 기간 평균/기사 표기"
                chart("기업 순대출 비율", [row(p+"년",v,"%") for p,v in pairs],note,index=indices)
                continue
        if "공장" in fact and "장비" in fact and re.search(r"새로운\s*부지|신규\s*부지|신규\s*공장",fact):
            a=re.search(r"(수개월\s*에서\s*\d+년\s*\d+개월|수개월\s*에서\s*\d+년)",fact)
            b=re.search(r"(?:약\s*)?(\d+\s*[~∼～–-]\s*\d+년)",fact)
            if a and b:
                card("기존 공장 장비 추가",re.sub(r"\s*에서\s*","~",a[1]),"설비투자 소요기간")
                card("신규 부지 생산시설 건설","약 "+b[1],"설비투자 소요기간",index=i)
                continue
        if "기업 총저축" in fact and "순대출" in fact and "경상수지" in fact and "각각" in fact and "상승" in fact:
            inp=re.search(r"각각\s*"+N+r"\s*(?:%p|%포인트(?:\(p\))?|퍼센트포인트)",fact)
            out=re.search(r"경상수지\s*비율(?:은|이)?\s*각각\s*(?:약\s*)?"+N+r"\s*%p\s*[,·]\s*"+N+r"\s*%p",fact)
            if inp and out:
                pop=re.search(r"(\d+)개국",fact)
                period=re.search(r"((?:19|20)\d{2}\s*[~∼～–-]\s*(?:19|20)\d{2})년",fact)
                note="경상수지/GDP 추정 상승폭"
                if pop and period: note+=" · "+pop[1]+"개국 "+period[1]+"년"
                card("총저축/GDP +"+formatted(inp[1],"%p"),"→ +"+formatted(out[1],"%p"),note)
                card("순대출/GDP +"+formatted(inp[1],"%p"),"→ +"+formatted(out[2],"%p"),note,index=i)
                continue
    # Generic comparisons only for explicit before→after, same units and
    # a single named metric. Never put unrelated amounts on the same axis.
    for i,fact in enumerate(facts):
        if i in used: continue
        matches=list(VALUE.finditer(fact))
        topic=list(TOPIC.finditer(fact))
        if len(matches)==2 and topic:
            a,b=matches
            between=fact[a.end():b.start()]
            after=fact[b.end():]
            same_unit=re.sub(r"\s","",a[2])==re.sub(r"\s","",b[2])
            explicit=bool(re.fullmatch(r"\s*(?:→|에서)\s*(?:(?:20\d{2}년|\d{1,2}월|올해|현재|이번\s*달|전년\s*동기)\s*)?",between))
            if same_unit and explicit and ("→" in between or re.match(r"\s*(?:으?로|까지)",after)):
                metric=topic[0][0]
                chart(metric+" 변화",[row("기존",a[1],a[2]),row("변경",b[1],b[2])],
                      fact,index=i)
                continue
        if len(matches)==1 and topic:
            m=matches[0]
            safe=safe_generic_card(fact,m,topic,year)
            if safe:
                label,value,note,tr=safe
                card(label,value,note,tr,fact,index=i)
    # Long policy articles frequently have several numbers in one sentence.
    # Promote only specifically matched measures; retain the complete original
    # fact in the thematic detail section, including all other numbers.
    for i,fact in enumerate(facts):
        if i in used:
            continue
        if "성장률" in fact and "올해" in fact and "내년" in fact:
            m=re.search(r"올해\s*"+N+r"\s*%.*?내년\s*"+N+r"\s*%",fact)
            if m and ("전망" in fact or "성장" in fact):
                chart("경제성장률 전망",[row(this_year,m[1],"%"),row(str(year+1)+"년" if year else "내년",m[2],"%")],"기사·정부 전망 · 확정 실적 아님")
        if "정보기술" in fact and "비중" in fact:
            m=re.search(r"지난해\s*"+N+r"\s*%에서\s*올해\s*(\d+\s*[~∼～–-]\s*\d+분기)\s*"+N+r"\s*%",fact)
            if m:
                chart("명목 GDP 중 IT 산업 비중",[row(prev_year,m[1],"%"),row(this_year+" "+m[2],m[3],"%")],"연간과 누적 분기의 비중 · 기사 기준")
        if re.search(r"폐업\s*건수",fact):
            m=re.search(r"(20\d{2})년\s*(\d+)만\s*(\d[\d,]*)천\s*건에서\s*(20\d{2})년\s*(\d+)만\s*(\d[\d,]*)천\s*건",fact)
            if m:
                old=int(m[2])*10000+int(m[3].replace(",",""))*1000
                new=int(m[5])*10000+int(m[6].replace(",",""))*1000
                chart("자영업 폐업 건수",[row(m[1]+"년",str(old),"건"),row(m[4]+"년",str(new),"건")],"기사의 연간 폐업 건수 · 폐업률과 별개")
        if "정책금융" in fact and "내년" in fact:
            m=re.search(r"올해\s*"+N+r"조\s*"+N+r"천억원에서\s*내년\s*"+N+r"조\s*"+N+r"천억원",fact)
            if m:
                from decimal import Decimal
                old=Decimal(m[1])+Decimal(m[2])/10
                new=Decimal(m[3])+Decimal(m[4])/10
                chart("정책금융 공급 계획",[row(this_year,str(old),"조원"),row(str(year+1)+"년" if year else "내년",str(new),"조원")],"계획 규모 · 차액 "+str(new-old)+"조원")
    # Duplicate chart titles may occur in lead and body. Keep the first exact
    # same measurement only, never discard a conflicting set of numbers.
    unique=[]
    for c in charts:
        if not any(c["label"]==x["label"] and c["rows"]==x["rows"] for x in unique):
            unique.append(c)
    charts=unique
    for i,fact in enumerate(facts):
        if i not in used:
            details.append(fact)
    checks=groups.get("다음 확인",[])
    charts.sort(key=lambda c: 0 if c["label"]=="경상수지 흑자 규모" else 1)
    groups_by_topic={}
    for fact in details:
        groups_by_topic.setdefault(topic_group(fact),[]).append(fact)
    return {"cards":cards,"charts":charts,"details":details,"checks":checks,"detail_groups":groups_by_topic}

def render(title, source, date, sections, recovery=False, *, model_override=None, page_label=""):
    from PIL import Image, ImageDraw
    W, M, GAP = 1080, 40, 20
    inner=W-2*M
    bg, ink, muted, navy, teal, blue, orange="#EDF2F6","#142D45","#53677B","#142B43","#087B76","#2F6697","#B05B36"
    body_f, small_f, label_f, number_f, title_f, head_f=font(32),font(27),font(31,True),font(62,True),font(45,True),font(38,True)
    probe=ImageDraw.Draw(Image.new("RGB",(W,8)))
    year_match=re.match(r"^(20\d{2})-",date)
    model=model_override if model_override is not None else dashboard_model(sections,int(year_match[1]) if year_match else None)
    def lines(text,f,width): return wrap(probe,text,f,width)
    blocks=[]
    tl=lines(title,title_f,inner-56); ml=lines(clean(date+"  |  "+source+("  |  "+page_label if page_label else "")),small_f,inner-56)
    header_h=108+len(tl)*61+len(ml)*39+(52 if recovery else 0)+24
    # Cards are visually distinct from charts: no comparison implied by
    # sharing a row. Large figures and periods are always on the first screen.
    cw=(inner-GAP)//2
    card_layout=[]
    for c in model["cards"]:
        ll=lines(c["label"],label_f,cw-44)
        vf=number_f
        while probe.textlength(c["value"],font=vf)>cw-44 and vf.size>33:
            vf=font(vf.size-3,True)
        vl=lines(c["value"],vf,cw-44)
        nl=lines(c["note"],small_f,cw-44)
        cl=lines(c["context"],body_f,cw-44) if c["context"] else []
        h=35+len(ll)*42+len(vl)*(vf.size+20)+len(nl)*39+(40 if c["trend"] else 0)+(16+len(cl)*44 if cl else 0)+22
        card_layout.append((c,ll,vf,vl,nl,cl,h))
    # Put at most two leading KPI cards above comparison charts, then remaining
    # cards. This prioritises data visualisation over long source excerpts.
    first=card_layout[:2]; rest=card_layout[2:]
    def add_cards(items):
        for j in range(0,len(items),2):
            rr=items[j:j+2];blocks.append(("cards",rr,max(x[-1] for x in rr)))
    add_cards(first)
    for c in model["charts"]:
        nl=lines(c["note"],small_f,inner-54)
        title_lines=lines(c["label"],head_f,inner-54)
        row_data=[]
        for rr in c["rows"]:
            rl=lines(rr["label"],label_f,inner-54)
            row_data.append((rr,rl))
        h=36+len(title_lines)*53+sum(len(rl)*41+55 for _,rl in row_data)+len(nl)*39+25
        blocks.append(("chart",(c,title_lines,row_data,nl),h))
    add_cards(rest)
    for label,facts in model.get("detail_groups", {"추가 핵심 사실":model["details"]}).items():
        if not facts: continue
        dl=[lines(s,body_f,inner-86) for s in facts]
        blocks.append(("details",(label,dl),88+sum(len(ll)*44+20 for ll in dl)+15))
    if model["checks"]:
        checks=[lines(s,small_f,inner-86) for s in model["checks"]]
        blocks.append(("checks",checks,78+sum(len(ll)*39+12 for ll in checks)+14))
    total=header_h+30+sum(h+GAP for _,_,h in blocks)+66
    if total+W>9900 or total>W*19:
        raise ValueError("Dashboard exceeds safe Telegram dimensions; retain for review")
    im=Image.new("RGB",(W,total),bg); d=ImageDraw.Draw(im)
    def box(x,y,w,h,fill="#FFFFFF",outline="#D6E1EB"):
        d.rounded_rectangle((x,y,x+w,y+h),radius=24,fill=fill,outline=outline,width=2)
    def text_lines(x,y,ll,f,color,step):
        for l in ll:
            d.text((x,y),l,font=f,fill=color);y+=step
        return y
    box(M,18,inner,header_h-18,navy,navy)
    d.text((M+28,40),"반도체 수혜지역 소비 웹감시",font=label_f,fill="#CDE3F4")
    y=text_lines(M+28,94,tl,title_f,"#FFFFFF",61)
    y=text_lines(M+28,y+8,ml,small_f,"#CDE3F4",39)
    if recovery: d.text((M+28,y+4),"누락 복구 · 과거 발표",font=small_f,fill="#FFD58A")
    y=header_h+30
    for kind,data,h in blocks:
        if kind=="cards":
            for j,(c,ll,vf,vl,nl,cl,_) in enumerate(data):
                x=M+j*(cw+GAP)
                box(x,y,cw,h)
                yy=text_lines(x+22,y+18,ll,label_f,ink,42)
                yy=text_lines(x+22,yy+3,vl,vf,teal,vf.size+20)
                yy=text_lines(x+22,yy,nl,small_f,muted,39)
                if c["trend"]:
                    col=orange if c["trend"].startswith(("↓","↘")) else blue
                    d.text((x+22,yy),c["trend"],font=label_f,fill=col); yy+=40
                if cl:
                    d.line((x+22,yy+3,x+cw-22,yy+3),fill="#E3EBF2",width=2)
                    text_lines(x+22,yy+14,cl,body_f,ink,44)
        elif kind=="chart":
            c,tt,row_data,nl=data
            box(M,y,inner,h)
            yy=text_lines(M+26,y+18,tt,head_f,ink,53)
            vals=[rr["value"] for rr,_ in row_data]
            lo,hi=min(0,min(vals)),max(0,max(vals))
            span=hi-lo or 1
            left,right=M+28,W-M-28
            axis=left+(right-left)*(-lo)/span
            for rr,rl in row_data:
                yy=text_lines(M+28,yy,rl,label_f,ink,41)
                value=rr["value"]
                end=left+(right-left)*(value-lo)/span
                d.rounded_rectangle((left,yy+12,right,yy+32),radius=10,fill="#E5EDF3")
                if value:
                    d.rounded_rectangle((min(axis,end),yy+12,max(axis,end),yy+32),radius=6,fill=teal if value>=0 else orange)
                d.line((axis,yy+7,axis,yy+37),fill="#6C8093",width=2)
                # Exact values are drawn above the bar's right edge rather
                # than inside tiny bars. Bars always share one zero baseline.
                val=rr["display"]
                d.text((right-d.textlength(val,font=label_f),yy-37),val,font=label_f,fill=teal if value>=0 else orange)
                yy+=55
            text_lines(M+26,yy+3,nl,small_f,muted,39)
        elif kind in {"details","checks"}:
            box(M,y,inner,h)
            label,rows=data if kind=="details" else ("다음 확인",data)
            d.text((M+26,y+18),label,font=head_f,fill=ink)
            yy=y+(82 if kind=="details" else 72)
            f,step=(body_f,44) if kind=="details" else (small_f,39)
            for ll in rows:
                d.ellipse((M+28,yy+13,M+39,yy+24),fill=blue)
                if kind=="details":
                    for line in ll:
                        xx=M+54; end=0
                        for match in METRIC.finditer(line):
                            before=line[end:match.start()]
                            d.text((xx,yy),before,font=f,fill=ink)
                            xx+=d.textlength(before,font=f)
                            val=match.group()
                            d.text((xx,yy),val,font=f,fill=teal)
                            xx+=d.textlength(val,font=f)
                            end=match.end()
                        d.text((xx,yy),line[end:],font=f,fill=ink); yy+=step
                    d.line((M+54,yy+5,W-M-26,yy+5),fill="#E3EBF2",width=1)
                    yy+=20
                else:
                    yy=text_lines(M+54,yy,ll,f,ink,step)+12
        y+=h+GAP
    d.text((M,y+4),"수치·기간·추정 여부는 원문 기준 | 상세 내용: 원문 링크",font=small_f,fill=muted)
    out=io.BytesIO();im.save(out,format="PNG",optimize=True)
    result=out.getvalue()
    if len(result)>9_500_000:
        raise ValueError("Dashboard exceeds safe Telegram upload size")
    return result

def dashboard_pages(sections, year=None):
    """Bound visual density without dropping any selected facts.

    One album contains the front-page metrics and topic-specific continuation
    images. Never split a fact, chart or comparison across pages.
    """
    model=dashboard_model(sections,year)
    # Small reports remain a single photo. The old limit allowed 8000px of
    # prose, unreadable at Telegram preview width.
    def empty():
        return {"cards":[],"charts":[],"details":[],"checks":[],"detail_groups":{}}
    if len(model["details"])<=5 and len(model["cards"])<=4 and len(model["charts"])<=2 and sum(map(len,model["details"]))<450:
        return [model]
    pages=[]; p=empty()
    def flush():
        nonlocal p
        if p["cards"] or p["charts"] or p["details"] or p["checks"]:
            pages.append(p)
        p=empty()
    # Group high-priority visuals before thematic facts. Each card retains its
    # context; a comparison chart retains its exact periods and denominators.
    units=[]
    for j in range(0,len(model["cards"]),2):
        units.append(("cards",model["cards"][j:j+2]))
    for c in model["charts"]:
        units.append(("charts",[c]))
    load=0
    for kind,values in units:
        weight=1 if kind=="cards" else 2
        if load and load+weight>3:
            flush();load=0
        p[kind].extend(values);load+=weight
    flush()
    # Preserve complete sentences while preventing a single unbroken block.
    # The source order within each topic stays intact.
    for label,facts in model["detail_groups"].items():
        for fact in facts:
            existing=sum(len(x) for x in p["details"])
            if p["details"] and (len(p["details"])>=7 or existing+len(fact)>650):
                flush()
            p["details"].append(fact)
            p["detail_groups"].setdefault(label,[]).append(fact)
        if len(p["details"])>=5 or sum(map(len,p["details"]))>420:
            flush()
    p["checks"].extend(model["checks"])
    flush()
    if not pages or len(pages)>10:
        raise ValueError("Report needs more than one safe Telegram album; retained for review")
    # All facts, cards and charts must survive partition exactly once.
    assert [x for page in pages for x in page["cards"]]==model["cards"]
    assert [x for page in pages for x in page["charts"]]==model["charts"]
    assert sorted(x for page in pages for x in page["details"])==sorted(model["details"])
    return pages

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
    year_match=re.match(r"^(20\d{2})-",date)
    models=dashboard_pages(sections,int(year_match[1]) if year_match else None)
    images=tuple(render(title,source,date,sections,bool(item.get("recovery_id")),
                        model_override=model,page_label=f"{i+1}/{len(models)}" if len(models)>1 else "")
                 for i,model in enumerate(models))
    return PhotoReport(images[0],caption,images[1:])

def send_photo(token, chat_id, report):
    import semiconductor_consumption_watch_v2 as base
    if not isinstance(report,PhotoReport):
        raise TypeError("Production image delivery requires PhotoReport")
    try:
        if report.extra_images:
            media=[]; files={}
            for i,page in enumerate(report.images):
                name=f"page{i}"
                entry={"type":"photo","media":"attach://"+name}
                if i==0: entry["caption"]=report.caption
                media.append(entry)
                files[name]=(name+".png",page,"image/png")
            data=base.tg_api(token,"sendMediaGroup",{"chat_id":chat_id,
                        "media":json.dumps(media,ensure_ascii=False)},files=files)
            results=data.get("result")
        else:
            data=base.tg_api(token,"sendPhoto",{"chat_id":chat_id,"caption":report.caption},
                            files={"photo":("semiconductor-consumption.png",report.image,"image/png")})
            results=[data.get("result")]
        if not isinstance(results,list) or len(results)!=len(report.images):
            raise base.TelegramDeliveryUnknown("Photo album acknowledgement incomplete")
        ids=[]
        for result in results:
            if not isinstance(result,dict):
                raise base.TelegramDeliveryUnknown("Invalid photo acknowledgement")
            message_id=result.get("message_id")
            dest=(result.get("chat") or {}).get("id")
            photos=result.get("photo")
            if (type(message_id) is not int or message_id<=0 or str(dest)!=str(chat_id)
                    or not isinstance(photos,list) or not photos
                    or not any(isinstance(p,dict) and p.get("file_id") for p in photos)):
                raise base.TelegramDeliveryUnknown("Photo delivery acknowledgement incomplete")
            ids.append(message_id)
        if len(set(ids))!=len(ids):
            raise base.TelegramDeliveryUnknown("Duplicate album acknowledgement")
        return {"message_id":ids[0],"message_ids":ids,"image_count":len(ids),"bot_username":base.EXPECTED_BOT,
                "confirmed_at_kst":base.now_kst().isoformat(timespec="seconds"),
                "delivery_format":"image","payload_sha256":report.digest()}
    except base.TelegramRejected:
        raise
    except Exception as exc:
        raise base.TelegramDeliveryUnknown("Photo send outcome unverified: "+type(exc).__name__) from None
