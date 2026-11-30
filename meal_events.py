"""밥 주는 행사: 세미나·행사 안내 메일에서 도시락·식사를 주는 것만 골라 메뉴·장소·시간·신청 방법을 뽑는다 (AI 없음).

2026-11 실제 메일로 맞춘 모양:
  '※ 사전등록자에 한해 저녁도시락 및 달구 기념품(수건) 제공'          → 저녁 도시락 · 사전 신청자만
  '5. Dinner will be provided ( 부채살스테이크 도시락세트 제공 )'      → 부채살스테이크 도시락세트
  '· 오프라인 DGIST E8 312 호(참석자 도시락 제공_선착순 50명)'          → 도시락 · 선착순 50명 (장소 줄 안에 섞여 있음)
  '🍕 다양한 다과와 저녁 식사(치킨 & 피자)도 제공됩니다! 🍗'            → 치킨 & 피자
  '5. 사전신청 : 11/26( 목 ) 12:00 까지 , 선착순 100 명 ( 점심 도시락 제공 )'
  'ㅇ 사전등록(12월 2일(수)까지): https://forms.gle/…'                 → 신청 링크 + 신청 마감

학교 공식 행사 API(EvtntcListService01)는 제목·날짜·장소·링크만 주고 본문이 없다. 상세 페이지도 포스터 그림이라
글자로는 식사 여부를 알 수 없었다(2026-11-30 실측: evt-109·111·122 페이지에 '도시락·식사' 글자 0). 그래서 식사는
메일에서만 찾고, 같은 행사가 학교 API 에도 있으면 그쪽 링크를 덧붙인다.
"""

from __future__ import annotations

import hashlib
import html
import re
from datetime import date, datetime
from typing import Any

# 끼니를 가리키는 말. 'food' 는 '식품 연구' 세미나 본문(food quality…)에도 나오므로 '제공' 류 말과 같은 문장일 때만 본다.
_MEAL_WORD = re.compile(
    r"도시락|식사|중식|석식|조식|점심|저녁|아침|다과|간식|뷔페|케이터링|피자|치킨|김밥|샌드위치|햄버거|버거|런치\s*박스|"
    r"비빔밥|돈[카까]츠|초밥|토스트|떡볶이|국밥|덮밥|"
    r"\blunch(?:\s*box(?:es)?)?\b|\bdinner(?:\s*box(?:es)?)?\b|\bbreakfast\b|\bmeals?\b|\bfood\b|\brefreshments?\b|"
    r"\bsnacks?\b|\bpizza\b|\bcatering\b|\bbuffet\b",
    re.I,
)
# 준다는 말. '점심시간 이후 시작' 처럼 끼니 낱말만 있는 문장은 밥을 주는 게 아니다.
_GIVE_WORD = re.compile(
    r"제공|드립니다|드려요|드릴\s*예정|준비되어|준비했|준비합니다|증정|무료|쏜다|쏩니다|"
    r"\bprovided\b|\bserved\b|\boffered\b|\bincluded\b|\bwill\s+be\s+(?:available|ready)\b|\bfree\b",
    re.I,
)
# 끼니 낱말이어도 밥이 아닌 경우: '점심시간', '저녁 7시'(시각), '식사 후'
_NOT_MEAL = re.compile(r"점심\s*시간|저녁\s*\d|아침\s*\d|식사\s*(?:후|이후|전|시간)|lunch\s*(?:time|break)|after\s+(?:lunch|dinner)", re.I)

# 메뉴로 보여 줄 음식 이름 (괄호 안에 없을 때 문장에서 찾는다)
_FOODS = (
    "부채살스테이크", "스테이크", "치킨", "피자", "김밥", "샌드위치", "햄버거", "버거", "초밥", "샐러드", "떡",
    "육회비빔밥", "비빔밥", "돈카츠", "돈까스", "토스트", "떡볶이", "국밥", "덮밥", "런치박스",
    "커피", "음료", "다과", "간식", "뷔페", "케이터링", "pizza", "chicken", "sandwich", "burger", "sushi",
    "coffee", "snack", "refreshment", "buffet",
)
_COND_PREREG = re.compile(r"사전\s*(?:신청|등록|접수)\s*(?:자|하신\s*분|한\s*분)|pre-?regist(?:ered|ration)|registered\s+participants|registrants", re.I)
_COND_FIRST = re.compile(r"선착순\s*(\d{1,4})\s*(?:명|분)|first\s+(\d{1,4})\s+(?:registrants|participants|people|attendees)", re.I)

