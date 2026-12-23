"""나의 정보 — 학생포털(my.dgist.ac.kr)에서 내 학적·수강·성적·장학·휴보강·설비 예약을 가져와 이 컴퓨터에 모아 둔다.

로그인 (2026-12-05 실측)
- 포털은 my.dgist.ac.kr → isign.dgist.ac.kr → auth.dgist.ac.kr/login/?agentId=22(학생포털) 로 로그인한다. LMS 와 같은 학교 계정.
- 학교 밖 네트워크에서 처음 보는 브라우저로 들어가면 아이디·비밀번호가 맞아도 NICE 휴대폰 본인인증
  (auth.dgist.ac.kr/login/nice/login-verification)과 2차 인증(iSIGN+ PASS, 계정에 켜 둔 사람)이 붙는다.
  그래서 뒤에서 혼자 로그인할 수는 없다. 처음 한 번은 창(login_window)을 띄워 사용자가 직접 인증한다.
  아이디·비밀번호 칸은 설정에 저장된 LMS 계정으로 미리 채운다(포털도 같은 OneID). 비밀번호를 새로 저장하지 않는다.
- 로그인이 끝나면 포털 세션 쿠키(JSESSIONID 등, 모두 '세션 쿠키')만 *.dgist.ac.kr 것으로 골라 암호화해 둔다
  (Windows DPAPI·맥 키체인, web_ui.dpapi_protect). 브라우저를 정상 종료하면 세션 쿠키가 지워져서,
  프로필만 남겨 두면 다음에 다시 로그인 화면이 나왔다(실측). 저장해 둔 쿠키를 다시 넣으면 창 없이 그대로 통했다.
- 그 뒤로는 브라우저 없이 urllib 로 포털의 조회 요청(.do, 폼 POST → JSON)을 바로 부른다. 세션이 끝나면 포털은
  JSON 대신 SSO 로 보내는 HTML 을 준다 → '다시 연결' 을 보여 준다. 앱이 떠 있는 동안 KEEPALIVE_MINUTES 마다
  가벼운 요청으로 세션이 살아 있는지 본다(학교 서버 세션이 얼마나 가는지는 state.json 의 aliveSince·diedAt 로 잰다).

모으는 것과 모으지 않는 것
- 학적 기본(이름·학번·학과·과정·학년·학적 상태·입학), 학기 목록, 학기별 수강 과목, 전체 성적·학기별 평점·영역별 학점,
  장학금 지급, 휴강·보강, 설비 예약, 시험 시간표, 해외 프로그램 이력, 졸업 시뮬레이션 기록, 인건비 지급.
- 휴대폰 번호·생년월일·계좌·주소·주민번호 같은 것은 받은 응답에서 버리고 파일에 남기지 않는다(_SENSITIVE).
  Claude 연결(claude_link 'student.info')도 이 파일만 읽으므로 그런 값은 중계 서버를 지나가지 않는다.

파일 (<데이터 폴더>/portal/)
- browser/      로그인 창의 브라우저 프로필 (본인인증을 한 '환경' 을 학교가 기억하는지 보려고 같은 프로필을 쓴다)
- session.json  암호화한 세션 쿠키·학번 (studentNo 는 요청마다 넣어야 해서 함께 둔다)
- state.json    연결 상태·마지막 가져온 시각·오류
- my_info.json  정리한 내 정보 (화면·Claude 가 읽는 것)
"""
from __future__ import annotations

import asyncio
import http.cookiejar
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable

from runtime_config import atomic_write_text

BASE = "https://my.dgist.ac.kr"
PORTAL_HOME = BASE + "/com/portal/index.do"
SESSION_LABEL = "PORTAL_SESSION"
KEEPALIVE_MINUTES = 15
AUTO_COLLECT_HOURS = 6
LOGIN_WAIT_SECONDS = 600
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/158.0.0.0 Safari/537.36 Edg/158.0.0.0")

# 응답에서 버리는 칸. 화면·Claude 에 필요 없고, 흘러 나가면 곤란한 것들
_SENSITIVE = re.compile(
    r"(_ENC$|^RNUM$|TEL|CELL|HP_?NO|BIRTH|RRN|JUMIN|BACCT|ACCT_NO|ACCNO|ADDR|ZIP|PSPT|PASSPORT|REL_PSN_NO|EMPNO|PROF_NO$|"
    r"STUD_NO$|STTS_NO$|USER_NM$|^nd$|FILE_SEQ|ATFILE|CONN_SEQ|SEQ_NO$)",
    re.I,
)

_lock = threading.RLock()
_job: dict[str, Any] = {"running": False, "kind": "", "step": "", "startedAt": None, "error": ""}
_keeper_started = False
# '연결 끊기' 세대. forget 이 올린다. 모으기·세션 확인은 시작할 때 번호를 쥐고, 끝에 세션을 다시 쓰기 전에
# 번호가 그대로인지 _lock 안에서 본다. 안 보면 요청을 기다리던 작업이 끊은 뒤에 쿠키를 되살렸다(점검 17·29번).
_generation = 0


def _gen() -> int:
    with _lock:
        return _generation


ENDED_MESSAGE = "포털 로그인이 끝났어요. 다시 연결해 주세요."


class NeedsLogin(Exception):
    """포털 세션이 없거나 끝났다. 화면은 '포털 연결' 단추를 보여 준다."""


