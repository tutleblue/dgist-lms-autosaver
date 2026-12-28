# -*- mode: python ; coding: utf-8 -*-
"""Daling 을 EXE 한 벌로 묶는다.

왜 onefile 이 아니라 onedir 인가
  onefile 은 켤 때마다 임시 폴더에 전부 풀어 놓아 시작이 느리고, 백신이
  자주 잡는다. 폴더째 주는 편이 켜는 속도도 빠르고 문제도 적다.

같이 넣지 않는 것
  credentials.json — 구글 OAuth 비밀. 이게 들어가면 받은 사람이 내 앱
  이름으로 동의 화면을 띄울 수 있다. 앱 안에서 각자 넣도록 해 두었다.
  (설정 → 계정 연결 → 파일 고르기)

만들기:  python -m PyInstaller daling.spec --noconfirm
"""

from pathlib import Path

PROJECT = Path(SPECPATH)

# 화면 파일과 사진은 그대로 함께 넣는다
#
# google_client.json (데스크톱 앱 OAuth 클라이언트)이 있으면 같이 넣는다.
# 웹 클라이언트와 달리 데스크톱 클라이언트의 secret 은 구글도 비밀로 보지
# 않는다(설치형 앱에서는 어차피 숨길 수 없다). 보안은 127.0.0.1 로만
# 되돌아오는 점과 PKCE 가 맡는다. 그래서 넣어 두면 받은 사람이 파일을
# 따로 챙기지 않아도 바로 로그인할 수 있다.
datas = [
    (str(PROJECT / "web"), "web"),
    (str(PROJECT / "uni_info.json"), "."),  # FGLP 대학 홈페이지·기본 정보·사진 목록 (tools/fetch_uni_info.py)
    (str(PROJECT / "VERSION"), "."),
    (str(PROJECT / "config.example.py"), "."),
]

# 학사일정·개설강좌를 미리 받아 둔 것. 없어도 앱은 돌지만, 넣어 두면
# 처음 켰을 때 학교 홈페이지를 기다리지 않고 화면이 바로 찬다.
# 릴리스 전에 `python scripts/build_seed.py` 로 새로 만든다.
_seed = PROJECT / "data"
if _seed.exists():
    datas.append((str(_seed), "data"))
else:
    print("[Daling] data/ 가 없어 씨앗 데이터 없이 묶습니다. "
          "처음 켤 때 학사일정·개설강좌를 직접 받아 옵니다.")

# 공공데이터포털 기본 인증키(개설강좌·학사일정·학교 행사). 공개 저장소에는 없고(.gitignore)
# 이 PC 또는 CI(secrets.DGIST_API_KEY)에서 만든 파일만 묶는다. 없으면 설정에서 각자 넣는다.
_pdkey = PROJECT / "public_data_key.txt"
if _pdkey.exists():
    datas.append((str(_pdkey), "."))
else:
    print("[Daling] public_data_key.txt 가 없어 공공데이터 기본 키 없이 묶습니다.")

_client = PROJECT / "google_client.json"
if _client.exists():
    datas.append((str(_client), "."))
else:
    print("[Daling] google_client.json 이 없어 로그인 준비물 없이 묶습니다. "
          "받는 사람이 설정에서 직접 넣어야 합니다.")

hiddenimports = [
    # LMS 로그인(SSO)은 실제 브라우저를 몰아야 해서 playwright 가 꼭 필요하다.
    # 이게 빠지면 마감 새로고침·자동 동기화가 통째로 죽는다. 이 앱의 본체다.
    # 브라우저(크로미움 270MB)는 넣지 않고 첫 사용 때 받는다(browser_setup.py).
    "playwright",
    "playwright.async_api",
    "playwright._impl._driver",
    "browser_setup",
    # 삼성 노트로 PDF 보내기 (WinRT Launcher)
    "samsung_notes",
    "course_meta",
    # 메일 쓰기 흐름·AI 도우미 (web_ui 함수 안에서 늦게 불러온다)
    "mail_flow",
    # 문제 점검 (web_ui 가 함수 안에서 불러온다)
    "doctor",
    # 창고 '밥 주는 행사' (web_ui.get_emails 가 함수 안에서 불러온다)
    "meal_events",
    # 인증번호 자동 복사 (app.check_auth_code_alerts · web_ui /api/clipboard 가 함수 안에서 불러온다)
    "system_clipboard",
    # Claude 연결 (app.main 이 함수 안에서 불러온다). websockets 는 google-genai 도 쓰지만 sync 쪽은 이것만 쓴다
    "claude_link",
    # 나의 정보(학생포털). app.main·web_ui·claude_link 가 함수 안에서 불러온다
    "student_portal",
    "portal_courses",
    # 시간표 짜 보기 (web_ui 가 함수 안에서 불러온다)
    "timetable_planner",
    "websockets.sync.client",
    "ai_cli",
    "winrt.windows.storage",
    "winrt.windows.system",
    "winrt.windows.foundation",
    "winrt.windows.foundation.collections",
    # 구글 라이브러리는 늦게 불러오는 곳이 있어 PyInstaller 가 놓친다
    "googleapiclient.discovery",
    "googleapiclient.http",
    "google.oauth2.credentials",
    "google_auth_oauthlib.flow",
    "google.auth.transport.requests",
    # 앱이 상황에 따라 부르는 것들
    "winotify",
    "schedule",
    "webview.platforms.edgechromium",
]

a = Analysis(
    ["app.py"],
    pathex=[str(PROJECT)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    # 안 쓰는 무거운 것들은 빼서 크기를 줄인다
    excludes=["tkinter", "matplotlib", "numpy", "pandas", "PIL", "pytest"],
    noarchive=False,
)

pyz = PYZ(a.pure)

# 실행 파일에 버전 정보(회사·제품 이름)를 넣는다. 2026-10-02 에 Windows Defender 가 버전 정보 없는
# 1.12.6 EXE 를 'Trojan:Win32/Bearfoos.A!ml'(기계학습 추정 오탐)으로 보고 지웠다. 출처 정보가 없는
# PyInstaller EXE 가 이런 오탐을 자주 받는다.
_ver = (PROJECT / "VERSION").read_text(encoding="utf-8").strip()
_nums = (list(int(x) for x in _ver.split(".") if x.isdigit()) + [0, 0, 0, 0])[:4]
_version_file = PROJECT / "build" / "version_info.txt"
_version_file.parent.mkdir(parents=True, exist_ok=True)
_version_file.write_text(f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers={tuple(_nums)}, prodvers={tuple(_nums)}, mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0)),
  kids=[
    StringFileInfo([StringTable('041204B0', [
      StringStruct('CompanyName', 'Daling'),
      StringStruct('FileDescription', 'Daling - DGIST LMS AutoSaver'),
      StringStruct('FileVersion', '{_ver}'),
      StringStruct('InternalName', 'daling'),
      StringStruct('LegalCopyright', 'Copyright 2026 Daling. Apache License 2.0'),
      StringStruct('OriginalFilename', 'Daling.exe'),
      StringStruct('ProductName', 'Daling'),
      StringStruct('ProductVersion', '{_ver}')])]),
    VarFileInfo([VarStruct('Translation', [1042, 1200])])
  ]
)
""", encoding="utf-8")

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Daling",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    # 창이 뜨는 앱이라 검은 콘솔은 띄우지 않는다
    console=False,
    icon=str(PROJECT / "web" / "app.ico"),
    version=str(_version_file),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="Daling",
)