# 본문에 섞인 그림 데이터(base64)를 걷어 낸다. 화학물리 세미나 메일의 그림 문자열 안에 'Food' 가 들어 있었다.
_BASE64ISH = re.compile(r"data:[^\s\"']+|[A-Za-z0-9+/=]{40,}")
_URL = re.compile(r"https?://[^\s<>\"'()\[\]{}，。]+", re.I)
_SIGNUP_WORD = re.compile(r"신청|등록|접수|참가|참여|regist|sign\s*-?up|apply|rsvp|form", re.I)
_FORM_HOST = re.compile(
    r"forms\.gle|docs\.google\.com/forms|form\.naver\.com|naver\.me|bit\.ly|tally\.so|typeform|forms\.office|"
    r"forms\.microsoft|surveymonkey|smore|linktr\.ee|event-us|onoffmix|festa\.io|eventbrite",
    re.I,
)
_DEADLINE_LINE = re.compile(r"(?:사전\s*)?(?:신청|등록|접수)|regist|deadline|rsvp|apply", re.I)


# 그림 글자와 그 꼬리(변형 선택자 FE0F·ZWJ). '☃️❄️' 에서 그림만 지우면 FE0F 가 빈칸처럼 남았다
_EMOJI = re.compile(r"[\U0001F000-\U0001FAFF☀-➿⬀-⯿️‍]")
# 메뉴 앞에 붙는 받는 사람 말: '참석자 저녁 도시락' → '저녁 도시락'
_WHO_WORDS = re.compile(r"^(?:참석자|참가자|참여자|사전\s*(?:등록|신청)자(?:에\s*한해)?|등록자|신청자|전원)\s*")


def _clean_text(text: str) -> str:
    text = _BASE64ISH.sub(" ", text or "")
    text = re.sub(r"<[^>]+>", " ", text)
    return text.replace("\xa0", " ")


def _sentences(text: str) -> list[str]:
    """줄 단위로 나눈다. 한 줄이 길면 마침표·느낌표에서 한 번 더."""
    out: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if len(line) > 160:
            out.extend(p.strip() for p in re.split(r"(?<=[.!?])\s+|(?<=다\.)", line) if p.strip())
        else:
            out.append(line)
    return out


def _tidy(value: str) -> str:
    value = _EMOJI.sub(" ", value)  # 🍕🍗 같은 그림 글자
    value = re.sub(r"^\s*(?:\d{1,2}\s*[.)]|[-•▶·*※ㅇ○□■◆◇]|[①-⑩])\s*", "", value)
    value = re.sub(r"\s+", " ", value).strip(" -:·,_")
    value = re.sub(r"\s+([).,!])", r"\1", value)
    value = re.sub(r"([(])\s+", r"\1", value)
    return value


def _meal_sentence(text: str) -> tuple[str, str] | None:
    """(밥 문장, 그 문장에서 찾은 끼니 낱말). 끼니 낱말과 '제공' 류가 같은 문장에 있어야 한다."""
    best: tuple[int, str, str] | None = None
    for sent in _sentences(text):
        if len(sent) > 400:
            continue
        m = _MEAL_WORD.search(sent)
        if not m or not _GIVE_WORD.search(sent):
            continue
        if _NOT_MEAL.search(sent) and not re.search(r"도시락|식사\s*(?:가|를|도|는)?\s*제공|meal|lunch\s*box|dinner\s*box", sent, re.I):
            continue
        # 한국어 문장을 먼저 (같은 내용의 영어 줄보다 메뉴 이름이 자세하다), 도시락·메뉴 이름이 든 것을 먼저
        score = (2 if re.search(r"[가-힣]", sent) else 0) + (1 if re.search(r"도시락|\(", sent) else 0)
        if best is None or score > best[0]:
            best = (score, sent, m.group(0))
    return (best[1], best[2]) if best else None


def _kind(sentence: str, hour: int | None) -> str:
    s = sentence.lower()
    # 먼저 나온 끼니 낱말로: 'Dinner (bulgogi lunch box)' 는 저녁이다
    first = min(
        ((m.start(), kind) for kind, pat in (("점심", r"점심|중식|lunch|런치"), ("저녁", r"저녁|석식|dinner"), ("아침", r"아침|조식|breakfast"))
         for m in [re.search(pat, s)] if m),
        default=None,
    )
    if first:
        return first[1]
    if re.search(r"다과|간식|refreshment|snack|커피|coffee", s) and not re.search(r"도시락|식사|meal", s):
        return "다과"
    if hour is not None:
        if 10 <= hour < 15:
            return "점심"
        if 15 <= hour < 22:
            return "저녁"
        if hour < 10:
            return "아침"
    return ""


