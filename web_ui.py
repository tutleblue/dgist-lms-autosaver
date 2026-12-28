"""Local web dashboard for DGIST LMS AutoSaver.

Run with:
    python web_ui.py
"""
from __future__ import annotations

import ast
import gzip
import hashlib
import html
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import unicodedata
import webbrowser
from dataclasses import dataclass
from http.cookies import SimpleCookie
from datetime import date, datetime
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
import urllib.request
from urllib.parse import parse_qs, quote, urlencode, urlparse

import demo_mode
import autostart
import background_sync
import secret_store


def _bundle_root() -> Path:
    """소스로 돌 때와 EXE로 묶였을 때 모두 맞는 '앱 파일이 있는 곳'.

    PyInstaller 로 묶으면 화면 파일이 exe 옆 _internal 폴더로 들어가고
    __file__ 은 그 안을 가리키지 않는다. sys._MEIPASS 를 봐야 한다.
    """
    base = getattr(sys, "_MEIPASS", None)
    if base:
        return Path(base)
    return Path(__file__).resolve().parent


PROJECT_ROOT = _bundle_root()
WEB_ROOT = PROJECT_ROOT / "web"
# 작업 프로세스(runtime_config)와 같은 규칙이어야 한다. 예전엔 여기에 따로 적혀 있었다
from runtime_config import default_data_root  # noqa: E402

DEFAULT_AUTOSAVER_ROOT = default_data_root()
AUTOSAVER_ROOT = Path(os.environ.get("AUTOSAVER_ROOT", str(DEFAULT_AUTOSAVER_ROOT)))
USERS_ROOT = Path(os.environ.get("AUTOSAVER_USERS_ROOT", str(AUTOSAVER_ROOT / "users")))
MULTI_USER_MODE = os.environ.get("AUTOSAVER_MULTI_USER", "0").lower() in {"1", "true", "yes", "on"}
DEFAULT_DOWNLOAD_PATH = AUTOSAVER_ROOT / "downloads"
CONFIG_PATH = PROJECT_ROOT / "config.py"
DRIVE_CREDENTIALS_PATH = Path(
    os.environ.get("AUTOSAVER_GOOGLE_CLIENT_SECRETS", str(AUTOSAVER_ROOT / "credentials.json"))
)
GOOGLE_OAUTH_PENDING_PATH = AUTOSAVER_ROOT / "oauth_pending.json"
FALLBACK_COURSE_MAP = PROJECT_ROOT / "file_course_map.json"
from runtime_config import GOOGLE_SCOPES as _GOOGLE_SCOPES
from runtime_config import GOOGLE_DRIVE_READ_SCOPE, GOOGLE_DRIVE_SCOPE, calendar_scope_granted
from runtime_config import atomic_write_text

GOOGLE_OAUTH_SCOPE = _GOOGLE_SCOPES[0]
# Drive 업로드 + 캘린더 동기화를 함께 사용하므로 두 권한을 같이 요청한다.
GOOGLE_OAUTH_SCOPES = list(_GOOGLE_SCOPES)
GOOGLE_OAUTH_FALLBACK_REDIRECT_URI = "http://127.0.0.1:8765/oauth2callback"
SESSION_COOKIE = "autosaver_sid"


def detect_public_base_url() -> str:
    explicit = os.environ.get("AUTOSAVER_PUBLIC_BASE_URL", "").strip()
    if explicit:
        return explicit.rstrip("/")

    render_url = os.environ.get("RENDER_EXTERNAL_URL", "").strip()
    if render_url:
        return render_url.rstrip("/")

    codespace_name = os.environ.get("CODESPACE_NAME", "").strip()
    if codespace_name:
        port = os.environ.get("AUTOSAVER_UI_PORT") or os.environ.get("PORT") or "8765"
        domain = os.environ.get("GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN", "app.github.dev")
        return f"https://{codespace_name}-{port}.{domain}".rstrip("/")

    return ""


PUBLIC_BASE_URL = detect_public_base_url()


task_lock = threading.Lock()
oauth_states: dict[str, dict[str, Any]] = {}
current_processes: dict[str, subprocess.Popen] = {}
task_states: dict[str, dict[str, Any]] = {}


@dataclass(frozen=True)
class UserWorkspace:
    user_id: str
    root: Path
    config_path: Path
    default_download_path: Path
    token_path: Path
    downloaded_files_log: Path
    file_metadata_log: Path
    deadlines_log: Path
    upload_selection_path: Path
    emails_log: Path
    my_events_path: Path
    # Claude 에서 넣은 '내 마감' (claude_link). LMS 과제와 같은 꼴로 get_deadlines 에 섞인다.
    my_deadlines_path: Path
    health_path: Path
    timetable_path: Path
    shelves_path: Path
    academic_path: Path
    notices_path: Path
    catalog_path: Path
    directory_path: Path
    shuttle_path: Path


def default_task_state() -> dict[str, Any]:
    return {
        "running": False,
        "kind": None,
        "startedAt": None,
        "finishedAt": None,
        "returnCode": None,
        "logs": [],
    }


def workspace_for_user(user_id: str) -> UserWorkspace:
    if MULTI_USER_MODE:
        root = USERS_ROOT / user_id
        config_path = root / "config.json"
    else:
        # 체험 모드(demo_mode)가 켜 있으면 임시 폴더의 가짜 데이터를 쓴다. 진짜 폴더는 건드리지 않는다.
        root = demo_mode.root() or AUTOSAVER_ROOT
        config_path = root / "config.json"
    return UserWorkspace(
        user_id=user_id,
        root=root,
        config_path=config_path,
        default_download_path=root / "downloads",
        token_path=root / "token.json",
        downloaded_files_log=root / "downloaded_files.json",
        file_metadata_log=root / "file_metadata.json",
        deadlines_log=root / "deadlines.json",
        upload_selection_path=root / "upload_selection.json",
        emails_log=root / "emails.json",
        my_events_path=root / "my_events.json",
        my_deadlines_path=root / "my_deadlines.json",
        health_path=root / "health.json",
        timetable_path=root / "timetable.json",
        shelves_path=root / "shelves.json",
        academic_path=root / "academic_calendar.json",
        notices_path=root / "notices.json",
        catalog_path=root / "course_catalog.json",
        directory_path=root / "directory.json",
        shuttle_path=root / "shuttle.json",
    )


def task_key(user_id: str, kind: str | None) -> str:
    """작업 상태를 담는 칸. 메일은 따로 둔다.

    메일 가져오기는 IMAP 만 쓰고 LMS 로그인·자료 파일을 건드리지 않는다. 같은 칸을 쓰면
    자료 동기화(수 분)나 자동 마감 확인이 도는 동안 메일 새로고침이 '이미 실행 중' 으로 막혔다.
    """
    return f"{user_id}:mail" if kind == "emails" else user_id


def task_state_for(user_id: str) -> dict[str, Any]:
    with task_lock:
        return task_states.setdefault(user_id, default_task_state())


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def read_json(path: Path, fallback: Any) -> Any:
    if not path.exists():
        return fallback
    try:
        with path.open("r", encoding="utf-8-sig") as file:
            return json.load(file)
    except (OSError, ValueError):  # ValueError: JSON 이 아님·UTF-8 이 아님(한글 중간에서 잘림 — 예전엔 그 화면·문제 점검이 500 으로 멈춤)
        return fallback


def load_oauth_pending() -> dict[str, dict[str, Any]]:
    data = read_json(GOOGLE_OAUTH_PENDING_PATH, {})
    return data if isinstance(data, dict) else {}


def save_oauth_pending(states: dict[str, dict[str, Any]]) -> None:
    AUTOSAVER_ROOT.mkdir(parents=True, exist_ok=True)
    atomic_write_text(GOOGLE_OAUTH_PENDING_PATH, 
        json.dumps(states, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def remember_oauth_state(
    workspace: UserWorkspace,
    state: str,
    redirect_uri: str,
    code_verifier: str | None,
    session_token: str | None = None,
    purpose: str = "",
) -> None:
    oauth_states[state] = {
        "user_id": workspace.user_id,
        "redirect_uri": redirect_uri,
        "code_verifier": code_verifier,
        "session_token": session_token,
        "created_at": now_iso(),
        "purpose": purpose,  # "" = 구글 연결(token.json), "drive-pick" = Drive 고르기 창 (finish_drive_pick)
    }
    pending = load_oauth_pending()
    pending[state] = oauth_states[state]
    save_oauth_pending(pending)


def pop_oauth_state(state: str) -> dict[str, Any] | None:
    pending = load_oauth_pending()
    saved = oauth_states.pop(state, None) or pending.pop(state, None)
    if state in pending:
        pending.pop(state, None)
    save_oauth_pending(pending)
    return saved


def read_legacy_config() -> dict[str, Any]:
    if not CONFIG_PATH.exists():
        return {}

    values: dict[str, Any] = {}
    try:
        tree = ast.parse(CONFIG_PATH.read_text(encoding="utf-8-sig"))
    except (OSError, SyntaxError):
        return values

    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name):
                try:
                    values[target.id] = ast.literal_eval(node.value)
                except (ValueError, SyntaxError):
                    pass
    return values


def _read_text_retry(path: Path, tries: int = 4, delay: float = 0.05) -> str:
    """파일을 글로 읽는다. 다른 프로그램(백신·동시에 바꿔 끼우는 쓰기)이 잠깐 잡아 OSError 가 나면 몇 번 다시 읽는다.
    끝까지 못 열면 OSError 그대로(없는 파일은 FileNotFoundError). UTF-8 이 아니면 UnicodeDecodeError(ValueError)."""
    for attempt in range(tries):
        try:
            return path.read_text(encoding="utf-8-sig")
        except FileNotFoundError:
            raise
        except OSError:
            if attempt == tries - 1:
                raise
            time.sleep(delay)
    raise OSError(str(path))  # tries < 1 일 때만 (화면에 나가지 않는 글)


def _read_config_file(path: Path) -> tuple[dict[str, Any], bool]:
    """config.json 을 읽어 (값, 깨졌는지) 를 준다. 없으면 ({}, False). 몇 번 다시 읽어도 못 열면 OSError 그대로.

    read_json 은 깨진 파일을 없는 파일처럼 빈 값으로 주고, 한글 글자 중간에서 잘린 파일(UTF-8 이 아님)은 예외를 그대로
    올려 설정 저장·읽기가 500 으로 막혔다(2026-12-22 점검 25 재현). 깨졌는지 알아야 덮기 전에 남겨 둘 수 있다(save_config_dict).
    """
    try:
        data = json.loads(_read_text_retry(path))
    except FileNotFoundError:
        return {}, False
    except ValueError:  # JSON 이 아님·UTF-8 이 아님
        return {}, True
    return (data, False) if isinstance(data, dict) else ({}, True)


def _read_config_quiet(path: Path) -> dict[str, Any]:
    """읽기만 하는 곳(화면·상태 확인): 못 열거나 깨졌으면 빈 값."""
    try:
        return _read_config_file(path)[0]
    except OSError:
        return {}


def _keep_broken_copy(path: Path) -> Path:
    """깨진 데이터 파일을 덮거나 지우기 전에 옆에 그대로 남긴다(<이름>.broken-<시각>). 같은 초에 또 깨져도 앞 사본을 덮지 않는다."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = path.with_name(f"{path.name}.broken-{stamp}")
    n = 2
    while target.exists():
        target = path.with_name(f"{path.name}.broken-{stamp}-{n}")
        n += 1
    shutil.copy2(path, target)
    return target


# ----- 사용자가 만든 자료 파일(시간표·내 일정, 밥 행사도 쓸 수 있게) 고쳐 쓰기 -----
# read_json 은 깨진 파일(JSON·UTF-8 아님)을 빈 값으로 준다. 그 빈 값에 한 칸을 더해 그대로 쓰면 남아 있던 내용이 사본 없이
# 사라졌다(2026-12-23 2차 확인 4: 한글 중간에서 잘린 timetable.json·my_events.json → 수업 하나 넣자 앞 과목이 사라짐. 예전엔
# UnicodeDecodeError 로 400 이라 원본은 남았다. JSON 만 깨진 경우는 전부터 덮었다). 고쳐 쓰는 곳은 아래 셋을 쓴다:
#   with user_data_lock(path): data = load_user_data(path, []) … save_user_data(path, data)
USER_DATA_OPEN_FAIL = "자료 파일을 열지 못해 저장하지 않았어요. 잠시 뒤 다시 해 주세요."
USER_DATA_KEEP_FAIL = "깨진 자료 파일을 따로 남기지 못해 저장하지 않았어요. 잠시 뒤 다시 해 주세요."
_user_data_locks: dict[str, threading.RLock] = {}
_user_data_locks_guard = threading.Lock()


def user_data_lock(path: Path) -> threading.RLock:
    """자료 파일 하나의 읽기부터 쓰기까지를 한 줄로 세우는 잠금(같은 파일이면 같은 잠금). 예전엔 0.01초 안에 두 저장이
    겹치면 한쪽이 사라졌다(내 일정, 2차 확인 4)."""
    key = os.path.normcase(os.path.abspath(str(path)))
    with _user_data_locks_guard:
        return _user_data_locks.setdefault(key, threading.RLock())


def load_user_data(path: Path, fallback: Any) -> Any:
    """고쳐 쓰려고 읽는다. 없거나 깨졌으면(JSON·UTF-8 아님·모양이 fallback 과 다름) fallback — 깨진 원본은 save_user_data 가
    덮기 전에 남긴다. 잠깐 못 열면 몇 번 다시 읽고, 끝내 못 열면 ValueError(못 읽은 채 빈 값에 고쳐 쓰지 않게)."""
    try:
        data = json.loads(_read_text_retry(path))
    except FileNotFoundError:
        return fallback
    except OSError as exc:
        raise ValueError(USER_DATA_OPEN_FAIL) from exc
    except ValueError:
        return fallback
    return data if isinstance(data, type(fallback)) else fallback


def save_user_data(path: Path, data: Any) -> None:
    """자료 파일을 쓴다(atomic). 지금 파일이 깨졌으면(JSON·UTF-8 아님·모양이 data 와 다름) <이름>.broken-<시각> 으로 남긴 뒤 쓰고,
    남기지 못하거나 파일을 열지 못하면 쓰지 않는다(ValueError)."""
    with user_data_lock(path):
        try:
            broken = not isinstance(json.loads(_read_text_retry(path)), type(data))
        except FileNotFoundError:
            broken = False
        except OSError as exc:
            raise ValueError(USER_DATA_OPEN_FAIL) from exc
        except ValueError:
            broken = True
        if broken:
            try:
                _keep_broken_copy(path)
            except OSError as exc:
                raise ValueError(USER_DATA_KEEP_FAIL) from exc
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError as exc:  # 예전엔 'WinError 5 … 파일 전체 경로' 가 그대로 알림에 떴다
            raise ValueError(USER_DATA_OPEN_FAIL) from exc


def _keep_broken_config(path: Path) -> None:
    """깨진 config.json 을 덮기 전에 옆에 그대로 남긴다(config.json.broken-<시각>). 남기지 못하면 저장하지 않는다 —
    잠깐 못 읽은 멀쩡한 파일일 수도 있어서, 사본 없이 덮으면 계정 값을 되살릴 길이 없다."""
    try:
        _keep_broken_copy(path)
    except OSError as exc:
        raise ValueError(CONFIG_OPEN_FAIL) from exc


CONFIG_OPEN_FAIL = "설정 파일을 열지 못해 저장하지 않았어요. 잠시 뒤 다시 해 주세요."
EXPORT_OPEN_FAIL = "설정 파일을 열지 못해 내보내지 않았어요. 잠시 뒤 다시 해 주세요."
EXPORT_BROKEN = "설정 파일이 깨져 내보내지 않았어요. 설정에서 계정을 다시 넣은 뒤 내보내 주세요."
EXPORT_EVENTS_BROKEN = "내 일정 파일이 깨져 내보내지 않았어요. 캘린더에서 일정을 하나 저장한 뒤 다시 내보내 주세요."
EXPORT_SELECTION_BROKEN = "과목 선택 파일이 깨져 내보내지 않았어요. 과목 선택을 한 번 바꿔 저장한 뒤 다시 내보내 주세요."
# config.json 을 읽고-고치고-쓰는 곳(write_config·import_settings·save_config_dict)을 한 줄로 세운다. 저장끼리 겹치면
# 한쪽이 바꿔 끼우는 순간 다른 쪽 읽기가 실패해 빈 설정에서 출발할 수 있었다(2026-12-23 검토 6). 네트워크 왕복이 없어 금방 끝난다
_config_write_lock = threading.RLock()


def read_config(workspace: UserWorkspace, strict: bool = False) -> dict[str, Any]:
    """설정(비밀 항목은 풀어서). strict=True 는 저장하려고 읽을 때: 몇 번 다시 읽어도 못 열면 빈 값 대신 ValueError —
    예전엔 저장 순간 잠깐 못 읽으면 빈 설정에 바꾼 칸만 얹어 써서 메일·LMS 계정이 사라졌다(검토 6 재현: 첫 읽기 1번 실패 → 세 값 빈 값).
    깨진 파일(JSON·UTF-8 아님)은 strict 여도 빈 값으로 읽힌다 — 덮기 전에 save_config_dict 가 원본을 남긴다."""
    if strict:
        try:
            data, _broken = _read_config_file(workspace.config_path)
        except OSError as exc:
            raise ValueError(CONFIG_OPEN_FAIL) from exc
    else:
        data = _read_config_quiet(workspace.config_path)
    if isinstance(data, dict) and data:
        # 저장된 비밀 항목은 암호문이므로 읽을 때 풀어 준다.
        # (평문으로 저장된 예전 설정도 그대로 통과한다)
        for key in SECRET_KEYS:
            value = data.get(key)
            if isinstance(value, str) and value.startswith(_SECRET_PREFIXES):
                data[key] = dpapi_unprotect(value)
        return data
    if not MULTI_USER_MODE:
        return read_legacy_config()
    return {}


def py_string(value: Any) -> str:
    return repr(str(value))


def _minutes_field(payload: dict[str, Any], existing: dict[str, Any], key: str, existing_name: str, default: int) -> int:
    """자동 실행 주기(분). 0 이면 사용 안 함. 이상한 값은 기본값으로."""
    raw = payload.get(key, existing.get(existing_name, default))
    try:
        return max(0, int(str(raw).strip() or 0))
    except (TypeError, ValueError):
        return default


def _legacy_email_minutes(existing: dict[str, Any]) -> int:
    """예전 '주기적 자동 실행' 설정이 메일이었으면 그 주기를 이어받는다."""
    if str(existing.get("AUTO_INTERVAL_KIND", "emails")) == "emails":
        try:
            value = int(existing.get("AUTO_INTERVAL_MINUTES", 5) or 0)
            return value if value > 0 else 5
        except (TypeError, ValueError):
            pass
    return 5


def auto_minutes(config: dict[str, Any]) -> dict[str, int]:
    """종류별 자동 실행 주기(분). 설정이 없으면 기본값 (메일 5 / 마감 60 / 자료 180)."""
    return {
        "emails": _minutes_field({}, config, "", "AUTO_EMAIL_MINUTES", _legacy_email_minutes(config)),
        "deadlines": _minutes_field({}, config, "", "AUTO_DEADLINE_MINUTES", 60),
        "sync": _minutes_field({}, config, "", "AUTO_SYNC_MINUTES", 180),
    }


# 앱 창을 보고 있는지 (화면 app.js reportPresence 가 바뀔 때·1분마다 알린다).
# 학교 메일 서버는 연결을 로그인 뒤 20~40초면 끊어 5분마다 매번 새로 로그인하고(2026-10-22 실측: 5초마다 NOOP 을
# 보내도 21초에 응답 15.9초, 42초에 응답 없음), 로그인이 잦으면 맞는 비밀번호도 거절한다(9/27·10/12·10/21·10/22).
# 보고 있을 때는 설정한 주기 그대로, 안 볼 때는 메일을 15분마다로 늦춰 로그인을 줄인다(사용자 결정 2026-10-22).
PRESENCE: dict[str, Any] = {"viewing": False, "at": 0.0}
AWAY_EMAIL_MINUTES = 15
PRESENCE_FRESH_SECONDS = 180


def user_viewing() -> bool:
    """앱을 보고 있는지. 화면이 3분 넘게 소식이 없으면(창을 닫았거나 화면이 멈춤) 안 보는 것으로 본다."""
    return bool(PRESENCE["viewing"]) and time.time() - float(PRESENCE["at"] or 0) < PRESENCE_FRESH_SECONDS


def effective_minutes(config: dict[str, Any]) -> dict[str, int]:
    """자동 실행에 실제로 쓰는 주기. 앱을 안 볼 때 메일은 15분마다 (설정이 더 길거나 꺼져 있으면 그대로)."""
    minutes = auto_minutes(config)
    if minutes["emails"] > 0 and not user_viewing():
        minutes["emails"] = max(minutes["emails"], AWAY_EMAIL_MINUTES)
    return minutes


def _merge_cloud_save(existing: dict[str, Any], incoming: Any) -> dict[str, dict[str, Any]]:
    """화면에서 온 {key: {on, path}} 를 저장된 값 위에 얹는다. 안 온 키는 그대로."""
    merged = cloud_save_settings(existing)
    if isinstance(incoming, dict):
        for key, value in incoming.items():
            if key not in merged or not isinstance(value, dict):
                continue
            if "on" in value:
                merged[key]["on"] = bool(value["on"])
            if "path" in value:
                merged[key]["path"] = str(value.get("path") or "").strip()
    return merged


def write_config(workspace: UserWorkspace, payload: dict[str, Any]) -> dict[str, Any]:
    """설정 화면 저장. 못 읽은 설정 위에 쓰지 않게 읽기부터 쓰기까지 한 잠금 안에서(_config_write_lock)."""
    with _config_write_lock:
        return _write_config(workspace, payload)


def _write_config(workspace: UserWorkspace, payload: dict[str, Any]) -> dict[str, Any]:
    existing = read_config(workspace, strict=True)

    def field(key: str, existing_name: str, default: str = "", secret: bool = False) -> str:
        value = str(payload.get(key, "")).strip()
        if secret and not value:
            return str(existing.get(existing_name, default))
        return value or str(existing.get(existing_name, default))

    download_path = field("downloadPath", "DOWNLOAD_PATH", str(workspace.default_download_path))
    schedule_time = field("scheduleTime", "SCHEDULE_TIME", "08:00")
    lms_url = field("lmsUrl", "LMS_URL", "https://lms.dgist.ac.kr")
    login_url = field(
        "loginUrl",
        "LOGIN_URL",
        "https://saml.dgist.ac.kr/authentication/idpw/idPwLogin.html?agentId=-100000&useOauth=0",
    )

    values = {
        "LMS_ID": field("lmsId", "LMS_ID"),
        "LMS_PASSWORD": field("lmsPassword", "LMS_PASSWORD", secret=True),
        "GEMINI_API_KEY": field("geminiKey", "GEMINI_API_KEY", secret=True),
        # 공공데이터포털(data.go.kr) 인증키. 인코딩·디코딩키 아무거나 넣어도 된다.
        "DGIST_API_KEY": field("dgistApiKey", "DGIST_API_KEY", secret=True),
        "EMAIL_ADDRESS": field("emailAddress", "EMAIL_ADDRESS"),
        "EMAIL_PASSWORD": field("emailPassword", "EMAIL_PASSWORD", secret=True),
        "EMAIL_TO": field("emailTo", "EMAIL_TO", field("emailAddress", "EMAIL_ADDRESS")),
        "DOWNLOAD_PATH": download_path,
        "SCHEDULE_TIME": schedule_time,
        "LMS_URL": lms_url,
        "LOGIN_URL": login_url,
        "SCHOOL_EMAIL": field("schoolEmail", "SCHOOL_EMAIL"),
        "SCHOOL_EMAIL_PASSWORD": field("schoolEmailPassword", "SCHOOL_EMAIL_PASSWORD", secret=True),
        "SCHOOL_IMAP_HOST": field("schoolImapHost", "SCHOOL_IMAP_HOST", "mail.dgist.ac.kr"),
        "LOCAL_SAVE_PATH": str(payload.get("localSavePath", existing.get("LOCAL_SAVE_PATH", ""))).strip(),
        # 동기화 때 내 컴퓨터에도 자동 저장: off / current(이번 학기) / all
        "AUTO_LOCAL_SAVE": local_autosave_mode(
            {"AUTO_LOCAL_SAVE": payload.get("autoLocalSave", existing.get("AUTO_LOCAL_SAVE", "off"))}
        ),
        # 저장 위치(Drive·내 컴퓨터·클라우드) 폴더 모양: lms(LMS 폴더 그대로) / flat(과목 폴더에 모아서)
        "FOLDER_LAYOUT": normalize_layout(payload.get("folderLayout") if "folderLayout" in payload
                                          else existing.get("FOLDER_LAYOUT")),
        # 내 컴퓨터·클라우드 폴더에 넣을 과목 범위
        "SAVE_SCOPE": (str(payload.get("saveScope")) if str(payload.get("saveScope")) in ("current", "all")
                       else str(existing.get("SAVE_SCOPE", "current"))),
        # 클라우드 폴더 자동 저장: {onedrive: {on, path}, ...}
        "CLOUD_SAVE": _merge_cloud_save(existing, payload.get("clouds")),
        # 동기화 때 구글 드라이브에도 올릴지. 키가 없던 예전 설정은 늘 올렸으니 기본은 켜짐.
        "AUTO_DRIVE_UPLOAD": bool(payload["driveUpload"]) if "driveUpload" in payload
        else existing.get("AUTO_DRIVE_UPLOAD", True) is not False,
        # 주기적 자동 실행 (분 단위, 0이면 사용 안 함)
        # 학교 메일서버는 IDLE(푸시)을 지원하지 않아서, 새 메일을 바로 알려면
        # 주기적으로 확인하는 수밖에 없다. 증분 수집으로 한 번에 1초 남짓이라
        # 5분마다 돌려도 부담이 없다. (스마트폰 메일 앱들의 기본 주기는 15분쯤)
        # 자동으로 가져오는 게 기본이다. 메일 5분 / 마감 1시간 / 자료 3시간.
        # 예전 설정(AUTO_INTERVAL_*)은 메일 주기로 이어받는다.
        "AUTO_EMAIL_MINUTES": _minutes_field(payload, existing, "autoEmailMinutes", "AUTO_EMAIL_MINUTES", _legacy_email_minutes(existing)),
        # 이 컴퓨터에 남길 메일: 최근 며칠, 폴더마다 몇 통까지
        "MAIL_KEEP_DAYS": min(730, max(7, _minutes_field(payload, existing, "mailKeepDays", "MAIL_KEEP_DAYS", 21) or 21)),
        "MAIL_KEEP_MAX": min(2000, max(30, _minutes_field(payload, existing, "mailKeepMax", "MAIL_KEEP_MAX", 60) or 60)),
        "AUTO_DEADLINE_MINUTES": _minutes_field(payload, existing, "autoDeadlineMinutes", "AUTO_DEADLINE_MINUTES", 60),
        "AUTO_SYNC_MINUTES": _minutes_field(payload, existing, "autoSyncMinutes", "AUTO_SYNC_MINUTES", 180),
        # 구글 캘린더 자동 동기화
        "GCAL_SYNC_ENABLED": bool(
            payload.get("gcalSyncEnabled", existing.get("GCAL_SYNC_ENABLED", False))
        ),
        "GCAL_CALENDAR_NAME": field("gcalCalendarName", "GCAL_CALENDAR_NAME", "DGIST 메일 일정"),
    }

    # 관심사: 선택한 태그 + 자유 입력을 합쳐 AI 분류 기준 문자열 생성
    interest_tags = payload.get("interestTags")
    if not isinstance(interest_tags, list):
        interest_tags = existing.get("EMAIL_INTEREST_TAGS", [])
    interest_tags = [str(tag).strip() for tag in interest_tags if str(tag).strip()]
    if "interestsCustom" in payload:
        interests_custom = str(payload.get("interestsCustom", "")).strip()
    else:
        interests_custom = str(existing.get("EMAIL_INTERESTS_CUSTOM", "")).strip()
    combined = ", ".join([part for part in [", ".join(interest_tags), interests_custom] if part])
    values["EMAIL_INTEREST_TAGS"] = interest_tags
    values["EMAIL_INTERESTS_CUSTOM"] = interests_custom
    values["EMAIL_INTERESTS"] = combined or str(
        existing.get("EMAIL_INTERESTS", "전공 탐색, 취업, 음악, 세미나")
    )
    if "hidePastEmails" in payload:
        values["EMAIL_HIDE_PAST"] = bool(payload.get("hidePastEmails"))
    else:
        values["EMAIL_HIDE_PAST"] = bool(existing.get("EMAIL_HIDE_PAST", False))
    # 알림 스위치 (기본은 켜짐). 스위치 하나만 보낸 저장(누르는 즉시 저장)이 다른 스위치를 기본값으로 되돌리지 않게
    # 보내지 않은 것은 있던 값을 그대로 둔다 (예전엔 '새 자료 알림' 을 누르면 꺼 둔 '마감 알림' 이 다시 켜졌다)
    for flag, key in (("notifyDeadlines", "NOTIFY_DEADLINES"), ("notifyNewFiles", "NOTIFY_NEW_FILES"),
                      ("autoCopyAuthCode", "AUTO_COPY_AUTH_CODE")):
        if flag in payload:
            values[key] = bool(payload.get(flag))
        elif key in existing:
            values[key] = existing.get(key) is not False
    # 앱을 꺼 둬도 하루 한 번 동기화 (background_sync, 기본 켜짐)
    if "backgroundSync" in payload:
        values["BACKGROUND_SYNC"] = bool(payload.get("backgroundSync"))
    elif "BACKGROUND_SYNC" in existing:
        values["BACKGROUND_SYNC"] = existing.get("BACKGROUND_SYNC") is not False

    # 명시적 삭제 요청 (저장된 비밀 값 제거)
    cleared = [key for flag, key in (("clearGeminiKey", "GEMINI_API_KEY"), ("clearEmailPassword", "EMAIL_PASSWORD"),
                                     ("clearSchoolEmailPassword", "SCHOOL_EMAIL_PASSWORD")) if payload.get(flag) is True]
    for key in cleared:
        values[key] = ""

    save_config_dict(workspace, values, cleared=tuple(cleared))
    try:
        Path(download_path).mkdir(parents=True, exist_ok=True)
        ensure_data_files(workspace)
    except OSError as exc:
        # 저장은 됐다. 받는 폴더가 지금 없는 드라이브(빠진 USB·다른 PC 백업의 경로)여도 저장 실패로 내지 않는다 — 예전엔 여기서
        # 예외가 나 /api/config 가 저장하고도 500 이었고, '하루 한 번 동기화' 는 설정만 바뀌고 예약은 그대로였다(2차 확인 5).
        # 폴더는 동기화가 자료를 받을 때 다시 만든다
        print(f"[설정] 받는 폴더를 만들지 못했습니다: {type(exc).__name__}")
    return values


def save_config_dict(workspace: UserWorkspace, values: dict[str, Any], cleared: tuple[str, ...] = ()) -> None:
    """설정을 저장한다. 비밀 항목은 DPAPI로 암호화해서 넣는다 (맥은 키체인에 두고 표시만).

    cleared: 사용자가 '지우기' 를 누른 비밀 항목. 이것만 빈 값으로 저장하고 키체인에서도 뺀다.
    """
    with _config_write_lock:
        _save_config_dict(workspace, values, cleared)


def _save_config_dict(workspace: UserWorkspace, values: dict[str, Any], cleared: tuple[str, ...]) -> None:
    try:
        raw_before, broken = _read_config_file(workspace.config_path)
    except OSError as exc:
        # 다른 프로그램이 잠깐 잡고 있는 멀쩡한 파일일 수 있다. 예전엔 이때도 빈 값 위에 덮어썼다
        raise ValueError(CONFIG_OPEN_FAIL) from exc
    if broken:
        # 깨진 설정 위에 그대로 쓰면 남아 있던 계정 값까지 빈 값으로 덮였다(2026-12-22 점검 25 재현: 메일·비밀번호·LMS 아이디를
        # 저장한 파일을 절반으로 자르고 예약 시각만 저장 → 200, 세 값이 모두 빈 값, 폴더엔 config.json 하나). 먼저 남겨 둔다
        _keep_broken_config(workspace.config_path)
    try:
        before = read_config(workspace) if workspace.config_path.exists() else {}
    except Exception:
        before = {}
    to_write = dict(values)
    for key in SECRET_KEYS:
        raw = str(to_write.get(key, "") or "")
        old = raw_before.get(key)
        if not raw and key not in cleared and secret_store.is_marker(old):
            # 맥·리눅스: 키체인을 못 읽어(업데이트 직후 허락 전·거부) 빈 값으로 읽힌 비밀번호는 표시를 그대로 둔다.
            # 예전엔 이때 아무 설정이나 저장하면 키체인 항목까지 지워져, 그 뒤로 LMS·메일이 '계정을 먼저 입력' 으로
            # 계속 실패했다(2026-10-25 흉내: 예약 시각만 바꿔 저장 → 비밀 항목 5개 forget, 두 비밀번호가 빈 값)
            to_write[key] = old
            continue
        # 이미 암호문이면 그대로 두고, 평문이면 암호화
        if raw and not raw.startswith(_SECRET_PREFIXES):
            to_write[key] = dpapi_protect(raw, key)
        elif not raw and _use_keychain() and key in cleared:
            # 설정에서 '지우기' 를 누른 비밀 값만 키체인에서도 뺀다 (config.json 만 비우면 키체인에 남는다).
            # 표시가 있던 항목은 위에서 표시를 그대로 두므로, 여기 오는 빈 값은 지운 것 아니면 처음부터 없던 것이다.
            # 예전엔 빈 값이면 모두 뺐다 — 깨진 설정을 한 번 저장하면 표시 없는 파일이 되고, 두 번째 저장에서 키체인의
            # 비밀번호 5개가 모두 지워졌다(2026-12-23 검토 7 흉내). '학교 메일 비밀번호 지우기' 한 번에도 5개를 다 뺐다
            try:
                secret_store.forget(key)
            except Exception:
                pass
    workspace.root.mkdir(parents=True, exist_ok=True)
    atomic_write_text(workspace.config_path,
        json.dumps(to_write, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    # 계정을 넣거나 바꿨으면 그 작업의 실패 기록을 지워 다음 자동 확인(30초 안)이 곧바로 돌게 한다 (reset_task_failures)
    changed = [
        kind for kind, keys in TASK_ACCOUNT_KEYS.items()
        if any(dpapi_unprotect(str(values.get(key) or "")) != str(before.get(key) or "") for key in keys)
    ]
    if changed:
        reset_task_failures(workspace, changed)


BUNDLED_CREDENTIALS_PATH = PROJECT_ROOT / "credentials.json"


def ensure_data_files(workspace: UserWorkspace | None = None) -> None:
    workspace = workspace or workspace_for_user("local")
    workspace.root.mkdir(parents=True, exist_ok=True)
    defaults = {
        workspace.downloaded_files_log: [],
        workspace.file_metadata_log: {},
    }
    for path, value in defaults.items():
        if not path.exists():
            atomic_write_text(path, json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")

    # 배포판에 동봉된 Google OAuth 클라이언트를 첫 실행 시 데이터 폴더로 복사
    if not DRIVE_CREDENTIALS_PATH.exists() and BUNDLED_CREDENTIALS_PATH.exists():
        try:
            import shutil

            DRIVE_CREDENTIALS_PATH.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(BUNDLED_CREDENTIALS_PATH, DRIVE_CREDENTIALS_PATH)
        except OSError:
            pass


def extract_course_label(value: str) -> str:
    text = str(value or "").strip()
    if "(" in text and ")" in text:
        inside = text.split("(", 1)[1].split(")", 1)[0].strip()
        if inside:
            return inside
    if "[" in text:
        text = text.split("[", 1)[0].strip()
    return text or "기타"


def get_download_path(workspace: UserWorkspace, config: dict[str, Any] | None = None) -> Path:
    config = config if config is not None else read_config(workspace)
    return Path(str(config.get("DOWNLOAD_PATH", workspace.default_download_path)))


# 앱과 함께 넣어 두는 '데스크톱 앱' 구글 클라이언트.
#
# 왜 이건 같이 넣어도 되나
#   구글 OAuth 클라이언트에는 '웹'과 '데스크톱 앱' 두 종류가 있다.
#   웹 클라이언트의 secret 은 진짜 비밀이라 남에게 넘어가면 안 된다.
#   데스크톱 앱 클라이언트는 구글 문서에도 "설치형 앱에서는 secret 을
#   비밀로 취급하지 않는다"고 적혀 있다. 어차피 사용자 컴퓨터에 배포되는
#   파일에서 뽑아낼 수 있기 때문이고, 그래서 보안이 secret 이 아니라
#   다음 두 가지에 기대도록 설계되어 있다.
#     1) 되돌아오는 주소가 127.0.0.1 (그 컴퓨터 밖으로 안 나간다)
#     2) PKCE (매번 새로 만드는 검증값이 있어야 코드를 토큰으로 못 바꾼다)
#   gcloud CLI, rclone 같은 도구도 전부 이 방식으로 클라이언트를 넣어 배포한다.
BUNDLED_GOOGLE_CLIENT = PROJECT_ROOT / "google_client.json"


def read_google_client_config() -> tuple[str | None, dict[str, Any]]:
    # 이 컴퓨터에 따로 넣어 둔 것이 있으면 그걸 먼저 쓴다.
    # (내 계정 전용 클라이언트를 쓰고 싶은 경우)
    if not DRIVE_CREDENTIALS_PATH.exists() and BUNDLED_GOOGLE_CLIENT.exists():
        try:
            data = json.loads(BUNDLED_GOOGLE_CLIENT.read_text(encoding="utf-8"))
        except Exception:
            data = {}
        kind = "installed" if "installed" in data else "web" if "web" in data else None
        if kind == "installed":
            return kind, data.get(kind, {})
        # 웹 클라이언트를 앱에 넣어 배포하는 것은 위험하다. 못 본 척한다.

    if not DRIVE_CREDENTIALS_PATH.exists():
        client_id = os.environ.get("AUTOSAVER_GOOGLE_CLIENT_ID", "").strip()
        client_secret = os.environ.get("AUTOSAVER_GOOGLE_CLIENT_SECRET", "").strip()
        if not client_id or not client_secret:
            return None, {}
        redirect_uris = [
            item.strip()
            for item in os.environ.get("AUTOSAVER_GOOGLE_REDIRECT_URIS", "").split(",")
            if item.strip()
        ]
        if PUBLIC_BASE_URL:
            callback = oauth_callback_uri(PUBLIC_BASE_URL)
            if callback not in redirect_uris:
                redirect_uris.append(callback)
        return "web", {
            "client_id": client_id,
            "client_secret": client_secret,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "redirect_uris": redirect_uris,
        }
    data = json.loads(DRIVE_CREDENTIALS_PATH.read_text(encoding="utf-8"))
    credential_type = "installed" if "installed" in data else "web" if "web" in data else None
    return credential_type, data.get(credential_type, {}) if credential_type else {}


def save_google_credentials(payload: dict[str, Any]) -> dict[str, Any]:
    """사용자가 고른 credentials.json 내용을 이 컴퓨터에 저장한다.

    구글 클라우드 콘솔에서 받은 OAuth 클라이언트 파일을 그대로 붙여 넣으면 된다.
    앱과 함께 배포하지 않고 쓰는 사람이 각자 넣는 방식이라, 남에게 내 비밀이
    넘어가지 않는다.
    """
    raw = (payload or {}).get("json", "")
    if isinstance(raw, dict):
        data = raw
    else:
        text = str(raw).strip()
        if not text:
            raise ValueError("credentials.json 내용을 넣어 주세요.")
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            raise ValueError("구글에서 받은 credentials.json 파일이 아닌 것 같아요.")

    kind = "installed" if "installed" in data else "web" if "web" in data else None
    if not kind:
        raise ValueError("구글 OAuth 클라이언트 파일이 아닙니다. (installed/web 항목이 없어요)")
    cfg = data.get(kind) or {}
    if not cfg.get("client_id") or not cfg.get("client_secret"):
        raise ValueError("client_id 또는 client_secret 이 없습니다.")

    DRIVE_CREDENTIALS_PATH.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(DRIVE_CREDENTIALS_PATH, 
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return {
        "ok": True,
        "message": "구글 로그인 준비가 끝났습니다. 이제 '구글 계정 연결'을 눌러 주세요.",
        "path": str(DRIVE_CREDENTIALS_PATH),
    }


def google_credentials_available() -> bool:
    credential_type, cfg = read_google_client_config()
    return bool(credential_type and cfg.get("client_id") and cfg.get("client_secret"))


def google_client_config_for_flow() -> dict[str, Any]:
    credential_type, cfg = read_google_client_config()
    if not credential_type or not cfg:
        raise FileNotFoundError(
            f"Google OAuth 클라이언트를 준비해 주세요. 기본 파일 위치: {DRIVE_CREDENTIALS_PATH}"
        )
    return {credential_type: cfg}


def oauth_callback_uri(base_url: str | None = None) -> str:
    if PUBLIC_BASE_URL:
        return f"{PUBLIC_BASE_URL}/oauth2callback"
    if base_url:
        return f"{base_url.rstrip('/')}/oauth2callback"
    return GOOGLE_OAUTH_FALLBACK_REDIRECT_URI


def choose_google_redirect_uri(base_url: str | None = None) -> str:
    credential_type, cfg = read_google_client_config()
    redirect_uris = cfg.get("redirect_uris", [])
    callback_uri = oauth_callback_uri(base_url)
    base_root_uri = f"{base_url.rstrip('/')}/" if base_url else ""
    if PUBLIC_BASE_URL:
        return callback_uri
    if base_root_uri and base_root_uri in redirect_uris:
        return base_root_uri
    if callback_uri in redirect_uris:
        return callback_uri
    if base_url and not (
        base_url.startswith("http://127.0.0.1") or base_url.startswith("http://localhost")
    ):
        return callback_uri
    if base_url:
        return callback_uri
    local_redirects = [
        uri
        for uri in redirect_uris
        if uri.startswith("http://127.0.0.1:8765") or uri.startswith("http://localhost:8765")
    ]
    if local_redirects:
        return local_redirects[0]
    if credential_type == "installed":
        return GOOGLE_OAUTH_FALLBACK_REDIRECT_URI
    return GOOGLE_OAUTH_FALLBACK_REDIRECT_URI


def get_google_oauth_status(workspace: UserWorkspace, base_url: str | None = None) -> dict[str, Any]:
    selected_redirect_uri = (
        choose_google_redirect_uri(base_url) if google_credentials_available() else oauth_callback_uri(base_url)
    )
    status = {
        "credentialsPath": str(DRIVE_CREDENTIALS_PATH),
        "credentialsExists": google_credentials_available(),
        "credentialType": None,
        "redirectUris": [],
        "requiredRedirectUri": selected_redirect_uri,
        "redirectConfigured": False,
        "tokenPath": str(workspace.token_path),
        "tokenExists": workspace.token_path.exists(),
        "tokenValid": False,
        "tokenExpired": False,
        "hasRefreshToken": False,
        "tokenUsable": False,
        "scope": GOOGLE_OAUTH_SCOPE,
        "scopes": GOOGLE_OAUTH_SCOPES,
        "calendarGranted": False,
    }
    if google_credentials_available():
        try:
            credential_type, cfg = read_google_client_config()
            redirect_uris = cfg.get("redirect_uris", [])
            status["credentialType"] = credential_type
            status["redirectUris"] = redirect_uris
            status["redirectConfigured"] = (
                credential_type == "installed" or selected_redirect_uri in redirect_uris
            )
        except Exception as exc:
            status["credentialsError"] = str(exc)

    if not workspace.token_path.exists():
        return status
    try:
        from google.oauth2.credentials import Credentials

        creds = Credentials.from_authorized_user_file(
            str(workspace.token_path),
            GOOGLE_OAUTH_SCOPES,
        )
        status["tokenValid"] = bool(creds.valid)
        status["tokenExpired"] = bool(creds.expired)
        status["hasRefreshToken"] = bool(creds.refresh_token)
        status["tokenUsable"] = bool(creds.valid or creds.refresh_token)
        # 캘린더 권한은 나중에 추가되었으므로 예전 토큰에는 없을 수 있다.
        # creds.scopes는 '요청한' 값을 그대로 돌려주므로 토큰 파일을 직접 읽어 확인한다.
        token_data = read_json(workspace.token_path, {})
        granted = set(token_data.get("scopes") or []) if isinstance(token_data, dict) else set()
        status["calendarGranted"] = calendar_scope_granted(granted)
        status["driveFullGranted"] = GOOGLE_DRIVE_READ_SCOPE in granted
        # 동의 화면에서 Drive 칸을 체크하지 않아도 연결은 된다. 그러면 올리기가 모두 403 으로 거절되는데 화면은
        # 'Drive · 연결됨' 이었다. 'scopes' 가 없는 아주 예전 토큰은 있다고 본다(drive_uploader.drive_scope_granted 와 같은 규칙)
        status["driveGranted"] = (not granted) or bool(granted & {GOOGLE_DRIVE_SCOPE, GOOGLE_DRIVE_READ_SCOPE, "https://www.googleapis.com/auth/drive"})
    except Exception as exc:
        status["error"] = str(exc)
    return status


def create_google_oauth_url(
    workspace: UserWorkspace,
    base_url: str | None = None,
    session_token: str | None = None,
) -> str:
    if not google_credentials_available():
        raise FileNotFoundError(
            f"Google OAuth 클라이언트를 먼저 준비해 주세요. 기본 파일 위치: {DRIVE_CREDENTIALS_PATH}"
        )

    from google_auth_oauthlib.flow import Flow

    flow = Flow.from_client_config(
        google_client_config_for_flow(),
        scopes=GOOGLE_OAUTH_SCOPES,
        redirect_uri=choose_google_redirect_uri(base_url),
    )
    # include_granted_scopes 는 넣지 않는다. 넣으면 예전에 허락한 전체 'calendar' 권한까지
    # 새 토큰에 다시 묶여, 좁은 권한으로 바꾼 의미가 없어진다.
    auth_url, state = flow.authorization_url(
        access_type="offline",
        prompt="consent",
    )
    remember_oauth_state(workspace, state, flow.redirect_uri, flow.code_verifier, session_token)
    return auth_url


def finish_google_oauth(code: str, state: str) -> tuple[UserWorkspace, dict[str, Any]]:
    from google_auth_oauthlib.flow import Flow

    saved_state = pop_oauth_state(state) if state else None
    if not saved_state or not saved_state.get("code_verifier"):
        raise RuntimeError(
            "OAuth 세션 정보가 만료되었습니다. 대시보드로 돌아가 Google OAuth 연결을 다시 눌러 주세요."
        )

    workspace = workspace_for_user(str(saved_state.get("user_id", "local")))
    redirect_uri = saved_state.get("redirect_uri") or choose_google_redirect_uri()
    flow = Flow.from_client_config(
        google_client_config_for_flow(),
        scopes=GOOGLE_OAUTH_SCOPES,
        redirect_uri=redirect_uri,
        code_verifier=saved_state.get("code_verifier"),
        autogenerate_code_verifier=False,
    )
    # 권한 하나를 끄고 허락해도 연결은 되게 (runtime_config.granted_token_json)
    os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")
    flow.fetch_token(code=code)
    workspace.root.mkdir(parents=True, exist_ok=True)
    from runtime_config import granted_token_json

    atomic_write_text(workspace.token_path, granted_token_json(flow.credentials), encoding="utf-8")
    # 이 서버가 예전 토큰으로 만들어 둔 Drive 접속을 버린다. 안 버리면 다시 연결해도 앱을 껐다 켜기 전까지
    # 예전 권한으로 돌았다(2026-10-22 실측: 새 토큰엔 drive.readonly 가 있는데 Drive 창은 여전히 앱 폴더 2개뿐)
    if "drive_uploader" in sys.modules:
        sys.modules["drive_uploader"]._service = None
    return workspace, saved_state


# ===== Drive 고르기 창 (구글 Picker, 데스크톱 방식) =====
# 메일에 붙일 파일을 내 Drive 전체·공유 문서함에서 고른다. 구글이 기본 브라우저에 고르기 창을 띄우고, 고른 파일에만
# drive.file 권한을 준다(인증 주소에 trigger_onepick=true). Drive 전체 읽기(drive.readonly)는 제한된 범위라 심사 전엔
# '확인되지 않은 앱' 경고·사용자 100명 한도가 걸려서 이쪽으로 바꿨다(runtime_config.GOOGLE_DRIVE_READ_SCOPE).
# 2026-10-25 실측: 동의 화면이 경고 없이 "선택하려는 파일의 경우 Daling 에서…" 로 나오고, 고르기 창에 최근·내 드라이브·
# 공유 문서함이 다 보였다. 구글 문서: developers.google.com/workspace/drive/picker/guides/desktop-mobile-picker
drive_picks: dict[str, dict[str, Any]] = {}  # state → {"user_id", "status": waiting|done|cancelled|error, "files", "message"}
drive_pick_tokens: dict[str, dict[str, Any]] = {}  # 고른 파일 id → {"user_id", "token", "until"} (/api/drive/get 이 씀)


def create_drive_pick_url(
    workspace: UserWorkspace,
    base_url: str | None = None,
    session_token: str | None = None,
) -> tuple[str, str]:
    if not google_credentials_available():
        raise FileNotFoundError("이 판에서는 아직 Google 연결을 쓸 수 없어요.")
    from google_auth_oauthlib.flow import Flow

    now = time.time()
    for key in [k for k, v in drive_picks.items() if now - v.get("at", now) > 3600]:
        drive_picks.pop(key, None)
    # 고르기 창은 drive.file 하나만 받는다(구글: 다른 범위와 섞을 수 없음). 그래서 이 토큰은 token.json 에 쓰지 않는다 —
    # 쓰면 캘린더 권한이 사라진다. access_type=online: 고를 때마다 갱신 토큰이 새로 생기지 않게. 구글은 한 계정·한 앱의
    # 갱신 토큰을 100개까지만 두고, 넘치면 가장 오래된 것(늘 쓰는 token.json 일 수 있다)을 말없이 끊는다.
    flow = Flow.from_client_config(
        google_client_config_for_flow(),
        scopes=[GOOGLE_DRIVE_SCOPE],
        redirect_uri=choose_google_redirect_uri(base_url),
    )
    auth_url, state = flow.authorization_url(
        access_type="online",
        prompt="consent",
        trigger_onepick="true",
        allow_multiple="true",
    )
    remember_oauth_state(workspace, state, flow.redirect_uri, flow.code_verifier, session_token, purpose="drive-pick")
    drive_picks[state] = {"user_id": workspace.user_id, "status": "waiting", "files": [], "at": now}
    return auth_url, state


def oauth_state_purpose(state: str) -> str:
    saved = oauth_states.get(state) or load_oauth_pending().get(state) or {}
    return str(saved.get("purpose") or "") if isinstance(saved, dict) else ""


def finish_drive_pick(state: str, code: str, error: str, picked_ids: str) -> tuple[str, str, bool]:
    """고르기 창이 돌아왔다. 고른 파일의 이름·크기를 화면이 가져가도록 drive_picks 에 적는다. (제목, 안내, 성공)"""
    saved = pop_oauth_state(state)
    pick = drive_picks.setdefault(state, {"user_id": (saved or {}).get("user_id"), "files": [], "at": time.time()})
    if not saved:
        pick.update(status="error", message="고르기 창이 오래되어 닫혔어요. Daling 에서 다시 열어 주세요.")
        return "파일 고르기 실패", pick["message"], False
    ids = [i for i in str(picked_ids or "").split(",") if i.strip()]
    if error or not code or not ids:
        pick.update(status="cancelled")
        return "파일을 고르지 않았어요", "Daling 으로 돌아가 주세요. 이 탭은 닫아도 됩니다.", False
    try:
        from google_auth_oauthlib.flow import Flow
        from googleapiclient.discovery import build

        flow = Flow.from_client_config(
            google_client_config_for_flow(),
            scopes=[GOOGLE_DRIVE_SCOPE],
            redirect_uri=saved.get("redirect_uri") or choose_google_redirect_uri(),
            code_verifier=saved.get("code_verifier"),
            autogenerate_code_verifier=False,
        )
        os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")
        flow.fetch_token(code=code)
        creds = flow.credentials
        service = build("drive", "v3", credentials=creds, cache_discovery=False)
        files = []
        until = time.time() + 50 * 60  # 접근 토큰은 1시간짜리
        for file_id in ids[:50]:
            meta = service.files().get(
                fileId=file_id.strip(), fields="id,name,size,mimeType", supportsAllDrives=True
            ).execute()
            files.append(meta)
            drive_pick_tokens[meta["id"]] = {"user_id": saved.get("user_id"), "token": creds.token, "until": until}
        pick.update(status="done", files=files)
        return "파일을 골랐어요", f"{len(files)}개를 Daling 메일에 붙입니다. 이 탭은 닫아도 됩니다.", True
    except Exception as exc:
        pick.update(status="error", message=str(exc))
        return "파일 고르기 실패", str(exc), False


# ===== 큰 첨부 → Google Drive 링크 =====
# 학교 SMTP 는 메일 한 통 35MB(첨부 원본 약 25MB, email_reader.SEND_ATTACH_MAX)까지만 받는다. 그보다 큰 파일은
# Gmail 처럼 내 Drive 'Daling 메일 첨부' 폴더에 올리고 '링크가 있는 사람 보기' 로 열어 본문에 링크를 넣는다
# (받는 사람은 대부분 학교 주소라 구글 계정으로 나눠 줄 수 없다). 앱이 만든 파일이라 drive.file 권한으로 된다.
BIG_ATTACH_MAX = 2 * 1024 * 1024 * 1024
BIG_ATTACH_FOLDER = "Daling 메일 첨부"
big_uploads: dict[str, dict[str, Any]] = {}  # job → {"user_id", "status": uploading|done|error|cancelled, "sent", "total", "name", "id", "link", "message", "cancel"}


def _big_drive_service():
    """화면 서버의 다른 요청과 Drive 접속(httplib2, 스레드에 안전하지 않음)을 나눠 쓰지 않게 따로 만든다.
    로그인 창은 열지 않는다 — 연결이 없으면 DriveLoginRequired."""
    import drive_uploader
    from googleapiclient.discovery import build

    creds = drive_uploader.authorize_drive(interactive=False)
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def start_big_upload(user_id: str, path: Path, name: str, size: int) -> str:
    job = secrets.token_hex(8)
    big_uploads[job] = {"user_id": user_id, "status": "uploading", "sent": 0, "total": size, "name": name, "cancel": False}
    threading.Thread(target=_run_big_upload, args=(job, path), daemon=True, name="big-attach").start()
    return job


def _run_big_upload(job_id: str, path: Path) -> None:
    job = big_uploads[job_id]
    try:
        import mimetypes

        import drive_uploader
        from googleapiclient.http import MediaFileUpload

        service = _big_drive_service()
        folder = drive_uploader.get_or_create_folder(service, BIG_ATTACH_FOLDER)
        mime = mimetypes.guess_type(job["name"])[0] or "application/octet-stream"
        media = MediaFileUpload(str(path), mimetype=mime, resumable=True, chunksize=8 * 1024 * 1024)
        request = service.files().create(
            body={"name": job["name"], "parents": [folder]}, media_body=media, fields="id,webViewLink"
        )
        response = None
        while response is None:
            if job["cancel"]:
                job["status"] = "cancelled"
                return
            status, response = request.next_chunk()
            if status:
                job["sent"] = int(status.resumable_progress)
        file_id = response["id"]
        if job["cancel"]:  # 다 올라간 뒤에 지웠으면 휴지통으로
            service.files().update(fileId=file_id, body={"trashed": True}).execute()
            job["status"] = "cancelled"
            return
        service.permissions().create(fileId=file_id, body={"type": "anyone", "role": "reader"}, fields="id").execute()
        job.update(
            status="done", sent=job["total"], id=file_id,
            link=response.get("webViewLink") or f"https://drive.google.com/file/d/{file_id}/view",
        )
    except Exception as exc:  # noqa: BLE001 - 화면에 이유를 보여 준다
        login = type(exc).__name__ == "DriveLoginRequired"
        job.update(status="error", message="구글 연결이 필요해요. 설정에서 Google 을 연결해 주세요." if login else str(exc))
    finally:
        shutil.rmtree(path.parent, ignore_errors=True)


def trash_big_attachment(file_id: str) -> None:
    """작성 중에 뺀 큰 첨부는 Drive 휴지통으로 (지우지 않는다 — 30일 안에 되살릴 수 있다)."""
    _big_drive_service().files().update(fileId=file_id, body={"trashed": True}).execute()


def drive_service_for_file(workspace: UserWorkspace, file_id: str):
    """고르기 창으로 고른 파일은 그때 받은 토큰으로, 나머지는 늘 쓰는 Drive 접속(token.json)으로 읽는다."""
    picked = drive_pick_tokens.get(file_id)
    if picked and picked.get("user_id") == workspace.user_id and picked.get("until", 0) > time.time():
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build

        return build("drive", "v3", credentials=Credentials(picked["token"]), cache_discovery=False)
    import drive_uploader

    return drive_uploader.get_drive_service()


def stored_relpath(name: str, meta: Any) -> str:
    """자료가 실제로 놓인 자리 (다운로드 폴더 기준 상대경로).

    예전에는 모든 파일을 다운로드 폴더에 그냥 쌓았다. 정리 기능을 쓰면
    '2026-2학기/일반화학II/...' 로 옮기고, 옮긴 자리를 메타데이터에 적어 둔다.
    아직 정리하지 않은 파일은 예전처럼 파일 이름 그대로다.
    """
    if isinstance(meta, dict):
        stored = str(meta.get("stored", "")).strip()
        if stored:
            return stored
    return name


# 폴더 이름 다듬기·LMS 하위 폴더·정리 방식은 동기화 작업(main·drive_uploader)과 같은 규칙을 쓴다
from folder_layout import (  # noqa: E402
    HIDDEN_FOLDER_TITLES as _HIDDEN_FOLDER_TITLES,
    layout_subfolders,
    lms_subfolders,
    normalize_layout,
    fit_file_name,
    safe_folder as _safe_folder,
)


def dedupe_downloads(workspace: UserWorkspace) -> int:
    """같은 과목·같은 파일명이 여러 벌이면 최신 것만 남긴다.

    교수가 파일을 고쳐 다시 올리면 예전 코드는 새 이름으로 하나 더 받았다.
    (앞으로는 덮어쓰지만, 이미 쌓인 중복은 여기서 걷어낸다)
    남기는 기준은 실제 파일의 수정 시각 — 가장 최근 것.
    지운 것은 로컬 사본만이고 Drive 쪽은 건드리지 않는다.
    """
    metadata = read_json(workspace.file_metadata_log, {})
    if not isinstance(metadata, dict):
        return 0

    root = get_download_path(workspace)
    groups: dict[tuple[str, str], list[str]] = {}
    for local_name, meta in metadata.items():
        if not isinstance(meta, dict):
            continue
        key = (str(meta.get("course", "")), str(meta.get("original_name", local_name)))
        groups.setdefault(key, []).append(local_name)

    removed = 0
    for key, names in groups.items():
        if len(names) < 2:
            continue

        def mtime(local_name: str) -> float:
            path = root / stored_relpath(local_name, metadata.get(local_name))
            try:
                return path.stat().st_mtime
            except OSError:
                return 0.0

        names.sort(key=mtime, reverse=True)
        for old in names[1:]:  # 첫 번째(최신)만 남긴다
            path = root / stored_relpath(old, metadata.get(old))
            try:
                if path.is_file():
                    path.unlink()
            except OSError:
                continue
            metadata.pop(old, None)
            removed += 1

    if removed:
        atomic_write_text(workspace.file_metadata_log, 
            json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    return removed


def organize_downloads(workspace: UserWorkspace) -> dict[str, Any]:
    """받아 둔 자료를 '학기 / 과목' 폴더로 옮긴다.

    Drive 에 올라가는 모양과 같게 로컬도 정리한다.
    파일을 옮긴 뒤 메타데이터에 새 자리를 적어 둬서, 화면과 다운로드가
    그대로 파일을 찾을 수 있게 한다. 이미 제자리에 있으면 건드리지 않는다.
    """
    import course_meta

    # 폴더로 옮기기 전에 중복부터 걷어낸다 (같은 파일이 두 폴더에 갈라지지 않게)
    deduped = dedupe_downloads(workspace)

    metadata = read_json(workspace.file_metadata_log, {})
    if not isinstance(metadata, dict) or not metadata:
        return {"ok": True, "moved": 0, "skipped": 0, "message": "정리할 자료가 없습니다."}

    root = get_download_path(workspace)
    moved = skipped = missing = 0

    for name, meta in list(metadata.items()):
        if not isinstance(meta, dict):
            continue
        course = str(meta.get("course", "")) or "기타"
        display = str(meta.get("original_name", name))

        term = course_meta.parse_term(course)
        term_folder = (
            f"{term['year']}-{term['term']}학기" if term["year"] and term["term"] else "학기미상"
        )
        course_folder = _safe_folder(extract_course_label(course))
        target_dir = root / _safe_folder(term_folder, 20) / course_folder

        current = root / stored_relpath(name, meta)
        if not current.exists():
            missing += 1
            continue

        target = target_dir / fit_file_name(_safe_folder(display, 120))
        if current.resolve() == target.resolve():
            skipped += 1
            continue

        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            # 같은 이름이 이미 있으면 뒤에 번호를 붙인다
            final = target
            stem, suffix = final.stem, final.suffix
            n = 2
            while final.exists() and final.resolve() != current.resolve():
                final = target_dir / f"{stem}_{n}{suffix}"
                n += 1
            shutil.move(str(current), str(final))
            meta["stored"] = str(final.relative_to(root)).replace("\\", "/")
            moved += 1
        except OSError:
            skipped += 1

    atomic_write_text(workspace.file_metadata_log, 
        json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return {
        "ok": True,
        "moved": moved,
        "skipped": skipped,
        "missing": missing,
        "deduped": deduped,
        "message": (f"중복 {deduped}개 정리. " if deduped else "")
        + (f"{moved}개를 학기·과목 폴더로 옮겼습니다." if moved else "이미 정리돼 있습니다."),
    }


# ===== 삼성 노트 넣기 (뒤에서) =====
# 예전에는 요청 하나가 모든 파일을 다 넣을 때까지 붙잡고 있었다.
# 열 개면 1분 넘게 버튼이 멈춘 채였다. 이제 뒤에서 돌리고 화면은 진행만 받아 간다.
notes_job_lock = threading.Lock()
notes_job: dict[str, Any] = {
    "running": False,
    "total": 0,
    "done": 0,
    "current": "",
    "message": "",
    "startedAt": None,
    "finishedAt": None,
    "result": None,
}


def start_notes_job(items: list[tuple[Path, str]]) -> dict[str, Any]:
    """PDF 들을 삼성 노트에 넣는 일을 뒤에서 시작한다."""
    import samsung_notes

    with notes_job_lock:
        if notes_job["running"]:
            return {"ok": False, "busy": True,
                    "message": "삼성 노트에 넣는 중입니다. 끝나면 다시 눌러 주세요."}
        notes_job.update(
            running=True, total=len(items), done=0, current="", message="",
            startedAt=now_iso(), finishedAt=None, result=None,
        )

    def progress(done: int, total: int, current: str) -> None:
        with notes_job_lock:
            notes_job.update(done=done, total=total, current=current)

    def run() -> None:
        try:
            result = samsung_notes.import_pdfs(items, progress=progress)
        except Exception as exc:
            result = {"ok": False, "message": f"삼성 노트에 넣지 못했습니다: {exc}"}
        with notes_job_lock:
            notes_job.update(
                running=False, result=result, message=result.get("message", ""),
                finishedAt=now_iso(), current="",
            )

    threading.Thread(target=run, name="samsung-notes-import", daemon=True).start()
    return {"ok": True, "started": True, "total": len(items),
            "message": f"삼성 노트에 넣는 중입니다 ({len(items)}개, 이미 있는 것은 건너뜀). 창은 뜨지 않습니다."}


def get_notes_job() -> dict[str, Any]:
    with notes_job_lock:
        return dict(notes_job)


def send_pdfs_to_samsung_notes(items: list[tuple[Path, str]]) -> dict[str, Any]:
    """(기다리는 판) PDF 들을 삼성 노트에 넣고 과목 폴더로 정리한다.

    화면에서는 start_notes_job 으로 뒤에서 돌린다. 이건 스크립트용.
    실제 흐름은 samsung_notes.import_pdfs 에 있다.
    """
    import samsung_notes

    return samsung_notes.import_pdfs(items)


def _notes_mapping_and_organize(workspace: UserWorkspace) -> dict[str, Any]:
    """로컬 PDF 전부의 {파일이름줄기: 과목} 짝을 만들어 삼성 노트를 정리한다.

    이번에 보낸 것만이 아니라 전부를 넘기는 이유: 예전에 보내 놓고
    최상위에 남아 있던 노트들도 이 김에 같이 제자리로 간다.
    """
    import samsung_notes

    mapping: dict[str, str] = {}
    for row in get_files(workspace):
        if row.get("status") != "local":
            continue
        name = str(row.get("name", ""))
        if not name.lower().endswith(".pdf"):
            continue
        stem = Path(name).stem
        course = str(row.get("courseLabel") or "").strip()
        if stem and course:
            mapping[stem] = course[:60]
    return samsung_notes.organize_notes(mapping)


_level_index_cache: dict[str, Any] = {}

# 자료 목록 캐시.
# 화면이 12초마다 /api/status 와 /api/files 를 부르는데, 그때마다
# 메타데이터 290개를 읽고 파일 265개를 stat 하면 요청 하나에 0.4초가 들었다
# (status 가 안에서 get_files 를 또 부르니 실제로는 두 번).
# 근거 파일(메타데이터·숨김 목록)이 안 바뀌었으면 만들어 둔 목록을 그대로 준다.
# 돌려주는 목록은 읽기 전용으로 다뤄야 한다.
_files_cache: dict[str, Any] = {}
_FILES_CACHE_MAX_AGE = 30.0


def _file_stamp(path: Path) -> tuple[int, int]:
    """파일이 바뀌었는지 알아보는 도장 (수정 시각·크기)."""
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return (0, 0)


def invalidate_files_cache() -> None:
    _files_cache.clear()


def _course_level_index(workspace: UserWorkspace) -> dict[str, int]:
    """과목 이름 → 학년 색인.

    한 학기 목록만 보면 지난 학기 과목의 학년을 못 찾는다.
    배포본에 넣어 둔 씨앗(여러 학기)까지 합쳐서 만든다.
    자료 목록은 자주 불리므로 한 번 만들고 재사용한다.
    """
    if _level_index_cache.get("index") is not None:
        return _level_index_cache["index"]

    import course_meta

    index: dict[str, int] = {}
    seed = read_seed("seed_course_catalog.json").get("terms") or {}
    for entry in seed.values():
        index.update(course_meta.build_level_index(entry.get("courses") or []))

    # 씨앗에 없는 학기는 이번 학기 목록으로 보충
    try:
        for undergrad in (True, False):
            found = get_course_catalog(workspace, year_term="", undergraduate=undergrad)
            index.update(course_meta.build_level_index(found.get("courses") or []))
    except Exception:
        pass

    _level_index_cache["index"] = index
    return index


def get_files(workspace: UserWorkspace) -> list[dict[str, Any]]:
    download_path = get_download_path(workspace)
    key = (
        str(workspace.root),
        str(download_path),
        _file_stamp(workspace.file_metadata_log),
        _file_stamp(workspace.upload_selection_path),
    )
    cached = _files_cache.get("rows")
    fresh = time.monotonic() - float(_files_cache.get("at", 0.0)) < _FILES_CACHE_MAX_AGE
    if cached is not None and fresh and _files_cache.get("key") == key:
        return cached
    try:
        rows = _build_file_rows(workspace, download_path)
    except _MetadataUnreadable:
        # 파일은 있는데 읽히지 않는다 = 누가 쓰는 중. 빈 목록을 주면 화면에서 자료가
        # 통째로 사라진 것처럼 보인다. 직전 목록을 주고 캐시 도장은 갱신하지 않아 다음에 다시 읽는다.
        if cached is not None:
            return cached
        time.sleep(0.3)
        rows = _build_file_rows(workspace, download_path, allow_sample=True)
    _files_cache.update(key=key, rows=rows, at=time.monotonic())
    return rows


class _MetadataUnreadable(Exception):
    pass


def _build_file_rows(
    workspace: UserWorkspace, download_path: Path, allow_sample: bool = False
) -> list[dict[str, Any]]:
    import course_meta

    metadata = read_json(workspace.file_metadata_log, None)
    source = "metadata"
    if metadata is None and workspace.file_metadata_log.exists() and not allow_sample:
        raise _MetadataUnreadable()
    if not isinstance(metadata, dict):
        metadata = {}
    if not metadata:
        metadata = read_json(FALLBACK_COURSE_MAP, {})
        if not isinstance(metadata, dict):
            metadata = {}
        source = "sample"

    level_index = _course_level_index(workspace)
    # 목록에서 뺀 파일은 여기서 걸러낸다 (파일 자체는 그대로 있다)
    hidden_files = set(get_upload_selection(workspace).get("hiddenFiles") or [])
    # 과목 하나당 한 번만 풀이한다 (같은 과목 파일이 수십 개씩 있다)
    course_info: dict[str, tuple[dict[str, Any], str, str]] = {}
    rows: list[dict[str, Any]] = []
    for name, meta in metadata.items():
        if name in hidden_files:
            continue
        display_name = name
        if isinstance(meta, dict):
            course = str(meta.get("course", "기타"))
            folder_path = [
                str(part).strip()
                for part in (meta.get("folder_path") or [])
                if str(part).strip() and str(part).strip().lower() not in _HIDDEN_FOLDER_TITLES
            ]
            folder = " / ".join(folder_path)
            display_name = str(meta.get("original_name", name))
            raw_order = meta.get("lms_order")
            lms_order = [int(x) for x in raw_order] if isinstance(raw_order, list) and all(
                isinstance(x, int) for x in raw_order
            ) else None
        else:
            course = str(meta)
            folder = ""
            folder_path = []
            lms_order = None

        # 정리된 자료는 '학기/과목' 아래에 있다. exists()+stat() 두 번 대신 한 번만.
        try:
            stat = (download_path / stored_relpath(name, meta)).stat()
        except OSError:
            stat = None
        exists_locally = stat is not None
        extension = Path(display_name).suffix.lower().replace(".", "") or "file"

        info = course_info.get(course)
        if info is None:
            info = (
                course_meta.describe(course, level_index),
                extract_course_label(course),
                extract_semester(course),
            )
            course_info[course] = info
        meta_info, course_label, semester = info
        rows.append(
            {
                "name": display_name,
                "localName": name,
                "course": course,
                "courseLabel": course_label,
                "semester": semester,
                # 몇 학년 무슨 학기 과정인지 (화면에서 묶어 보여 준다)
                "year": meta_info["year"],
                "term": meta_info["term"],
                "termLabel": meta_info["termLabel"],
                "level": meta_info["level"],
                "levelLabel": meta_info["levelLabel"],
                "isSyllabus": course_meta.is_syllabus(display_name),
                "folder": folder or ("샘플 데이터" if source == "sample" else "강의 자료"),
                # LMS 에서 이 파일이 들어 있는 폴더 경로와 그 안에서의 순서.
                # 화면이 LMS 와 같은 폴더 나무, 같은 순서로 보여 줄 때 쓴다.
                "folderPath": folder_path,
                "lmsOrder": lms_order,
                "type": extension.upper(),
                "status": "local" if exists_locally else ("sample" if source == "sample" else "missing"),
                "size": stat.st_size if stat else None,
                # 최근 받은 자료를 보여 주려면 시각이 필요하다
                "savedAt": (
                    datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="seconds")
                    if stat
                    else None
                ),
                "source": source,
            }
        )

    # 과목 안에서는 LMS 에 올라온 순서대로. 순서를 모르는 파일(예전에 받은 것)은
    # 사람이 읽는 순서로 뒤에 둔다 — '10주차' 가 '2주차' 앞에 오지 않게 숫자를 숫자로 본다.
    rows.sort(
        key=lambda item: (
            item["courseLabel"],
            0 if item["lmsOrder"] else 1,
            item["lmsOrder"] or [],
            natural_key(item["folder"]),
            natural_key(item["name"]),
        )
    )
    return rows


# LMS 가 속으로만 쓰는 이름. 예전에 받은 자료의 경로에 들어 있어도 화면에는 안 보인다.


def natural_key(text: str) -> list:
    """'2주차' < '10주차' 가 되도록 숫자는 숫자로 비교한다."""
    return [
        (0, int(part)) if part.isdigit() else (1, part.lower())
        for part in re.split(r"(\d+)", str(text or ""))
        if part
    ]


def deadline_key(item: dict[str, Any]) -> str:
    """과제 하나를 가리키는 열쇠. 화면의 deadlineKey(app.js)와 같아야 한다 — 숨긴 과제 목록이 이것으로 적힌다."""
    course = item.get("courseLabel") or item.get("course") or ""
    return "|".join([str(course), str(item.get("name") or ""), str(item.get("due") or "")])


def get_deadlines(workspace: UserWorkspace, with_hidden: bool = False) -> dict[str, Any]:
    """과제 마감 목록. 사용자가 지운(숨긴) 과제는 뺀다 — 대시보드·달력·마감 알림·.ics 가 모두 이 함수를 보므로
    한 번 지우면 어디서도 다시 나오지 않는다(2026-11-05 사용자: '제출했든 안 했든 지울 수 있게').
    with_hidden 이면 숨긴 것을 hiddenItems 로 따로 준다(화면의 '숨긴 과제'에서 되돌리기용)."""
    data = read_json(workspace.deadlines_log, {})
    if not isinstance(data, dict):
        data = {}
    items = data.get("items", []) if isinstance(data.get("items"), list) else []
    items = [*items, *(manual_deadline_item(e) for e in get_my_deadlines(workspace))]
    hidden_keys = set(get_upload_selection(workspace).get("hiddenDeadlines") or [])
    shown = [i for i in items if isinstance(i, dict) and deadline_key(i) not in hidden_keys]
    result = {
        "updatedAt": data.get("updatedAt"),
        "items": shown,
        "events": data.get("events", []) if isinstance(data.get("events"), list) else [],
    }
    if with_hidden:
        result["hiddenItems"] = [i for i in items if isinstance(i, dict) and deadline_key(i) in hidden_keys]
    return result


# 다 한 과제: LMS 에 냈거나(채점 대기·채점 완료) 내 마감을 '완료'로 한 것
DONE_STATUSES = ("Graded", "NeedsGrading", "Done")


def is_deadline_done(item: dict[str, Any]) -> bool:
    return item.get("myStatus") in DONE_STATUSES


def get_my_deadlines(workspace: UserWorkspace) -> list[dict[str, Any]]:
    """내 마감 원본 (claude_link 가 쓴다). id 가 'my:' 로 시작하는 것만."""
    data = read_json(workspace.my_deadlines_path, {})
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    return [e for e in items if isinstance(e, dict) and str(e.get("id") or "").startswith("my:") and e.get("title")]


def save_my_deadlines(workspace: UserWorkspace, items: list[dict[str, Any]]) -> None:
    workspace.root.mkdir(parents=True, exist_ok=True)
    atomic_write_text(workspace.my_deadlines_path,
        json.dumps({"items": items}, ensure_ascii=False, indent=2), encoding="utf-8")


def manual_deadline_item(entry: dict[str, Any]) -> dict[str, Any]:
    """내 마감을 LMS 과제와 같은 꼴로. 대시보드·달력·알림·.ics 가 고치지 않고 그대로 보여 준다(courseId 가 없어 '제출하러 가기'는 안 나온다)."""
    course = str(entry.get("course") or "")
    return {
        "source": "manual",
        "id": str(entry.get("id")),
        "course": course,
        "courseLabel": course,
        "name": str(entry.get("title") or ""),
        "due": entry.get("due"),
        "myStatus": "Done" if entry.get("done") else None,
        "note": str(entry.get("note") or ""),
    }


def deadline_counts(deadlines: dict[str, Any]) -> dict[str, int]:
    now = datetime.now().astimezone()
    upcoming = 0
    overdue_unsubmitted = 0
    for item in deadlines.get("items", []):
        due_raw = item.get("due")
        if not due_raw:
            continue
        try:
            due = datetime.fromisoformat(str(due_raw).replace("Z", "+00:00")).astimezone()
        except ValueError:
            continue
        submitted = is_deadline_done(item)
        if due >= now and (due - now).days < 7 and not submitted:
            upcoming += 1
        if due < now and not submitted:
            overdue_unsubmitted += 1
    return {"upcoming7d": upcoming, "overdueUnsubmitted": overdue_unsubmitted}


def build_deadlines_ics(workspace: UserWorkspace) -> str:
    """과제 마감일을 iCalendar(.ics) 텍스트로 변환."""

    def ics_escape(text: str) -> str:
        return (
            str(text or "")
            .replace("\\", "\\\\")
            .replace(";", "\\;")
            .replace(",", "\\,")
            .replace("\n", "\\n")
        )

    deadlines = get_deadlines(workspace)
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//DGIST LMS AutoSaver//KR",
        "CALSCALE:GREGORIAN",
        "X-WR-CALNAME:DGIST 과제 마감",
    ]
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    for item in deadlines.get("items", []):
        due_raw = item.get("due")
        if not due_raw:
            continue
        try:
            due = datetime.fromisoformat(str(due_raw).replace("Z", "+00:00"))
        except ValueError:
            continue
        uid = f"{item.get('columnId') or item.get('id') or ''}@dgist-lms-autosaver"
        summary = f"[{item.get('courseLabel', '')}] {item.get('name', '과제')}"
        submitted = is_deadline_done(item)
        description = "제출 완료" if submitted else "미제출"
        lines += [
            "BEGIN:VEVENT",
            f"UID:{uid}",
            f"DTSTAMP:{stamp}",
            f"DTSTART:{due.strftime('%Y%m%dT%H%M%SZ')}",
            f"SUMMARY:{ics_escape(summary)}",
            f"DESCRIPTION:{ics_escape(description)}",
            "BEGIN:VALARM",
            "TRIGGER:-P1D",
            "ACTION:DISPLAY",
            f"DESCRIPTION:{ics_escape(summary)} 마감 하루 전",
            "END:VALARM",
            "END:VEVENT",
        ]
    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"


def get_course_state(workspace: UserWorkspace) -> dict[str, Any]:
    path = workspace.root / "courses_state.json"
    data = read_json(path, {})
    if not isinstance(data, dict):
        data = {}
    return {
        "pending": bool(data.get("pending")),
        "added": data.get("added", []) if isinstance(data.get("added"), list) else [],
        "removed": data.get("removed", []) if isinstance(data.get("removed"), list) else [],
        "current": data.get("current", []) if isinstance(data.get("current"), list) else [],
        "updatedAt": data.get("updatedAt"),
    }


def enrolled_courses(workspace: UserWorkspace) -> dict[str, list[dict[str, Any]]]:
    """학기('2026_2') → 학생포털의 수강 과목. 포털을 연결한 적이 없거나 믿기 이르면 {} (portal_courses.by_term)."""
    import portal_courses
    import student_portal

    return portal_courses.by_term(student_portal.read_info(workspace.root))


def _enrolled_match(name: str, rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """LMS 과목 이름과 같은 과목·분반의 포털 과목."""
    meta = course_meta(name)
    en = _LMS_EN_RE.match(name)
    want = _tt_names(meta["title"]) | (_tt_names(en.group(1)) if en else set())
    return next((row for row in rows if want & _tt_names(row["title"])
                 and row["section"].lstrip("0") == meta["section"].lstrip("0")), None)


def course_state_view(workspace: UserWorkspace) -> dict[str, Any]:
    """강의 화면용 과목 목록: LMS 과목마다 enroll(now 지금 듣는 · past 지난 학기 · dropped 포털 수강 목록에 없음)을 붙인다.

    포털이 없어도 학기로 now·past 는 가린다. portalOnly 는 포털에는 있는데 LMS 에 아직 안 열린 이번 학기 과목.
    """
    import portal_courses

    state = get_course_state(workspace)
    enrolled = enrolled_courses(workspace)
    order = portal_courses.term_order
    items = [c for c in state["current"] if isinstance(c, dict)]
    terms = {course_meta(c.get("name", ""))["term"] for c in items} | set(enrolled)
    active = current_term_key()
    if active not in terms:
        # 방학(1~2월)에는 새 학기 과목이 아직 없다. 가장 최근 정규학기를 지금으로 본다
        active = max((t for t in terms if order(t)[1] in (1, 3)), key=order, default=active)
    out, seen = [], []
    for item in items:
        name = str(item.get("name", ""))
        meta = course_meta(name)
        term = meta["term"]
        row = _enrolled_match(name, enrolled.get(term, []))
        if row:
            seen.append(id(row))
        if term in enrolled and not row:
            enroll = "dropped"
        elif not term:
            enroll = ""
        else:
            enroll = "now" if order(term) >= order(active) else "past"
        out.append({**item, "enroll": enroll, "section": meta["section"], "credit": row["credit"] if row else ""})
    only = [{"title": r["title"], "section": r["section"], "credit": r["credit"]}
            for r in enrolled.get(active, []) if id(r) not in seen]
    return {**state, "current": out, "portalOnly": only, "fromPortal": active in enrolled}


def acknowledge_courses(workspace: UserWorkspace) -> dict[str, Any]:
    path = workspace.root / "courses_state.json"
    data = read_json(path, {})
    if not isinstance(data, dict):
        data = {}
    current = data.get("current", []) if isinstance(data.get("current"), list) else []
    new_state = {
        "acknowledged": current,
        "current": current,
        "added": [],
        "removed": [],
        "pending": False,
        "updatedAt": now_iso(),
    }
    workspace.root.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(new_state, ensure_ascii=False, indent=2), encoding="utf-8")
    return new_state


_mail_refresh_timer: threading.Timer | None = None
_mail_refresh_lock = threading.Lock()
MAIL_REFRESH_AFTER_DELETE = 4.0  # 초


def _refresh_mail_soon(workspace: UserWorkspace) -> None:
    """지우기가 잠잠해진 뒤 메일을 한 번만 다시 받는다 (휴지통 안 진짜 번호를 받으려고).

    예전에는 지울 때마다 곧바로 가져오기를 띄웠다. 가져오기는 이 서버 안에서 돌며 메일 연결 잠금을
    1.3~1.9초 쥐므로(2026-12-05 실측), 이어서 지우는 다음 통이 매번 그만큼 줄을 섰다.
    """
    global _mail_refresh_timer

    def fire() -> None:
        try:
            start_task(workspace, "emails", auto=True)
        except Exception:
            pass

    with _mail_refresh_lock:
        if _mail_refresh_timer is not None:
            _mail_refresh_timer.cancel()
        _mail_refresh_timer = threading.Timer(MAIL_REFRESH_AFTER_DELETE, fire)
        _mail_refresh_timer.daemon = True
        _mail_refresh_timer.start()


def patch_email_local(workspace: UserWorkspace, uid: int | None, folder: str,
                      unread: bool | None = None, remove: bool = False,
                      all_in_folder: bool = False, to_trash: bool = False) -> None:
    """IMAP 작업 후 로컬 emails.json을 즉시 반영해 UI가 새로고침 없이 갱신되게."""
    data = read_json(workspace.emails_log, {})
    if not isinstance(data, dict) or not isinstance(data.get("emails"), list):
        return
    emails = data["emails"]
    if to_trash and isinstance(uid, (list, tuple, set)):
        # 여러 통을 한 번에 휴지통으로 (파일을 한 번만 읽고 쓴다)
        wanted = set(uid)
        for m in emails:
            if m.get("uid") in wanted and m.get("folder") == folder:
                one = m.get("uid")
                m["folder"] = "trash"
                m["id"] = f"trash:pending-{folder}-{one}"
                m["uid"] = None
                m["pendingTrash"] = True
    elif remove and isinstance(uid, (list, tuple, set)):
        wanted = set(uid)
        data["emails"] = [m for m in emails if not (m.get("uid") in wanted and m.get("folder") == folder)]
    elif to_trash and uid is not None:
        for m in emails:
            if m.get("uid") == uid and m.get("folder") == folder:
                m["folder"] = "trash"
                m["id"] = f"trash:pending-{folder}-{uid}"
                # 원래 메일함의 번호를 그대로 두면 휴지통에서 그 번호를 가진 다른 메일의 읽음·별표를 바꿨다
                # (IMAP 번호는 메일함마다 따로 매긴다). 진짜 번호를 받을 때까지 번호를 비워 서버 작업을 막는다.
                m["uid"] = None
                # 휴지통 안의 진짜 번호는 다음 메일 받기에서 채워진다. 그때까지는 되돌리기·완전 삭제를 막는다.
                m["pendingTrash"] = True
    elif remove and uid is not None:
        data["emails"] = [m for m in emails if not (m.get("uid") == uid and m.get("folder") == folder)]
    else:
        for m in emails:
            if m.get("folder") != folder:
                continue
            if all_in_folder or m.get("uid") == uid:
                if unread is not None:
                    m["unread"] = unread
    atomic_write_text(workspace.emails_log, json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _repair_quoted_printable(mail: dict[str, Any]) -> dict[str, Any]:
    """저장된 메일 한 건의 본문이 quoted-printable 로 남아 있으면 푼다.

    받아올 때 푸는 자리를 고쳤지만, 그 전에 받아 둔 메일은 =EC=88=98 같은
    글자가 그대로 들어 있다. 메일을 다시 받아야만 읽히는 건 불편하니
    보여 줄 때 한 번 더 걸러 준다. (파일은 그대로 두고 화면만 고친다)
    """
    html = mail.get("bodyHtml")
    if not html or not isinstance(html, str):
        return mail
    try:
        import email_reader

        raw = html.encode("utf-8", "replace")
        if email_reader._looks_quoted_printable(raw):
            fixed = email_reader.decode_body_html(raw)
            if fixed:
                mail = {**mail, "bodyHtml": fixed}
    except Exception:
        pass
    return mail


# 목록에는 없어도 되는 무거운 칸.
# 예전에는 이것까지 통째로 실어 보내서 응답이 980KB 였고, 화면이 12초마다
# 그걸 받아 다시 그리느라 눈에 띄게 버벅였다. 본문은 메일을 열 때만 받는다.
_EMAIL_BODY_FIELDS = ("body", "bodyHtml")


# 메일 목록 캐시. emails.json 은 본문까지 1MB 가까이 되는데 화면이 12초마다
# 목록을 부른다. 파일이 안 바뀌었으면 풀어 둔 목록을 그대로 준다 (읽기 전용).
_emails_cache: dict[str, Any] = {}


# ===== 관심 분야 행사 (AI 없이) =====
# 예전에는 Gemini 가 메일마다 관심도 점수와 행사 날짜를 매겨, 관심 세미나가 캘린더에 올라갔다.
# 키가 없으면 점수도 날짜도 비어 이 기능이 통째로 사라졌다. 설정의 관심사를 낱말로 풀어
# 메일 제목·보낸 곳과 맞춰 본다.
_INTEREST_WORDS: dict[str, tuple[str, ...]] = {
    "물리학": ("물리", "physics", "양자", "quantum"),
    "화학": ("화학", "chem", "phch"),
    "생명과학": ("생명", "bio", "뉴바이올로지", "new biology"),
    "뇌과학": ("뇌", "brain", "neuro"),
    "컴퓨터·AI": ("ai", "인공지능", "컴퓨터", "computer", "소프트웨어", "딥러닝", "머신러닝", "데이터"),
    "전기·전자": ("전기", "전자", "반도체", "electr"),
    "로봇·기계": ("로봇", "기계", "robot", "mechan"),
    "신소재": ("신소재", "소재", "material"),
    "에너지공학": ("에너지", "energy", "배터리", "전지"),
    "의생명공학": ("의생명", "biomedical", "의공학"),
    "뉴바이올로지": ("뉴바이올로지", "new biology", "newbiology"),
    "수학·데이터": ("수학", "math", "통계", "데이터"),
    "대학원·연구": ("대학원", "연구", "research", "랩", "lab"),
    "취업·인턴": ("취업", "채용", "인턴", "커리어", "career", "진로", "현직자"),
    "창업": ("창업", "스타트업", "startup", "비즈니스 모델"),
    "장학금": ("장학",),
    "교환학생·해외": ("교환학생", "해외", "exchange", "fglp", "global"),
    "세미나·특강": ("세미나", "특강", "seminar", "colloquium", "강연", "학습법"),
    "공모전·대회": ("공모전", "대회", "경진", "contest", "해커톤"),
    "학생회·자치": ("총학생회", "학생회", "student council"),
    "동아리": ("동아리", "club"),
    "음악·공연": ("음악", "공연", "콘서트", "concert", "영화제"),
    "운동·스포츠": ("체육", "운동", "스포츠", "sports"),
    "봉사": ("봉사", "volunteer"),
}
# 관심사와 상관없이 누구나 알 만한 학교 전체 행사
# 'Distinguished Lecture Series'(국제교류팀, 전 구성원 대상 석학 강연)는 관심 분야와 상관없이 올린다
_SCHOOL_EVENT_WORDS = (
    "달빛제", "축제", "festival", "영화제", "체육대회", "졸업식", "입학식", "개교기념", "오픈하우스",
    "distinguished lecture",
)


# 세미나는 설정의 관심사 중 분야(학과·주제) 낱말로만 고른다. '세미나·특강' 태그나 예전 관심사 문장의 '세미나' 는
# 모든 세미나 제목에 들어 있어, 학과와 상관없이 세미나가 다 캘린더에 올라갔다(2026-10-28 실측: 캘린더 메일 행사
# 12건 중 세미나 10건, 고르지 않은 뉴바이올로지·화학물리 포함).
_GENERIC_TALK_WORDS = frozenset(w.lower() for w in _INTEREST_WORDS["세미나·특강"])


def _word_hit(word: str, text: str) -> bool:
    """짧은 영어 낱말은 낱말 경계로만. 'ai' 가 'Brain'·'main' 안에서 걸려 뇌과학 세미나가 '컴퓨터·AI' 로 잡혔다."""
    if len(word) <= 3 and word.isascii():
        return re.search(rf"(?<![a-z]){re.escape(word)}(?![a-z])", text) is not None
    return word in text


def _interest_words(config: dict[str, Any]) -> list[str]:
    tags = config.get("EMAIL_INTEREST_TAGS") or []
    words: list[str] = []
    for tag in tags if isinstance(tags, list) else []:
        words.extend(_INTEREST_WORDS.get(str(tag), (str(tag),)))
    # 자유 입력과 예전 방식의 관심사 문장도 낱말로 쪼개 쓴다
    free = f"{config.get('EMAIL_INTERESTS_CUSTOM', '')},{config.get('EMAIL_INTERESTS', '')}"
    for piece in re.split(r"[,/·\n]", free):
        piece = piece.strip().lower()
        if len(piece) >= 2:
            words.append(piece)
            for tag, extra in _INTEREST_WORDS.items():
                if piece in tag.lower() or tag.split("·")[0] in piece:
                    words.extend(extra)
    return sorted({w.lower() for w in words if w})


# ===== 학교 행사/세미나 (공공데이터 API) =====
# 모두가 설치 파일의 기본 키 하나를 나눠 쓰므로 하루 호출 한도를 아낀다: 6시간에 한 번만 부르고
# 나머지는 파일에서 읽는다. 받지 못하면 예전 목록을 그대로 쓴다.
SCHOOL_EVENTS_TTL = 6 * 3600
_school_events_lock = threading.Lock()


def _school_events_path(workspace: UserWorkspace) -> Path:
    return workspace.root / "school_events.json"


def read_school_events(workspace: UserWorkspace) -> list[dict[str, Any]]:
    data = read_json(_school_events_path(workspace), {}) or {}
    items = data.get("items") if isinstance(data, dict) else None
    return items if isinstance(items, list) else []


def get_school_events(workspace: UserWorkspace, force: bool = False) -> dict[str, Any]:
    path = _school_events_path(workspace)
    data = read_json(path, {}) or {}
    fetched = str(data.get("fetchedAt", "")) if isinstance(data, dict) else ""
    fresh = False
    if fetched:
        try:
            fresh = (datetime.now() - datetime.fromisoformat(fetched)).total_seconds() < SCHOOL_EVENTS_TTL
        except ValueError:
            fresh = False
    if (fresh and not force) or demo_mode.active():
        return {"ok": True, "items": data.get("items", []) if isinstance(data, dict) else [], "fetchedAt": fetched, "cached": True}
    with _school_events_lock:
        try:
            import dgist_api

            if not dgist_api.has_key():
                return {"ok": False, "items": data.get("items", []) if isinstance(data, dict) else [], "needsKey": True}
            result = dgist_api.fetch_notices(rows=40)
            payload = {"fetchedAt": now_iso(), "items": result.get("items", [])}
            workspace.root.mkdir(parents=True, exist_ok=True)
            atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            return {"ok": True, **payload}
        except Exception as exc:
            return {
                "ok": False,
                "items": data.get("items", []) if isinstance(data, dict) else [],
                "message": str(exc),
            }


# 같은 행사인지 볼 때 빼는 말: 제목 앞 꼬리표·시기·흔한 낱말은 행사마다 다 들어 있어 구분에 쓸모가 없다
_EVENT_STOP_WORDS = {
    "세미나", "seminar", "안내", "개최", "신청", "마감", "접수", "참가", "참여", "모집", "공지", "알림",
    "fall", "spring", "summer", "winter", "semester", "가을학기", "봄학기", "학기", "prof", "교수", "박사",
    "dept", "department", "of", "the", "and", "for", "in", "on", "at", "to", "with",
    "jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "sept", "oct", "nov", "dec",
    "mon", "tue", "wed", "thu", "fri", "sat", "sun", "today", "reminder", "re", "fw", "fwd",
}


def _event_tokens(subject: str) -> set[str]:
    """제목에서 행사를 가려 주는 낱말만. '[(D-6!)마감 전 빨리 신청하세요…]' 같은 괄호 꼬리표는 통째로 뺀다."""
    text = str(subject or "").lower()
    text = re.sub(r"^\s*(re|fw|fwd)\s*:\s*", "", text)
    text = re.sub(r"\[[^\]]*\]|\([^)]*\)|<[^>]*>|＜[^＞]*＞|【[^】]*】", " ", text)
    words = re.findall(r"[0-9a-z가-힣]+", text)
    return {w for w in words if len(w) >= 2 and not w.isdigit() and w not in _EVENT_STOP_WORDS}


def _same_event(a: set[str], b: set[str]) -> bool:
    if len(a) < 2 or len(b) < 2:
        return False
    return len(a & b) / min(len(a), len(b)) >= 0.6


def _mark_events(emails: list[dict[str, Any]], config: dict[str, Any], school_events: list[dict[str, Any]] | None = None) -> None:
    """메일마다 행사 날짜를 채우고, 캘린더에 올릴 만한지(calendar) 표시한다."""
    import email_reader

    words = _interest_words(config)
    # 분야를 하나도 안 고르고 '세미나·특강' 만 골랐으면 세미나를 다 올린다 (그 사람은 세미나 전부를 원한 것)
    topic_words = [w for w in words if w not in _GENERIC_TALK_WORDS] or words
    for mail in emails:
        if not isinstance(mail, dict) or mail.get("folder") in ("sent", "draft", "trash", "spam"):
            continue
        if not mail.get("eventDate"):
            guessed = email_reader.guess_event_date(
                str(mail.get("subject", "")), str(mail.get("body", "")), str(mail.get("date", ""))
            )
            if guessed:
                mail["eventDate"] = guessed
                mail["eventGuessed"] = True
                end = email_reader.guess_event_end(
                    str(mail.get("subject", "")), str(mail.get("body", "")), guessed, str(mail.get("date", ""))
                )
                if end:
                    mail["eventEnd"] = end
                    days = email_reader.guess_event_days(
                        str(mail.get("subject", "")), str(mail.get("body", "")), guessed, end, str(mail.get("date", ""))
                    )
                    if days:
                        mail["eventDays"] = days
        if not mail.get("eventDate"):
            continue
        # 세미나면 연사·발표 제목·장소 (캘린더 상세와 구글 캘린더 '장소'·'설명' 에 쓴다)
        if "seminar" not in mail:
            mail["seminar"] = email_reader.guess_seminar_info(str(mail.get("subject", "")), str(mail.get("body", "")))
        head = f"{mail.get('subject', '')} {mail.get('fromName', '')} {mail.get('fromEmail', '')}".lower()
        hits = [w for w in words if _word_hit(w, head)]
        school = any(w in head for w in _SCHOOL_EVENT_WORDS)
        mail["interestHits"] = hits[:4]
        mail["schoolEvent"] = school
        if mail.get("isReply") or re.match(r"^\s*(re|답장|회신)\s*:", str(mail.get("subject", "")), re.IGNORECASE):
            # 답장은 일정 안내가 아니라 주고받는 말이다. '[특별근로장학] 근로시간 변경 요청' 답장이 관심사 '장학' 과
            # 본문 날짜로 캘린더에 올라갔다(2026-10-28). 분류의 '답신' 과 같은 기준
            mail["calendar"] = False
        elif any(w in str(mail.get("subject", "")).lower() for w in email_reader._TALK_WORDS):
            # 세미나: 설정에서 고른 분야와 맞을 때만 (학교 전체 행사는 그대로). Gemini 점수는 보지 않는다:
            # 분야를 골랐는데도 점수 하나로 다른 학과 세미나가 올라오면 고른 뜻이 없어진다
            mail["calendar"] = bool(school or any(w in topic_words for w in hits))
        else:
            # Gemini 가 매긴 점수가 있으면 그것도 인정한다
            mail["calendar"] = bool(hits or school or (mail.get("score") or 0) >= 5)

    # 같은 행사를 여러 번 알린다(미리 알림·장소 수정·당일 알림). 같은 날 같은 행사는 가장 새 메일 하나만.
    def event_key(mail: dict[str, Any]) -> tuple[str, str]:
        title = str(mail.get("subject", "")).lower()
        title = re.sub(r"^\s*(re|fw|fwd)\s*:\s*", "", title)
        title = re.sub(r"<[^>]*>|\(today\)|\[today\]|오늘", "", title)
        title = re.sub(r"[\s\W_]+", "", title)
        # 앞 28자: 같은 행사의 재공지는 제목 앞부분이 같고, 같은 학과의 다른 세미나는
        # 시각(4:30PM / 2:30PM)이나 종류가 앞쪽에서 갈린다 (실제 메일로 확인)
        return (str(mail.get("eventDate", ""))[:10], title[:28])

    def better(a: dict[str, Any], b: dict[str, Any]) -> bool:
        """a 가 b 보다 남길 만한가: 시각까지 적힌 것 먼저, 그다음 새 메일."""
        a_time, b_time = "T" in str(a.get("eventDate", "")), "T" in str(b.get("eventDate", ""))
        if a_time != b_time:
            return a_time
        return str(a.get("date", "")) > str(b.get("date", ""))

    # 2026-10-09: 같은 세미나를 '[(D-12!)…]', '[(D-7!)…]', '[(D-6!)…]', '[마감 전…]' 처럼 앞 꼬리표만 바꿔
    # 네 번 보내서 캘린더에 네 개가 찍혔다(앞 28자가 달라서). 괄호 꼬리표를 뺀 낱말이 60% 이상 겹치면 같은 행사로 본다.
    groups: list[dict[str, Any]] = []  # {date, key, tokens, mail}
    for mail in emails:
        if not isinstance(mail, dict) or not mail.get("calendar"):
            continue
        key = event_key(mail)
        tokens = _event_tokens(str(mail.get("subject", "")))
        found = next(
            (g for g in groups if g["date"] == key[0] and (g["key"] == key or _same_event(g["tokens"], tokens))),
            None,
        )
        if found is None:
            groups.append({"date": key[0], "key": key, "tokens": tokens, "mail": mail})
        elif better(mail, found["mail"]):
            found["mail"]["calendar"] = False
            found.update(key=key, tokens=tokens | found["tokens"], mail=mail)
        else:
            mail["calendar"] = False
            found["tokens"] |= tokens

    # 학교 공식 행사(공공데이터 API)와 같은 날 같은 행사면 메일 쪽은 빼고 공식 것을 남긴다
    for ev in school_events or []:
        start, end = str(ev.get("start", "")), str(ev.get("end", "") or ev.get("start", ""))
        tokens = _event_tokens(str(ev.get("title", "")))
        if not start:
            continue
        for g in groups:
            if start <= g["date"] <= end and _same_event(tokens, g["tokens"]):
                g["mail"]["calendar"] = False
                g["mail"]["schoolEventId"] = ev.get("id")


# 답장할 메일(email_reader.replies_needed)에서 뺄 메일: 학생이 '답장 안 해도 돼요' 한 것(dismissed)과
# 이 앱으로 답장을 보낸 것(replied — 보낸 편지함 사본은 다음 메일 새로고침 때 오므로 그사이에도 사라지게). 60일 지나면 지운다.
_reply_state_lock = threading.Lock()


def _reply_state_path(workspace: UserWorkspace) -> Path:
    return workspace.root / "reply_state.json"


def read_reply_state(workspace: UserWorkspace) -> dict[str, dict[str, str]]:
    data = read_json(_reply_state_path(workspace), {})
    data = data if isinstance(data, dict) else {}
    return {key: dict(data.get(key) or {}) if isinstance(data.get(key), dict) else {} for key in ("dismissed", "replied")}


def mark_reply_state(workspace: UserWorkspace, kind: str, mail_ids: list[str], on: bool = True) -> None:
    from datetime import timedelta

    now = datetime.now()
    cutoff = (now - timedelta(days=60)).isoformat(timespec="seconds")
    with _reply_state_lock:
        state = read_reply_state(workspace)
        for mail_id in mail_ids:
            if on:
                state[kind][mail_id] = now.isoformat(timespec="seconds")
            else:
                state[kind].pop(mail_id, None)
        for key in state:
            state[key] = {k: v for k, v in state[key].items() if str(v) >= cutoff}
        atomic_write_text(_reply_state_path(workspace), json.dumps(state, ensure_ascii=False, indent=2))


_auth_code_memo: dict[tuple[str, int], str] = {}
# 메일 가져오기가 잘 끝나면 부를 것들 (app 이 넣는다: 인증번호 자동 복사). web_ui 는 app 을 부를 수 없어 이렇게 잇는다
MAIL_FETCHED_HOOKS: list = []


def auth_code_of(mail: dict) -> str:
    """메일 한 통의 인증번호 (없으면 ''). 같은 메일은 다시 훑지 않는다 — 목록은 5분마다 새로 읽힌다."""
    body = str(mail.get("body") or "")
    if not body.strip() and mail.get("bodyHtml"):
        body = html.unescape(re.sub(r"<[^>]+>", " ", str(mail.get("bodyHtml"))))
    key = (str(mail.get("id") or ""), len(body))
    if key not in _auth_code_memo:
        import email_reader

        if len(_auth_code_memo) > 5000:
            _auth_code_memo.clear()
        _auth_code_memo[key] = email_reader.find_auth_code(str(mail.get("subject") or ""), body)
    return _auth_code_memo[key]


def get_emails(workspace: UserWorkspace) -> dict[str, Any]:
    stamp = (
        str(workspace.emails_log),
        _file_stamp(workspace.emails_log),
        _file_stamp(workspace.config_path),
        _file_stamp(_school_events_path(workspace)),  # 학교 행사가 새로 오면 메일 행사 중복도 다시 본다
        _file_stamp(_reply_state_path(workspace)),
        _file_stamp(_meal_state_path(workspace)),  # 창고에서 '신청했어요' 하면 그 메일 행사는 캘린더에서 뺀다
    )
    if _emails_cache.get("key") == stamp and _emails_cache.get("data") is not None:
        return _emails_cache["data"]

    data = read_json(workspace.emails_log, None)
    if data is None and workspace.emails_log.exists() and _emails_cache.get("data") is not None:
        # 쓰는 중이라 못 읽었다. 메일함이 텅 비어 보이지 않게 직전 목록을 준다 (도장은 그대로 두어 다음에 다시 읽음)
        return _emails_cache["data"]
    if not isinstance(data, dict):
        data = {}
    emails = data.get("emails", []) if isinstance(data.get("emails"), list) else []
    try:
        _mark_events(emails, read_config(workspace), read_school_events(workspace))
        # 창고에서 '신청했어요' 한 행사는 내 일정(🍱)으로 들어가 있다. 같은 날 메일 세미나 칸이 또 찍히지 않게 뺀다
        registered = _meal_registered_mail_ids(workspace)
        for mail in emails:
            if isinstance(mail, dict) and str(mail.get("id")) in registered:
                mail["calendar"] = False
    except Exception as exc:
        print(f"[메일] 행사 날짜를 고르지 못했습니다: {exc}")
    # 창고 '밥 주는 행사': 본문이 있어야 뽑을 수 있어 본문을 떼기 전에 여기서 기록으로 뽑아 둔다 (메일 목록과 같은 도장으로 캐시)
    try:
        import meal_events

        meal_records = meal_events.records_of(emails)
    except Exception as exc:
        meal_records = []
        print(f"[메일] 밥 주는 행사를 고르지 못했습니다: {exc}")
    listed = [
        {k: v for k, v in mail.items() if k not in _EMAIL_BODY_FIELDS}
        for mail in emails
        if isinstance(mail, dict)
    ]
    # 예전에 받아 둔 Blackboard 알림 메일은 미리보기가 CSS 로 시작한다. 다시 받지 않고 여기서 걷어 낸다.
    from email_reader import strip_css_text

    by_id = {str(m.get("id")): m for m in emails if isinstance(m, dict)}
    for item in listed:
        snippet = str(item.get("snippet") or "")
        if snippet.startswith("@") or "{" in snippet[:200]:
            body = str((by_id.get(str(item.get("id"))) or {}).get("body") or snippet)
            item["snippet"] = strip_css_text(body)[:300]
        elif "&" in snippet and re.search(r"&(?:[a-z]+|#\d+);", snippet):
            item["snippet"] = html.unescape(snippet).replace("\xa0", " ")
    # 답장할 메일: 화면은 replyAsk(회신을 바라는 문장)가 있는 메일을 대시보드·'답장할 메일' 거르기에 보인다
    try:
        import email_reader

        reply_state = read_reply_state(workspace)
        raw_config = read_json(workspace.config_path, {})
        me = str(raw_config.get("SCHOOL_EMAIL") or "") if isinstance(raw_config, dict) else ""
        need = email_reader.replies_needed([m for m in emails if isinstance(m, dict)], me, skip=set(reply_state["replied"]))
        for item in listed:
            info = need.get(str(item.get("id")))
            if info:
                item["replyAsk"] = info["ask"]
                item["replyDays"] = info["days"]
                # '안 해도 돼요' 한 메일도 문장은 준다 — 읽기 창에서 '다시 넣기' 로 되돌릴 수 있게
                if str(item.get("id")) in reply_state["dismissed"]:
                    item["replyDismissed"] = True
    except Exception as exc:
        print(f"[메일] 답장할 메일을 고르지 못했습니다: {exc}")
    # 인증번호: 목록·읽기 창에서 바로 복사하게 본문에서 골라 둔다 (내가 보낸 메일·임시 보관함은 빼고)
    try:
        for item in listed:
            if item.get("folder") in ("sent", "draft"):
                continue
            mail = by_id.get(str(item.get("id"))) or {}
            code = auth_code_of(mail)
            if code:
                item["authCode"] = code
    except Exception as exc:
        print(f"[메일] 인증번호를 고르지 못했습니다: {exc}")
    result = {
        "updatedAt": data.get("updatedAt"),
        "briefing": data.get("briefing", ""),
        "interests": data.get("interests", ""),
        "contacts": data.get("contacts", []) if isinstance(data.get("contacts"), list) else [],
        "emails": listed,
    }
    _emails_cache.update(key=stamp, data=result, meal_records=meal_records)
    return result


# ===== 밥 주는 행사 (창고) =====
# 신청했다고 표시한 행사: {"registered": {행사 id: {mailIds, at, myEventId, google: {calendar, eventId}}}}.
# 같은 행사의 재공지가 새로 오면 묶음의 대표 메일이 바뀌므로, 메일 id 가 하나라도 겹치면 같은 행사로 본다.
_meal_state_lock = threading.Lock()


def _meal_state_path(workspace: UserWorkspace) -> Path:
    return workspace.root / "meal_events.json"


def read_meal_state(workspace: UserWorkspace, strict: bool = False) -> dict[str, Any]:
    """신청 기록. strict=True 는 고쳐 쓰거나 켜고 끄려고 읽을 때: 못 열면 ValueError — 예전엔 다른 프로그램이 잠깐 잡은 파일을
    빈 기록으로 보고 덮어 앞서 한 신청이 모두 사라졌다(2026-12-23 3차 확인). 화면에 보여 줄 때는 못 열면 빈 값."""
    try:
        data = load_user_data(_meal_state_path(workspace), {})
    except ValueError:
        if strict:
            raise
        data = {}
    reg = data.get("registered") if isinstance(data, dict) else None
    # googleLeft: 신청을 풀었지만 구글 캘린더에서는 못 지운 일정
    #   {행사 id: {calendar, calendarId, eventKey, mailIds, title, date, at, reason}}.
    # 예전엔 삭제가 실패해도(인터넷 끊김·구글 연결 끊음) 기록을 지워 앱에서 다시 지울 길이 없었다(점검 26번).
    left = data.get("googleLeft") if isinstance(data, dict) else None
    return {
        "registered": {k: v for k, v in (reg or {}).items() if isinstance(v, dict)},
        "googleLeft": {k: v for k, v in (left or {}).items() if isinstance(v, dict)},
    }


def _write_meal_state(workspace: UserWorkspace, state: dict[str, Any]) -> None:
    body = {"registered": state.get("registered") or {}}
    if state.get("googleLeft"):
        body["googleLeft"] = state["googleLeft"]
    save_user_data(_meal_state_path(workspace), body)  # 깨진 파일은 .broken-<시각> 으로 남긴 뒤 쓴다


def _meal_update_state(workspace: UserWorkspace, change: Any) -> None:
    """파일을 이 자리에서 다시 읽어 change 로 고치고, 고친 것이 있을 때만 쓴다.
    구글을 부른 뒤에 쓸 때 쓴다: 그사이 다른 프로세스(하루 한 번 동기화)나 다른 요청이 넣은 신청을 옛 내용으로 덮지 않게.
    구글은 이 잠금 밖에서 부른다 — 예전엔 잠금을 쥔 채 불러, 구글이 느리면 신청 단추가 남은 수만큼 묶였다."""
    with _meal_state_lock:
        state = read_meal_state(workspace, strict=True)
        if change(state):
            _write_meal_state(workspace, state)


def _meal_state_now(workspace: UserWorkspace) -> dict[str, Any]:
    """켜고 끄기 시작할 때 읽는 기록. 다른 단추가 파일을 바꿔 끼우는 순간과 겹치지 않게 같은 잠금 안에서 읽는다 —
    예전엔 그 순간을 빈 기록으로 봐서 '풀었어요' 인데 신청이 그대로 남았다(3차 확인)."""
    with _meal_state_lock:
        return read_meal_state(workspace, strict=True)


def _meal_my_event_id(workspace: UserWorkspace, item_id: str) -> str:
    """이 행사로 내 일정에 이미 들어 있는 일정 id. 기록 파일이 깨졌거나 기록만 못 쓴 뒤 다시 누르면 내 일정이 둘이 됐다."""
    if not item_id:
        return ""
    events = get_my_events(workspace, strict=True)["events"]
    return next((str(e["id"]) for e in events if str(e.get("mealKey") or "") == item_id[:40]), "")


# 못 지운 까닭. 화면이 종류마다 다음에 무엇을 할지 한 줄로 알린다(web/app.js MEAL_LEFT_TAIL).
# 이 종류가 한 번 나면 다른 일정도 같은 까닭으로 실패하므로 그 차례는 거기서 멈춘다(구글이 응답하지 않을 때 남은 수만큼 기다리지 않게).
_MEAL_STOP_REASONS = {"offline", "notConnected", "reconnect", "appBroken", "server"}


def _google_error_text(exc: BaseException) -> str:
    """캘린더 단추가 보일 글. 앱의 구글 프로젝트가 지워진 403 은 HttpError 원문(영어·주소) 대신 사람 말로."""
    from calendar_sync import GOOGLE_APP_BROKEN, google_app_broken

    return GOOGLE_APP_BROKEN if google_app_broken(exc) else str(exc)


def _meal_google_reason(exc: BaseException) -> str:
    """구글 오류를 짧은 종류로: offline · reconnect · server · otherAccount · appBroken · error."""
    import calendar_sync

    text = str(exc)
    low = text.lower()
    broken = calendar_sync.google_app_broken
    if broken(exc) or "앱 쪽 문제" in text:
        return "appBroken"
    try:
        from google.auth.exceptions import RefreshError, TransportError
    except ImportError:  # pragma: no cover
        RefreshError = TransportError = ()  # type: ignore[assignment]
    if TransportError and isinstance(exc, TransportError):
        return "offline"
    if RefreshError and isinstance(exc, RefreshError) and (
        getattr(exc, "retryable", False)
        or any(key in low for key in ("internal_failure", "temporarily_unavailable"))
        or not low.strip() or low.lstrip().startswith("<")  # 502·503 을 HTML 이나 빈 답으로 줄 때
    ):
        return "server"  # 구글 토큰 서버가 잠깐 아픈 것. 예전엔 '다시 연결하면' 이라고 안내했다
    if (RefreshError and isinstance(exc, RefreshError)) or "인증이 만료" in text:
        return "reconnect"
    status = getattr(getattr(exc, "resp", None), "status", None)
    if status is not None:
        status = int(status)
        if status == 401:
            return "reconnect"
        if status == 404:
            return "otherAccount"
        return "error"
    if isinstance(exc, (TimeoutError, ConnectionError, OSError)) or any(
        key in exc.__class__.__name__ for key in ("ServerNotFound", "Timeout")
    ):
        return "offline"
    return "error"


def _meal_find_calendar(service, info: dict[str, Any], fallback_name: str) -> str:
    """지울 일정이 있는 캘린더 id. 지금 연결된 계정에서 못 찾으면 ''. 찾기만 하고 새로 만들지 않는다.

    예전엔 calendar_sync.delete_meal_event 가 find_or_create_calendar 로 지웠다. 다른 구글 계정으로 연결했거나 전용 캘린더를
    지운 뒤면 빈 캘린더를 새로 만들고 '0개 지움' 을 성공으로 쳐서, 원래 계정의 일정은 남고 기록만 사라졌다(검토 1번).
    신청할 때 적어 둔 캘린더 id 로 찾는다. id 가 없는 예전 기록(1.12.69 까지)은 이름으로 찾는다.
    계정을 refresh_token 으로 가리지 않는다: 같은 계정으로 다시 연결해도 토큰이 바뀌어, 정작 지워야 할 때 못 지운다."""
    calendar_id = str(info.get("calendarId") or "")
    if calendar_id:
        try:
            # 좁은 권한(app.created)에서도 되는 호출로 본다 (calendar_sync._can_use_calendar 와 같다)
            service.events().list(calendarId=calendar_id, maxResults=1, fields="items(id)").execute()
            return calendar_id
        except Exception as exc:
            if str(getattr(getattr(exc, "resp", None), "status", "")) in ("403", "404", "410"):
                return ""
            raise
    name = str(info.get("calendar") or fallback_name).strip()
    page_token = None
    while True:
        resp = service.calendarList().list(pageToken=page_token, minAccessRole="writer").execute()
        for entry in resp.get("items", []):
            if (entry.get("summary") or "").strip() == name:
                return str(entry["id"])
        page_token = resp.get("nextPageToken")
        if not page_token:
            return ""


def _meal_google_delete(
    workspace: UserWorkspace, event_key: str, info: dict[str, Any], fallback_name: str
) -> tuple[bool, str, str]:
    """구글 캘린더에서 신청 일정을 지운다. (지웠나, 못 지운 까닭, 지운 캘린더 id).
    캘린더는 있는데 일정이 없으면 이미 지운 것이라 성공이다."""
    if not _google_calendar_ready(workspace):
        return False, "notConnected", ""
    try:
        import calendar_sync

        service = calendar_sync.get_calendar_service(str(workspace.token_path))
        calendar_id = _meal_find_calendar(service, info, fallback_name)
        if not calendar_id:
            # 넣기 응답을 못 받아 '넣었을지 모름'(maybe)으로 적어 둔 것인데 그 캘린더조차 없으면 넣힌 일정도 없다
            if info.get("maybe") and not info.get("calendarId"):
                return True, "", ""
            return False, "otherAccount", ""
        for old in calendar_sync._find_by_key(service, calendar_id, calendar_sync.meal_event_key(event_key)):
            try:
                service.events().delete(calendarId=calendar_id, eventId=old["id"]).execute()
            except Exception as exc:
                if str(getattr(getattr(exc, "resp", None), "status", "")) not in ("404", "410"):  # 그사이 지워졌으면 됐다
                    raise
        return True, "", calendar_id
    except Exception as exc:
        return False, _meal_google_reason(exc), ""


def _meal_left_match(left: dict[str, Any], item_id: str, mail_ids: Any, calendar_id: str = "") -> str:
    """못 지운 기록 중 이 행사의 것. 재공지로 행사 id 가 바뀌어도 메일 id 가 겹치면 같은 행사다 (_meal_registered_key 와 같다).
    두 계정에 하나씩 남았으면(_meal_left_put) 지금 캘린더의 것을 먼저 고른다."""
    ids = {str(i) for i in mail_ids or []}
    hits = [
        key
        for key, entry in left.items()
        if key == item_id or key.split("#", 1)[0] == item_id or ids & {str(i) for i in entry.get("mailIds") or []}
    ]
    if calendar_id:
        for key in hits:
            if str(left[key].get("calendarId") or "") == calendar_id:
                return key
    return hits[0] if hits else ""


def _meal_left_put(left: dict[str, Any], key: str, record: dict[str, Any]) -> str:
    """못 지운 기록을 넣는다. 같은 행사가 다른 캘린더(다른 구글 계정)에도 남아 있으면 덮지 않고 '<id>#2' 로 따로 둔다.
    예전엔 A 계정에 남은 채 B 계정에서 신청·풀기를 하면 열쇠가 같아 A 기록이 사라졌다(검토 10번)."""
    calendar_id = str(record.get("calendarId") or "")
    slot, n = key, 1
    while slot in left and str(left[slot].get("calendarId") or "") != calendar_id:
        n += 1
        slot = f"{key}#{n}"
    left[slot] = record
    return slot


def _meal_left_record(google: dict[str, Any], entry: dict[str, Any], event_key: str, reason: str, fallback_name: str) -> dict[str, Any]:
    record = {
        "calendar": google.get("calendar") or fallback_name,
        "calendarId": google.get("calendarId", ""),
        "eventKey": event_key,
        "mailIds": list(entry.get("mailIds") or []),
        "title": entry.get("title", ""),
        "date": entry.get("date", ""),
        "at": now_iso(),
        "reason": reason,
    }
    if google.get("maybe"):
        record["maybe"] = True
    return record


def _meal_needs_google(state: dict[str, Any]) -> bool:
    return bool(state["googleLeft"]) or any(
        (e.get("google") or {}).get("eventId") == "left-over" for e in state["registered"].values()
    )


# 구글에 남은 일정의 안내·기록은 행사 30일 뒤에 접는다 (2026-12-23 사용자: "응, 30일 뒤에 저절로 없애줘").
# 앱 안의 googleLeft 만 없앤다. 신청 기록·내 일정·구글의 지난 일정은 그대로 둔다.
# 구글을 영영 다시 연결하지 않는 사람이 '남아 있어요' 줄을 계속 보지 않게 하려는 것이라, 구글 연결과 상관없이 돈다.
MEAL_LEFT_KEEP_DAYS = 30


def _meal_today() -> date:
    return date.today()


def _meal_left_day(entry: dict[str, Any]) -> date | None:
    """셀 날짜: 행사 날짜, 없거나 깨졌으면 못 지운 때(at). 둘 다 없으면 None(그대로 둔다)."""
    for raw in (entry.get("date"), entry.get("at")):
        try:
            return date.fromisoformat(str(raw or "")[:10])
        except ValueError:
            continue
    return None


def _meal_left_expired(entry: dict[str, Any], today: date) -> bool:
    day = _meal_left_day(entry)
    return day is not None and (today - day).days >= MEAL_LEFT_KEEP_DAYS


def _meal_expire_left(workspace: UserWorkspace) -> int:
    """30일 지난 못 지운 기록을 없앤다. 없앨 것이 있을 때만 파일을 쓴다(화면이 목록을 읽을 때마다 쓰지 않게)."""
    today = _meal_today()
    if not any(_meal_left_expired(e, today) for e in read_meal_state(workspace)["googleLeft"].values()):
        return 0
    gone: list[str] = []

    def change(st: dict[str, Any]) -> bool:
        for key in [k for k, e in st["googleLeft"].items() if _meal_left_expired(e, today)]:
            st["googleLeft"].pop(key)
            gone.append(key)
        return bool(gone)

    _meal_update_state(workspace, change)
    return len(gone)


_meal_retry_guard = threading.Lock()
_meal_retry_thread: threading.Thread | None = None


def retry_meal_google_deletes(workspace: UserWorkspace) -> dict[str, Any]:
    """못 지운 신청 일정을 다시 지우고, 남은 일정을 이어받은 신청(left-over)은 진짜 일정 id 로 맞춘다.

    - 구글이 준비되지 않았으면 묻지 않는다(체험 중에도 _google_calendar_ready 가 False 라 바깥 요청 0건).
    - 연결·시간 초과·토큰 오류가 한 번 나면 그 차례는 거기서 멈춘다.
    - 지운 것·맞춘 것이 있을 때만 파일을 쓴다. 예전엔 실패할 때마다 시각을 적어 써서, 새 메일이 없어도 dataStamp 가
      바뀌어 화면이 전부 다시 받았다(1.12.69 '바뀐 것이 있을 때만 받기' 가 무력해짐, 검토 3번).
    - 구글을 잠금 밖에서 부르므로 그사이 같은 행사를 누를 수 있다(검토 9번). 쓸 때 그사이 바뀐 것을 보고 바로잡고,
      바로잡을 것이 생기면 한 차례 더 돈다(최대 3차례). 단추는 막지 않는다.
    """
    if not _meal_retry_guard.acquire(blocking=False):
        return {"removed": 0, "fixed": 0, "busy": True}
    try:
        total = {"removed": 0, "fixed": 0, "left": 0, "stopped": ""}
        for _ in range(3):
            out = _meal_retry_pass(workspace)
            total["removed"] += out["removed"]
            total["fixed"] += out["fixed"]
            total["left"], total["stopped"] = out["left"], out["stopped"]
            if not out["again"]:
                break
        return total
    finally:
        _meal_retry_guard.release()


def _meal_retry_pass(workspace: UserWorkspace) -> dict[str, Any]:
    _meal_expire_left(workspace)  # 30일 지난 것은 구글에 묻지 않고 접는다
    state = read_meal_state(workspace)
    pending = state["googleLeft"]
    waiting = {k: e for k, e in state["registered"].items() if (e.get("google") or {}).get("eventId") == "left-over"}
    if not (pending or waiting) or not _google_calendar_ready(workspace):
        return {"removed": 0, "fixed": 0, "left": len(pending), "stopped": "", "again": False}
    cal_name = read_config(workspace).get("GCAL_CALENDAR_NAME", "DGIST 메일 일정")
    done: list[tuple[str, Any, str, str]] = []  # (기록 열쇠, 적힌 시각, 일정 열쇠, 지운 캘린더 id)
    stopped = ""
    for key, info in pending.items():
        event_key = str(info.get("eventKey") or key)
        ok, reason, calendar_id = _meal_google_delete(workspace, event_key, info, cal_name)
        if ok:
            done.append((key, info.get("at"), event_key, calendar_id))
        elif reason in _MEAL_STOP_REASONS:
            stopped = reason
            break

    fixed: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}  # 신청 열쇠 → (새 구글 값, 맞추기 전 값)
    if waiting and not stopped:
        import calendar_sync

        items = _meal_items(workspace)
        for key, entry in waiting.items():
            ids = {str(i) for i in entry.get("mailIds") or []}
            item = next((it for it in items if it.get("id") == key or ids & {str(i) for i in it.get("mailIds") or []}), None)
            if item is None:
                continue  # 행사가 목록에서 빠졌다. 풀 때 남은 일정을 지운다
            google = entry.get("google") or {}
            event_key = str(google.get("eventKey") or key)
            calendar = str(google.get("calendar") or cal_name)
            try:
                res = calendar_sync.upsert_meal_event(dict(item, id=event_key), [], calendar, str(workspace.token_path))
            except Exception as exc:
                if _meal_google_reason(exc) in _MEAL_STOP_REASONS:
                    stopped = _meal_google_reason(exc)
                    break
                continue
            if res.get("ok"):
                saved = calendar_sync._load_saved_calendars(str(workspace.token_path))
                fixed[key] = (
                    {"calendar": res.get("calendar", calendar), "calendarId": saved.get(calendar, ""),
                     "eventId": res.get("eventId", ""), "eventKey": event_key},
                    google,
                )

    again = False
    if done or fixed:
        def change(st: dict[str, Any]) -> bool:
            nonlocal again
            hit = False
            left, registered = st["googleLeft"], st["registered"]
            for key, at, event_key, calendar_id in done:
                # 그사이 같은 행사를 다시 풀어 새로 적힌 기록이면 두고 본다
                if key in left and left[key].get("at") == at:
                    left.pop(key)
                    hit = True
                # 지우는 사이 같은 행사를 다시 신청해 같은 캘린더·같은 열쇠로 넣었으면, 방금 지운 것이 그 일정일 수 있다.
                # 예전엔 '넣었어요' 인데 구글에는 0개였다(검토 9번 R1). 다시 맞출 것으로 돌려 다음 차례에 넣는다
                for reg_key, entry in registered.items():
                    g = entry.get("google") or {}
                    if (
                        calendar_id and g.get("eventId") and g.get("eventId") != "left-over"
                        and str(g.get("eventKey") or reg_key) == event_key
                        and str(g.get("calendarId") or calendar_id) == calendar_id
                    ):
                        g["eventId"] = "left-over"
                        again = hit = True
            for key, (google, before) in fixed.items():
                entry = registered.get(key)
                g = (entry or {}).get("google") or {}
                if entry and g.get("eventId") == "left-over" and str(g.get("eventKey") or key) == google["eventKey"]:
                    entry["google"] = google
                    hit = True
                    # 이어받은 일정이 다른 캘린더(다른 계정)에 있었다면 그쪽은 이제 겹친 것이라 지울 것으로 남긴다 (검토 10번 5b)
                    old_cal = str(before.get("calendarId") or "")
                    if old_cal and old_cal != google["calendarId"]:
                        _meal_left_put(left, key, _meal_left_record(before, entry, google["eventKey"], "otherAccount", cal_name))
                    continue
                same = any(
                    str((e.get("google") or {}).get("eventKey") or k) == google["eventKey"]
                    and str((e.get("google") or {}).get("calendarId") or google["calendarId"]) == google["calendarId"]
                    for k, e in registered.items()
                )
                if not same:
                    # 맞추는 사이 신청을 풀었다. 방금 넣은 일정은 기록 없이 남으니 지울 것으로 적는다 (검토 9번 R2)
                    _meal_left_put(left, key, _meal_left_record(google, waiting[key], google["eventKey"], "error", cal_name))
                    again = hit = True
            return hit

        _meal_update_state(workspace, change)
    if not stopped and not again:
        # 이 차례를 도는 사이 새로 생긴 일(다른 단추·다른 프로세스)이 있으면 한 번 더
        now = read_meal_state(workspace)
        news = set(now["googleLeft"]) - set(pending)
        news |= {k for k, e in now["registered"].items() if (e.get("google") or {}).get("eventId") == "left-over"} - set(waiting)
        again = bool(news)
    removed = len(done)
    return {"removed": removed, "fixed": len(fixed), "left": len(pending) - removed, "stopped": stopped, "again": again}


def start_meal_google_retry(workspace: UserWorkspace, log_key: str | None = None) -> None:
    """retry_meal_google_deletes 를 뒤에서 한 번. 신청 단추와 메일 작업 마무리가 구글을 기다리지 않게 (검토 2번).
    할 일이 없으면 스레드도 만들지 않는다."""
    global _meal_retry_thread
    try:
        if not _meal_needs_google(read_meal_state(workspace)):
            return
    except Exception:
        return
    if _meal_retry_thread is not None and _meal_retry_thread.is_alive():
        return
    key = log_key or workspace.user_id

    def run() -> None:
        try:
            # 다른 다시 지우기가 돌고 있으면(바로 그 차례가 저장한 뒤 단추가 저장한 경우, 검토 13번) 끝나길 기다렸다 다시 본다.
            # 뒤에서 도는 스레드라 기다려도 단추는 막히지 않는다
            for _ in range(60):
                out = retry_meal_google_deletes(workspace)
                if not out.get("busy"):
                    break
                time.sleep(0.5)
            if out.get("removed"):
                append_log(key, f"[캘린더] 신청을 푼 밥 행사 {out['removed']}개를 구글 캘린더에서 뺐습니다.")
        except Exception as exc:
            append_log(key, f"[캘린더] 신청을 푼 밥 행사를 구글에서 다시 빼지 못했습니다: {exc}")

    _meal_retry_thread = threading.Thread(target=run, name="meal-google-retry", daemon=True)
    _meal_retry_thread.start()


def _meal_registered_key(item: dict[str, Any], registered: dict[str, Any]) -> str:
    if item.get("id") in registered:
        return str(item["id"])
    ids = set(item.get("mailIds") or [])
    for key, entry in registered.items():
        if ids & set(entry.get("mailIds") or []):
            return key
    return ""


def _meal_registered_mail_ids(workspace: UserWorkspace) -> set[str]:
    """신청한 행사의 메일들. 메일 일정 자동 동기화는 이것을 건너뛴다(신청한 일정이 따로 들어가 있으므로)."""
    ids: set[str] = set()
    for entry in read_meal_state(workspace)["registered"].values():
        ids |= {str(i) for i in entry.get("mailIds") or []}
    return ids


def _google_calendar_ready(workspace: UserWorkspace) -> bool:
    if demo_mode.active() or not workspace.token_path.exists():
        return False
    try:
        import calendar_sync

        return bool(calendar_sync.has_calendar_scope(str(workspace.token_path)))
    except Exception:
        return False


def _meal_found_path(workspace: UserWorkspace) -> Path:
    """찾은 밥 행사 기록 (화면 서버가 쓴다). 메일이 60통 한도에 밀려나도 행사는 남게."""
    return workspace.root / "meal_found.json"


def _meal_scan_path(workspace: UserWorkspace) -> Path:
    """메일 작업이 하루 한 번 서버의 30일치를 다시 훑어 찾은 기록 (email_reader.scan_meal_mails 가 쓴다)."""
    return workspace.root / "meal_scan.json"


_meal_items_cache: dict[str, Any] = {}
_meal_found_lock = threading.Lock()


def _meal_items(workspace: UserWorkspace) -> list[dict[str, Any]]:
    """지금 메일 + 저장해 둔 기록 + 다시 훑은 기록을 합쳐 행사마다 하나로. 지금 메일에서 찾은 것은 저장해 둔다."""
    import meal_events

    get_emails(workspace)  # 메일이 바뀌었으면 다시 뽑는다
    current = list(_emails_cache.get("meal_records") or [])
    found_path, scan_path = _meal_found_path(workspace), _meal_scan_path(workspace)
    stamp = (
        id(_emails_cache.get("data")),
        _file_stamp(found_path),
        _file_stamp(scan_path),
        _file_stamp(_school_events_path(workspace)),
        date.today().isoformat(),
    )
    retry_at = _meal_items_cache.get("retryAt")  # 기록을 못 썼으면 1분 뒤에 다시 쓴다
    if _meal_items_cache.get("key") == stamp and not (retry_at and time.monotonic() >= retry_at):
        return _meal_items_cache["items"]
    today = date.today()
    scan_raw = read_json(scan_path, {})
    scanned = scan_raw.get("records") if isinstance(scan_raw, dict) else None
    scanned = [r for r in scanned or [] if isinstance(r, dict) and meal_events.record_alive(r, today)]
    alive_now = [r for r in current if meal_events.record_alive(r, today)]
    stored: list[dict[str, Any]] = []
    readable, saved = False, True
    with _meal_found_lock:  # 읽기부터 쓰기까지 한 줄로
        try:
            stored_raw = load_user_data(found_path, {})
            readable = True
            stored = stored_raw.get("records") if isinstance(stored_raw.get("records"), list) else []
            stored = [r for r in stored if isinstance(r, dict) and meal_events.record_alive(r, today)]
            keep = meal_events.merge_records(alive_now, stored)
            if keep != stored_raw.get("records"):
                save_user_data(found_path, {"updatedAt": datetime.now().isoformat(timespec="seconds"), "records": keep})
        except ValueError as exc:
            # 잠깐 못 열었으면 덮지 않는다 — 예전엔 빈 기록으로 보고 덮어, 메일이 밀려난 행사가 사라졌다
            saved = False
            print(f"[메일] 밥 행사 기록을 저장하지 못했습니다: {exc}")
    records = meal_events.merge_records(alive_now, stored, scanned)
    try:
        items = meal_events.collect(records, _same_event, _event_tokens, read_school_events(workspace), today=today)
    except Exception as exc:
        print(f"[메일] 밥 주는 행사를 고르지 못했습니다: {exc}")
        items = []
    kept_ids = {str(m.get("id")) for m in (_emails_cache.get("data") or {}).get("emails", []) if isinstance(m, dict)}
    for item in items:
        # 메일이 앱에 남아 있을 때만 '메일 보기' 를 보인다 (밀려난 메일·다시 훑어 찾은 메일은 열 수 없다)
        item["mailKept"] = item.get("mailId") in kept_ids
    stamp = stamp[:1] + (_file_stamp(found_path),) + stamp[2:]  # 방금 쓴 기록 파일의 새 도장
    if readable:  # 못 읽은 채 만든 목록은 기억하지 않는다. 다음 요청이 다시 읽는다
        _meal_items_cache.update(key=stamp, items=items, retryAt=None if saved else time.monotonic() + 60)
    return items


def get_meal_events(workspace: UserWorkspace) -> dict[str, Any]:
    import meal_events

    try:
        _meal_expire_left(workspace)
    except ValueError:
        pass  # 못 썼으면 다음에 접는다. 목록은 그대로 보인다
    items = [dict(it) for it in _meal_items(workspace)]
    registered = read_meal_state(workspace)["registered"]
    now = datetime.now()
    for item in items:
        key = _meal_registered_key(item, registered)
        item["registered"] = bool(key)
        if key:
            item["id"] = key
            google_id = (registered[key].get("google") or {}).get("eventId")
            # 이어받기만 한 것(left-over)은 아직 구글에 넣었다고 할 수 없다 (검토 11번)
            item["google"] = bool(google_id) and google_id != "left-over"
        item["signupClosed"] = meal_events.deadline_passed(item, now)
    left = [
        {"id": k, "title": v.get("title", ""), "date": v.get("date", ""), "at": v.get("at", ""),
         "reason": v.get("reason") or "error"}
        for k, v in read_meal_state(workspace)["googleLeft"].items()
    ]
    return {"ok": True, "items": items, "googleReady": _google_calendar_ready(workspace), "googleLeft": left}


_meal_busy: set[str] = set()
_meal_busy_lock = threading.Lock()


def set_meal_registered(workspace: UserWorkspace, payload: dict[str, Any]) -> dict[str, Any]:
    """'신청했어요' 를 누르면 내 일정(앱 캘린더)과, 구글이 연결돼 있으면 구글 캘린더에도 넣는다. 끄면 둘 다 뺀다.
    구글은 잠금 밖에서 부르고, 못 지운 일정 다시 지우기는 뒤에서 돈다(start_meal_google_retry)."""
    item_id = str(payload.get("id", "")).strip()
    turn_on = payload.get("on") is not False
    items = get_meal_events(workspace)["items"]
    item = next((it for it in items if it.get("id") == item_id), None)
    with _meal_busy_lock:
        if item_id in _meal_busy:
            raise ValueError("앞에서 누른 것을 아직 처리하고 있어요. 잠시 뒤에 다시 눌러 주세요.")
        _meal_busy.add(item_id)
    try:
        result = _meal_turn_on(workspace, item_id, item) if turn_on else _meal_turn_off(workspace, item_id, item)
    finally:
        with _meal_busy_lock:
            _meal_busy.discard(item_id)
    start_meal_google_retry(workspace)
    return result


def _meal_turn_on(workspace: UserWorkspace, item_id: str, item: dict[str, Any] | None) -> dict[str, Any]:
    if item is None:
        raise ValueError("그 행사를 찾지 못했어요. 메일을 새로 받아 다시 눌러 주세요.")
    state = _meal_state_now(workspace)
    if item_id in state["registered"]:
        return {"ok": True, "already": True, **get_meal_events(workspace)}
    # 못 지운 채 남은 일정을 다시 신청하면, 남은 그 일정이 곧 원하는 일정이다. 행사 id 가 바뀌었어도 메일 id 로 잇는다(검토 7번)
    config = read_config(workspace)
    cal_name = config.get("GCAL_CALENDAR_NAME", "DGIST 메일 일정")
    ready = _google_calendar_ready(workspace)
    current_cal = ""
    if ready:
        import calendar_sync

        current_cal = calendar_sync._load_saved_calendars(str(workspace.token_path)).get(cal_name, "")
    left_key = _meal_left_match(state["googleLeft"], item_id, item.get("mailIds"), current_cal)
    leftover = state["googleLeft"].get(left_key) if left_key else None
    event_key = str((leftover or {}).get("eventKey") or left_key.split("#", 1)[0]) if leftover else item_id
    note = [f"식사: {item.get('menu') or '식사 제공'}" + (f" ({item['condition']})" if item.get("condition") else "")]
    if (item.get("signup") or {}).get("url"):
        note.append(f"신청: {item['signup']['url']}")
    elif (item.get("signup") or {}).get("board"):
        note.append(f"공지 글: {item['signup']['board']}")
    note.append(f"{'주간 소식' if item.get('source') == 'digest' else '메일'}: {item.get('subject', '')}")
    old_event = _meal_my_event_id(workspace, item_id)
    saved = {"event": {"id": old_event}} if old_event else save_my_event(
        workspace,
        {
            "title": "🍱 " + str(item.get("title") or "식사 제공 행사"),
            "date": item.get("date", ""),
            "time": item.get("time", ""),
            "endTime": item.get("endTime", ""),
            "endDate": item.get("endDate", "") if item.get("endDate", "") > item.get("date", "") else "",
            "location": item.get("place", ""),
            "note": "\n".join(note),
            "mealKey": item_id,
        },
    )
    google: dict[str, Any] = {}
    google_message = ""
    reason = ""
    consumed = False  # 남은 일정을 이 신청이 이어받았나
    created = False  # 구글에 이번에 새로 만들었나
    maybe = False  # 넣기를 보냈는데 답을 못 받았다(넣혔을 수도 있다)
    calendar = str((leftover or {}).get("calendar") or cal_name)
    if ready:
        try:
            import calendar_sync

            group = {str(i) for i in item.get("mailIds") or []}
            mails = [m for m in get_emails(workspace).get("emails", []) if str(m.get("id")) in group]
            res = calendar_sync.upsert_meal_event(dict(item, id=event_key), mails, calendar, str(workspace.token_path))
            if res.get("ok"):
                ids = calendar_sync._load_saved_calendars(str(workspace.token_path))
                google = {"calendar": res.get("calendar", calendar), "calendarId": ids.get(calendar, ""),
                          "eventId": res.get("eventId", ""), "eventKey": event_key}
                created = bool(res.get("created"))
            else:
                google_message = str(res.get("message") or "")
                reason = "error"
        except Exception as exc:
            # 구글이 안 돼도 앱 캘린더에는 들어갔으니 신청 표시는 남긴다. 화면이 이 글을 알려 준다
            reason = _meal_google_reason(exc)
            google_message = calendar_sync.GOOGLE_APP_BROKEN if reason == "appBroken" else str(exc)[:200]
            status = getattr(getattr(exc, "resp", None), "status", None)
            # 시간 초과·끊김·구글 서버 오류는 넣기가 이미 구글에 닿았을 수 있다. 예전엔 google={} 로 적어, 실제로 넣힌 일정을
            # 풀 때 구글에 묻지도 않고 '뺐어요' 했다(검토 12번). 토큰·권한 오류는 보내지도 못한 것이라 표시하지 않는다
            maybe = reason == "offline" or (status is not None and int(status) >= 500)
    elif leftover:
        reason = "notConnected"
    if not google and maybe:
        # 넣혔을지 모르는 일정. 이어받기와 같이 다루어, 구글이 되면 retry 가 같은 열쇠로 맞추고(있으면 고쳐 씀) 풀면 지운다
        google = {"calendar": calendar, "calendarId": current_cal, "eventId": "left-over", "eventKey": event_key,
                  "maybe": True}
    elif not google and leftover:
        # 구글에 새로 넣지 못했지만 예전 일정이 남아 있다. 이어받아 두고, 구글이 준비되면 retry 가 진짜 id 로 맞춘다.
        # 화면에는 '넣었다' 고 하지 않는다(검토 6번: 예전엔 오류 글을 지워 '구글 캘린더에도 넣었어요' 가 떴다)
        google = {"calendar": leftover.get("calendar") or cal_name, "calendarId": leftover.get("calendarId", ""),
                  "eventId": "left-over", "eventKey": event_key}
    if leftover and google:
        # 남은 일정이 이 신청의 캘린더에 있으면 이어받는다(upsert 가 그것을 고쳐 썼거나, retry 가 고쳐 쓴다).
        # 다른 계정의 캘린더에 있으면 그것은 따로 지울 것으로 둔다 (검토 10번)
        left_cal = str(leftover.get("calendarId") or "")
        consumed = not left_cal or left_cal == str(google.get("calendarId") or "")
    entry = {
        "mailIds": list(item.get("mailIds") or []),
        "title": item.get("title", ""),
        "date": item.get("date", ""),
        "at": now_iso(),
        "myEventId": saved["event"]["id"],
        "google": google,
    }

    def change(st: dict[str, Any]) -> bool:
        if consumed:
            now_left = st["googleLeft"].get(left_key)
            if google.get("eventId") != "left-over" and (now_left is None or now_left.get("at") != leftover.get("at")):
                # 넣는 사이 다시 지우기가 그 기록을 지우고 먼저 저장했다. 방금 고쳐 쓴 일정이 지워졌을 수 있으니
                # 다시 맞출 것으로 적는다(뒤이은 다시 지우기가 같은 열쇠로 넣는다). 예전엔 '넣었어요' 인데 구글 0개였다(검토 13번 O1)
                entry["google"] = dict(google, eventId="left-over")
            st["googleLeft"].pop(left_key, None)
        st["registered"][item_id] = entry
        return True

    try:
        _meal_update_state(workspace, change)
    except ValueError:
        # 기록을 못 썼으면 방금 넣은 것을 뺀다. 예전엔 구글·내 일정에 들어간 채 '신청 안 됨' 으로 보였다. 여기서 못 빼도
        # 다시 신청하면 같은 일정을 이어 쓴다(내 일정은 mealKey, 구글은 eventKey)
        if not old_event:
            try:
                delete_my_event(workspace, str(saved["event"]["id"]))
            except ValueError:
                pass
        # 구글 일정은 이번에 새로 만들었거나 임자가 없는 것(내 일정에도 남은 기록에도 없음)만 뺀다.
        # 기록이 깨지기 전에 신청해 둔 일정은 둔다
        if created or (google.get("eventId") and not old_event and not consumed):
            _meal_google_delete(workspace, event_key, google, cal_name)
        raise
    return {
        "ok": True,
        "on": True,
        "google": bool(google.get("eventId")) and google.get("eventId") != "left-over",
        "googleMessage": google_message,
        "googleReason": reason,
        **get_meal_events(workspace),
    }


def _meal_turn_off(workspace: UserWorkspace, item_id: str, item: dict[str, Any] | None) -> dict[str, Any]:
    state = _meal_state_now(workspace)
    registered = state["registered"]
    key = item_id if item_id in registered else (_meal_registered_key(item, registered) if item else "")
    if not key:
        # 이미 푼 행사(구글이 느린 사이 단추가 다시 눌림). 구글에 남아 있으면 그대로 알린다(검토 8번)
        left_key = _meal_left_match(state["googleLeft"], item_id, (item or {}).get("mailIds"))
        if left_key:
            reason = str(state["googleLeft"][left_key].get("reason") or "error")
            return {"ok": True, "on": False, "googleKept": True, "googleReason": reason, **get_meal_events(workspace)}
        return {"ok": True, "on": False, **get_meal_events(workspace)}
    entry = registered[key]
    if entry.get("myEventId"):
        delete_my_event(workspace, str(entry["myEventId"]))
    google = entry.get("google") or {}
    reason = ""
    record: dict[str, Any] | None = None
    cal_name = read_config(workspace).get("GCAL_CALENDAR_NAME", "DGIST 메일 일정")
    if google.get("eventId"):
        event_key = str(google.get("eventKey") or key)
        ok, reason, _cal = _meal_google_delete(workspace, event_key, google, cal_name)
        if not ok:
            # 앱의 표시는 풀되 구글에 남은 일정은 기억해 두고 다음에 다시 지운다 (retry_meal_google_deletes)
            record = _meal_left_record(google, entry, event_key, reason, cal_name)

    def change(st: dict[str, Any]) -> bool:
        now_entry = st["registered"].pop(key, None)
        now_google = (now_entry or {}).get("google") or {}
        put = record
        if now_google.get("eventId") and now_google != google:
            # 지우는 사이 다시 지우기가 이 신청을 새 일정 id 로 맞추고 먼저 저장했다. 방금 지운 것은 옛 것이라 새 일정이
            # 기록 없이 남을 수 있으니 지울 것으로 적는다. 이미 없으면 다시 지우기가 성공으로 끝낸다(검토 13번 O2)
            put = _meal_left_record(now_google, now_entry, str(now_google.get("eventKey") or key), reason or "error", cal_name)
        if put:
            _meal_left_put(st["googleLeft"], key, put)
        return True

    _meal_update_state(workspace, change)
    return {
        "ok": True,
        "on": False,
        "google": False,
        # 끌 때 구글에서 못 지웠으면 참. 화면이 까닭 종류(googleReason)에 맞춰 '구글 캘린더에는 남아 있어요' 를 알린다
        "googleKept": bool(record),
        "googleReason": reason if record else "",
        **get_meal_events(workspace),
    }


# ===== emails.json 읽기 전용 사본 =====
# 2026-12-07 실측(설치본 1.12.68, 메일 996통): emails.json 이 34.5MB(본문 HTML 이 31MB)라 한 번 풀 때
# 0.66초·순간 300MB(풀린 뒤 70MB)를 쓴다. 그런데 메일 한 통을 열 때(find_mail), 본문 그림 한 장마다,
# 화면이 90초마다 부르는 /api/course-staff 까지 저마다 파일을 통째로 다시 풀었다. 그림 여러 장은
# 동시에 와서 300MB 가 겹쳐 쌓였고, 파이썬은 쓴 메모리를 운영체제에 다 돌려주지 않아 앱 메모리가
# 켜 둘수록 늘었다(재는 동안 121MB → 181MB). 그래서 파일이 바뀌지 않았으면 한 번 푼 것을 나눠 쓰고,
# 동시에 여럿이 와도 한 번만 풀게 잠근다. 한동안 아무도 안 쓰면 놓아 평소에는 70MB 도 들고 있지 않는다.
# 돌려준 값은 여럿이 함께 보므로 고치지 않는다(고쳐야 하면 복사해서). get_emails 는 메일에 칸을 덧붙이므로
# 따로 읽는다(파일이 바뀔 때만 읽고 캐시한다).
_mail_store_lock = threading.Lock()
_mail_store: dict[str, Any] = {}
_MAIL_STORE_IDLE = 120.0  # 초. 메일 하나를 열고 그림·번역·답장까지 하는 동안은 들고 있는다
_mail_store_timer = {"on": False}  # 놓기 타이머는 하나만 돈다


def _mail_store_sweep() -> None:
    with _mail_store_lock:
        used = _mail_store.get("used")
        left = _MAIL_STORE_IDLE - (time.monotonic() - used) if used is not None else 0
        if left <= 0:
            _mail_store.clear()
            _mail_store_timer["on"] = False
            return
    timer = threading.Timer(left + 1.0, _mail_store_sweep)
    timer.daemon = True
    timer.start()


def mail_snapshot(workspace: UserWorkspace) -> dict[str, Any]:
    """emails.json 을 푼 것 (읽기 전용, 파일이 그대로면 다시 풀지 않는다). {"emails": [...], ...}"""
    path = workspace.emails_log
    stamp = (str(path), _file_stamp(path))
    with _mail_store_lock:
        if _mail_store.get("stamp") == stamp and _mail_store.get("data") is not None:
            _mail_store["used"] = time.monotonic()
            return _mail_store["data"]
        # 새로 풀기 전에 옛것부터 놓는다 (옛것·새것이 함께 메모리에 있지 않게)
        _mail_store.clear()
        data = read_json(path, None)
        if not isinstance(data, dict):
            # 없거나 쓰는 중이라 못 읽었다: 담아 두지 않아 다음에 다시 읽는다
            return {}
        _mail_store.update(stamp=stamp, data=data, by_id=None, used=time.monotonic())
        start = not _mail_store_timer["on"]
        _mail_store_timer["on"] = True
    if start:
        _mail_store_sweep()
    return data


def find_mail(workspace: UserWorkspace, mail_id: str) -> dict[str, Any] | None:
    data = mail_snapshot(workspace)
    with _mail_store_lock:
        by_id = _mail_store.get("by_id") if _mail_store.get("data") is data else None
        if by_id is None:
            by_id = {}
            for mail in data.get("emails", []) if isinstance(data.get("emails"), list) else []:
                if isinstance(mail, dict):
                    by_id.setdefault(str(mail.get("id", "")), mail)
            if _mail_store.get("data") is data:
                _mail_store["by_id"] = by_id
    mail = by_id.get(mail_id)
    # 여럿이 함께 보는 사본이라 겉만 복사해 준다 (부르는 쪽이 칸을 바꿔도 사본은 그대로)
    return dict(mail) if mail is not None else None


_IMAGE_EXT = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
    "image/webp": ".webp",
    "image/svg+xml": ".svg",
}


def _int_or_zero(value: Any) -> int:
    """화면이 보낸 번호(이어 쓰던 임시 메일 uid 등). 숫자가 아니면 0."""
    try:
        return max(0, int(str(value or "0").strip() or 0))
    except (TypeError, ValueError):
        return 0


def mail_image_path(workspace: UserWorkspace, mail_id: str, index: int, mime: str = "") -> Path:
    """본문 그림을 받아 둘 자리. 메일 id 는 'inbox:12345' 꼴이라 ':' 를 바꾼다."""
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", mail_id)
    ext = _IMAGE_EXT.get(str(mime).lower(), ".img")
    return workspace.root / "mail_images" / f"{safe}_{index}{ext}"


def ensure_mail_images(workspace: UserWorkspace, mail: dict[str, Any]) -> None:
    """본문 그림을 아직 안 받았으면 한 번만 받아 둔다."""
    images = mail.get("inlineImages") or []
    if not images:
        return
    missing = [
        (index, image)
        for index, image in enumerate(images)
        if not mail_image_path(workspace, str(mail.get("id", "")), index, image.get("type", "")).exists()
    ]
    if not missing:
        return

    import email_reader

    folder, _, raw_uid = str(mail.get("id", "")).partition(":")
    uid = int(mail.get("uid") or raw_uid or 0)
    wanted = [image for _, image in missing]
    try:
        blobs = email_reader.fetch_inline_images(uid, folder or "inbox", wanted)
    except (OSError, ConnectionError):
        # 같이 쓰던 연결이 서버 쪽에서 끊겨 있었으면 한 번만 다시 (그림 받기는 읽기만 해서 두 번 해도 된다).
        # 예전엔 여기서 실패하면 cid: 가 그대로 남아 그림이 깨진 채 보였다(2026-10-22 총학생회 메일 로고)
        blobs = email_reader.fetch_inline_images(uid, folder or "inbox", wanted)
    target_dir = workspace.root / "mail_images"
    target_dir.mkdir(parents=True, exist_ok=True)
    for index, image in missing:
        blob = blobs.get(image.get("cid", ""))
        if not blob:
            continue
        mail_image_path(workspace, str(mail.get("id", "")), index, image.get("type", "")).write_bytes(blob)


def inline_images_into_html(workspace: UserWorkspace, mail: dict[str, Any], html: str) -> str:
    """HTML 안의 cid: 주소를 앱이 서빙하는 주소로 바꾼다.

    그림을 data: 로 통째로 박으면 한 통에 1MB 가 넘어 화면이 굳는다.
    주소만 바꿔 두면 브라우저가 필요한 것만 받아 간다.
    """
    images = mail.get("inlineImages") or []
    if not images or "cid:" not in html.lower():
        return html
    try:
        ensure_mail_images(workspace, mail)
    except Exception as exc:
        print(f"[메일] 본문 그림을 받지 못했습니다: {exc}")
        return html

    mail_id = str(mail.get("id", ""))
    for index, image in enumerate(images):
        cid = str(image.get("cid", ""))
        if not cid:
            continue
        if not mail_image_path(workspace, mail_id, index, image.get("type", "")).exists():
            continue
        url = f"/api/mail-image?id={quote(mail_id)}&n={index}"
        html = re.sub(
            r"cid:" + re.escape(cid) + r"(?=[\"'\s>)])",
            url,
            html,
            flags=re.IGNORECASE,
        )
    return html


def get_email_body(workspace: UserWorkspace, mail_id: str) -> dict[str, Any]:
    """메일 한 통의 본문. 목록에서 뺀 부분을 열었을 때만 따로 준다."""
    mail = find_mail(workspace, mail_id)
    if mail is None:
        return {"ok": False, "id": mail_id, "body": "", "bodyHtml": "", "message": "메일을 찾지 못했습니다."}
    fixed = _repair_quoted_printable(mail)
    from email_reader import strip_css_text

    return {
        "ok": True,
        "id": mail_id,
        "body": strip_css_text(fixed.get("body", "")),
        "bodyHtml": inline_images_into_html(workspace, mail, fixed.get("bodyHtml", "")),
        "attachments": mail.get("attachments") or [],
    }


def documents_dir() -> Path:
    """윈도우의 진짜 '문서' 폴더.

    OneDrive 를 쓰면 문서가 홈이 아니라 OneDrive 아래로 옮겨져 있다
    (이 PC 도 C:\\...\\OneDrive\\문서 다). 경로를 손으로 짜맞추지 말고
    Windows 에 물어본다.
    """
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            class GUID(ctypes.Structure):
                _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                            ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]

            # FOLDERID_Documents = {FDD39AD0-238F-46AF-ADB4-6C85480369C7}
            guid = GUID(0xFDD39AD0, 0x238F, 0x46AF,
                        (ctypes.c_ubyte * 8)(0xAD, 0xB4, 0x6C, 0x85, 0x48, 0x03, 0x69, 0xC7))
            fn = ctypes.windll.shell32.SHGetKnownFolderPath
            fn.argtypes = [ctypes.POINTER(GUID), wintypes.DWORD,
                           wintypes.HANDLE, ctypes.POINTER(ctypes.c_wchar_p)]
            fn.restype = ctypes.c_long
            out = ctypes.c_wchar_p()
            if fn(ctypes.byref(guid), 0, None, ctypes.byref(out)) == 0 and out.value:
                path = Path(out.value)
                ctypes.windll.ole32.CoTaskMemFree(out)
                return path
        except Exception:
            pass
    if sys.platform.startswith("linux"):
        # 리눅스는 언어에 따라 문서 폴더 이름이 다르다 (한국어 우분투는 ~/문서). user-dirs.dirs 에 적힌 것을 따른다.
        try:
            import linux_support

            found = linux_support.xdg_user_dir("DOCUMENTS")
            if found is not None:
                return found
        except Exception:
            pass
    return Path.home() / "Documents"


# ===== 내 컴퓨터에도 자동 저장 (선택 기능) =====
# Drive 처럼, 동기화로 받은 강의자료를 '내 컴퓨터에 저장' 폴더(과목별)에도 자동으로 둔다.
#   off     : 끔 (기본)
#   current : 이번 학기 과목만
#   all     : 받아 둔 모든 과목
# 수동 '내 컴퓨터에 저장' 과 같은 자리(<저장 폴더>\<과목>\<파일>)에 두므로 두 벌이 생기지 않는다.
LOCAL_AUTOSAVE_MODES = ("off", "current", "all")
local_save_lock = threading.Lock()
local_save_job: dict[str, Any] = {"running": False, "result": None, "finishedAt": None}


def _long_path(path: Path) -> str:
    """Windows 의 260자 경로 제한을 넘는 경로도 다루게 한다.

    LMS 파일 이름은 180자까지 길어질 수 있어서, 저장 폴더·과목 폴더와 합치면
    260자를 넘기 쉽다(실제로 복사가 '경로를 찾을 수 없음' 으로 실패했다).
    경로 앞에 확장 경로 표시(물음표가 든 네 글자 접두어)를 붙이면 이 제한을 받지 않는다.
    """
    prefix = "\\\\?\\"  # 실제 값: \\?\
    text = str(Path(path).resolve())
    if os.name != "nt" or text.startswith(prefix) or len(text) < 240:
        return text
    if text.startswith("\\\\"):  # 네트워크 경로 \\server\share
        return prefix + "UNC\\" + text[2:]
    return prefix + text


def local_autosave_mode(config: dict[str, Any]) -> str:
    mode = str(config.get("AUTO_LOCAL_SAVE", "off") or "off").strip().lower()
    return mode if mode in LOCAL_AUTOSAVE_MODES else "off"


# ===== 클라우드 폴더에도 자동 저장 =====
# 클라우드마다 계정 로그인(API)을 붙이지 않고, PC용 동기화 프로그램이 지켜보는 폴더에 넣는다.
# 그러면 로그인·앱 등록·토큰이 필요 없고, 그 프로그램이 알아서 올린다.
# 폴더 안에 'Daling 강의자료\<과목>\<파일>' 로 둔다. 1.12.52 까지는 '붕어빵 강의자료' 였다: 이미 그 폴더가
# 있으면 그대로 쓴다(옮기면 동기화 프로그램이 전부 다시 올리고, 받은 기록의 경로도 어긋난다).
CLOUD_PROVIDERS: tuple[tuple[str, str], ...] = (
    ("onedrive", "OneDrive"),
    ("dropbox", "Dropbox"),
    ("icloud", "iCloud Drive"),
    ("mybox", "네이버 MYBOX"),
)
CLOUD_FOLDER_NAME = "Daling 강의자료"
LEGACY_CLOUD_FOLDER_NAME = "붕어빵 강의자료"


def cloud_folder(root: Path) -> Path:
    legacy = root / LEGACY_CLOUD_FOLDER_NAME
    return legacy if legacy.is_dir() and not (root / CLOUD_FOLDER_NAME).exists() else root / CLOUD_FOLDER_NAME


def _first_dir(candidates: list[Any]) -> Path | None:
    for c in candidates:
        if not c:
            continue
        try:
            path = Path(str(c)).expanduser()
            if path.is_dir():
                return path
        except OSError:
            continue
    return None


def detect_cloud_roots() -> dict[str, Path | None]:
    """이 PC 에 깔린 클라우드 동기화 폴더를 찾는다. 없으면 None."""
    home = Path.home()
    env = os.environ
    # 맥: 요즘 클라우드 앱은 ~/Library/CloudStorage 아래에 '<앱>-<계정>' 폴더를 만든다 (OneDrive-Personal, Dropbox 등).
    # 예전 판은 홈 바로 아래라 그것도 본다. 맥에서 직접 확인하지는 못했다 — 못 찾으면 사용자가 고른다.
    # (Windows 에서는 빈 목록이라 예전과 똑같다)
    cloud_storage: list[Path] = []
    if sys.platform == "darwin":
        try:
            cloud_storage = sorted(p for p in (home / "Library" / "CloudStorage").iterdir() if p.is_dir())
        except OSError:
            pass

    def on_mac(word: str) -> list[Path]:
        return [p for p in cloud_storage if word in p.name.lower()]

    # OneDrive: 프로그램이 로그인할 때 환경변수에 폴더를 적어 둔다 (개인 / 학교·회사)
    onedrive = _first_dir([env.get("OneDrive"), env.get("OneDriveConsumer"), env.get("OneDriveCommercial")]
                          + on_mac("onedrive") + [home / "OneDrive"])
    # Dropbox: 설치 프로그램이 info.json 에 동기화 폴더를 적는다 (개인이 먼저). 맥·리눅스는 ~/.dropbox/info.json
    dropbox_paths: list[Any] = []
    infos = [Path(base) / "Dropbox" / "info.json" for base in (env.get("APPDATA"), env.get("LOCALAPPDATA")) if base]
    for info_path in infos + [home / ".dropbox" / "info.json"]:
        info = read_json(info_path, {})
        if isinstance(info, dict):
            for kind in ("personal", "business"):
                entry = info.get(kind)
                if isinstance(entry, dict):
                    dropbox_paths.append(entry.get("path"))
    dropbox = _first_dir(dropbox_paths + on_mac("dropbox") + [home / "Dropbox"])
    # iCloud for Windows 기본 폴더, 맥은 iCloud Drive 의 실제 자리
    icloud = _first_dir([home / "iCloudDrive", home / "iCloud Drive",
                         home / "Library" / "Mobile Documents" / "com~apple~CloudDocs"])
    # 네이버 MYBOX PC 앱: 흔한 이름만 본다(실제 설치본에서 확인하지 못했다). 못 찾으면 사용자가 고른다.
    mybox = _first_dir([home / "MYBOX", home / "네이버 MYBOX", home / "NAVER MYBOX", home / "Naver MYBOX"] + on_mac("mybox"))
    return {"onedrive": onedrive, "dropbox": dropbox, "icloud": icloud, "mybox": mybox}


def cloud_save_settings(config: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """설정의 CLOUD_SAVE 를 {key: {on, path}} 로 고른다 (모르는 키·잘못된 값은 버림)."""
    raw = config.get("CLOUD_SAVE")
    raw = raw if isinstance(raw, dict) else {}
    out: dict[str, dict[str, Any]] = {}
    for key, _label in CLOUD_PROVIDERS:
        item = raw.get(key) if isinstance(raw.get(key), dict) else {}
        out[key] = {"on": bool(item.get("on")), "path": str(item.get("path") or "").strip()}
    return out


def cloud_targets(config: dict[str, Any]) -> list[dict[str, Any]]:
    """클라우드 카드 목록: 찾았는지, 켰는지, 어디에 넣는지."""
    found = detect_cloud_roots()
    saved = cloud_save_settings(config)
    rows = []
    for key, label in CLOUD_PROVIDERS:
        chosen = saved[key]["path"]
        root = Path(chosen) if chosen and Path(chosen).is_dir() else found.get(key)
        rows.append({
            "key": key,
            "label": label,
            "installed": root is not None,
            "picked": bool(chosen),
            "root": str(root) if root else "",
            "folder": str(cloud_folder(root)) if root else "",
            "folderName": cloud_folder(root).name if root else CLOUD_FOLDER_NAME,
            "on": bool(saved[key]["on"] and root is not None),
        })
    return rows


def save_scope(config: dict[str, Any]) -> str:
    """내 컴퓨터·클라우드 폴더에 넣을 과목 범위 (current / all)."""
    mode = local_autosave_mode(config)
    if mode in ("current", "all"):
        return mode
    scope = str(config.get("SAVE_SCOPE", "current") or "current").strip().lower()
    return scope if scope in ("current", "all") else "current"


def autosave_local(workspace: UserWorkspace, mode: str | None = None) -> dict[str, Any]:
    """받아 둔 강의자료를 켜 둔 저장 위치(내 컴퓨터 폴더 + 클라우드 폴더)에 맞춰 둔다.
    여러 번 불러도 같은 결과.

    이미 있는 파일을 다룰 때 사용자가 손댄 것은 절대 덮어쓰지 않는다.
      - 내용(크기·수정 시각)이 원본과 같으면 건너뜀
      - 우리가 복사한 뒤로 아무도 안 건드렸는데 LMS 쪽이 바뀌었으면 새 것으로 바꿈
      - 사용자가 필기 등으로 고친 파일이면 그대로 두고 새 버전을 옆에 따로 둠
    '우리가 복사한 그대로인지' 는 local_autosave.json 에 적어 둔 크기·수정 시각으로 판단한다.
    (기록은 전체 경로로 적으므로 저장 위치가 여러 곳이어도 한 파일로 된다)
    """
    config = read_config(workspace)
    local_mode = local_autosave_mode(config)
    scope = mode if mode in ("current", "all") else save_scope(config)

    targets: list[tuple[str, Path]] = []
    if local_mode != "off":
        targets.append(("내 컴퓨터", get_local_save_dir(workspace)))
    for cloud in cloud_targets(config):
        if cloud["on"]:
            targets.append((cloud["label"], Path(cloud["folder"])))
    # 같은 폴더를 두 번 채우지 않는다 (예: 저장 폴더를 클라우드 폴더로 골랐을 때)
    unique: list[tuple[str, Path]] = []
    seen: set[str] = set()
    for label, root in targets:
        key = os.path.normcase(str(root))
        if key not in seen:
            seen.add(key)
            unique.append((label, root))
    targets = unique
    if not targets:
        return {"ok": True, "skipped": True, "saved": 0, "updated": 0, "message": "자동 저장할 곳이 꺼져 있습니다."}

    rows = [row for row in get_files(workspace) if row.get("status") == "local"]
    if scope == "current":
        terms = [(row.get("year") or 0, row.get("term") or 0) for row in rows if row.get("year")]
        latest = max(terms) if terms else None
        rows = [row for row in rows if latest and (row.get("year") or 0, row.get("term") or 0) == latest]

    record_path = workspace.root / "local_autosave.json"
    record = read_json(record_path, {})
    copies: dict[str, dict[str, Any]] = record.get("files", {}) if isinstance(record, dict) else {}

    totals = {"saved": 0, "updated": 0, "kept": 0, "unchanged": 0, "failed": 0, "moved": 0}
    per_target = []
    for label, root in targets:
        counts = _mirror_rows(workspace, config, rows, root, copies)
        for k in totals:
            totals[k] += counts[k]
        per_target.append({"label": label, "folder": str(root), **counts})

    try:
        atomic_write_text(record_path,
            json.dumps({"files": copies, "updatedAt": now_iso()}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except OSError:
        pass

    lines = []
    for item in per_target:
        parts = []
        if item["saved"]:
            parts.append(f"새 자료 {item['saved']}개")
        if item["updated"]:
            parts.append(f"바뀐 자료 {item['updated']}개")
        if item["kept"]:
            parts.append(f"새 버전 {item['kept']}개")
        if item["moved"]:
            parts.append(f"정리 방식대로 옮김 {item['moved']}개")
        if item["failed"]:
            parts.append(f"실패 {item['failed']}개")
        if parts:
            lines.append(f"{item['label']}: {', '.join(parts)}")
    message = ("저장했습니다 — " + " · ".join(lines) + ".") if lines else "저장 위치가 모두 최신입니다."
    if totals["kept"]:
        message += " (내가 고친 파일은 그대로 두고 옆에 새 버전을 두었습니다)"
    return {"ok": True, "mode": scope, "targets": per_target, **totals, "message": message}


def _mirror_rows(
    workspace: UserWorkspace,
    config: dict[str, Any],
    rows: list[dict[str, Any]],
    target_root: Path,
    copies: dict[str, dict[str, Any]],
) -> dict[str, int]:
    """자료 줄들을 target_root / 과목 / (LMS 하위 폴더) / 파일 로 복사한다. copies 기록을 고쳐 가며.

    폴더 모양은 설정 FOLDER_LAYOUT 을 따른다(lms: LMS 폴더 그대로, flat: 과목 폴더에 모아서).
    방식을 바꾸면 다른 방식 자리에 있는 '우리가 넣은 그대로' 인 사본을 새 자리로 옮긴다(다시 복사하지 않는다).
    사용자가 고친 옛 사본은 그대로 두고, 새 자리에 또 만들지 않는다. 옮기고 비어 버린 하위 폴더는 지운다.
    한 과목 안에서 같은 이름 파일은 받을 때 하나만 남기므로(dedupe_downloads) 모아 두어도 이름이 겹치지 않는다.
    """
    import shutil

    download_path = get_download_path(workspace, config).resolve()
    metadata = read_json(workspace.file_metadata_log, {})
    if not isinstance(metadata, dict):
        metadata = {}
    enabled = get_upload_selection(workspace).get("courses") or {}
    layout = normalize_layout(config.get("FOLDER_LAYOUT"))
    vacated: set[Path] = set()

    saved = updated = kept = skipped = failed = moved = 0
    for row in rows:
        label = str(row.get("courseLabel") or "기타")
        # Drive 업로드와 같은 과목 선택을 따른다 (강의 화면에서 뺀 과목은 저장하지 않음)
        if not enabled.get(label, True):
            skipped += 1
            continue
        local_name = str(row.get("localName", ""))
        meta = metadata.get(local_name, {})
        source = (download_path / stored_relpath(local_name, meta)).resolve()
        if not str(source).startswith(str(download_path)) or not source.is_file():
            failed += 1
            continue
        course_dir = target_root / _safe_folder(label)
        file_name = str(row.get("name") or source.name)
        lms_parts = lms_subfolders(row.get("folderPath"))
        parts = lms_parts if layout == "lms" else []
        dest_dir = course_dir.joinpath(*parts)
        dest = dest_dir / file_name
        try:
            # 다른 정리 방식 자리(과목 폴더 바로 아래 ↔ LMS 하위 폴더)에 넣어 둔 사본을 새 자리로
            alt_dir = course_dir.joinpath(*lms_parts) if layout == "flat" else course_dir
            alt = alt_dir / file_name
            if alt != dest and not os.path.exists(_long_path(dest)) and os.path.exists(_long_path(alt)):
                old = copies.get(str(alt))
                alt_stat = os.stat(_long_path(alt))
                if old and old.get("source") == local_name:
                    if old.get("size") == alt_stat.st_size and old.get("mtime") == alt_stat.st_mtime_ns:
                        os.makedirs(_long_path(dest_dir), exist_ok=True)
                        os.replace(_long_path(alt), _long_path(dest))
                        copies.pop(str(alt), None)
                        copies[str(dest)] = dict(old)
                        moved += 1
                        if alt_dir != course_dir:
                            vacated.add(alt_dir)
                    else:
                        skipped += 1
                        continue
            src_stat = os.stat(_long_path(source))
            if os.path.exists(_long_path(dest)):
                dst_stat = os.stat(_long_path(dest))
                if dst_stat.st_size == src_stat.st_size:
                    skipped += 1
                    copies.setdefault(str(dest), {"source": local_name, "size": dst_stat.st_size, "mtime": dst_stat.st_mtime_ns})
                    continue
                mine = copies.get(str(dest))
                untouched = bool(
                    mine
                    and mine.get("source") == local_name
                    and mine.get("size") == dst_stat.st_size
                    and mine.get("mtime") == dst_stat.st_mtime_ns
                )
                if untouched:
                    shutil.copy2(_long_path(source), _long_path(dest))
                    updated += 1
                else:
                    # 사용자가 고친 파일이거나 이름만 같은 다른 자료다. 옆에 따로 둔다.
                    dest = dest.with_name(f"{dest.stem} (LMS 새 버전){dest.suffix}")
                    if os.path.exists(_long_path(dest)) and os.stat(_long_path(dest)).st_size == src_stat.st_size:
                        skipped += 1
                        continue
                    shutil.copy2(_long_path(source), _long_path(dest))
                    kept += 1
            else:
                os.makedirs(_long_path(dest_dir), exist_ok=True)
                shutil.copy2(_long_path(source), _long_path(dest))
                saved += 1
            final = os.stat(_long_path(dest))
            copies[str(dest)] = {"source": local_name, "size": final.st_size, "mtime": final.st_mtime_ns}
        except OSError:
            failed += 1
    # 모아 두기로 바꾸며 비어 버린 LMS 하위 폴더를 지운다. 비어 있을 때만(os.rmdir) 지우므로 파일은 잃지 않는다.
    for folder in sorted(vacated, key=lambda p: len(str(p)), reverse=True):
        current = folder
        while current != target_root and target_root in current.parents:
            try:
                os.rmdir(_long_path(current))
            except OSError:
                break  # 비어 있지 않다(사용자 파일·다른 자료)
            current = current.parent
            if current.parent == target_root:  # 과목 폴더는 남긴다
                break
    return {"saved": saved, "updated": updated, "kept": kept, "unchanged": skipped, "failed": failed, "moved": moved}


def start_local_save_job(workspace: UserWorkspace, mode: str | None = None) -> dict[str, Any]:
    """처음 켰을 때처럼 한꺼번에 복사할 일이 많으면 뒤에서 돌린다."""
    with local_save_lock:
        if local_save_job["running"]:
            return {"ok": False, "busy": True, "message": "저장 위치를 맞추는 중입니다."}
        local_save_job.update(running=True, result=None, finishedAt=None)

    def run() -> None:
        try:
            result = autosave_local(workspace, mode)
        except Exception as exc:
            result = {"ok": False, "message": f"저장하지 못했습니다: {exc}"}
        with local_save_lock:
            local_save_job.update(running=False, result=result, finishedAt=now_iso())

    threading.Thread(target=run, name="local-autosave", daemon=True).start()
    return {"ok": True, "started": True, "message": "저장 위치를 맞추는 중입니다."}


def get_local_save_job() -> dict[str, Any]:
    with local_save_lock:
        return dict(local_save_job)


def get_local_save_dir(workspace: UserWorkspace) -> Path:
    """'내 컴퓨터에 저장' 의 뿌리 폴더.

    설정(LOCAL_SAVE_PATH)이 있으면 그곳, 없으면 문서\\Daling 파일 정리. 1.12.52 까지 쓰던
    문서\\붕어빵 파일 정리 가 있으면 그것을 그대로 쓴다(옮기면 받은 기록의 경로가 어긋난다).
    실제 저장은 이 아래 과목별 폴더로 갈라진다.
    """
    config = read_config(workspace)
    custom = str(config.get("LOCAL_SAVE_PATH", "")).strip()
    if custom:
        try:
            path = Path(custom)
            path.mkdir(parents=True, exist_ok=True)
            return path
        except OSError:
            pass
    legacy = documents_dir() / "붕어빵 파일 정리"
    if legacy.is_dir() and not (documents_dir() / "Daling 파일 정리").exists():
        return legacy
    return documents_dir() / "Daling 파일 정리"


SECRET_KEYS = (
    "LMS_PASSWORD",
    "EMAIL_PASSWORD",
    "SCHOOL_EMAIL_PASSWORD",
    "GEMINI_API_KEY",
    # 공공데이터포털 인증키 (개설강좌·학사일정·세미나 조회)
    "DGIST_API_KEY",
)
DPAPI_PREFIX = "dpapi:"
# macOS 에는 DPAPI 가 없다. 예전에는 그래서 비밀번호가 config.json 에 평문으로 남았다.
# 맥에서는 값을 로그인 키체인에 두고 config.json 에는 'keychain:<키>' 표시만 적는다 (mac_keychain.py).
# 리눅스는 Secret Service 에 같은 'keychain:<키>', 그걸 못 쓰면 0600 파일에 'secretfile:<키>' (linux_secrets.py).
# 둘 다 secret_store 를 거친다. runtime_config 도 같은 표시를 풀어야 작업 프로세스가 표시 문자열을 비밀번호로 쓰지 않는다.
KEYCHAIN_PREFIX = secret_store.KEYCHAIN_PREFIX
# Windows 는 예전과 똑같이 'dpapi:' 만 본다 (secret_store.prefixes() 가 비어 있다)
_SECRET_PREFIXES = (DPAPI_PREFIX, *secret_store.prefixes())


def _use_keychain() -> bool:
    # 여러 사람이 쓰는 호스팅 모드는 한 키체인을 나눠 쓸 수 없으니 예전 동작(평문)을 그대로 둔다
    return secret_store.supported() and not MULTI_USER_MODE


def dpapi_protect(text: str, key: str | None = None) -> str:
    """Windows DPAPI로 문자열을 암호화한다 (현재 사용자 계정에서만 복호 가능).

    실패하거나 Windows가 아니면 원문을 그대로 돌려준다 — 저장은 되어야 하므로.
    macOS·리눅스는 key(설정 이름)를 받아 키체인(Secret Service)에 넣고 표시를 돌려준다 (secret_store).
    키체인이 거절하면(사용자가 '거부') 위와 같은 까닭으로 원문을 남기고, 다음 저장 때 다시 넣어 본다.
    """
    if text and key and _use_keychain():
        try:
            return secret_store.protect(key, text)
        except Exception:
            return text
    if os.name != "nt" or not text:
        return text
    try:
        import base64
        import ctypes
        from ctypes import wintypes

        class BLOB(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

        raw = text.encode("utf-8")
        blob_in = BLOB(len(raw), ctypes.cast(ctypes.create_string_buffer(raw), ctypes.POINTER(ctypes.c_char)))
        blob_out = BLOB()
        ok = ctypes.windll.crypt32.CryptProtectData(
            ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)
        )
        if not ok:
            return text
        data = ctypes.string_at(blob_out.pbData, blob_out.cbData)
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)
        return DPAPI_PREFIX + base64.b64encode(data).decode("ascii")
    except Exception:
        return text


def dpapi_unprotect(text: str) -> str:
    """dpapi: 로 시작하면 복호화, 아니면 그대로 (평문 호환). 맥·리눅스의 표시는 secret_store 가 꺼낸다."""
    if secret_store.is_marker(text):
        try:
            return secret_store.unprotect(text)
        except Exception:
            return ""
    if not isinstance(text, str) or not text.startswith(DPAPI_PREFIX):
        return text
    if os.name != "nt":
        return ""
    try:
        import base64
        import ctypes
        from ctypes import wintypes

        class BLOB(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

        raw = base64.b64decode(text[len(DPAPI_PREFIX) :])
        blob_in = BLOB(len(raw), ctypes.cast(ctypes.create_string_buffer(raw), ctypes.POINTER(ctypes.c_char)))
        blob_out = BLOB()
        ok = ctypes.windll.crypt32.CryptUnprotectData(
            ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)
        )
        if not ok:
            return ""
        data = ctypes.string_at(blob_out.pbData, blob_out.cbData)
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)
        return data.decode("utf-8")
    except Exception:
        return ""


def _export_check(path: Path, kind: type, broken_text: str) -> None:
    """백업에 담을 자료 파일을 읽을 수 있는지. 못 읽은 빈 값을 담으면 그 백업을 불러올 때 멀쩡한 자료가 지워진다(3차 확인)."""
    try:
        data = json.loads(_read_text_retry(path))
    except FileNotFoundError:
        return
    except OSError as exc:
        raise ValueError(EXPORT_OPEN_FAIL) from exc
    except ValueError as exc:
        raise ValueError(broken_text) from exc
    if not isinstance(data, kind):
        raise ValueError(broken_text)


def export_settings(workspace: UserWorkspace, include_secrets: bool = False) -> dict[str, Any]:
    """설정·과목 선택·내 일정을 한 덩어리로 내보낸다. 설정 파일을 못 열거나 깨졌으면 거절한다 — 예전엔 config 가 빈 백업을
    200 으로 줘서 '설정을 내보냈습니다.' 가 떴다(2차 확인 6). 그 백업을 믿고 다시 깔면 계정·설정을 잃는다."""
    try:
        _raw, broken = _read_config_file(workspace.config_path)
    except OSError as exc:
        raise ValueError(EXPORT_OPEN_FAIL) from exc
    if broken:
        raise ValueError(EXPORT_BROKEN)
    try:
        config = dict(read_config(workspace, strict=True))
    except ValueError as exc:  # 방금 읽혔는데 그새 못 엶
        raise ValueError(EXPORT_OPEN_FAIL) from exc
    _export_check(workspace.my_events_path, list, EXPORT_EVENTS_BROKEN)
    _export_check(workspace.upload_selection_path, dict, EXPORT_SELECTION_BROKEN)
    if include_secrets:
        # 다른 PC에서도 열 수 있도록 평문으로 되돌려 담는다
        for key in SECRET_KEYS:
            if key in config:
                config[key] = dpapi_unprotect(str(config[key]))
    else:
        for key in SECRET_KEYS:
            config.pop(key, None)
    return {
        "app": "Daling",
        "version": (PROJECT_ROOT / "VERSION").read_text(encoding="utf-8").strip()
        if (PROJECT_ROOT / "VERSION").exists()
        else "",
        "exportedAt": now_iso(),
        "includesSecrets": include_secrets,
        "config": config,
        "selection": get_upload_selection(workspace),
        "myEvents": get_my_events(workspace)["events"],
    }


def import_settings(workspace: UserWorkspace, payload: dict[str, Any]) -> dict[str, Any]:
    """내보낸 백업을 되돌린다. 빠진 항목은 기존 값을 유지한다."""
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    if not isinstance(data, dict) or "config" not in data:
        raise ValueError("Daling에서 내보낸 백업 파일이 아닙니다.")

    restored = []
    incoming = data.get("config")
    if isinstance(incoming, dict):
        with _config_write_lock:  # 지금 설정을 못 읽은 채 백업만 얹어 쓰지 않게(검토 6: 첫 읽기 1번 실패 → 계정 빈 값)
            current = dict(read_config(workspace, strict=True))
            for key, value in incoming.items():
                # 비밀 항목은 값이 있을 때만 덮어쓴다 (빈 값으로 지워지는 사고 방지)
                if key in SECRET_KEYS:
                    if str(value).strip():
                        current[key] = str(value)
                else:
                    current[key] = value
            save_config_dict(workspace, current)  # 저장 시 자동 암호화
        restored.append("설정")

    selection = data.get("selection")
    if isinstance(selection, dict) and selection.get("courses") is not None:
        save_upload_selection(workspace, selection)
        restored.append("과목 선택")

    events = data.get("myEvents")
    if isinstance(events, list):
        save_user_data(workspace.my_events_path, events)  # 지금 파일이 깨졌으면 남긴 뒤 덮는다
        restored.append(f"내 일정 {len(events)}건")

    if not restored:
        raise ValueError("복원할 내용이 없습니다.")
    return {"ok": True, "restored": restored, "message": f"{', '.join(restored)}을(를) 복원했습니다."}


# 켤 때 걸린 시간 (app.main 이 start·server 를 채운다). 개발 서버에서는 비어 있어 기록하지 않는다.
BOOT: dict[str, float] = {}


def record_boot_done(workspace: UserWorkspace) -> dict[str, Any]:
    """첫 화면이 다 찼다고 화면이 알려 오면, 실행 파일이 뜬 때부터 걸린 시간을 boot_times.json 에 남긴다(최근 30번).

    '앱이 켜지는 데 오래 걸린다' 를 다시 들었을 때 추측하지 않고 이 기록으로 본다.
    """
    start = BOOT.get("start")
    if not start or BOOT.get("done"):
        return {"ok": True, "recorded": False}
    BOOT["done"] = time.time()
    entry = {
        "at": now_iso(),
        "version": (PROJECT_ROOT / "VERSION").read_text(encoding="utf-8").strip() if (PROJECT_ROOT / "VERSION").exists() else "",
        # 단계: 파이썬이 app.py 에 닿음 → web_ui 불러옴 → main → pywebview 불러옴 → 서버 → 창이 첫 화면 요청 → 첫 화면 다 참
        **{k: round(BOOT[k] - start, 2) for k in ("appStart", "webUiImported", "main", "webviewImported") if BOOT.get(k)},
        "serverReady": round(BOOT.get("server", start) - start, 2),
        "pageRequested": round(BOOT.get("page", start) - start, 2) if BOOT.get("page") else None,
        "firstScreen": round(BOOT["done"] - start, 2),
    }
    if BOOT.get("unlock"):
        # 앱 잠금을 켜 두었으면 firstScreen 에 비밀번호를 누른 시간이 들어간다. 언제 풀었는지 같이 적어 둔다
        entry["unlocked"] = round(BOOT["unlock"] - start, 2)
    path = workspace.root / "boot_times.json"
    rows = read_json(path, [])
    rows = (rows if isinstance(rows, list) else [])[-29:] + [entry]
    try:
        atomic_write_text(path, json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass
    return {"ok": True, "recorded": True, **entry}


# 화면 밖(Claude 연결)에서 자료 숨김·폴더·마감을 바꾼 횟수. 화면은 /api/health 의 이 값이 바뀌면 전부 다시 받는다 —
# 화면은 숨김·폴더 목록을 통째로 저장하므로, 오래 들고 있으면 Claude 가 바꾼 것을 덮어쓴다.
OUTSIDE_CHANGES = {"n": 0}


def note_outside_change() -> None:
    OUTSIDE_CHANGES["n"] += 1


def _app_version() -> str:
    try:
        return (PROJECT_ROOT / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _os_label() -> str:
    import platform

    return f"{platform.system()} {platform.release()} {platform.machine()}".strip()


def _doctor_last(workspace: UserWorkspace) -> str:
    try:
        import doctor

        report = doctor.last_report(workspace)
        return report.replace("Daling 점검 보고서", f"Daling 점검 보고서 (버전 {_app_version()})", 1) if report else ""
    except Exception:
        return ""


# 화면 자료와 상관없는 기록. 이것이 바뀌었다고 화면을 다시 받지 않는다 (data_stamp)
_STAMP_SKIP = {
    "health.json", "boot_times.json", "alerts.json", "background_sync.json", "doctor_last.json", "oauth_pending.json",
    "gcal_sync_state.json", "emails_saved.json", "notices.json", "shuttle.json", "academic_calendar.json",
    "state.json", "session.json",  # portal/ 의 세션 살피기(15분마다). 모은 정보는 my_info.json
}


def data_stamp(workspace: UserWorkspace) -> str:
    """화면이 보여 주는 자료 파일들의 도장(이름·고친 때·크기)과 오늘 날짜. 화면(pollLight)은 이것이 바뀌었을 때만 전부 다시 받는다.

    예전에는 바뀐 것이 없어도 90초마다 12가지(메일 1.2MB 포함 1.8MB)를 다시 받았다. 공지·셔틀·학사일정은 화면이 따로 받는다.
    """
    rows = [datetime.now().strftime("%Y-%m-%d")]
    for folder in (workspace.root, workspace.root / "portal"):
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    if entry.name.endswith(".json") and entry.name not in _STAMP_SKIP:
                        st = entry.stat()
                        rows.append(f"{entry.name}:{st.st_mtime_ns}:{st.st_size}")
        except OSError:
            continue
    return hashlib.sha1("|".join(sorted(rows)).encode("utf-8")).hexdigest()[:16]


def get_health(workspace: UserWorkspace) -> dict[str, Any]:
    """마지막 성공 시각과 최근 실패를 알려 준다 (조용한 실패 방지)."""
    data = read_json(workspace.health_path, {})
    if not isinstance(data, dict):
        data = {}
    out = {
        "lastSuccess": data.get("lastSuccess", {}),
        "lastFailure": data.get("lastFailure", {}),
        "consecutiveFailures": int(data.get("consecutiveFailures", 0) or 0),
        "outsideChanges": OUTSIDE_CHANGES["n"],
        "dataStamp": data_stamp(workspace),
        "staleDays": None,
        "stale": False,
        "warning": "",
    }
    # 매일 한 번 '꼼꼼히' 가 마지막으로 끝난 때 (사이드바 상태판에 보여 준다)
    full = read_json(workspace.root / "last_full_sync.json", {}) or {}
    out["lastFullSync"] = full.get("lastFullSync") if isinstance(full, dict) else None
    out["authFailed"] = data.get("authFailed") or {}
    out["failStreak"] = data.get("failStreak") or {}
    # 동기화/메일 중 가장 최근 성공을 기준으로 며칠 지났는지 계산
    # 시각은 대부분 시간대 없는 현지 시각이지만, '+09:00'·'Z' 가 붙은 것이 섞이면 비교·뺄셈에서 TypeError 가 나
    # /api/health 가 500 을 냈다. 모두 시간대 없는 현지 시각으로 맞춰 비교한다. 못 읽는 값은 건너뛴다.
    def local_naive(value: Any) -> datetime | None:
        try:
            when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
        return when.astimezone().replace(tzinfo=None) if when.tzinfo else when

    stamps = [t for t in (local_naive(v) for v in out["lastSuccess"].values() if v) if t]
    if stamps:
        days = (datetime.now() - max(stamps)).days
        out["staleDays"] = days
        out["stale"] = days >= 3
    # 두 번 넘게 잇달아 실패한 작업들 (한 번은 학교 서버가 잠깐 느린 것일 때가 많아 띄우지 않는다)
    raw_failures = data.get("failures") if isinstance(data.get("failures"), dict) else {}
    failing = [
        {"kind": kind, **info}
        for kind, info in raw_failures.items()
        if isinstance(info, dict) and int(info.get("count", 0) or 0) >= 2
    ]
    last = out["lastFailure"] if isinstance(out["lastFailure"], dict) else {}
    old_kind = str(last.get("kind") or "")
    old_streak = int(out["failStreak"].get(old_kind, 0) or 0) if isinstance(out["failStreak"], dict) else 0
    if old_kind and old_kind not in raw_failures and old_streak >= 2:
        # 1.12.53 까지의 기록(작업별 실패가 없음)
        category, title, hint = FAILURE_UNKNOWN
        failing.append({"kind": old_kind, "since": last.get("at"), "at": last.get("at"), "count": old_streak,
                        "category": category, "title": title, "hint": hint, "reason": last.get("reason", ""), "tail": []})
    failing.sort(key=lambda f: -int(f.get("count", 0) or 0))
    out["failures"] = raw_failures
    out["failing"] = failing
    auth = data.get("authFailed") or {}
    if auth:
        names = {"emails": "학교 메일", "sync": "LMS", "deadlines": "LMS"}
        who = " · ".join(sorted({names.get(k, k) for k in auth}))
        out["authPaused"] = sorted(auth)
        # 학교 서버는 맞는 비밀번호도 몇 시간씩 거절하다 풀릴 때가 있다(9/27, 10/12 13:44~16:02).
        # 곧장 '비밀번호를 확인하라' 고 하면 멀쩡한 비밀번호를 의심하게 되므로, 2시간 뒤 다시 해 본다는 것을 먼저 알린다.
        # 서버가 한 말은 화면에 늘어놓지 않고 '자세히 복사' 로만 준다 (authReason, 2026-11-10 사용자: 오류 글은 짧게)
        reasons = [str(v.get("reason")) for v in auth.values() if isinstance(v, dict) and v.get("reason")]
        if reasons:
            out["authReason"] = reasons[0]
        out["warning"] = f"{who} 서버가 로그인을 거절했어요. 2시간 뒤 자동으로 다시 해 볼게요."
    elif failing:
        # 예전엔 'deadlines이(가) 7번 연속 실패했습니다' 처럼 횟수만 컸고 왜 실패했는지는 없었다. 횟수는 모든 작업을
        # 합친 수라 실제보다 커 보였다. 이제 작업마다 언제부터 안 되는지와 까닭 갈래(failures[kind])를 말한다
        top = failing[0]
        out["warning"] = FAIL_WARNINGS.get(top["kind"], FAIL_WARNINGS[""]).format(
            since=_short_when(top.get("since")), count=top.get("count", 0)
        )
    elif out["stale"]:
        out["warning"] = f"{out['staleDays']}일째 동기화가 되지 않았습니다."
    # 맥·리눅스: 비밀번호를 저장소에서 못 꺼내면 LMS·메일이 모두 실패한다. 다른 알림보다 먼저, 까닭과 할 일을 말한다
    problems = secret_read_problems(workspace)
    if problems:
        labels = " · ".join(SECRET_LABELS.get(k, k) for k in problems)
        waiting = secret_store.waiting()
        out["keychain"] = {"keys": sorted(problems), "waiting": waiting}
        out["warning"] = (
            KEYCHAIN_WAIT_MESSAGE if waiting else secret_store.read_problem(labels, next(iter(problems.values())))
        )
    return out


# 자동 실행에 쓰는 계정. 칸이 비었으면 스케줄러가 자동으로 돌리지 않는다(app.scheduler_loop · account_ready).
# 2026-10-25 새 데이터 폴더로 재현: 계정을 넣기 전인 켠 지 0.8분·17.2분에 메일 자동 확인이 '계정을 먼저 입력' 으로
# 실패해 '동기화가 계속 실패하고 있어요' 띠가 떴고, 실패마다 두 배로 느는 간격 때문에 32분에 계정을 넣고도
# 47분에야 처음 받았다(늦게 넣을수록 최대 6시간). 계정이 오래전부터 있던 이 PC 에선 안 나고 새 기기마다 났다.
TASK_ACCOUNT_KEYS = {
    "emails": ("SCHOOL_EMAIL", "SCHOOL_EMAIL_PASSWORD"),
    "deadlines": ("LMS_ID", "LMS_PASSWORD"),
    "sync": ("LMS_ID", "LMS_PASSWORD"),
}
# 작업마다 문장을 통째로 둔다. '{이름} {횟수}번' 처럼 빈자리 둘을 띄어 쓰면 영어 화면 번역표가 이름을 잘못 끊었다.
# 까닭(갈래·할 일·서버의 말)은 화면이 failing 으로 따로 그린다
FAIL_WARNINGS = {
    "emails": "메일 가져오기가 {since}부터 안 되고 있어요 ({count}번 시도).",
    "deadlines": "마감 확인이 {since}부터 안 되고 있어요 ({count}번 시도).",
    "sync": "자료 동기화가 {since}부터 안 되고 있어요 ({count}번 시도).",
    "": "동기화가 {since}부터 안 되고 있어요 ({count}번 시도).",
}


def _short_when(stamp: Any) -> str:
    """'21:10' (오늘) · '11월 3일 21:10' (다른 날)."""
    try:
        when = datetime.fromisoformat(str(stamp))
    except (TypeError, ValueError):
        return "얼마 전"
    if when.date() == datetime.now().date():
        return when.strftime("%H:%M")
    return f"{when.month}월 {when.day}일 {when.strftime('%H:%M')}"


def account_ready(config: dict[str, Any], kind: str) -> bool:
    """그 작업에 필요한 계정 칸이 다 찼는지 (read_config 처럼 비밀 값을 푼 설정을 받는다)."""
    return all(str(config.get(key) or "").strip() for key in TASK_ACCOUNT_KEYS.get(kind, ()))


def reset_task_failures(workspace: UserWorkspace, kinds: list[str]) -> None:
    """계정을 넣거나 바꾼 작업의 실패 기록(늘어난 쉬는 간격·로그인 거절)을 지운다. 수동 새로고침을 안 눌러도 곧 다시 한다."""
    data = read_json(workspace.health_path, {})
    if not isinstance(data, dict):
        return
    changed = False
    for name in ("failStreak", "authFailed", "failures"):
        bucket = data.get(name)
        if isinstance(bucket, dict):
            for kind in kinds:
                changed = bucket.pop(kind, None) is not None or changed
    if (data.get("lastFailure") or {}).get("kind") in kinds:
        data.pop("lastFailure", None)
        data["consecutiveFailures"] = 0
        changed = True
    if not changed:
        return
    try:
        atomic_write_text(workspace.health_path, json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def _failure_reason(logs: list[Any]) -> str:
    """작업 로그에서 실패 까닭 한 줄 ('작업이 실패했습니다: …' 의 뒷부분). 소스 위치 '(email_reader.py:1403)' 는 로그에만 둔다."""
    for line in reversed(logs[-40:]):
        text = str(line)
        if "작업이 실패했습니다:" in text:
            reason = text.split("작업이 실패했습니다:", 1)[1].strip()
            return re.sub(r"\s*\([\w.]+\.py:\d+\)$", "", reason)[:160]
        if text.startswith("[오류]"):
            return text[4:].strip()[:160]
    return ""


# 실패 까닭 갈래. 위에서부터 먼저 맞는 것을 쓴다.
# 예전엔 'deadlines이(가) 7번 연속 실패' 만 떠서 비밀번호 탓인지, 학교 서버가 막은 것인지, 사이트가 바뀐 것인지
# 알 수 없었고, 로그는 메모리에만 있어 앱을 다시 켜면 까닭도 사라졌다(2026-11-03 사용자 신고).
FAILURE_KINDS: list[tuple[str, str, str, tuple[str, ...]]] = [
    ("account", "계정 정보가 없어요", "설정에서 계정을 넣어 주세요.",
     (r"먼저 입력해 주세요", r"키체인", r"비밀번호를 꺼내지")),
    ("login", "로그인이 거절됐어요", "비밀번호가 바뀌었거나 학교 로그인 서버가 잠시 막은 것일 수 있어요.",
     (r"로그인에 실패",)),
    ("browser", "브라우저를 띄우지 못했어요", "Edge 를 업데이트하거나 컴퓨터를 다시 켠 뒤 해 보세요.",
     (r"브라우저를 준비하지 못", r"Executable doesn't exist", r"BrowserType\.launch", r"playwright install")),
    ("server", "학교 서버가 요청을 거절했어요", "학교 서버가 바쁘거나 점검 중이에요. 잠시 뒤 다시 해 볼게요.",
     (r"HTTP (?:403|429|5\d\d)\b", r"\b(?:429|50[0234]) (?:Too Many|Internal|Bad Gateway|Service|Gateway)",
      r"Too Many Requests", r"Service Unavailable")),
    ("network", "인터넷이나 학교 서버에 닿지 않아요", "인터넷 연결을 확인해 주세요. 학교 서버 점검 중일 수도 있어요.",
     (r"net::ERR_(?:NAME_NOT_RESOLVED|INTERNET_DISCONNECTED|NETWORK_CHANGED|ADDRESS_UNREACHABLE|CONNECTION_\w+|TIMED_OUT|PROXY\w*)",
      r"getaddrinfo", r"WinError 100(?:51|53|54|60|61|65)", r"Errno 1100[14]", r"Connection(?:Refused|Reset|Aborted)?Error",
      r"Connection (?:refused|reset|aborted)", r"Name or service not known", r"No route to host",
      r"Network is unreachable", r"\btimed out\b")),
    ("site", "학교 사이트에서 필요한 것을 못 찾았어요", "사이트가 느리거나 모양이 바뀐 것일 수 있어요. 계속되면 앱 업데이트가 필요하니 알려 주세요.",
     (r"waiting for (?:locator|selector)", r"JSONDecodeError", r"Expecting value", r"KeyError",
      r"'NoneType' object", r"로그인 화면이 예상과 달라")),
    ("timeout", "학교 사이트가 너무 느려요", "학교 서버가 느린 때예요. 잠시 뒤 다시 해 볼게요.",
     (r"Timeout \d+ms exceeded", r"TimeoutError")),
    ("drive", "Google Drive 연결에 문제가 있어요", "설정에서 구글을 다시 연결해 주세요.",
     (r"invalid_grant", r"googleapiclient", r"HttpError", r"RefreshError")),
    # 다른 프로그램(OneDrive·PDF 뷰어)이 잠깐 쥐고 있는 파일은 놓으면 다음 동기화가 저절로 저장한다 → 화면은 한 줄로(app.js HEALTH_QUIET)
    ("busy", "파일이 다른 프로그램에 열려 있어요", "그 파일을 닫으면 다음 동기화 때 저절로 저장해요.",
     (r"WinError 32", r"being used by another process", r"Resource busy")),
    ("disk", "파일을 저장하지 못했어요", "저장 공간이 넉넉한지, 저장 폴더에 쓸 수 있는지 확인해 주세요.",
     (r"No space left", r"Errno 28", r"Permission denied", r"PermissionError")),
]
FAILURE_UNKNOWN = ("unknown", "알 수 없는 오류가 났어요", "계속되면 설정의 실행 로그를 보내 주세요.")


def classify_failure(logs: list[Any]) -> dict[str, str]:
    """실패한 작업의 로그로 까닭 갈래를 고른다 {category, title, hint, reason}.

    로그 전체를 훑지 않고 마지막 오류 추적(Traceback)·실패 줄부터 끝까지만 본다. 과목 하나가 지난 학기라
    '콘텐츠 API 실패 (403)' 로 건너뛰는 것은 정상이라(CLAUDE.md 5절) 그런 줄로 '서버 거절' 을 고르면 안 된다.
    """
    lines = [str(line) for line in logs[-200:]]
    start = None
    for at in range(len(lines) - 1, -1, -1):
        text = lines[at]
        if text.startswith("Traceback (most recent call last)") or "작업이 실패했습니다:" in text or text.startswith("[오류]"):
            start = at
            if text.startswith("Traceback"):
                break
    # 실패 줄 바로 앞의 '로그인 검증 실패 (HTTP 503)' 같은 진단도 함께 본다
    window = "\n".join(lines[max(0, (start if start is not None else len(lines)) - 6):])
    reason = _failure_reason(lines)
    for category, title, hint, patterns in FAILURE_KINDS:
        if any(re.search(p, window) for p in patterns):
            if category == "drive":
                from calendar_sync import GOOGLE_APP_BROKEN, google_app_broken

                # 앱의 구글 프로젝트가 지워진 것(2026-12 에 겪음)은 사용자가 다시 연결해도 낫지 않는다
                if google_app_broken(window) or "앱 쪽 문제" in window:
                    hint = GOOGLE_APP_BROKEN
            return {"category": category, "title": title, "hint": hint, "reason": reason}
    category, title, hint = FAILURE_UNKNOWN
    return {"category": category, "title": title, "hint": hint, "reason": reason}


_health_lock = threading.Lock()  # 메일과 자료 작업이 나란히 끝나면 서로의 기록을 옛 값으로 덮어쓸 수 있다


def record_task_result(*args: Any, **kwargs: Any) -> dict[str, Any]:
    with _health_lock:
        return _record_task_result(*args, **kwargs)


def _record_task_result(
    workspace: UserWorkspace, kind: str, return_code: int, auth_failed: bool = False, auth_reason: str = "",
    reason: str = "", logs: list[Any] | None = None,
) -> dict[str, Any]:
    """작업 성공/실패를 기록한다. 실패가 쌓이면 사용자에게 알리기 위함.

    failStreak: 작업 종류별 연속 실패 수 (자동 재시도 간격을 늘리는 데 쓴다).
    authFailed: 서버가 로그인을 거절한 때와 그때의 설정 파일 도장. 설정이 바뀌기 전에는
    자동으로 다시 두드리지 않는다. 2026-09-24~25 에 학교 메일 로그인이 거절된 채
    5분마다 다시 시도해 하루 수백 번 실패 로그인을 보냈다(계정 잠김 위험).
    """
    data = read_json(workspace.health_path, {})
    if not isinstance(data, dict):
        data = {}
    data.setdefault("lastSuccess", {})
    streaks = data.setdefault("failStreak", {})
    auth = data.setdefault("authFailed", {})
    # 작업마다 따로 둔 실패 기록. lastFailure 는 하나뿐이라 메일이 5분마다 성공할 때마다 지워졌고,
    # 그러면 마감 확인은 '실패 뒤 쉬는 간격' 을 잴 시각을 잃어 곧바로 다시 하고 또 실패해 횟수만 불었다(app.next_due_job).
    failures = data.setdefault("failures", {})
    stamp = now_iso()
    if return_code == 0:
        data["lastSuccess"][kind] = stamp
        streaks.pop(kind, None)
        auth.pop(kind, None)
        failures.pop(kind, None)
        if (data.get("lastFailure") or {}).get("kind") == kind:
            data.pop("lastFailure", None)
        data["consecutiveFailures"] = sum(int(v.get("count", 0) or 0) for v in failures.values() if isinstance(v, dict))
    else:
        data["consecutiveFailures"] = int(data.get("consecutiveFailures", 0) or 0) + 1
        data["lastFailure"] = {"kind": kind, "at": stamp, "code": return_code}
        if reason:
            data["lastFailure"]["reason"] = reason
        streaks[kind] = int(streaks.get(kind, 0) or 0) + 1
        prev = failures.get(kind) if isinstance(failures.get(kind), dict) else {}
        info = classify_failure(logs or [])
        if reason and not info.get("reason"):
            info["reason"] = reason
        failures[kind] = {
            "since": prev.get("since") or stamp,
            "at": stamp,
            "count": int(prev.get("count", 0) or 0) + 1,
            "code": return_code,
            **info,
            # 앱을 다시 켜도 까닭을 볼 수 있게 마지막 로그 몇 줄을 남긴다 (작업 로그는 메모리에만 있다)
            "tail": [str(line).rstrip()[:300] for line in (logs or [])[-30:]],
        }
        if auth_failed:
            auth[kind] = {"at": stamp, "configStamp": list(_file_stamp(workspace.config_path))}
            if auth_reason:
                auth[kind]["reason"] = auth_reason
    try:
        workspace.root.mkdir(parents=True, exist_ok=True)
        atomic_write_text(workspace.health_path, 
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except OSError:
        pass
    return data


SEMESTER_RE = re.compile(r"\[\s*(\d{4})[_\s-]*(\d)\s*학기")


def extract_semester(course: str) -> str:
    """'일반화학Ⅰ (...)_03[ 2026_1학기 ]' → '2026-1학기'. 못 찾으면 '기타'."""
    m = SEMESTER_RE.search(str(course or ""))
    return f"{m.group(1)}-{m.group(2)}학기" if m else "기타"


def human_size(num: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if abs(num) < 1024 or unit == "GB":
            return f"{num:.1f} {unit}" if unit != "B" else f"{int(num)} B"
        num /= 1024
    return f"{num:.1f} GB"


def _path_key(path: Path) -> str:
    """같은 파일인지 견줄 글자. Windows 는 대소문자를 가리지 않고, 맥은 한글을 풀어 적은 이름도 같은 파일로 본다."""
    text = os.path.normcase(os.path.abspath(path))
    # Windows·리눅스에서는 풀어 적은 이름이 다른 파일이다. 합쳐 보면 하나만 옮기고 기록은 둘 다 지운다
    return unicodedata.normalize("NFC", text) if sys.platform == "darwin" else text


def _recorded_files(download_dir: Path, metadata: Any):
    """기록에 있는 자료마다 (견줄 글자, 실제 자리, 기록 이름, 기록). 다운로드 폴더 밖을 가리키는 기록은 뺀다."""
    if not isinstance(metadata, dict):
        return
    root = _path_key(download_dir).rstrip(os.sep) + os.sep
    for name, meta in metadata.items():
        if not isinstance(meta, dict):
            continue
        path = download_dir / stored_relpath(str(name), meta)
        key = _path_key(path)
        if key.startswith(root):
            yield key, path, str(name), meta


def get_storage(workspace: UserWorkspace) -> dict[str, Any]:
    """다운로드 폴더 용량과 디스크 여유 공간, 학기·과목별 사용량."""
    config = read_config(workspace)
    download_dir = Path(config.get("DOWNLOAD_PATH", str(workspace.default_download_path)))
    metadata = read_json(workspace.file_metadata_log, {})
    if not isinstance(metadata, dict):
        metadata = {}

    per_semester: dict[str, dict[str, Any]] = {}
    per_course: dict[tuple[str, str], dict[str, Any]] = {}  # 체육·세미나처럼 학기마다 이름이 같은 과목은 따로
    total = 0
    file_count = 0
    unknown = {"bytes": 0, "count": 0}
    # 이름이 아니라 자리로 맞춘다 (cleanup_storage 와 같은 기준이라 보이는 개수만큼만 치운다)
    recorded = {key: meta for key, _path, _name, meta in _recorded_files(download_dir, metadata)}

    if download_dir.exists():
        for entry in download_dir.rglob("*"):
            if not entry.is_file():
                continue
            try:
                size = entry.stat().st_size
            except OSError:
                continue
            total += size
            file_count += 1
            meta = recorded.get(_path_key(entry))
            if not meta:
                unknown["bytes"] += size
                unknown["count"] += 1
                continue
            course = str(meta.get("course", ""))
            label = extract_course_label(course)
            sem = extract_semester(course)
            s = per_semester.setdefault(sem, {"bytes": 0, "count": 0, "courses": set()})
            s["bytes"] += size
            s["count"] += 1
            s["courses"].add(label)
            c = per_course.setdefault((sem, label), {"bytes": 0, "count": 0})
            c["bytes"] += size
            c["count"] += 1

    try:
        usage = shutil.disk_usage(str(download_dir if download_dir.exists() else workspace.root))
        disk = {
            "totalBytes": usage.total,
            "freeBytes": usage.free,
            "usedPercent": round((usage.total - usage.free) / usage.total * 100, 1),
            "freeHuman": human_size(usage.free),
            "totalHuman": human_size(usage.total),
            # 5GB 미만이면 경고
            "low": usage.free < 5 * 1024**3,
        }
    except Exception:
        disk = {}

    app_bytes = total - unknown["bytes"]
    # 다운로드 경로가 개인 폴더(Downloads/문서/바탕화면 등)로 잡혀 있으면 알려 준다
    # 앱 전용 폴더(C:\lms-autosaver\downloads)도 이름이 'downloads' 라 예전에는 잘못 경고했다.
    # 사용자 폴더 아래에 있는 진짜 개인 폴더일 때만 알린다.
    personal_dirs = {"downloads", "documents", "desktop", "다운로드", "문서", "바탕화면"}
    try:
        under_home = Path.home().resolve() in download_dir.resolve().parents
    except OSError:
        under_home = False
    shared_folder = download_dir.name.lower() in personal_dirs and under_home

    return {
        "downloadPath": str(download_dir),
        "sharedFolder": shared_folder,
        "totalBytes": total,
        "totalHuman": human_size(total),
        "appBytes": app_bytes,
        "appHuman": human_size(app_bytes),
        "appFileCount": file_count - unknown["count"],
        "fileCount": file_count,
        "disk": disk,
        "semesters": sorted(
            (
                {
                    "name": name,
                    "bytes": v["bytes"],
                    "human": human_size(v["bytes"]),
                    "count": v["count"],
                    "courseCount": len(v["courses"]),
                }
                for name, v in per_semester.items()
            ),
            key=lambda x: x["name"],
            reverse=True,
        ),
        "courses": sorted(
            (
                {
                    "name": name,
                    "bytes": v["bytes"],
                    "human": human_size(v["bytes"]),
                    "count": v["count"],
                    "semester": sem,
                }
                for (sem, name), v in per_course.items()
            ),
            key=lambda x: x["bytes"],
            reverse=True,
        ),
        # 앱이 받지 않은 파일 = 사용자 개인 파일. 표시만 하고 절대 지우지 않는다.
        "unknown": {**unknown, "human": human_size(unknown["bytes"])},
        # 설정 화면에서 '앱이 차지하는 크기' 와 '강의자료 크기' 를 따로 보여 주려고 나눴다.
        "app": app_footprint(workspace, download_dir),
        "localSave": local_save_footprint(workspace, config),
        "cloudSave": cloud_save_footprint(config),
    }


def pick_folder_dialog() -> str:
    """운영체제 기본 '폴더 선택' 창을 띄워 고른 경로를 돌려준다 (취소하면 빈 문자열).

    예전에는 tkinter 를 썼는데, 설치 파일(daling.spec)이 크기를 줄이려고 tkinter 를 빼서
    설치형 앱에서는 '폴더 바꾸기'·'폴더 고르기' 가 늘 실패했다. 맥에서는 tkinter 창을
    서버 스레드에서 열 수도 없다. 앱 창(pywebview)이 가진 폴더 창을 쓴다.
    개발 서버처럼 앱 창이 없을 때만 tkinter 로 대신한다.
    """
    try:
        import webview

        if webview.windows:
            result = webview.windows[0].create_file_dialog(webview.FileDialog.FOLDER)
            if not result:
                return ""
            return str(result[0] if isinstance(result, (list, tuple)) else result)
    except ImportError:
        pass
    try:
        import tkinter
        from tkinter import filedialog
    except ImportError:
        # 리눅스 배포판 파이썬은 tkinter 를 따로 깔아야 한다(python3-tk) — 'No module named _tkinter' 대신 알아듣게
        raise RuntimeError("폴더 고르기 창을 열 수 없어요. 앱 창에서 다시 해 주세요.") from None

    root_widget = tkinter.Tk()
    root_widget.withdraw()
    root_widget.attributes("-topmost", True)
    try:
        return filedialog.askdirectory(title="저장 폴더 선택") or ""
    finally:
        root_widget.destroy()


def drive_root_folder_name() -> str:
    """드라이브에 만드는 맨 위 폴더 이름 (folder_layout.DRIVE_ROOT_FOLDER = drive_uploader.ROOT_FOLDER).

    예전엔 drive_uploader 를 불러와 읽어서 구글 라이브러리가 함께 올라왔고, 이 함수를 부르는
    /api/config 가 앱을 켤 때마다 1초 걸려 첫 화면이 그만큼 늦었다.
    """
    from folder_layout import DRIVE_ROOT_FOLDER

    return DRIVE_ROOT_FOLDER




def _dir_size(path: Path, skip: Path | None = None) -> tuple[int, int]:
    """폴더 전체 크기와 파일 수. skip 아래는 세지 않는다 (재귀 대신 스택으로)."""
    total = count = 0
    skip_text = os.path.normcase(str(skip)) if skip else ""
    stack = [str(path)]
    while stack:
        current = stack.pop()
        if skip_text and os.path.normcase(current) == skip_text:
            continue
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                            count += 1
                    except OSError:
                        continue
        except OSError:
            continue
    return total, count


# 프로그램·브라우저 폴더는 거의 안 바뀌는데 파일이 수천 개다(브라우저만 700MB).
# 설정 화면을 열 때마다 훑지 않게 10분 동안 기억한다.
_FOOTPRINT_CACHE: dict[str, tuple[float, int]] = {}


def _cached_dir_size(key: str, path: Path) -> int:
    hit = _FOOTPRINT_CACHE.get(key)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    size = _dir_size(path)[0] if path.exists() else 0
    _FOOTPRINT_CACHE[key] = (time.time(), size)
    return size


def app_footprint(workspace: UserWorkspace, download_dir: Path) -> dict[str, Any]:
    """강의자료를 뺀 앱 자체의 크기: 프로그램 + LMS 접속용 브라우저 + 앱 데이터(메일·설정)."""
    parts = []
    if getattr(sys, "frozen", False):
        program = Path(sys.executable).resolve().parent
        appimage = os.environ.get("APPIMAGE", "")
        if appimage and Path(appimage).is_file():
            # 리눅스 AppImage: 실행 폴더는 풀린 임시 마운트라 크기가 디스크와 다르다 — 실제로 차지하는 건 AppImage 파일 하나
            size = Path(appimage).stat().st_size
        else:
            # 맥은 실행 파일이 Daling.app/Contents/MacOS 에 홀로 있고 몸통은 Contents/Frameworks·Resources 에 있다
            if sys.platform == "darwin" and program.name == "MacOS" and program.parent.name == "Contents":
                program = program.parent
            size = _cached_dir_size("program", program)
        parts.append({"key": "program", "label": "프로그램", "bytes": size})
    try:
        import browser_setup

        # 앱은 화면 없는 크로미움(chromium_headless_shell)만 쓴다 (browser_setup 이 --only-shell 로 받음).
        # 같은 폴더에 개발용으로 받은 일반 크로미움(430MB)이 있을 수 있는데 앱 몫이 아니라 세지 않는다.
        shell_bytes = sum(_cached_dir_size(f"browser:{d.name}", d) for d in browser_setup.shell_dirs())
        unused = browser_setup.shell_unused()
    except Exception:
        shell_bytes, unused = 0, False
    if shell_bytes:
        # Windows 는 Edge 로 로그인한다(4.1). 그 전에 받아 둔 셸(약 270MB)은 안 쓰이니 그렇게 적고, 휴지통으로 보낼 수 있게 한다.
        label = "예전에 받은 브라우저 (지금은 안 씀)" if unused else "LMS 로그인용 브라우저"
        parts.append({"key": "browser", "label": label, "bytes": shell_bytes, "unused": unused})
    # 데이터 폴더 안에 강의자료 폴더가 들어 있으니 그것만 빼고 센다
    data_bytes = _dir_size(workspace.root, skip=download_dir)[0] if workspace.root.exists() else 0
    parts.append({"key": "data", "label": "메일·설정 데이터", "bytes": data_bytes})
    for p in parts:
        p["human"] = human_size(p["bytes"])
    total = sum(p["bytes"] for p in parts)
    return {"bytes": total, "human": human_size(total), "parts": parts}


def trash_old_browser(workspace: UserWorkspace) -> dict[str, Any]:
    """Edge 를 쓰는 PC 에서 예전에 받은 LMS 로그인 브라우저(헤드리스 셸)를 휴지통으로 보낸다.

    지우지 않는다 — 사용자가 휴지통에서 되살릴 수 있다. Edge 가 나중에 실패하면 launch_lms_browser 가 다시 받는다.
    개발용 chromium-* 는 shell_dirs 에 들지 않아 건드리지 않는다.
    """
    import browser_setup

    if not browser_setup.shell_unused():
        return {"ok": False, "message": "이 컴퓨터는 이 브라우저로 LMS에 로그인해요. 정리하지 않을게요."}
    with task_lock:
        busy = any(
            task_states.get(task_key(workspace.user_id, kind), {}).get("running")
            for kind in ("sync", "deadlines", "verify")
        )
    if busy:
        return {"ok": False, "message": "LMS 확인이 끝난 뒤에 다시 해 주세요."}
    dirs = browser_setup.shell_dirs()
    if not dirs:
        return {"ok": True, "message": "정리할 브라우저가 없어요."}
    moved_bytes, failed = 0, 0
    for d in dirs:
        size = _cached_dir_size(f"browser:{d.name}", d)
        if browser_setup.recycle(d):
            moved_bytes += size
        else:
            failed += 1
        _FOOTPRINT_CACHE.pop(f"browser:{d.name}", None)
    if failed:
        return {"ok": False, "message": "쓰는 중이라 옮기지 못했어요. 잠시 뒤 다시 해 주세요."}
    return {"ok": True, "message": f"휴지통으로 옮겼어요 ({human_size(moved_bytes)})"}


def cloud_save_footprint(config: dict[str, Any]) -> dict[str, Any]:
    """켜 둔 클라우드 폴더(Daling 강의자료)가 이 PC 에서 차지하는 크기."""
    parts = []
    for cloud in cloud_targets(config):
        if not cloud["on"]:
            continue
        folder = Path(cloud["folder"])
        size, count = _dir_size(folder) if folder.exists() else (0, 0)
        parts.append({"label": cloud["label"], "bytes": size, "count": count, "human": human_size(size)})
    total = sum(item["bytes"] for item in parts)
    return {"bytes": total, "human": human_size(total), "count": sum(item["count"] for item in parts), "parts": parts}


def local_save_footprint(workspace: UserWorkspace, config: dict[str, Any]) -> dict[str, Any]:
    """내 컴퓨터 저장 폴더가 차지하는 크기. 꺼져 있으면 폴더만 알려 준다."""
    folder = get_local_save_dir(workspace)
    enabled = local_autosave_mode(config) != "off"
    size = count = 0
    if enabled and folder.exists():
        size, count = _dir_size(folder)
    return {
        "enabled": enabled,
        "path": str(folder),
        "bytes": size,
        "count": count,
        "human": human_size(size),
    }


def cleanup_storage(workspace: UserWorkspace, payload: dict[str, Any]) -> dict[str, Any]:
    """학기 또는 과목 단위로 '앱이 내려받은' 파일만 휴지통으로 보낸다.

    안전장치:
    - 폴더를 훑어 이름으로 찾지 않고, 기록(file_metadata.json)이 가리키는 바로 그 자리의 파일만 옮긴다.
      예전엔 파일 이름만 맞춰 봐서, 1학기만 골라도 2학기의 같은 이름 파일(Syllabus.pdf)과 사용자가 직접 넣은
      같은 이름 파일까지 지웠다(2026-12-23 재현: 1학기 3개를 고르면 5개가 지워짐).
    - 바로 지우지 않고 휴지통으로. 휴지통이 안 받는 파일은 파일도 기록도 그대로 둔다.
    - 대상이 명시되지 않으면 아무것도 옮기지 않는다.
    downloaded_files.json 은 파일 이름이 아니라 받은 주소를 적어 두는 곳이라 손대지 않는다 — 치운 자료를 다음
    동기화가 다시 받아 오지 않는다(화면에도 그렇게 적었다).
    """
    semesters = {str(s) for s in payload.get("semesters", []) if str(s).strip()}
    # 과목은 학기와 짝으로 받는다. 이름만 받던 때는 1학기 체육을 고르면 2학기 체육까지 치웠다
    courses = {
        (str(c.get("semester") or ""), str(c.get("name") or ""))
        for c in payload.get("courses", [])
        if isinstance(c, dict) and str(c.get("name") or "").strip()
    }
    if not semesters and not courses:
        raise ValueError("지울 학기나 과목을 선택해 주세요.")

    # 동기화는 끝날 때 기록을 통째로 다시 쓴다. 겹치면 치운 자료의 기록이 되살아나거나 새 자료의 기록이 사라진다.
    # 앱을 꺼 둔 사이 시작한 하루 한 번 동기화와, 동기화가 끝난 뒤 폴더 정리(finishing)도 같은 기록을 쓴다
    with task_lock:
        task = task_states.get(task_key(workspace.user_id, "sync"), {})
        busy = (task.get("running") and task.get("kind") == "sync") or task.get("finishing")
        if not busy and not background_sync.busy(workspace.root):
            busy = workspace.user_id in _storage_cleaning
            if not busy:
                _storage_cleaning.add(workspace.user_id)  # 치우는 동안 start_task 가 동기화를 시작하지 않는다
        else:
            busy = True
    if busy:
        return {"ok": False, "removed": 0, "message": "강의자료를 받거나 정리하는 중이에요. 끝난 뒤에 다시 해 주세요."}
    try:
        return _cleanup_storage(workspace, semesters, courses)
    finally:
        with task_lock:
            _storage_cleaning.discard(workspace.user_id)


_storage_cleaning: set[str] = set()  # 강의자료를 휴지통으로 옮기는 중인 사용자 (task_lock 으로 지킨다)


def _cleanup_storage(workspace: UserWorkspace, semesters: set[str], courses: set[tuple[str, str]]) -> dict[str, Any]:
    config = read_config(workspace)
    download_dir = Path(config.get("DOWNLOAD_PATH", str(workspace.default_download_path)))
    metadata = read_json(workspace.file_metadata_log, {})

    targets: dict[str, tuple[Path, int, list[str]]] = {}
    keep: set[str] = set()  # 고르지 않은 자료가 쓰는 자리
    for key, path, name, meta in _recorded_files(download_dir, metadata):
        course = str(meta.get("course", ""))
        sem = extract_semester(course)
        if sem not in semesters and (sem, extract_course_label(course)) not in courses:
            keep.add(key)
            continue
        try:
            size = path.stat().st_size
        except OSError:
            continue
        targets.setdefault(key, (path, size, []))[2].append(name)
    for key in keep:
        targets.pop(key, None)

    import file_trash

    moved = set(file_trash.send_to_trash([path for path, _size, _names in targets.values()]))
    done = [item for item in targets.values() if item[0] in moved]
    freed = sum(size for _path, size, _names in done)
    failed = len(targets) - len(done)

    if done:
        # 옮기는 사이 바뀌었을 수 있으니 다시 읽어 치운 것만 뺀다
        fresh = read_json(workspace.file_metadata_log, {})
        if isinstance(fresh, dict) and fresh:
            for _path, _size, names in done:
                for name in names:
                    fresh.pop(name, None)
            atomic_write_text(workspace.file_metadata_log, 
                json.dumps(fresh, ensure_ascii=False, indent=2), encoding="utf-8"
            )

    if done and failed:
        message = f"{len(done)}개를 휴지통으로 옮겼어요 ({human_size(freed)}). {failed}개는 옮기지 못해 그대로 두었어요."
    elif done:
        message = f"{len(done)}개를 휴지통으로 옮겼어요 ({human_size(freed)})"
    elif failed:
        message = "휴지통으로 옮기지 못해 그대로 두었어요. 파일이 열려 있거나 휴지통이 없는 드라이브일 수 있어요."
    else:
        message = "정리할 자료가 없어요."
    return {
        "ok": bool(done) or not failed,
        "removed": len(done),
        "failed": failed,
        "freedBytes": freed,
        "freedHuman": human_size(freed),
        "message": message,
    }


def get_shelves(workspace: UserWorkspace) -> dict[str, Any]:
    """사용자가 직접 만든 자료 폴더(책장)."""
    data = read_json(workspace.shelves_path, {})
    if not isinstance(data, dict):
        data = {}
    shelves = data.get("shelves")
    if not isinstance(shelves, list):
        shelves = []
    cleaned = []
    for s in shelves:
        if not isinstance(s, dict) or not s.get("id"):
            continue
        cleaned.append(
            {
                "id": str(s.get("id")),
                "name": str(s.get("name", "새 폴더")),
                "files": [str(f) for f in s.get("files", []) if str(f).strip()],
                "courses": [str(c) for c in s.get("courses", []) if str(c).strip()],
            }
        )
    return {"shelves": cleaned}


def save_shelves(workspace: UserWorkspace, payload: dict[str, Any]) -> dict[str, Any]:
    """폴더 목록 전체를 저장한다 (만들기·이름변경·항목이동·삭제 공용)."""
    shelves = payload.get("shelves")
    if not isinstance(shelves, list):
        raise ValueError("폴더 목록이 올바르지 않습니다.")
    cleaned = []
    for s in shelves[:60]:
        if not isinstance(s, dict):
            continue
        name = str(s.get("name", "")).strip() or "새 폴더"
        cleaned.append(
            {
                "id": str(s.get("id") or f"shelf-{secrets.token_hex(5)}"),
                "name": name[:60],
                "files": [str(f) for f in s.get("files", [])][:500],
                "courses": [str(c) for c in s.get("courses", [])][:100],
            }
        )
    workspace.root.mkdir(parents=True, exist_ok=True)
    atomic_write_text(workspace.shelves_path, 
        json.dumps({"shelves": cleaned}, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return {"ok": True, "shelves": cleaned}


ALLOWED_LINK_HOSTS = (".dgist.ac.kr",)
# 설정 'AI 연결' 카드의 설치 안내 (app.js AI_INSTALL_URL 과 같게). 이 주소와 똑같을 때만 연다
AI_HELP_LINKS = {
    "https://docs.claude.com/en/docs/claude-code/setup",
    "https://github.com/google-gemini/gemini-cli",
    "https://github.com/openai/codex",
}


def open_mail_link(payload: dict[str, Any]) -> dict[str, Any]:
    """메일 본문에서 누른 링크를 기본 브라우저로 연다.

    본문은 스크립트를 막은 iframe 안에 있어서 링크를 눌러도 아무 일이 없었다
    (새 창을 여는 동작이 iframe 보안 설정에 막힌다). 메일 앱들이 하는 대로
    바깥 브라우저로 넘긴다. 주소창이 보이는 브라우저에서 열리는 편이,
    앱 안에서 여는 것보다 어디로 가는지 알아보기 쉽고 안전하다.

    학교 밖 주소도 연다. 메일 링크는 설문(forms.gle)·신청 페이지처럼
    학교 밖으로 가는 것이 많다. 다만 사람이 직접 누른 것만 열고,
    http·https 가 아닌 주소(파일·프로그램 실행 등)는 열지 않는다.
    """
    from urllib.parse import urlparse

    url = str(payload.get("url", "")).strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("열 수 없는 주소입니다.")

    opened = False
    if not MULTI_USER_MODE:
        try:
            opened = webbrowser.open(url)
        except Exception:
            opened = False
    return {"ok": True, "url": url, "host": parsed.hostname, "opened": opened}


def open_external_url(payload: dict[str, Any]) -> dict[str, Any]:
    """학교 사이트를 기본 브라우저로 연다.

    아무 주소나 열지 않도록 dgist.ac.kr 도메인만 허용한다.
    (화면에서 넘어온 값이라도 그대로 믿지 않는다)
    """
    from urllib.parse import urlparse

    url = str(payload.get("url", "")).strip()
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https"):
        raise ValueError("열 수 없는 주소입니다.")
    if not (host == "dgist.ac.kr" or host.endswith(ALLOWED_LINK_HOSTS)):
        # FGLP 파견 대학의 홈페이지·여름학기 안내·위키백과·지도·사진 출처는 앱에 넣어 둔 주소와 똑같을 때만
        import fglp

        if url not in fglp.known_links() and url not in AI_HELP_LINKS:
            raise ValueError("학교(dgist.ac.kr) 사이트만 열 수 있습니다.")

    opened = False
    if not MULTI_USER_MODE:
        try:
            opened = webbrowser.open(url)
        except Exception:
            opened = False
    return {"ok": True, "url": url, "opened": opened}


def open_assignment_page(workspace: UserWorkspace, payload: dict[str, Any]) -> dict[str, Any]:
    """과제의 LMS 제출 페이지를 기본 브라우저로 연다.

    앱이 대신 제출하지는 않는다. 파일 업로드와 최종 제출은 사용자가 직접
    LMS 화면에서 하도록 두는 편이 안전하다 (되돌릴 수 없는 작업이므로).
    """
    course_id = str(payload.get("courseId", "")).strip()
    column_id = str(payload.get("columnId", "")).strip()
    if not course_id:
        raise ValueError("과제의 강의 정보를 찾을 수 없습니다. '마감 새로고침'을 먼저 해 주세요.")

    config = read_config(workspace)
    base = str(config.get("LMS_URL", "https://lms.dgist.ac.kr")).rstrip("/")
    if column_id:
        url = f"{base}/ultra/courses/{course_id}/outline/assessment/{column_id}"
    else:
        url = f"{base}/ultra/courses/{course_id}/outline"

    opened = False
    if not MULTI_USER_MODE:
        try:
            opened = webbrowser.open(url)
        except Exception:
            opened = False
    return {
        "ok": True,
        "url": url,
        "opened": opened,
        "message": "LMS 제출 페이지를 열었습니다." if opened else "아래 주소를 브라우저에서 열어 주세요.",
    }


def _credit_todo(entries: list[Any]) -> list[dict[str, Any]]:
    return [e for e in entries
            if isinstance(e, dict) and not str(e.get("credit", "")).strip() and not e.get("creditChecked")]


def _apply_credits(todo: list[dict[str, Any]], catalog: dict[str, dict[str, Any]]) -> None:
    for entry in todo:
        # 목록에 없는 과목이어도 '봤다'고 남겨야 다음부터 건너뛴다
        entry["creditChecked"] = True
        course = catalog.get(str(entry.get("title", "")).strip())
        if not course:
            continue
        entry["credit"] = str(course.get("credit", "")).strip()[:8]
        entry.setdefault("courseNo", str(course.get("courseNo", "")).strip()[:20])
        entry.setdefault("professor", str(course.get("professor", "")).strip()[:60])


def _fill_missing_credits(workspace: UserWorkspace, entries: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
    """학점이 비어 있는 칸을 개설강좌 목록에서 찾아 채운다. 채웠으면 화면에 줄 목록, 할 일이 없거나 목록을 못 받았으면 None.

    학점을 저장하기 전에 넣어 둔 시간표는 학점 칸이 아예 없다.
    다시 담으라고 하는 대신, 과목명으로 맞춰 조용히 메워 준다.

    한 번 본 칸은 creditChecked 로 표시해 두고 다시 보지 않는다.
    이 표시가 없으면 개설강좌 목록(2천 과목)을 매 요청마다 다시 읽는다.
    시간표는 12초마다 갱신되는 화면이라 그 비용이 그대로 렉이 된다.

    파일에는 잠금 안에서 다시 읽은 목록의 아직 빈 칸에만 넣는다. 예전엔 받은 목록을 통째로 다시 써서, 개설강좌 목록을 학교에서
    받는 몇 초 사이에 넣은 수업이 사라지고 지운 수업이 되살아났다(2026-12-23 3차 확인 1). 목록 받기(네트워크)는 잠금 밖에서 한다.
    화면에도 다시 읽은 목록을 준다 — 받기 전에 읽은 목록을 주면 그사이 넣은 수업이 다음 갱신까지 화면에서 빠져 보인다.
    """
    todo = _credit_todo(entries)
    if not todo:
        return None

    try:
        catalog: dict[str, dict[str, Any]] = {}
        for undergrad in (True, False):
            found = get_course_catalog(workspace, year_term="", undergraduate=undergrad)
            for course in found.get("courses", []) or []:
                title = str(course.get("title", "")).strip()
                if title and title not in catalog:
                    catalog[title] = course
    except Exception:
        return None

    _apply_credits(todo, catalog)
    path = workspace.timetable_path
    try:
        with user_data_lock(path):
            raw = load_user_data(path, {})
            current = raw.get("entries")
            current = [e for e in current if isinstance(e, dict)] if isinstance(current, list) else []
            fresh = _credit_todo(current)
            if fresh:  # 그사이 넣은 칸도 같은 목록으로 채운다. 지운 칸은 파일에 없으니 되살아나지 않는다
                _apply_credits(fresh, catalog)
                save_user_data(path, raw)
            return current
    except (OSError, ValueError):
        return entries  # 못 써도 화면은 처음 읽은 목록으로 나온다 — 다음 요청이 다시 채운다


def get_timetable(workspace: UserWorkspace, strict: bool = False) -> dict[str, Any]:
    """주간 시간표. 학기별로 따로 보관해 지난 학기 것도 남는다.
    strict=True 는 고쳐 쓰려고 읽을 때(user_data_lock 안): 못 열면 빈 시간표 대신 ValueError(load_user_data)."""
    data = load_user_data(workspace.timetable_path, {}) if strict else read_json(workspace.timetable_path, {})
    if not isinstance(data, dict):
        data = {}
    entries = data.get("entries")
    entries = entries if isinstance(entries, list) else []
    semester = str(data.get("semester", ""))

    # 채운 값을 파일에 남겨야 다음 요청부터 이 일을 안 한다. 고쳐 쓰려고 읽을 때(strict)는 채우지 않는다 —
    # 잠금을 쥔 채 개설강좌 목록(네트워크)을 기다리지 않게
    if not strict:
        filled = _fill_missing_credits(workspace, entries)
        if filled is not None:  # 그사이 다 지웠으면 빈 목록 그대로
            entries = filled

    # LMS 과목으로 저절로 채웠으면 화면에 한 번 알린다 (auto_fill_timetable)
    return {"entries": entries, "semester": semester, "lmsAuto": data.get("lmsAuto")}


def _write_timetable(workspace: UserWorkspace, entries: list[dict[str, Any]], semester: str) -> None:
    """수업 칸만 바꾸고 같은 파일의 다른 값(LMS 로 채운 학기 lmsAutoTerm·알림 lmsAuto)은 그대로 둔다.
    예전엔 칸을 고칠 때마다 entries·semester 만 써서 그런 값이 사라졌다. 깨진 파일은 save_user_data 가 남긴 뒤 쓴다."""
    with user_data_lock(workspace.timetable_path):
        raw = load_user_data(workspace.timetable_path, {})
        raw.update(entries=entries, semester=semester)
        save_user_data(workspace.timetable_path, raw)


def _timetable_entry(payload: dict[str, Any]) -> dict[str, Any]:
    """받은 칸을 검사해 저장할 모양으로 만든다(파일은 건드리지 않는다). 잘못됐으면 ValueError."""
    if not isinstance(payload, dict):
        raise ValueError("수업 정보가 올바르지 않습니다.")
    title = str(payload.get("title", "")).strip()
    if not title:
        raise ValueError("과목명을 입력해 주세요.")
    try:
        day = int(payload.get("day", 0))
    except (TypeError, ValueError):
        raise ValueError("요일이 올바르지 않습니다.")
    if not 0 <= day <= 5:
        raise ValueError("요일이 올바르지 않습니다.")

    start = str(payload.get("start", "")).strip()
    end = str(payload.get("end", "")).strip()
    if not re.fullmatch(r"\d{2}:\d{2}", start) or not re.fullmatch(r"\d{2}:\d{2}", end):
        raise ValueError("시간을 HH:MM 형식으로 입력해 주세요.")
    if start >= end:
        raise ValueError("끝나는 시간이 시작 시간보다 늦어야 합니다.")

    entry_id = str(payload.get("id", "")).strip()
    return {
        "id": entry_id or f"tt-{secrets.token_hex(5)}",
        "title": title[:60],
        "day": day,
        "start": start,
        "end": end,
        "room": str(payload.get("room", "")).strip()[:40],
        "color": str(payload.get("color", "")).strip()[:20] or "coral",
        "courseLabel": str(payload.get("courseLabel", "")).strip()[:120],
        # 개설강좌 목록에는 학점·과목번호·교수가 다 들어 있는데, 예전에는 여기서
        # 걸러 버려서 시간표에 담는 순간 사라졌다. (그래서 몇 학점인지 볼 수 없었다)
        "credit": str(payload.get("credit", "")).strip()[:8],
        "courseNo": str(payload.get("courseNo", "")).strip()[:20],
        "professor": str(payload.get("professor", "")).strip()[:60],
    }


def save_timetable_entry(workspace: UserWorkspace, payload: dict[str, Any]) -> dict[str, Any]:
    """시간표 칸 추가/수정. day는 0=월 … 5=토."""
    entry = _timetable_entry(payload)
    entry_id = str(payload.get("id", "")).strip()
    with user_data_lock(workspace.timetable_path):  # 읽기~쓰기 한 줄로(겹친 저장이 서로를 지우지 않게)
        data = get_timetable(workspace, strict=True)
        entries = data["entries"]
        if entry_id:
            entries = [entry if e.get("id") == entry_id else e for e in entries]
        else:
            entries.append(entry)

        _write_timetable(workspace, entries, str(payload.get("semester", data.get("semester", ""))))
    return {"ok": True, "entry": entry, "entries": entries}


def save_timetable_bulk(workspace: UserWorkspace, items: Any, replace: bool = False) -> dict[str, Any]:
    """여러 칸을 한 번에 넣는다(사진에서 읽은 시간표·개설강좌 담기). 모두 먼저 검사하고 파일은 한 번만 쓴다.

    예전엔 replace 면 시간표를 먼저 비우고 칸마다 저장했다. 읽은 칸이 모두 잘못되면 기존 시간표만 지워진 채
    ok·saved 0 으로 끝났다(2026-12-22 점검 27 재현: 2칸 저장 → 끝이 시작보다 이른 칸 1개로 replace → 200, 남은 0칸).
    """
    if not isinstance(items, list) or not items:
        raise ValueError("추가할 수업이 없습니다.")
    fresh: list[dict[str, Any]] = []
    for item in items:
        try:
            entry = _timetable_entry(item)
        except ValueError:
            continue
        entry["id"] = f"tt-{secrets.token_hex(5)}"  # 한 번에 넣는 칸은 늘 새 칸이다(받은 id 로 기존 칸이 겹치지 않게)
        fresh.append(entry)
    skipped = len(items) - len(fresh)
    if not fresh:
        raise ValueError("넣을 수 있는 수업이 없어요. 시간표는 그대로 두었습니다."
                         if replace else "넣을 수 있는 수업이 없어요.")
    with user_data_lock(workspace.timetable_path):
        data = get_timetable(workspace, strict=True)
        if replace:
            _write_timetable(workspace, fresh, "")  # 새로 넣는 시간표라 학기 표시는 예전처럼 비운다
        else:
            _write_timetable(workspace, data["entries"] + fresh, data["semester"])
    return {"ok": True, "saved": len(fresh), "skipped": skipped, **get_timetable(workspace)}


# ===== 후보 시간표 ('시간표 짜 보기') =====
# 지금 시간표(timetable.json)는 시계·알림·캘린더가 모두 보고 있어, 짜 보는 것은 다른 파일(timetable_plans.json)에 둔다.
# '내 시간표로 쓰기' 를 누를 때만 지금 시간표를 바꾸고, 그때 쓰던 것은 후보로 남긴다.
PLAN_LIMIT = 30
_TERM_VALUE_RE = re.compile(r"20\d\dCMN17\.(?:10|11|20|21)")


def _plans_path(workspace: UserWorkspace) -> Path:
    return workspace.root / "timetable_plans.json"


def planning_term_value(now: datetime | None = None) -> str:
    """시간표를 짤 학기: 11월부터는 다음 해 1학기, 5월부터는 2학기."""
    now = now or datetime.now()
    if now.month >= 11:
        return f"{now.year + 1}CMN17.10"
    return f"{now.year}CMN17.10" if now.month <= 4 else f"{now.year}CMN17.20"


def plan_catalog(workspace: UserWorkspace, term: str, undergraduate: bool) -> dict[str, Any]:
    """짤 학기의 개설과목. 체험 중엔 앱에 든 가장 새 목록으로 대신한다(학교에 묻지 않음)."""
    term = term if _TERM_VALUE_RE.fullmatch(term or "") else planning_term_value()
    found = get_course_catalog(workspace, term, undergraduate)
    if not found.get("courses") and demo_mode.active():
        level = "under" if undergraduate else "grad"
        seeds = read_seed("seed_course_catalog.json").get("terms") or {}
        keys = sorted(k for k in seeds if k.endswith(f"|{level}"))
        if keys:
            found, term = seeds[keys[-1]], keys[-1].partition("|")[0]
    return {"term": term, "courses": [c for c in found.get("courses") or [] if c.get("slots")]}


def _plan_course(raw: Any, index: int = 0) -> dict[str, Any]:
    """후보에 담는 과목 하나를 검사해 저장할 모양으로. 요일·시각 규칙은 시간표 칸과 같다(_timetable_entry)."""
    if not isinstance(raw, dict) or not isinstance(raw.get("slots"), list) or not raw["slots"]:
        raise ValueError("수업 정보가 올바르지 않습니다.")
    base = {k: raw.get(k) or "" for k in ("title", "credit", "courseNo", "professor")}
    cells = [_timetable_entry({**base, **slot, "id": "x"}) for slot in raw["slots"][:12] if isinstance(slot, dict)]
    if not cells:
        raise ValueError("수업 정보가 올바르지 않습니다.")
    color = str(raw.get("color") or "")
    return {
        **{k: cells[0][k] for k in ("title", "credit", "courseNo", "professor")},
        "section": str(raw.get("section") or "").strip()[:8],
        "classification": str(raw.get("classification") or "").strip()[:20],
        "color": color if color in TT_COLORS else TT_COLORS[index % len(TT_COLORS)],
        "slots": [{k: c[k] for k in ("day", "start", "end", "room")} for c in cells],
    }


def _plans_of(data: dict[str, Any]) -> list[dict[str, Any]]:
    plans = data.get("plans")
    return [p for p in plans if isinstance(p, dict) and p.get("id") and isinstance(p.get("courses"), list)] if isinstance(plans, list) else []


def _plan_history(workspace: UserWorkspace, term: str) -> tuple[set[str], int, int]:
    """포털 기록에서 (이미 들은 과목의 번호·이름, 그 학기의 학년, 들은 과목 수). 연결한 적이 없으면 (빈 집합, 0, 0).

    낙제(F·U·NR)는 다시 들어야 하니 뺀다. 짤 학기와 그 뒤의 수강 목록도 뺀다(이미 신청한 과목을 다시 짜 보는 중일 수 있다).
    """
    import portal_courses
    import student_portal
    import timetable_planner

    info = student_portal.read_info(workspace.root)
    target = portal_courses.term_order(f"{term[:4]}_{_TERM_CODE_NAMES.get(term[-2:], '')}")
    failed: set[tuple[str, str]] = set()
    for row in (info.get("grades") or {}).get("courses") or []:
        if str(row.get("grade") or "").strip().upper() in {"F", "U", "NR"}:
            failed.add((str(row.get("term")), str(row.get("code"))))
    taken: set[str] = set()
    count = 0
    for row in info.get("courses") or []:
        order = portal_courses.term_order(portal_courses.term_key(row.get("term", "")))
        if order == (0, 0) or order >= target or (str(row.get("term")), str(row.get("code"))) in failed:
            continue
        count += 1
        taken |= {timetable_planner.no_key(row.get("code")), timetable_planner.title_key(row.get("title"))}
    try:
        year = int((info.get("profile") or {}).get("year") or 0)
        if year and str(info.get("updatedAt") or "")[:4] < term[:4]:
            year += 1  # 지난해에 모은 학년
    except (TypeError, ValueError):
        year = 0
    return taken - {""}, year, count


def get_timetable_plans(workspace: UserWorkspace) -> dict[str, Any]:
    data = read_json(_plans_path(workspace), {})
    data = data if isinstance(data, dict) else {}
    prefs = data.get("prefs") if isinstance(data.get("prefs"), dict) else {}
    return {"ok": True, "plans": _plans_of(data), "prefs": prefs, "term": planning_term_value(), "currentTerm": current_term_key()}


def plan_courses_view(workspace: UserWorkspace, term: str, undergraduate: bool) -> dict[str, Any]:
    """짜기 화면에 줄 개설과목·전공 목록·내 이수 정보."""
    import timetable_planner

    found = plan_catalog(workspace, term, undergraduate)
    _taken, year, count = _plan_history(workspace, found["term"])
    return {"ok": True, **found, "majors": timetable_planner.major_options(found["courses"], undergraduate),
            "year": year, "takenCount": count}


def save_timetable_plan(workspace: UserWorkspace, payload: dict[str, Any]) -> dict[str, Any]:
    """후보 하나를 새로 만들거나 고친다."""
    if not isinstance(payload, dict) or not isinstance(payload.get("courses", []), list):
        raise ValueError("시간표 정보가 올바르지 않습니다.")
    courses = [_plan_course(c, i) for i, c in enumerate(payload.get("courses", [])[:40])]
    name = str(payload.get("name") or "").strip()[:30]
    term = str(payload.get("term") or "")
    plan_id = str(payload.get("id") or "").strip()
    path = _plans_path(workspace)
    with user_data_lock(path):
        data = load_user_data(path, {})
        plans = _plans_of(data)
        plan = next((p for p in plans if p["id"] == plan_id), None)
        if plan_id and plan is None:
            raise ValueError("이미 지운 시간표예요.")
        if plan is None:
            if len(plans) >= PLAN_LIMIT:
                raise ValueError(f"시간표는 {PLAN_LIMIT}개까지 만들 수 있어요. 안 쓰는 것을 지워 주세요.")
            used = {p.get("name") for p in plans}
            plan = {"id": f"plan-{secrets.token_hex(5)}",
                    "name": name or next(f"{n}안" for n in range(1, PLAN_LIMIT + 2) if f"{n}안" not in used),
                    "term": term if _TERM_VALUE_RE.fullmatch(term) else planning_term_value(),
                    "level": "grad" if payload.get("level") == "grad" else "under"}
            plans.append(plan)
        elif name:
            plan["name"] = name
        plan["courses"] = courses
        plan["updatedAt"] = datetime.now().isoformat(timespec="seconds")
        data["plans"] = plans
        save_user_data(path, data)
    return {"ok": True, "id": plan["id"], "plans": plans}


def delete_timetable_plan(workspace: UserWorkspace, plan_id: str) -> dict[str, Any]:
    path = _plans_path(workspace)
    with user_data_lock(path):
        data = load_user_data(path, {})
        data["plans"] = [p for p in _plans_of(data) if p["id"] != plan_id]
        save_user_data(path, data)
    return {"ok": True, "plans": data["plans"]}


def order_timetable_plans(workspace: UserWorkspace, ids: Any) -> dict[str, Any]:
    """끌어 놓은 차례대로. 목록에 없는 것은 뒤에 그대로 둔다."""
    rank = {str(v): i for i, v in enumerate(ids)} if isinstance(ids, list) else {}
    path = _plans_path(workspace)
    with user_data_lock(path):
        data = load_user_data(path, {})
        data["plans"] = sorted(_plans_of(data), key=lambda p: rank.get(p["id"], len(rank)))
        save_user_data(path, data)
    return {"ok": True, "plans": data["plans"]}


def _entries_to_plan_courses(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """시간표 칸들을 과목으로 묶는다(app.js ttCourseKey 와 같은 규칙: 학수번호, 없으면 이름)."""
    grouped: dict[str, dict[str, Any]] = {}
    for entry in entries:
        key = str(entry.get("courseNo") or "").strip() or str(entry.get("title") or "").strip()
        row = grouped.setdefault(key, {**entry, "slots": []})
        row["slots"].append({k: entry.get(k) for k in ("day", "start", "end", "room")})
    out = []
    for index, row in enumerate(grouped.values()):
        try:
            out.append(_plan_course(row, index))
        except ValueError:
            continue
    return out


def apply_timetable_plan(workspace: UserWorkspace, plan_id: str) -> dict[str, Any]:
    """후보를 내 시간표로. 쓰던 시간표는 '지난 시간표' 후보로 남긴다. 과목이 아닌 칸(근로장학·동아리: 학수번호도 학점도 없음)은
    새 수업과 겹치지 않으면 그대로 둔다 — 포털대로 맞추기(apply_portal_timetable)와 같은 생각."""
    path = _plans_path(workspace)
    with user_data_lock(path), user_data_lock(workspace.timetable_path):
        data = load_user_data(path, {})
        plans = _plans_of(data)
        plan = next((p for p in plans if p["id"] == plan_id), None)
        if plan is None:
            raise ValueError("이미 지운 시간표예요.")
        fresh = [_timetable_entry({**{k: c.get(k) for k in ("title", "credit", "courseNo", "professor", "color")}, **slot, "id": ""})
                 for c in plan["courses"] for slot in c["slots"]]
        if not fresh:
            raise ValueError("담은 수업이 없어요.")
        old = [e for e in get_timetable(workspace, strict=True)["entries"] if isinstance(e, dict)]
        kept = [e for e in old if not str(e.get("courseNo") or "").strip() and not str(e.get("credit") or "").strip()
                and not any(_tt_overlaps(e, f) for f in fresh)]
        before = _entries_to_plan_courses(old)
        if before:
            stamp = datetime.now()
            plans.append({"id": f"plan-{secrets.token_hex(5)}", "name": f"지난 시간표 {stamp.month}/{stamp.day}", "term": "", "level": "under",
                          "courses": before, "updatedAt": stamp.isoformat(timespec="seconds")})
            data["plans"] = plans
            save_user_data(path, data)  # 먼저 남긴다. 여기서 막히면 지금 시간표는 그대로다
        _write_timetable(workspace, fresh + kept, "")
    return {"ok": True, "plans": plans, "entries": fresh + kept, "saved": bool(before), "kept": len(kept)}


def recommend_timetables(workspace: UserWorkspace, payload: dict[str, Any]) -> dict[str, Any]:
    """조건에 맞는 시간표를 짠다. 조건은 다음에 그대로 뜨게 남긴다(못 남겨도 추천은 준다)."""
    import timetable_planner

    if not isinstance(payload, dict):
        raise ValueError("조건이 올바르지 않습니다.")
    cond = timetable_planner.read_conditions(payload)
    undergraduate = payload.get("level") != "grad"
    found = plan_catalog(workspace, str(payload.get("term") or ""), undergraduate)
    if not found["courses"]:
        raise ValueError("이 학기 개설과목이 아직 없어요. 다른 학기를 골라 주세요.")
    taken, year, _count = _plan_history(workspace, found["term"])
    result = timetable_planner.recommend(found["courses"], cond, taken=taken, year=year, undergraduate=undergraduate)
    path = _plans_path(workspace)
    try:
        with user_data_lock(path):
            data = load_user_data(path, {})
            data["prefs"] = {**cond, "level": "under" if undergraduate else "grad"}
            save_user_data(path, data)
    except ValueError:
        pass
    return {"ok": True, "term": found["term"], **result}


def delete_timetable_entry(workspace: UserWorkspace, entry_id: str) -> dict[str, Any]:
    with user_data_lock(workspace.timetable_path):
        data = get_timetable(workspace, strict=True)
        remaining = [e for e in data["entries"] if e.get("id") != entry_id]
        _write_timetable(workspace, remaining, data["semester"])
    return {"ok": True, "entries": remaining}


# ===== LMS 수강 과목으로 시간표 채우기 (2026-11-10, 1.12.58) =====
# LMS 과목 이름에는 과목명·분반·학기('일반물리Ⅱ (General PhysicsⅡ )_03[ 2026_2학기 ]', course_meta)가 있고, 개설과목 목록
# (get_course_catalog)에는 같은 과목·분반의 요일·시간·강의실이 있다. 둘을 과목명+분반으로 맞추면 시간표를 손으로 넣지 않아도 된다.
# 실측(개발자 2026-2학기): LMS 이번 학기 9과목이 모두 맞았다. '사회과학 특강 Ⅰ' 은 개설과목 쪽 이름에 부제가 붙어
# ('사회과학 특강Ⅰ - 인지심리학') ' - ' 앞만 견준다.
# LMS 과목끼리 부딪치는 일(같은 과목 분반 둘·시간 겹침)은 수강신청 변경 때문이다 — 바꾸기 전 과목도 LMS 에 그대로 남는다.
# 사용자 결정(2026-11-10): 자료가 더 많이 들어온 쪽을 지금 듣는 과목으로 본다. 실측: Academic English 03(10개)·09(8개),
# 03 과 화요일이 겹치는 사회과학 특강Ⅰ(2개) → 03 만 남고, 사용자가 손으로 만든 시간표와 같았다. 자료 수가 같으면 정하지 않고 고르게 둔다.
TT_COLORS = ("coral", "blue", "green", "amber", "violet", "teal", "rose", "olive", "indigo", "plum", "sky", "brown")  # app.js 와 같은 순서
_LMS_EN_RE = re.compile(r"^.*?\((.*)\)\s*_[0-9A-Za-z]+\s*\[")


def _tt_norm(text: str) -> str:
    """'일반화학Ⅱ  ' · '사회과학 특강 Ⅰ' 처럼 띄어쓰기·로마 숫자 꼴이 다른 이름을 같게."""
    return re.sub(r"[\s()\[\]_\-:.,·]+", "", unicodedata.normalize("NFKC", str(text or ""))).lower()


def _tt_names(title: str) -> set[str]:
    text = str(title or "")
    return {name for name in (_tt_norm(text), _tt_norm(text.split(" - ", 1)[0])) if name}


def _tt_minutes(hhmm: str) -> int:
    try:
        hour, minute = str(hhmm).split(":", 1)
        return int(hour) * 60 + int(minute)
    except ValueError:
        return 0


def _tt_overlaps(slot: dict[str, Any], entry: dict[str, Any]) -> bool:
    try:
        if int(entry.get("day", -1)) != int(slot.get("day", -2)):
            return False
    except (TypeError, ValueError):
        return False
    # 끝 시각과 시작 시각이 같은 건 겹친 게 아니다 (app.js ttOverlaps 와 같음)
    return _tt_minutes(slot["start"]) < _tt_minutes(entry.get("end", "")) and _tt_minutes(entry.get("start", "")) < _tt_minutes(slot["end"])


def _tt_entry_names(entry: dict[str, Any]) -> set[str]:
    names = _tt_names(entry.get("title", ""))
    if str(entry.get("courseNo", "")).strip():
        names.add("#" + str(entry["courseNo"]).strip().lower())
    return names


def _tt_row_names(row: dict[str, Any]) -> set[str]:
    names = _tt_names(row.get("title", "")) | _tt_names(row.get("lmsTitle", ""))
    if row.get("courseNo"):
        names.add("#" + str(row["courseNo"]).lower())
    return names


def _tt_same_slot(entry: dict[str, Any], slot: dict[str, Any]) -> bool:
    try:
        return int(entry.get("day", -1)) == int(slot["day"]) and entry.get("start") == slot["start"]
    except (TypeError, ValueError):
        return False


def _catalog_match(courses: list[dict[str, Any]], title: str, title_en: str, section: str) -> dict[str, Any] | None:
    want, want_en = _tt_names(title), _tt_names(title_en)
    for course in courses:
        if str(course.get("section", "")).lstrip("0") != str(section).lstrip("0") or not course.get("slots"):
            continue
        if want & _tt_names(course.get("title", "")) or (want_en and want_en & _tt_names(course.get("titleEn", ""))):
            return course
    return None


def lms_timetable_plan(workspace: UserWorkspace) -> dict[str, Any]:
    """이번 학기 LMS 과목마다 개설과목에서 찾은 수업 시간과, 지금 시간표와 견준 상태.

    state: added(이미 다 들어 있음) · otherSection(같은 과목 다른 분반이 들어 있음)
           · dropped(부딪치는 LMS 과목에 자료가 더 많아 바꾸기 전 과목으로 봄, keptBy)
           · duplicate(LMS 에 같은 과목 분반이 둘인데 자료 수가 같음) · overlap(다른 수업과 시간이 겹침) · new(넣을 수 있음)
    """
    term = current_term_key()
    enrolled = enrolled_courses(workspace).get(term, [])  # 포털 수강 목록. 있으면 짐작하지 않고 이것을 따른다
    lms = [c for c in get_course_state(workspace)["current"] if course_meta(c.get("name", ""))["term"] == term]
    materials = _lms_material_counts(workspace)
    catalogs: list[list[dict[str, Any]]] = []
    # 못 열면 빈 시간표로 보지 않고 멈춘다(ValueError) — 빈 값으로 보면 자동 채우기가 '시간표가 비었다' 고 판단한다(3차 확인 2)
    entries = get_timetable(workspace, strict=True)["entries"]
    rows, unmatched = [], []
    lms_ids: dict[int, dict[str, Any]] = {}
    for item in lms:
        name = str(item.get("name", ""))
        meta = course_meta(name)
        official = _enrolled_match(name, enrolled)
        if official and official["slots"]:
            lms_ids[id(official)] = {"id": str(item.get("id", "")), "lmsTitle": meta["title"],
                                     "materials": materials.get(_tt_norm(name), 0)}
            continue
        en = _LMS_EN_RE.match(name)
        found = None
        # 학부 먼저, 못 찾으면 대학원 목록 (씨앗·캐시가 없으면 학교 사이트에서 한 번 받아 온다)
        for index, undergraduate in enumerate((True, False)):
            if len(catalogs) <= index:
                try:
                    catalogs.append(get_course_catalog(workspace, "", undergraduate).get("courses") or [])
                except Exception:
                    catalogs.append([])
            found = _catalog_match(catalogs[index], meta["title"], en.group(1).strip() if en else "", meta["section"])
            if found:
                break
        if not found:
            # 실험·논문연구처럼 개설과목에 시간이 없는 과목
            unmatched.append({"id": str(item.get("id", "")), "title": meta["title"], "section": meta["section"]})
            continue
        rows.append({
            "id": str(item.get("id", "")),
            "lmsTitle": meta["title"],
            "title": str(found.get("title", "")).strip(),
            "section": meta["section"],
            "courseNo": str(found.get("courseNo", "")).strip(),
            "professor": str(found.get("professor", "")).strip(),
            "credit": str(found.get("credit", "")).strip(),
            "slots": found.get("slots") or [],
            "materials": materials.get(_tt_norm(name), 0),
        })

        if enrolled and not official:
            rows[-1]["notEnrolled"] = True
        elif official:
            rows[-1].update(professor=official["professor"], credit=official["credit"])
            lms_ids[id(official)] = {}
    # 포털 과목: 시간·강의실·교수는 포털 값. LMS 에 아직 없는 과목도 넣는다
    for official in reversed(enrolled):
        link = lms_ids.get(id(official))
        if link == {}:
            continue  # 포털에 시간이 안 적혀 개설과목 시간으로 이미 넣었다
        if not official["slots"]:
            if link is None and not any(u["title"] == official["title"] for u in unmatched):
                unmatched.append({"id": "", "title": official["title"], "section": official["section"]})
            continue
        rows.insert(0, {"id": f"portal:{official['courseNo']}-{official['section']}", "lmsTitle": official["title"],
                        "materials": 0, **official, **(link or {})})

    def course_key(row: dict[str, Any]) -> str:
        return row["courseNo"] or _tt_norm(row["title"])

    def collide(a: dict[str, Any], b: dict[str, Any]) -> bool:
        return course_key(a) == course_key(b) or any(_tt_overlaps(s, t) for s in a["slots"] for t in b["slots"])

    # 자료가 많은 과목부터 자리를 잡는다. 이미 자리 잡은 과목과 부딪치면: 자료가 적으면 바꾸기 전 과목(dropped),
    # 같으면 어느 쪽인지 모르니 둘 다 사용자에게 맡긴다(tie).
    kept: list[dict[str, Any]] = []
    for row in [] if enrolled else sorted(rows, key=lambda r: -r["materials"]):
        rivals = [k for k in kept if collide(row, k)]
        more = [k for k in rivals if k["materials"] > row["materials"]]
        if not rivals:
            kept.append(row)
        elif more:
            # 같은 과목 다른 분반이 있으면 그 이름을 댄다 ('Academic English 09' 는 03 때문에 빠짐)
            row["keptBy"] = next((k for k in more if course_key(k) == course_key(row)), more[0])["title"]
        else:
            for rival in rivals:
                row.setdefault("tie", []).append(rival)
                rival.setdefault("tie", []).append(row)
    for row in rows:
        mine = [e for e in entries if _tt_entry_names(e) & _tt_row_names(row)]
        ties = row.pop("tie", [])
        if row.get("notEnrolled"):
            row["state"] = "dropped"
        elif mine and all(any(_tt_same_slot(e, s) for e in mine) for s in row["slots"]):
            row["state"] = "added"
        elif row.get("keptBy"):
            row["state"] = "dropped"  # 다른 분반이 시간표에 있어도 '변경 전' 이 더 정확한 말
        elif mine:
            row["state"] = "otherSection"
        elif any(course_key(t) == course_key(row) for t in ties):
            row["state"] = "duplicate"
        else:
            clash = sorted({str(e.get("title", "")) for s in row["slots"] for e in entries if _tt_overlaps(s, e)}
                           | {t["title"] for t in ties})
            row["state"] = "overlap" if clash else "new"
            if clash:
                row["clash"] = clash
    return {"ok": True, "term": term, "courses": rows, "unmatched": unmatched, "portal": bool(enrolled)}


def _tt_same_text(a: Any, b: Any) -> bool:
    return _tt_norm(str(a)) == _tt_norm(str(b))


def portal_timetable_diff(workspace: UserWorkspace, raw: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """지금 시간표가 포털 수강 목록과 다른 곳. 같거나, '그대로 두기' 를 누른 뒤 달라진 것이 없으면 None.

    저절로 고치지 않는다: 손으로 고친 시간표일 수 있다(휴강 뒤 바뀐 강의실 등). 화면이 다른 점을 보이고 사용자가 누르면
    apply_portal_timetable 이 맞춘다. 포털에 없는 칸(근로장학·동아리)은 건드리지 않는다 — LMS 에 남은 '안 듣는 과목' 만 뺀다.
    빈 칸(교수·학수번호)을 채우는 것만으로는 알리지 않는다. 맞출 때 함께 채운다.
    raw: 고쳐 쓰려고 잠금 안에서 읽은 시간표(apply_portal_timetable). 없으면 화면용으로 읽는다(못 읽으면 빈 값).
    """
    import portal_courses

    if demo_mode.active() or MULTI_USER_MODE:
        return None
    term = current_term_key()
    enrolled = enrolled_courses(workspace).get(term, [])  # 데이터 폴더의 포털 정보(네트워크 아님)
    raw = _timetable_raw(workspace) if raw is None else raw
    entries = [e for e in raw.get("entries") or [] if isinstance(e, dict)]
    if not enrolled or not entries:
        return None  # 빈 시간표는 auto_fill_timetable 이 채운다
    items: list[dict[str, Any]] = []
    result: list[dict[str, Any]] = []
    claimed: set[int] = set()
    added: list[tuple[dict[str, Any], dict[str, Any]]] = []
    replaced: dict[int, dict[str, Any]] = {}

    def when(slots: list[dict[str, Any]]) -> str:
        return ", ".join(f"{portal_courses.DAYS[int(s['day'])]} {s['start']}~{s['end']}"
                         for s in sorted(slots, key=lambda s: (int(s["day"]), s["start"])))

    def exact(entry: dict[str, Any], slot: dict[str, Any]) -> bool:
        return _tt_same_slot(entry, slot) and entry.get("end") == slot["end"]

    for row in enrolled:
        slots = row["slots"]
        names = _tt_row_names(row)
        mine = [e for e in entries if id(e) not in claimed and _tt_entry_names(e) & names]
        if not mine and slots:
            # 이름을 줄여 적은 칸('일물2')도 모든 시간이 똑같으면 그 과목이다
            same = [e for e in entries if id(e) not in claimed and any(exact(e, s) for s in slots)]
            mine = same if len(same) == len(slots) else []
        claimed.update(id(e) for e in mine)
        info = {"courseNo": row["courseNo"], "professor": row["professor"][:60], "credit": row["credit"]}
        if not mine:
            if slots and not any(_tt_overlaps(s, e) for s in slots for e in entries):
                items.append({"kind": "add", "title": row["title"], "to": when(slots)})
                added += [(row, s) for s in slots]
            continue
        changes = []
        old = str(mine[0].get("professor", "")).strip()
        if old and info["professor"] and not _tt_same_text(old, info["professor"]):
            changes.append({"field": "교수", "from": old, "to": info["professor"]})
        moved = bool(slots) and not (len(mine) == len(slots) and all(any(exact(e, s) for e in mine) for s in slots))
        if moved:
            changes.append({"field": "시간", "from": when(mine), "to": when(slots)})
            first = mine[0]
            keep = {k: first.get(k) for k in ("title", "color", "courseLabel") if first.get(k) is not None}
            replaced[id(first)] = {"drop": [id(e) for e in mine], "rows": [
                {**keep, "id": mine[i]["id"] if i < len(mine) and mine[i].get("id") else f"tt-{secrets.token_hex(5)}",
                 "day": s["day"], "start": s["start"], "end": s["end"], "room": s["room"][:40],
                 **{k: v for k, v in info.items() if v}} for i, s in enumerate(slots)]}
        else:
            rooms = []
            for entry in mine:
                slot = next((s for s in slots if exact(entry, s)), None)
                room = slot["room"][:40] if slot else ""
                before = str(entry.get("room", "")).strip()
                if room and before and not _tt_same_text(before, room) and (before, room) not in rooms:
                    rooms.append((before, room))
                replaced[id(entry)] = {"drop": [id(entry)], "rows": [
                    {**entry, **({"room": room} if room else {}), **{k: v for k, v in info.items() if v}}]}
            changes += [{"field": "강의실", "from": a, "to": b} for a, b in rooms]
        if changes:
            items.append({"kind": "change", "title": row["title"], "changes": changes})

    # LMS 에 남아 있지만 포털 수강 목록에 없는 과목이 시간표에 있으면 뺀다
    gone: set[str] = set()
    for item in get_course_state(workspace)["current"]:
        name = str(item.get("name", "")) if isinstance(item, dict) else ""
        if course_meta(name)["term"] == term and not _enrolled_match(name, enrolled):
            en = _LMS_EN_RE.match(name)
            gone |= _tt_names(course_meta(name)["title"]) | (_tt_names(en.group(1)) if en else set())
    removed = {id(e): str(e.get("title", "")) for e in entries if id(e) not in claimed and _tt_names(e.get("title", "")) & gone}
    items += [{"kind": "remove", "title": title} for title in dict.fromkeys(removed.values())]
    if not items:
        return None

    dropped = set(removed) | {i for fix in replaced.values() for i in fix["drop"]}
    for entry in entries:
        if id(entry) in replaced:
            result += replaced[id(entry)]["rows"]
        elif id(entry) not in dropped:
            result.append(entry)
    for row, slot in added:
        result.append({
            "id": f"tt-{secrets.token_hex(5)}", "title": row["title"][:60], "day": slot["day"], "start": slot["start"],
            "end": slot["end"], "room": slot["room"][:40], "color": _tt_color(result, _tt_row_names(row)), "courseLabel": "",
            "credit": row["credit"], "courseNo": row["courseNo"], "professor": row["professor"][:60],
        })
    sign = hashlib.sha1(json.dumps([term, items], ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:16]
    return {"sig": sign, "items": items, "skipped": raw.get("portalSkip") == sign, "entries": result}


def portal_diff_view(workspace: UserWorkspace) -> dict[str, Any] | None:
    """화면에 줄 것만. 비교가 실패해도 시간표는 나와야 한다."""
    try:
        diff = portal_timetable_diff(workspace)
    except Exception as exc:
        print(f"[시간표] 포털 수강 목록과 견주지 못했습니다: {exc}")
        return None
    return None if not diff or diff["skipped"] else {"sig": diff["sig"], "items": diff["items"]}


def apply_portal_timetable(workspace: UserWorkspace, sign: str, skip: bool = False) -> dict[str, Any]:
    """'포털대로 맞추기'(또는 '그대로 두기'). 화면에서 본 차이(sig)와 지금이 다르면 고치지 않는다.
    비교부터 쓰기까지 잠금 하나 — 예전엔 비교와 쓰기가 따로 읽어, 그사이 바뀐 시간표나 잠깐 못 읽은 빈 값을 썼다(3차 확인 2)."""
    path = workspace.timetable_path
    with user_data_lock(path):
        raw = load_user_data(path, {})  # 못 열면 ValueError — 빈 시간표에서 출발하지 않는다
        diff = portal_timetable_diff(workspace, raw)
        if not diff or diff["sig"] != sign:
            raise ValueError("그사이 시간표가 바뀌었어요. 다시 확인해 주세요.")
        if skip:
            raw["portalSkip"] = sign
        else:
            raw["entries"] = diff["entries"]  # 학기 표시·lmsAuto 등 다른 값은 그대로
        save_user_data(path, raw)  # 깨진 파일은 남긴 뒤 쓴다(2차 확인 4)
    return {"ok": True, **get_timetable(workspace), "portalDiff": portal_diff_view(workspace)}


def _lms_material_counts(workspace: UserWorkspace) -> dict[str, int]:
    """LMS 과목 이름(_tt_norm) → 받은 자료 수. file_metadata.json 의 course 는 LMS 과목 이름 그대로다."""
    counts: dict[str, int] = {}
    metadata = read_json(workspace.file_metadata_log, {})
    for meta in (metadata.values() if isinstance(metadata, dict) else []):
        key = _tt_norm(meta.get("course", "") if isinstance(meta, dict) else meta)
        counts[key] = counts.get(key, 0) + 1
    return counts


def _tt_color(entries: list[dict[str, Any]], names: set[str]) -> str:
    """같은 과목이 있으면 그 색, 아니면 아직 안 쓴 색 (app.js pickTtColor 와 같은 규칙)."""
    used: dict[str, int] = {}
    for entry in entries:
        if _tt_entry_names(entry) & names and entry.get("color") in TT_COLORS:
            return entry["color"]
        used[str(entry.get("color", ""))] = used.get(str(entry.get("color", "")), 0) + 1
    free = [color for color in TT_COLORS if color not in used]
    return free[0] if free else min(TT_COLORS, key=lambda color: used.get(color, 0))


def add_lms_courses(workspace: UserWorkspace, rows: list[dict[str, Any]]) -> list[str]:
    """고른 LMS 과목의 수업 칸을 모두 넣는다. 같은 과목이 같은 요일·시각에 이미 있으면 그 칸은 건너뛴다. 넣은 과목 이름."""
    added = []
    for row in rows:
        count = 0
        # 과목마다 '이미 있나' 확인부터 넣기까지 잠금 하나(네트워크 없음). 못 열면 ValueError — 빈 시간표로 보지 않는다
        with user_data_lock(workspace.timetable_path):
            entries = get_timetable(workspace, strict=True)["entries"]
            names = _tt_row_names(row)
            color = _tt_color(entries, names)
            for slot in row.get("slots") or []:
                if any(_tt_entry_names(e) & names and _tt_same_slot(e, slot) for e in entries):
                    continue
                save_timetable_entry(workspace, {
                    "title": row["title"], "day": slot["day"], "start": slot["start"], "end": slot["end"],
                    "room": slot.get("room", ""), "color": color, "credit": row.get("credit", ""),
                    "courseNo": row.get("courseNo", ""), "professor": row.get("professor", ""),
                })
                count += 1
        if count:
            added.append(row["title"])
    return added


def apply_lms_timetable(workspace: UserWorkspace, course_ids: list[str]) -> dict[str, Any]:
    """'시간표 편집' 의 내 LMS 과목에서 고른 것을 넣는다. 겹치는 수업이 있어도 사용자가 고른 것이라 그대로 넣는다."""
    wanted = {str(i) for i in course_ids or []}
    rows = [row for row in lms_timetable_plan(workspace)["courses"] if row["id"] in wanted and row["state"] != "added"]
    if not rows:
        raise ValueError("넣을 과목이 없어요.")
    added = add_lms_courses(workspace, rows)
    return {"ok": True, "added": added, **get_timetable(workspace)}


def _timetable_raw(workspace: UserWorkspace) -> dict[str, Any]:
    """화면에 보여 주려고 읽을 때만(못 읽으면 빈 값). 고쳐 쓰는 곳은 user_data_lock + load_user_data 를 쓴다(3차 확인 2:
    잠깐 못 읽은 빈 값으로 덮어 시간표가 사본 없이 비었다 — 자동 채우기에서 0.03초 잡기 30번 중 24·28번)."""
    raw = read_json(workspace.timetable_path, {})
    return raw if isinstance(raw, dict) else {}


def auto_fill_timetable(workspace: UserWorkspace) -> dict[str, Any] | None:
    """학기마다 한 번: 이번 학기 과목이 시간표에 하나도 없으면 LMS 과목으로 채운다. 동기화가 끝난 뒤 부른다(run_process).

    이미 이번 학기 과목을 하나라도 넣어 둔 사람의 시간표는 건드리지 않는다(손으로 고친 것을 덮지 않게).
    LMS 과목끼리 부딪치면 자료가 많은 쪽만 넣는다(dropped 는 뺌). 자료 수가 같아 못 정한 것은 '시간표 편집' 에서 고르게 남긴다.
    넣었으면 화면에 한 번 알린다(lmsAuto).
    """
    if demo_mode.active() or MULTI_USER_MODE:
        return None
    term = current_term_key()
    path = workspace.timetable_path
    # 못 열면 ValueError 로 멈춘다 — run_process 가 로그에 남기고, 표시를 안 남겼으니 다음 동기화가 다시 본다
    if load_user_data(path, {}).get("lmsAutoTerm") == term:
        return None
    plan = lms_timetable_plan(workspace)  # 개설강좌 목록(네트워크)을 받을 수 있어 잠금 밖
    if not plan["courses"]:
        return None  # 이번 학기 LMS 과목을 아직 모른다(학기 초·첫 동기화 전) — 다음 동기화 때 다시 본다
    notice = None
    if not any(row["state"] in ("added", "otherSection") for row in plan["courses"]):
        added = add_lms_courses(workspace, [row for row in plan["courses"] if row["state"] == "new"])
        if added:
            notice = {
                "term": term,
                "at": now_iso(),
                "added": added,
                # 분반이 둘인 과목은 한 번만 센다
                "skipped": list(dict.fromkeys(row["title"] for row in plan["courses"] if row["state"] in ("duplicate", "overlap"))),
                # 포털 수강 목록을 따랐으면 짐작으로 뺀 것이 아니라서 알리지 않는다
                "dropped": [] if plan["portal"] else list(dict.fromkeys(
                    row["title"] for row in plan["courses"] if row["state"] == "dropped")),
            }
    with user_data_lock(path):
        raw = load_user_data(path, {})
        raw["lmsAutoTerm"] = term
        if notice:
            raw["lmsAuto"] = notice
        save_user_data(path, raw)  # 깨진 파일은 남긴 뒤 쓴다(2차 확인 4)
    return notice


def dismiss_lms_auto_notice(workspace: UserWorkspace) -> dict[str, Any]:
    path = workspace.timetable_path
    try:
        with user_data_lock(path):
            raw = load_user_data(path, {})
            if raw.pop("lmsAuto", None) is not None:
                save_user_data(path, raw)  # 깨진 파일은 남긴 뒤 쓴다(2차 확인 4)
    except ValueError as exc:  # 못 열었으면 쓰지 않는다 — 알림은 다음에 다시 나온다
        return {"ok": False, "message": str(exc)}
    return {"ok": True}


# ===== 미리 탑재한 씨앗 데이터 =====
# 학사일정과 개설강좌는 학기 내내 그대로다. 그런데 예전에는 앱을 처음 켠
# 사람마다 학교 홈페이지를 새로 긁어서, 첫 화면이 뜨는 데 몇 초씩 걸렸다.
# 배포본에 미리 넣어 두고(scripts/build_seed.py 로 만든다) 첫 화면은
# 네트워크 없이 즉시 띄운 뒤, 예약 새로고침이 알아서 최신으로 바꾼다.
SEED_DIR = PROJECT_ROOT / "data"
_seed_cache: dict[str, Any] = {}

# 캐시 수명. 성격에 맞춰 다르게 둔다.
ACADEMIC_TTL = 7 * 86400       # 학사일정: 학기 시작에 한 번 정해지면 그대로
CATALOG_TTL = 14 * 86400       # 개설강좌: 수강신청 끝나면 사실상 고정


def get_whats_new(workspace: UserWorkspace) -> dict[str, Any]:
    """업데이트 내용 (data/changelog.json) + 사용자가 어디까지 봤는지.

    '봤음' 표시는 데이터 폴더에 적는다. 앱 창(pywebview)은 기본으로 사적 모드라
    브라우저 저장소가 창을 닫을 때마다 지워져서, 거기 적으면 켤 때마다 '새 업데이트' 가 뜬다.
    """
    import updater

    entries = read_seed("changelog.json").get("entries") or []
    seen = read_json(workspace.root / "whats_new.json", {})
    version = updater.local_version()
    # 앱 안 '지금 업데이트' 로 방금 바뀌었으면 화면이 '업데이트를 마쳤어요' 카드를 띄운다
    marker = read_json(updater.update_marker_path(), {})
    just = marker if isinstance(marker, dict) and str(marker.get("to", "")) == version else None
    # 설치를 넘겼는데 옛 버전 그대로 켜졌다: 설치가 중간에 그만둔 것 (설치 프로그램이 옛 앱을 다시 켜 준다,
    # daling.iss DeinitializeSetup). 말없이 '업데이트' 단추만 남아 있었으니 한 번 알린다
    failed = None
    if (isinstance(marker, dict) and not just and str(marker.get("from", "")) == version
            and not updater.updating()):
        failed = marker
        try:
            updater.update_marker_path().unlink(missing_ok=True)
        except OSError:
            pass
    return {
        "version": version,
        "seen": str((seen or {}).get("seen", "")) if isinstance(seen, dict) else "",
        "entries": entries,
        "justUpdated": just,
        "updateFailed": failed,
    }


def get_course_announcements(workspace: UserWorkspace) -> dict[str, Any]:
    """과목별 LMS 공지 (동기화 때 lms_crawler 가 course_announcements.json 에 적는다)."""
    data = read_json(workspace.root / "course_announcements.json", {})
    courses = data.get("courses") if isinstance(data, dict) else None
    out = []
    for course, items in (courses or {}).items():
        if not isinstance(items, list):
            continue
        out.append({
            "course": course,
            "label": extract_course_label(course),
            "items": [i for i in items if isinstance(i, dict)],
        })
    out.sort(key=lambda c: max((i.get("created") or "" for i in c["items"]), default=""), reverse=True)
    return {"updatedAt": (data or {}).get("updatedAt") if isinstance(data, dict) else None, "courses": out}


UI_THEMES = ("auto", "graphite", "graphite-dark", "claude", "light", "navy", "dark")  # 그래파이트 두 개는 2026-10-14 추가


def _window_chrome_call(action, payload=None):
    """창 제목 줄을 앱이 그리는지(custom)와 최대화 여부. 개발 서버(브라우저)에서는 custom=False.

    맥은 mac_window(신호등은 운영체제 것, 화면이 끌 곳을 regions 로 알려 준다), Windows 는 window_chrome.
    """
    if sys.platform == "darwin":
        try:
            import mac_window
        except Exception:
            return {"custom": False, "maximized": False}
        return mac_window.command(action, payload) if action else mac_window.state()
    try:
        import window_chrome
    except Exception:
        return {"custom": False, "maximized": False}
    if action in ("minimize", "maximize", "close"):
        return window_chrome.command(action)
    if action == "zoom":
        # 화면이 Ctrl+휠·핀치를 받아 보낸다 (window_chrome.zoom 설명)
        try:
            step = max(-1, min(1, int((payload or {}).get("step") or 0)))
        except (TypeError, ValueError):
            step = 0
        return {**window_chrome.state(), **window_chrome.zoom(step)}
    return window_chrome.state()


def get_ui_prefs(workspace: UserWorkspace) -> dict[str, Any]:
    """화면 취향(테마). 앱 창의 브라우저 저장소는 끌 때마다 지워져, 거기 두면 켤 때마다 기본 테마로 돌아갔다."""
    data = read_json(workspace.root / "ui_prefs.json", {})
    data = data if isinstance(data, dict) else {}
    theme = data.get("theme")
    lang = data.get("lang")
    layout = data.get("mailLayout") if isinstance(data.get("mailLayout"), dict) else {}
    return {
        "theme": theme if theme in UI_THEMES else None,
        "lang": lang if lang in UI_LANGS else None,
        "mailLayout": layout,
        "dashLayout": _clean_dash_layout(data.get("dashLayout")),
        "dashFold": _clean_dash_fold(data.get("dashFold")),
    }


# 대시보드 '화면 편집' 결과(블록 순서·숨김·폭)와 블록 접힘. 예전에는 창 저장소에만 두어
# 앱을 다시 켜면 기본 배치로 돌아갔다(2026-10-27 실측: 재시작 뒤 localStorage 가 비어 있음)
DASH_BLOCK_KEY = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


def _clean_dash_layout(rows: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows[:40] if isinstance(rows, list) else []:
        key = str(row.get("key") or "") if isinstance(row, dict) else ""
        if not DASH_BLOCK_KEY.match(key) or key in seen:
            continue
        seen.add(key)
        out.append({"key": key, "off": bool(row.get("off")), "size": "half" if row.get("size") == "half" else "full"})
    return out


def _clean_dash_fold(fold: Any) -> dict[str, bool]:
    if not isinstance(fold, dict):
        return {}
    return {str(k): bool(v) for k, v in list(fold.items())[:40] if DASH_BLOCK_KEY.match(str(k))}


# 화면 언어. None 이면 화면이 윈도우 언어를 보고 고른다 (한국어가 아니면 영어)
UI_LANGS = ("ko", "en")


def save_ui_prefs(workspace: UserWorkspace, payload: dict[str, Any]) -> dict[str, Any]:
    """테마·언어·메일함 칸·대시보드 배치 중 보낸 것만 바꾼다."""
    data = read_json(workspace.root / "ui_prefs.json", {})
    data = data if isinstance(data, dict) else {}
    if "theme" in payload:
        theme = str(payload.get("theme") or "")
        if theme not in UI_THEMES:
            raise ValueError("알 수 없는 테마입니다.")
        data["theme"] = theme
    if "lang" in payload:
        lang = str(payload.get("lang") or "")
        if lang not in UI_LANGS:
            raise ValueError("알 수 없는 언어입니다.")
        data["lang"] = lang
    if isinstance(payload.get("mailLayout"), dict):
        # 메일함 칸 너비(px)와 폴더 접힘. 값은 화면이 쓰는 범위 안으로만 받는다.
        incoming = payload["mailLayout"]
        layout = data.get("mailLayout") if isinstance(data.get("mailLayout"), dict) else {}
        for key, lo, hi in (("railW", 160, 360), ("listW", 280, 720)):
            if key in incoming:
                try:
                    layout[key] = max(lo, min(hi, int(incoming[key])))
                except (TypeError, ValueError):
                    pass
        if "railFolded" in incoming:
            layout["railFolded"] = bool(incoming["railFolded"])
        data["mailLayout"] = layout
    if isinstance(payload.get("dashLayout"), list):
        data["dashLayout"] = _clean_dash_layout(payload["dashLayout"])
    if isinstance(payload.get("dashFold"), dict):
        data["dashFold"] = _clean_dash_fold(payload["dashFold"])
    workspace.root.mkdir(parents=True, exist_ok=True)
    atomic_write_text(workspace.root / "ui_prefs.json", json.dumps(data, ensure_ascii=False))
    return {"ok": True, **{k: data.get(k) for k in ("theme", "lang")}}


# ===== 앱 잠금: 네 자리 비밀번호 (2026-10-27) =====
# 앱을 켜면 메일·과제·자료가 로그인 없이 다 보인다(사용자: '로그인 없이도 얻을 수 있는 정보가 너무 많다').
# 켜 두면 앱을 켤 때·자동 잠금·'지금 잠그기' 뒤에 네 자리를 물어본다. 화면만 덮으면 같은 PC 의 브라우저로
# http://127.0.0.1:<포트>/api/emails 를 열어 그대로 볼 수 있으므로, 잠겨 있는 동안에는 서버가 데이터 API 를
# 423 으로 거절한다(LOCK_OPEN_GET/POST 만 통과). 데이터 폴더의 파일 자체를 지키는 것은 아니다(그건 운영체제 계정 몫).
# 비밀번호는 PBKDF2 해시로만 app_lock.json 에 둔다 — config.json 이 아니라서 '설정 내보내기' 파일에 섞이지 않는다.
# 체험 모드여도 진짜 데이터 폴더(AUTOSAVER_ROOT)의 파일을 쓴다: 잠금은 앱에 거는 것이다.
APP_LOCK_PATH = AUTOSAVER_ROOT / "app_lock.json"
LOCK_IDLE_CHOICES = (0, 1, 5, 10, 30, 60)  # 자동 잠금(분), 0 = 안 함
LOCK_TRIES = 5  # 이만큼 틀릴 때마다 잠깐 막는다: 30초 → 1분 → 2분 … 15분까지 (네 자리는 만 개뿐이라)
LOCK_ITERATIONS = 200_000
_PIN_RE = re.compile(r"^\d{4}$")
_app_lock: dict[str, Any] = {"locked": None}  # None = 아직 안 봄. 처음 물을 때 파일을 보고 정한다(켤 때 잠김)
_app_lock_mutex = threading.Lock()


# 잠금 정보의 사본(2026-12-23 검토 1). 네 자리를 정하거나 바꿀 때 해시·소금만 한 벌 더 둔다. 본 파일이 깨졌을 때만 이것으로
# 네 자리를 확인하고 본 파일을 되살린다 — 저장된 학교 비밀번호가 없는 사람도 깨진 잠금에 갇히지 않게. 끄기·초기화 때 함께 지운다
# (옛 네 자리가 사본에 남아 다시 통하면 안 된다). 이름이 .json 이 아니라 data_stamp·문제 점검(*.json)·내보내기에 섞이지 않는다.
APP_LOCK_SPARE = AUTOSAVER_ROOT / "app_lock.spare"
_LOCK_INTERNAL = ("broken", "unreadable", "fromSpare")  # _lock_read 가 붙이는 표시 — 파일에는 적지 않는다

LOCK_BROKEN_MESSAGE = "잠금 정보를 읽지 못했어요. '잊었어요' 를 눌러 학교 계정 비밀번호로 풀어 주세요."
LOCK_BROKEN_STUCK = "잠금 정보를 읽지 못했어요. 앱에 저장된 학교 계정 비밀번호도 없어 여기서는 풀 수 없어요."
LOCK_BROKEN_SETTINGS = "잠금 정보를 읽지 못했어요. 지금 잠근 뒤 '잊었어요' 에서 학교 계정 비밀번호로 풀면 새로 정할 수 있어요."
LOCK_NEEDS_NEW = "잠금 정보를 읽지 못했어요. 설정 › 앱 잠금의 '바꾸기' 에서 네 자리를 새로 정해 주세요."
LOCK_NOT_LOCKED = "잠금 정보를 읽지 못해 잠그지 않았어요. 설정 › 앱 잠금의 '바꾸기' 에서 네 자리를 새로 정해 주세요."
LOCK_UNREADABLE = "잠금 정보를 지금 읽지 못했어요. 잠시 뒤 다시 해 주세요."
LOCK_SAVE_FAIL = "잠금 정보를 저장하지 못했어요. 잠시 뒤 다시 해 주세요."
LOCK_REMOVE_FAIL = "잠금 파일을 지우지 못했어요. 잠시 뒤 다시 해 주세요."
LOCK_RESET_KEPT = "잠금은 풀었지만 잠금 파일을 지우지 못해 켜진 채예요. 설정 › 앱 잠금에서 지금 비밀번호 없이 새로 정하거나 끌 수 있어요."
LOCK_NO_ACCOUNT = "앱에 저장된 학교 계정 비밀번호가 없어 여기서는 풀 수 없어요."
LOCK_ACCOUNT_UNREADABLE = "앱에 저장된 학교 계정 비밀번호를 이 컴퓨터에서 풀지 못해 여기서는 잠금을 풀 수 없어요."


def _lock_file(path: Path) -> tuple[dict[str, Any] | None, str]:
    """잠금 파일 하나 → (값, 상태). missing · ok(해시 있음) · broken(내용이 깨짐: 잘림·JSON 아님·UTF-8 아님·해시 없음)
    · unreadable(몇 번 다시 읽어도 못 엶). 못 엶과 깨짐을 나눈다 — 예전엔 둘을 같이 '깨짐' 으로 봐서, 다른 프로그램이 잠깐
    잡았던 멀쩡한 파일을 깨짐 표시로 덮었다(2026-12-23 검토 3, '잊었어요' 에 틀린 비밀번호 한 번 → 해시가 사라짐)."""
    try:
        text = _read_text_retry(path)
    except FileNotFoundError:
        return None, "missing"
    except OSError:
        return None, "unreadable"
    except ValueError:  # UTF-8 이 아님
        return None, "broken"
    try:
        data = json.loads(text)
    except ValueError:
        return None, "broken"
    if isinstance(data, dict) and _lock_on(data):
        return data, "ok"
    return (data if isinstance(data, dict) else None), "broken"


def _lock_read() -> dict[str, Any]:
    """app_lock.json. 없으면 {} (잠금 꺼짐). 있는데 못 쓰면 잠긴 것으로 본다 — {"broken"|"unreadable": True, …}.

    예전엔 깨진 파일을 없는 파일처럼 '꺼짐' 으로 봐서 다음 실행부터 비밀번호 없이 열렸다(2026-12-22 점검 30).
    본 파일을 못 쓰면 사본(APP_LOCK_SPARE)의 해시를 붙여 준다(fromSpare) — 그러면 네 자리로 풀 수 있다.
    사본도 없으면 해시가 없으니 '잊었어요' 의 학교 계정 비밀번호로만 푼다.
    """
    data, state = _lock_file(APP_LOCK_PATH)
    if state == "missing":
        return {}
    if state == "ok":
        return _lock_mem_merge(data)
    out: dict[str, Any] = {"unreadable": True} if state == "unreadable" else {"broken": True}
    if state == "broken" and isinstance(data, dict) and data.get("brokenSince"):
        # 깨진 원본을 남긴 뒤 횟수만 적어 둔 표시(_lock_save). 횟수·기다릴 시각을 이어 간다
        out.update({k: data[k] for k in ("brokenSince", "failures", "waitUntil") if k in data})
    spare, spare_state = _lock_file(APP_LOCK_SPARE)
    if spare_state == "ok":
        out = {**spare, **out, "fromSpare": True}
    return _lock_mem_merge(out)


def _lock_mem_merge(data: dict[str, Any]) -> dict[str, Any]:
    """파일에 못 적은 틀린 횟수(_app_lock['mem'])를 함께 센다(검토 4: 원본을 못 남기면 예전엔 아예 세지 않았다)."""
    mem = _app_lock.get("mem")
    if not mem:
        return data
    data = dict(data)
    try:
        data["failures"] = max(int(data.get("failures") or 0), int(mem.get("failures") or 0))
        data["waitUntil"] = max(float(data.get("waitUntil") or 0), float(mem.get("waitUntil") or 0))
    except (TypeError, ValueError):
        pass
    return data


def _lock_on(data: dict[str, Any]) -> bool:
    """네 자리를 확인할 해시가 있다(본 파일 또는 사본)."""
    return bool(isinstance(data.get("hash"), str) and isinstance(data.get("salt"), str) and data["hash"])


def _lock_broken(data: dict[str, Any]) -> bool:
    """본 파일을 못 쓴다(깨짐·못 엶). 사본으로 네 자리는 확인할 수 있을 수도 있다(_lock_on)."""
    return bool(data.get("broken") or data.get("unreadable"))


def _lock_enabled(data: dict[str, Any]) -> bool:
    return _lock_on(data) or _lock_broken(data)


def _lock_skip_current(data: dict[str, Any], has_account: bool | None = None) -> bool:
    """지금 비밀번호 없이 바꾸기·끄기를 받는가(풀린 동안만): 잠금 정보가 깨져 풀 길이 없거나(needsNewPin), 이번 실행에서
    '잊었어요' 로 학교 계정 비밀번호를 맞혔는데 잠금 파일을 못 지웠을 때(accountOk). 예전엔 뒤의 경우 화면이 '껐어요' 라고 하고
    안내대로 새로 정하면 '지금 비밀번호가 맞지 않아요' 였다(2026-12-23 2차 확인 2). 잠그면 accountOk 는 지운다(lock_now)."""
    if _app_lock.get("locked") is not False:
        return False
    return bool(_app_lock.get("accountOk")) or _lock_needs_new(data, has_account)


def _lock_needs_new(data: dict[str, Any], has_account: bool | None = None) -> bool:
    """본 파일이 깨졌고 사본도 저장된 학교 비밀번호도 없어 풀 길이 없는데, 지금은 풀려 있다(검토 1).
    이때 잠그면 주인도 못 연다. 잠그지 않고, 설정의 '바꾸기' 에서 지금 비밀번호 없이 새로 정하게 한다.
    못 엶(unreadable)은 넣지 않는다 — 잠깐 잡힌 멀쩡한 파일일 수 있어 비밀번호 없이 바꾸게 하면 안 된다."""
    if not data.get("broken") or _lock_on(data) or _app_lock.get("locked") is not False:
        return False
    if has_account is None:
        has_account = bool(_account_passwords(unseal=False))
    return not has_account


def _lock_broken_reply(data: dict[str, Any], open_it: bool) -> dict[str, Any]:
    """네 자리를 확인할 수 없을 때의 답. 숫자는 세지 않는다(맞는지 알 수 없으니)."""
    if data.get("unreadable"):
        message = LOCK_UNREADABLE
    elif _lock_needs_new(data):
        message = LOCK_NEEDS_NEW
    elif not _account_passwords(unseal=False):
        message = LOCK_BROKEN_STUCK
    else:
        message = LOCK_BROKEN_MESSAGE if open_it else LOCK_BROKEN_SETTINGS
    return {"ok": False, "broken": True, "message": message, "waitSeconds": _lock_wait(data), "triesLeft": 0}


def _lock_keep_broken() -> bool:
    """깨진 app_lock.json 을 덮거나 지우기 전에 옆에 그대로 남긴다. 못 남기면 False.
    남긴 사본이 멀쩡한 잠금이면(그새 읽힌다 — 잠깐 못 읽었던 것) 사본을 지우고 False — 덮지 않게."""
    try:
        target = _keep_broken_copy(APP_LOCK_PATH)
    except OSError:
        return False
    if _lock_file(target)[1] == "ok":
        try:
            target.unlink()
        except OSError:
            pass
        return False
    return True


def _lock_may_overwrite(data: dict[str, Any]) -> bool:
    """본 파일을 덮거나 지워도 되는지. 못 연 파일은 건드리지 않는다(멀쩡할 수 있다, 검토 3).
    내용이 깨진 파일은 원본을 옆에 남긴 뒤에만(처음 한 번, brokenSince)."""
    if data.get("unreadable"):
        return False
    if data.get("broken") and not data.get("brokenSince"):
        if not _lock_keep_broken():
            return False
        data["brokenSince"] = now_iso()
    return True


def _lock_write(data: dict[str, Any]) -> None:
    AUTOSAVER_ROOT.mkdir(parents=True, exist_ok=True)
    atomic_write_text(APP_LOCK_PATH, json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def _lock_save(data: dict[str, Any]) -> bool:
    """틀린 횟수·자동 잠금 시간을 본 파일에 적는다. 사본으로 확인한 상태면 본 파일을 되살린다.
    적을 수 없으면(못 연 파일·원본을 못 남김·쓰기 실패) 횟수만 메모리에 두고 False — 그래도 다섯 번마다 막힌다(검토 4)."""
    if _lock_may_overwrite(data):
        if data.get("fromSpare"):
            out = {k: v for k, v in data.items() if k not in _LOCK_INTERNAL and k != "brokenSince"}
        elif data.get("broken"):
            out = {k: data[k] for k in ("brokenSince", "failures", "waitUntil") if k in data}  # 해시 없이 표시만 → 다시 켜도 잠김
        else:
            out = {k: v for k, v in data.items() if k not in _LOCK_INTERNAL}
        try:
            _lock_write(out)
            _app_lock.pop("mem", None)
            return True
        except OSError:
            pass
    _app_lock["mem"] = {"failures": data.get("failures") or 0, "waitUntil": data.get("waitUntil") or 0}
    return False


def _lock_write_spare(data: dict[str, Any]) -> None:
    """사본을 지금 해시로 맞춘다. 못 쓰면 지운다 — 옛 네 자리가 든 사본이 남아 다시 통하면 안 된다."""
    spare = {k: data[k] for k in ("version", "salt", "hash", "iterations", "idleMinutes", "setAt") if k in data}
    try:
        atomic_write_text(APP_LOCK_SPARE, json.dumps(spare, ensure_ascii=False), encoding="utf-8")
    except OSError:
        try:
            APP_LOCK_SPARE.unlink(missing_ok=True)
        except OSError:
            pass


def _lock_spare_matches(data: dict[str, Any]) -> bool:
    spare, state = _lock_file(APP_LOCK_SPARE)
    return state == "ok" and spare.get("hash") == data.get("hash") and spare.get("salt") == data.get("salt")


def _unlink_retry(path: Path) -> bool:
    """지운다(없으면 됨). 잠깐 잡혀 있으면 몇 번 다시. 못 지우면 False."""
    for attempt in range(4):
        try:
            path.unlink(missing_ok=True)
            return True
        except OSError:
            if attempt < 3:
                time.sleep(0.05)
    return False


def _spare_keep() -> str | None:
    """사본을 지우기 전에 내용을 쥐어 둔다(_spare_put_back 용). 없거나 못 읽으면 None."""
    try:
        return APP_LOCK_SPARE.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None


def _spare_put_back(text: str | None) -> None:
    """본 파일 쓰기·지우기가 실패했으면 먼저 지운 사본을 되돌린다. 본 파일이 깨진 채 사본으로 확인하던 중이면(fromSpare)
    사본만 사라져, 다시 켰을 때 주인이 못 연다(2026-12-23 3차 확인 3). 되돌리기도 실패하면 어쩔 수 없다."""
    if text is None or APP_LOCK_SPARE.exists():
        return
    try:
        atomic_write_text(APP_LOCK_SPARE, text, encoding="utf-8")
    except OSError:
        pass


def _lock_remove_files() -> bool:
    """잠금을 끌 때: 사본부터 지운다(본 파일만 지워지고 옛 사본이 남지 않게). 못 지우면 False — 본 파일을 못 지웠으면
    지운 사본을 되돌린다(켜진 채 남는 잠금이 사본 없이 남지 않게)."""
    old_spare = _spare_keep()
    if not _unlink_retry(APP_LOCK_SPARE):
        return False
    if not _unlink_retry(APP_LOCK_PATH):
        _spare_put_back(old_spare)
        return False
    return True


def _pin_hash(pin: str, salt: str, iterations: int) -> str:
    return hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), bytes.fromhex(salt), iterations).hex()


def _lock_wait(data: dict[str, Any]) -> int:
    try:
        return max(0, int(float(data.get("waitUntil") or 0) - time.time() + 0.999))
    except (TypeError, ValueError):
        return 0


def _lock_check(data: dict[str, Any], pin: str) -> bool:
    """맞으면 틀린 횟수를 지우고, 틀리면 세어서 다섯 번마다 막는 시간을 건다. 파일은 여기서 쓴다(앱을 다시 켜도 이어짐)."""
    good = False
    if _PIN_RE.match(pin or "") and _lock_on(data):
        try:
            iterations = int(data.get("iterations") or LOCK_ITERATIONS)
            good = secrets.compare_digest(_pin_hash(pin, data["salt"], iterations), data["hash"])
        except (TypeError, ValueError):
            good = False
    _lock_count(data, good)
    return good


def _lock_count(data: dict[str, Any], good: bool) -> None:
    if good:
        dirty = data.get("failures") or data.get("waitUntil") or data.get("fromSpare")
        data["failures"], data["waitUntil"] = 0, 0
        _app_lock.pop("mem", None)
        if dirty:
            _lock_save(data)  # 사본으로 맞았으면 여기서 본 파일이 되살아난다
        return
    failures = int(data.get("failures") or 0) + 1
    data["failures"] = failures
    if failures % LOCK_TRIES == 0:
        data["waitUntil"] = time.time() + min(30 * 2 ** (failures // LOCK_TRIES - 1), 900)
    _lock_save(data)


def _lock_fail(data: dict[str, Any], message: str) -> dict[str, Any]:
    wait = _lock_wait(data)
    left = LOCK_TRIES - int(data.get("failures") or 0) % LOCK_TRIES
    if wait:
        message = "여러 번 틀려서 잠시 막았어요."
    return {"ok": False, "message": message, "waitSeconds": wait, "triesLeft": 0 if wait else left}


def _account_secrets(unseal: bool = True) -> tuple[list[str], str]:
    """비밀번호를 잊었을 때 확인용: 앱에 이미 저장된 학교 메일·LMS 비밀번호 (새로 저장하는 것은 없다) → (값들, 못 꺼낸 까닭).
    체험 중이어도 진짜 데이터 폴더의 config.json 을 본다. unseal=False 면 있는지만 본다 — 맥은 꺼낼 때마다
    키체인을 열므로, 상태를 물을 때(GET /api/lock)는 꺼내지 않는다.
    표시·암호문은 있는데 못 꺼냈으면 까닭을 준다 — 예전엔 '저장된 비밀번호가 없어요' 라고 해서 헷갈렸다(검토 5)."""
    data = _read_config_quiet(AUTOSAVER_ROOT / "config.json")  # UTF-8 이 아닌 설정이어도 잠금 화면이 500 으로 깨지지 않게
    out: list[str] = []
    problem = ""
    for key in ("SCHOOL_EMAIL_PASSWORD", "LMS_PASSWORD"):
        value = data.get(key)
        if not isinstance(value, str) or not value:
            continue
        if unseal and value.startswith(_SECRET_PREFIXES):
            plain = dpapi_unprotect(value)
            if not plain:
                if not problem:
                    problem = (secret_store.read_problem("학교 계정 비밀번호", secret_store.last_error() or "까닭을 알 수 없음")
                               if secret_store.is_marker(value) else LOCK_ACCOUNT_UNREADABLE)
                continue
            value = plain
        out.append(value)
    return out, problem


def _account_passwords(unseal: bool = True) -> list[str]:
    return _account_secrets(unseal)[0]


def app_locked() -> bool:
    if MULTI_USER_MODE:
        return False
    with _app_lock_mutex:
        if _app_lock["locked"] is None:
            data = _lock_read()
            _app_lock["locked"] = _lock_enabled(data)
            if _lock_on(data) and not _lock_broken(data) and _lock_file(APP_LOCK_SPARE)[1] != "missing" \
                    and not _lock_spare_matches(data):
                # 켤 때 본 파일이 멀쩡한데 사본 해시가 다르면 본 파일에 맞춘다 — 1.12.69 같은 옛 판에서 바꾸면 사본은 그대로라,
                # 그 뒤 본 파일이 깨지면 옛 네 자리가 통했다(2026-12-23 2차 확인 3)
                _lock_write_spare(data)
        return bool(_app_lock["locked"])


def lock_status() -> dict[str, Any]:
    data = _lock_read()
    on = _lock_enabled(data)
    has_account = bool(_account_passwords(unseal=False))
    idle = data.get("idleMinutes", 10)
    return {
        "ok": True,
        "available": not MULTI_USER_MODE,
        "enabled": on,
        "broken": _lock_broken(data),
        "needsNewPin": _lock_needs_new(data, has_account),
        "skipCurrent": on and _lock_skip_current(data, has_account),
        "locked": app_locked(),
        "idleMinutes": idle if idle in LOCK_IDLE_CHOICES else 10,
        "waitSeconds": _lock_wait(data) if on else 0,
        "canReset": on and has_account,
    }


def lock_unlock(pin: str, open_it: bool = True) -> dict[str, Any]:
    """open_it=False 는 맞는지만 본다(설정의 '바꾸기' 첫 단계). 틀린 횟수는 똑같이 센다."""
    with _app_lock_mutex:
        data = _lock_read()
        if not _lock_enabled(data):
            _app_lock["locked"] = False
            return {"ok": True}
        if not open_it and _lock_skip_current(data):
            # 풀린 채 '바꾸기': 지금 비밀번호 없이 새로 정하기로 넘어간다(잠금 정보가 깨졌거나 막 계정으로 풀었음)
            return {"ok": True, "skipCurrent": True, "needsNewPin": _lock_needs_new(data)}
        if not _lock_on(data):
            # 본 파일을 못 쓰고 사본도 없다 — 네 자리가 맞는지 알 수 없다(예전엔 아무 숫자로나 풀렸다, 점검 30)
            return _lock_broken_reply(data, open_it)
        if _lock_wait(data):
            return _lock_fail(data, "")
        if not _lock_check(data, pin):
            return _lock_fail(data, "비밀번호가 맞지 않아요." if open_it else "지금 비밀번호가 맞지 않아요.")
        if not data.get("unreadable") and not _lock_spare_matches(data):
            _lock_write_spare(data)  # 1.12.69 까지 정한 사람은 사본이 없다 — 네 자리가 맞은 김에 만든다
        if not open_it:
            return {"ok": True}
        _app_lock["locked"] = False
    BOOT.setdefault("unlock", time.time())  # 켤 때 걸린 시간 기록에 '비밀번호 푼 때' 를 함께 남긴다
    return {"ok": True}


def lock_now() -> dict[str, Any]:
    with _app_lock_mutex:
        data = _lock_read()
        if not _lock_enabled(data):
            return {"ok": False, "message": "앱 잠금이 꺼져 있어요."}
        if _lock_needs_new(data):
            return {"ok": False, "needsNewPin": True, "message": LOCK_NOT_LOCKED}
        _app_lock["locked"] = True
        _app_lock.pop("accountOk", None)  # 다시 잠갔으면 방금 계정으로 풀었다는 표시(accountOk)는 끝 — 다음에는 네 자리나 계정으로 다시 푼다
    return {"ok": True}


def lock_set_pin(pin: str, current: str) -> dict[str, Any]:
    """잠금 켜기(처음 정하기)와 비밀번호 바꾸기. 이미 켜져 있으면 지금 비밀번호부터 맞아야 한다(본 파일이 깨졌으면 사본으로).
    _lock_skip_current 면 지금 비밀번호 없이 받는다."""
    if not _PIN_RE.match(pin or ""):
        return {"ok": False, "message": "숫자 네 자리로 정해 주세요."}
    with _app_lock_mutex:
        data = _lock_read()
        if _lock_skip_current(data):
            pass
        elif _lock_on(data):
            if _lock_wait(data):
                return _lock_fail(data, "")
            if not _lock_check(data, current):
                return _lock_fail(data, "지금 비밀번호가 맞지 않아요.")
        elif _lock_broken(data):
            return _lock_broken_reply(data, open_it=False)
        if _lock_broken(data) and not _lock_may_overwrite(data):
            return {"ok": False, "message": LOCK_UNREADABLE}
        salt = secrets.token_hex(16)
        idle = data.get("idleMinutes", 10)
        new = {
            "version": 1,
            "salt": salt,
            "hash": _pin_hash(pin, salt, LOCK_ITERATIONS),
            "iterations": LOCK_ITERATIONS,
            "idleMinutes": idle if idle in LOCK_IDLE_CHOICES else 10,
            "failures": 0,
            "waitUntil": 0,
            "setAt": now_iso(),
        }
        # 옛 사본 지우기 → 본 파일 쓰기 → 새 사본 쓰기. 어디서 끊겨도 옛 해시가 사본에 남지 않는다. 예전엔 본 파일을 쓴 뒤
        # 사본을 못 고치면(잡힘·읽기 전용·그 사이 꺼짐) 옛 네 자리가 사본에 남아, 본 파일이 깨지면 옛 번호로 열렸다(2차 확인 3)
        old_spare = _spare_keep()
        if not _unlink_retry(APP_LOCK_SPARE):
            return {"ok": False, "message": LOCK_SAVE_FAIL}
        try:
            _lock_write(new)
        except OSError:
            _spare_put_back(old_spare)  # 본 파일은 옛 그대로 — 사본도 옛 그대로 되돌린다(3차 확인 3)
            return {"ok": False, "message": LOCK_SAVE_FAIL}
        _lock_write_spare(new)
        _app_lock.pop("mem", None)
        _app_lock.pop("accountOk", None)
        _app_lock["locked"] = False  # 정한 사람이 지금 쓰고 있다
    return {"ok": True, **lock_status()}


def lock_turn_off(current: str) -> dict[str, Any]:
    with _app_lock_mutex:
        data = _lock_read()
        if _lock_skip_current(data):
            pass
        elif _lock_on(data):
            if _lock_wait(data):
                return _lock_fail(data, "")
            if not _lock_check(data, current):
                return _lock_fail(data, "지금 비밀번호가 맞지 않아요.")
        elif _lock_broken(data):
            return _lock_broken_reply(data, open_it=False)
        if _lock_broken(data) and not _lock_may_overwrite(data):
            return {"ok": False, "message": LOCK_UNREADABLE}
        if not _lock_remove_files():  # 앱이 만든 파일(해시만 든)이라 지워도 된다. 사본도 함께
            return {"ok": False, "message": LOCK_REMOVE_FAIL}
        _app_lock.pop("mem", None)
        _app_lock.pop("accountOk", None)
        _app_lock["locked"] = False
    return {"ok": True, **lock_status()}


def lock_set_idle(minutes: Any) -> dict[str, Any]:
    try:
        minutes = int(minutes)
    except (TypeError, ValueError):
        minutes = -1
    if minutes not in LOCK_IDLE_CHOICES:
        return {"ok": False, "message": "고를 수 없는 시간이에요."}
    with _app_lock_mutex:
        data = _lock_read()
        if not _lock_on(data):
            if _lock_broken(data):
                return _lock_broken_reply(data, open_it=False)
            return {"ok": False, "message": "앱 잠금이 꺼져 있어요."}
        data["idleMinutes"] = minutes
        if not _lock_save(data):  # 사본으로 맞춘 상태면 본 파일도 여기서 되살아난다
            return {"ok": False, "message": LOCK_UNREADABLE if data.get("unreadable") else LOCK_SAVE_FAIL}
        _lock_write_spare(data)
    return {"ok": True, **lock_status()}


def lock_reset_with_account(password: str) -> dict[str, Any]:
    """비밀번호를 잊었을 때: 앱에 저장된 학교 메일(또는 LMS) 비밀번호가 맞으면 잠금을 끈다. 틀린 횟수는 네 자리와 함께 센다."""
    with _app_lock_mutex:
        data = _lock_read()
        if not _lock_enabled(data):
            _app_lock["locked"] = False
            return {"ok": True, "enabled": False}
        if _lock_wait(data):
            return _lock_fail(data, "")
        saved, problem = _account_secrets()
        if not saved:
            return {"ok": False, "message": problem or LOCK_NO_ACCOUNT}
        good = any(secrets.compare_digest(str(password or "").encode("utf-8"), p.encode("utf-8")) for p in saved)
        if not good:
            _lock_count(data, False)
            return _lock_fail(data, "학교 계정 비밀번호가 맞지 않아요.")
        # 맞다 — 파일을 지우기 전에 먼저 푼다. 예전엔 지우기가 실패하면 500(파일 전체 경로가 화면에)이고 계속 잠겨 있었다(검토 2)
        _app_lock["locked"] = False
        _app_lock.pop("mem", None)
        if data.get("broken") and not data.get("brokenSince"):
            _lock_keep_broken()  # 못 남겨도 푼다 — 학생이 앱을 못 여는 것보다 낫다
        removed = _lock_remove_files()
        # 못 지웠을 때만: 이번 실행에서는 지금 비밀번호 없이 새로 정하거나 끈다(_lock_skip_current). 지웠으면 남기지 않는다 —
        # 남으면 같은 데이터 폴더를 쓰는 다른 프로세스가 새로 켠 잠금을 비밀번호 없이 끌 수 있었다(3차 확인 5)
        if removed:
            _app_lock.pop("accountOk", None)
        else:
            _app_lock["accountOk"] = True
    BOOT.setdefault("unlock", time.time())
    status = lock_status()
    if not removed:
        return {**status, "ok": True, "message": LOCK_RESET_KEPT}
    return {**status, "ok": True}


def get_tutorial_state(workspace: UserWorkspace) -> dict[str, Any]:
    """첫 실행 소개(달구 튜토리얼)를 이미 봤는지.

    '업데이트 내용' 과 같은 이유로 브라우저 저장소가 아니라 데이터 폴더에 적는다.
    (앱 창은 끌 때마다 저장소가 지워져서, 거기 적으면 켤 때마다 소개가 다시 뜬다)
    """
    data = read_json(workspace.root / "tutorial.json", {})
    data = data if isinstance(data, dict) else {}
    views = data.get("views")
    if not isinstance(views, list):
        # 화면별 소개(2026-10-21) 전 기록: 27단계를 끝까지 본 사람은 다 본 것으로, 건너뛴 사람은 화면마다 보여 준다
        views = ["*"] if data.get("done") and not data.get("skipped") else []
    return {
        "done": bool(data.get("done")),
        "skipped": bool(data.get("skipped")),
        "at": data.get("at"),
        "views": [str(v) for v in views][:40],
    }


def mark_tutorial_done(workspace: UserWorkspace, payload: dict[str, Any]) -> dict[str, Any]:
    import updater

    record = {
        "done": True,
        "skipped": bool(payload.get("skipped")),
        "step": int(payload.get("step") or 0),
        "at": now_iso(),
        # 처음 소개를 끝내도 화면별 소개는 남는다 (본 화면 목록은 그대로 이어 간다)
        "views": [v for v in get_tutorial_state(workspace)["views"] if v != "*"],
    }
    workspace.root.mkdir(parents=True, exist_ok=True)
    atomic_write_text((workspace.root / "tutorial.json"), json.dumps(record, ensure_ascii=False), encoding="utf-8")
    # 처음 쓰는 사람에게 '새 업데이트' 점은 뜻이 없다. 소개를 마치면 지금 버전은 본 것으로 친다.
    # (예전 버전을 쓰다 올린 사람은 이미 본 기록이 있으니 그대로 점이 뜬다)
    seen = read_json(workspace.root / "whats_new.json", {})
    if not (isinstance(seen, dict) and seen.get("seen")):
        mark_whats_new_seen(workspace, updater.local_version())
    return {"ok": True, **record}


def mark_tutorial_view(workspace: UserWorkspace, payload: dict[str, Any]) -> dict[str, Any]:
    """화면별 소개를 본 화면을 적는다. reset 이면 비운다('앱 소개 다시 보기')."""
    path = workspace.root / "tutorial.json"
    data = read_json(path, {})
    data = data if isinstance(data, dict) else {}
    views = [v for v in get_tutorial_state(workspace)["views"] if v != "*"]
    if payload.get("reset"):
        views = []
    else:
        view = str(payload.get("view") or "")[:30]
        if view and view not in views:
            views.append(view)
    data["views"] = views
    workspace.root.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return {"ok": True, "views": views}


def mark_whats_new_seen(workspace: UserWorkspace, version: str) -> dict[str, Any]:
    workspace.root.mkdir(parents=True, exist_ok=True)
    try:
        import updater

        updater.update_marker_path().unlink(missing_ok=True)  # '업데이트를 마쳤어요' 는 한 번만
    except OSError:
        pass

    def as_tuple(value: Any) -> tuple[int, ...]:
        return tuple(int(n) if n.isdigit() else 0 for n in str(value or "").split("."))

    # 판이 다른 Daling 둘(설치판·Store 판)이 이 파일을 함께 쓴다. 더 새 판을 본 기록을 옛 판이 낮춰 쓰지 않게
    old = read_json(workspace.root / "whats_new.json", {})
    old_seen = old.get("seen") if isinstance(old, dict) else None
    if old_seen and as_tuple(old_seen) > as_tuple(version):
        return {"ok": True, "seen": str(old_seen)[:20]}
    atomic_write_text((workspace.root / "whats_new.json"), 
        json.dumps({"seen": str(version)[:20], "at": now_iso()}, ensure_ascii=False), encoding="utf-8"
    )
    return {"ok": True, "seen": str(version)[:20]}


def read_seed(name: str) -> dict[str, Any]:
    """data/ 안의 씨앗 파일. 한 번 읽으면 메모리에 둔다(디스크·파싱 반복 방지)."""
    if name in _seed_cache:
        return _seed_cache[name]
    path = SEED_DIR / name
    data: dict[str, Any] = {}
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8")) or {}
    except Exception:
        data = {}
    _seed_cache[name] = data
    return data


def get_academic_calendar(workspace: UserWorkspace, year: int | None = None, refresh: bool = False) -> dict[str, Any]:
    """DGIST 학사일정.

    캐시 → 씨앗 → 새로 받기 순서. 앞에서 걸리면 네트워크를 아예 안 쓴다.
    """
    import academic_calendar

    year = int(year or datetime.now().year)
    cache = read_json(workspace.academic_path, {}) or {}
    entry = cache.get(str(year)) if isinstance(cache, dict) else None
    fresh_enough = False
    if entry and not refresh:
        try:
            fetched = datetime.fromisoformat(entry.get("fetchedAt", ""))
            fresh_enough = (datetime.now() - fetched).total_seconds() < ACADEMIC_TTL
        except ValueError:
            fresh_enough = False
    def with_semester(payload: dict[str, Any]) -> dict[str, Any]:
        """지금이 몇 학기인지 함께 담아 준다. 시간표가 이 값에 맞춰 움직인다."""
        # 홈페이지 제목의 &#039; 같은 문자 코드가 그대로 남아 있던 캐시도 여기서 푼다
        for event in payload.get("events", []) or []:
            if isinstance(event, dict) and "&" in str(event.get("title", "")):
                event["title"] = html.unescape(str(event["title"]))
        try:
            payload["semester"] = academic_calendar.current_semester(payload.get("events", []))
        except Exception:
            payload["semester"] = {}
        return payload

    # 체험 중에는 학교 서버에 묻지 않는다: 있는 것(씨앗을 복사해 둔 캐시)을 그대로 쓴다
    if entry and (fresh_enough or demo_mode.active()):
        return with_semester(
            {"ok": True, "year": year, "cached": True, **{k: v for k, v in entry.items() if k != "fetchedAt"}}
        )

    # 캐시가 없는 첫 실행이면 미리 넣어 둔 것으로 바로 화면을 채운다.
    # 새로 받는 건 예약 새로고침에 맡기고 여기서 기다리게 하지 않는다.
    if not entry and (not refresh or demo_mode.active()):
        seeded = (read_seed("seed_academic_calendar.json").get("years") or {}).get(str(year))
        if seeded and seeded.get("events"):
            return with_semester({**seeded, "ok": True, "seeded": True})
    if demo_mode.active():
        return {"ok": False, "year": year, "events": [], "message": demo_mode.BLOCK_MESSAGE}

    result = academic_calendar.fetch_academic_calendar(year)
    if not result.get("ok"):
        # 새로 못 받으면 오래된 캐시라도 돌려준다
        if entry:
            return with_semester({"ok": True, "year": year, "cached": True, "stale": True,
                    **{k: v for k, v in entry.items() if k != "fetchedAt"}})
        return result

    if not isinstance(cache, dict):
        cache = {}
    cache[str(year)] = {
        "count": result.get("count", 0),
        "events": result.get("events", []),
        "fetchedAt": datetime.now().isoformat(timespec="seconds"),
    }
    atomic_write_text(workspace.academic_path, 
        json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return with_semester(result)


def get_shuttle(workspace: UserWorkspace, refresh: bool = False) -> dict[str, Any]:
    """셔틀·통근버스 시간표. 하루 캐시.

    예전에는 '학기 중에는 거의 안 바뀐다' 며 일주일을 두었는데, 2026년 9월에
    학기 중 개편이 있었다. 하루면 늦어도 다음 날엔 바뀐 시간표가 뜬다.
    """
    import shuttle

    cache = read_json(workspace.shuttle_path, {}) or {}
    if demo_mode.active():
        # 체험 중: 만들어 둔 예시 시간표만 (학교 홈페이지에 묻지 않는다)
        return {"cached": True, **cache} if isinstance(cache, dict) and cache.get("routes") else {
            "ok": False, "routes": [], "message": demo_mode.BLOCK_MESSAGE}
    if not refresh and isinstance(cache, dict) and cache.get("routes"):
        try:
            fetched = datetime.fromisoformat(cache.get("fetchedAt", ""))
            if (datetime.now() - fetched).total_seconds() < 86400:
                return {"cached": True, **cache}
        except ValueError:
            pass

    result = shuttle.fetch_shuttle()
    if result.get("ok"):
        result = {**result, "fetchedAt": datetime.now().isoformat(timespec="seconds")}
        atomic_write_text(workspace.shuttle_path, json.dumps(result, ensure_ascii=False), encoding="utf-8")
        return result
    if isinstance(cache, dict) and cache.get("routes"):
        # 새로 못 받으면 지난 것이라도 보여 주되, 화면이 '예전 시간표' 라고 알리게 한다
        return {"cached": True, "stale": True, **cache}
    return result


_directory_cache: dict[str, Any] = {}
FACULTY_SEED = "seed_directory_faculty.json"


def directory_people(workspace: UserWorkspace) -> list[dict[str, Any]]:
    """조직도 = 내가 넣은 directory.json + 설치 파일에 든 교원 주소록.

    새 사용자는 조직도를 넣을 데가 없어 교수·조교 주소가 비어 있었다(2026-10-15). 교수 주소는 학교
    홈페이지에 공개된 정보라 교원만 설치 파일에 넣는다(scripts/build_faculty_seed.py). 학생·직원까지 든
    전체 조직도는 포탈 로그인 뒤에만 보이는 정보라 공개 배포물에 넣지 않고, 각자 설정에서 넣은 파일만 쓴다.
    체험 중에는 가짜 사람만 보이게(실명 금지) 교원 주소록을 섞지 않는다.
    4,800여 명·600KB 라 글자를 칠 때마다 다시 읽지 않고 파일 도장이 바뀔 때만 읽는다.
    """
    import directory

    stamp = (str(workspace.directory_path), _file_stamp(workspace.directory_path), demo_mode.active())
    if _directory_cache.get("stamp") != stamp:
        mine = directory.load_directory(workspace.directory_path)
        people = list(mine)
        if not demo_mode.active():
            seen = {str(p.get("email", "")).lower() for p in mine}
            people += [p for p in directory.load_directory(SEED_DIR / FACULTY_SEED) if str(p.get("email", "")).lower() not in seen]
        _directory_cache.update(stamp=stamp, people=people, imported=len(mine))
    return _directory_cache["people"]


def search_directory_api(workspace: UserWorkspace, query: str, limit: int = 8) -> dict[str, Any]:
    """조직도에서 사람 찾기. imported 는 내가 넣은 조직도 인원(0 이면 설치 파일의 교원만)."""
    import directory

    people = directory_people(workspace)
    hits = directory.search_directory(people, query, limit=max(1, min(int(limit or 8), 50)))
    return {"ok": True, "total": len(people), "imported": _directory_cache.get("imported", 0), "results": hits}


_COURSE_META_RE = re.compile(r"^(.*?)\s*\((.*)\)\s*_([0-9A-Za-z]+)\s*\[\s*(\d{4})_([^\]]+?)\s*\]")


def course_meta(text: str) -> dict[str, str]:
    """'일반물리Ⅱ (General PhysicsⅡ )_03[ 2026_2학기 ]' → 과목명·분반·학기.

    교수·조교는 그 학기 그 분반에만 맞는 정보라(2026-10-09 사용자), 분반과 학기를 같이 들고 다닌다.
    """
    m = _COURSE_META_RE.match(str(text or "").strip())
    if not m:
        return {"title": str(text or "").split("[", 1)[0].strip(), "section": "", "term": "", "termLabel": ""}
    title, _en, section, year, term = m.groups()
    term = term.replace("학기", "").strip()
    return {
        "title": title.strip(),
        "section": section,
        "term": f"{year}_{term}",
        "termLabel": f"{year}-{term}학기" if term.isdigit() else f"{year} {term}학기",
    }


_TERM_CODE_NAMES = {"10": "1", "20": "2", "11": "여름", "21": "겨울"}


def current_term_key() -> str:
    """이번 정규학기를 과목 이름의 꼴('2026_2')로."""
    import timetable_import

    value = timetable_import.current_term_value()  # 예: 2026CMN17.20
    code = value[-2:]
    return f"{value[:4]}_{_TERM_CODE_NAMES.get(code, code)}"


_people_cache: dict[str, Any] = {}
_RESEARCH_COURSE_RE = re.compile(r"thesis|dissertation|논문연구|학위논문|개별연구|연구실\s*인턴|URP|research\s*(project|internship)", re.I)


def _norm_person(name: str) -> str:
    """'김호정 교수' · 'Kim, Hojung' 같은 꼴을 비교용으로."""
    text = re.sub(r"\(.*?\)|<.*?>", " ", str(name or ""))
    text = re.sub(r"(교수|조교|박사|님|선생)\s*$", "", text.strip())
    return re.sub(r"[\s,.\-]+", "", text).lower()


def course_people_index(workspace: UserWorkspace, staff_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """메일 보낸 사람 → 이번 학기에 무슨 과목 몇 분반을 맡았는지.

    - 교수: 공공데이터 개설강좌(학부+대학원, 이번 학기)의 담당교수. 내가 안 듣는 과목도 나온다.
    - 조교: LMS 가 내 과목만 알려 준다. 안 듣는 과목은 LMS 가 사람 목록을 403 으로 막고,
      과목 정보(instructorsMembership)에는 대표 교수 한 명만 들어 있다(2026-10-09 실측) → 내 과목 조교만.
    이름으로 맞추므로 메일 주소는 조직도(이름)·보낸 사람 이름 둘 다로 찾는다.
    """
    import timetable_import

    term_value = timetable_import.current_term_value()
    stamp = (
        term_value,
        _file_stamp(workspace.catalog_path),
        _file_stamp(workspace.emails_log),
        _file_stamp(workspace.directory_path),
        _file_stamp(workspace.root / "course_staff.json"),
    )
    if _people_cache.get("stamp") == stamp:
        return _people_cache["data"]

    by_name: dict[str, list[dict[str, Any]]] = {}

    def add(name: str, entry: dict[str, Any]) -> None:
        key = _norm_person(name)
        if len(key) < 2:
            return
        bucket = by_name.setdefault(key, [])
        same = [e for e in bucket if e["title"] == entry["title"] and e["section"] == entry["section"] and e["role"] == entry["role"]]
        if same:
            same[0]["mine"] = same[0]["mine"] or entry["mine"]
        else:
            bucket.append(dict(entry))

    mine_keys = {(row["title"].replace(" ", ""), row["section"]) for row in staff_rows}
    for undergraduate in (True, False):
        try:
            catalog = get_course_catalog(workspace, term_value, undergraduate)
        except Exception:
            catalog = {}
        for c in catalog.get("courses") or []:
            title = str(c.get("title") or "")
            section = str(c.get("section") or "")
            # 학위논문·개별연구는 교수마다 분반이 하나씩 열려 있어 꼬리표를 덮어 버린다(실측: Thesis(M.S.) 19분반)
            if _RESEARCH_COURSE_RE.search(title):
                continue
            for prof in re.split(r"[,/·]", str(c.get("professor") or "")):
                if prof.strip():
                    add(prof, {
                        "role": "교수",
                        "title": title,
                        "section": section,
                        "mine": (title.replace(" ", ""), section) in mine_keys,
                    })
    for row in staff_rows:
        add(row["name"], {"role": row["role"], "title": row["title"], "section": row["section"], "mine": True})

    people = directory_people(workspace)
    dir_name = {str(p.get("email", "")).lower(): str(p.get("name", "")) for p in people if p.get("email")}
    # 조직도에서 학생으로 나온 주소에는 '교수' 꼬리표를 달지 않는다 (이름만 같은 학생이 교수로 보이지 않게)
    students = {
        str(p.get("email", "")).lower()
        for p in people
        if p.get("email") and re.search(r"학생|학부생|대학원생|student", str(p.get("role", "")) + str(p.get("dept", "")), re.I)
    }
    mail = mail_snapshot(workspace)  # 읽기만 한다
    senders: dict[str, str] = {}
    if isinstance(mail, dict):
        for m in mail.get("emails") or []:
            if isinstance(m, dict) and m.get("fromEmail"):
                senders.setdefault(str(m["fromEmail"]).lower(), str(m.get("fromName") or ""))
        for c in mail.get("contacts") or []:
            if isinstance(c, dict) and c.get("email"):
                senders.setdefault(str(c["email"]).lower(), str(c.get("name") or ""))
    for row in staff_rows:
        if row.get("email"):
            senders.setdefault(str(row["email"]).lower(), row["name"])
    by_email: dict[str, list[dict[str, Any]]] = {}
    for email, from_name in senders.items():
        hits = by_name.get(_norm_person(dir_name.get(email, ""))) or by_name.get(_norm_person(from_name))
        if hits and email in students:
            hits = [h for h in hits if h["role"] != "교수"]
        if hits:
            # 내 과목 먼저, 그다음 교수, 과목명·분반 순
            by_email[email] = sorted(hits, key=lambda e: (not e["mine"], e["role"] != "교수", e["title"], e["section"]))[:6]
    term_key = current_term_key()
    data = {"term": term_key, "termLabel": term_key.replace("_", "-") + "학기", "byEmail": by_email}
    _people_cache.update(stamp=stamp, data=data)
    return data


_course_staff_cache: dict[str, Any] = {}


def get_course_staff(workspace: UserWorkspace) -> dict[str, Any]:
    """_build_course_staff 를 기댄 파일들이 그대로면 다시 만들지 않는다.

    화면이 90초마다 이것을 부르는데, 만들 때마다 34MB emails.json 을 풀어 순간 300MB 를 썼다
    (2026-12-07 실측). 받는 쪽이 고쳐도 캐시가 상하지 않게 복사해서 준다(작은 표라 싸다).
    """
    import copy
    import timetable_import

    stamp = (
        str(workspace.root),
        demo_mode.active(),
        current_term_key(),
        timetable_import.current_term_value(),
        _file_stamp(workspace.root / "course_staff.json"),
        _file_stamp(workspace.directory_path),
        _file_stamp(workspace.emails_log),
        _file_stamp(workspace.catalog_path),
    )
    if _course_staff_cache.get("stamp") != stamp:
        _course_staff_cache.update(stamp=stamp, data=_build_course_staff(workspace))
    return copy.deepcopy(_course_staff_cache["data"])


def _build_course_staff(workspace: UserWorkspace) -> dict[str, Any]:
    """과목별 교수·조교 + 조직도에서 찾은 이메일.

    LMS 는 이름·학번만 준다. 조직도에서 이름이 같은 사람을 찾고, 여럿이면
    조교는 학생·대학원생, 교수는 교원 쪽을 고른다. 그래도 하나로 안 좁혀지면 이메일을 비워 둔다
    (엉뚱한 사람에게 메일이 가는 것보다 낫다).
    """
    path = workspace.root / "course_staff.json"
    raw = read_json(path, {})
    if not isinstance(raw, dict):
        raw = {}
    people = directory_people(workspace)
    by_name: dict[str, list[dict[str, Any]]] = {}
    for p in people:
        key = re.sub(r"\s+", "", str(p.get("name") or "")).lower()
        if key:
            by_name.setdefault(key, []).append(p)
    faculty_emails = {str(p.get("email", "")).lower() for p in people if str(p.get("role", "")) == "교원"}

    # 주고받은 메일에 나온 주소: 동명이인 중 실제로 메일을 주고받은 사람을 고르는 데 쓴다
    mail = mail_snapshot(workspace) if hasattr(workspace, "emails_log") else {}  # 읽기만 한다
    import email_reader

    known: set[str] = set()
    # 이름 → 메일에서 본 학교 주소. 조직도에 없는 사람(새 사용자는 교원만 있다)의 주소를 찾는 데 쓴다
    mail_names: dict[str, set[str]] = {}

    def seen(addr: Any, who: Any) -> None:
        addr = str(addr or "").strip().lower()
        known.add(addr)
        key = _norm_person(str(who or ""))
        if addr.endswith("@dgist.ac.kr") and len(key) >= 2:
            mail_names.setdefault(key, set()).add(addr)

    if isinstance(mail, dict):
        for c in mail.get("contacts") or []:
            seen(c.get("email"), c.get("name"))
        for m in mail.get("emails") or []:
            seen(m.get("fromEmail"), m.get("fromName"))
            if m.get("folder") == "sent":
                for name, addr in email_reader.mail_people(m):
                    seen(addr, name)
            else:
                people = email_reader.mail_people(m)
                if len(people) == 1:  # 여럿이 받은 메일의 다른 사람은 나와 주고받은 사람이 아니다
                    known.add(people[0][1].strip().lower())

    def find_email(name: str, role: str) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        """(확실한 한 사람, 동명이인 후보들)"""
        cands = by_name.get(re.sub(r"\s+", "", name).lower(), [])
        if role != "교수":
            # 새 사용자 조직도는 교원뿐이라, 조교 이름이 교수 이름과 같으면 그 교수가 유일한 후보가 되어 조교 메일이
            # 교수에게 갔다(검토 실측: 대학원생 17명이 교원과 이름이 같음). 조교 찾기에는 교원을 쓰지 않는다.
            cands = [p for p in cands if str(p.get("role", "")) != "교원"]
        if not cands:
            # 조교에게 메일을 받았으면 그 주소를 쓴다. 이름이 같은 학교 주소가 둘 이상이면 고르지 않는다
            found = mail_names.get(_norm_person(name)) or set()
            if role != "교수":
                found = found - faculty_emails  # 이름이 같은 교수님과 주고받은 메일 주소를 조교에게 붙이지 않게
            return ({"email": next(iter(found)), "dept": ""}, []) if len(found) == 1 else (None, [])
        if len(cands) > 1:
            if role == "교수":
                narrowed = [p for p in cands if "학생" not in str(p.get("dept", "")) + str(p.get("role", ""))]
            else:
                # 조교는 대개 대학원생이다 (실측: 학부생·대학원생 동명이인이 섞여 나왔다)
                narrowed = [p for p in cands if "대학원" in str(p.get("role", ""))] or [
                    p for p in cands if re.search(r"학생|대학원", str(p.get("dept", "")) + str(p.get("role", "")))
                ]
            cands = narrowed or cands
        if len(cands) > 1:
            talked = [p for p in cands if str(p.get("email", "")).lower() in known]
            if len(talked) == 1:
                cands = talked
        if len(cands) == 1:
            return cands[0], []
        return None, cands[:5]

    out: dict[str, list[dict[str, Any]]] = {}
    past: dict[str, dict[str, Any]] = {}
    now_term = current_term_key()
    current_rows: list[dict[str, Any]] = []
    for item in raw.values():
        if not isinstance(item, dict):
            continue
        label = str(item.get("label") or extract_course_label(str(item.get("course", ""))))
        meta = course_meta(str(item.get("course", "")))
        rows = []
        for s in item.get("staff") or []:
            name = str(s.get("name") or "").strip()
            role = str(s.get("role") or "")
            if not name:
                continue
            hit, maybe = find_email(name, role)
            rows.append({
                "role": role,
                "name": name,
                "title": meta["title"],
                "section": meta["section"],
                "term": meta["term"],
                "email": str(hit.get("email", "")) if hit else "",
                "dept": str(hit.get("dept", "")) if hit else "",
                # 동명이인이라 못 고른 경우: 화면에서 직접 고르게 후보를 준다
                "candidates": [{"email": str(p.get("email", "")), "dept": str(p.get("dept", ""))} for p in maybe],
            })
        if rows:
            # 교수 먼저, 그다음 조교
            rows.sort(key=lambda r: (r["role"] != "교수", r["name"]))
            if not meta["term"] or meta["term"] == now_term:
                out[label] = rows
                current_rows.extend(rows)
            elif meta["term"] > str((past.get(label) or {}).get("term", "")):
                # 지난 학기 교수·조교는 그 학기에만 맞다. 메일 꼬리표에는 쓰지 않고 과목 카드에서 학기와 함께만 보인다.
                past[label] = {"term": meta["term"], "termLabel": meta["termLabel"], "rows": rows}
    try:
        people = course_people_index(workspace, current_rows)
    except Exception as exc:
        print(f"[교수·조교] 메일 꼬리표를 만들지 못했습니다: {exc}")
        people = {"byEmail": {}}
    return {"ok": True, "term": now_term, "courses": out, "past": past, "people": people}


MAIL_ME_KEYS = ("name", "nameEn", "studentId", "dept", "flow")


def mail_me(workspace: UserWorkspace) -> dict[str, Any]:
    """메일에 쓰는 내 정보: 직접 적은 값(ai_profile.json) > LMS(lms_profile.json) > 조직도.

    AI 도우미를 꺼도 메일 쓰기 흐름(인사·자기소개·서명)은 쓰므로 AI 스위치와 상관없이 준다.
    설정 파일은 비밀값을 풀지 않으려고 read_config 대신 그대로 읽는다(학교 메일 주소만 필요).
    """
    import ai_cli
    import mail_flow

    manual = ai_cli.load_profile(workspace.root / "ai_profile.json")
    raw_config = read_json(workspace.config_path, {})
    school_email = str((raw_config or {}).get("SCHOOL_EMAIL") or "") if isinstance(raw_config, dict) else ""
    auto = mail_flow.auto_profile(workspace.root, directory_people(workspace), school_email)
    return {
        "ok": True,
        "manual": {k: manual.get(k, "") for k in MAIL_ME_KEYS},
        "auto": auto,
        "me": mail_flow.my_profile(manual, auto),
    }


def save_mail_me(workspace: UserWorkspace, payload: dict[str, Any]) -> dict[str, Any]:
    """설정 '메일에 쓰는 내 정보' 저장. 같은 파일의 AI 고르기·스위치 값은 그대로 둔다."""
    import ai_cli

    path = workspace.root / "ai_profile.json"
    current = ai_cli.load_profile(path)
    current.update({k: str(payload.get(k) or "").strip() for k in MAIL_ME_KEYS if k in payload})
    ai_cli.save_profile(path, current)
    return mail_me(workspace)


def ai_connections(workspace: UserWorkspace) -> dict[str, Any]:
    """설정 'AI 연결' 카드. 세 CLI 의 상태 명령을 한꺼번에 돌린다(하나가 1초쯤, 따로 돌리면 3초)."""
    from concurrent.futures import ThreadPoolExecutor

    import ai_cli

    ai_cli.available()  # 새로 깐 CLI 도 바로 보이게 찾은 길을 비운다
    with ThreadPoolExecutor(max_workers=3) as pool:
        items = list(pool.map(ai_cli.auth_status, ai_cli.PROVIDERS))
    return {"ok": True, "items": items, "profile": ai_cli.load_profile(workspace.root / "ai_profile.json")}


def mail_flow_for(workspace: UserWorkspace, payload: dict[str, Any]) -> dict[str, Any]:
    """메일 쓰기 흐름: 받는 사람 칸(첫 주소) → 인사·자기소개·마무리·서명 조각(한국어·영어)."""
    import mail_flow

    raw = str(payload.get("to") or "").split(",")[0]
    m = re.search(r"[\w.+-]+@[\w-]+(\.[\w-]+)+", raw)
    email = m.group(0).lower() if m else ""
    # 주소가 없는 글(받는 사람 칸에 이름을 치는 중)은 쓰지 않는다. 치는 동안 언어가 영어↔한국어로 바뀌었다
    typed = raw.split("<")[0].strip().strip('"') if "<" in raw and email else ""
    staff = get_course_staff(workspace).get("courses") or {}
    table = read_json(workspace.timetable_path, {})
    entries = table.get("entries") if isinstance(table, dict) and isinstance(table.get("entries"), list) else []
    me = mail_me(workspace)["me"]
    to = mail_flow.recipient(email, typed, staff, directory_people(workspace), entries)
    try:
        index = int(payload.get("courseIndex") or 0)
    except (TypeError, ValueError):
        index = 0
    return mail_flow.build(me, to, index)


# ===== 메일 쓰기 옆 창: AI 가 받는 사람·참조·제목·본문까지 (2026-11-09 사용자) =====
# 받는 사람 후보는 서버가 모은다: 이번 학기 내 과목 교수·조교 → 최근 주고받은 사람 → 부탁에 나온 이름·부서(조직도).
# 모델은 이 목록의 id 로만 고르고(지어낸 주소가 들어가지 않게), 서버가 id 를 주소로 바꾼다.
_AI_PARTICLE = re.compile(r"(에게서|에게|께서|께|한테|에서|하고|으로|이랑|랑|로|에|을|를|이|가|은|는|의|과|와|도|님)+$")
_AI_STOP = {"교수", "교수님", "조교", "조교님", "메일", "다음", "이번", "지난", "수업", "결석", "과제", "시험", "부탁", "문의",
            "질문", "연락", "보내", "보내줘", "써줘", "써", "학생", "학교", "오늘", "내일", "모레", "이메일", "참조", "제목"}


def _mail_ai_tokens(text: str) -> list[str]:
    out = []
    for raw in re.findall(r"[가-힣A-Za-z]{2,}", text or ""):
        word = _AI_PARTICLE.sub("", raw) if re.match(r"[가-힣]", raw) else raw
        if len(word) >= 2 and word not in _AI_STOP and word not in out:
            out.append(word)
    return out[:20]


def mail_ai_people(workspace: UserWorkspace, text: str = "") -> list[dict[str, Any]]:
    """[{id, name, email, role, course, dept, tag}] — 모델에 보이는 받는 사람 후보 (90명 안쪽)."""
    raw_config = read_json(workspace.config_path, {})
    mine = str((raw_config or {}).get("SCHOOL_EMAIL") or "").strip().lower() if isinstance(raw_config, dict) else ""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(email: Any, name: Any, role: Any = "", course: str = "", dept: Any = "", tag: str = "") -> None:
        email = str(email or "").strip().lower()
        if "@" not in email or email in seen or email == mine or len(out) >= 90:
            return
        seen.add(email)
        out.append({"id": f"p{len(out) + 1}", "email": email, "name": str(name or "").replace(",", " ").strip(),
                    "role": str(role or ""), "course": course, "dept": str(dept or ""), "tag": tag})

    staff = get_course_staff(workspace).get("courses") or {}
    for rows in staff.values():
        for r in rows or []:
            if r.get("email"):
                section = f"{r.get('section')}분반" if r.get("section") else ""
                add(r["email"], r.get("name"), r.get("role"), " ".join(x for x in (str(r.get("title") or ""), section) if x),
                    r.get("dept"), "내 과목")
    people = directory_people(workspace)
    by_email = {str(p.get("email", "")).lower(): p for p in people if p.get("email")}
    mail = mail_snapshot(workspace)  # 읽기만 한다
    recent: list[tuple[str, str, str]] = []
    others: list[tuple[str, str, str]] = []
    if isinstance(mail, dict):
        import email_reader

        for m in mail.get("emails") or []:
            if not isinstance(m, dict):
                continue
            if m.get("folder") == "sent":
                rows = [(str(m.get("date") or ""), addr, name) for name, addr in email_reader.mail_people(m)[:5]]
                recent += rows[:1]
                others += rows[1:]  # 단체 메일 몇 통이 자리를 다 차지하지 않게 뒤로 보낸다
            else:
                recent.append((str(m.get("date") or ""), str(m.get("fromEmail") or ""), str(m.get("fromName") or "")))
        recent.sort(key=lambda x: x[0], reverse=True)
        recent += sorted(others, key=lambda x: x[0], reverse=True)
        recent += [("", str(c.get("email") or ""), str(c.get("name") or "")) for c in mail.get("contacts") or [] if isinstance(c, dict)]
    count = 0
    for _, email, name in recent:
        if count >= 25:
            break
        email = email.strip().lower()
        if not email or email in seen or re.search(r"no-?reply|noreply|mailer-daemon", email):
            continue
        p = by_email.get(email) or {}
        add(email, p.get("name") or name, p.get("role") or "", "", p.get("dept") or "", "주고받은 메일")
        count += 1
    # 부탁에 나온 이름·부서: 이름은 딱 맞을 때만(학생도), 부서는 직원·특별계정·교원 쪽만 (학생 수천 명이 딸려 오지 않게)
    # 부서 낱말이면 그 부서 대표 주소(특별계정, 예: '학사팀')부터 — 담당자 개인보다 부서 메일로 보내는 게 맞을 때가 많다
    rank = {"특별계정": 0, "직원": 1, "교원": 2}
    hits = 0
    for word in _mail_ai_tokens(text):
        found = [
            p for p in people
            if str(p.get("name") or "") == word
            or (len(word) >= 3 and str(p.get("role") or "") in rank
                and (word in str(p.get("dept") or "") or word in str(p.get("name") or "")))
        ]
        found.sort(key=lambda p: (str(p.get("name") or "") != word, rank.get(str(p.get("role") or ""), 3)))
        for p in found[:6]:
            if hits >= 14:
                break
            before = len(out)
            add(p.get("email"), p.get("name"), p.get("role"), "", p.get("dept"), "조직도")
            hits += len(out) - before
    return out


def _mail_ai_timetable(workspace: UserWorkspace) -> str:
    table = read_json(workspace.timetable_path, {})
    entries = table.get("entries") if isinstance(table, dict) and isinstance(table.get("entries"), list) else []
    days = "월화수목금토일"
    groups: dict[str, dict[str, Any]] = {}
    for e in entries:
        if not isinstance(e, dict) or not e.get("title"):
            continue
        g = groups.setdefault(str(e["title"]), {"no": e.get("courseNo") or "", "prof": e.get("professor") or "", "times": []})
        try:
            day = days[int(e.get("day"))]
        except (TypeError, ValueError, IndexError):
            day = ""
        g["times"].append(f"{day} {e.get('start') or ''}-{e.get('end') or ''}".strip())
    lines = []
    for title, g in groups.items():
        no = f"({g['no']})" if g["no"] else ""
        prof = f" · {g['prof']}" if g["prof"] else ""
        lines.append(f"- {title}{no}{prof}: " + ", ".join(g["times"]))
    return "\n".join(lines)


def _mail_ai_deadlines(workspace: UserWorkspace) -> str:
    from datetime import timedelta, timezone

    now = datetime.now(timezone.utc)
    rows = []
    for item in get_deadlines(workspace).get("items") or []:
        if not isinstance(item, dict) or is_deadline_done(item):
            continue
        try:
            due = datetime.fromisoformat(str(item.get("due") or "").replace("Z", "+00:00"))
            if due.tzinfo is None:
                due = due.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if not (now - timedelta(days=3) <= due <= now + timedelta(days=35)):
            continue
        local = due.astimezone()
        course = str(item.get("courseLabel") or extract_course_label(str(item.get("course") or "")) or "")
        rows.append((due, f"- {item.get('name') or item.get('title') or ''} · {course} · 마감 {local.strftime('%Y-%m-%d %H:%M')}"))
    rows.sort(key=lambda x: x[0])
    return "\n".join(r for _, r in rows[:15])


def _mail_ai_address(person: dict[str, Any]) -> str:
    name = str(person.get("name") or "").replace(",", " ").replace("<", "").replace(">", "").strip()
    return f"{name} <{person['email']}>" if name else person["email"]


def _mail_ai_pick(ids: list[str], people: list[dict[str, Any]], allowed_text: str) -> list[dict[str, Any]]:
    """모델이 고른 id(또는 학생이 직접 적은 주소) → [{name, email, address}]."""
    by_id = {p["id"]: p for p in people}
    by_mail = {p["email"]: p for p in people}
    out: list[dict[str, Any]] = []
    for raw in ids:
        token = str(raw).strip().strip("<>").lower()
        p = by_id.get(str(raw).strip()) or by_mail.get(token)
        if not p and re.fullmatch(r"[\w.+-]+@[\w-]+(\.[\w-]+)+", token) and token in allowed_text.lower():
            p = {"name": "", "email": token}
        if p and all(x["email"] != p["email"] for x in out):
            out.append({"name": p.get("name") or "", "email": p["email"], "address": _mail_ai_address(p),
                        "role": p.get("role") or "", "course": p.get("course") or ""})
    return out


def _mail_ai_keep(res: dict[str, Any], people: list[dict[str, Any]], current: dict[str, Any],
                  said: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """모델이 정한 받는 사람·참조 → (받는 사람, 참조). 2026-12-23.

    모델의 목록을 그대로 따르되, 학생이나 답장이 넣은 참조가 말없이 빠지는 것만 막는다(전체 답장으로 채운 참조를 모델이
    빼먹어 사라졌다). 뺄 때는 모델이 remove 에 적는다. AI 가 앞서 넣은 사람(current.ai)은 지키지 않는다 — 과목을 바꾸면
    앞 과목 조교가 남았다. 규칙을 더 얹어 보니(원래 받는 사람 되살리기, 뺀 사람 막기) 1.12.71 보다 나빠지는 경우가 생겼다."""
    import email_reader

    def now(key: str) -> list[dict[str, Any]]:
        return [{"name": p["name"], "email": p["email"].lower(), "address": email_reader._chip(p["name"], p["email"]),
                 "role": "", "course": ""} for p in email_reader.read_people(str(current.get(key) or ""))]

    old_to, old_cc = now("to"), now("cc")
    allowed = " ".join([said, *(p["email"] for p in old_to + old_cc)])
    to = _mail_ai_pick(res.get("to") or [], people, allowed)
    cc = _mail_ai_pick(res.get("cc") or [], people, allowed)
    ids = {p["id"]: p["email"].lower() for p in people}
    gone: set[str] = set()
    for raw in res.get("remove") or []:
        token = str(raw).strip()
        if token.lower() in ("cc", "참조"):
            old_cc = []
            continue
        found = re.search(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", token)
        gone.add(ids.get(token) or (found.group(0).lower() if found else ""))
        gone |= {p["email"] for p in old_to + old_cc if p["name"] and p["name"].split("/")[0] == token.split("/")[0]}
    gone -= {p["email"] for p in to + cc}  # 모델이 고른 사람은 빼지 않는다
    placed = {str(e).strip().lower() for e in current.get("ai") or []}
    # 참조 이야기가 없거나(None) 아무도 정하지 않았으면 AI 가 넣었던 참조도 그대로 둔다
    silent = res.get("cc") is None or (not (to or cc) and res.get("to") is not None)
    if not to:
        left = [p for p in old_to if p["email"] not in gone]
        # 참조로 옮긴 사람은 뺀다. to 를 아예 안 적었는데 아무도 안 남으면 받는 사람까지 cc 에 섞어 적은 것이라 그대로 둔다
        to = [p for p in left if p["email"] not in {c["email"] for c in cc}] or (left if res.get("to") is None else [])
    before = {p["email"]: p for p in old_cc + old_to}

    def shaped(p: dict[str, Any]) -> dict[str, Any]:
        had = before.get(p["email"])  # 있던 사람은 칸에 적힌 모양 그대로 두고 역할·과목만 더한다
        return {**p, "address": had["address"]} if had and had["name"] else p

    picked = {p["email"]: p for p in cc}
    kept = [picked.get(p["email"], p) for p in old_cc
            if p["email"] in picked or (p["email"] not in gone and (silent or p["email"] not in placed))]
    out = {p["email"]: shaped(p) for p in kept + cc}
    return [shaped(p) for p in to], [p for email, p in out.items() if all(email != x["email"] for x in to)]


_MAIL_AI_ID = re.compile(r"\s*\(\s*p\d+(?:\s*[,·/]\s*p\d+)*\s*\)|(?<![A-Za-z0-9])p\d+(?![0-9])")


def _mail_ai_text(text: Any, limit: int = 300) -> str:
    """AI 가 쓴 한 줄(메모·질문·보기)에서 후보 id('(p1)', 'p2')를 뗀다. 실측: '담당 교수님(p1)께 보내며 … 김OO님(p2)'."""
    return re.sub(r"\s{2,}", " ", _MAIL_AI_ID.sub("", str(text or ""))).strip()[:limit]


def _mail_ai_ask(ask: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"q": _mail_ai_text(a.get("q")), "options": [_mail_ai_text(o, 160) for o in a.get("options") or []]}
            for a in ask if isinstance(a, dict)]


def _mail_ai_body(segs: list[dict[str, Any]], content: str, frame: dict[str, Any] | None = None, lang: str = "ko") -> str:
    """호칭 줄(mail_flow) + 인사·자기소개(AI) + 용건(AI) + 맺음(AI) + 서명(mail_flow, 끝인사 낱말만 AI) 으로 잇는다.

    2026-11-11 사용자: '인삿말, 끝말이 정형화해서 모든 것을 같게 하지 말고, 맥락과 대상과 본문의 내용에 맞게'.
    호칭(받는 사람 이름·직함)과 서명(내 이름·학번)은 틀리면 안 되는 사실이라 mail_flow 가 쓰고, 그 사이는 모델이 용건에
    맞게 고른다. frame 에 없는 칸은 mail_flow 의 기본 꼴을 쓴다(모델이 칸을 빠뜨리거나 격식에 어긋났을 때)."""
    frame = frame or {}
    by = {s["kind"]: s.get("text") or "" for s in segs}
    greeting = by.get("greeting", "")
    # 한국어 조각은 '김민수 교수님께,\n안녕하십니까.' — 첫 줄이 호칭이고 나머지가 인사. 호칭 없이 '안녕하십니까.' 만일 때도 있다
    if lang == "ko":
        head, _, rest = greeting.partition("\n")
        address, hello = (head, rest) if re.search(r"께\s*,?$", head) else ("", greeting)
    else:
        address, hello = greeting, ""
    hello = frame.get("hello", hello)
    intro = frame.get("intro", by.get("intro", ""))
    closing = frame.get("closing", by.get("closing", ""))
    sign = by.get("signoff", "")
    word = frame.get("signoff") or ""
    if sign and word:
        if lang == "ko" and word in ("올림", "드림"):
            sign = re.sub(r"(올림|드림)(?=\n|$)", word, sign, count=1)
        elif lang == "en" and not re.search(r"[가-힣]", word):
            first, sep, rest = sign.partition("\n")
            if re.match(r"^(sincerely|best regards|kind regards|regards|best wishes|respectfully|yours)\b", first, re.I):
                sign = word + sep + rest
    # 한국어는 호칭 줄 바로 다음 줄에 인사('김민수 교수님께,\n교수님, 안녕하십니까.'), 영어는 호칭 뒤 빈 줄
    opening = "\n".join(x for x in (address, hello.strip()) if x) if lang == "ko" else address
    parts = [x for x in (opening, (hello.strip() if lang != "ko" else ""), intro.strip(), content.strip(), closing.strip(), sign) if x]
    return "\n\n".join(parts)


_SUBJECT_JUNK = re.compile("[\U0001F300-\U0001FAFF☀-➿]|[ㅠㅜㅎㅋ]+|[!~]+")


def _mail_ai_subject(subject: str, current: str, lang: str, me: dict[str, Any], course: dict[str, Any] | None) -> str:
    """AI 가 지은 제목을 격식 꼴로 맞춘다 (2026-11-11 사용자: '제목 형식을 규칙처럼 지켜지게').

    꼴은 사용자가 준 '대학생을 위한 이메일 작성법'(2026-11-11)을 따른다 — 한국어 '[과목명 분반] 용건_학번 이름',
    영어 '용건 – 과목 코드 (Section 분반)'(영어 제목에는 이름을 넣지 않는다).
    - 답장(지금 제목이 'Re:')은 제목을 바꾸지 않는다.
    - 이모티콘·ㅠ·느낌표·물결을 뗀다.
    - 과목 일인데 과목 표시가 빠졌으면 붙이고, 한국어 제목 끝의 '_학번 이름' 이 빠졌으면 붙인다(이름이나 학번이 이미
      있으면 둔다 — 연구실 문의의 '_기초학부 1학년 홍길동' 같은 꼴). 모델이 자주 잊는 부분이라 코드로 지킨다."""
    if re.match(r"\s*(re|fwd?)\s*:", current or "", re.I):
        return current.strip()
    text = re.sub(r"\s{2,}", " ", _SUBJECT_JUNK.sub("", subject or "")).strip(" ?.")
    if not text:
        return current.strip()
    sec = str((course or {}).get("section") or "").strip()
    if lang == "en":
        code = str((course or {}).get("courseNo") or "").strip()
        if course and code and code.replace(" ", "").lower() not in text.replace(" ", "").lower():
            text = f"{text} – {code}" + (f" (Section {sec})" if sec else "")
        return text[:200]
    if course and not text.startswith("["):
        title = str(course.get("title") or "").strip()
        tag = f"[{title} {sec}분반]" if title and sec else (f"[{title}]" if title else "")
        text = f"{tag} {text}".strip()
    sid = str(me.get("studentId") or "").strip()
    name = str(me.get("name") or "").strip()
    if sid and sid not in text and not (name and name in text):
        text = f"{text}_{sid} {name}".rstrip()
    return text[:200]


def mail_ai_compose(workspace: UserWorkspace, payload: dict[str, Any], provider: str | None, model: str) -> dict[str, Any]:
    """옆 창의 첫 부탁(과 되물은 답) → {ask[]} 또는 {mail: {to[], cc[], subject, body, lang}}.

    본문은 '호칭(mail_flow) + 인사·자기소개·용건·맺음(AI, 받는 사람과 용건에 맞게) + 서명(mail_flow)' — _mail_ai_body."""
    import ai_cli
    import mail_flow

    request = str(payload.get("request") or "").strip()
    if not request:
        raise ValueError("무엇을 보낼지 한 줄 적어 주세요.")
    answers = [a for a in payload.get("answers") or [] if isinstance(a, dict)][:9]
    current = payload.get("current") if isinstance(payload.get("current"), dict) else {}
    answer_text = " ".join(str(a.get("a") or "") for a in answers)
    people = mail_ai_people(workspace, f"{request} {answer_text}")
    me = mail_me(workspace)["me"]
    extra = {
        "timetable": _mail_ai_timetable(workspace),
        "deadlines": _mail_ai_deadlines(workspace),
        "current": {"to": str(current.get("to") or "")[:4000], "cc": str(current.get("cc") or "")[:4000],
                    "subject": str(current.get("subject") or "")[:500],
                    "body": str(current.get("body") or "")[:3000],  # 학생이 본문에 이미 쓴 글
                    "dropped": ", ".join(str(e) for e in current.get("dropped") or [])[:1000]},  # 되묻는 동안 칸에서 뺀 사람
        "quote": str(payload.get("quote") or "")[:4000],
    }
    # 두 번째로 묻고 나면 더 묻지 않는다(학생이 질문만 받다 끝나지 않게)
    force = bool(payload.get("force")) or int(payload.get("round") or 0) >= 2
    res = ai_cli.compose_mail(request, answers, people, me, extra, force, provider, model)
    to, cc = _mail_ai_keep(res, people, current, f"{request} {answer_text}")
    meta = {"engine": res.get("modelLabel") or ai_cli.LABELS.get(res.get("provider"), ""), "seconds": res.get("seconds")}
    if res.get("ask"):
        return {"ok": True, "ask": _mail_ai_ask(res["ask"]), "to": to, "cc": cc, **meta}
    staff = get_course_staff(workspace).get("courses") or {}
    table = read_json(workspace.timetable_path, {})
    entries = table.get("entries") if isinstance(table, dict) and isinstance(table.get("entries"), list) else []
    first = to[0] if to else {"email": "", "name": ""}
    who = mail_flow.recipient(first["email"], first.get("name") or "", staff, directory_people(workspace), entries)
    want = re.sub(r"\s+", "", res.get("course") or "")
    index = 0
    for i, c in enumerate(who.get("courses") or []):
        title = re.sub(r"\s+", "", str(c.get("title") or ""))
        if want and title and (want in title or title in want):
            index = i
            break
    lang = res.get("lang") or ("en" if who.get("foreign") else "ko")
    segs = mail_flow.segments(me, who, index).get(lang) or []
    frame = {k: res[k] for k in ("hello", "intro", "closing", "signoff") if isinstance(res.get(k), str)}
    body = _mail_ai_body(segs, res.get("content") or "", frame, lang)
    course = (who.get("courses") or [None])[index] if want and who.get("courses") else None
    subject = _mail_ai_subject(res.get("subject") or "", str(current.get("subject") or ""), lang, me, course)
    return {
        "ok": True,
        "mail": {"to": to, "cc": cc, "subject": subject, "body": body, "lang": lang, "courseIndex": index},
        "note": _mail_ai_text(res.get("note")),
        **meta,
    }


def mail_ai_revise(workspace: UserWorkspace, payload: dict[str, Any], provider: str | None, model: str) -> dict[str, Any]:
    """다 쓴 메일 고치기 — 옆 창의 이어지는 말, 본문의 '/ai 지시'(⟦여기⟧ 자리)."""
    import ai_cli

    instruction = str(payload.get("instruction") or "").strip()
    if not instruction:
        raise ValueError("어떻게 고칠지 적어 주세요.")
    mail = {k: str(payload.get(k) or "") for k in ("to", "cc", "subject", "body")}
    mail["quote"] = str(payload.get("quote") or "")[:4000]  # 답장하는 원문(참고만)
    people = mail_ai_people(workspace, instruction)
    res = ai_cli.revise_mail(instruction, mail, people, provider, model, allow_ask=not payload.get("noAsk"))
    meta = {"engine": res.get("modelLabel") or ai_cli.LABELS.get(res.get("provider"), ""), "seconds": res.get("seconds")}
    if res.get("ask"):
        return {"ok": True, "ask": _mail_ai_ask(res["ask"]), **meta}
    out: dict[str, Any] = {k: res[k] for k in ("body", "insert", "subject") if k in res}
    if "subject" in out:
        # 답장 제목('Re: …')은 그대로 두고, 새 제목은 이모티콘·느낌표만 뗀다(과목·학번 꼴은 처음 쓸 때 맞췄다)
        if re.match(r"\s*(re|fwd?)\s*:", mail["subject"], re.I) and not re.search(r"제목", instruction):
            out.pop("subject")
        else:
            out["subject"] = re.sub(r"\s{2,}", " ", _SUBJECT_JUNK.sub("", out["subject"])).strip() or mail["subject"]
    # 받는 사람을 바꾸라는 지시일 때만. to 없이 온 cc: [] 는 '참조를 비우라' 는 답이고, 둘 다 빈 목록이면 할 말이 없는 것이다
    if any(res.get(k) for k in ("to", "cc", "remove")) or (res.get("cc") is not None and res.get("to") is None):
        out["to"], out["cc"] = _mail_ai_keep(res, people, {**mail, "ai": payload.get("ai")}, instruction)
    return {"ok": True, "mail": out, "note": _mail_ai_text(res.get("note")), **meta}


def import_directory(workspace: UserWorkspace, people: list[dict[str, Any]]) -> dict[str, Any]:
    import directory

    if not isinstance(people, list) or not people:
        raise ValueError("가져올 사람 목록이 비어 있습니다.")
    return directory.save_directory(workspace.directory_path, people)


def get_course_catalog(
    workspace: UserWorkspace, year_term: str, undergraduate: bool, refresh: bool = False
) -> dict[str, Any]:
    """개설과목 목록.

    수강신청이 끝나면 학기 내내 그대로다. 캐시 → 씨앗 → 새로 받기 순서로 본다.
    """
    import timetable_import

    key = f"{year_term or 'auto'}|{'under' if undergraduate else 'grad'}"
    cache = read_json(workspace.catalog_path, {}) or {}
    entry = cache.get(key) if isinstance(cache, dict) else None
    if entry and not refresh:
        try:
            fetched = datetime.fromisoformat(entry.get("fetchedAt", ""))
            if (datetime.now() - fetched).total_seconds() < CATALOG_TTL:
                return {"cached": True, **{k: v for k, v in entry.items() if k != "fetchedAt"}}
        except ValueError:
            pass

    if not entry and (not refresh or demo_mode.active()):
        # 'auto' 로 들어오면 씨앗은 실제 학기 코드로 저장돼 있으니 그쪽으로 맞춰 찾는다
        term = year_term or timetable_import.current_term_value()
        seeded = (read_seed("seed_course_catalog.json").get("terms") or {}).get(
            f"{term}|{'under' if undergraduate else 'grad'}"
        )
        if seeded and seeded.get("courses"):
            return {**seeded, "seeded": True}
    if demo_mode.active():
        # 체험 중: 앱에 들어 있는 씨앗(공개 개설강좌)만 보여 주고 학교 서버에는 묻지 않는다
        return {"ok": False, "courses": [], "message": demo_mode.BLOCK_MESSAGE}

    result = timetable_import.fetch_dgist_catalog(
        year_term=year_term, undergraduate=undergraduate
    )
    if result.get("ok") and result.get("courses"):
        if not isinstance(cache, dict):
            cache = {}
        cache[key] = {**result, "fetchedAt": datetime.now().isoformat(timespec="seconds")}
        atomic_write_text(workspace.catalog_path, 
            json.dumps(cache, ensure_ascii=False), encoding="utf-8"
        )
    elif entry:
        # 새로 못 받으면 지난 것이라도 보여 준다
        return {"cached": True, "stale": True, **{k: v for k, v in entry.items() if k != "fetchedAt"}}
    return result


def _restart_process() -> None:
    """같은 명령으로 프로세스를 새로 띄우고 자신은 끝낸다.

    응답이 먼저 나가도록 잠깐 기다린 뒤 실행한다.
    """
    import subprocess
    import sys
    import time as _time

    _time.sleep(0.8)
    try:
        entry = PROJECT_ROOT / "app.py"
        args = [sys.executable, str(entry)] if entry.exists() else [sys.executable, *sys.argv]
        if sys.platform.startswith("linux") and getattr(sys, "frozen", False):
            # AppImage: 안쪽 실행 파일은 이 프로세스가 끝나면 마운트와 함께 사라진다. .AppImage 파일을 다시 켠다
            import linux_support

            if linux_support.appimage_path():
                args = [linux_support.appimage_path()]
        creation = 0
        if os.name == "nt":
            # 콘솔 창이 새로 뜨지 않게
            creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.Popen(args, cwd=str(PROJECT_ROOT), close_fds=True, creationflags=creation)
    except Exception:
        pass
    os._exit(0)


def get_notices(workspace: UserWorkspace, refresh: bool = False) -> dict[str, Any]:
    """학교 공지. 로그인 없이 볼 수 있는 게시판만 모은다.

    자주 새로고침하면 학교 서버에 부담이라 1시간 캐시를 둔다.
    """
    import notice_board

    cache = read_json(workspace.notices_path, {}) or {}
    if demo_mode.active():
        items = cache.get("items", []) if isinstance(cache, dict) else []
        return {"ok": True, "cached": True, "items": items, "count": len(items)}
    if not refresh and isinstance(cache, dict) and cache.get("items"):
        try:
            fetched = datetime.fromisoformat(cache.get("fetchedAt", ""))
            if (datetime.now() - fetched).total_seconds() < 3600:
                return {"ok": True, "cached": True, **{k: v for k, v in cache.items() if k != "fetchedAt"}}
        except ValueError:
            pass

    result = notice_board.fetch_all()
    if not result.get("ok"):
        # 새로 못 받으면 지난 것이라도 보여 준다
        if isinstance(cache, dict) and cache.get("items"):
            return {"ok": True, "cached": True, "stale": True,
                    **{k: v for k, v in cache.items() if k != "fetchedAt"}}
        return result

    atomic_write_text(workspace.notices_path, 
        json.dumps({**result, "fetchedAt": datetime.now().isoformat(timespec="seconds")},
                   ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return result


def get_my_events(workspace: UserWorkspace, strict: bool = False) -> dict[str, Any]:
    """사용자가 캘린더에서 직접 만든 일정 목록. strict=True 는 고쳐 쓰려고 읽을 때(load_user_data)."""
    data = load_user_data(workspace.my_events_path, []) if strict else read_json(workspace.my_events_path, [])
    items = data if isinstance(data, list) else []
    cleaned = []
    for item in items:
        if isinstance(item, dict) and item.get("id") and item.get("date"):
            cleaned.append(item)
    return {"events": cleaned}


def search_place(query: str) -> dict[str, Any]:
    """장소 이름으로 좌표를 찾는다 (OpenStreetMap Nominatim).

    구글 지도 JavaScript API 는 OAuth 가 아니라 결제가 연결된 API 키를 요구한다.
    캘린더용 OAuth 자격증명으로는 지도를 띄울 수 없어, 키 없이 쓸 수 있는
    OpenStreetMap 검색으로 좌표를 얻고 링크만 구글 지도로 연다.
    """
    query = (query or "").strip()
    if len(query) < 2:
        return {"ok": True, "places": []}

    url = "https://nominatim.openstreetmap.org/search?" + urlencode(
        {"q": query, "format": "jsonv2", "limit": "6", "accept-language": "ko"}
    )
    req = urllib.request.Request(
        url,
        headers={
            # Nominatim 은 신원을 밝히지 않으면 막는다
            "User-Agent": "daling-dgist-autosaver/1.0 (personal student app)",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=12) as resp:
        rows = json.loads(resp.read().decode("utf-8", "ignore"))

    places = []
    for row in rows:
        name = row.get("display_name") or ""
        places.append(
            {
                "name": name.split(",")[0].strip(),
                "address": name,
                "lat": float(row.get("lat", 0) or 0),
                "lon": float(row.get("lon", 0) or 0),
            }
        )
    return {"ok": True, "places": places}


def save_my_event(workspace: UserWorkspace, payload: dict[str, Any]) -> dict[str, Any]:
    """일정 추가 또는 수정 (id가 있으면 수정)."""
    title = str(payload.get("title", "")).strip()
    date = str(payload.get("date", "")).strip()
    if not title:
        raise ValueError("일정 제목을 입력해 주세요.")
    if not date:
        raise ValueError("날짜를 선택해 주세요.")

    with user_data_lock(workspace.my_events_path):  # 읽기~쓰기 한 줄로: 0.01초 안에 두 저장이 겹치면 하나가 사라졌다
        return _save_my_event(workspace, payload, title, date)


def _save_my_event(workspace: UserWorkspace, payload: dict[str, Any], title: str, date: str) -> dict[str, Any]:
    events = get_my_events(workspace, strict=True)["events"]
    event_id = str(payload.get("id", "")).strip()
    # 반복 규칙. 화면에서 펼쳐 그리므로 여기서는 규칙만 적어 둔다.
    repeat = str(payload.get("repeat", "")).strip()
    if repeat not in ("", "none", "daily", "weekly", "biweekly", "monthly", "yearly"):
        repeat = ""
    if repeat == "none":
        repeat = ""

    entry = {
        "id": event_id or f"my-{secrets.token_hex(6)}",
        "title": title[:200],
        "date": date,                                   # YYYY-MM-DD (시작일)
        "time": str(payload.get("time", "")).strip(),   # HH:MM (빈 값이면 종일)
        "endTime": str(payload.get("endTime", "")).strip(),
        # 여러 날에 걸친 일정이면 마지막 날. 비어 있으면 하루짜리.
        "endDate": str(payload.get("endDate", "")).strip(),
        "repeat": repeat,
        # 반복을 언제까지 할지. 비어 있으면 1년치만 펼친다.
        "repeatUntil": str(payload.get("repeatUntil", "")).strip(),
        "location": str(payload.get("location", "")).strip()[:200],
        "note": str(payload.get("note", "")).strip()[:500],
        "updatedAt": now_iso(),
    }
    # 창고 '밥 주는 행사' 에서 넣은 일정이면 그 행사 id. 캘린더에서 고쳐도 잃지 않게 예전 값을 이어받는다
    old = next((e for e in events if event_id and e.get("id") == event_id), {})
    meal_key = str(payload.get("mealKey") or old.get("mealKey") or "").strip()
    if meal_key:
        entry["mealKey"] = meal_key[:40]
    if event_id:
        events = [entry if e.get("id") == event_id else e for e in events]
    else:
        events.append(entry)

    save_user_data(workspace.my_events_path, events)  # 깨진 파일은 남긴 뒤 쓴다(2차 확인 4)
    return {"ok": True, "event": entry, "events": events}


def delete_my_event(workspace: UserWorkspace, event_id: str) -> dict[str, Any]:
    with user_data_lock(workspace.my_events_path):
        events = get_my_events(workspace, strict=True)["events"]
        remaining = [e for e in events if e.get("id") != event_id]
        save_user_data(workspace.my_events_path, remaining)
    return {"ok": True, "removed": len(events) - len(remaining), "events": remaining}


def _clean_hidden(value: Any) -> list[str]:
    """숨긴(목록에서 제거한) 과목 라벨 목록을 정규화한다."""
    if not isinstance(value, list):
        return []
    return sorted({str(name) for name in value if str(name).strip()})


def get_upload_selection(workspace: UserWorkspace) -> dict[str, Any]:
    data = read_json(workspace.upload_selection_path, {})
    courses = data.get("courses") if isinstance(data, dict) else None
    hidden = data.get("hidden") if isinstance(data, dict) else None
    return {
        "courses": courses if isinstance(courses, dict) else {},
        "hidden": _clean_hidden(hidden),
        "hiddenDeadlines": _clean_hidden(
            data.get("hiddenDeadlines") if isinstance(data, dict) else None
        ),
        # 자료 목록에서만 뺀 파일 (실제 파일은 그대로 둔다)
        "hiddenFiles": _clean_hidden(
            data.get("hiddenFiles") if isinstance(data, dict) else None
        ),
    }


def save_upload_selection(workspace: UserWorkspace, payload: dict[str, Any]) -> dict[str, Any]:
    courses = payload.get("courses")
    if not isinstance(courses, dict):
        courses = {}
    cleaned = {str(name): bool(enabled) for name, enabled in courses.items()}
    hidden = _clean_hidden(payload.get("hidden"))
    hidden_deadlines = _clean_hidden(payload.get("hiddenDeadlines"))
    hidden_files = _clean_hidden(payload.get("hiddenFiles"))
    record = {
        "courses": cleaned,
        "hidden": hidden,
        "hiddenDeadlines": hidden_deadlines,
        "hiddenFiles": hidden_files,
    }
    workspace.root.mkdir(parents=True, exist_ok=True)
    atomic_write_text(workspace.upload_selection_path, 
        json.dumps(record, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return record


def get_status(workspace: UserWorkspace, base_url: str | None = None) -> dict[str, Any]:
    config = read_config(workspace)
    files = get_files(workspace)
    google_oauth = get_google_oauth_status(workspace, base_url)
    courses = sorted({item["courseLabel"] for item in files})
    downloaded_log = read_json(workspace.downloaded_files_log, [])
    download_path = get_download_path(workspace, config)
    # '로컬 저장된 강의자료' 수.
    # 예전에는 다운로드 폴더의 파일을 전부 셌는데, 이 경로가 사용자의 개인
    # Downloads 폴더로 잡혀 있으면 앱과 무관한 개인 파일까지 포함돼
    # 실제 자료 목록(1개)과 화면 표시(54개)가 어긋났다.
    # 앱이 받은 자료 중 실제로 있는 것만 센다.
    downloaded_files = [item for item in files if item["status"] == "local"]

    required_config = {
        "lms": bool(config.get("LMS_ID") and config.get("LMS_PASSWORD")),
        "gemini": bool(config.get("GEMINI_API_KEY")),
        "drive": bool(google_oauth["tokenUsable"]),
        "gmail": bool(config.get("EMAIL_ADDRESS") and config.get("EMAIL_PASSWORD")),
    }

    with task_lock:
        task_state = task_states.setdefault(workspace.user_id, default_task_state())
        running = bool(task_state["running"])
        task_kind = task_state["kind"]

    deadlines = get_deadlines(workspace)
    course_state = get_course_state(workspace)

    return {
        "deadlines": {
            "updatedAt": deadlines.get("updatedAt"),
            "total": len(deadlines.get("items", [])),
            **deadline_counts(deadlines),
        },
        "courseChange": {
            "pending": course_state["pending"],
            "added": course_state["added"],
            "removed": course_state["removed"],
        },
        "mode": "multi-user" if MULTI_USER_MODE else "single-user",
        "workspaceId": workspace.user_id,
        "workspacePath": str(workspace.root),
        "configExists": workspace.config_path.exists() or (not MULTI_USER_MODE and CONFIG_PATH.exists()),
        "configPath": str(workspace.config_path),
        "downloadPath": str(download_path),
        "downloadPathExists": download_path.exists(),
        "credentialsPath": str(DRIVE_CREDENTIALS_PATH),
        "credentialsExists": google_credentials_available(),
        "tokenExists": workspace.token_path.exists(),
        "googleOAuth": google_oauth,
        # 마지막 동기화의 Drive 올리기 결과(main._save_drive_status): 실패 수와 까닭을 상단 Drive 불빛에 보인다
        "driveResult": read_json(workspace.root / "drive_status.json", None),
        "scheduleTime": config.get("SCHEDULE_TIME", "08:00"),
        "counts": {
            "files": len(files),
            "courses": len(courses),
            "downloadedLog": len(downloaded_log) if isinstance(downloaded_log, list) else 0,
            "localFiles": len(downloaded_files),
            "missing": len([item for item in files if item["status"] == "missing"]),
        },
        "courses": courses,
        "requiredConfig": required_config,
        "task": {
            "running": running,
            "kind": task_kind,
        },
        # 체험 모드: 공유 웹사이트 모드에서는 쓰지 않는다(사용자마다 폴더가 따로라 바꿔 끼울 수 없다)
        "demo": {**demo_mode.status(), "available": not MULTI_USER_MODE},
    }


def safe_public_config(workspace: UserWorkspace) -> dict[str, Any]:
    config = read_config(workspace)
    return {
        "lmsId": config.get("LMS_ID", ""),
        "emailAddress": config.get("EMAIL_ADDRESS", ""),
        "emailTo": config.get("EMAIL_TO", config.get("EMAIL_ADDRESS", "")),
        "downloadPath": config.get("DOWNLOAD_PATH", str(workspace.default_download_path)),
        "scheduleTime": config.get("SCHEDULE_TIME", "08:00"),
        "lmsUrl": config.get("LMS_URL", "https://lms.dgist.ac.kr"),
        "loginUrl": config.get(
            "LOGIN_URL",
            "https://saml.dgist.ac.kr/authentication/idpw/idPwLogin.html?agentId=-100000&useOauth=0",
        ),
        "schoolEmail": config.get("SCHOOL_EMAIL", ""),
        "schoolImapHost": config.get("SCHOOL_IMAP_HOST", "mail.dgist.ac.kr"),
        "autoEmailMinutes": auto_minutes(config)["emails"],
        "mailKeepDays": int(config.get("MAIL_KEEP_DAYS", 21) or 21),
        "mailKeepMax": int(config.get("MAIL_KEEP_MAX", 60) or 60),
        "autoDeadlineMinutes": auto_minutes(config)["deadlines"],
        "autoSyncMinutes": auto_minutes(config)["sync"],
        "gcalSyncEnabled": bool(config.get("GCAL_SYNC_ENABLED", False)),
        "gcalCalendarName": config.get("GCAL_CALENDAR_NAME", "DGIST 메일 일정"),
        "interests": config.get("EMAIL_INTERESTS", "전공 탐색, 취업, 음악, 세미나"),
        "interestTags": config.get("EMAIL_INTEREST_TAGS", []),
        "interestsCustom": config.get("EMAIL_INTERESTS_CUSTOM", ""),
        "hidePastEmails": bool(config.get("EMAIL_HIDE_PAST", False)),
        "notifyDeadlines": config.get("NOTIFY_DEADLINES", True) is not False,
        "notifyNewFiles": config.get("NOTIFY_NEW_FILES", True) is not False,
        "autoCopyAuthCode": config.get("AUTO_COPY_AUTH_CODE", True) is not False,
        "localSavePath": config.get("LOCAL_SAVE_PATH", ""),
        "autoLocalSave": local_autosave_mode(config),
        "localSaveFolder": str(get_local_save_dir(workspace)),
        "driveUpload": config.get("AUTO_DRIVE_UPLOAD", True) is not False,
        "saveScope": save_scope(config),
        "folderLayout": normalize_layout(config.get("FOLDER_LAYOUT")),
        "clouds": cloud_targets(config),
        "driveFolderName": drive_root_folder_name(),
        "hasLmsPassword": bool(config.get("LMS_PASSWORD")),
        "hasGeminiKey": bool(config.get("GEMINI_API_KEY")),
        "hasDgistApiKey": bool(config.get("DGIST_API_KEY")),
        "hasEmailPassword": bool(config.get("EMAIL_PASSWORD")),
        "hasSchoolEmailPassword": bool(config.get("SCHOOL_EMAIL_PASSWORD")),
    }


def append_log(user_id: str, line: str) -> None:
    with task_lock:
        task_state = task_states.setdefault(user_id, default_task_state())
        task_state["logs"].append(line.rstrip())
        task_state["logs"] = task_state["logs"][-500:]


def _mail_in_process(workspace: UserWorkspace) -> bool:
    """메일 새로고침을 이 서버 안에서 돌려도 되는지.

    작업 프로세스(Daling.exe --autosaver-job emails)를 띄우는 데만 약 1초가 들었다(2026-10-21 실측: 작업 3.9초 중
    메일 서버와 주고받기 2.7초). 메일은 브라우저도 안 띄우고 IMAP 만 쓰니 서버 안 스레드로 충분하다.
    다만 email_reader 는 모듈 전역(계정·저장 파일)을 쓰므로, 이 서버가 보는 데이터·설정 파일과 같은
    사람일 때(혼자 쓰는 앱)만. 여러 사람이 쓰는 웹 모드는 예전처럼 프로세스를 따로 띄운다.
    """
    if MULTI_USER_MODE:
        return False
    try:
        import runtime_config

        return (
            Path(workspace.root).resolve() == Path(runtime_config.AUTOSAVER_DATA_ROOT).resolve()
            and Path(workspace.config_path).resolve() == Path(runtime_config.CONFIG_JSON_PATH).resolve()
        )
    except Exception:
        return False


def _run_emails_here(key: str) -> int:
    """메일 새로고침을 이 스레드에서 돌린다. email_reader 가 print 로 남기는 진행 상황은 이 작업의 로그로.

    print 를 email_reader 모듈 안에서만 바꿔 끼운다. 다른 스레드(메일 보내기 등)가 같은 모듈을 부르면
    그쪽 출력은 원래 print 로 간다.
    """
    import builtins
    import traceback

    import email_reader

    me = threading.current_thread()

    def log(*args, sep=" ", end="\n", file=None, flush=False):
        if threading.current_thread() is me and file in (None, sys.stdout, sys.stderr):
            append_log(key, sep.join(str(a) for a in args))
        else:
            builtins.print(*args, sep=sep, end=end, file=file, flush=flush)

    email_reader.print = log
    try:
        days, max_count = email_reader.reload_settings()
        email_reader.refresh_emails(days, max_count)
        return 0
    except Exception as exc:
        # '로그인에 실패' 가 있으면 run_process 가 자동 재시도를 멈춘다. 오류 추적 전체는 남기지 않는다:
        # 소스 줄 '(서버: {reply})' 이 먼저 걸려 이유가 '{reply}' 로 적혔다(2026-10-21 실측). 실제 말과 위치만.
        frame = traceback.extract_tb(exc.__traceback__)[-1:] or [None]
        where = f" ({Path(frame[0].filename).name}:{frame[0].lineno})" if frame[0] else ""
        append_log(key, f"작업이 실패했습니다: {str(exc) or type(exc).__name__}{where}")
        return 1
    finally:
        email_reader.close_active()
        try:
            del email_reader.print
        except AttributeError:
            pass


def _secret_handover(workspace: UserWorkspace) -> str | None:
    """작업 프로세스에 표준 입력으로 넘길 비밀 값(JSON 한 줄). 맥·리눅스만 (Windows 는 DPAPI 라 묻는 창이 없다).

    본체가 저장소(키체인·키링)를 읽고(한 번 읽으면 기억한다) 작업은 저장소를 열지 않는다 — runtime_config._HANDED_SECRETS.
    """
    if not secret_store.supported():
        return None
    raw = read_json(workspace.config_path, {})
    handed: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for key in SECRET_KEYS:
        value = raw.get(key) if isinstance(raw, dict) else None
        if secret_store.is_marker(value):
            handed[key] = dpapi_unprotect(value)
            if not handed[key]:
                errors[key] = secret_store.last_error() or "까닭을 알 수 없음"
    if errors:
        # 못 읽은 까닭도 넘긴다: 작업이 '로그인 실패' 대신 '키체인을 못 읽음' 을 말하게 (runtime_config._HANDED_ERRORS)
        handed["_secret_errors"] = errors
    return json.dumps(handed, ensure_ascii=False) + "\n"


# 맥: 켤 때 조용히 못 읽어 키체인 허락을 기다리는 동안의 안내 (건강 알림·작업 시작·메일 새로고침이 같이 쓴다).
# 창이 떠 있는 동안에는 이 프로세스의 키체인 호출이 막혀(2026-10-22 CI) 다시 저장으로는 못 푼다. 껐다 켜면 창이 뜬 뒤 다시 묻는다
KEYCHAIN_WAIT_MESSAGE = "키체인 창에 맥 로그인 암호를 넣고 '항상 허용'을 눌러 주세요. 창이 안 보이면 Daling 을 껐다 켜 주세요. 그때까지 LMS·메일 동기화를 멈춰요."


SECRET_LABELS = {
    "LMS_PASSWORD": "LMS 비밀번호",
    "SCHOOL_EMAIL_PASSWORD": "학교 메일 비밀번호",
    "EMAIL_PASSWORD": "알림 메일 비밀번호",
    "GEMINI_API_KEY": "Gemini 키",
    "DGIST_API_KEY": "공공데이터 키",
}


def secret_read_problems(workspace: UserWorkspace) -> dict[str, str]:
    """맥·리눅스: 설정에 표시는 있는데 저장소에서 값을 못 꺼낸 비밀 설정 {키: 까닭}. Windows 는 늘 빈 dict.

    한 번 읽은 값은 mac_keychain 이 기억하므로 건강 확인(12초마다)에서 불러도 키체인을 다시 열지 않는다.
    """
    if not secret_store.supported():
        return {}
    raw = read_json(workspace.config_path, {})
    out: dict[str, str] = {}
    for key in SECRET_KEYS:
        value = raw.get(key) if isinstance(raw, dict) else None
        if secret_store.is_marker(value) and not secret_store.unprotect(value):
            out[key] = secret_store.last_error() or "까닭을 알 수 없음"
    return out


def run_process(workspace: UserWorkspace, kind: str, *args: Any, **kwargs: Any) -> None:
    """작업 하나를 끝까지. 뒷정리(폴더 정리·내 컴퓨터 저장)까지 끝나야 finishing 을 내린다.

    성공 시각은 뒷정리 뒤에 적힌다(실측 8초). 그 사이 '안 돌고 있음 + 성공 시각은 옛것' 이라, 30초마다 보는 자동 실행이
    방금 끝난 동기화를 한 번 더 돌릴 수 있었다(2026-12-15). start_task 가 finishing 동안 자동 실행을 받지 않는다.
    """
    try:
        _run_process(workspace, kind, *args, **kwargs)
    finally:
        with task_lock:
            task_states.setdefault(task_key(workspace.user_id, kind), default_task_state())["finishing"] = False


def _run_process(workspace: UserWorkspace, kind: str, command: list[str] | None, extra_env: dict[str, str] | None = None, auto: bool = False) -> None:
    key = task_key(workspace.user_id, kind)
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["AUTOSAVER_DATA_ROOT"] = str(workspace.root)
    env["AUTOSAVER_CONFIG_PATH"] = str(workspace.config_path)
    env["AUTOSAVER_GOOGLE_CLIENT_SECRETS"] = str(DRIVE_CREDENTIALS_PATH)
    if extra_env:
        env.update(extra_env)
    if MULTI_USER_MODE:
        env["AUTOSAVER_DISABLE_LEGACY_CONFIG"] = "1"

    with task_lock:
        task_state = task_states.setdefault(key, default_task_state())
        task_state.update(
            {
                "running": True,
                "kind": kind,
                "startedAt": now_iso(),
                "finishedAt": None,
                "returnCode": None,
                # 예약·주기 실행이면 표시해 둔다. 이걸 안 하면 5분 메일 확인이
                # 돌 때마다 사용자가 시킨 것처럼 보여서 헷갈린다.
                "auto": auto,
                "logs": [f"[{now_iso()}] {kind} 작업을 시작합니다."
                         + (" (자동 실행)" if auto else "")],
            }
        )

    if command is None:
        return_code = _run_emails_here(key)
    else:
      try:
        handover = _secret_handover(workspace)
        if handover is not None:
            from runtime_config import SECRETS_STDIN_FLAG

            env[SECRETS_STDIN_FLAG] = "1"
        process = subprocess.Popen(
            command,
            cwd=str(PROJECT_ROOT),
            stdin=subprocess.PIPE if handover is not None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
        if handover is not None and process.stdin is not None:
            try:
                process.stdin.write(handover)
            finally:
                process.stdin.close()
        with task_lock:
            current_processes[key] = process

        assert process.stdout is not None
        for line in process.stdout:
            append_log(key, line)
        return_code = process.wait()
      except Exception as exc:  # pragma: no cover - defensive runtime guard
        append_log(key, f"[오류] {exc}")
        return_code = -1

    with task_lock:
        current_processes.pop(key, None)
        task_state = task_states.setdefault(key, default_task_state())
        task_state.update(
            {
                "running": False,
                "finishing": True,
                "finishedAt": now_iso(),
                "returnCode": return_code,
            }
        )
        task_state["logs"].append(
            f"[{now_iso()}] {kind} 작업이 종료되었습니다. 종료 코드: {return_code}"
        )

    # 작업 프로세스가 구글을 다시 연결했으면 이 서버의 예전 Drive 접속을 버린다 (finish_google_oauth 와 같은 까닭)
    if kind == "google-oauth" and "drive_uploader" in sys.modules:
        sys.modules["drive_uploader"]._service = None

    # 자료를 새로 받았으면 곧바로 '학기 / 과목' 폴더로 정리한다.
    # 버튼을 눌러야만 정리되면, 새로 받은 자료는 계속 폴더 밖에 쌓인다.
    if kind == "sync" and return_code == 0:
        try:
            result = organize_downloads(workspace)
            if result.get("moved"):
                append_log(key, f"[정리] {result['message']}")
        except Exception as exc:
            append_log(key, f"[정리] 건너뜀: {exc}")
        # 설정에서 켠 경우, Drive 처럼 내 컴퓨터 저장 폴더에도 자동으로 둔다
        try:
            local = autosave_local(workspace)
            if not local.get("skipped") and (local.get("saved") or local.get("updated") or local.get("kept") or local.get("failed")):
                append_log(key, f"[자동 저장] {local['message']}")
        except Exception as exc:
            append_log(key, f"[자동 저장] 저장하지 못했습니다: {exc}")

    # 메일을 새로 받았으면 바로 (app.check_auth_code_alerts — 막 온 인증번호 복사)
    if kind == "emails" and return_code == 0:
        for hook in list(MAIL_FETCHED_HOOKS):
            try:
                hook(workspace)
            except Exception as exc:
                append_log(key, f"[인증번호] 건너뜀: {exc}")

    # 성공/실패 기록 (조용한 실패를 사용자에게 알리기 위함)
    if kind in ("sync", "emails", "deadlines"):
        # 서버가 로그인 자체를 거절했는지 (네트워크 오류와 구분해 자동 재시도를 멈춘다)
        recent = " ".join(str(line) for line in (task_state.get("logs") or [])[-40:])
        auth_failed = return_code != 0 and "로그인에 실패" in recent
        reason = re.search(r"\(서버: ([^)]{1,160})\)", recent) if auth_failed else None
        logs = list(task_state.get("logs") or [])
        health = record_task_result(
            workspace, kind, return_code, auth_failed=auth_failed, auth_reason=reason.group(1) if reason else "",
            reason=_failure_reason(logs) if return_code != 0 else "",
            logs=logs if return_code != 0 else None,
        )
        if return_code != 0:
            info = (health.get("failures") or {}).get(kind) or {}
            append_log(
                key,  # 메일 작업이면 메일 칸에 (예전엔 자료 칸에 적혀 메일 실패가 엉뚱한 곳에 보였다)
                f"[알림] 실패 까닭: {info.get('title', '알 수 없음')} (이 작업 연속 {info.get('count', 1)}회). {info.get('hint', '')}",
            )

    # 자료 동기화는 같은 로그인으로 마감도 함께 받는다. 예전엔 그것을 적지 않아, 동기화가 끝나자마자 마감 확인이 또 LMS 에
    # 로그인했다. 마감까지 실제로 새로 적혔을 때만(도중에 실패하면 updatedAt 이 그대로다) 마감도 끝난 것으로 친다.
    if kind == "sync" and return_code == 0:
        got_at = str((read_json(workspace.root / "deadlines.json", {}) or {}).get("updatedAt") or "")
        if got_at >= str(task_state.get("startedAt") or "9")[:19]:
            record_task_result(workspace, "deadlines", 0)

    # 학기마다 한 번: 이번 학기 과목이 시간표에 없으면 LMS 과목으로 채운다 (동기화가 courses_state.json 을 새로 적은 뒤라야 안다)
    if kind in ("sync", "deadlines") and return_code == 0:
        try:
            notice = auto_fill_timetable(workspace)
            if notice:
                append_log(key, f"[시간표] LMS 과목 {len(notice['added'])}개로 이번 학기 시간표를 채웠습니다.")
        except Exception as exc:
            append_log(key, f"[시간표] LMS 과목으로 채우지 못했습니다: {exc}")

    # 메일을 새로 읽어온 뒤 구글 캘린더 자동 동기화 (설정에서 켠 경우에만)
    if kind in ("emails", "sync") and return_code == 0:
        auto_sync_calendar(workspace)
        # 신청을 풀었는데 구글에 남은 밥 행사: 뒤에서 다시 지운다 (구글이 느려도 작업 마무리를 붙잡지 않게)
        start_meal_google_retry(workspace, log_key=key)

    # 자동 작업이 도는 동안 사용자가 시킨 일이 있으면 이어서 시작한다
    with task_lock:
        queued = task_states.setdefault(workspace.user_id, default_task_state()).pop("queued", None) if key == workspace.user_id else None
    if queued:
        start_task(workspace, queued["kind"], queued.get("mode", "fast"))


def auto_sync_calendar(workspace: UserWorkspace) -> None:
    """설정이 켜져 있으면 메일 일정을 구글 캘린더에 자동 반영한다.

    실패해도 본 작업에는 영향을 주지 않도록 로그만 남긴다.
    """
    try:
        config = read_config(workspace)
        state_path = workspace.root / "gcal_sync_state.json"
        if not config.get("GCAL_SYNC_ENABLED"):
            state_path.unlink(missing_ok=True)  # 껐다 켜면 처음부터 다시 맞춘다
            return
        if not workspace.token_path.exists():
            append_log(workspace.user_id, "[캘린더] 구글 계정이 연결되지 않아 동기화를 건너뜁니다.")
            return

        import calendar_sync

        if not calendar_sync.has_calendar_scope(str(workspace.token_path)):
            append_log(
                workspace.user_id,
                "[캘린더] 캘린더 권한이 없습니다. 설정에서 구글 계정을 다시 연결해 주세요.",
            )
            return
        # 관심 분야 세미나와 학교 행사만 보낸다 (날짜가 잡힌 메일 전부를 넣으면 캘린더가 넘친다).
        # 창고에서 '신청했어요' 한 행사는 따로 들어가 있으니 뺀다 (같은 행사가 두 번 찍히지 않게)
        skip = _meal_registered_mail_ids(workspace)
        emails = [m for m in get_emails(workspace).get("emails", []) if m.get("calendar") and str(m.get("id")) not in skip]
        name = config.get("GCAL_CALENDAR_NAME", "DGIST 메일 일정")
        # 메일 확인은 5분마다 돌지만 일정이 달라지는 일은 드물다. 예전엔 매번 일정마다 구글에 두 번씩 물었다.
        # 보낼 일정이 지난번과 같으면 쉬고, 하루 한 번은 그래도 맞춘다(구글 쪽에서 지운 것이 다시 들어가게 — 예전과 같다)
        account = str((read_json(workspace.token_path, {}) or {}).get("refresh_token") or "")
        events = [calendar_sync._build_event(m) for m in emails if m.get("eventDate")]
        signature = hashlib.sha1(json.dumps([account, name, events], ensure_ascii=False, default=str).encode("utf-8")).hexdigest()
        last = read_json(state_path, {}) or {}
        if last.get("signature") == signature and time.time() - float(last.get("at") or 0) < 24 * 3600:
            return
        result = calendar_sync.sync_email_events(
            emails, calendar_name=name, token_path=str(workspace.token_path),
        )
        if result.get("ok") and not result.get("skipped"):
            atomic_write_text(state_path, json.dumps({"signature": signature, "at": time.time()}), encoding="utf-8")
        append_log(
            workspace.user_id,
            f"[캘린더] '{result.get('calendar')}' 동기화 완료 — {result.get('message')}",
        )
    except Exception as exc:
        append_log(workspace.user_id, f"[캘린더] 자동 동기화 실패: {exc}")


# 조사까지 붙여 둔다 ('설정 점검를' 이 되지 않게)
TASK_NAMES = {"sync": "자료 동기화를", "verify": "설정 점검을", "deadlines": "마감 확인을", "emails": "메일 가져오기를"}


def start_task(workspace: UserWorkspace, kind: str, sync_mode: str = "fast", auto: bool = False) -> tuple[bool, str]:
    if demo_mode.active():
        # 체험 중: LMS·메일 서버에 가짜 계정으로 로그인하러 가지 않는다 (자동 실행도 여기서 멈춘다)
        return False, demo_mode.BLOCK_MESSAGE
    if _app_updating():
        # 업데이트를 받는 사이 자동 확인이 작업 프로세스를 띄우면, 그 프로세스가 설치할 파일을 쥐어
        # 조용한 설치가 말없이 그만뒀다 (2026-11-13 재현). 설치가 끝나 다시 켜지면 그대로 돈다
        return False, "업데이트를 설치하는 중이에요. 다시 켜지면 이어서 할게요."
    if kind in ("sync", "deadlines", "emails") and background_sync.busy(workspace.root):
        # 앱을 꺼 둔 사이 시작한 하루 한 번 동기화(app.run_background)가 아직 돈다. LMS·메일 로그인이 겹치지 않게
        return False, "뒤에서 하루 한 번 가져오기를 하는 중이에요. 끝나면 화면에 바로 보여요."
    if kind in ("sync", "deadlines", "emails") and secret_store.waiting():
        # 맥: 키체인 허락을 기다리는 중이면 빈 비밀번호로 로그인하러 가지 않는다. 가면 실패가 쌓이고
        # '서버가 로그인을 거절' 로 2시간 쉬기까지 한다. 허락하면 다음 자동 확인부터 그대로 돈다
        return False, KEYCHAIN_WAIT_MESSAGE
    with task_lock:
        task_state = task_states.setdefault(task_key(workspace.user_id, kind), default_task_state())
        if auto and task_state.get("finishing"):
            return False, "방금 끝난 작업을 정리하는 중이에요."
        if kind == "sync" and workspace.user_id in _storage_cleaning:
            return False, "강의자료를 휴지통으로 옮기는 중이에요. 끝나면 다시 해 주세요."
        if task_state["running"]:
            if kind == "emails":
                return False, "이미 메일을 가져오는 중이에요."
            # 메일만 새로 가져오라고 눌렀는데 뒤에서 돌던 '자동 마감 확인' 이 화면을 차지하고
            # '이미 실행 중' 이라며 거절했다. 자동 작업 중이면 거절하지 않고 끝난 뒤 바로 이어서 한다.
            if not auto and task_state.get("auto") and kind in TASK_NAMES:
                task_state["queued"] = {"kind": kind, "mode": sync_mode}
                return True, f"하던 자동 확인이 끝나면 {TASK_NAMES[kind]} 바로 시작해요"
            return False, "이미 실행 중인 작업이 있습니다."

    extra_env = {}
    if kind == "sync":
        extra_env["AUTOSAVER_SYNC_MODE"] = "full" if sync_mode == "full" else "fast"

    if kind not in ("sync", "verify", "deadlines", "emails", "google-oauth"):
        return False, "알 수 없는 작업입니다."

    if kind == "emails" and _mail_in_process(workspace):
        # 메일은 따로 된 프로세스를 띄우지 않고 이 서버 안에서 돈다 (_run_emails_here 설명)
        ensure_data_files(workspace)
        threading.Thread(target=run_process, args=(workspace, kind, None, None, auto), daemon=True).start()
        return True, "작업을 시작했습니다."

    if getattr(sys, "frozen", False):
        # EXE 에서는 sys.executable 이 'Daling.exe' 다.
        # `-c "..."` 를 붙여도 무시되고 앱이 통째로 다시 켜지므로(창이 계속 늘어남),
        # app.py 의 작업 전용 진입점으로 들어가게 한다.
        from runtime_config import WORKER_FLAG

        command = [sys.executable, WORKER_FLAG, kind]
        ensure_data_files(workspace)
        thread = threading.Thread(
            target=run_process, args=(workspace, kind, command, extra_env, auto), daemon=True
        )
        thread.start()
        return True, "작업을 시작했습니다."

    if kind == "sync":
        command = [
            sys.executable,
            "-u",
            "-c",
            "import asyncio; import main; asyncio.run(main.run_job())",
        ]
    elif kind == "verify":
        # verify.py 에는 __main__ 블록이 없어서 파일로 실행하면 아무 일도 하지 않는다
        command = [
            sys.executable,
            "-u",
            "-c",
            "import asyncio; import verify; asyncio.run(verify.verify())",
        ]
    elif kind == "deadlines":
        command = [
            sys.executable,
            "-u",
            "-c",
            "import asyncio; import lms_crawler; asyncio.run(lms_crawler.crawl_deadlines_only())",
        ]
    elif kind == "emails":
        command = [sys.executable, "-u", "email_reader.py"]
    elif kind == "google-oauth":
        command = [
            sys.executable,
            "-u",
            "-c",
            "from drive_uploader import authorize_drive; authorize_drive(force=True)",
        ]
    else:
        return False, "알 수 없는 작업입니다."

    ensure_data_files(workspace)
    thread = threading.Thread(target=run_process, args=(workspace, kind, command, extra_env, auto), daemon=True)
    thread.start()
    return True, "작업을 시작했습니다."


def _app_updating() -> bool:
    try:
        import updater

        return updater.updating()
    except Exception:
        return False


def stop_workers_for_update(timeout: float = 8.0) -> int:
    """앱 안 업데이트 직전: 이 앱이 띄운 작업 프로세스(Daling.exe --autosaver-job …)를 모두 끝낸다. 끝낸 수.

    os._exit 로 앱이 꺼져도 작업 프로세스는 따로 살아남아 설치할 파일(Daling.exe·_internal)을 쥐고 있었다.
    창이 없어 설치 프로그램(Restart Manager)도 닫지 못하고, /VERYSILENT /SUPPRESSMSGBOXES 설치는 말없이
    그만둬 앱이 꺼진 채 남았다 (2026-11-13 사용자 신고, 내려받는 사이 마감 확인을 띄워 그대로 재현).
    작업은 '멈추기' 단추와 같게 끝낸다 — 데이터 파일은 atomic_write 라 중간에 끊겨도 깨지지 않는다.
    자식(Playwright 브라우저)까지 끝내려고 Windows 는 taskkill /T.
    """
    with task_lock:
        procs = [p for p in current_processes.values() if p is not None and p.poll() is None]
    try:
        import email_reader

        email_reader.abort_refresh()  # 서버 안에서 도는 메일 새로고침은 앱과 함께 꺼진다. 연결만 먼저 놓는다
    except Exception:
        pass
    for proc in procs:
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True,
                               timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            else:
                proc.terminate()
        except Exception:
            pass
    deadline = time.time() + timeout
    for proc in procs:
        try:
            proc.wait(timeout=max(0.1, deadline - time.time()))
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    return len(procs)


def stop_task(workspace: UserWorkspace, lane: str = "") -> tuple[bool, str]:
    """돌고 있는 작업을 멈춘다. lane='mail' 이면 메일만, 'main' 이면 자료·마감만, 비우면 둘 다.

    메일 가져오기는 따로 도는 칸(task_key)이라, 예전처럼 user_id 칸만 보면 멈춘 IMAP 연결을
    끌 방법이 없었다('실행 중인 작업이 없습니다').
    """
    keys = {
        "main": [workspace.user_id],
        "mail": [task_key(workspace.user_id, "emails")],
    }.get(lane, [workspace.user_id, task_key(workspace.user_id, "emails")])
    stopped = []
    for key in keys:
        with task_lock:
            process = current_processes.get(key)
            running = bool(task_states.setdefault(key, default_task_state())["running"])
        if running and process is None and key == task_key(workspace.user_id, "emails"):
            import email_reader

            if email_reader.abort_refresh():  # 서버 안에서 도는 메일 새로고침 (_run_emails_here)
                append_log(key, f"[{now_iso()}] 사용자가 작업 중지를 요청했습니다.")
                stopped.append(key)
            continue
        if not running or process is None or process.poll() is not None:
            continue
        process.terminate()
        append_log(key, f"[{now_iso()}] 사용자가 작업 중지를 요청했습니다.")
        stopped.append(key)
    if not stopped:
        return False, "실행 중인 작업이 없습니다."
    only_mail = stopped == [task_key(workspace.user_id, "emails")]
    return True, "메일 가져오기를 멈췄습니다." if only_mail else "작업 중지를 요청했습니다."


def disconnect_google_oauth(workspace: UserWorkspace) -> tuple[bool, str]:
    if workspace.token_path.exists():
        workspace.token_path.unlink()
    return True, "Google OAuth 연결 정보를 이 컴퓨터에서 제거했습니다."


class DashboardHandler(SimpleHTTPRequestHandler):
    server_version = "DGISTAutoSaverUI/1.0"

    def translate_path(self, path: str) -> str:
        from urllib.parse import unquote

        parsed = urlparse(path)
        route = unquote(parsed.path)
        if route == "/":
            BOOT.setdefault("page", time.time())  # 창이 첫 화면을 달라고 한 때 (켤 때 걸린 시간 기록용)
            return str(WEB_ROOT / "index.html")
        # 경로 탈출 차단: 정규화 후 WEB_ROOT 밖으로 나가면 차단
        web_root = WEB_ROOT.resolve()
        candidate = (web_root / route.lstrip("/")).resolve()
        if candidate != web_root and web_root not in candidate.parents:
            return str(web_root / "__forbidden__")
        return str(candidate)

    def log_message(self, format: str, *args: Any) -> None:
        return

    def end_headers(self) -> None:
        cookie = getattr(self, "_new_session_cookie", None)
        if cookie:
            secure = "; Secure" if PUBLIC_BASE_URL.startswith("https://") else ""
            self.send_header(
                "Set-Cookie",
                f"{SESSION_COOKIE}={cookie}; Path=/; HttpOnly; SameSite=Lax{secure}",
            )
        # 화면 파일은 캐시하지 않는다.
        # 앱을 업데이트했는데 옛 화면이 그대로 뜨는 문제를 원천 차단하기 위함
        # (로컬 서버라 캐시로 얻는 이득이 없다).
        path = self.path.split("?", 1)[0]
        if path.endswith((".js", ".css", ".html", "/")):
            self.send_header("Cache-Control", "no-store, must-revalidate")
            self.send_header("Pragma", "no-cache")
        super().end_headers()

    def host_allowed(self) -> bool:
        """DNS 리바인딩 방어: 로컬 모드에서는 Host가 루프백일 때만 허용."""
        if MULTI_USER_MODE or PUBLIC_BASE_URL:
            return True  # 호스팅 모드는 리버스 프록시/외부 도메인 사용
        host = (self.headers.get("Host") or "").split(":")[0].strip().lower()
        return host in {"127.0.0.1", "localhost", "[::1]", "::1", ""}

    def reject_bad_host(self) -> bool:
        if self.host_allowed():
            return False
        self.send_json({"ok": False, "message": "허용되지 않은 호스트입니다."}, HTTPStatus.FORBIDDEN)
        return True

    def csrf_ok(self) -> bool:
        """브라우저 폼/이미지 기반 CSRF 차단.

        정상 프런트엔드는 fetch로 application/json을 보낸다. 브라우저가
        교차 출처에서 자동 전송할 수 있는 요청은 JSON Content-Type을
        붙일 수 없으므로, JSON 본문을 요구하면 CSRF가 막힌다.
        """
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        return ctype == "application/json"

    def request_base_url(self) -> str:
        if PUBLIC_BASE_URL:
            return PUBLIC_BASE_URL
        proto = self.headers.get("X-Forwarded-Proto", "http").split(",")[0].strip() or "http"
        host = (
            self.headers.get("X-Forwarded-Host")
            or self.headers.get("Host")
            or "127.0.0.1:8765"
        )
        return f"{proto}://{host}".rstrip("/")

    def get_workspace(self) -> UserWorkspace:
        if not MULTI_USER_MODE:
            return workspace_for_user("local")

        cookie_header = self.headers.get("Cookie", "")
        cookies = SimpleCookie(cookie_header)
        token = cookies.get(SESSION_COOKIE).value if SESSION_COOKIE in cookies else ""
        if not token:
            token = secrets.token_urlsafe(32)
            self._new_session_cookie = token

        self._session_token = token
        user_id = hashlib.sha256(token.encode("utf-8")).hexdigest()[:24]
        workspace = workspace_for_user(user_id)
        ensure_data_files(workspace)
        return workspace

    def receive_big_upload(self) -> None:
        """큰 첨부 파일을 그대로 받아(JSON·base64 가 아니라 application/octet-stream, 1MB 씩 디스크로) Drive 로 올리는 일을 건다.
        이 Content-Type 은 교차 출처에서 미리 묻지(preflight) 않고는 보낼 수 없어 JSON 요구와 같은 CSRF 막이가 된다."""
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        length = int(self.headers.get("Content-Length") or 0)
        if ctype != "application/octet-stream" or demo_mode.active() or not 0 < length <= BIG_ATTACH_MAX:
            self.close_connection = True  # 본문(최대 2GB)을 읽지 않고 답하니 연결은 닫는다
            message = demo_mode.BLOCK_MESSAGE if demo_mode.active() else "2GB 까지 Drive 링크로 보낼 수 있어요."
            self.send_json({"ok": False, "message": message}, HTTPStatus.BAD_REQUEST)
            return
        import tempfile

        params = parse_qs(urlparse(self.path).query)
        name = Path(str(params.get("name", [""])[0]).replace("\\", "/")).name.strip() or "첨부파일"
        folder = Path(tempfile.mkdtemp(prefix="daling-big-"))
        path = folder / "upload.bin"
        left = length
        with open(path, "wb") as fh:
            while left > 0:
                chunk = self.rfile.read(min(left, 1024 * 1024))
                if not chunk:
                    break
                fh.write(chunk)
                left -= len(chunk)
        if left:
            shutil.rmtree(folder, ignore_errors=True)
            self.send_json({"ok": False, "message": "파일을 끝까지 받지 못했어요."}, HTTPStatus.BAD_REQUEST)
            return
        job = start_big_upload(self.get_workspace().user_id, path, unicodedata.normalize("NFC", name), length)
        self.send_json({"ok": True, "job": job})

    def read_body_json(self) -> dict[str, Any]:
        # 본문은 한 번만 읽을 수 있다. 체험 모드 문지기(_demo_post)가 먼저 읽어도 원래 처리가 같은 값을 받게 담아 둔다.
        if hasattr(self, "_body_json"):
            return self._body_json
        length = int(self.headers.get("Content-Length", "0"))
        body: Any = {}
        if length:
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8"))
            except json.JSONDecodeError:
                body = {}
        self._body_json = body
        return body

    def _accepts_gzip(self) -> bool:
        return "gzip" in (self.headers.get("Accept-Encoding") or "").lower()

    def send_json(self, data: Any, status: HTTPStatus = HTTPStatus.OK) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        # 자료 목록 137KB, 메일 목록 70KB 가 12초마다 오간다. 압축하면 1/5 이하.
        if len(body) > 1024 and self._accepts_gzip():
            body = gzip.compress(body, compresslevel=4)
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_static_gz(self, path: Path, content_type: str) -> bool:
        """화면 파일(js/css/html)을 압축해서 준다. 못 주면 False (기본 처리로)."""
        try:
            body = path.read_bytes()
        except OSError:
            return False
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        if self._accepts_gzip():
            body = gzip.compress(body, compresslevel=6)
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        return True

    def do_GET(self) -> None:
        self._guarded(self._do_GET)

    def do_POST(self) -> None:
        self._guarded(self._do_POST)

    def _guarded(self, handler) -> None:
        """처리 중 잡히지 않은 오류를 기록하고 화면에 알린다.

        설치형(창 없는 EXE)에서는 오류가 어디에도 안 찍히고 연결만 끊겨서,
        메일 보내기가 '아무 반응 없이' 실패해도 이유를 알 수 없었다.
        """
        self.__dict__.pop("_body_json", None)  # read_body_json 이 담아 둔 본문은 요청마다 새로 (연결을 이어 쓸 때)
        try:
            handler()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            raise
        except BaseException as exc:  # noqa: BLE001 - 무엇이든 남겨야 원인을 안다
            import traceback

            try:
                log = (demo_mode.root() or AUTOSAVER_ROOT) / "server_errors.log"
                with open(log, "a", encoding="utf-8") as fh:
                    fh.write(f"\n=== {datetime.now().isoformat(timespec='seconds')} {self.command} {self.path}\n")
                    fh.write(traceback.format_exc())
            except Exception:
                pass
            try:
                self.send_json({"ok": False, "message": f"앱 안에서 오류가 났습니다: {type(exc).__name__}: {exc}"},
                               HTTPStatus.INTERNAL_SERVER_ERROR)
            except Exception:
                pass
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise

    def _do_GET(self) -> None:
        if self.reject_bad_host():
            return
        parsed = urlparse(self.path)
        route = parsed.path
        params = parse_qs(parsed.query)

        if route == "/healthz":
            self.send_json(
                {
                    "ok": True,
                    "mode": "multi-user" if MULTI_USER_MODE else "single-user",
                    "time": now_iso(),
                }
            )
            return

        workspace = self.get_workspace()
        base_url = self.request_base_url()
        if route in ("/", "/oauth2callback") and ("code" in params or "error" in params):
            code = params.get("code", [""])[0]
            state = params.get("state", [""])[0]
            error = params.get("error", [""])[0]
            if state and oauth_state_purpose(state) == "drive-pick":
                # Drive 고르기 창에서 돌아왔다 (token.json 은 건드리지 않는다)
                title, message, ok = finish_drive_pick(state, code, error, params.get("picked_file_ids", [""])[0])
                self.send_html(title, message, success=ok)
                return
            if error:
                self.send_html(
                    "Google OAuth 연결 실패",
                    f"Google에서 오류를 반환했습니다: {error}",
                    success=False,
                )
                return
            if not code:
                self.send_html(
                    "Google OAuth 연결 실패",
                    "인증 코드가 없습니다. 대시보드에서 다시 연결해 주세요.",
                    success=False,
                )
                return
            try:
                callback_workspace, saved_state = finish_google_oauth(code, state)
                if MULTI_USER_MODE and callback_workspace.user_id != workspace.user_id:
                    self._new_session_cookie = saved_state.get("session_token") or secrets.token_urlsafe(32)
                self.send_html(
                    "Google OAuth 연결 완료",
                    "이제 대시보드로 돌아가 Drive 동기화를 실행할 수 있습니다.",
                    success=True,
                )
            except Exception as exc:
                self.send_html(
                    "Google OAuth 연결 실패",
                    str(exc),
                    success=False,
                )
            return
        if route == "/api/lock":
            self.send_json(lock_status())
            return
        if route.startswith("/api/") and route not in self.LOCK_OPEN_GET and app_locked():
            self.send_locked()
            return
        if route == "/api/demo":
            self.send_json({**demo_mode.status(), "available": not MULTI_USER_MODE})
            return
        if demo_mode.active() and self._demo_get(route):
            return
        if route == "/api/status":
            self.send_json(get_status(workspace, base_url))
            return
        if route == "/api/files":
            self.send_json({"files": get_files(workspace)})
            return
        if route == "/api/task":
            with task_lock:
                main = dict(task_states.setdefault(workspace.user_id, default_task_state()))
                # 메일은 따로 도는 칸이라 함께 보낸다 (화면이 메일 새로고침 진행을 따로 보여 준다)
                mail = dict(task_states.setdefault(task_key(workspace.user_id, "emails"), default_task_state()))
                mail["logs"] = mail.get("logs", [])[-40:]
                main["mail"] = mail
                self.send_json(main)
            return
        if route == "/api/config":
            self.send_json(safe_public_config(workspace))
            return
        if route == "/api/deadlines":
            self.send_json(get_deadlines(workspace, with_hidden=True))
            return
        if route == "/api/selection":
            self.send_json(get_upload_selection(workspace))
            return
        if route == "/api/my-events":
            self.send_json(get_my_events(workspace))
            return
        if route == "/api/timetable":
            self.send_json({**get_timetable(workspace), "portalDiff": portal_diff_view(workspace)})
            return
        if route == "/api/timetable/plans":
            self.send_json(get_timetable_plans(workspace))
            return
        if route == "/api/timetable/plans/courses":
            try:
                self.send_json(plan_courses_view(workspace, params.get("term", [""])[0] or "", params.get("level", ["under"])[0] != "grad"))
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/timetable/lms-plan":
            # 이번 학기 LMS 과목과 개설과목의 수업 시간 ('시간표 편집' 위쪽 '내 LMS 과목')
            try:
                self.send_json(lms_timetable_plan(workspace))
            except Exception as exc:
                self.send_json({"ok": False, "courses": [], "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/notices":
            try:
                self.send_json(
                    get_notices(workspace, params.get("refresh", [""])[0] == "1")
                )
            except Exception as exc:
                self.send_json({"ok": False, "items": [], "message": str(exc)})
            return
        if route == "/api/academic-calendar":
            year = params.get("year", [""])[0]
            refresh = params.get("refresh", [""])[0] == "1"
            try:
                self.send_json(
                    get_academic_calendar(workspace, int(year) if year else None, refresh)
                )
            except Exception as exc:
                self.send_json({"ok": False, "events": [], "message": str(exc)})
            return
        if route == "/api/mail/folders":
            try:
                import email_reader

                self.send_json(email_reader.list_mail_folders())
            except Exception as exc:
                self.send_json({"ok": False, "folders": [], "message": str(exc)})
            return
        if route == "/api/mail/pending":
            # 보냈는데 답이 없는 메일 (리마인드 대상)
            try:
                import email_reader

                days = int(params.get("days", ["3"])[0] or 3)
                data = mail_snapshot(workspace)
                mails = data.get("emails", []) if isinstance(data, dict) else []
                self.send_json({"ok": True, "items": email_reader.pending_replies(mails, days)})
            except Exception as exc:
                self.send_json({"ok": False, "items": [], "message": str(exc)})
            return
        if route == "/api/mail/draft":
            # 임시 보관함의 메일을 '메일 쓰기' 에 다시 채운다 (이어 쓰기, email_reader.load_draft)
            try:
                import email_reader

                uid_text = params.get("uid", [""])[0]
                if not uid_text.isdigit():
                    raise ValueError("방금 옮긴 메일이에요. 메일을 다시 받은 뒤 열어 주세요.")
                self.send_json(email_reader.load_draft(int(uid_text), params.get("folder", ["draft"])[0]))
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/mail/attachment":
            # 읽기 화면의 첨부 받기 (?uid=&folder=&part=). 이름은 서버 구조/파트 머리말에서 다시 읽는다.
            try:
                import email_reader
                from urllib.parse import quote

                uid_text = params.get("uid", [""])[0]
                if not uid_text.isdigit():
                    self.send_json({"ok": False, "pendingTrash": True, "message": "방금 휴지통으로 옮긴 메일이에요. 메일을 다시 받은 뒤(잠시 뒤) 해 주세요."}, HTTPStatus.CONFLICT)
                    return
                name, mime, data = email_reader.fetch_attachment(
                    int(uid_text), params.get("folder", ["inbox"])[0], params.get("part", [""])[0]
                )
                name = Path(name.replace("\\", "/")).name or "첨부파일"
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", mime or "application/octet-stream")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(name)}")
                self.end_headers()
                self.wfile.write(data)
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/mail/eml":
            # 메일 원본을 .eml 파일로 내려준다
            try:
                import email_reader

                uid_text = params.get("uid", [""])[0]
                if not uid_text.isdigit():
                    self.send_json({"ok": False, "pendingTrash": True, "message": "방금 휴지통으로 옮긴 메일이에요. 메일을 다시 받은 뒤(잠시 뒤) 해 주세요."}, HTTPStatus.CONFLICT)
                    return
                uid = int(uid_text)
                folder = params.get("folder", ["inbox"])[0]
                raw = email_reader.fetch_raw_message(uid, folder)
                name = f"mail-{uid}.eml"
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "message/rfc822")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Content-Disposition", f'attachment; filename="{name}"')
                self.end_headers()
                self.wfile.write(raw)
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/whats-new":
            self.send_json(get_whats_new(workspace))
            return
        if route == "/api/background-sync":
            # 앱을 꺼 둬도 하루 한 번 동기화 (background_sync.py). 공유 웹사이트·Store 판에서는 supported=False
            status = background_sync.status(workspace.root, read_config(workspace))
            if MULTI_USER_MODE:
                status.update(supported=False, enabled=False)
            self.send_json(status)
            return
        if route == "/api/autostart":
            # 맥·리눅스 '컴퓨터를 켤 때 Daling 켜기' (autostart.py). Windows 는 설치 파일이 맡아 supported=False
            supported = autostart.supported() and not MULTI_USER_MODE
            self.send_json({"ok": True, "supported": supported, "enabled": supported and autostart.enabled()})
            return
        if route == "/api/tutorial":
            self.send_json(get_tutorial_state(workspace))
            return
        if route == "/api/ui-prefs":
            self.send_json(get_ui_prefs(workspace))
            return
        if route == "/api/window":
            self.send_json(_window_chrome_call(None))
            return
        if route == "/api/ai/connections":
            self.send_json(ai_connections(workspace))
            return
        if route == "/api/ai/status":
            import ai_cli

            self.send_json({"ok": True, "available": ai_cli.available(), "models": ai_cli.models(),
                            "profile": ai_cli.load_profile(workspace.root / "ai_profile.json")})
            return
        if route == "/api/course-announcements":
            self.send_json(get_course_announcements(workspace))
            return
        if route == "/api/local-autosave/job":
            self.send_json(get_local_save_job())
            return
        if route == "/api/samsung-notes/job":
            self.send_json(get_notes_job())
            return
        if route == "/api/samsung-notes/status":
            try:
                import samsung_notes

                self.send_json({"ok": True, "available": samsung_notes.is_available()})
            except Exception as exc:
                self.send_json({"ok": False, "available": False, "message": str(exc)})
            return
        if route == "/api/email-body":
            try:
                self.send_json(get_email_body(workspace, params.get("id", [""])[0]))
            except Exception as exc:
                self.send_json({"ok": False, "body": "", "bodyHtml": "", "message": str(exc)})
            return
        if route == "/api/mail-image":
            self.serve_mail_image(
                workspace, params.get("id", [""])[0], params.get("n", ["0"])[0]
            )
            return
        if route == "/api/seminars":
            # 세미나·행사는 매주 새로 올라온다. 학기마다 갱신하는 강의·학사일정과 달리
            # 그때그때 받아서 보여 준다.
            try:
                import dgist_api

                if not dgist_api.has_key():
                    self.send_json(
                        {
                            "ok": False,
                            "items": [],
                            "needsKey": True,
                            "message": "학교 공식 정보를 지금은 불러올 수 없어요.",
                        }
                    )
                    return
                rows = params.get("rows", ["30"])[0]
                self.send_json(dgist_api.fetch_notices(rows=int(rows or 30)))
            except Exception as exc:
                self.send_json({"ok": False, "items": [], "message": str(exc)})
            return
        if route == "/api/meal-events":
            # 창고 '밥 주는 행사': 받아 둔 메일에서만 고른다(바깥 요청 없음)
            try:
                self.send_json(get_meal_events(workspace))
            except Exception as exc:
                self.send_json({"ok": False, "items": [], "message": str(exc)})
            return
        if route == "/api/school-events":
            # 학교 행사/세미나 게시판(공식). 6시간 파일 캐시라 화면이 자주 불러도 API 는 하루 몇 번만 부른다.
            self.send_json(get_school_events(workspace, force=params.get("force", [""])[0] == "1"))
            return
        if route == "/api/dgist-api/status":
            try:
                import dgist_api

                self.send_json(dgist_api.probe())
            except Exception as exc:
                self.send_json({"ok": False, "hasKey": False, "message": str(exc)})
            return
        if route == "/api/shuttle":
            try:
                self.send_json(
                    get_shuttle(workspace, params.get("refresh", [""])[0] == "1")
                )
            except Exception as exc:
                self.send_json({"ok": False, "routes": [], "message": str(exc)})
            return
        if route == "/api/place-search":
            # 지도 검색. 구글 지도는 별도 API 키가 필요해서, 키 없이 쓸 수 있는
            # OpenStreetMap 검색을 쓴다. 브라우저에서 바로 부르면 CORS와
            # User-Agent 규칙에 걸려서 여기서 대신 불러 준다.
            try:
                self.send_json(search_place(params.get("q", [""])[0]))
            except Exception as exc:
                self.send_json({"ok": False, "places": [], "message": str(exc)})
            return
        if route == "/api/fglp":
            try:
                from fglp import get_fglp

                self.send_json(get_fglp())
            except Exception as exc:
                self.send_json({"ok": False, "schools": [], "message": str(exc)})
            return
        if route == "/api/directory":
            try:
                self.send_json(
                    search_directory_api(
                        workspace,
                        params.get("q", [""])[0],
                        int((params.get("limit", ["8"])[0] or "8")) if (params.get("limit", ["8"])[0] or "8").isdigit() else 8,
                    )
                )
            except Exception as exc:
                self.send_json({"ok": False, "results": [], "message": str(exc)})
            return
        if route == "/api/course-catalog":
            try:
                self.send_json(
                    get_course_catalog(
                        workspace,
                        year_term=(params.get("term", [""])[0] or ""),
                        undergraduate=(params.get("level", ["under"])[0] != "grad"),
                        refresh=params.get("refresh", [""])[0] == "1",
                    )
                )
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/course-terms":
            try:
                import timetable_import
                self.send_json(
                    {
                        "ok": True,
                        "terms": timetable_import.available_terms(),
                        "current": timetable_import.current_term_value(),
                    }
                )
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/storage":
            self.send_json(get_storage(workspace))
            return
        if route == "/api/shelves":
            self.send_json(get_shelves(workspace))
            return
        if route == "/api/my-info":
            # 나의 정보 (student_portal): 모아 둔 파일과 연결 상태만 읽는다. 바깥 요청 없음
            import student_portal

            self.send_json(student_portal.overview(workspace.root))
            return
        if route == "/api/claude-link":
            import claude_link

            # 켜 두었을 때만 중계 서버에 연결 목록을 묻는다. 체험 중에는 묻지 않는다.
            self.send_json(claude_link.status())
            return
        if route == "/api/health":
            self.send_json(get_health(workspace))
            return
        if route == "/api/doctor":
            # 점검 진행 상황·결과 (doctor.py). 보고서 글은 화면이 '보고서 복사' 로 쓴다
            import doctor

            snap = doctor.snapshot(workspace)
            if snap.get("result"):
                snap["report"] = doctor.report_text(snap["result"], _app_version(), _os_label())
            self.send_json(snap)
            return
        if route == "/api/config/export":
            try:
                self.send_json(export_settings(workspace, params.get("secrets", ["0"])[0] == "1"))
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/emails":
            self.send_json(get_emails(workspace))
            return
        if route == "/api/course-state":
            self.send_json(course_state_view(workspace))
            return
        if route == "/api/course-staff":
            self.send_json(get_course_staff(workspace))
            return
        if route == "/api/mail/me":
            self.send_json(mail_me(workspace))
            return
        if route == "/api/diagnostics":
            # 문의·오류 제보 메일에 붙일 앱 정보. 메일 주소·비밀번호·파일 경로 같은 개인 정보는 넣지 않는다.
            import platform

            try:
                import updater

                version = updater.local_version()
            except Exception:
                version = "?"
            last_error = ""
            try:
                log = (demo_mode.root() or AUTOSAVER_ROOT) / "server_errors.log"
                if log.exists():
                    text = log.read_text(encoding="utf-8", errors="replace")
                    entry = text.strip().split("\n=== ")[-1]
                    # 오래된 오류는 지금 문제와 상관없을 가능성이 커서 사흘 안의 것만 붙인다
                    stamp = entry.lstrip("= ").split(" ", 1)[0]
                    try:
                        recent = (datetime.now() - datetime.fromisoformat(stamp)).days < 3
                    except ValueError:
                        recent = False
                    if recent:
                        last_error = entry[-1500:]
            except OSError:
                pass
            health = get_health(workspace)
            failure = health.get("lastFailure") or {}
            self.send_json({
                "version": version,
                "os": f"{platform.system()} {platform.release()} ({platform.version()})",
                "python": platform.python_version(),
                "installed": bool(getattr(sys, "frozen", False)),
                "lastFailure": f"{failure.get('kind', '')} {failure.get('at', '')}".strip() if failure else "",
                "lastError": last_error,
                # 사흘 안에 '문제 점검' 을 돌렸으면 그 보고서 (주소는 앞 글자만, 비밀번호는 없음)
                "doctor": _doctor_last(workspace),
            })
            return
        if route == "/api/update/check":
            try:
                import updater
                self.send_json(updater.check_update())
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/update/job":
            import updater

            self.send_json(updater.get_update_job())
            return
        if route == "/api/drive/list":
            # 메일 첨부용 Drive 창. 폴더 안(parent) 또는 검색(q) 결과를 폴더·파일로 나눠 준다.
            # 보통 토큰(drive.file)은 이 앱이 올린 파일만 보인다 — fullAccess=false 면 화면이 '구글 고르기 창' 단추를 보인다
            # (/api/drive/pick). 1.12.38~39 에 drive.readonly 를 허락해 둔 토큰은 내 Drive 전체·공유 문서함이 보인다.
            parent = (params.get("parent", [""])[0] or "root").strip()
            q = (params.get("q", [""])[0] or "").strip()
            token = (params.get("pageToken", [""])[0] or "").strip() or None
            try:
                import drive_uploader
                service = drive_uploader.get_drive_service()
                granted = read_json(workspace.token_path, {}) or {}
                full = GOOGLE_DRIVE_READ_SCOPE in set(granted.get("scopes") or []) if isinstance(granted, dict) else False
                if q:
                    safe = q.replace("\\", "").replace("'", "\\'")
                    query = f"trashed=false and name contains '{safe}'"
                elif parent == "shared":
                    query = "trashed=false and sharedWithMe"  # '공유 문서함' (내 드라이브 폴더 밖)
                else:
                    safe_parent = parent.replace("'", "")
                    query = f"trashed=false and '{safe_parent}' in parents"
                results = service.files().list(
                    pageSize=100,
                    pageToken=token,
                    q=query,
                    orderBy="folder,name_natural",
                    fields="nextPageToken, files(id,name,size,mimeType,modifiedTime)",
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                ).execute()
                items = results.get("files", [])
                folders = [f for f in items if f.get("mimeType") == "application/vnd.google-apps.folder"]
                files = [f for f in items if f.get("mimeType") != "application/vnd.google-apps.folder"]
                if full and not q and parent == "root" and not token:
                    folders.insert(0, {"id": "shared", "name": "공유 문서함", "mimeType": "application/vnd.google-apps.folder"})
                self.send_json({
                    "ok": True,
                    "folders": folders,
                    "files": files,
                    "fullAccess": full,
                    "nextPageToken": results.get("nextPageToken", ""),
                })
            except Exception as exc:
                self.send_json({"ok": False, "folders": [], "files": [], "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/drive/picked":
            # Drive 고르기 창(/api/drive/pick)의 결과. 화면이 브라우저에서 고르는 동안 물어본다
            pick = drive_picks.get(params.get("state", [""])[0])
            if not pick or pick.get("user_id") != workspace.user_id:
                self.send_json({"status": "gone", "files": []})
            else:
                self.send_json({k: pick.get(k) for k in ("status", "files", "message")})
            return
        if route == "/api/mail/big-upload":
            # 큰 첨부를 Drive 에 올리는 진행 (?job=)
            job = big_uploads.get(params.get("job", [""])[0])
            if not job or job.get("user_id") != workspace.user_id:
                self.send_json({"status": "gone"})
            else:
                self.send_json({k: job.get(k) for k in ("status", "sent", "total", "id", "link", "message")})
            return
        if route == "/api/drive/get":
            file_id = params.get("id", [""])[0]
            try:
                import base64 as _b64
                import email_reader
                service = drive_service_for_file(workspace, file_id)
                meta =service.files().get(fileId=file_id, fields="name,size,mimeType", supportsAllDrives=True).execute()
                name = meta.get("name", "file")
                mime = str(meta.get("mimeType", ""))
                if mime.startswith("application/vnd.google-apps."):
                    # 구글 문서·시트·슬라이드는 파일 원본이 없다. PDF 로 바꿔서 붙인다.
                    content = service.files().export(fileId=file_id, mimeType="application/pdf").execute()
                    name = f"{name}.pdf"
                else:
                    content = service.files().get_media(fileId=file_id, supportsAllDrives=True).execute()
                if len(content) > email_reader.SEND_ATTACH_MAX:
                    raise ValueError("파일이 25MB를 넘어 메일에 붙일 수 없어요. Drive 링크로 보내 주세요.")
                self.send_json({
                    "filename": name,
                    "size": len(content),
                    "content": _b64.b64encode(content).decode("ascii"),
                })
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/file":
            self.serve_download(workspace, params.get("name", [""])[0])
            return
        if route == "/api/deadlines.ics":
            body = build_deadlines_ics(workspace).encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/calendar; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Disposition", "attachment; filename=dgist-deadlines.ics")
            self.end_headers()
            self.wfile.write(body)
            return
        if route in ("/", "/index.html") and (demo_mode.active() or app_locked()) and self.send_demo_index():
            return
        # 화면 파일은 압축해서 준다 (app.js 316KB, styles.css 203KB → 1/4 정도)
        static_types = {
            ".js": "text/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".html": "text/html; charset=utf-8",
            # 영어 화면 번역표 (web/i18n/en.json)
            ".json": "application/json; charset=utf-8",
        }
        target = Path(self.translate_path(self.path))
        if target.suffix.lower() in static_types and target.is_file():
            if self.send_static_gz(target, static_types[target.suffix.lower()]):
                return
        super().do_GET()

    # ===== 앱 잠금 (app_locked) =====
    # 잠긴 동안 통과시키는 것: 잠금 화면을 그리는 데 드는 것(테마·언어)과 창 단추·끌 곳(창 제목 줄 = 상단 바)뿐.
    # /healthz 와 구글 로그인에서 돌아오는 길('/?code=')은 /api/ 밖이라 그대로 둔다(내용이 없거나, 연결을 시작한 사람만 씀).
    LOCK_OPEN_GET = {"/api/lock", "/api/ui-prefs", "/api/window"}
    LOCK_OPEN_POST = {"/api/window"}

    def send_locked(self) -> None:
        self.send_json({"ok": False, "locked": True, "message": "앱이 잠겨 있어요. 비밀번호를 넣어 주세요."}, HTTPStatus.LOCKED)

    def handle_lock_post(self, route: str) -> None:
        """POST /api/lock/<unlock|reset|lock|check|set|off|idle>. 확인·켜기·바꾸기·끄기·자동 잠금 시간은 풀린 상태에서만."""
        payload = self.read_body_json()
        payload = payload if isinstance(payload, dict) else {}
        if MULTI_USER_MODE:
            self.send_json({"ok": False, "message": "공유 웹사이트 모드에서는 쓸 수 없습니다."}, HTTPStatus.BAD_REQUEST)
            return
        action = route.rsplit("/", 1)[-1]
        if action == "unlock":
            result = lock_unlock(str(payload.get("pin") or ""))
        elif action == "reset":
            result = lock_reset_with_account(str(payload.get("password") or ""))
        elif action == "lock":
            result = lock_now()
        elif app_locked():
            self.send_locked()
            return
        elif action == "check":
            result = lock_unlock(str(payload.get("pin") or ""), open_it=False)
        elif action == "set":
            result = lock_set_pin(str(payload.get("pin") or ""), str(payload.get("current") or ""))
        elif action == "off":
            result = lock_turn_off(str(payload.get("current") or ""))
        elif action == "idle":
            result = lock_set_idle(payload.get("minutes"))
        else:
            self.send_json({"ok": False, "message": "없는 요청입니다."}, HTTPStatus.NOT_FOUND)
            return
        # 틀린 비밀번호는 오류가 아니라 '맞지 않음' 이다. 화면이 메시지·남은 횟수를 그대로 보여 주도록 200 으로 준다
        self.send_json(result)

    # ===== 체험 모드 (demo_mode) =====
    # 화면 서버가 바깥 서버에 묻는 라우트를 체험 중에는 여기서 먼저 받는다. 소켓 차단(demo_mode)은 빠뜨린 곳을 위한 안전망.
    DEMO_BLOCKED_GET = {
        "/api/mail/eml", "/api/mail/attachment", "/api/mail/draft", "/api/mail/big-upload", "/api/mail-image", "/api/drive/list", "/api/drive/get", "/api/drive/picked",
        "/api/place-search", "/api/fglp", "/api/seminars", "/api/ai/connections",
    }
    DEMO_BLOCKED_POST = {
        "/api/config", "/api/config/import", "/api/run", "/api/verify", "/api/refresh-deadlines", "/api/refresh-emails",
        "/api/update/apply", "/api/update/open-download", "/api/send-email", "/api/mail/save-draft",
        "/api/mail/big-cancel", "/api/drive/share", "/api/doctor/run", "/api/doctor/fix",
        "/api/mail/move", "/api/mail/folder-create", "/api/mail/translate", "/api/timetable/import-image",
        "/api/timetable/import-link", "/api/samsung-notes/send", "/api/samsung-notes/organize", "/api/organize-files",
        "/api/assignment/open", "/api/storage/cleanup", "/api/storage/trash-browser", "/api/google/credentials", "/api/google/connect",
        "/api/google/disconnect", "/api/drive/pick", "/api/gcal/sync-academic", "/api/gcal/sync", "/api/local-autosave/run",
        # 내 컴퓨터(문서·다운로드 폴더)에 가짜 자료를 쓰지 않는다
        "/api/save-local", "/api/export-ics",
        # AI CLI 는 바깥 서비스에 묻는다
        "/api/ai/search", "/api/ai/compose", "/api/ai/revise", "/api/ai/rewrite", "/api/ai/login",
        # 로그인 항목(LaunchAgents·~/.config/autostart)·운영체제 예약 작업에 쓰지 않는다
        "/api/autostart", "/api/background-sync",
        # Claude 연결(중계 서버 mcp.gudaling.dev)
        "/api/claude-link/enable", "/api/claude-link/pair", "/api/claude-link/revoke",
        # 나의 정보: 학생포털(my.dgist.ac.kr)에 로그인·조회
        "/api/my-info/connect", "/api/my-info/refresh", "/api/my-info/disconnect",
    }
    DEMO_MAIL_POST = {
        "/api/mark-read": "mark-read", "/api/mark-all-read": "mark-all-read", "/api/delete-email": "delete",
        "/api/restore-email": "restore", "/api/mail/star": "star",
    }

    def _demo_get(self, route: str) -> bool:
        if route == "/api/mail/folders":
            self.send_json({"ok": True, "folders": [
                {"raw": "INBOX", "name": "INBOX", "key": "inbox"}, {"raw": "Sent", "name": "Sent", "key": "sent"},
                {"raw": "Drafts", "name": "Drafts", "key": "draft"}, {"raw": "Trash", "name": "Trash", "key": "trash"},
            ]})
            return True
        if route == "/api/dgist-api/status":
            self.send_json({"ok": True, "hasKey": False, "demo": True, "message": demo_mode.BLOCK_MESSAGE})
            return True
        if route == "/api/update/check":
            import updater

            self.send_json({"ok": False, "current": updater.local_version(), "message": "체험 중에는 업데이트를 확인하지 않아요"})
            return True
        if route in self.DEMO_BLOCKED_GET:
            self.send_json({"ok": False, "demo": True, "message": demo_mode.BLOCK_MESSAGE}, HTTPStatus.CONFLICT)
            return True
        return False

    def _demo_post(self, route: str, workspace: UserWorkspace) -> bool:
        """체험 중 POST. 바깥 서버가 필요하면 막고, 메일 읽음·별표·휴지통은 체험 폴더의 emails.json 만 고친다."""
        if route in self.DEMO_BLOCKED_POST or (
            route == "/api/files/bulk" and str(self.read_body_json().get("action", "")) != "hide"
        ):
            self.send_json({"ok": False, "demo": True, "message": demo_mode.BLOCK_MESSAGE}, HTTPStatus.CONFLICT)
            return True
        if route == "/api/mail/discard-draft":
            self.send_json({"ok": True, "dropped": 0})
            return True
        action = self.DEMO_MAIL_POST.get(route)
        if action:
            payload = self.read_body_json()
            result = demo_mode.patch_mail(
                workspace.emails_log, action,
                payload.get("uids") if isinstance(payload.get("uids"), list) else payload.get("uid"),
                str(payload.get("folder", "inbox")),
                seen=payload.get("seen", True), starred=payload.get("starred", True),
                permanent=payload.get("permanent"),
            )
            self.send_json(result, HTTPStatus.OK if result.get("ok") else HTTPStatus.BAD_REQUEST)
            return True
        return False

    def toggle_demo(self) -> None:
        """POST /api/demo {on, lang}: 체험 모드를 켜고 끈다. 화면은 답을 받은 뒤 새로 고친다."""
        payload = self.read_body_json()
        if MULTI_USER_MODE:
            self.send_json({"ok": False, "message": "공유 웹사이트 모드에서는 쓸 수 없습니다."}, HTTPStatus.BAD_REQUEST)
            return
        turn_on = bool(payload.get("on"))
        if turn_on and not demo_mode.active():
            with task_lock:
                busy = any(t.get("running") for t in task_states.values())
            if busy:
                # 돌던 작업(진짜 계정)의 기록이 체험 화면에 섞이지 않게
                self.send_json({"ok": False, "message": "가져오는 중이에요. 끝나면 다시 눌러 주세요."}, HTTPStatus.CONFLICT)
                return
            lang = "en" if str(payload.get("lang", "")) == "en" else "ko"
            demo_mode.enable(AUTOSAVER_ROOT, lang, read_seed("seed_academic_calendar.json").get("years") or {})
        elif not turn_on and demo_mode.active():
            demo_mode.disable(AUTOSAVER_ROOT)
        # Claude 연결은 체험 중에 끊고, 끝나면 다시 잇는다 (체험 자료를 Claude 에 보이지 않는다)
        import claude_link

        claude_link.wake()
        # 경로가 바뀌었으니 화면 서버가 들고 있던 목록을 버린다
        for cache in (_files_cache, _emails_cache, _directory_cache, _people_cache, _course_staff_cache, _mail_store):
            cache.clear()
        self.send_json({"ok": True, **demo_mode.status()})

    def send_demo_index(self) -> bool:
        """체험 중·잠긴 동안의 첫 화면. 체험 중: <html data-demo> 를 달고(처음 그릴 때부터 체험 띠를 보이게) 바깥 글꼴을 뺀다.
        잠김: <html data-locked> 를 달아 첫 그림부터 잠금 화면만 보이게 하고, 고른 테마(다크)를 미리 칠하는 한 줄을 넣는다 —
        테마는 app.js 가 /api/ui-prefs 로 늦게 받아서, 그대로 두면 다크 테마 사람도 밝은 잠금 화면이 번쩍 보였다."""
        try:
            text = (WEB_ROOT / "index.html").read_text(encoding="utf-8")
        except OSError:
            return False
        if demo_mode.active():
            text = text.replace("<html ", '<html data-demo="1" ', 1)
            text = re.sub(r'\s*<link[^>]*id="webFonts"[^>]*>', "", text, count=1)
        if app_locked():
            theme = get_ui_prefs(self.get_workspace()).get("theme")
            theme = theme if theme in ("claude", "dark") else "auto"
            paint = (
                "<script>(function(t){if(t==='dark'||(t==='auto'&&window.matchMedia&&"
                "matchMedia('(prefers-color-scheme: dark)').matches))document.documentElement.dataset.theme='dark';})"
                f"({json.dumps(theme)});</script>"
            )
            text = text.replace("<html ", '<html data-locked="1" ', 1).replace("</head>", f"  {paint}\n  </head>", 1)
        BOOT.setdefault("page", time.time())
        body = text.encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        if self._accepts_gzip():
            body = gzip.compress(body, compresslevel=6)
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        return True

    def serve_mail_image(self, workspace: UserWorkspace, mail_id: str, index_raw: str) -> None:
        """메일 본문 안의 그림 한 장. 받아 둔 것이 없으면 그때 받아 온다."""
        try:
            index = int(index_raw)
        except ValueError:
            self.send_error(HTTPStatus.BAD_REQUEST)
            return
        mail = find_mail(workspace, mail_id)
        images = (mail or {}).get("inlineImages") or []
        if not mail or index < 0 or index >= len(images):
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        mime = images[index].get("type", "image/jpeg")
        path = mail_image_path(workspace, mail_id, index, mime)
        if not path.exists():
            try:
                ensure_mail_images(workspace, mail)
            except Exception:
                pass
        if not path.exists():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        body = path.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", mime or "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        # 같은 메일을 다시 열 때 또 받지 않도록
        self.send_header("Cache-Control", "private, max-age=86400")
        self.end_headers()
        self.wfile.write(body)

    @staticmethod
    def _stored_file(workspace: UserWorkspace, name: str) -> tuple[Path | None, dict, str]:
        """강의자료 이름 → (내 컴퓨터의 실제 파일, 메타데이터, 이름). 다운로드 폴더 밖이거나 없으면 파일은 None."""
        safe_name = Path(str(name)).name
        if not safe_name:
            return None, {}, ""
        download_path = get_download_path(workspace).resolve()
        metadata = read_json(workspace.file_metadata_log, {})
        meta = metadata.get(safe_name, {}) if isinstance(metadata, dict) else {}
        file_path = (download_path / stored_relpath(safe_name, meta)).resolve()
        if not file_path.is_relative_to(download_path) or not file_path.is_file():
            return None, meta, safe_name
        return file_path, meta, safe_name

    def serve_download(self, workspace: UserWorkspace, name: str) -> None:
        """다운로드 폴더의 파일을 첨부파일로 전송 (브라우저 모드용)."""
        file_path, meta, safe_name = self._stored_file(workspace, name)
        if not safe_name:
            self.send_json({"ok": False, "message": "파일 이름이 필요합니다."}, HTTPStatus.BAD_REQUEST)
            return
        if file_path is None:
            self.send_json({"ok": False, "message": "파일을 찾을 수 없습니다."}, HTTPStatus.NOT_FOUND)
            return
        display_name = str(meta.get("original_name", safe_name)) if isinstance(meta, dict) else safe_name

        from urllib.parse import quote

        body = file_path.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.send_header(
            "Content-Disposition",
            f"attachment; filename*=UTF-8''{quote(display_name)}",
        )
        self.end_headers()
        self.wfile.write(body)

    def send_html(self, title: str, message: str, success: bool = True) -> None:
        safe_title = html.escape(title)
        safe_message = html.escape(message)
        color = "#16945f" if success else "#b4232c"
        body = f"""<!doctype html>
<html lang="ko">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{safe_title}</title>
  <style>
    body {{ margin: 0; font-family: "Segoe UI", "Malgun Gothic", -apple-system, "Apple SD Gothic Neo", system-ui, sans-serif; background: #f7f8fb; color: #17202a; }}
    main {{ max-width: 680px; margin: 12vh auto; padding: 28px; border: 1px solid #d9e0e8; border-radius: 8px; background: white; }}
    h1 {{ margin: 0 0 10px; color: {color}; font-size: 26px; }}
    p {{ margin: 0 0 22px; color: #667085; line-height: 1.6; }}
    a {{ display: inline-flex; min-height: 38px; align-items: center; padding: 0 14px; border-radius: 8px; background: #b4232c; color: white; text-decoration: none; font-weight: 700; }}
  </style>
</head>
<body>
  <main>
    <h1>{safe_title}</h1>
    <p>{safe_message}</p>
    <a href="/">대시보드로 돌아가기</a>
  </main>
</body>
</html>""".encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _do_POST(self) -> None:
        if self.reject_bad_host():
            return
        if urlparse(self.path).path == "/api/mail/big-upload":
            if app_locked():
                self.close_connection = True  # 본문(최대 2GB)을 읽지 않고 답하니 연결은 닫는다
                self.send_locked()
                return
            self.receive_big_upload()
            return
        if not self.csrf_ok():
            self.send_json(
                {"ok": False, "message": "잘못된 요청입니다 (Content-Type: application/json 필요)."},
                HTTPStatus.FORBIDDEN,
            )
            return
        # 본문을 먼저 다 읽어 둔다(처리는 read_body_json 이 담아 둔 값을 쓴다). 체험 모드에서 막는 길처럼 본문을 안 읽고
        # 답하면, 연결을 닫을 때 읽지 않은 본문 때문에 운영체제가 연결을 끊어(RST) 화면이 답을 못 받았다
        # (2026-10-22 POST 점검에서 실측: WinError 10053).
        self.read_body_json()
        workspace = self.get_workspace()
        base_url = self.request_base_url()
        route = urlparse(self.path).path
        if route.startswith("/api/lock/"):
            self.handle_lock_post(route)
            return
        if route not in self.LOCK_OPEN_POST and app_locked():
            self.send_locked()
            return
        if route == "/api/demo":
            self.toggle_demo()
            return
        if demo_mode.active() and self._demo_post(route, workspace):
            return
        if route == "/api/config":
            payload = self.read_body_json()
            try:
                values = write_config(workspace, payload)
            except ValueError as exc:  # 깨진 설정 파일을 남겨 두지 못해 저장하지 않았을 때(_keep_broken_config)
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.CONFLICT)
                return
            if not MULTI_USER_MODE and "scheduleTime" in payload:
                # 매일 전체 확인 시각을 바꿨으면 앱을 꺼 둬도 도는 예약 시각도 함께 (schtasks 가 느려 뒤에서)
                threading.Thread(target=background_sync.refresh, args=(workspace.root, values), daemon=True).start()
            self.send_json({"ok": True, "config": safe_public_config(workspace), "values": bool(values)})
            return
        if route == "/api/run":
            payload = self.read_body_json()
            if payload.get("confirm") is not True:
                self.send_json(
                    {"ok": False, "message": "동기화 확인이 필요합니다."},
                    HTTPStatus.BAD_REQUEST,
                )
                return
            sync_mode = str(payload.get("mode", "fast")).lower()
            ok, message = start_task(workspace, "sync", sync_mode)
            if ok:
                message = "전체 동기화를 시작했습니다." if sync_mode == "full" else "빠른 동기화를 시작했습니다."
            self.send_json({"ok": ok, "message": message}, HTTPStatus.OK if ok else HTTPStatus.CONFLICT)
            return
        if route == "/api/boot-done":
            # 화면이 첫 새로고침을 마쳤다: 켤 때 걸린 시간을 남긴다 (record_boot_done)
            self.send_json(record_boot_done(workspace))
            return
        if route == "/api/verify":
            ok, message = start_task(workspace, "verify")
            self.send_json({"ok": ok, "message": message}, HTTPStatus.OK if ok else HTTPStatus.CONFLICT)
            return
        if route == "/api/refresh-deadlines":
            ok, message = start_task(workspace, "deadlines")
            self.send_json({"ok": ok, "message": message}, HTTPStatus.OK if ok else HTTPStatus.CONFLICT)
            return
        if route == "/api/refresh-emails":
            config = read_config(workspace)
            if config.get("SCHOOL_EMAIL") and not config.get("SCHOOL_EMAIL_PASSWORD"):
                # 넣어 둔 비밀번호를 저장소에서 못 꺼냈으면 '계정을 먼저 입력' 이 아니라 그 까닭을 말한다 (2026-10-22 맥)
                problem = secret_read_problems(workspace).get("SCHOOL_EMAIL_PASSWORD")
                if problem:
                    message = (KEYCHAIN_WAIT_MESSAGE if secret_store.waiting()
                               else secret_store.read_problem("학교 메일 비밀번호", problem))
                    self.send_json(
                        {"ok": False, "message": message},
                        HTTPStatus.BAD_REQUEST,
                    )
                    return
            if not config.get("SCHOOL_EMAIL") or not config.get("SCHOOL_EMAIL_PASSWORD"):
                self.send_json(
                    {"ok": False, "message": "설정 → 학교 이메일에서 계정을 먼저 입력해 주세요."},
                    HTTPStatus.BAD_REQUEST,
                )
                return
            ok, message = start_task(workspace, "emails")
            self.send_json({"ok": ok, "message": message}, HTTPStatus.OK if ok else HTTPStatus.CONFLICT)
            return
        if route == "/api/acknowledge-courses":
            state = acknowledge_courses(workspace)
            self.send_json({"ok": True, "pending": state["pending"]})
            return
        if route == "/api/update/apply":
            if MULTI_USER_MODE:
                self.send_json({"ok": False, "message": "공유 웹사이트 모드에서는 쓸 수 없습니다."}, HTTPStatus.BAD_REQUEST)
                return
            with task_lock:
                busy = any(t.get("running") for t in task_states.values())
            with notes_job_lock:
                busy = busy or bool(notes_job.get("running"))
            if busy:
                # 설치하려면 앱이 꺼져야 하는데, 그러면 돌던 동기화·Drive 올리기·삼성 노트 가져오기가 중간에 끊긴다
                # (맥 install.sh 는 남은 작업 프로세스를 pkill, Windows 설치 프로그램은 쓰이는 파일의 프로세스를 닫는다)
                self.send_json({"ok": False, "message": "가져오는 중이에요. 끝나면 다시 눌러 주세요."}, HTTPStatus.CONFLICT)
                return
            try:
                import updater

                def exit_for_installer() -> None:
                    # 설치 프로그램이 파일을 바꿀 수 있게 앱을 끈다. 화면이 '설치 중' 을 받아 갈 틈을 준다.
                    threading.Timer(2.0, lambda: os._exit(0)).start()

                self.send_json(updater.apply_update(on_ready_to_exit=exit_for_installer,
                                                    before_install=stop_workers_for_update))
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/update/open-download":
            # 맥: 앱이 스스로 설치하지 않고 새 DMG 를 받을 곳만 브라우저로 연다 (updater.open_manual_download).
            # 주소는 화면이 보낸 값이 아니라 updater 가 GitHub 릴리스에서 고른 것만 쓴다.
            if MULTI_USER_MODE:
                self.send_json({"ok": False, "message": "공유 웹사이트 모드에서는 쓸 수 없습니다."}, HTTPStatus.BAD_REQUEST)
                return
            try:
                import updater

                self.send_json(updater.open_manual_download())
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/send-email":
            payload = self.read_body_json()
            config = read_config(workspace)
            if not config.get("SCHOOL_EMAIL") or not config.get("SCHOOL_EMAIL_PASSWORD"):
                self.send_json(
                    {"ok": False, "message": "설정 → 학교 이메일에서 계정을 먼저 입력해 주세요."},
                    HTTPStatus.BAD_REQUEST,
                )
                return
            try:
                import email_reader

                attachments = payload.get("attachments")
                if not isinstance(attachments, list):
                    attachments = []
                result = email_reader.send_email(
                    to_addr=str(payload.get("to", "")),
                    subject=str(payload.get("subject", "")),
                    body=str(payload.get("body", "")),
                    cc=str(payload.get("cc", "")),
                    bcc=str(payload.get("bcc", "")),
                    html=bool(payload.get("html")),
                    in_reply_to=str(payload.get("inReplyTo", "")),
                    references=str(payload.get("references", "")),
                    attachments=attachments,
                    account=config.get("SCHOOL_EMAIL"),
                    password=config.get("SCHOOL_EMAIL_PASSWORD"),
                    host=config.get("SCHOOL_SMTP_HOST", "smtp.dgist.ac.kr"),
                    port=int(config.get("SCHOOL_SMTP_PORT", 465) or 465),
                    imap_host=config.get("SCHOOL_IMAP_HOST", "mail.dgist.ac.kr"),
                    draft_id=str(payload.get("draftId", "")),
                    replace_uid=_int_or_zero(payload.get("replaceUid")),
                )
                message = f"메일을 보냈습니다: {result['to']}"
                if result.get("refused"):
                    message += f" (서버가 거절한 주소: {', '.join(result['refused'])})"
                if not result.get("savedToSent"):
                    message += " · 보낸 편지함에 사본은 못 남겼어요"
                # 답장을 보냈으면 그 메일은 '답장할 메일' 에서 바로 뺀다 (보낸 편지함 사본은 다음 새로고침 때 온다)
                replied_to = str(payload.get("inReplyTo", "")).strip()
                if replied_to:
                    try:
                        mails = mail_snapshot(workspace).get("emails") or []
                        ids = [str(m.get("id")) for m in mails if isinstance(m, dict) and m.get("folder") == "inbox"
                               and str(m.get("messageId") or "").strip() == replied_to]
                        if ids:
                            mark_reply_state(workspace, "replied", ids)
                    except Exception as exc:
                        print(f"[메일] 답장한 메일을 적어 두지 못했습니다: {exc}")
                self.send_json({"ok": True, "message": message, **result})
            except Exception as exc:
                self.send_json({"ok": False, "message": f"메일 발송 실패: {exc}"}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/mail/discard-draft":
            payload = self.read_body_json()
            config = read_config(workspace)
            try:
                import email_reader

                n = email_reader.discard_draft(
                    str(payload.get("draftId", "")),
                    account=config.get("SCHOOL_EMAIL"),
                    password=config.get("SCHOOL_EMAIL_PASSWORD"),
                    imap_host=config.get("SCHOOL_IMAP_HOST", "mail.dgist.ac.kr"),
                    replace_uid=_int_or_zero(payload.get("replaceUid")),
                )
                self.send_json({"ok": True, "dropped": n})
            except Exception as exc:
                self.send_json({"ok": False, "message": f"임시저장본을 지우지 못했습니다: {exc}"}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/mail/big-cancel":
            # 쓰는 중에 뺀 큰 첨부: 올리는 중이면 멈추고, 다 올라갔으면 Drive 휴지통으로. 이 앱이 올린 것(job)만.
            payload = self.read_body_json()
            job = big_uploads.get(str(payload.get("job", "")))
            if not job or job.get("user_id") != workspace.user_id:
                self.send_json({"ok": False, "message": "이미 끝난 일이에요."}, HTTPStatus.BAD_REQUEST)
                return
            job["cancel"] = True
            try:
                if job.get("status") == "done" and job.get("id"):
                    trash_big_attachment(job["id"])
                    job["status"] = "cancelled"
                self.send_json({"ok": True})
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/drive/share":
            # Drive 에서 고른 25MB 넘는 파일은 내려받아 붙이지 않고 링크로 보낸다 — '링크가 있는 사람 보기' 로 연다
            payload = self.read_body_json()
            file_id = str(payload.get("id", "")).strip()
            try:
                service = drive_service_for_file(workspace, file_id)
                service.permissions().create(
                    fileId=file_id, body={"type": "anyone", "role": "reader"}, fields="id", supportsAllDrives=True
                ).execute()
                meta = service.files().get(fileId=file_id, fields="name,size,webViewLink", supportsAllDrives=True).execute()
                self.send_json({"ok": True, "name": meta.get("name"), "size": int(meta.get("size") or 0),
                                "link": meta.get("webViewLink") or f"https://drive.google.com/file/d/{file_id}/view"})
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/doctor/run":
            # 문제 점검: 인터넷·계정·메일 로그인·LMS·Google 을 차례로 시험해 근본 원인을 찾는다 (doctor.py, 뒤에서 돈다)
            import doctor

            # force: ['mail'] 이면 막 거절된 메일 계정도 한 번 시험한다 ('그래도 지금 시험' 단추).
            # 포트는 다른 Daling 이 함께 켜져 있는지 볼 때 나를 빼려고 넘긴다
            payload = self.read_body_json()
            force = tuple(str(f) for f in (payload.get("force") or []) if str(f) in ("mail",))
            try:
                own_port = int(self.server.server_address[1])
            except Exception:
                own_port = None
            self.send_json({"ok": True, **doctor.start(workspace, force, own_port)})
            return
        if route == "/api/doctor/fix":
            import doctor

            payload = self.read_body_json()
            files = payload.get("files")
            try:
                self.send_json(doctor.apply_fix(workspace, str(payload.get("op", "")), files if isinstance(files, list) else [],
                                                str(payload.get("kind", "")), str(payload.get("lane", ""))))
            except Exception as exc:
                self.send_json({"ok": False, "message": f"고치지 못했어요: {exc}"}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/mail/save-draft":
            # 임시저장을 서버의 '임시 보관함'에 넣는다 (웹메일·휴대폰에서도 이어서 쓰게)
            payload = self.read_body_json()
            config = read_config(workspace)
            if not config.get("SCHOOL_EMAIL") or not config.get("SCHOOL_EMAIL_PASSWORD"):
                self.send_json({"ok": False, "message": "학교 이메일 계정을 먼저 입력해 주세요."}, HTTPStatus.BAD_REQUEST)
                return
            try:
                import email_reader

                attachments = payload.get("attachments")
                result = email_reader.save_draft(
                    to_addr=str(payload.get("to", "")),
                    subject=str(payload.get("subject", "")),
                    body=str(payload.get("body", "")),
                    cc=str(payload.get("cc", "")),
                    bcc=str(payload.get("bcc", "")),
                    html=bool(payload.get("html")),
                    attachments=attachments if isinstance(attachments, list) else [],
                    account=config.get("SCHOOL_EMAIL"),
                    password=config.get("SCHOOL_EMAIL_PASSWORD"),
                    imap_host=config.get("SCHOOL_IMAP_HOST", "mail.dgist.ac.kr"),
                    draft_id=str(payload.get("draftId", "")),
                    replace_uid=_int_or_zero(payload.get("replaceUid")),
                )
                self.send_json({"ok": True, "message": "임시 보관함에 저장했습니다.", **result})
            except Exception as exc:
                self.send_json({"ok": False, "message": f"임시저장 실패: {exc}"}, HTTPStatus.BAD_REQUEST)
            return
        if route in ("/api/mark-read", "/api/mark-all-read", "/api/delete-email", "/api/restore-email"):
            payload = self.read_body_json()
            config = read_config(workspace)
            if not config.get("SCHOOL_EMAIL") or not config.get("SCHOOL_EMAIL_PASSWORD"):
                self.send_json({"ok": False, "message": "학교 이메일 계정을 먼저 입력해 주세요."}, HTTPStatus.BAD_REQUEST)
                return
            try:
                import email_reader

                uid = payload.get("uid")
                folder = str(payload.get("folder", "inbox"))
                many = payload.get("uids") if route == "/api/delete-email" else None
                if isinstance(many, list):
                    # 여러 통 지우기: 번호를 모르는(방금 휴지통으로 간) 메일은 빼고 한 번에
                    many = [int(u) for u in many if str(u).strip().isdigit()]
                    if not many:
                        self.send_json({"ok": False, "pendingTrash": True, "message": "방금 휴지통으로 옮긴 메일이에요. 메일을 다시 받은 뒤(잠시 뒤) 해 주세요."}, HTTPStatus.CONFLICT)
                        return
                    uid = many[0]
                if route != "/api/mark-all-read" and uid in (None, "", "null"):
                    self.send_json({"ok": False, "pendingTrash": True, "message": "방금 휴지통으로 옮긴 메일이에요. 메일을 다시 받은 뒤(잠시 뒤) 해 주세요."}, HTTPStatus.CONFLICT)
                    return
                if route == "/api/mark-read":
                    email_reader.mark_read(int(uid), folder, bool(payload.get("seen", True)))
                    patch_email_local(workspace, int(uid), folder, unread=not bool(payload.get("seen", True)))
                    self.send_json({"ok": True})
                elif route == "/api/mark-all-read":
                    result = email_reader.mark_all_read(folder)
                    patch_email_local(workspace, None, folder, unread=False, all_in_folder=True)
                    self.send_json({"ok": True, "message": f"{result['count']}개를 읽음으로 표시했습니다."})
                elif route == "/api/restore-email":
                    email_reader.restore_message(int(uid), folder)
                    patch_email_local(workspace, int(uid), folder, remove=True)
                    self.send_json({"ok": True, "message": "받은 편지함으로 되돌렸습니다."})
                else:  # delete
                    # 휴지통 안에서 지우는 것은 되돌릴 수 없다.
                    # 화면에서 한 번 더 확인받은 경우에만 permanent 가 온다.
                    permanent = bool(payload.get("permanent"))
                    target = many if isinstance(many, list) else int(uid)
                    result = email_reader.delete_message(target, folder, permanent)
                    if not result.get("ok") and result.get("needsConfirm"):
                        self.send_json(result)
                        return
                    if permanent:
                        patch_email_local(workspace, target, folder, remove=True)
                    else:
                        # 서버 휴지통에서의 새 번호는 이 서버(UIDPLUS 없음)가 알려 주지 않는다.
                        # 우선 이 컴퓨터에서 휴지통으로 옮겨 보여 주고, 메일을 다시 받아 진짜 번호로 바꾼다.
                        patch_email_local(workspace, target, folder, to_trash=True)
                        _refresh_mail_soon(workspace)
                    count = len(many) if isinstance(many, list) else 1
                    self.send_json({
                        "ok": True,
                        "count": count,
                        "message": ("완전히 지웠습니다." if permanent else "휴지통으로 옮겼습니다.") if count == 1
                        else (f"{count}통을 완전히 지웠습니다." if permanent else f"{count}통을 휴지통으로 옮겼습니다."),
                    })
            except Exception as exc:
                self.send_json({"ok": False, "message": f"작업 실패: {exc}"}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/pick-folder":
            if MULTI_USER_MODE:
                self.send_json(
                    {"ok": False, "message": "공유 웹사이트 모드에서는 폴더 선택을 사용할 수 없습니다."},
                    HTTPStatus.BAD_REQUEST,
                )
                return
            try:
                selected = pick_folder_dialog()
            except Exception as exc:
                self.send_json({"ok": False, "message": f"폴더 선택 실패: {exc}"}, HTTPStatus.BAD_REQUEST)
                return
            if not selected:
                self.send_json({"ok": False, "message": "폴더 선택이 취소되었습니다."})
                return
            self.send_json({"ok": True, "path": str(Path(selected))})
            return
        if route == "/api/selection":
            payload = self.read_body_json()
            saved = save_upload_selection(workspace, payload)
            self.send_json({"ok": True, **saved})
            return
        if route == "/api/timetable/import-image":
            try:
                import timetable_import
                payload = self.read_body_json()
                result = timetable_import.import_timetable_image(
                    str(payload.get("image", "")), str(payload.get("mime", "image/png"))
                )
                self.send_json(result)
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/timetable/import-link":
            try:
                import timetable_import
                payload = self.read_body_json()
                self.send_json(timetable_import.import_everytime(str(payload.get("url", ""))))
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/directory/import":
            try:
                payload = self.read_body_json() or {}
                self.send_json(import_directory(workspace, payload.get("people", [])))
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/mail/translate":
            try:
                import email_reader
                import translator

                payload = self.read_body_json()
                target = str(payload.get("id", ""))
                found = find_mail(workspace, target)
                if not found:
                    raise ValueError("메일을 찾지 못했습니다.")
                text = found.get("body") or found.get("snippet") or ""
                if not text.strip() and found.get("bodyHtml"):
                    text = email_reader.clean_html_to_text(found["bodyHtml"], 4000)
                # 2026-10-15: 설정에서 고른 AI CLI(Claude·Gemini·Codex)를 먼저 쓴다. 없거나 실패하면 예전 길로.
                import ai_cli

                profile = ai_cli.load_profile(workspace.root / "ai_profile.json")
                try:
                    # 실험실 스위치가 꺼져 있으면 AI CLI 로 보내지 않는다(예전 길로)
                    if not ai_cli.enabled(profile) or not ai_cli.pick(profile.get("provider") or None):
                        raise ai_cli.AIError("off or no cli")
                    res = ai_cli.translate(text, str(payload.get("target") or "ko"), profile.get("provider") or None,
                                           model=profile.get("model") or "")
                    result = {"text": res["text"], "engine": res.get("modelLabel") or ai_cli.LABELS[res["provider"]]}
                except ai_cli.AIError:
                    result = translator.translate(text)
                self.send_json({"ok": True, **result})
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/mail/reply-dismiss":
            # 답장할 메일에서 빼기 {id, undo}. 메일 서버에는 손대지 않고 데이터 폴더의 reply_state.json 에만 적는다
            payload = self.read_body_json()
            mail_id = str(payload.get("id") or "").strip()[:120]
            if not mail_id:
                self.send_json({"ok": False, "message": "어느 메일인지 알 수 없어요."}, HTTPStatus.BAD_REQUEST)
                return
            mark_reply_state(workspace, "dismissed", [mail_id], on=not payload.get("undo"))
            self.send_json({"ok": True, "id": mail_id, "dismissed": not payload.get("undo")})
            return
        if route in ("/api/mail/star", "/api/mail/move", "/api/mail/folder-create", "/api/mail/reminder"):
            try:
                import email_reader

                payload = self.read_body_json()
                if route in ("/api/mail/star", "/api/mail/move") and payload.get("uid") in (None, "", "null"):
                    self.send_json({"ok": False, "pendingTrash": True, "message": "방금 휴지통으로 옮긴 메일이에요. 메일을 다시 받은 뒤(잠시 뒤) 해 주세요."}, HTTPStatus.CONFLICT)
                    return
                if route == "/api/mail/star":
                    self.send_json(
                        email_reader.star_message(
                            int(payload.get("uid")),
                            str(payload.get("folder", "inbox")),
                            bool(payload.get("starred", True)),
                        )
                    )
                elif route == "/api/mail/move":
                    self.send_json(
                        email_reader.move_message(
                            int(payload.get("uid")),
                            str(payload.get("folder", "inbox")),
                            str(payload.get("target", "")),
                        )
                    )
                elif route == "/api/mail/folder-create":
                    self.send_json(email_reader.create_mail_folder(str(payload.get("name", ""))))
                else:  # reminder — 초안만 만들어 돌려준다 (보내기는 사용자가 확인 후)
                    target = str(payload.get("id", ""))
                    found = find_mail(workspace, target)
                    if not found:
                        raise ValueError("메일을 찾지 못했습니다.")
                    self.send_json({"ok": True, "draft": email_reader.build_reminder(found)})
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/samsung-notes/send":
            try:
                import samsung_notes

                payload = self.read_body_json()
                safe_name = Path(str(payload.get("name", ""))).name
                metadata = read_json(workspace.file_metadata_log, {})
                meta = metadata.get(safe_name, {}) if isinstance(metadata, dict) else {}
                root = get_download_path(workspace).resolve()
                source = (root / stored_relpath(safe_name, meta)).resolve()
                if not str(source).startswith(str(root)):
                    raise ValueError("파일을 찾을 수 없습니다.")
                course = str(meta.get("course", "")) if isinstance(meta, dict) else ""
                if not source.is_file():
                    raise ValueError("파일을 찾을 수 없습니다.")
                if not samsung_notes.is_supported(source):
                    raise ValueError("삼성 노트는 PDF 만 가져올 수 있습니다.")
                # 한 개짜리도 같은 흐름: 뒤에서 넣고 → 방금 생긴 노트를 과목 폴더로
                result = start_notes_job([(source, extract_course_label(course)[:60])])
                self.send_json(result, HTTPStatus.OK if result.get("ok") else HTTPStatus.CONFLICT)
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/files/bulk":
            # 고른 자료를 한꺼번에 처리한다 (Drive 업로드 / 삼성 노트 / 목록에서 빼기)
            try:
                payload = self.read_body_json()
                action = str(payload.get("action", ""))
                names = payload.get("names")
                if not isinstance(names, list) or not names:
                    raise ValueError("고른 자료가 없습니다.")

                metadata = read_json(workspace.file_metadata_log, {})
                if not isinstance(metadata, dict):
                    metadata = {}
                root = get_download_path(workspace).resolve()

                def resolve(raw_name: str):
                    safe = Path(str(raw_name)).name
                    meta = metadata.get(safe, {})
                    path = (root / stored_relpath(safe, meta)).resolve()
                    if not str(path).startswith(str(root)) or not path.is_file():
                        return None, None, None
                    return safe, meta, path

                done, failed, skipped = [], [], []
                fail_reason = ""  # 실패 까닭(사람 말). Drive 는 drive_uploader.last_error

                if action == "drive":
                    import drive_uploader
                    from drive_uploader import upload_to_drive_with_path

                    drive_uploader.last_error = ""

                    # 설정은 한 번만 읽는다 (파일마다 읽으면 수백 개를 고를 때 디스크·복호화가 그만큼 반복된다)
                    drive_layout = read_config(workspace).get("FOLDER_LAYOUT")
                    for raw_name in names:
                        safe, meta, path = resolve(raw_name)
                        if not path:
                            failed.append(str(raw_name))
                            continue
                        display = str(meta.get("original_name", safe)) if isinstance(meta, dict) else safe
                        course = str(meta.get("course", "기타")) if isinstance(meta, dict) else "기타"
                        try:
                            result = upload_to_drive_with_path(
                                str(path), display, course,
                                meta.get("folder_path") if isinstance(meta, dict) else None,
                                drive_layout,
                            )
                            # 올리기는 실패하면 예외 대신 '' 를 돌려준다. 예전엔 그것까지 '올렸습니다' 로 셌다
                            if not result:
                                failed.append(display)
                            else:
                                (skipped if result == "exists" else done).append(display)
                        except Exception:
                            failed.append(display)
                    if failed and not done and not skipped:
                        raise ValueError(f"Drive에 올리지 못했습니다. {drive_uploader.last_error or ''}".strip())
                    message = f"Drive에 {len(done)}개 올렸습니다."
                    if skipped:
                        message += f" 이미 있던 {len(skipped)}개는 건너뛰었습니다."
                    fail_reason = drive_uploader.last_error

                elif action == "notes":
                    import samsung_notes

                    if not samsung_notes.is_available():
                        raise ValueError("이 컴퓨터에 삼성 노트 앱이 없습니다.")
                    items = []
                    for raw_name in names:
                        safe, meta, path = resolve(raw_name)
                        if not path:
                            failed.append(str(raw_name))
                            continue
                        if not samsung_notes.is_supported(path):
                            skipped.append(path.name)
                            continue
                        course = str(meta.get("course", "")) if isinstance(meta, dict) else ""
                        items.append((path, extract_course_label(course)[:60]))
                    if not items:
                        raise ValueError("고른 자료 중에 PDF 가 없습니다. 삼성 노트는 PDF 만 가져올 수 있습니다.")
                    job = start_notes_job(items)
                    if not job.get("ok"):
                        raise ValueError(job.get("message", "삼성 노트에 넣지 못했습니다."))
                    self.send_json({**job, "skipped": len(skipped), "failed": len(failed)})
                    return

                elif action == "hide":
                    selection = get_upload_selection(workspace)
                    hidden = list(selection.get("hiddenFiles") or [])
                    for raw_name in names:
                        safe = Path(str(raw_name)).name
                        if safe not in hidden:
                            hidden.append(safe)
                            done.append(safe)
                    selection["hiddenFiles"] = hidden
                    save_upload_selection(workspace, selection)
                    message = f"{len(done)}개를 목록에서 뺐습니다. 파일은 그대로 있습니다."

                else:
                    raise ValueError("알 수 없는 작업입니다.")

                self.send_json(
                    {
                        "ok": True,
                        "done": len(done),
                        "skipped": len(skipped),
                        "failed": len(failed),
                        "message": message + (f" 실패 {len(failed)}개." if failed else "") + (f" {fail_reason}" if failed and fail_reason else ""),
                    }
                )
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/samsung-notes/organize":
            # 수동 정리 버튼 (자동 정리가 실패했을 때의 예비)
            # 삼성 노트로 보낸 PDF 들을 과목 이름 폴더로 정리한다.
            # 노트 제목은 보낸 파일 이름(확장자 뺀 것)과 같으므로 그것으로 짝을 짓는다.
            try:
                result = _notes_mapping_and_organize(workspace)
                self.send_json(result, HTTPStatus.OK if result.get("ok") else HTTPStatus.BAD_REQUEST)
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/organize-files":
            try:
                self.send_json(organize_downloads(workspace))
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/timetable/bulk":
            try:
                payload = self.read_body_json()
                self.send_json(save_timetable_bulk(workspace, payload.get("entries", []), bool(payload.get("replace"))))
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/timetable/lms-apply":
            # '시간표 편집' 의 내 LMS 과목에서 고른 과목 넣기 (apply_lms_timetable)
            try:
                ids = self.read_body_json().get("ids")
                self.send_json(apply_lms_timetable(workspace, ids if isinstance(ids, list) else []))
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/timetable/portal":
            # 포털 수강 목록대로 맞추기 {sig} / 그대로 두기 {sig, skip: true}
            try:
                body = self.read_body_json()
                self.send_json(apply_portal_timetable(workspace, str(body.get("sig", "")), bool(body.get("skip"))))
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/timetable/lms-seen":
            self.send_json(dismiss_lms_auto_notice(workspace))
            return
        if route.startswith("/api/timetable/plans/"):
            action = route.rpartition("/")[2]
            try:
                payload = self.read_body_json()
                if action == "save":
                    result = save_timetable_plan(workspace, payload)
                elif action == "delete":
                    result = delete_timetable_plan(workspace, str(payload.get("id") or ""))
                elif action == "order":
                    result = order_timetable_plans(workspace, payload.get("ids"))
                elif action == "apply":
                    result = apply_timetable_plan(workspace, str(payload.get("id") or ""))
                elif action == "recommend":
                    result = recommend_timetables(workspace, payload)
                else:
                    self.send_json({"ok": False, "message": "없는 요청입니다."}, HTTPStatus.NOT_FOUND)
                    return
                self.send_json(result)
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/timetable/save":
            try:
                self.send_json(save_timetable_entry(workspace, self.read_body_json()))
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/timetable/delete":
            try:
                eid = str(self.read_body_json().get("id", "")).strip()
                if not eid:
                    raise ValueError("삭제할 항목을 찾을 수 없습니다.")
                self.send_json(delete_timetable_entry(workspace, eid))
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/meal-events/register":
            # 체험 중에도 된다: 내 일정은 체험 폴더에 쓰고, 구글은 _google_calendar_ready 가 체험 중엔 False
            try:
                self.send_json(set_meal_registered(workspace, self.read_body_json()))
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/my-events/save":
            try:
                self.send_json(save_my_event(workspace, self.read_body_json()))
            except ValueError as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/shelves/save":
            try:
                self.send_json(save_shelves(workspace, self.read_body_json()))
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route in ("/api/my-info/connect", "/api/my-info/refresh", "/api/my-info/disconnect"):
            # 나의 정보: 포털 연결은 로그인 창을 띄워 사용자가 본인인증·2차 인증을 마치게 한다 (student_portal 설명)
            import student_portal

            if route.endswith("/connect"):
                config = read_config(workspace)
                ok, message = student_portal.start_connect(
                    workspace.root, str(config.get("LMS_ID") or ""), str(config.get("LMS_PASSWORD") or ""))
            elif route.endswith("/refresh"):
                ok, message = student_portal.start_refresh(workspace.root)
            else:
                student_portal.forget(workspace.root)
                ok, message = True, "포털 연결을 끊었어요. 모아 둔 정보는 남겨 둡니다."
            self.send_json({**student_portal.overview(workspace.root), "ok": ok, "message": message})
            return
        if route in ("/api/claude-link/enable", "/api/claude-link/pair", "/api/claude-link/revoke"):
            import claude_link

            payload = self.read_body_json()
            try:
                if route.endswith("/enable"):
                    result = claude_link.set_enabled(payload.get("on") is True)
                elif route.endswith("/pair"):
                    result = claude_link.pair()
                else:
                    result = claude_link.revoke(payload.get("grantId"), payload.get("all") is True)
                self.send_json({"ok": True, **result})
            except claude_link.LinkError as exc:
                self.send_json({"ok": False, "message": exc.message or "Claude 연결을 바꾸지 못했어요."}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/mail/open-link":
            try:
                self.send_json(open_mail_link(self.read_body_json()))
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/open-url":
            try:
                self.send_json(open_external_url(self.read_body_json()))
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/clipboard":
            # 인증번호 복사 단추 (app.js copyAuthCode). 화면의 navigator.clipboard 대신 운영체제에 직접 넣어
            # Win+V 기록·클라우드 클립보드에 남기지 않는다(system_clipboard). 번호만 받으므로 짧게 자른다
            text = str(self.read_body_json().get("text") or "").strip()[:64]
            if MULTI_USER_MODE or not text:
                self.send_json({"ok": False})
                return
            import system_clipboard

            self.send_json({"ok": system_clipboard.copy_text(text, sensitive=True)})
            return
        if route == "/api/presence":
            # 앱을 보고 있는지 (메일 자동 확인 주기, effective_minutes)
            PRESENCE.update(viewing=bool(self.read_body_json().get("viewing")), at=time.time())
            self.send_json({"ok": True})
            return
        if route == "/api/background-sync":
            try:
                if MULTI_USER_MODE:
                    raise ValueError("공유 웹사이트 모드에서는 쓰지 않습니다.")
                on = bool(self.read_body_json().get("on"))
                # 설정 저장이 된 뒤에 예약을 바꾼다. 예전엔 예약부터 바꾸고 저장이 거절되면(설정 파일을 못 엶) 예약만
                # 바뀐 채 400 이었다(2026-12-23 검토 8). 예약을 못 바꾸면 저장한 값을 되돌린다
                before = read_config(workspace, strict=True)
                was = before.get("BACKGROUND_SYNC", True) is not False
                values = write_config(workspace, {"backgroundSync": on})
                result = background_sync.apply(workspace.root, on, str(values.get("SCHEDULE_TIME", "08:00")))
                if not result.get("ok") and was != on:
                    try:
                        write_config(workspace, {"backgroundSync": was})
                    except ValueError:
                        pass  # 다음에 켤 때 refresh 가 설정대로 다시 맞춘다
                self.send_json(result, HTTPStatus.OK if result.get("ok") else HTTPStatus.BAD_REQUEST)
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/autostart":
            try:
                if MULTI_USER_MODE:
                    raise ValueError("공유 웹사이트 모드에서는 쓰지 않습니다.")
                result = autostart.set_enabled(bool(self.read_body_json().get("on")))
                self.send_json(result, HTTPStatus.OK if result.get("ok") else HTTPStatus.BAD_REQUEST)
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/open-app-url":
            # 맥 앱 창(WKWebView)은 window.open 을 무시한다 — pywebview cocoa 는 링크를 '눌렀을 때' 만 바깥 브라우저로
            # 넘긴다(2026-10-21 점검). 그래서 맥에서 강의자료 열기·강의계획서·메일 .eml 저장이 아무 반응이 없었다.
            # 이 앱 서버의 정해진 길만 기본 브라우저로 연다(Windows·리눅스 창은 window.open 이 이미 이렇게 한다).
            try:
                path = str(self.read_body_json().get("path") or "")
                if not path.startswith(("/api/file?", "/api/mail/eml?", "/api/deadlines.ics")) or "\n" in path:
                    raise ValueError("열 수 없는 주소입니다.")
                if MULTI_USER_MODE:
                    raise ValueError("공유 웹사이트 모드에서는 쓰지 않습니다.")
                url = f"http://127.0.0.1:{self.server.server_address[1]}{path}"
                self.send_json({"ok": True, "opened": bool(webbrowser.open(url))})
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/open-file":
            # 강의자료 '열기'는 이미 내 컴퓨터에 있는 파일을 기본 앱(PDF 보기·한컴·파워포인트)으로 바로 연다.
            # 예전엔 /api/file(첨부파일로 보내기)을 창에 띄워 '다운로드'가 한 번 더 일어났다
            # (2026-10-27 사용자: '로컬에 저장돼 있다며, 바로 오픈이 아니잖아').
            try:
                if MULTI_USER_MODE:
                    raise ValueError("공유 웹사이트 모드에서는 쓰지 않습니다.")
                file_path, _meta, safe_name = self._stored_file(workspace, self.read_body_json().get("name") or "")
                if file_path is None:
                    raise FileNotFoundError("내 컴퓨터에서 이 파일을 찾지 못했어요. 자료를 다시 받아 주세요.")
                if os.name == "nt":
                    os.startfile(str(file_path))
                elif sys.platform.startswith("linux"):
                    import linux_support

                    if not linux_support.open_external(str(file_path)):
                        raise RuntimeError("파일을 열 프로그램을 찾지 못했어요 (xdg-open 없음)")
                else:
                    subprocess.Popen(["open", str(file_path)])
                self.send_json({"ok": True, "path": str(file_path)})
            except FileNotFoundError as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.NOT_FOUND)
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/assignment/open":
            try:
                self.send_json(open_assignment_page(workspace, self.read_body_json()))
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/storage/cleanup":
            try:
                self.send_json(cleanup_storage(workspace, self.read_body_json()))
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/storage/trash-browser":
            try:
                result = trash_old_browser(workspace)
                self.send_json(result, HTTPStatus.OK if result.get("ok") else HTTPStatus.CONFLICT)
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/google/credentials":
            # 다른 컴퓨터에서도 구글 로그인을 할 수 있게, credentials.json 을
            # 앱 화면에서 직접 넣는다. 이 파일은 배포판에 넣지 않는다.
            # (들어 있으면 받은 사람이 내 앱 이름으로 동의 화면을 띄울 수 있다)
            try:
                self.send_json(save_google_credentials(self.read_body_json()))
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/config/import":
            try:
                self.send_json(import_settings(workspace, self.read_body_json()))
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/my-events/delete":
            try:
                payload = self.read_body_json()
                event_id = str(payload.get("id", "")).strip()
                if not event_id:
                    raise ValueError("삭제할 일정을 찾을 수 없습니다.")
                self.send_json(delete_my_event(workspace, event_id))
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/restart":
            # 업데이트한 파이썬 코드는 프로세스를 다시 띄워야 반영된다.
            # (파일만 새로 받아도 이미 메모리에 올라온 모듈은 그대로다)
            try:
                self.send_json({"ok": True, "message": "앱을 다시 시작합니다."})
                threading.Thread(target=_restart_process, daemon=True).start()
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/gcal/sync-academic":
            try:
                import calendar_sync

                config = read_config(workspace)
                if not workspace.token_path.exists():
                    raise RuntimeError("먼저 설정에서 구글 계정을 연결해 주세요.")
                if not calendar_sync.has_calendar_scope(str(workspace.token_path)):
                    raise RuntimeError(
                        "구글 캘린더 권한이 없습니다. 설정에서 구글 계정을 다시 연결해 주세요."
                    )
                payload = self.read_body_json() or {}
                data = get_academic_calendar(workspace, payload.get("year"))
                events = data.get("events", [])
                # 학부만 보기로 해 뒀으면 대학원 전용 일정은 올리지 않는다
                if payload.get("undergraduateOnly"):
                    events = [e for e in events if e.get("kind") != "대학원"]
                result = calendar_sync.sync_academic_events(
                    events,
                    calendar_name=config.get("GCAL_ACADEMIC_NAME", "DGIST 학사일정"),
                    token_path=str(workspace.token_path),
                )
                self.send_json(result)
            except Exception as exc:
                self.send_json({"ok": False, "message": _google_error_text(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/gcal/sync":
            try:
                import calendar_sync

                config = read_config(workspace)
                if not workspace.token_path.exists():
                    raise RuntimeError("먼저 설정에서 구글 계정을 연결해 주세요.")
                if not calendar_sync.has_calendar_scope(str(workspace.token_path)):
                    raise RuntimeError(
                        "구글 캘린더 권한이 없습니다. 설정에서 구글 계정을 다시 연결해 주세요."
                    )
                skip = _meal_registered_mail_ids(workspace)  # 창고에서 신청한 행사는 따로 들어가 있다
                emails = [m for m in get_emails(workspace).get("emails", []) if m.get("calendar") and str(m.get("id")) not in skip]
                result = calendar_sync.sync_email_events(
                    emails,
                    calendar_name=config.get("GCAL_CALENDAR_NAME", "DGIST 메일 일정"),
                    token_path=str(workspace.token_path),
                )
                try:
                    retry_meal_google_deletes(workspace)  # 신청을 풀었는데 구글에 남은 밥 행사도 이때 다시 지운다
                except Exception as exc:
                    print(f"[밥 행사] 남은 구글 일정을 다시 지우지 못했습니다: {exc}")
                self.send_json(result)
            except Exception as exc:
                self.send_json({"ok": False, "message": _google_error_text(exc)}, HTTPStatus.BAD_REQUEST)
            return

        if route == "/api/drive/pick":
            # Drive 전체·공유 문서함에서 첨부할 파일을 구글 고르기 창으로 (create_drive_pick_url). 결과는 /api/drive/picked
            try:
                payload = self.read_body_json()
                auth_url, pick_state = create_drive_pick_url(workspace, base_url, getattr(self, "_session_token", None))
                opened = False
                if payload.get("openBrowser") and not MULTI_USER_MODE:
                    try:
                        opened = webbrowser.open(auth_url)
                    except Exception:
                        opened = False
                self.send_json({"ok": True, "authUrl": auth_url, "state": pick_state, "openedInBrowser": opened})
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return

        if route == "/api/google/connect":
            try:
                payload = self.read_body_json()
                status = get_google_oauth_status(workspace, base_url)
                if not status["credentialsExists"]:
                    raise FileNotFoundError("Google OAuth 클라이언트를 먼저 준비해 주세요.")
                auth_url = create_google_oauth_url(
                    workspace,
                    base_url,
                    getattr(self, "_session_token", None),
                )
                # 데스크톱 앱(WebView)에서는 구글이 임베디드 브라우저 로그인을 막으므로
                # 시스템 기본 브라우저를 대신 띄운다.
                opened = False
                if payload.get("openBrowser") and not MULTI_USER_MODE:
                    try:
                        opened = webbrowser.open(auth_url)
                    except Exception:
                        opened = False
                self.send_json(
                    {
                        "ok": True,
                        "authUrl": auth_url,
                        "openedInBrowser": opened,
                        "requiredRedirectUri": choose_google_redirect_uri(base_url),
                        "redirectHint": (
                            "redirect_uri_mismatch가 뜨면 Google Cloud Console에 requiredRedirectUri를 "
                            "정확히 추가해 주세요."
                        ),
                    }
                )
            except FileNotFoundError as exc:
                self.send_json(
                    {
                        "ok": False,
                        "message": str(exc),
                    },
                    HTTPStatus.BAD_REQUEST,
                )
            except Exception as exc:
                self.send_json(
                    {
                        "ok": False,
                        "message": str(exc),
                    },
                    HTTPStatus.BAD_REQUEST,
                )
            return
        if route == "/api/google/disconnect":
            ok, message = disconnect_google_oauth(workspace)
            self.send_json({"ok": ok, "message": message})
            return
        if route == "/api/stop":
            body = self.read_body_json() or {}
            ok, message = stop_task(workspace, str(body.get("lane", "")) if isinstance(body, dict) else "")
            self.send_json({"ok": ok, "message": message}, HTTPStatus.OK if ok else HTTPStatus.CONFLICT)
            return
        if route == "/api/tutorial/done":
            self.send_json(mark_tutorial_done(workspace, self.read_body_json()))
            return
        if route == "/api/tutorial/view":
            self.send_json(mark_tutorial_view(workspace, self.read_body_json()))
            return
        if route in ("/api/mail/me", "/api/mail/flow"):
            try:
                payload = self.read_body_json() or {}
                self.send_json(save_mail_me(workspace, payload) if route == "/api/mail/me" else mail_flow_for(workspace, payload))
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/ai/login":
            # 설정 'AI 연결' 카드: 그 CLI 의 로그인 창 띄우기
            import ai_cli

            try:
                payload = self.read_body_json() or {}
                provider = str(payload.get("provider") or "")
                if provider not in ai_cli.PROVIDERS:
                    raise ValueError("모르는 AI 예요.")
                self.send_json(ai_cli.open_login(provider))
            except (ai_cli.AIError, ValueError) as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route in ("/api/ai/profile", "/api/ai/search", "/api/ai/compose", "/api/ai/revise", "/api/ai/rewrite"):
            # AI CLI 도우미 (ai_cli.py). 답이 10초쯤 걸리지만 서버가 요청마다 스레드를 써서 화면은 멈추지 않는다.
            import ai_cli

            profile_path = workspace.root / "ai_profile.json"
            try:
                payload = self.read_body_json() or {}
                if route == "/api/ai/profile":
                    self.send_json({"ok": True, "profile": ai_cli.save_profile(profile_path, payload)})
                    return
                profile = ai_cli.load_profile(profile_path)
                # 실험실 켜기 스위치는 없앴다(2026-10-20 사용자: '어차피 /ai 쳐서 쓸 거니까'). AI 는 사용자가 /ai·단추로
                # 부를 때만 돈다는 원칙은 그대로라, 따로 켜 둘 필요가 없다.
                provider = profile.get("provider") or None
                model = profile.get("model") or ""
                # '/ai with opus5.5 [ … ]' 처럼 이번 한 번만 고른 모델. 아는 CLI·안전한 글자일 때만 받는다(인자로 넘어감)
                once_provider = str(payload.get("provider") or "")
                once_model = str(payload.get("model") or "")
                if once_provider in ai_cli.PROVIDERS:
                    provider = once_provider
                    model = once_model if ai_cli._SAFE_MODEL.match(once_model or "x") and once_model else ""
                if route == "/api/ai/search":
                    index = payload.get("index") if isinstance(payload.get("index"), list) else []
                    res = ai_cli.search(str(payload.get("query") or ""), index, provider, model=model)
                elif route == "/api/ai/compose":
                    # 메일 쓰기 옆 창: 부탁 한 마디 → 받는 사람·참조·제목·본문 (모자라면 되묻기)
                    self.send_json(mail_ai_compose(workspace, payload, provider, model))
                    return
                elif route == "/api/ai/revise":
                    # 다 쓴 메일 고치기 (옆 창의 이어지는 말, 본문의 '/ai 지시')
                    self.send_json(mail_ai_revise(workspace, payload, provider, model))
                    return
                else:
                    # 본문에서 끌어 고른 부분만 고치기 (고른 자리에 댓글 달듯)
                    flow = payload.get("flow") if isinstance(payload.get("flow"), dict) else {}
                    res = ai_cli.rewrite_part(str(payload.get("instruction") or ""), str(payload.get("selection") or ""),
                                              str(payload.get("before") or ""), str(payload.get("after") or ""), flow,
                                              provider, model=model, subject=str(payload.get("subject") or ""),
                                              quote=str(payload.get("quote") or ""))
                res["engine"] = res.get("modelLabel") or ai_cli.LABELS.get(res.get("provider"), "")
                self.send_json(res)
            except ai_cli.AIError as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/window":
            # 앱 상단 바의 최소화·최대화·닫기 단추, 맥은 끌 곳 알림(regions)
            body = self.read_body_json()
            body = body if isinstance(body, dict) else {}
            action = str(body.get("action") or "")
            self.send_json(_window_chrome_call(action, body))
            return
        if route == "/api/ui-prefs":
            try:
                self.send_json(save_ui_prefs(workspace, self.read_body_json()))
            except ValueError as exc:
                self.send_json({"ok": False, "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/whats-new/seen":
            payload = self.read_body_json()
            self.send_json(mark_whats_new_seen(workspace, str(payload.get("version", ""))))
            return
        if route == "/api/local-autosave/run":
            if MULTI_USER_MODE:
                self.send_json({"ok": False, "message": "공유 웹사이트 모드에서는 쓸 수 없습니다."}, HTTPStatus.BAD_REQUEST)
                return
            payload = self.read_body_json()
            mode = str(payload.get("mode") or "").strip().lower() or None
            if mode is not None and mode not in ("current", "all"):
                mode = None
            result = start_local_save_job(workspace, mode)
            self.send_json(result, HTTPStatus.OK if result.get("ok") else HTTPStatus.CONFLICT)
            return
        if route == "/api/save-local":
            if MULTI_USER_MODE:
                self.send_json(
                    {"ok": False, "message": "공유 웹사이트 모드에서는 /api/file 다운로드를 사용해 주세요."},
                    HTTPStatus.BAD_REQUEST,
                )
                return
            payload = self.read_body_json()
            names = payload.get("names")
            if not isinstance(names, list):
                names = [payload.get("name", "")]

            download_path = get_download_path(workspace).resolve()
            metadata = read_json(workspace.file_metadata_log, {})
            if not isinstance(metadata, dict):
                metadata = {}
            target_dir = get_local_save_dir(workspace)
            target_dir.mkdir(parents=True, exist_ok=True)

            import shutil

            saved = []
            failed = []
            for raw_name in names:
                safe_name = Path(str(raw_name)).name
                meta = metadata.get(safe_name, {})
                source = (download_path / stored_relpath(safe_name, meta)).resolve()
                if not safe_name or not str(source).startswith(str(download_path)) or not source.is_file():
                    failed.append(safe_name or str(raw_name))
                    continue
                display_name = str(meta.get("original_name", safe_name)) if isinstance(meta, dict) else safe_name
                # 문서\Daling 파일 정리\<과목>\(<LMS 하위 폴더>)\ 로 담는다 (자동 저장·Drive 와 같은 정리 방식)
                course = str(meta.get("course", "")) if isinstance(meta, dict) else ""
                sub = layout_subfolders(
                    meta.get("folder_path") if isinstance(meta, dict) else None,
                    read_config(workspace).get("FOLDER_LAYOUT"),
                )
                course_dir = (target_dir / _safe_folder(extract_course_label(course))).joinpath(*sub)
                os.makedirs(_long_path(course_dir), exist_ok=True)
                target = course_dir / display_name
                stem, suffix = target.stem, target.suffix
                counter = 2
                while os.path.exists(_long_path(target)):
                    target = course_dir / f"{stem} ({counter}){suffix}"
                    counter += 1
                shutil.copy2(_long_path(source), _long_path(target))
                saved.append(target.name)

            if not saved:
                self.send_json({"ok": False, "message": "파일을 찾을 수 없습니다."}, HTTPStatus.NOT_FOUND)
                return
            message = (
                f"'{target_dir}'에 저장했습니다: {saved[0]}"
                if len(saved) == 1
                else f"'{target_dir}'에 {len(saved)}개 파일을 저장했습니다."
            )
            if failed:
                message += f" (실패 {len(failed)}건)"
            self.send_json({"ok": True, "saved": saved, "failed": failed, "message": message})
            return
        if route == "/api/export-ics":
            if MULTI_USER_MODE:
                self.send_json(
                    {"ok": False, "message": "공유 웹사이트 모드에서는 /api/deadlines.ics 다운로드를 사용해 주세요."},
                    HTTPStatus.BAD_REQUEST,
                )
                return
            content = build_deadlines_ics(workspace)
            target_dir = get_local_save_dir(workspace)
            target_dir.mkdir(parents=True, exist_ok=True)
            target = target_dir / "dgist-deadlines.ics"
            counter = 2
            while target.exists():
                target = target_dir / f"dgist-deadlines ({counter}).ics"
                counter += 1
            atomic_write_text(target, content, encoding="utf-8")
            self.send_json(
                {"ok": True, "savedTo": str(target), "message": f"다운로드 폴더에 저장했습니다: {target.name}"}
            )
            return
        if route == "/api/open-downloads":
            if MULTI_USER_MODE:
                self.send_json(
                    {
                        "ok": False,
                        "message": "공유 웹사이트 모드에서는 서버의 다운로드 폴더를 직접 열 수 없습니다.",
                    },
                    HTTPStatus.BAD_REQUEST,
                )
                return
            download_path = get_download_path(workspace)
            download_path.mkdir(parents=True, exist_ok=True)
            # os.startfile 은 윈도우에만 있다. 맥은 open, 리눅스는 xdg-open.
            if os.name == "nt":
                os.startfile(str(download_path))
            elif sys.platform.startswith("linux"):
                # 묶은 앱의 라이브러리 경로를 파일 관리자에 물려주지 않게 (linux_support 머리말)
                import linux_support

                if not linux_support.open_external(str(download_path)):
                    self.send_json(
                        {"ok": False, "message": "다운로드 폴더를 열지 못했어요 (xdg-open 없음)"},
                        HTTPStatus.BAD_REQUEST,
                    )
                    return
            else:
                subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(download_path)])
            self.send_json({"ok": True})
            return
        self.send_json({"ok": False, "message": "Not found"}, HTTPStatus.NOT_FOUND)


def main() -> None:
    ensure_data_files(workspace_for_user("local"))
    host = os.environ.get("AUTOSAVER_UI_HOST", "127.0.0.1")
    port = int(os.environ.get("AUTOSAVER_UI_PORT") or os.environ.get("PORT") or "8765")
    server = ThreadingHTTPServer((host, port), DashboardHandler)
    display_host = "127.0.0.1" if host in {"0.0.0.0", "::"} else host
    url = PUBLIC_BASE_URL or f"http://{display_host}:{port}"
    print(f"DGIST LMS AutoSaver UI: {url}")
    print(f"Mode: {'multi-user' if MULTI_USER_MODE else 'single-user'}")
    print("Press Ctrl+C to stop.")
    if os.environ.get("AUTOSAVER_OPEN_BROWSER", "1").lower() not in {"0", "false", "no", "off"}:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping UI server...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
