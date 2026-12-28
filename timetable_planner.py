"""후보 시간표 추천 (대시보드 '시간표 짜 보기').

개설과목 목록과 조건(희망 전공·꼭 들을 과목·아침 제외·공강 요일·학점 한도)을 받아 겹치지 않는 시간표를 여러 개 짠다.
네트워크·파일을 쓰지 않는 순수 계산이라 체험 모드에서도 그대로 돈다. 저장과 API 는 web_ui 의 timetable_plans 절.

왜 AI 가 아니라 계산인가: 시간이 겹치지 않고 학점 한도를 넘지 않는 것은 '맞다/틀리다' 가 분명하다. 계산하면 늘 맞고 빠르다.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

# 학부 개설과목의 dept 는 모두 '기초학부' 라 전공을 알 수 없다. 과목번호 앞글자로 가린다(2026-2·2027-1 목록 실측).
MAJORS = {
    "PHY": "물리학", "CHEM": "화학", "LS": "생명과학", "BR": "뇌과학", "MECH": "기계공학", "MSE": "재료공학",
    "EE": "전자공학", "CSE": "컴퓨터공학", "CE": "화학공학", "SM": "반도체공학",
}
BASIC = {"BS", "BE", "SE", "GC"}       # 기초과학·공학·영어
LIBERAL = {"HSS", "HL", "TP", "ENT"}   # 인문사회·융합·기업가정신
# URP·Thesis·인턴십은 분반이 교수마다 있고(2027-1 학부 538개 중 300개 남짓) 시간도 토요일 자리표시라 저절로 넣지 않는다.
# 꼭 들을 과목으로 고르면 넣는다.

MAX_PLANS = 6
BEAM = 90
STEP = 5  # 분


def _minutes(hhmm: Any) -> int:
    hour, _, minute = str(hhmm or "").partition(":")
    return int(hour) * 60 + int(minute or 0)


def _credit(value: Any) -> float:
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return 0.0


def prefix_of(course_no: Any) -> str:
    return re.match(r"[A-Za-z]*", str(course_no or "").strip()).group().upper()


def title_key(title: Any) -> str:
    """같은 과목인지 보는 이름. '비교역사학 - 영어강의'(HL101·HSS108)처럼 번호만 다른 같은 과목을 두 번 넣지 않게."""
    text = unicodedata.normalize("NFKC", str(title or ""))
    text = re.sub(r"\s*-\s*영어강의.*$", "", text)
    text = re.sub(r"\((?:이|공|반|[\s.,])+\)", "", text)  # (이,공) 은 이학·공학 표시
    return re.sub(r"\s+", "", text).lower()


def no_key(course_no: Any) -> str:
    """과목번호 비교용. 개정되면 끝에 글자가 붙는다(BS103 → BS103a)."""
    return re.sub(r"[a-z]$", "", str(course_no or "").strip().lower())


def major_of(course: dict[str, Any], undergraduate: bool = True) -> str:
    if undergraduate:
        prefix = prefix_of(course.get("courseNo"))
        return prefix if prefix in MAJORS else ""
    return str(course.get("dept", "")).strip()


def major_options(courses: list[dict[str, Any]], undergraduate: bool = True) -> list[dict[str, Any]]:
    """이 학기에 시간이 정해진 과목이 있는 전공들."""
    count: dict[str, set[str]] = {}
    for course in courses:
        key = major_of(course, undergraduate)
        if key and course.get("slots"):
            count.setdefault(key, set()).add(str(course.get("courseNo")))
    order = list(MAJORS)
    keys = sorted(count, key=lambda k: (order.index(k) if k in order else 99, k))
    return [{"key": k, "label": MAJORS.get(k, k) if undergraduate else k, "count": len(count[k])} for k in keys]


def _mask(slots: list[dict[str, Any]]) -> int:
    mask = 0
    for slot in slots:
        start, end = _minutes(slot["start"]) // STEP, -(-_minutes(slot["end"]) // STEP)
        if end > start:
            mask |= ((1 << (end - start)) - 1) << (int(slot["day"]) * (1440 // STEP) + start)
    return mask


def summarize(slots: list[dict[str, Any]]) -> dict[str, Any]:
    """시간표 하나의 모양: 수업 있는 날, 평일 공강, 첫 수업, 수업 사이 빈 시간(분), 가장 긴 날(분)."""
    days: dict[int, list[tuple[int, int]]] = {}
    for slot in slots:
        days.setdefault(int(slot["day"]), []).append((_minutes(slot["start"]), _minutes(slot["end"])))
    gap = longest = 0
    for items in days.values():
        items.sort()
        longest = max(longest, sum(end - start for start, end in items))
        reach = items[0][1]
        for start, end in items[1:]:
            gap += max(0, start - reach)
            reach = max(reach, end)
    first = min((items[0][0] for items in days.values()), default=0)
    last = max((end for items in days.values() for _s, end in items), default=0)
    clock = lambda value: f"{value // 60:02d}:{value % 60:02d}"  # noqa: E731
    return {"days": sorted(days), "freeDays": [d for d in range(5) if d not in days], "first": clock(first) if days else "",
            "last": clock(last) if days else "", "gapMinutes": gap, "longestMinutes": longest}


def read_conditions(payload: dict[str, Any]) -> dict[str, Any]:
    """화면이 보낸 조건을 검사해 쓸 모양으로. 잘못됐으면 ValueError."""
    def texts(key: str, limit: int = 60) -> list[str]:
        value = payload.get(key)
        return list(dict.fromkeys(str(v).strip()[:80] for v in value if str(v).strip()))[:limit] if isinstance(value, list) else []

    def clock(key: str) -> str:
        value = str(payload.get(key) or "").strip()
        if value and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", value):
            raise ValueError("시간 조건이 올바르지 않습니다.")
        return value

    def number(key: str, default: float) -> float:
        value = payload.get(key)
        if value in (None, ""):
            return default
        try:
            result = float(value)
        except (TypeError, ValueError):
            raise ValueError("학점을 숫자로 넣어 주세요.")
        if not 0 <= result <= 40:  # NaN 도 여기서 걸린다
            raise ValueError("학점은 0에서 40 사이로 넣어 주세요.")
        return result

    low, high = number("minCredit", 0), number("maxCredit", 18)
    if high <= 0:
        raise ValueError("최대 학점을 넣어 주세요.")
    if low > high:
        raise ValueError("최소 학점이 최대 학점보다 커요.")
    must = payload.get("must") if isinstance(payload.get("must"), list) else []
    picked: dict[str, dict[str, str]] = {}
    for item in must[:20]:
        item = item if isinstance(item, dict) else {"courseNo": item}
        no = str(item.get("courseNo") or "").strip()[:20]
        if no:
            picked[no] = {"courseNo": no, "section": str(item.get("section") or "").strip()[:8],
                          "title": str(item.get("title") or "").strip()[:80]}
    off = payload.get("offDays") if isinstance(payload.get("offDays"), list) else []
    prefer = str(payload.get("prefer") or "")
    return {
        "majors": texts("majors", 12), "must": list(picked.values()), "exclude": texts("exclude"),
        "notBefore": clock("notBefore"), "notAfter": clock("notAfter"), "lunch": bool(payload.get("lunch")),
        "offDays": sorted({int(d) for d in off if str(d) in {"0", "1", "2", "3", "4"}}),
        "minCredit": low, "maxCredit": high,
        "liberal": bool(payload.get("liberal", True)), "basic": bool(payload.get("basic", False)),
        "skipTaken": bool(payload.get("skipTaken", True)),
        "prefer": prefer if prefer in {"days", "gaps", "spread"} else "",
    }


def _breaks(slots: list[dict[str, Any]], cond: dict[str, Any]) -> list[str]:
    """이 분반이 어기는 시간 조건."""
    out = []
    if cond["notBefore"] and any(s["start"] < cond["notBefore"] for s in slots):
        out.append("early")
    if cond["notAfter"] and any(s["end"] > cond["notAfter"] for s in slots):
        out.append("late")
    if any(int(s["day"]) in cond["offDays"] for s in slots):
        out.append("offDay")
    if cond["lunch"] and any(s["start"] < "13:00" and s["end"] > "12:00" for s in slots):
        out.append("lunch")
    return out


def _shape_cost(slots: list[dict[str, Any]], prefer: str) -> float:
    info = summarize(slots)
    days, gaps, spread = {"days": (5.0, 0.6, 0.0), "gaps": (1.0, 2.2, 0.0), "spread": (0.0, 0.8, 2.5)}.get(prefer, (1.8, 1.0, 0.8))
    return len(info["days"]) * days + info["gapMinutes"] / 60 * gaps + max(0, info["longestMinutes"] - 300) / 60 * spread


def recommend(courses: list[dict[str, Any]], cond: dict[str, Any], *, taken: set[str] | None = None,
              year: int = 0, undergraduate: bool = True, limit: int = MAX_PLANS) -> dict[str, Any]:
    """조건에 맞는 시간표를 좋은 것부터. cond 는 read_conditions 의 결과.

    taken: 이미 들은 과목의 번호(no_key)와 이름(title_key). year: 학년(0 이면 모름) — 과목번호 백의 자리와 가까운 것을 먼저.
    꼭 들을 과목은 조건보다 앞선다: 조건에 맞는 분반이 있으면 그것을, 없으면 어기는 채로 넣고 broken 으로 알린다.
    """
    taken = taken or set()
    groups: dict[str, list[dict[str, Any]]] = {}
    for course in courses:
        slots = [s for s in course.get("slots") or [] if 0 <= int(s.get("day", -1)) <= 5]
        no = str(course.get("courseNo", "")).strip()
        if not no or not slots:
            continue
        groups.setdefault(no, []).append({
            "course": course, "no": no, "name": title_key(course.get("title")), "slots": slots, "mask": _mask(slots),
            "credit": _credit(course.get("credit")), "breaks": _breaks(slots, cond), "value": 0.0})

    problems: list[dict[str, Any]] = []
    musts: list[list[dict[str, Any]]] = []
    for want in cond["must"]:
        options = groups.get(want["courseNo"], [])
        if want["section"]:
            options = [o for o in options if str(o["course"].get("section")) == want["section"]]
        if not options:
            problems.append({"kind": "missing", "titles": [want["title"] or want["courseNo"]]})
            continue
        musts.append(options)
    if problems:
        return {"plans": [], "problems": problems, "skippedTaken": 0}
    need = sum(min(o["credit"] for o in options) for options in musts)
    if need > cond["maxCredit"]:
        return {"plans": [], "problems": [{"kind": "credit", "need": need, "max": cond["maxCredit"]}], "skippedTaken": 0}

    # 1) 꼭 들을 과목의 분반 조합. 과목마다 좋은 것만 남기며 늘린다
    # 상태: (어긴 수, 비용, mask, 학점, 고른 것들)
    states: list[tuple[int, float, int, float, tuple[dict[str, Any], ...]]] = [(0, 0.0, 0, 0.0, ())]
    for options in sorted(musts, key=len):
        grown = []
        for broken, _cost, mask, credit, chosen in states:
            for o in options:
                if mask & o["mask"] or any(o["name"] == c["name"] for c in chosen):
                    continue
                picked = chosen + (o,)
                slots = [s for c in picked for s in c["slots"]]
                grown.append((broken + len(o["breaks"]), _shape_cost(slots, cond["prefer"]), mask | o["mask"], credit + o["credit"], picked))
        grown.sort(key=lambda s: (s[0], s[1]))
        states = grown[:600]  # 분반이 많은 과목 여럿이면 조합이 수만 개가 된다
        if not states:
            break
    if not states:
        pairs = []
        for i, a in enumerate(musts):
            for b in musts[i + 1:]:
                if all(x["mask"] & y["mask"] or x["name"] == y["name"] for x in a for y in b):
                    pairs.append({"kind": "clash", "titles": [str(a[0]["course"].get("title")), str(b[0]["course"].get("title"))]})
        return {"plans": [], "problems": pairs or [{"kind": "clash", "titles": [str(m[0]["course"].get("title")) for m in musts]}], "skippedTaken": 0}
    least = states[0][0]
    states = [s for s in states if s[0] == least][:60]

    # 2) 남는 학점을 채울 과목
    excluded = {no_key(x) for x in cond["exclude"]}
    must_nos = {o["no"] for options in musts for o in options}
    pool: list[dict[str, Any]] = []
    skipped_taken: set[str] = set()
    for no, options in groups.items():
        if no in must_nos or no_key(no) in excluded:
            continue
        prefix, major = prefix_of(no), major_of(options[0]["course"], undergraduate)
        if major and major in cond["majors"]:
            value = 9.0
        elif undergraduate and cond["basic"] and prefix in BASIC:
            value = 4.0
        elif undergraduate and cond["liberal"] and prefix in LIBERAL:
            value = 3.0
        else:
            continue
        if cond["skipTaken"] and (no_key(no) in taken or options[0]["name"] in taken):
            skipped_taken.add(no)
            continue
        level = re.search(r"\d", no)
        if undergraduate and year and major and level:  # 학년보다 높은 과목은 앞 과목을 안 들었을 수 있어 더 뒤로
            ahead = int(level.group()) - min(year, 4)
            value -= 2.8 * ahead if ahead > 0 else -1.2 * ahead
        for o in options:
            if o["credit"] > 0 and not o["breaks"]:
                pool.append({**o, "value": max(0.5, value) * o["credit"] / 3})
    # 요일·시각이 똑같은 분반은 하나만 견준다(교수만 다름). 나머지는 sections 로 알려 준다
    same: dict[tuple[str, int], dict[str, Any]] = {}
    for o in pool:
        same.setdefault((o["no"], o["mask"]), o)
    pool = list(same.values())
    beam = BEAM if len(pool) <= 60 else 50  # 전공을 여럿 고르면 후보가 많아 느려진다(전부 고르면 3.9초 → 폭을 줄임)

    # 3) 하나씩 더하며 좋은 상태만 남긴다(beam). 중간 상태도 모두 후보다
    def score(credit: float, chosen: tuple[dict[str, Any], ...]) -> float:
        extra = [c for c in chosen if c["no"] not in must_nos]
        liberal = sum(1 for c in extra if prefix_of(c["no"]) in LIBERAL) if undergraduate else 0
        total = sum(c["value"] for c in extra) - max(0, liberal - 2) * 3.0  # 교양만 줄줄이 담기지 않게
        total += credit * 0.8 - max(0.0, cond["minCredit"] - credit) * 6
        return total - _shape_cost([s for c in chosen for s in c["slots"]], cond["prefer"])

    frontier = [(score(credit, chosen), mask, credit, chosen) for _b, _c, mask, credit, chosen in states]
    seen: dict[frozenset, tuple[float, int, float, tuple[dict[str, Any], ...]]] = {}
    keep = lambda s: seen.setdefault(frozenset((c["no"], c["mask"]) for c in s[3]), s)  # noqa: E731
    for state in frontier:
        if state[3]:
            keep(state)
    for _ in range(12):
        grown: dict[frozenset, tuple[float, int, float, tuple[dict[str, Any], ...]]] = {}
        for _s, mask, credit, chosen in frontier:
            for o in pool:
                if mask & o["mask"] or credit + o["credit"] > cond["maxCredit"] + 1e-9:
                    continue
                if any(o["no"] == c["no"] or o["name"] == c["name"] for c in chosen):
                    continue
                picked = chosen + (o,)
                key = frozenset((c["no"], c["mask"]) for c in picked)
                if key not in grown and key not in seen:
                    grown[key] = (score(credit + o["credit"], picked), mask | o["mask"], credit + o["credit"], picked)
        if not grown:
            break
        frontier = sorted(grown.values(), key=lambda s: -s[0])[:beam]
        for state in frontier:
            keep(state)

    ranked = sorted(seen.values(), key=lambda s: -s[0])
    enough = [s for s in ranked if s[2] >= cond["minCredit"]]
    short = not enough
    ranked = enough or ranked
    if ranked:  # 최소 학점을 안 정했을 때 6학점짜리 안이 '다르다' 는 까닭만으로 끼지 않게
        ranked = [s for s in ranked if s[2] >= ranked[0][2] - 3]

    # 4) 비슷한 것만 줄줄이 나오지 않게 고른다: 이미 고른 것과 과목·시간이 많이 겹치면 뒤로
    picked_plans: list[tuple[float, int, float, tuple[dict[str, Any], ...]]] = []
    ranked = ranked[:400]
    while ranked and len(picked_plans) < limit:
        def fresh(state):
            nos = {c["no"] for c in state[3]}
            slots = {(c["no"], c["mask"]) for c in state[3]}
            close = max((0.7 * len(nos & {c["no"] for c in p[3]}) + 0.3 * len(slots & {(c["no"], c["mask"]) for c in p[3]}))
                        / max(1, len(nos)) for p in picked_plans) if picked_plans else 0
            return state[0] - 24 * close
        best = max(ranked, key=fresh)
        ranked.remove(best)
        picked_plans.append(best)

    plans = []
    for _score, _mask_value, credit, chosen in picked_plans:
        slots = [s for c in chosen for s in c["slots"]]
        rows = []
        for c in chosen:
            others = [str(o["course"].get("section", "")) for o in groups[c["no"]] if o["mask"] == c["mask"] and o["course"] is not c["course"]]
            rows.append({**c["course"], "slots": c["slots"], "must": c["no"] in must_nos,
                         "major": major_of(c["course"], undergraduate) in cond["majors"], "broken": c["breaks"], "sameTime": others})
        plans.append({"courses": rows, "credit": credit, "majorCredit": sum(_credit(r["credit"]) for r in rows if r["major"]),
                      **summarize(slots)})
    if not plans:
        problems.append({"kind": "empty"})
    elif short:
        problems.append({"kind": "short", "best": max(p["credit"] for p in plans), "min": cond["minCredit"]})
    return {"plans": plans, "problems": problems, "skippedTaken": len(skipped_taken)}