def _menu(sentence: str, kind: str) -> str:
    """메뉴 이름. 괄호 안에 음식이 적혀 있으면 그것, 아니면 음식 이름, 아니면 '저녁 도시락' 처럼."""
    for inner in re.findall(r"[(（]([^()（）]{2,40})[)）]", sentence):
        text = _WHO_WORDS.sub("", _tidy(re.sub(r"\s*(?:제공|provided)\s*$", "", inner.strip(), flags=re.I)))
        text = re.sub(r"\s*(?:와|과|및|&)\s*(?:기념품|굿즈|음료)\S*$", "", text)  # '런치박스와 기념품' → '런치박스'
        if not text or re.search(r"선착순|명\b|신청|등록|까지|regist|first", text, re.I):
            continue
        if any(f in text.lower() for f in _FOODS) or re.search(r"도시락|세트|box", text, re.I):
            return text[:40]
    low = sentence.lower()
    foods = [f for f in _FOODS if f in low]
    # '부채살스테이크' 를 찾았으면 '스테이크' 는 뺀다, '다과' 는 다른 음식과 같이 있으면 뒤로
    foods = [f for f in foods if not any(f != g and f in g for g in foods)]
    if foods and not (foods == ["다과"] or foods == ["간식"]):
        return " · ".join(dict.fromkeys(foods))[:40]
    if re.search(r"도시락|lunch\s*box|dinner\s*box", sentence, re.I):
        return f"{kind} 도시락".strip() if kind not in ("", "다과") else "도시락"
    if kind == "다과" or foods:
        return "다과·간식"
    return f"{kind} 식사".strip() if kind else "식사"


def _condition(sentence: str, text: str) -> str:
    parts: list[str] = []
    m = _COND_FIRST.search(sentence) or _COND_FIRST.search(text)
    if _COND_PREREG.search(sentence):
        parts.append("사전 신청자만")
    if m:
        parts.append(f"선착순 {m.group(1) or m.group(2)}명")
    return " · ".join(parts)


def _place_line(text: str) -> str:
    """'장소 : E7 L233' / '장소' ↵ '· 오프라인 DGIST E8 312 호(…)' / '일시 및 장소' ↵ '· 2026. 12. 7.( 월 ) / DGIST E7 L29'."""
    lines = [ln.strip() for ln in text.splitlines()]
    lines = [ln for ln in lines if ln]
    for i, raw in enumerate(lines[:200]):
        line = _tidy(raw)
        m = re.match(r"^((?:일\s*시\s*(?:및|&|and)\s*)?(?:장\s*소|개최\s*장소|venue|place|location|date\s*(?:and|&)\s*venue))\s*[:：]?\s*(.*)$", line, re.I)
        if not m:
            continue
        rest = m.group(2).strip()
        if not rest and i + 1 < len(lines):
            rest = _tidy(lines[i + 1])
        if not rest or len(rest) > 120:
            continue
        rest = re.sub(r"^(?:오프라인|offline)\s*", "", rest, flags=re.I)
        if "/" in rest and re.search(r"\d{1,2}\s*[.월/]\s*\d", rest.split("/")[0]):
            rest = rest.split("/", 1)[1].strip()  # '2026. 12. 7.( 월 ) / DGIST E7 L29'
        # 괄호 안 식사 안내는 장소가 아니다
        rest = re.sub(r"[(（][^()（）]*(?:도시락|식사|제공|선착순)[^()（）]*[)）]", "", rest)
        rest = re.sub(r"\s+-\s+.*$", "", rest)  # ' - 카드형 신분증으로 출입가능'
        rest = re.sub(r"(?<=[A-Za-z0-9])\s*-\s*(?=[\dA-Za-z가-힣])", "-", rest)
        rest = re.sub(r"(\d)\s+호", r"\1호", rest).strip(" ,·")
        if len(rest) >= 2:
            return rest[:80]
    return ""


def _signup(text: str, html_text: str) -> dict[str, Any]:
    """신청 링크·마감·방법. 링크는 신청 낱말이 있는 줄의 주소나 설문 주소만 (학교 홈페이지 주소는 빼고)."""
    url = ""
    for line in _sentences(text):
        for u in _URL.findall(line):
            u = u.rstrip(".,;:!?")
            if re.search(r"dgist\.ac\.kr/?$|youtube\.com|youtu\.be|zoom\.us", u, re.I):
                continue
            if _FORM_HOST.search(u) or _SIGNUP_WORD.search(line):
                url = u
                break
        if url:
            break
    if not url and html_text:
        for href, label in re.findall(r"<a\b[^>]*href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>", html_text, re.I | re.S):
            label = re.sub(r"<[^>]+>", " ", label)
            if href.lower().startswith("http") and (_FORM_HOST.search(href) or _SIGNUP_WORD.search(label)):
                url = href.strip()
                break
    deadline = ""
    for line in _sentences(text):
        if not _DEADLINE_LINE.search(line) or not re.search(r"까지|~|by\b|deadline|마감", line, re.I):
            continue
        m = re.search(r"(?:(20\d{2})\s*[.\-/]\s*)?(\d{1,2})\s*(?:[./]|월)\s*(\d{1,2})\s*일?", line)
        if not m:
            continue
        hm = re.search(r"(\d{1,2})\s*:\s*(\d{2})|(\d{1,2})\s*시", line[m.end():m.end() + 30])
        deadline = f"{int(m.group(2))}/{int(m.group(3))}"
        if hm:
            hour = int(hm.group(1) or hm.group(3))
            deadline += f" {hour:02d}:{hm.group(2) or '00'}"
        break
    low = text.lower()
    how = ""
    if url:
        how = "link"
    elif re.search(r"qr\s*코드|qr\s*code|\bqr\b", low):
        how = "qr"
    elif re.search(r"현장\s*등록|walk-?ins?|on-?site\s+registration", low):
        how = "walkin"
    elif re.search(r"사전\s*(?:신청|등록|접수)|회신|pre-?regist", low):
        how = "ask"
    return {"url": url, "deadline": deadline, "how": how, "walkIn": bool(re.search(r"현장\s*등록|walk-?ins?", low))}


