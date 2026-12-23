# ===== Google Drive 업로드 =====
import os
import re
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from runtime_config import GOOGLE_CLIENT_SECRETS_PATH, GOOGLE_SCOPES, GOOGLE_TOKEN_PATH
from folder_layout import DRIVE_ROOT_FOLDER, LEGACY_DRIVE_ROOT_FOLDERS, lms_subfolders, normalize_layout
from calendar_sync import GOOGLE_APP_BROKEN, google_app_broken

# Drive만 쓰지만, 권한 목록은 앱 전체와 같아야 한다.
# 여기서 Drive 권한만 요청하면 로그인할 때 token.json이 덮어써져
# 캘린더 권한이 사라진다.
SCOPES = GOOGLE_SCOPES
CREDENTIALS_PATH = GOOGLE_CLIENT_SECRETS_PATH
TOKEN_PATH = GOOGLE_TOKEN_PATH
ROOT_FOLDER = DRIVE_ROOT_FOLDER  # folder_layout 에 둔다 (화면 서버가 구글 라이브러리 없이 읽게)


def drive_folder_name(course_name):
    """'일반화학Ⅰ (General chemistryⅠ )_03[ 2026_1학기 ]' → '일반화학Ⅰ'."""
    text = str(course_name or '').strip()
    if '(' in text:
        head = text.split('(', 1)[0].strip()
        if head:
            text = head
    if '[' in text:
        text = text.split('[', 1)[0].strip()
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', text).strip(' ._')
    return (text or '기타')[:60]


# 앱이 만든 폴더에 붙이는 표시(appProperties). drive.file 권한이라 앱이 만든 것에만 붙일 수 있다.
# 값은 키와 합쳐 124바이트까지라, 과목 이름(한글이면 금방 넘는다) 대신 해시를 적는다.
ROOT_MARK = 'dalingRoot'
COURSE_MARK = 'dalingCourse'
_SEMESTER_RE = re.compile(r'\[\s*(\d{4})[_\s-]*(\d)\s*학기')
_known_courses = None  # 같은 Drive 폴더 이름이 되는 과목을 가리려고 아는 과목 전부 (set_known_courses)
_course_cache = {}


def _course_mark(course_name):
    import hashlib
    return hashlib.sha1(str(course_name or '').encode('utf-8')).hexdigest()[:16]


def _semester(course_name):
    """'…[ 2026_1학기 ]' → (2026, 1). 없으면 (0, 0)."""
    m = _SEMESTER_RE.search(str(course_name or ''))
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


def _course_suffix(course_name, siblings=()):
    """'체육 (2026-1학기)' 의 괄호 안. 같은 학기 같은 이름 과목이 또 있으면 분반까지 붙인다."""
    year, term = _semester(course_name)
    m = re.search(r'_(\d{1,3})\s*(?:\[|$)', str(course_name or ''))
    section = f"{m.group(1)}분반" if m else ''
    if not year:
        return section or _course_mark(course_name)[:6]
    label = f"{year}-{term}학기"
    if any(_semester(c) == (year, term) for c in siblings):
        label += f" {section or _course_mark(course_name)[:6]}"
    return label


def set_known_courses(names):
    """이번 동기화가 아는 과목 이름 전부. 이름이 같은 Drive 폴더가 되는 과목끼리 누가 원래 이름을 쓸지 정한다."""
    global _known_courses
    _known_courses = sorted({str(n) for n in (names or []) if n})
    _course_cache.clear()


def _known_course_names():
    """set_known_courses 를 부르지 않은 곳(화면의 'Drive에 올리기')은 자료 기록에서 과목을 모은다."""
    if _known_courses is not None:
        return _known_courses
    import json
    from runtime_config import FILE_METADATA_LOG
    try:
        with open(FILE_METADATA_LOG, encoding='utf-8') as f:
            meta = json.load(f)
    except (OSError, ValueError):
        return []
    return sorted({str(v.get('course')) for v in meta.values() if isinstance(v, dict) and v.get('course')})