class SessionUnreadable(NeedsLogin):
    """세션 파일은 있는데 풀지 못했다. 데이터 폴더를 다른 컴퓨터로 옮겼거나, 맥에서 키체인 허락을 아직 못 받은 때다.
    뒤엣것은 곧 풀리므로 '끝났다'(needsLogin)로 굳히지 않는다 — 굳히면 멀쩡한 로그인을 두고 본인인증을 다시 하게 된다."""


# ===== 파일 =====

def _dir(root: Path) -> Path:
    path = Path(root) / "portal"
    path.mkdir(parents=True, exist_ok=True)
    return path


def info_path(root: Path) -> Path:
    return _dir(root) / "my_info.json"


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write_json(path: Path, data: Any) -> None:
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=1))


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def read_state(root: Path) -> dict[str, Any]:
    data = _read_json(_dir(root) / "state.json", {})
    return data if isinstance(data, dict) else {}


def _update_state(root: Path, **values: Any) -> dict[str, Any]:
    with _lock:
        data = read_state(root)
        data.update(values)
        _write_json(_dir(root) / "state.json", data)
        return data


def _drop_job_error() -> None:
    """지난 작업의 오류 문구를 치운다. 화면은 job.error 를 state.lastError 보다 먼저 보여 주므로, 상태가 바뀐 뒤에도
    남아 있으면 '연결됨' 옆에 옛 키체인 안내가 떴다. 도는 작업이 있으면 그 작업이 끝나며 스스로 적는다."""
    with _lock:
        if not _job["running"]:
            _job["error"] = ""


def _mark_alive(root: Path, gen: int | None = None, **values: Any) -> None:
    """세션이 살아 있음을 남긴다. 세션 수명을 재려면 처음 산 시각(aliveSince)이 있어야 하는데, 연결 말고 다른 길
    (예전 판에서 옮겨 온 세션 등)로 들어온 세션은 그게 비어 있어 '처음 본 때'를 아래 끝으로 넣는다.
    gen 을 주면 그사이 '연결 끊기' 가 있었을 때 아무것도 남기지 않는다."""
    with _lock:
        if gen is not None and gen != _generation:
            return
        state = read_state(root)
        if not state.get("aliveSince") or state.get("needsLogin"):
            values.setdefault("aliveSince", _now())
        if state.get("unreadable"):
            values.setdefault("lastError", "")
            _drop_job_error()
        _update_state(root, connected=True, needsLogin=False, unreadable=False, lastAliveAt=_now(), **values)


def _mark_unreadable(root: Path, gen: int, message: str) -> None:
    """풀지 못함을 남긴다. 화면은 '다시 연결' 로 바뀌고, 15분마다 다시 풀어 봐서 되면 저절로 돌아온다(_mark_alive)."""
    with _lock:
        if gen == _generation and has_session(root):
            _update_state(root, connected=False, unreadable=True, lastError=message)
            _drop_job_error()


def is_connected(root: Path) -> bool:
    state = read_state(root)
    return has_session(root) and not state.get("needsLogin") and not state.get("unreadable")


def _mark_dead(root: Path, gen: int | None = None, **values: Any) -> None:
    """학교 서버가 세션을 끝냈을 때만 부른다 (사용자가 끊은 것은 수명 재기에 넣지 않는다).
    lastSessionMinutes 는 aliveSince→끝난 것을 안 때, 실제 끝은 lastAliveAt 과 diedAt 사이."""
    with _lock:
        if gen is not None and gen != _generation:
            return  # 그사이 사용자가 끊었다: 서버가 끊은 것으로 적지 않는다
        # 못 풀던 로그인이 풀렸는데 이미 끝나 있던 때: 키체인 안내를 남기지 않는다
        values = {"unreadable": False, "lastError": ENDED_MESSAGE, **values}
        _drop_job_error()
        state = read_state(root)
        if not state.get("aliveSince"):  # 이미 끝난 것으로 남겼다
            _update_state(root, connected=False, needsLogin=True, **values)
            return
        _update_state(root, connected=False, needsLogin=True, diedAt=_now(),
                      lastSessionMinutes=_minutes_since(state.get("aliveSince")), aliveSince=None, **values)


def _saved_info(root: Path) -> dict[str, Any]:
    data = _read_json(info_path(root), {})
    return data if isinstance(data, dict) else {}


def read_info(root: Path) -> dict[str, Any]:
    """모아 둔 내 정보. 화면·Claude·시간표·알림이 모두 이것으로 읽는다.

    지금 로그인한 학생의 것이 아니면 빈 dict 를 준다: 다른 학생으로 다시 연결한 직후 학적 요청이 실패하면 앞사람 파일이
    남아 있어, 앞사람 성적이 새 사람 것처럼 보였다. 로그인 창에서 학번을 못 읽었을 때('')도 누구인지 모르므로 내주지 않는다
    (한 번 모으면 학번이 적힌다). 파일은 지우지 않는다. 연결을 끊은 뒤에는 견줄 로그인이 없으므로 그대로 보여 준다."""
    info = _saved_info(root)
    if info and has_session(root):
        session = _read_json(_dir(root) / "session.json", {})
        current = str(session.get("studentNo") or "") if isinstance(session, dict) else ""
        if current != str((info.get("profile") or {}).get("studentNo") or ""):
            return {}
    return info


# ===== 세션 쿠키 =====

def _web_ui():
    import web_ui

    return web_ui