def _end_time(text: str, start_hm: str) -> str:
    """'15:00-16:00', '12:00~14:00', '12:00 ~ 13:00' 에서 시작 시각 뒤의 끝 시각."""
    if not start_hm:
        return ""
    h, m = start_hm.split(":")
    for mt in re.finditer(r"(\d{1,2})\s*:\s*(\d{2})\s*[-~∼–—]\s*(\d{1,2})\s*:\s*(\d{2})", text):
        if int(mt.group(1)) == int(h) and mt.group(2) == m:
            return f"{int(mt.group(3)):02d}:{mt.group(4)}"
    return ""


def _time_line(text: str) -> tuple[str, str]:
    """행사 날짜에 시각이 없을 때 '일시 : 2026. 11. 30.( 월 ) 12:00~13:00' 줄에서 (시작, 끝)."""
    for raw in text.splitlines()[:200]:
        line = _tidy(raw)
        if not re.match(r"^(?:일\s*시|일\s*정|시\s*간|date\s*(?:&|and)?\s*time|time)", line, re.I):
            continue
        m = re.search(r"(\d{1,2})\s*:\s*(\d{2})(?:\s*[-~∼–—]\s*(\d{1,2})\s*:\s*(\d{2}))?", line)
        if m and int(m.group(1)) < 24:
            end = f"{int(m.group(3)):02d}:{m.group(4)}" if m.group(3) else ""
            return f"{int(m.group(1)):02d}:{m.group(2)}", end
        m = re.search(r"(오전|오후)?\s*(\d{1,2})\s*시(?:\s*(\d{1,2})\s*분)?", line)
        if m:
            hour = int(m.group(2)) + (12 if m.group(1) == "오후" and int(m.group(2)) < 12 else 0)
            if hour < 24:
                return f"{hour:02d}:{int(m.group(3) or 0):02d}", ""
    return "", ""


def meal_info(mail: dict[str, Any]) -> dict[str, Any] | None:
    """밥을 주는 행사 메일이면 {menu, kind, condition, sentence, place, endTime, signup}. 아니면 None."""
    subject = str(mail.get("subject") or "")
    body = _clean_text(str(mail.get("body") or ""))[:12000]
    found = _meal_sentence(f"{subject}\n{body}")
    if not found:
        return None
    sentence, _word = found
    event = str(mail.get("eventDate") or "")
    hour = int(event[11:13]) if len(event) >= 13 and event[10] == "T" else None
    start_hm = event[11:16] if hour is not None else ""
    end_hm = _end_time(f"{subject}\n{body}", start_hm)
    if not start_hm:
        start_hm, end_hm = _time_line(body)
        hour = int(start_hm[:2]) if start_hm else None
    kind = _kind(sentence, hour)
    seminar = mail.get("seminar") if isinstance(mail.get("seminar"), dict) else {}
    place = _place_line(body) or str(seminar.get("place") or "")
    place = re.sub(r"[(（][^()（）]*(?:도시락|식사|제공|선착순)[^()（）]*[)）]?", "", place).strip(" ,·_")
    if re.search(r"[가-힣]", place):
        # 'DGIST E7-해동창의마루 (DGIST E7-Haedong Changui Maru)' 처럼 뒤에 붙은 영어 이름은 뺀다
        place = re.sub(r"\s*[(（][A-Za-z0-9 .,'\-–]+[)）]\s*$", "", place).strip()
    return {
        "menu": _menu(sentence, kind),
        "kind": kind,
        "condition": _condition(sentence, body),
        "sentence": _tidy(sentence)[:140],
        "place": place[:80],
        "time": start_hm,
        "endTime": end_hm,
        "signup": _signup(body, str(mail.get("bodyHtml") or "")),
    }


# ===== 같은 행사 묶기 =====