_service = None
_folder_cache = {}
_root_id = None
# 마지막 업로드 실패의 까닭(사람 말). 예전엔 실패하면 콘솔에 한 줄 찍고 '' 를 돌려줄 뿐이라,
# 자료 화면 'Drive에 올리기' 는 실패한 것까지 'N개 올렸습니다' 로 셌고 동기화 요약에도 실패가 없었다.
last_error = ""
# 구글이 잠깐 막을 때(429·5xx·사용량 한도 403)는 googleapiclient 가 기다렸다 다시 보낸다.
# 처음 연결한 PC 는 수백 개를 한꺼번에 올려 한도에 걸리기 쉽다.
RETRIES = 4

class DriveLoginRequired(RuntimeError):
    """구글 로그인이 없거나 끊겨서, 창을 띄우지 않고는 드라이브를 쓸 수 없다."""


class DriveAppBroken(DriveLoginRequired):
    """앱 쪽 구글 설정(OAuth 클라이언트·Cloud 프로젝트)이 지워졌다. 다시 로그인해도 낫지 않는다."""


def drive_scope_granted():
    """token.json 에 Drive(drive.file) 권한이 실제로 있는지.

    구글 동의 화면은 권한마다 체크 칸이 있어, 캘린더만 체크하고 넘어가도 연결은 된다(runtime_config.granted_token_json).
    그러면 토큰은 멀쩡해도 Drive 요청은 모두 403(insufficient authentication scopes)으로 거절된다.
    'scopes' 가 없는 아주 예전 토큰은 있다고 본다(그때는 권한을 나눠 고를 수 없었다).
    """
    import json

    try:
        with open(TOKEN_PATH, encoding='utf-8') as f:
            data = json.load(f)
    except (OSError, ValueError):
        return False
    scopes = data.get('scopes') if isinstance(data, dict) else None
    if not scopes:
        return True
    if isinstance(scopes, str):
        scopes = scopes.split()
    return any(s in scopes for s in (
        'https://www.googleapis.com/auth/drive.file',
        'https://www.googleapis.com/auth/drive',
    ))


def explain_error(exc):
    """Drive 오류를 사람 말로. 화면·동기화 기록에 그대로 보인다."""
    text = str(exc)
    if google_app_broken(text):
        # 프로젝트 삭제(403)·클라이언트 삭제(401 deleted_client). 다시 로그인해도 낫지 않으므로 재연결을 시키지 않는다
        return GOOGLE_APP_BROKEN
    if isinstance(exc, DriveLoginRequired):
        return text
    status = getattr(getattr(exc, 'resp', None), 'status', None)
    low = text.lower()
    if 'insufficient' in low and ('scope' in low or 'permission' in low):
        return "Drive 권한이 없습니다. 설정 › 연결된 계정에서 구글을 다시 연결하고 Drive 칸에 체크해 주세요."
    if 'storagequotaexceeded' in low.replace(' ', '') or 'quota has been exceeded' in low:
        return "구글 Drive 저장 공간이 가득 찼습니다."
    if status in (429,) or 'ratelimit' in low.replace(' ', '') or 'rate limit' in low:
        return "구글이 잠시 요청을 막았습니다(사용량 한도). 다음 동기화 때 이어서 올립니다."
    if 'invalid_grant' in low or status == 401:
        return "구글 연결이 끊겼습니다. 설정 › 연결된 계정에서 다시 연결해 주세요."
    if status and status >= 500:
        return f"구글 서버 오류({status}). 다음 동기화 때 다시 올립니다."
    if any(k in low for k in ('timed out', 'getaddrinfo', 'connection', 'ssl')):
        return "구글 Drive 에 닿지 않습니다(인터넷 연결)."
    return text[:200]


