"""학생포털의 수강 과목(student_portal 이 모은 my_info.json)을 시간표·강의 화면의 기준으로 쓴다.

LMS 에는 수강신청을 바꾸기 전 과목도 그대로 남는다. 예전에는 받은 자료가 많은 쪽을 '지금 듣는 과목' 으로 짐작했다
(web_ui.lms_timetable_plan). 포털의 수강 목록은 학교가 정한 답이라, 있으면 이쪽을 따른다.

여기에는 파일·네트워크가 없다. 모은 정보(dict)를 받아 견줄 모양으로 바꾸기만 한다.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any

DAYS = "월화수목금토"
# '화5A-6B(E7 - L21)' : 요일 + 시작 교시 - 끝 교시 (강의실). 한 교시짜리는 '-끝' 이 없을 수 있다
_SLOT_RE = re.compile(r"([월화수목금토])\s*(\d{1,2})([AB])\s*(?:[-~]\s*(\d{1,2})([AB]))?\s*(?:\(([^()]*(?:\([^()]*\)[^()]*)*)\))?")


def _clock(period: str, half: str, end: bool = False) -> str:
    """교시 → 시각. 1A=09:00, 1B=09:30 이고 한 칸이 30분이다(끝 교시는 그 칸이 끝나는 시각)."""
    minutes = (8 + int(period)) * 60 + (30 if half == "B" else 0) + (30 if end else 0)
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def parse_time(text: str) -> list[dict[str, Any]]:
    """'화5A-6B(E7 - L21), 목5A-6B(E7 - L21)' → [{day, start, end, room}]"""
    out = []
    for day, p1, h1, p2, h2, room in _SLOT_RE.findall(str(text or "")):
        out.append({"day": DAYS.index(day), "start": _clock(p1, h1), "end": _clock(p2 or p1, h2 or h1, end=True),
                    "room": room.strip()})
    return out


def term_key(name: str) -> str:
    """'2026/2학기' → '2026_2' (LMS 과목 이름의 학기 꼴, web_ui.course_meta)."""
    year, _, rest = str(name or "").partition("/")
    return f"{year.strip()}_{rest.replace('학기', '').strip()}" if rest else ""


def term_order(term: str) -> tuple[int, int]:
    """학기 차례: 1학기 < 여름 < 2학기 < 겨울. 모르는 꼴은 맨 앞."""
    year, _, rest = str(term or "").partition("_")
    if not year.isdigit():
        return (0, 0)
    return (int(year), {"1": 1, "여름": 2, "2": 3, "겨울": 4}.get(rest, 0))


def _settled(term: str, collected: datetime) -> bool:
    """그때 모은 수강 목록을 믿어도 되나: 개강 뒤 한 달이 지나(수강신청 변경이 끝난 뒤) 모았어야 한다."""
    year, rest = term_order(term)
    month = {1: 3, 2: 6, 3: 9, 4: 12}.get(rest)
    return bool(year and month and collected >= datetime(year, month, 1) + timedelta(days=30))


def by_term(info: dict[str, Any], now: datetime | None = None) -> dict[str, list[dict[str, Any]]]:
    """학기 → 수강 과목. 믿을 수 없는 학기는 뺀다(빈 dict 면 예전처럼 LMS 로 짐작한다).

    포털 로그인은 며칠이면 끊긴다(2026-12-07 한 번 잰 값: 28~53시간 사이). 수강신청 변경 기간에 끊긴 채로 옛 목록을 기준 삼으면
    막 넣은 과목을 '안 듣는 과목' 으로 내리게 되므로, 변경 기간 안에 모은 것은 일주일까지만 믿는다.
    """
    # 수강 칸을 받은 시각. 모으기에서 이 칸만 실패하면 지난번 목록이 남으므로 전체 updatedAt 이 아니라 이 칸의 시각을 본다
    fetched = info.get("fetchedAt") if isinstance(info.get("fetchedAt"), dict) else {}
    try:
        collected = datetime.fromisoformat(str(fetched.get("courses") or info.get("updatedAt") or "")).replace(tzinfo=None)
    except (ValueError, AttributeError):
        return {}
    now = now or datetime.now()
    fresh = now - collected <= timedelta(days=7)
    out: dict[str, list[dict[str, Any]]] = {}
    for course in info.get("courses") or []:
        term = term_key(course.get("term", "")) if isinstance(course, dict) else ""
        if not term or not str(course.get("title") or "").strip() or not (fresh or _settled(term, collected)):
            continue
        credits = course.get("credits")
        out.setdefault(term, []).append({
            "title": str(course["title"]).strip(),
            "courseNo": str(course.get("code") or "").strip(),
            "section": str(course.get("section") or "").strip(),
            "professor": str(course.get("professor") or "").strip(),
            "credit": "" if credits is None else str(float(credits)),
            "slots": parse_time(course.get("time", "")),
        })
    return out