def clean_title(subject: str) -> str:
    """'[재안내][대학원] … 개최 안내(12/7~12/8) / [Reminder][Graduate School] …' → '… 비전 심포지엄'."""
    text = re.sub(r"^\s*(?:re|fw|fwd)\s*:\s*", "", str(subject or ""), flags=re.I)
    if " / " in text and re.search(r"[가-힣]", text.split(" / ")[0]):
        text = text.split(" / ")[0]  # 한·영 두 번 쓴 제목은 앞(한국어)만
    text = re.sub(r"[\[【<＜(]\s*(?:재안내|reminder|today|d-\d+!?|마감[^\]】>＞)]*|[!⭐\s]*today[!⭐\s]*)\s*[\]】>＞)]", " ", text, flags=re.I)
    text = re.sub(r"^\s*(?:[\[【][^\]】]{1,20}[\]】]\s*)+", "", text)  # 앞 꼬리표 ([대학원][기초학부])
    text = re.sub(r"[<＜][^>＞]{0,30}[>＞]|\(\s*!+[^)]*\)", " ", text)
    text = re.sub(r"\s*(?:개최\s*)?안내\s*(?=$|[(（/<*])", " ", text)
    text = re.sub(r"\*\s*사전[^*]*$", "", text)  # '* 사전신청자 식사 제공' 꼬리
    text = re.sub(r"[(（][^()（）]{0,30}제공[^()（）]{0,10}[)）]", " ", text)  # '(육회비빔밥 제공)' — 메뉴는 카드가 따로
    text = re.sub(r"^\s*[가-힣A-Za-z&·\s]{1,15}?\s*제공\s*[!！]+\s*", "", text)  # 주간 소식의 '돈카츠 제공! 제13회 …'
    text = _EMOJI.sub(" ", text)
    # 날짜·시각은 카드가 따로 보여 준다: '11. 30.(월) ″…″', '(12/02, 수요일 오후5시~)', ', 12/02 (수) 15:00-16:00, DGIST E7-…'
    date_ish = r"\d{1,2}\s*[./]\s*\d{1,2}\.?|\d{1,2}\s*월\s*\d{1,2}\s*일|\d{1,2}\s*:\s*\d{2}|오[전후]\s*\d{1,2}\s*시|\d{1,2}\s*시"
    text = re.sub(rf"^\s*(?:20\d{{2}}\s*[./]\s*)?\d{{1,2}}\s*[./]\s*\d{{1,2}}\.?\s*(?:\([^)]{{0,4}}\))?\s*", "", text)
    text = re.sub(r"[(（]\s*[월화수목금토일]\s*[)）]", "", text)  # '(12/4(금) 12:00)' 의 안쪽 요일부터
    text = re.sub(rf"\s*[(（<＜][^()（）<>＜＞]*(?:{date_ish})[^()（）<>＜＞]*[)）>＞]", " ", text)
    parts = [p for p in re.split(r"\s*,\s*", text)]
    if len(parts) > 1:
        kept = [parts[0]] + [p for p in parts[1:] if not re.search(date_ish, p) and not re.match(r"^(?:DGIST\s+)?[A-Z]\d{1,2}\b", p)]
        text = ", ".join(kept)
    text = re.sub(r"\s+", " ", text).strip(" -_/·,")
    return text[:120] or str(subject or "")[:120]


def host_tag(subject: str) -> str:
    """제목 앞 꼬리표 중 보낸 곳 ('[대학원]', '[후각융합연구센터]'). 재안내·Reminder 는 뺀다."""
    for tag in re.findall(r"[\[【]([^\]】]{1,24})[\]】]", str(subject or "")[:80]):
        if not re.search(r"재안내|reminder|today|d-\d|마감|re:", tag, re.I):
            return tag.strip()
    return ""


def _title_end(subject: str, start: str) -> str:
    """제목의 '(12/7~12/8)' 에서 끝날 (YYYY-MM-DD). 행사 날짜보다 뒤이고 2주 안일 때만."""
    m = re.search(r"(\d{1,2})\s*/\s*(\d{1,2})\s*(?:\([^)]{1,3}\))?\s*[~∼]\s*(?:(\d{1,2})\s*/\s*)?(\d{1,2})", subject or "")
    if not m or len(start) < 10:
        return ""
    try:
        begin = date.fromisoformat(start[:10])
        end = date(begin.year, int(m.group(3) or m.group(1)), int(m.group(4)))
    except ValueError:
        return ""
    return end.isoformat() if 0 < (end - begin).days <= 14 else ""


def group_key(mail_ids: list[str]) -> str:
    first = sorted(str(i) for i in mail_ids)[0] if mail_ids else ""
    return "meal-" + hashlib.sha1(first.encode("utf-8")).hexdigest()[:12]