def _pick_root(service, name):
    """이름이 name 인 앱 폴더 가운데 쓸 것 하나. 없으면 None.

    2026-12 실제 Drive 에 앱이 만든 'Daling' 이 둘 있었다(옛 이름 바꾸기와 새로 만들기가 겹친 것으로 보임). 예전엔 검색
    결과의 첫 폴더를 썼는데 순서가 정해져 있지 않아, 빈 폴더가 먼저 오면 그쪽에 전부 다시 올렸다. 이제 한 번 고른 폴더에
    표시(ROOT_MARK)를 붙여 계속 쓰고, 처음 고를 때는 안에 든 것이 많은 폴더(같으면 오래된 것)를 고른다.
    """
    query = f"name='{_q(name)}' and mimeType='application/vnd.google-apps.folder' and trashed=false"
    files = service.files().list(
        q=query, fields="files(id, name, createdTime, appProperties)", orderBy="createdTime",
    ).execute(num_retries=RETRIES).get('files', [])
    if not files:
        return None
    marked = [f for f in files if (f.get('appProperties') or {}).get(ROOT_MARK)]
    if marked:
        return marked[0]['id']
    chosen = files[0]
    if len(files) > 1:
        def count(f):
            res = service.files().list(
                q=f"'{f['id']}' in parents and trashed=false", fields="files(id)", pageSize=1000,
            ).execute(num_retries=RETRIES)
            return len(res.get('files', []))
        sizes = [(count(f), f) for f in files]
        chosen = max(sizes, key=lambda x: x[0])[1]  # 같으면 앞(오래된) 것
        print(f"Drive 에 '{name}' 폴더가 {len(files)}개 있어 안에 든 것이 많은 폴더를 씁니다 "
              f"({', '.join(str(n) for n, _ in sizes)}개 중 {max(n for n, _ in sizes)}개)")
    try:
        service.files().update(fileId=chosen['id'], body={'appProperties': {ROOT_MARK: '1'}}, fields='id').execute(num_retries=RETRIES)
    except Exception as exc:  # 표시를 못 붙여도 이번에는 고른 폴더를 쓴다
        print(f"Drive 폴더 표시를 붙이지 못했습니다: {exc}")
    return chosen['id']


def get_root_folder(service):
    """내 드라이브 맨 위의 Daling 폴더 id. 없으면 만든다.

    앱이 예전에 만든 'AutoSaver' 폴더가 있으면 새로 만들지 않고 이름만 Daling 으로 바꾼다 — 안의 과목 폴더·파일,
    공유 링크가 그대로 남는다. drive.file 권한이라 사용자가 직접 만든 같은 이름 폴더는 보이지도 바뀌지도 않는다.
    예전처럼 위치는 따지지 않는다: 사용자가 폴더를 다른 곳으로 옮겼어도 그 폴더를 계속 쓴다(새로 만들면 전부 다시 올라간다).
    같은 이름이 여럿이면 _pick_root 가 하나를 정해 계속 쓴다.
    """
    global _root_id
    if _root_id:
        return _root_id
    found = _pick_root(service, ROOT_FOLDER)
    if not found:
        for old in LEGACY_DRIVE_ROOT_FOLDERS:
            legacy = _pick_root(service, old)
            if legacy:
                service.files().update(fileId=legacy, body={'name': ROOT_FOLDER}, fields='id').execute(num_retries=RETRIES)
                _folder_cache.pop(f"None:{old}", None)
                _folder_cache[f"None:{ROOT_FOLDER}"] = legacy
                print(f"Drive 폴더 이름을 바꿈: {old} → {ROOT_FOLDER}")
                found = legacy
                break
    if not found:
        found = service.files().create(
            body={'name': ROOT_FOLDER, 'mimeType': 'application/vnd.google-apps.folder', 'appProperties': {ROOT_MARK: '1'}},
            fields='id',
        ).execute(num_retries=RETRIES)['id']
        print(f"폴더 생성: {ROOT_FOLDER}")
    _folder_cache[f"None:{ROOT_FOLDER}"] = found
    _root_id = found
    return _root_id