def _save_session(root: Path, cookies: list[dict[str, Any]], student_no: str, gen: int | None = None) -> bool:
    """세션 쿠키를 암호화해 둔다. gen 을 주면 그사이 '연결 끊기' 가 없었을 때만 쓴다 (썼으면 True).

    세대는 두 번 본다. 맥·리눅스의 dpapi_protect 는 암호문을 돌려주는 것이 아니라 키체인의 값을 바로 바꾸므로, 아래 _lock
    안에서만 보면 끊고 새로 로그인한 뒤에 옛 확인이 새 쿠키를 덮었다. 키체인은 묻는 창 때문에 오래 막힐 수 있어 _lock 을
    쥔 채 부르지 않는다. 그래서 첫 확인과 키체인 쓰기 사이의 아주 짧은 틈은 남는다."""
    if gen is not None and gen != _gen():
        return False
    keep = [
        {k: c.get(k) for k in ("name", "value", "domain", "path", "secure", "httpOnly")}
        for c in cookies
        if str(c.get("domain") or "").lstrip(".").endswith("dgist.ac.kr") and c.get("name") and c.get("value") is not None
    ]
    blob = _web_ui().dpapi_protect(json.dumps(keep), SESSION_LABEL)
    with _lock:
        if gen is not None and gen != _generation:
            return False
        _write_json(_dir(root) / "session.json", {"cookies": blob, "studentNo": student_no, "savedAt": _now()})
        return True


def _load_session(root: Path) -> tuple[list[dict[str, Any]], str]:
    data = _read_json(_dir(root) / "session.json", {})
    if not isinstance(data, dict) or not data.get("cookies"):
        raise NeedsLogin("포털에 아직 연결하지 않았어요.")
    raw = _web_ui().dpapi_unprotect(str(data["cookies"]))
    try:
        cookies = json.loads(raw)
    except ValueError:
        import secret_store

        if secret_store.waiting():
            raise SessionUnreadable("키체인에서 포털 로그인을 꺼내지 못했어요. 키체인 창에서 '항상 허용'을 눌러 주세요.") from None
        raise SessionUnreadable("저장한 포털 로그인을 풀지 못했어요. 다시 연결해 주세요.") from None
    if not isinstance(cookies, list) or not cookies:
        raise NeedsLogin("포털에 아직 연결하지 않았어요.")
    return cookies, str(data.get("studentNo") or "")


def has_session(root: Path) -> bool:
    return (_dir(root) / "session.json").is_file()


def forget(root: Path) -> None:
    """연결 끊기: 세션 쿠키만 지운다. 모아 둔 내 정보(my_info.json)는 남긴다.
    세대를 올려, 지금 요청을 기다리는 모으기·세션 확인이 끝나도 쿠키를 다시 쓰지 않게 한다."""
    global _generation
    with _lock:
        _generation += 1
        path = _dir(root) / "session.json"
        if path.exists():
            path.unlink()
        _update_state(root, connected=False, needsLogin=True, unreadable=False, aliveSince=None, lastError="")
        _drop_job_error()


# ===== 포털 요청 =====