def collect(
    emails: list[dict[str, Any]],
    same_event,
    tokens_of,
    school_events: list[dict[str, Any]] | None = None,
    today: date | None = None,
    days_back: int = 14,
) -> list[dict[str, Any]]:
    """메일 목록(행사 날짜가 채워진 것)에서 밥 주는 행사를 행사마다 하나로 묶어 날짜순으로.

    same_event·tokens_of 는 web_ui._same_event·_event_tokens (캘린더의 재공지 합치기와 같은 기준).
    지난 행사는 days_back 일까지만 남긴다 (화면에서 '지난 것' 으로 흐리게).
    """
    today = today or date.today()
    groups: list[dict[str, Any]] = []
    for mail in emails:
        if not isinstance(mail, dict) or mail.get("folder") in ("sent", "draft", "trash", "spam"):
            continue
        event = str(mail.get("eventDate") or "")
        if not event:
            continue
        info = mail.get("meal") if isinstance(mail.get("meal"), dict) else meal_info(mail)
        if not info or _date_is_deadline(event, info):
            continue
        day = event[:10]
        end = str(mail.get("eventEnd") or "")[:10] or day
        try:
            if date.fromisoformat(end) < date.fromordinal(today.toordinal() - days_back):
                continue
        except ValueError:
            continue
        tokens = tokens_of(str(mail.get("subject", "")))
        # 꼬리표 안 낱말까지: '[2026 DGIST EECS&AI Student Conference & Happy Hour] 행사 및 등록' 은 꼬리표를 떼면
        # '행사·등록' 만 남아 '[EECS & AI] Student Conference & Happy Hour 현장 등록 환영' 과 안 묶였다
        wide = tokens_of(re.sub(r"[\[\]【】]", " ", str(mail.get("subject", ""))))
        title = clean_title(str(mail.get("subject", "")))
        found = next(
            (
                g for g in groups
                if g["date"] == day
                and (g["title"] == title or same_event(g["tokens"], tokens) or same_event(g["wide"], wide))
            ),
            None,
        )
        if found is None:
            groups.append({"date": day, "title": title, "tokens": set(tokens), "wide": set(wide), "mails": [(mail, info)]})
        else:
            found["mails"].append((mail, info))
            found["tokens"] |= tokens
            found["wide"] |= wide

    out: list[dict[str, Any]] = []
    for g in groups:
        # 대표 메일: 진짜 안내 메일(주간 소식 한 줄보다 자세하다), 시각까지 적힌 것, 그다음 새 메일
        # (캘린더 합치기와 같은 기준). 빈 칸은 다른 메일에서 채운다.
        mails = sorted(
            g["mails"],
            key=lambda p: (
                p[0].get("source") != "digest",
                "T" in str(p[0].get("eventDate", "")),
                str(p[0].get("date", "")),
            ),
            reverse=True,
        )
        mail, info = mails[0]
        merged = dict(info)
        signup = dict(info.get("signup") or {})
        for _m, other in mails[1:]:
            for key in ("place", "time", "endTime", "condition", "kind"):
                if not merged.get(key) and other.get(key):
                    merged[key] = other[key]
            if merged.get("menu", "").endswith(("도시락", "식사")) and not other.get("menu", "").endswith(("도시락", "식사")):
                merged["menu"] = other.get("menu") or merged["menu"]
            os_ = other.get("signup") or {}
            for key in ("url", "deadline", "board"):
                if not signup.get(key) and os_.get(key):
                    signup[key] = os_[key]
            if os_.get("how") == "link" or (os_.get("how") and signup.get("how") in (None, "", "board")):
                signup["how"] = os_["how"]
            signup["walkIn"] = bool(signup.get("walkIn") or os_.get("walkIn"))
        if signup.get("url"):
            signup["how"] = "link"
        event = str(mail.get("eventDate") or "")
        mail_ids = [str(m.get("id")) for m, _ in mails]
        item = {
            "id": group_key(mail_ids),
            "title": g["title"],
            "host": host_tag(str(mail.get("subject", ""))),
            "subject": str(mail.get("subject", "")),
            "date": g["date"],
            "time": merged.get("time", ""),
            "endTime": merged.get("endTime", ""),
            "endDate": str(mail.get("eventEnd") or "")[:10] or _title_end(str(mail.get("subject", "")), g["date"]),
            "place": merged.get("place", ""),
            "menu": merged.get("menu", ""),
            "kind": merged.get("kind", ""),
            "condition": merged.get("condition", ""),
            "sentence": merged.get("sentence", ""),
            "signup": signup,
            "mailId": str(mail.get("id")),
            "mailIds": mail_ids,
            "from": str(mail.get("fromName") or mail.get("fromEmail") or ""),
            "source": str(mail.get("source") or "mail"),
        }
        # 학교 공식 행사(공공데이터 API)와 같은 행사면 그 링크를 덧붙인다
        for ev in school_events or []:
            start, stop = str(ev.get("start", "")), str(ev.get("end", "") or ev.get("start", ""))
            if start and start <= g["date"] <= stop and same_event(tokens_of(str(ev.get("title", ""))), g["tokens"]):
                item["schoolLink"] = str(ev.get("link") or "")
                if not item["place"]:
                    item["place"] = str(ev.get("place") or "")
                break
        out.append(item)
    out.sort(key=lambda e: (e["date"], e["time"] or "99"))
    return out