def course_folder(service, course_name, root_id):
    """과목의 Drive 폴더 id. 없으면 만든다.

    drive_folder_name 은 괄호와 [학기] 를 떼므로 학기마다 이름이 같은 과목(체육·세미나)이 한 폴더를 함께 써서,
    같은 이름 파일을 대조할 때마다 서로의 것으로 바꿔 놓았다(점검 19번, 가짜 Drive 3일 재현).
    이제 폴더마다 어느 과목 것인지 표시(COURSE_MARK)를 붙인다. 원래 이름 폴더는 먼저 표시를 붙인 과목이 계속 쓰고,
    표시 없는 옛 폴더는 같은 이름 과목 중 가장 최근 학기가 이어 쓴다. 나머지는 '체육 (2026-1학기)' 처럼 따로 둔다.
    이미 올린 폴더는 옮기거나 이름을 바꾸지 않는다.
    """
    key = (root_id, str(course_name))
    if key in _course_cache:
        return _course_cache[key]
    base = drive_folder_name(course_name)
    mark = _course_mark(course_name)
    folder_q = f"mimeType='application/vnd.google-apps.folder' and trashed=false and '{root_id}' in parents"
    mine = service.files().list(
        q=f"{folder_q} and appProperties has {{ key='{COURSE_MARK}' and value='{mark}' }}", fields="files(id, name)",
    ).execute(num_retries=RETRIES).get('files', [])
    if mine:
        _course_cache[key] = mine[0]['id']
        return mine[0]['id']

    siblings = [c for c in _known_course_names() if drive_folder_name(c) == base and c != str(course_name)]
    newest = max([str(course_name), *siblings], key=lambda c: (_semester(c), c))
    owner = newest == str(course_name)

    def claim_or_create(name):
        found = service.files().list(
            q=f"{folder_q} and name='{_q(name)}'", fields="files(id, appProperties)",
        ).execute(num_retries=RETRIES).get('files', [])
        free = [f for f in found if not (f.get('appProperties') or {}).get(COURSE_MARK)]
        taken = len(found) > len(free)
        if free and (owner or name != base):
            fid = free[0]['id']
            service.files().update(fileId=fid, body={'appProperties': {COURSE_MARK: mark}}, fields='id').execute(num_retries=RETRIES)
            return fid
        if found and (taken or not owner) and name == base:
            return None  # 원래 이름은 다른 과목 몫
        made = service.files().create(
            body={'name': name, 'mimeType': 'application/vnd.google-apps.folder', 'parents': [root_id],
                  'appProperties': {COURSE_MARK: mark}},
            fields='id',
        ).execute(num_retries=RETRIES)
        print(f"폴더 생성: {name}")
        return made['id']

    fid = None
    if owner or not siblings:
        fid = claim_or_create(base)
    if not fid:
        fid = claim_or_create(f"{base} ({_course_suffix(course_name, siblings)})")
    _course_cache[key] = fid
    return fid


def authorize_drive(force=False, interactive=True):
    """Run the Google OAuth flow and save token.json for Drive uploads.

    interactive=False 이면 로그인 창을 열지 않고 DriveLoginRequired 를 던진다.
    뒤에서 도는 동기화 작업이 브라우저 로그인 창을 띄우고 하염없이 기다리면 안 된다.
    """
    global _service
    creds = None

    if not force and os.path.exists(TOKEN_PATH):
        # 파일에 실제로 담긴 권한 그대로 읽는다.
        # SCOPES를 넘기면 '요청한 권한'으로 덮어써져, 실제로 없는 권한도
        # 있는 것처럼 보인다.
        try:
            creds = Credentials.from_authorized_user_file(TOKEN_PATH)
        except (OSError, ValueError, KeyError) as exc:
            # 빈 파일·반쯤 쓴 파일. 예전엔 JSONDecodeError 가 그대로 올라가 동기화 전체가 실패했다(점검 22번)
            if not interactive:
                raise DriveLoginRequired("구글 로그인 파일을 읽지 못했습니다. 설정 › 연결된 계정에서 다시 연결해 주세요.") from exc
            creds = None

    if creds and creds.valid:
        return creds

    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except Exception as exc:
            if google_app_broken(exc):
                # 로그인 창을 띄워도 같은 클라이언트라 실패한다
                raise DriveAppBroken(GOOGLE_APP_BROKEN) from exc
            # 사용자가 구글 계정에서 권한을 해제했거나 오래 안 써서 만료된 경우
            if not interactive:
                raise DriveLoginRequired("구글 연결이 끊겼습니다. 설정 › 연결된 계정에서 다시 연결해 주세요.") from exc
            creds = None
    if not (creds and creds.valid):
        if not interactive:
            raise DriveLoginRequired("구글 계정에 로그인되어 있지 않습니다.")
        if not os.path.exists(CREDENTIALS_PATH):
            raise FileNotFoundError(
                f"Google OAuth credentials file not found: {CREDENTIALS_PATH}"
            )
        flow = InstalledAppFlow.from_client_secrets_file(CREDENTIALS_PATH, SCOPES)
        # PKCE: 매번 새로 만드는 검증값이 있어야 인증 코드를 토큰으로 바꿀 수 있다.
        # 데스크톱 앱은 client_secret 을 비밀로 지킬 수 없으므로, 보안이 여기에 기댄다.
        flow.autogenerate_code_verifier = True
        # 권한 하나를 끄고 허락해도 연결은 되게, 그리고 실제로 허락한 권한만 적는다 (runtime_config.granted_token_json)
        os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")
        creds = flow.run_local_server(port=0)

    from runtime_config import atomic_write_text, granted_token_json

    # 바꿔 끼우기로 쓴다: 캘린더 갱신·화면 서버가 같은 파일을 읽는다 (점검 22번)
    atomic_write_text(TOKEN_PATH, granted_token_json(creds))
    _service = None
    print("Google Drive OAuth 연결 완료!")
    return creds