class Portal:
    """저장한 쿠키로 포털 조회 요청을 보낸다. 서버가 새로 준 쿠키는 jar 에 쌓여 save 때 함께 저장된다."""

    def __init__(self, cookies: list[dict[str, Any]], student_no: str = "") -> None:
        self.jar = http.cookiejar.CookieJar()
        for c in cookies:
            domain = str(c.get("domain") or "")
            self.jar.set_cookie(http.cookiejar.Cookie(
                0, str(c["name"]), str(c.get("value") or ""), None, False, domain, True, domain.startswith("."),
                str(c.get("path") or "/"), True, bool(c.get("secure")), None, True, None, None,
                {"HttpOnly": None} if c.get("httpOnly") else {},
            ))
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        self.student_no = student_no

    def cookies(self) -> list[dict[str, Any]]:
        return [{"name": c.name, "value": c.value, "domain": c.domain, "path": c.path, "secure": c.secure,
                 "httpOnly": c.has_nonstandard_attr("HttpOnly")} for c in self.jar]

    def _open(self, path: str, form: dict[str, Any] | None) -> str:
        data = None
        headers = {"User-Agent": UA, "Referer": PORTAL_HOME, "Accept-Language": "ko-KR,ko;q=0.9"}
        if form is not None:
            data = urllib.parse.urlencode({k: "" if v is None else v for k, v in form.items()}).encode("utf-8")
            headers.update({"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                            "X-Requested-With": "XMLHttpRequest", "Accept": "application/json, text/javascript, */*"})
        req = urllib.request.Request(BASE + path, data=data, headers=headers, method="POST" if form is not None else "GET")
        with self.opener.open(req, timeout=25) as resp:
            final = resp.geturl()
            body = resp.read().decode("utf-8", errors="replace")
        if "auth.dgist.ac.kr" in final or "isign.dgist.ac.kr" in final or "/sso/business.jsp" in final:
            raise NeedsLogin(ENDED_MESSAGE)
        return body

    def post(self, path: str, form: dict[str, Any]) -> Any:
        body = self._open(path, form).strip()
        if not body:
            return {}
        if body[0] not in "{[":
            # 세션이 끝나면 200 으로 SSO 로 보내는 작은 HTML(isign.dgist.ac.kr/login.html 로 POST)을 준다 (실측 497바이트)
            if "isign.dgist.ac.kr" in body or "sso/business" in body or "sendForm" in body:
                raise NeedsLogin(ENDED_MESSAGE)
            raise ValueError(f"포털이 예상과 다른 답을 줬어요 ({path})")
        return json.loads(body)

    def find_student_no(self) -> str:
        html = self._open("/com/portal/index.do", None)
        m = re.search(r'STTS_NO\s*=\s*["\'](\d{6,12})["\']', html)
        if not m:
            raise NeedsLogin("포털 첫 화면에서 학번을 찾지 못했어요. 다시 연결해 주세요.")
        self.student_no = m.group(1)
        return self.student_no


def _grid(data: Any) -> list[dict[str, Any]]:
    """jqGrid 꼴 {"user": [...]} 또는 {"list": [...]} 의 줄들."""
    if isinstance(data, dict):
        rows = data.get("user", data.get("list", []))
        return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
    return []


def _clean(row: dict[str, Any]) -> dict[str, Any]:
    """알 수 없는 꼴의 줄: 민감한 칸·빈 칸·내부 코드(…_DCD 만 있고 이름이 따로 있는 것)를 뺀다."""
    out: dict[str, Any] = {}
    for key, value in row.items():
        if _SENSITIVE.search(key) or value in (None, "", " ") or (isinstance(value, str) and not value.strip()):
            continue
        if key.endswith(("_DCD", "_CD")) and (key + "_NM") in row:
            continue
        out[key] = value.strip() if isinstance(value, str) else value
    return out


def _pick(row: dict[str, Any], mapping: dict[str, str]) -> dict[str, Any]:
    out = {}
    for new, old in mapping.items():
        value = row.get(old)
        if isinstance(value, str):
            value = value.strip()
        if value not in (None, ""):
            out[new] = value
    return out


def _num(value: Any) -> float | None:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _ymd(value: Any) -> str:
    """'20261005' · '2026/10/05' → '2026-10-05'."""
    text = re.sub(r"\D", "", str(value or ""))
    return f"{text[:4]}-{text[4:6]}-{text[6:8]}" if len(text) >= 8 else ""


def _hm(value: Any) -> str:
    text = re.sub(r"\D", "", str(value or ""))
    return f"{text[:2]}:{text[2:4]}" if len(text) == 4 else ""


GRID = {"_search": "false", "page": "1", "sord": "asc", "pageNum": "1"}


# ===== 모으기 =====

def collect(root: Path, progress: Callable[[str], None] | None = None) -> dict[str, Any]:
    """포털에서 내 정보를 다시 모아 my_info.json 에 쓴다. 세션이 없으면 NeedsLogin."""
    say = progress or (lambda _s: None)
    gen = _gen()
    cookies, student_no = _load_session(root)
    portal = Portal(cookies, student_no)
    errors: dict[str, str] = {}
    info: dict[str, Any] = {"version": 1, "source": "my.dgist.ac.kr"}
    # 칸마다 언제 받은 값인지. 한 칸이 실패하면 지난번 값을 그 시각과 함께 남긴다 — 예전에는 빈 info 로 덮어써
    # 성적 요청 하나만 시간 초과가 나도 모아 둔 성적이 지워졌다(점검 23번).
    prev = _saved_info(root)
    prev_at = prev.get("fetchedAt") if isinstance(prev.get("fetchedAt"), dict) else {}
    fetched_at: dict[str, str] = {}
    started = _now()

    say("학적 확인")
    if not portal.student_no:
        portal.find_student_no()
    base = portal.post("/usr/impStudInfo/impBaseInfo.do", {"impSearchStudNo": portal.student_no})
    if not isinstance(base, dict) or not base.get("STUD_NO"):
        raise NeedsLogin("포털이 학적 정보를 주지 않았어요. 다시 연결해 주세요.")
    sno = str(base["STUD_NO"])
    if str((prev.get("profile") or {}).get("studentNo") or "") != sno:
        prev, prev_at = {}, {}  # 다른 학생으로 다시 연결했다: 앞사람의 옛 값을 이어 쓰지 않는다
    name = str(base.get("KOR_NM") or "")
    orgn = str(base.get("POSI_ORGN_CLSF_DCD") or "CMN12.03")
    who = {"searchStdNo": sno, "searchStdNm": name, "searchOrgn": orgn}
    info["profile"] = {
        **_pick(base, {
            "studentNo": "STUD_NO", "name": "KOR_NM", "nameEn": "ENG_NM", "department": "IMP_DEPT_NM",
            "degree": "IMP_CORS_INFO", "status": "IMP_SCHG_STAT", "admissionType": "IMP_ENTR_SELT_DCD_NM",
            "nationality": "IMP_DETA_NATI_NM", "email": "IMP_MAIL_INFO", "curriculumYear": "POSI_CURI_ADPT_YY",
        }),
        "year": int(base["PRMT_SHYR"]) if str(base.get("PRMT_SHYR") or "").isdigit() else None,
        "semesterInYear": int(base["PRMT_SHTM"]) if str(base.get("PRMT_SHTM") or "").isdigit() else None,
        "admittedOn": _ymd(base.get("ENTR_DT")),
        "graduatedOn": _ymd(base.get("IMP_GRDT_DT")) or None,
    }

    def step(key: str, label: str, fn: Callable[[], Any]) -> None:
        say(label)
        try:
            info[key] = fn()
            fetched_at[key] = started
        except NeedsLogin:
            raise
        except Exception as exc:  # 한 칸이 실패해도 나머지는 모은다
            errors[key] = str(exc)[:200]
            if key in prev:  # 지난번 값을 지우지 않는다. 학기 목록이면 아래 수강·시험도 지난 학기 목록으로 묻는다
                info[key] = prev[key]
                old = prev_at.get(key) or prev.get("updatedAt")
                if old:
                    fetched_at[key] = old

    def not_emptied(had: Any, got: Any) -> None:
        # 200 에 빈 답이 온 것. 학기·수강·성적은 한번 생기면 통째로 없어지지 않으므로, 전에 있었는데 비었으면 실패로 보고
        # 옛 값을 남긴다. 시험·휴보강·예약·장학금은 정말 빌 수 있어 보지 않는다
        if had and not got:
            raise ValueError("포털이 빈 답을 줬어요")

    # 학기 목록 (수강한 학기, 최근 것 먼저)
    def semesters() -> list[dict[str, Any]]:
        data = portal.post("/ucr/ucrqTlsnInq/selectShyyShtm.do", {**who, "pageNum": "1", "pageSize": "9999"})
        out = [{"code": r.get("CODE"), "name": r.get("NAME"), "credits": _num(r.get("APLY_PNT"))} for r in _grid(data)]
        not_emptied(any(t.get("code") for t in prev.get("semesters") or []), any(t["code"] for t in out))
        return out

    step("semesters", "학기 목록", semesters)
    terms = [t for t in info.get("semesters") or [] if t.get("code")]

    def need_terms() -> None:
        # 학기 목록을 못 받았고 지난 것도 없으면, 학기마다 묻는 칸은 '없음' 이 아니라 '못 받음' 이다
        if not terms and "semesters" in errors:
            raise ValueError("학기 목록을 받지 못해 건너뛰었어요")

    def courses() -> list[dict[str, Any]]:
        need_terms()
        out = []
        for term in terms:
            data = portal.post("/ucr/ucrqTlsnInq/list.do", {
                **who, **GRID, "searchShyyShtm": term["code"], "checkGevu": "Y", "pageSize": "99999", "rows": "99999"})
            for r in _grid(data):
                out.append({"term": term["name"], **_pick(r, {
                    "code": "SBJT_NO", "section": "CLSS_NO", "title": "SBJT_NM", "professor": "PROF_NM",
                    "category": "CPTN_DCD_NM", "area": "SBJT_L_NM", "field": "SBJT_FELD_NM", "subfield": "FELD_DETA_NM",
                    "kind": "LT_PRAC_DCD_NM", "grading": "MRKS_GV_MTHD_NM", "evaluation": "MRKS_APPR_MTHD_NM",
                    "time": "LEC_TIME", "enrolled": "TLSN_MEN"}), "credits": _num(r.get("PNT"))})
        not_emptied(prev.get("courses"), out)
        return out

    step("courses", "수강 과목", courses)

    def grades() -> dict[str, Any]:
        rows = _grid(portal.post("/ugd/ugdqMrksTotInq/list1.do", {
            **who, **GRID, "currentTabIndex": "1", "pageSize": "9999", "rows": "9999"}))
        per_term = _grid(portal.post("/ugd/ugdqMrksTotInq/list2.do", {
            "searchStdNo": sno, "searchOrgn": orgn, **GRID, "pageSize": "9999", "rows": "9999"}))
        total = portal.post("/ugd/ugdqMrksTotInq/selectSum.do", {
            "searchStdNo": sno, "searchOrgn": orgn, "pageNum": "1", "pageSize": "9999"})
        total = total if isinstance(total, dict) else {}
        old = prev.get("grades") or {}
        not_emptied(old.get("courses"), rows)
        not_emptied(old.get("terms"), per_term)
        not_emptied((old.get("summary") or {}).get("gpa") is not None, _num(total.get("GPA_AVG")) is not None)
        areas = {
            "기초필수": "BASIC_REQ_ACQ_PNT", "기초선택": "BASIC_ELE_ACQ_PNT", "심화필수": "INTSV_REQ_ACQ_PNT",
            "심화선택": "INTSV_ELE_ACQ_PNT", "전공": "MJ_ACQ_PNT", "공통": "CMN_ACQ_PNT", "선택": "CHOICE_ACQ_PNT",
            "RC": "RC_ACQ_PNT", "학점인정": "DETM_PNT", "편입인정": "TR_PNT",
        }
        return {
            "summary": {
                "gpa": _num(total.get("GPA_AVG")), "gpaScale": 4.3, "percent": _num(total.get("PCNT")),
                "attemptedCredits": _num(total.get("APLY_PNT")), "earnedCredits": _num(total.get("ACQ_PNT")),
                "creditsByArea": {k: _num(total.get(v)) for k, v in areas.items() if _num(total.get(v))},
            },
            "terms": [{"term": f"{r.get('SHYY')}/{r.get('SHTM_DCD_NM')}", "attemptedCredits": _num(r.get("APLY_PNT")),
                       "earnedCredits": _num(r.get("ACQ_PNT")), "gradedCredits": _num(r.get("GRD_ACQ_PNT")),
                       "gpa": _num(r.get("GPA_AVG")), "percent": _num(r.get("PCNT"))} for r in per_term],
            "courses": [{**_pick(r, {"term": "SHYY_SHTM", "code": "SBJT_NO", "title": "SBJT_NM", "grade": "GRD",
                                     "category": "CPTN_NM", "field": "SBJT_FELD_NM", "subfield": "FELD_DETA_NM",
                                     "retakeOf": "RETLSN_SBJT_NM"}),
                         "credits": _num(r.get("PNT")), "points": _num(r.get("GPA"))} for r in rows],
        }

    step("grades", "성적", grades)

    # 이번 학기 성적: 학교가 정한 '성적 확인 기간' 에만 열린다 (그 밖에는 빈 답). 기간은 함께 적어 둔다
    def grade_window() -> dict[str, Any]:
        need_terms()
        if not terms:
            return {}
        year, shtm = (str(terms[0]["code"]).split("/") + [""])[:2]
        data = portal.post("/sch/schUtil/getSchisYn.do", {
            "searchHOrgnClsfDcd": orgn, "searchHYy": year, "searchHShtmDcd": shtm, "searchHSchisDcd": "CMN18.UGD05"})
        data = data if isinstance(data, dict) else {}
        return {"term": data.get("LABEL"), "from": _ymd(data.get("FROM_DT")), "to": _ymd(data.get("TO_DT")),
                "openNow": data.get("VALID_YN") == "Y"}

    step("gradeWindow", "성적 확인 기간", grade_window)

    def makeups() -> list[dict[str, Any]]:
        need_terms()
        out = []
        for term in terms[:2]:
            year, shtm = (str(term["code"]).split("/") + [""])[:2]
            data = portal.post("/ucr/ucrqSkspLtInqStudt/list.do", {
                **who, **GRID, "searchYear": year, "searchTerm": shtm, "pageSize": "9999", "rows": "9999"})
            for r in _grid(data):
                out.append({**_pick(r, {"code": "SBJT_NO", "section": "CLSS_NO", "title": "SBJT_NM", "professor": "PROF_NM",
                                        "cancelledPeriod": "SKIPLT_LTTM", "makeupPeriod": "SPLT_LTTM", "note": "SPLT_CNTN"}),
                            "term": term["name"], "cancelledOn": _ymd(r.get("SKIPLT_DT")), "makeupOn": _ymd(r.get("SPLT_DT"))})
        return sorted(out, key=lambda x: x.get("cancelledOn") or "", reverse=True)

    step("makeups", "휴강·보강", makeups)

    def reservations() -> list[dict[str, Any]]:
        year = date.today().year
        data = portal.post("/cmn/cmneRsrvCfm/list.do", {
            **GRID, "pageSize": "500", "rows": "500", "searchUSE_FROM_DT": f"{year - 1}/01/01",
            "searchUSE_TO_DT": f"{year + 1}/12/31"})
        return [{**_pick(r, {"facility": "RSV_FAC_NM", "title": "TITLE", "status": "RSV_ST_NM", "note": "RSV_CNTN"}),
                 "date": _ymd(r.get("USE_FROM_DT")), "endDate": _ymd(r.get("USE_TO_DT")),
                 "start": _hm(r.get("USE_FROM_TM")), "end": _hm(r.get("USE_TO_TM")), "appliedOn": _ymd(r.get("APLY_DT"))}
                for r in _grid(data)]

    step("reservations", "설비 예약", reservations)

    # 장학금 지급현황 = 달마다 받은 학생지원경비. 칸 이름은 포털 표 머리글 그대로 (2026-12-05 실측)
    pay_items = {"급식비": "FOODFEE_AMT", "생활장학금": "LIF_SCAFEE_AMT", "학자금": "SCHEXP_AMT",
                 "RA/TA장학금": "RATA_AMT", "조교수당": "ASSTCR_AMT"}

    def scholarships() -> list[dict[str, Any]]:
        data = portal.post("/uss/ussqScafeeInq/list2.do", {"searchStdNo": sno, **GRID, "pageSize": "500", "rows": "500"})
        out = []
        for r in _grid(data):
            items = {k: _num(r.get(v)) for k, v in pay_items.items() if _num(r.get(v))}
            row = {"month": str(r.get("PAY_YYMM") or "").replace("/", "-"), "term": f"{r.get('SHYY', '')}/{r.get('SHTM', '')}",
                   "items": items, "total": _num(r.get("SUM_AMT")), "paid": _num(r.get("SUM_AMT_FL"))}
            if _num(r.get("SUM_AMT_RTN")):
                row["returned"] = _num(r.get("SUM_AMT_RTN"))
            if str(r.get("REMK") or "").strip():
                row["note"] = str(r["REMK"]).strip()
            out.append(row)
        return sorted(out, key=lambda x: x["month"], reverse=True)

    step("scholarships", "장학금", scholarships)

    def exams() -> list[dict[str, Any]]:
        need_terms()
        if not terms:
            return []
        year, shtm = (str(terms[0]["code"]).split("/") + [""])[:2]
        data = portal.post("/ute/uteqExamTmTblInq/list.do", {
            "searchOrgnClsfDcd": orgn, "searchYear": year, "searchTerm": shtm, "searchStdNo": sno, "searchStdNm": name,
            "sbjtSearchCtrlNm111": "searchSbjtNo", **GRID, "pageSize": "200", "rows": "200"})
        out = []
        for r in _grid(data):
            room = " ".join(x for x in (str(r.get("BD_NM") or "").strip(), str(r.get("LTRM_NM") or "").strip()) if x)
            out.append({**_pick(r, {"code": "SBJT_NO", "section": "CLSS_NO", "title": "SBJT_NM", "professor": "PROF_NMS",
                                    "kind": "EXAM_DCD", "period": "EXAM_LTTM", "note": "REMK"}),
                        "term": terms[0]["name"], "date": _ymd(r.get("EXAM_DT")), "room": room,
                        "weightPercent": _num(r.get("SCOR_ADPT_RATE")) or None})
        return sorted(out, key=lambda x: (x.get("date") or "", x.get("period") or ""))

    step("exams", "시험 시간표", exams)

    def global_programs() -> list[dict[str, Any]]:
        data = portal.post("/ucr/ucrqOseaPgPraticiHist/list.do", {"searchStdNo": sno, **GRID, "pageSize": "200", "rows": "200"})
        return [_clean(r) for r in _grid(data)]

    step("globalPrograms", "해외 프로그램", global_programs)

    def graduation() -> list[dict[str, Any]]:
        data = portal.post("/ugt/ugteSimulHistNew/listSimulHist.do", {
            "STUD_NO": sno, "STUD_NM": name, "CORS_DCD": base.get("POSI_CORS_DCD") or "",
            "SUST_MJ_CD": base.get("POSI_SUST_MJ_CD") or "", **GRID, "pageSize": "-1", "rows": "-1"})
        return [_clean(r) for r in _grid(data)]

    step("graduationSimulations", "졸업 시뮬레이션", graduation)

    def labor() -> list[dict[str, Any]]:
        data = portal.post("/rpf/rpfqLabcostCrcndForStu/listByStu.do", {**GRID, "pageSize": "-1", "rows": "-1"})
        return [_clean(r) for r in _grid(data)]

    step("laborPayments", "인건비 지급", labor)

    fetched_at["profile"] = started
    info["updatedAt"] = started
    info["fetchedAt"] = fetched_at
    info["errors"] = errors
    _write_json(info_path(root), info)  # 끊은 뒤라도 모은 정보는 남긴다 (끊기는 로그인만 지운다)
    if _save_session(root, portal.cookies(), sno, gen):
        _mark_alive(root, gen, lastCollectAt=info["updatedAt"], lastError="")
    return info


def check_alive(root: Path) -> bool:
    """세션이 살아 있는지 가벼운 요청 하나로 본다 (학기 목록). 끝났으면 상태에 남긴다."""
    gen = _gen()
    try:
        cookies, sno = _load_session(root)
    except NeedsLogin as exc:
        # 남기지 않으면 화면이 '연결됨' 에 머물고 자동 모으기만 조용히 멈췄다(점검 31번)
        _mark_unreadable(root, gen, str(exc))
        return False
    portal = Portal(cookies, sno)
    try:
        data = portal.post("/ucr/ucrqTlsnInq/selectShyyShtm.do",
                           {"searchStdNo": sno, "searchOrgn": "CMN12.03", "pageNum": "1", "pageSize": "9999"})
        ok = isinstance(data, dict)
    except NeedsLogin:
        _mark_dead(root, gen)
        return False
    except (urllib.error.URLError, OSError, ValueError):
        return True  # 네트워크 탓이면 세션이 끝났다고 단정하지 않는다
    if ok and _save_session(root, portal.cookies(), sno, gen):
        _mark_alive(root, gen)
    return ok


def _minutes_since(iso: Any) -> int | None:
    try:
        return int((datetime.now().astimezone() - datetime.fromisoformat(str(iso))).total_seconds() // 60)
    except (TypeError, ValueError):
        return None


# ===== 로그인 창 =====

async def _launch(playwright, profile: Path):
    """보이는 창. Windows 는 Edge, 맥·리눅스는 Chrome → Edge → Playwright 크로미움 순서."""
    import browser_setup

    channels: list[str | None] = []
    if browser_setup.system_edge() is not None:
        channels.append("msedge")
    channels += ["chrome", "msedge", None]
    last: Exception | None = None
    for channel in dict.fromkeys(channels):
        try:
            kwargs: dict[str, Any] = {"headless": False, "locale": "ko-KR", "viewport": {"width": 1100, "height": 860},
                                      "args": ["--no-first-run", "--no-default-browser-check"]}
            if channel:
                kwargs["channel"] = channel
            return await playwright.chromium.launch_persistent_context(str(profile), **kwargs)
        except Exception as exc:  # 그 브라우저가 없으면 다음
            last = exc
    raise RuntimeError("로그인 창을 띄울 브라우저를 찾지 못했어요. Chrome 이나 Edge 를 설치해 주세요.") from last


async def _login(root: Path, login_id: str, password: str, say: Callable[[str], None]) -> str:
    from playwright.async_api import async_playwright

    profile = _dir(root) / "browser"
    profile.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as p:
        ctx = await _launch(p, profile)
        try:
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            await page.goto(BASE + "/", wait_until="commit", timeout=45000)
            try:
                await page.wait_for_selector("#loginID", timeout=20000)
            except Exception:
                pass
            if login_id and await page.locator("#loginID").count():
                await page.fill("#loginID", login_id)
                if password:
                    await page.fill("#password", password)
                    await page.click("button:has-text('로그인') >> nth=0")
            say("창에서 본인인증·2차 인증을 마쳐 주세요")
            deadline = time.monotonic() + LOGIN_WAIT_SECONDS
            while time.monotonic() < deadline:
                if page.is_closed():
                    raise RuntimeError("로그인 창을 닫아서 연결을 그만뒀어요.")
                if page.url.startswith(PORTAL_HOME):
                    break
                await asyncio.sleep(1)
            else:
                raise RuntimeError("10분 안에 로그인을 마치지 않아 창을 닫았어요. 다시 연결해 주세요.")
            say("로그인 확인")
            student_no = ""
            for _ in range(20):
                try:
                    m = re.search(r'STTS_NO\s*=\s*["\'](\d{6,12})["\']', await page.content())
                except Exception:
                    m = None
                if m:
                    student_no = m.group(1)
                    break
                await asyncio.sleep(1)
            _save_session(root, await ctx.cookies(), student_no)
            return student_no
        finally:
            try:
                await ctx.close()
            except Exception:
                pass


# ===== 화면에서 부르는 일 =====

def job_status() -> dict[str, Any]:
    with _lock:
        return dict(_job)


def _run(kind: str, root: Path, work: Callable[[Callable[[str], None]], None]) -> tuple[bool, str]:
    with _lock:
        if _job["running"]:
            return False, "이미 포털에서 가져오는 중이에요."
        _job.update(running=True, kind=kind, step="", startedAt=_now(), error="")
        gen = _generation

    def say(text: str) -> None:
        with _lock:
            _job["step"] = text

    def body() -> None:
        try:
            work(say)
        except SessionUnreadable as exc:  # 서버가 끊은 것이 아니라 세션 수명 기록에 넣지 않는다
            _mark_unreadable(root, gen, str(exc))
            with _lock:
                _job["error"] = str(exc)
        except NeedsLogin as exc:
            if kind == "refresh":  # 모으다가 세션이 끝난 것 (연결 중 창을 닫은 것은 수명과 상관없음)
                _mark_dead(root, gen, lastError=str(exc))
            else:
                with _lock:
                    if gen == _generation:
                        _update_state(root, connected=False, needsLogin=True, lastError=str(exc))
            with _lock:
                _job["error"] = str(exc)
        except Exception as exc:
            _update_state(root, lastError=str(exc)[:300])
            with _lock:
                _job["error"] = str(exc)[:300]
        finally:
            with _lock:
                _job.update(running=False, step="")

    threading.Thread(target=body, name=f"portal-{kind}", daemon=True).start()
    return True, "시작했어요."


def start_connect(root: Path, login_id: str, password: str) -> tuple[bool, str]:
    """로그인 창을 띄우고, 로그인되면 바로 모은다."""

    def work(say: Callable[[str], None]) -> None:
        say("로그인 창 여는 중")
        asyncio.run(_login(root, login_id, password, say))
        _update_state(root, connected=True, needsLogin=False, unreadable=False, aliveSince=_now(), lastAliveAt=_now(), lastError="",
                      connectedAt=_now())
        collect(root, say)

    return _run("connect", root, work)


def start_refresh(root: Path) -> tuple[bool, str]:
    if not has_session(root):
        return False, "먼저 포털에 연결해 주세요."
    return _run("refresh", root, lambda say: collect(root, say))


def overview(root: Path) -> dict[str, Any]:
    """화면용: 모아 둔 정보 + 연결 상태 + 지금 하는 일."""
    state = read_state(root)
    return {
        "ok": True,
        "connected": is_connected(root),
        "hasSession": has_session(root),
        "state": {k: state.get(k) for k in ("lastCollectAt", "lastAliveAt", "aliveSince", "diedAt", "lastError",
                                             "lastSessionMinutes", "connectedAt")},
        "job": job_status(),
        "info": read_info(root),
    }


# ===== 앱이 떠 있는 동안 =====

def _collect_due(root: Path) -> bool:
    """다시 모을 때인가. 보여 줄 것이 없으면(다른 학생으로 바꾼 직후 실패 등) 6시간을 기다리지 않는다."""
    age = _minutes_since(read_state(root).get("lastCollectAt"))
    return age is None or age >= AUTO_COLLECT_HOURS * 60 or not read_info(root)


def start_keeper(root_of: Callable[[], Path | None]) -> None:
    """KEEPALIVE_MINUTES 마다 세션을 보고, AUTO_COLLECT_HOURS 가 지났으면 다시 모은다. 연결 안 한 사람은 아무 요청도 안 한다."""
    global _keeper_started
    with _lock:
        if _keeper_started:
            return
        _keeper_started = True

    def loop() -> None:
        time.sleep(90)  # 켜자마자 몰리는 일(첫 화면·동기화)과 겹치지 않게
        while True:
            try:
                root = root_of()
                if root is not None and has_session(root) and not read_state(root).get("needsLogin") \
                        and not job_status()["running"]:
                    if check_alive(root):
                        if _collect_due(root):
                            start_refresh(root)
            except Exception:
                pass
            time.sleep(KEEPALIVE_MINUTES * 60)

    threading.Thread(target=loop, name="portal-keeper", daemon=True).start()


# ===== Claude 연결 (claude_link 'student.info') =====

SECTIONS = ("profile", "semesters", "courses", "grades", "gradeWindow", "makeups", "reservations", "scholarships",
            "exams", "globalPrograms", "graduationSimulations", "laborPayments")


def for_claude(root: Path, sections: list[str] | None = None, term: str = "") -> dict[str, Any]:
    info = read_info(root)
    if not info:
        return {"connected": False, "message": "Not collected yet. Ask the user to open Daling > 나의 정보 and connect the student portal."}
    want = [s for s in (sections or SECTIONS) if s in SECTIONS]
    out: dict[str, Any] = {"updatedAt": info.get("updatedAt"), "connected": is_connected(root)}
    # 이번에 못 받아 지난번 값을 남긴 칸: 언제 받은 값인지 함께 준다 (점검 23번)
    fetched = info.get("fetchedAt") if isinstance(info.get("fetchedAt"), dict) else {}
    older = {k: fetched[k] for k in want if k in (info.get("errors") or {}) and fetched.get(k)}
    if older:
        out["olderSections"] = older
    for key in want:
        value = info.get(key)
        if term and isinstance(value, list):
            # 학기가 붙은 기록(수강·시험·휴보강·장학)만 거른다. 학기 목록·예약처럼 학기 칸이 없는 것은 그대로
            value = [v for v in value if not isinstance(v, dict) or "term" not in v or term in str(v["term"])]
        if term and key == "grades" and isinstance(value, dict):
            value = {**value, "courses": [c for c in value.get("courses", []) if term in str(c.get("term", ""))],
                     "terms": [t for t in value.get("terms", []) if term in str(t.get("term", ""))]}
        out[key] = value
    return out