def deadline_passed(item: dict[str, Any], now: datetime | None = None) -> bool:
    """'12/2 18:00' 같은 신청 마감이 지났는가. 연도는 행사 날짜에서 (12월 행사의 1월 마감 같은 해넘김은 없다고 본다)."""
    raw = str((item.get("signup") or {}).get("deadline") or "")
    m = re.match(r"(\d{1,2})/(\d{1,2})(?:\s+(\d{2}):(\d{2}))?$", raw)
    if not m:
        return False
    now = now or datetime.now()
    try:
        year = int(str(item.get("date", ""))[:4]) or now.year
        due = datetime(year, int(m.group(1)), int(m.group(2)), int(m.group(3) or 23), int(m.group(4) or 59))
    except ValueError:
        return False
    return now > due


# ===== 주간 소식 한 줄 =====
# 2026-11-30: 제14회 FRONTIER(육회비빔밥)·D-Tech(햄버거)·카카오 AI 런치박스 창업세미나는 안내 메일이 따로 오지 않고
# 포털 게시판에만 올라왔다. 메일로 오는 건 매주 월요일 '[DGIST 주간 소식]' 의 한 줄뿐이다:
#   '• [혁신창업원] (육회비빔밥 제공) 제14회 FRONTIER 「…」안내 (11/23) [학생] [교직원]'
# 게시판은 학교 로그인(SSO)이 있어야 열리므로 본문은 못 읽는다. 이 한 줄과 [학생] 게시글 주소만 쓴다.
_DIGEST_SUBJECT = re.compile(r"주간\s*소식|weekly\s+news", re.I)
_DIGEST_DATE = re.compile(r"[(（]\s*(\d{1,2})\s*/\s*(\d{1,2})(?:\s*[-~∼]\s*(?:(\d{1,2})\s*/\s*)?(\d{1,2}))?\s*[)）]")
_BOARD_MARK = "⟦{}⟧"  # ⟦주소⟧ — 글자로 풀기 전에 [학생] 링크 자리에 남겨 둔다


def is_digest(mail: dict[str, Any]) -> bool:
    return bool(_DIGEST_SUBJECT.search(str(mail.get("subject") or "")))


def _digest_lines(html_text: str, text: str) -> list[tuple[str, str]]:
    """[(한 줄, [학생] 게시글 주소)]. HTML 이 없으면 평문의 '•' 로만 나눈다 (주소 없음)."""
    urls: list[str] = []

    def keep(m: re.Match) -> str:
        # 주소는 따로 두고 번호만 남긴다. 글 전체를 html.unescape 하면 '&currentPage' 의 '&curren' 이 '¤' 로 바뀐다
        urls.append(m.group(1).replace("&amp;", "&").strip())
        return " " + _BOARD_MARK.format(len(urls) - 1) + " "

    if html_text:
        marked = re.sub(
            r"<a\b[^>]*href=[\"']([^\"']+)[\"'][^>]*>\s*\[\s*(?:학생|student)\s*\]\s*</a>",
            keep,
            html_text,
            flags=re.I,
        )
        marked = re.sub(r"<a\b[^>]*>\s*\[\s*(?:교직원|employee)\s*\]\s*</a>", " ", marked, flags=re.I)
        marked = re.sub(r"<(?:br|/tr|/p|/div)\b[^>]*>", "\n", marked, flags=re.I)
        plain = html.unescape(re.sub(r"<[^>]+>", " ", marked)).replace("\xa0", " ")
    else:
        plain = str(text or "")
    out: list[tuple[str, str]] = []
    for chunk in re.split(r"•|\n", plain):
        board = ""
        m = re.search(r"⟦(\d+)⟧", chunk)
        if m and int(m.group(1)) < len(urls):
            board = urls[int(m.group(1))]
        line = re.sub("⟦[^⟧]*⟧", " ", chunk)
        line = re.sub(r"\[\s*(?:학생|교직원|student|employee)\s*\]", " ", line)
        line = re.sub(r"\s+", " ", line).strip()
        if 8 <= len(line) <= 200:
            out.append((line, board))
    return out


def _digest_day(line: str, mail_date: str) -> tuple[str, str]:
    """'(11/23)', '(12/3-12/4)' 에서 (행사 날짜, 끝날). '(-11/24)' 는 신청 마감이라 행사 날짜가 아니다."""
    found = [m for m in _DIGEST_DATE.finditer(line) if not re.search(r"[(（]\s*[-~]", m.group(0))]
    if not found:
        return "", ""
    m = found[-1]
    try:
        sent = datetime.fromisoformat(str(mail_date)[:19]) if mail_date else datetime.now()
    except ValueError:
        sent = datetime.now()
    year = sent.year + (1 if int(m.group(1)) < sent.month - 6 else 0)  # 12월 소식에 실린 1월 행사
    try:
        start = date(year, int(m.group(1)), int(m.group(2)))
        end = date(year, int(m.group(3) or m.group(1)), int(m.group(4))) if m.group(4) else start
    except ValueError:
        return "", ""
    if end < start or (end - start).days > 14:
        end = start
    return start.isoformat(), (end.isoformat() if end != start else "")