def get_drive_service(interactive=True):
    global _service, _root_id
    if _service:
        return _service
    creds = authorize_drive(force=False, interactive=interactive)
    # 접속을 새로 만들 때는(다시 연결해 다른 구글 계정일 수 있다) 앞 계정의 폴더 id 를 버린다
    _folder_cache.clear()
    _listing_cache.clear()
    _course_cache.clear()
    _root_id = None
    _service = build('drive', 'v3', credentials=creds)
    return _service

def find_folder(service, name, parent_id=None):
    """이름이 같은 폴더를 찾기만 한다(없으면 None). 옛 정리 방식 자리를 확인할 때 빈 폴더를 만들지 않으려고."""
    cache_key = f"{parent_id}:{name}"
    if cache_key in _folder_cache:
        return _folder_cache[cache_key]
    query = f"name='{_q(name)}' and mimeType='application/vnd.google-apps.folder' and trashed=false"
    if parent_id:
        query += f" and '{parent_id}' in parents"
    results = service.files().list(q=query, fields="files(id, name)").execute(num_retries=RETRIES)
    files = results.get('files', [])
    if files:
        _folder_cache[cache_key] = files[0]['id']
        return files[0]['id']
    return None


def get_or_create_folder(service, name, parent_id=None):
    found = find_folder(service, name, parent_id)
    if found:
        return found
    cache_key = f"{parent_id}:{name}"

    metadata = {'name': name, 'mimeType': 'application/vnd.google-apps.folder'}
    if parent_id:
        metadata['parents'] = [parent_id]
    folder = service.files().create(body=metadata, fields='id').execute(num_retries=RETRIES)
    print(f"폴더 생성: {name}")
    _folder_cache[cache_key] = folder['id']
    return folder['id']

def _q(text):
    """Drive 검색어 안의 글자. ' 가 든 이름(예: Professor's notes.pdf)은 검색이 깨져 업로드가 조용히 실패했다."""
    return str(text).replace("\\", "\\\\").replace("'", "\\'")


_listing_cache = {}


def _folder_listing(service, folder_id):
    """폴더 안 파일 목록을 한 번만 받아 둔다 (이름 → 파일).
    이제 기록된 파일 전부(수백 개)를 확인하므로, 파일마다 검색하면 Drive 요청이 수백 번 나간다."""
    if folder_id not in _listing_cache:
        listing = {}
        token = None
        while True:
            res = service.files().list(
                q=f"'{folder_id}' in parents and trashed=false",
                fields="nextPageToken, files(id, name, md5Checksum)",
                pageSize=1000, pageToken=token,
            ).execute(num_retries=RETRIES)
            for f in res.get('files', []):
                listing.setdefault(f['name'], f)
            token = res.get('nextPageToken')
            if not token:
                break
        _listing_cache[folder_id] = listing
    return _listing_cache[folder_id]


def find_in_drive(service, file_name, folder_id):
    """폴더 안 같은 이름 파일 (id, md5). 없으면 None."""
    return _folder_listing(service, folder_id).get(file_name)


def file_exists_in_drive(service, file_name, folder_id):
    return find_in_drive(service, file_name, folder_id) is not None


def _md5(path):
    import hashlib
    h = hashlib.md5()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()

def _folder_chain(service, course_id, parts, create):
    """과목 폴더 아래 하위 폴더 경로의 마지막 폴더 id. create=False 면 없을 때 None."""
    parent = course_id
    for part in parts:
        parent = get_or_create_folder(service, part, parent) if create else find_folder(service, part, parent)
        if not parent:
            return None
    return parent


def upload_to_drive_with_path(file_path, file_name, course_name, folder_path=None, layout="lms"):
    """
    Drive 구조 (설정 FOLDER_LAYOUT, folder_layout.py):
      lms  : 내 드라이브 / Daling / 과목명 / LMS 폴더(공지사항·주차…) / 파일
      flat : 내 드라이브 / Daling / 과목명 / 파일
    예전에는 늘 flat 이었다. 방식이 바뀌면 다른 방식 자리에 올려 둔 파일을 새 자리로 옮긴다(다시 올리지 않음).
    옮기고 비어 버린 Drive 폴더는 지우지 않는다: 앱 권한(drive.file)으로는 사용자가 넣은 파일이 안 보여
    비었는지 확신할 수 없다.
    """
    global last_error
    try:
        # 로그인 창은 띄우지 않는다. 화면 서버('Drive에 올리기')에서 불리면 요청 스레드가 브라우저 로그인을 하염없이 기다렸다
        service = get_drive_service(interactive=False)

        root_id = get_root_folder(service)
        course_id = course_folder(service, course_name, root_id)
        course_clean = drive_folder_name(course_name)
        lms_parts = lms_subfolders(folder_path)
        parts = lms_parts if normalize_layout(layout) == "lms" else []
        target_id = _folder_chain(service, course_id, parts, create=True)
        where = "/".join([ROOT_FOLDER, course_clean, *parts])

        # 다른 정리 방식 자리(과목 폴더 바로 아래 ↔ LMS 하위 폴더)에 올려 둔 같은 파일을 새 자리로 옮긴다
        existing = find_in_drive(service, file_name, target_id)
        moved = False
        if not existing and lms_parts:
            alt_id = course_id if parts else _folder_chain(service, course_id, lms_parts, create=False)
            old = find_in_drive(service, file_name, alt_id) if alt_id and alt_id != target_id else None
            if old:
                done = service.files().update(
                    fileId=old['id'], addParents=target_id, removeParents=alt_id, fields='id, md5Checksum'
                ).execute(num_retries=RETRIES)
                _folder_listing(service, alt_id).pop(file_name, None)
                existing = {**old, **done}
                _folder_listing(service, target_id)[file_name] = existing
                moved = True
                print(f"Drive 정리 방식대로 옮김: {file_name} → {where}")

        # Drive 에 같은 이름이 있으면: 내용이 같으면 건너뛰고, 다르면(교수가 고쳐 다시 올린 파일) 새 내용으로 바꾼다.
        # 예전에는 이름만 보고 건너뛰어, 고친 자료가 Drive 에는 옛 판으로 남았다.
        if existing:
            if existing.get('md5Checksum') and existing['md5Checksum'] == _md5(file_path):
                return 'moved' if moved else 'exists'
            media = MediaFileUpload(file_path, resumable=True)
            updated = service.files().update(fileId=existing['id'], media_body=media, fields='id, md5Checksum').execute(num_retries=RETRIES)
            _folder_listing(service, target_id)[file_name] = {**existing, **updated}
            print(f"Drive 새 판으로 바꿈: {file_name} → {where}")
            return 'updated'

        file_metadata = {'name': file_name, 'parents': [target_id]}
        media = MediaFileUpload(file_path, resumable=True)
        file = service.files().create(
            body=file_metadata,
            media_body=media,
            fields='id, webViewLink, md5Checksum'
        ).execute(num_retries=RETRIES)
        _folder_listing(service, target_id)[file_name] = {'id': file.get('id'), 'name': file_name, 'md5Checksum': file.get('md5Checksum')}

        print(f"Drive 업로드 완료: {file_name} → {where}")
        return file.get('webViewLink', '')

    except Exception as e:
        last_error = explain_error(e)
        print(f"Drive 업로드 실패 ({file_name}): {e}")
        return ''