def digest_records(mail: dict[str, Any]) -> list[dict[str, Any]]:
    """주간 소식 메일 한 통에서 밥 주는 행사 줄마다 기록 하나 (collect 가 읽는 메일 모양)."""
    out: list[dict[str, Any]] = []
    mail_id = str(mail.get("id") or "")
    for n, (line, board) in enumerate(_digest_lines(str(mail.get("bodyHtml") or ""), str(mail.get("body") or ""))):
        if not re.search(r"[가-힣]", line) or not _MEAL_WORD.search(line) or not _GIVE_WORD.search(line):
            continue
        if _NOT_MEAL.search(line) and not re.search(r"도시락|식사\s*(?:가|를|도|는)?\s*제공", line):
            continue
        day, end = _digest_day(line, str(mail.get("date") or ""))
        if not day:
            continue
        kind = _kind(line, None)
        out.append({
            "id": f"{mail_id}#d{n}",
            "folder": str(mail.get("folder") or "inbox"),
            "subject": line,
            "date": str(mail.get("date") or ""),
            "eventDate": day,
            "eventEnd": end,
            "fromName": "DGIST 주간 소식",
            "source": "digest",
            "meal": {
                "menu": _menu(line, kind),
                "kind": kind,
                "condition": _condition(line, line),
                "sentence": _tidy(line)[:140],
                "place": "",
                "time": "",
                "endTime": "",
                "signup": {"url": "", "deadline": "", "how": "board" if board else "", "walkIn": False, "board": board},
            },
        })
    return out


# ===== 기록 =====
# 메일은 MAIL_KEEP_MAX(60통)까지만 남는다. 학교 메일이 하루 열 통 남짓이라 1주일이면 밥 행사 메일이 밀려난다
# (2026-11-30 실측: 11월 받은편지함 245통 중 밥 행사 30통, 앱에 남은 것 10통). 그래서 찾은 행사는 메일과 따로
# 작은 기록(아래 모양)으로 남긴다. 화면 서버가 meal_found.json, 메일 작업의 30일 다시 훑기가 meal_scan.json 에 쓴다.
_RECORD_FIELDS = ("id", "folder", "subject", "date", "eventDate", "eventEnd", "fromName", "fromEmail", "source")


def record(mail: dict[str, Any], info: dict[str, Any], source: str = "mail") -> dict[str, Any]:
    rec = {k: mail.get(k) for k in _RECORD_FIELDS if mail.get(k) not in (None, "")}
    rec["source"] = str(mail.get("source") or source)
    rec["meal"] = info
    return rec


def records_of(emails: list[dict[str, Any]], source: str = "mail") -> list[dict[str, Any]]:
    """메일들(행사 날짜가 채워진 것) → 밥 행사 기록. 주간 소식은 줄마다 하나씩."""
    out: list[dict[str, Any]] = []
    for mail in emails:
        if not isinstance(mail, dict) or mail.get("folder") in ("sent", "draft", "trash", "spam"):
            continue
        if is_digest(mail):
            out.extend(digest_records(mail))
            continue
        if not mail.get("eventDate"):
            continue
        info = meal_info(mail)
        if info and not _date_is_deadline(str(mail["eventDate"]), info):
            out.append(record(mail, info, source))
    return out


def _date_is_deadline(event: str, info: dict[str, Any]) -> bool:
    """행사 날짜로 읽은 것이 사실 신청 마감인가. '(등록: 11/17(화) 17:59까지)' 를 행사 시각으로 읽은 메일이 있었다
    (같은 행사의 다른 메일에는 진짜 날짜 11/24 가 있다). 날짜와 시각이 마감과 똑같을 때만 그렇게 본다."""
    m = re.match(r"(\d{1,2})/(\d{1,2}) (\d{2}:\d{2})$", str((info.get("signup") or {}).get("deadline") or ""))
    return bool(m) and len(event) >= 16 and event[5:16] == f"{int(m.group(1)):02d}-{int(m.group(2)):02d}T{m.group(3)}"


def record_alive(rec: dict[str, Any], today: date | None = None, days_back: int = 14) -> bool:
    """행사가 끝나고 days_back 일이 지나면 기록을 버린다 (collect 가 보여 주는 기간과 같다)."""
    today = today or date.today()
    end = str(rec.get("eventEnd") or rec.get("eventDate") or "")[:10]
    try:
        return date.fromisoformat(end) >= date.fromordinal(today.toordinal() - days_back)
    except ValueError:
        return False


def merge_records(*groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """같은 id 는 앞 묶음의 것을 쓴다 (지금 메일 > 저장해 둔 기록 > 다시 훑은 기록)."""
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for group in groups:
        for rec in group or []:
            rid = str(rec.get("id") or "") if isinstance(rec, dict) else ""
            if rid and rid not in seen:
                seen.add(rid)
                out.append(rec)
    return out
