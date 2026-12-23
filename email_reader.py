# ===== DGIST 학교 이메일 수집 + AI 분류 + 발송 =====
"""DGIST 메일서버(mail.dgist.ac.kr)에서 최근 메일을 IMAP으로 가져와
카테고리 분류와 관심사 기반 추천 점수를 매겨 emails.json에 저장하고,
SMTP(smtp.dgist.ac.kr)로 메일을 보낸다.

DGIST 메일은 구글 호스팅이 아니므로 Gmail API 대신 IMAP/SMTP를 쓴다.
IMAP 서버가 표준과 다른 응답을 보내 파이썬 imaplib이 실패하기 때문에
수신부는 필요한 명령만 직접 구현한 경량 클라이언트를 쓴다.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import quopri
import re
import socket
import ssl
import threading
import time
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timedelta
from email.header import decode_header
from email.utils import formataddr, getaddresses, parseaddr, parsedate_to_datetime

from runtime_config import (
    atomic_write_json,
    AUTOSAVER_DATA_ROOT,
    EMAIL_INTERESTS,
    GEMINI_API_KEY,
    SCHOOL_EMAIL,
    SCHOOL_EMAIL_PASSWORD,
    SCHOOL_IMAP_HOST,
    SCHOOL_IMAP_PORT,
    SCHOOL_SMTP_HOST,
    SCHOOL_SMTP_PORT,
)

EMAILS_LOG = str(AUTOSAVER_DATA_ROOT / "emails.json")

CATEGORIES = [
    "답신",          # 내 메일에 대한 답장
    "교수님",        # 교수 개인 발신
    "수업·LMS",      # Blackboard 알림, 과목 공지(제목에 [2026_2학기]), 강의성찰
    "학생회",        # 총학생회/학생회 공지
    "행정·학생팀",   # 학사/행정 부서 공지
    "세미나·행사",   # 세미나, 특강, 행사 안내
    "취업·진로",     # 채용, 인턴, 진로·창업·공모전
    "동아리·문화",   # 동아리, 공연, 음악 등
    "계정·알림",     # 인증번호, 계정 생성·보안 알림 (외부 서비스)
    "기타",
]


def imap_utf7_decode(s: str) -> str:
    """IMAP modified UTF-7 폴더명을 유니코드로 디코드."""
    res = []
    i = 0
    while i < len(s):
        c = s[i]
        if c == "&":
            j = s.find("-", i)
            if j == i + 1:  # "&-" => "&"
                res.append("&")
                i = j + 1
                continue
            if j == -1:
                res.append(s[i:])
                break
            chunk = s[i + 1:j].replace(",", "/")
            pad = "=" * (-len(chunk) % 4)
            try:
                res.append(base64.b64decode(chunk + pad).decode("utf-16-be"))
            except Exception:
                res.append(s[i:j + 1])
            i = j + 1
        else:
            res.append(c)
            i += 1
    return "".join(res)


class MiniIMAP:
    """DGIST 메일서버의 비표준 응답을 견디는 최소 IMAP 클라이언트."""

    def __init__(self, host: str, port: int = 993, timeout: int = 20):
        raw = socket.create_connection((host, port), timeout=timeout)
        context = ssl.create_default_context()
        self.sock = context.wrap_socket(raw, server_hostname=host)
        self.file = self.sock.makefile("rb")
        self.tag_n = 0
        self.file.readline()  # 서버 인사말

    def cmd(self, command: str) -> tuple[str, list[tuple[bytes, bytes | None]]]:
        """명령 실행. (상태, [(응답줄, 리터럴 데이터 or None)]) 반환."""
        self.tag_n += 1
        tag = f"A{self.tag_n:03d}"
        self.sock.sendall(f"{tag} {command}\r\n".encode())
        lines: list[tuple[bytes, bytes | None]] = []
        while True:
            line = self.file.readline()
            if not line:
                raise ConnectionError("서버 연결이 끊겼습니다.")
            if line.startswith(tag.encode() + b" "):
                status = line.split(b" ", 2)[1].decode("ascii", "replace")
                # 끝맺음 줄의 말(예: 'NO LOGIN failed')을 남겨 둔다. 로그인 거절 이유를 알 수 있게
                self.last_reply = line.decode("utf-8", "replace").split(" ", 1)[-1].strip()[:160]
                return status, lines
            literal = None
            match = re.search(rb"\{(\d+)\}\r?\n$", line)
            if match:
                literal = self.file.read(int(match.group(1)))
            lines.append((line, literal))

    def pipeline(self, commands: list[str]) -> list[tuple[str, list[tuple[bytes, bytes | None]]]]:
        """여러 명령을 한 번에 보내고 차례대로 답을 읽는다 (IMAP 파이프라이닝, RFC 3501 5.5).

        이 서버는 명령 하나에 왕복 약 0.1초다. 새로고침 때 폴더 5개 × (SELECT·검색 3번) 20번을
        하나씩 주고받느라 새 메일이 없어도 2초 넘게 걸렸다(2026-10-21 실측 2.4초 / 전체 2.7초).
        서버는 받은 순서대로 처리하므로, 앞 SELECT 가 바꾼 폴더에서 뒤 검색이 돈다.
        """
        tags = []
        out = []
        for command in commands:
            self.tag_n += 1
            tag = f"A{self.tag_n:03d}"
            tags.append(tag)
            out.append(f"{tag} {command}\r\n")
        self.sock.sendall("".join(out).encode())
        results = []
        for tag in tags:
            lines: list[tuple[bytes, bytes | None]] = []
            while True:
                line = self.file.readline()
                if not line:
                    raise ConnectionError("서버 연결이 끊겼습니다.")
                if line.startswith(tag.encode() + b" "):
                    results.append((line.split(b" ", 2)[1].decode("ascii", "replace"), lines))
                    break
                literal = None
                match = re.search(rb"\{(\d+)\}\r?\n$", line)
                if match:
                    literal = self.file.read(int(match.group(1)))
                lines.append((line, literal))
        return results

    @staticmethod
    def search_ids(status: str, lines: list[tuple[bytes, bytes | None]]) -> list[int]:
        if status != "OK":
            return []
        ids: list[int] = []
        for line, _ in lines:
            if line.upper().startswith(b"* SEARCH"):
                ids += [int(n) for n in line.split()[2:] if n.isdigit()]
        return sorted(ids)

    logins = 0  # 이 프로세스에서 LOGIN 을 보낸 횟수 (session_login_count)
    # 언제 로그인했는지 (문제 점검이 '지난 1시간 몇 번' 을 센다 — 잦은 로그인이면 학교 서버가 맞는 비밀번호도 막는다)
    login_times: list[float] = []

    def login(self, user: str, password: str) -> None:
        MiniIMAP.logins += 1
        MiniIMAP.login_times.append(time.time())
        del MiniIMAP.login_times[:-500]
        quoted_user = '"' + user.replace('\\', '\\\\').replace('"', '\\"') + '"'
        quoted_pw = '"' + password.replace('\\', '\\\\').replace('"', '\\"') + '"'
        status, _ = self.cmd(f"LOGIN {quoted_user} {quoted_pw}")
        if status != "OK":
            # 2026-10-12 13:44~16:02 비밀번호를 안 바꿨는데 거절됐다가 저절로 풀렸다. 이유를 알 수 없었으므로
            # 서버가 한 말을 함께 남긴다(web_ui 가 health.json authFailed.reason 에 적는다).
            reply = getattr(self, "last_reply", "") or status
            raise PermissionError(f"학교 이메일 로그인에 실패했습니다. (서버: {reply})")

    def select_inbox(self) -> None:
        status, _ = self.cmd("SELECT INBOX")
        if status != "OK":
            raise RuntimeError("INBOX를 열 수 없습니다.")

    def list_folders(self) -> list[tuple[str, str]]:
        """[(raw_name, decoded_name)] 폴더 목록."""
        status, lines = self.cmd('LIST "" "*"')
        if status != "OK":
            return [("INBOX", "받은 편지함")]
        folders = []
        for line, _ in lines:
            text = line.decode("utf-8", "replace")
            # 마지막 따옴표 안의 이름 또는 마지막 토큰
            m = re.search(r'"([^"]*)"\s*$', text)
            raw = m.group(1) if m else text.split()[-1].strip()
            if raw:
                folders.append((raw, imap_utf7_decode(raw)))
        return folders

    def _quote(self, raw_name: str) -> str:
        return '"' + raw_name.replace('\\', '\\\\').replace('"', '\\"') + '"'

    def select_folder(self, raw_name: str) -> bool:
        status, _ = self.cmd(f"SELECT {self._quote(raw_name)}")
        return status == "OK"

    def find_folder(self, keyword: str) -> str | None:
        """디코드된 폴더명에 keyword가 포함된 첫 폴더의 raw 이름."""
        for raw, decoded in self.list_folders():
            if keyword in decoded:
                return raw
        return None

    def search_since(self, since: datetime) -> list[int]:
        """SINCE 이후 메일의 UID 목록 (안정적 식별자).

        지운 표시(\\Deleted)가 붙은 메일은 뺀다. 이 서버는 UIDPLUS 가 없어서
        한 통만 골라 지울 수 없다(EXPUNGE 는 폴더의 지운 표시 전부를 날린다).
        그래서 앱은 표시만 남기고 실제 삭제는 하지 않는데, 여기서 걸러 주지
        않으면 지운 메일이 새로고침 때마다 되살아난다.
        """
        date_str = since.strftime("%d-%b-%Y")
        status, lines = self.cmd(f"UID SEARCH NOT DELETED SINCE {date_str}")
        if status != "OK":
            return []
        ids: list[int] = []
        for line, _ in lines:
            if line.upper().startswith(b"* SEARCH"):
                ids += [int(n) for n in line.split()[2:] if n.isdigit()]
        return sorted(ids)

    def search_all(self) -> list[int]:
        """지운 표시가 없는 메일 전부의 UID (오래된 → 새 순).

        휴지통은 '받은 날짜'로 고르면 안 된다. 옮겨도 받은 날짜(INTERNALDATE)는 그대로라
        한 달 전 메일을 지우면 SINCE 21일에 걸리지 않아 휴지통에 영영 안 보였다.
        UID 는 그 폴더에 들어온 순서라 '최근에 버린 것'이 뒤쪽에 온다.
        """
        status, lines = self.cmd("UID SEARCH NOT DELETED")
        if status != "OK":
            return []
        ids: list[int] = []
        for line, _ in lines:
            if line.upper().startswith(b"* SEARCH"):
                ids += [int(n) for n in line.split()[2:] if n.isdigit()]
        return sorted(ids)

    def search_flagged(self) -> list[int]:
        """별표(\\Flagged) 가 붙은 메일. 폰·웹메일에서 붙인 것도 여기서 보인다."""
        status, lines = self.cmd("UID SEARCH NOT DELETED FLAGGED")
        if status != "OK":
            return []
        ids: list[int] = []
        for line, _ in lines:
            if line.upper().startswith(b"* SEARCH"):
                ids += [int(n) for n in line.split()[2:] if n.isdigit()]
        return ids

    def search_unseen(self) -> list[int]:
        # 지운 메일까지 '안읽음'으로 세면 개수가 안 맞는다
        status, lines = self.cmd("UID SEARCH NOT DELETED UNSEEN")
        if status != "OK":
            return []
        ids: list[int] = []
        for line, _ in lines:
            if line.upper().startswith(b"* SEARCH"):
                ids += [int(n) for n in line.split()[2:] if n.isdigit()]
        return ids

    def store_flag(self, uid: int, flag: str, add: bool = True) -> bool:
        op = "+FLAGS" if add else "-FLAGS"
        status, _ = self.cmd(f"UID STORE {uid} {op} ({flag})")
        return status == "OK"

    def copy_to(self, uid: int, raw_folder: str) -> bool:
        status, _ = self.cmd(f"UID COPY {uid} {self._quote(raw_folder)}")
        return status == "OK"

    def append(self, raw_folder: str, data: bytes, flags: str = "(\\Seen)") -> bool:
        """메일 한 통을 폴더에 넣는다 (보낸 편지함·임시 보관함에 사본 남기기).

        SMTP 로 보내기만 하면 서버의 보낸 편지함에는 아무것도 안 남는다.
        웹메일은 스스로 사본을 넣지만 우리 앱은 따로 넣어야 한다.
        """
        self.tag_n += 1
        tag = f"A{self.tag_n:03d}"
        # 소켓 시간 제한(20초)은 sendall 전체에 걸린다(파이썬 3.5~). 34MB 메일(첨부 24MB)의 사본이 여기서 끊겨
        # 보낸 편지함에 안 남았다(2026-10-27 실측). 크기에 맞춰 늘린다 — 초당 128KB 를 바닥으로.
        old_timeout = self.sock.gettimeout()
        self.sock.settimeout(max(old_timeout or 20, 20 + len(data) // (128 * 1024)))
        try:
            self.sock.sendall(f"{tag} APPEND {self._quote(raw_folder)} {flags} {{{len(data)}}}\r\n".encode())
            line = self.file.readline()
            if not line.startswith(b"+"):
                return False  # 서버가 거절(NO/BAD)
            self.sock.sendall(data + b"\r\n")
            while True:
                line = self.file.readline()
                if not line:
                    raise ConnectionError("서버 연결이 끊겼습니다.")
                if line.startswith(tag.encode() + b" "):
                    return line.split(b" ", 2)[1] == b"OK"
        finally:
            self.sock.settimeout(old_timeout)

    def search_header(self, name: str, value: str, days: int = 60) -> list[int]:
        """헤더 값이 맞는 메일 UID.

        이 서버는 'SEARCH HEADER' 를 받아도 아무것도 돌려주지 않는다(실측: 넣은 직후에도 빈 결과).
        그래서 최근 메일의 그 헤더만 받아 와서 직접 비교한다.
        """
        ids = self.search_since(datetime.now() - timedelta(days=days))
        if not ids:
            return []
        uid_set = ",".join(str(i) for i in ids[-200:])
        status, lines = self.cmd(f"UID FETCH {uid_set} (UID BODY.PEEK[HEADER.FIELDS ({name})])")
        if status != "OK":
            return []
        found: list[int] = []
        for line, literal in lines:
            m = re.search(rb"UID (\d+)", line)
            if not m or not literal:
                continue
            got = literal.decode("utf-8", "replace").split(":", 1)[-1].strip()
            if got == value:
                found.append(int(m.group(1)))
        return found

    def capabilities(self) -> set[str]:
        """서버가 알려 주는 기능 목록. 한 번 물어보고 기억해 둔다."""
        if getattr(self, "_caps", None) is None:
            caps: set[str] = set()
            try:
                status, lines = self.cmd("CAPABILITY")
                if status == "OK":
                    # cmd 는 (응답줄, 리터럴) 짝을 돌려준다
                    for line, _literal in lines:
                        text = line.decode("ascii", "ignore")
                        if "CAPABILITY" in text.upper():
                            caps |= {w.upper() for w in text.split()}
            except Exception:
                caps = set()
            self._caps = caps
        return self._caps

    def expunge_uid(self, uid: int) -> bool:
        """지정한 메일 하나만 실제로 지운다.

        그냥 EXPUNGE 를 부르면 '그 폴더에서 \\Deleted 표시가 붙은 메일 전부'가
        지워진다. 웹메일에서 지웠다가 비우지 않은 메일이 남아 있으면, 여기서
        한 통을 지우는 순간 그것들까지 통째로 사라진다.
        UIDPLUS(RFC 4315)의 UID EXPUNGE 는 지정한 uid 만 지운다.

        서버가 UIDPLUS 를 모르면 지우지 않는다. \\Deleted 표시는 이미 붙어 있어
        화면에서는 사라지고, 실제 삭제는 사용자가 웹메일에서 직접 비울 때 일어난다.
        남의 메일까지 지우는 것보다 덜 지우는 쪽이 안전하다.
        """
        if "UIDPLUS" in self.capabilities():
            status, _ = self.cmd(f"UID EXPUNGE {int(uid)}")
            return status == "OK"
        return False

    def fetch_structure(self, msg_id: int) -> tuple[bytes, bool, list[dict]]:
        """(헤더, 읽음 여부, 파트 목록).

        어느 파트가 HTML 이고 어느 파트가 사진인지 먼저 물어본다.
        이걸 안 보고 파트 번호를 찍으면 엉뚱한 것을 받아 온다.
        """
        status, lines = self.cmd(
            f"UID FETCH {msg_id} (FLAGS "
            f"BODY.PEEK[HEADER.FIELDS (FROM TO CC SUBJECT DATE MESSAGE-ID IN-REPLY-TO)] "
            f"BODYSTRUCTURE)"
        )
        headers = b""
        seen = False
        joined = ""
        for line, literal in lines:
            flags_match = re.search(rb"FLAGS \(([^)]*)\)", line)
            if flags_match and rb"\SEEN" in flags_match.group(1).upper():
                seen = True
            text = line.decode("utf-8", "replace")
            if literal is not None:
                if b"HEADER.FIELDS" in line.upper():
                    headers = literal
                # 리터럴이 끼어 응답이 여러 줄로 쪼개져도 구조가 안 끊기게 이어 붙인다
                text = re.sub(r"\{\d+\}\s*$", '""', text.rstrip("\r\n"))
            joined += text
        index = joined.upper().find("BODYSTRUCTURE")
        parts = bodystructure_parts(parse_paren_list(joined[index:])) if index >= 0 else []
        return headers, seen, parts

    def fetch_parts(self, msg_id: int, wanted: list[tuple[str, int]]) -> dict[str, bytes]:
        """{파트번호: 원본 바이트}. wanted 는 (파트번호, 최대 바이트)."""
        if not wanted:
            return {}
        spec = " ".join(f"BODY.PEEK[{part}]<0.{limit}>" for part, limit in wanted)
        status, lines = self.cmd(f"UID FETCH {msg_id} ({spec})")
        out: dict[str, bytes] = {}
        for line, literal in lines:
            if literal is None:
                continue
            match = re.search(rb"BODY\[([0-9.]+)\]", line.upper())
            if match:
                out[match.group(1).decode("ascii")] = literal
        return out

    NAME_PEEK_MAX = 2 * 1024 * 1024

    def _fill_nameless(self, msg_id: int, parts: list[dict]) -> None:
        """구조에 이름이 빠진 첨부는 메일 앞부분을 받아 그 파트 머리말에서 이름을 읽는다.

        학교 서버는 RFC 2231 꼴(filename*=utf-8''…) 이름을 구조에서 버린다(2026-10-25 실측: ("ATTACHMENT" NIL)).
        예전 앱이 보낸 첨부가 보낸 편지함에서 '첨부파일' 로만 보였던 까닭. 파트 머리말만 달라는 BODY[n.MIME] 은
        이 서버가 무시하고 메일 전체를 준다(실측) → 그 첨부 머리말이 들어갈 만큼만 앞에서부터 자른다.
        구조의 크기는 전송 인코딩 뒤 크기라 앞 파트들의 합 + 머리말 여유면 넉넉하다.
        """
        nameless = [i for i, p in enumerate(parts) if p["disposition"] == "attachment" and not p["filename"]]
        if not nameless:
            return
        upto = sum(int(p.get("size") or 0) for p in parts[: nameless[-1]]) + 16000 + 2000 * len(parts)
        if upto > self.NAME_PEEK_MAX:
            return
        try:
            status, lines = self.cmd(f"UID FETCH {msg_id} (BODY.PEEK[]<0.{upto}>)")
            head = max((lit for _l, lit in lines if lit), key=len, default=b"")
            if status != "OK" or not head:
                return
            import email as email_lib
            from email import policy

            leaves = [m for m in email_lib.message_from_bytes(head, policy=policy.default).walk() if not m.is_multipart()]
        except Exception:
            return
        if len(leaves) < nameless[-1] + 1:
            return  # 잘린 곳이 머리말 앞이었다 — 어긋난 이름을 붙이느니 그대로 둔다
        for i in nameless:
            try:
                parts[i]["filename"] = str(leaves[i].get_filename() or "").strip()
            except Exception:
                pass

    def fetch_message(self, msg_id: int) -> dict:
        """메일 한 통을 그 메일의 구조에 맞게 받는다.

        예전에는 BODY[1] 과 BODY[2] 를 무조건 받았다. 그래서
          - 94KB 짜리 HTML 이 20KB 에서 잘려 화면이 깨졌고 (주간소식이 그랬다)
          - multipart/related 메일에서는 BODY[2] 가 본문이 아니라 사진이라
            200KB 짜리 JPEG 를 통째로 받아 놓고 버렸다.
        이제 어느 파트가 무엇인지 보고 필요한 것만 받는다.
        """
        headers, seen, parts = self.fetch_structure(msg_id)

        def pick(mime: str) -> dict | None:
            for part in parts:
                if part["type"] == mime and part["disposition"] != "attachment":
                    return part
            return None

        text_part = pick("text/plain")
        html_part = pick("text/html")
        if parts:
            wanted = []
            if text_part:
                wanted.append((text_part["part"], PLAIN_FETCH_LIMIT))
            if html_part:
                wanted.append((html_part["part"], HTML_FETCH_LIMIT))
        else:
            # 구조를 못 읽는 서버를 만나면 예전 방식으로 되돌아간다
            wanted = [("1", PLAIN_FETCH_LIMIT), ("2", HTML_FETCH_LIMIT)]
        self._fill_nameless(msg_id, parts)
        return {
            "headers": headers,
            "seen": seen,
            "parts": parts,
            "raw": self.fetch_parts(msg_id, wanted),
            "textPart": text_part,
            "htmlPart": html_part,
        }

    def logout(self) -> None:
        try:
            self.cmd("LOGOUT")
        except Exception:
            pass


def decode_mime_words(value: str) -> str:
    parts = []
    for chunk, charset in decode_header(value or ""):
        if isinstance(chunk, bytes):
            try:
                parts.append(chunk.decode(charset or "utf-8", "replace"))
            except (LookupError, UnicodeDecodeError):
                parts.append(chunk.decode("utf-8", "replace"))
        else:
            parts.append(chunk)
    return "".join(parts).strip()


def _encoded_filename(name: str) -> str:
    """첨부 이름을 학교 웹메일과 같은 꼴(name="=?utf-8?b?…?=")로.

    파이썬 기본(RFC 2231, filename*=utf-8''…)은 학교 메일 서버가 구조에서 이름을 버려
    보낸 편지함·받는 사람 웹메일에서 이름 없는 '첨부파일' 로 보였다(2026-10-25 실측).
    인코딩 낱말 하나가 75자를 넘지 않게 45바이트씩 끊는다(글자 중간에서 자르지 않음).
    """
    if name.isascii():
        return name
    words, chunk = [], ""
    for ch in name:
        if chunk and len((chunk + ch).encode("utf-8")) > 45:
            words.append(chunk)
            chunk = ch
        else:
            chunk += ch
    words.append(chunk)
    return " ".join(f"=?utf-8?b?{base64.b64encode(w.encode('utf-8')).decode('ascii')}?=" for w in words)


def parse_headers(raw: bytes) -> dict[str, str]:
    headers: dict[str, str] = {}
    current = None
    for line in raw.decode("utf-8", "replace").splitlines():
        if line[:1] in (" ", "\t") and current:
            headers[current] += " " + line.strip()
        elif ":" in line:
            name, _, value = line.partition(":")
            current = name.strip().lower()
            headers[current] = value.strip()
    return headers


def strip_mime_part_headers(raw: bytes) -> tuple[bytes, bytes, bytes]:
    """본문 조각 앞에 멀티파트 경계/파트 헤더가 붙어 있으면 분리.

    반환: (본문, 전송 인코딩, 문자셋)
    """
    encoding = b""
    charset = b""
    match = re.match(
        rb"\s*(?:--[^\r\n]*\r?\n)*((?:[A-Za-z][A-Za-z0-9-]*:[^\r\n]*(?:\r?\n[ \t][^\r\n]*)*\r?\n)+)\r?\n",
        raw,
    )
    if match and b"content-" in match.group(1).lower():
        headers = match.group(1).lower()
        enc_match = re.search(rb"content-transfer-encoding:\s*([a-z0-9-]+)", headers)
        if enc_match:
            encoding = enc_match.group(1)
        charset_match = re.search(rb'charset="?([a-z0-9_-]+)"?', headers)
        if charset_match:
            charset = charset_match.group(1)
        raw = raw[match.end():]
    # 남아 있는 경계 줄 제거
    raw = re.sub(rb"--+=?_?[A-Za-z0-9_.=+-]*--?\s*", b" ", raw)
    return raw, encoding, charset


def decode_body_snippet(raw: bytes, limit: int = 350) -> str:
    """인코딩 정보 없이 받은 본문 조각을 최대한 읽을 수 있게 디코드."""
    if not raw:
        return ""
    raw, encoding, part_charset = strip_mime_part_headers(raw)

    charsets = ["utf-8", "euc-kr", "cp949"]
    if part_charset:
        charsets.insert(0, part_charset.decode("ascii", "ignore"))

    text = ""
    if encoding == b"base64":
        try:
            stripped = re.sub(rb"\s+", b"", raw)
            decoded = base64.b64decode(stripped + b"=" * (-len(stripped) % 4), validate=False)
            for charset in charsets:
                try:
                    text = decoded.decode(charset)
                    break
                except (UnicodeDecodeError, LookupError):
                    continue
        except Exception:
            pass
    elif encoding == b"quoted-printable":
        try:
            decoded = quopri.decodestring(raw)
            for charset in charsets:
                try:
                    text = decoded.decode(charset)
                    break
                except (UnicodeDecodeError, LookupError):
                    continue
        except Exception:
            pass

    stripped = re.sub(rb"\s+", b"", raw)
    # 인코딩 명시가 없어도 base64로 보이면 디코드 시도
    if not text and stripped and re.fullmatch(rb"[A-Za-z0-9+/=]+", stripped):
        try:
            padded = stripped + b"=" * (-len(stripped) % 4)
            decoded = base64.b64decode(padded, validate=False)
            for charset in charsets:
                try:
                    text = decoded.decode(charset)
                    break
                except (UnicodeDecodeError, LookupError):
                    continue
        except Exception:
            pass
    if not text:
        candidate = raw
        if b"=3D" in raw or re.search(rb"=[0-9A-F]{2}", raw):
            try:
                candidate = quopri.decodestring(raw)
            except Exception:
                candidate = raw
        for charset in charsets:
            try:
                text = candidate.decode(charset)
                break
            except UnicodeDecodeError:
                continue
        if not text:
            text = candidate.decode("utf-8", "replace")
    return clean_html_to_text(text, limit)


def _looks_quoted_printable(raw: bytes) -> bool:
    """헤더에 표시가 없어도 quoted-printable 인지 판단.

    확실한 신호 두 가지만 본다.
      - 줄 끝의 '=' (소프트 줄바꿈). 평범한 HTML 에는 나올 일이 거의 없다.
      - '=3D' (인코딩된 '='). QP 로 감싼 HTML 이면 속성마다 나온다.
    잘못 짚으면 멀쩡한 본문이 깨지므로, 흔적이 여러 번 보일 때만 참으로 본다.
    """
    if not raw:
        return False
    soft_breaks = len(re.findall(rb"=\r?\n", raw))
    encoded_eq = raw.count(b"=3D")
    return soft_breaks >= 3 or encoded_eq >= 3


def decode_body_html(raw: bytes, limit: int = 200000) -> str:
    """HTML 메일의 원본을 그대로 돌려준다 (평문 변환 전).

    화면에서는 스크립트를 막은 iframe 안에 넣어 그린다. 여기서 태그를
    지우면 표·이미지·서식이 전부 사라져 '깨져 보인다'는 말이 된다.
    HTML 이 아니면 빈 문자열.
    """
    if not raw:
        return ""
    body, encoding, part_charset = strip_mime_part_headers(raw)

    charsets = ["utf-8", "euc-kr", "cp949"]
    if part_charset:
        charsets.insert(0, part_charset.decode("ascii", "ignore"))

    text = ""
    if encoding == b"base64":
        try:
            stripped = re.sub(rb"\s+", b"", body)
            decoded = base64.b64decode(stripped + b"=" * (-len(stripped) % 4), validate=False)
        except Exception:
            decoded = body
    elif encoding == b"quoted-printable":
        try:
            decoded = quopri.decodestring(body)
        except Exception:
            decoded = body
    else:
        decoded = body

    # 전송 인코딩이 헤더에 안 잡힐 때가 있다.
    # 멀티파트가 겹겹이 싸여 있으면 HTML 조각의 Content-Transfer-Encoding 이
    # 덩어리 맨 앞이 아니라 중간에 들어가서 strip_mime_part_headers 가 못 본다.
    # 헤더에 7bit 라고 적혀 있는데 실제로는 QP 인 경우도 있다.
    # 그러면 =EC=88=98 같은 글자가 화면에 그대로 나온다(실제로 그랬다).
    # 평문 경로에는 이미 이 되짚기가 있었는데 HTML 경로에만 빠져 있었다.
    # base64 는 이미 풀었으므로 건드리지 않고, 나머지는 '아직도 QP 로 보이면' 푼다.
    if encoding != b"base64" and _looks_quoted_printable(decoded):
        try:
            decoded = quopri.decodestring(decoded)
        except Exception:
            pass

    for charset in charsets:
        try:
            text = decoded.decode(charset)
            break
        except (UnicodeDecodeError, LookupError):
            continue
    if not text:
        text = decoded.decode("utf-8", "replace")

    if "<" not in text or not re.search(r"<(html|body|div|table|p|br|img)\b", text, re.I):
        return ""

    # 스크립트는 어차피 iframe 이 막지만, 아예 지워서 보낸다.
    text = re.sub(r"<script[^>]*>.*?</script>", "", text, flags=re.S | re.I)
    text = re.sub(r"\son\w+\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s>]+)", "", text, flags=re.I)
    return text[:limit]


def clean_html_to_text(text: str, limit: int = 4000) -> str:
    """HTML/CSS가 섞인 메일 본문을 읽을 수 있는 평문으로 정리.

    <style> 블록의 닫는 태그가 잘려나가도(unclosed) CSS가 새지 않도록,
    @import·주석·CSS 규칙 블록·조건부 주석까지 전부 제거한다.
    """
    import html as _html

    # 0) 먼저 자른다.
    # 결과는 어차피 limit 까지만 쓰는데, 예전에는 수백 KB짜리 HTML 본문 전체를
    # 아래 정규식 12개에 통과시킨 뒤 마지막에 잘랐다. 태그가 걷히면 길이가 크게
    # 줄기 때문에 넉넉히(limit 의 8배) 남겨 두고 시작해도 결과는 같다.
    if len(text) > limit * 8:
        text = text[: limit * 8]

    # 1) style/script/head 블록 제거 (닫는 태그 없으면 끝까지)
    text = re.sub(r"<style\b[\s\S]*?(?:</style>|$)", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"<script\b[\s\S]*?(?:</script>|$)", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"<head\b[\s\S]*?(?:</head>|$)", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"<!--[\s\S]*?(?:-->|$)", " ", text)  # 조건부 주석 포함
    # 2) 줄바꿈이 될 만한 태그는 개행으로
    text = re.sub(r"<\s*br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"</\s*(p|div|tr|li|h[1-6])\s*>", "\n", text, flags=re.IGNORECASE)
    # 3) 나머지 태그 제거
    text = re.sub(r"<[^>]+>", " ", text)
    # 4) 태그가 제거되며 노출된 CSS 잔재 정리
    text = re.sub(r"/\*[\s\S]*?\*/", " ", text)                 # CSS 주석
    text = re.sub(r"@(?:import|media|font-face|charset)[^;{]*[;{]", " ", text, flags=re.IGNORECASE)
    # 규칙 블록(자손 결합자 포함).
    # 예전 패턴은 `(?:\s*[,>+~\s]\s*[#.]?[\w\-]+)*` 였는데, 분리자 문자군에 \s 가
    # 들어 있어서 앞뒤 \s* 와 같은 공백을 서로 다르게 나눠 가질 수 있었다.
    # 그 상태에서 뒤의 \{ 를 못 찾으면 나눠 갖는 경우의 수를 전부 되짚느라
    # 사실상 끝나지 않는다(실제로 메일 새로고침이 여기서 멈췄다).
    # 분리자를 '기호' 와 '공백' 으로 갈라 한 가지로만 읽히게 하고, 반복도 묶어 둔다.
    if "{" in text:
        text = re.sub(
            r"[#.]?[A-Za-z][\w\-]*(?:(?:\s*[,>+~]\s*|\s+)[#.]?[\w\-]+){0,32}\s*\{[^{}]*\}",
            " ",
            text,
        )
        text = re.sub(r"\{[^{}]*\}", " ", text)                 # 남은 중괄호 블록
    # 값에 '&' 를 넣지 않는다. 엔티티는 아직 풀기 전이라 'Place: E1 101 (컨벤션홀 A&amp;B)' 의
    # '&amp;' 끝 ';' 을 선언 끝으로 읽어 'Place: …A&amp;' 를 통째로 지웠다(LMS 공지에서 실측). CSS 값에 & 는 없다.
    text = re.sub(r"[a-zA-Z\-]+\s*:\s*[^;{}\n&]+;", " ", text)   # 낱개 선언
    text = re.sub(r"#[A-Za-z][\w\-]*", " ", text)               # id 셀렉터 잔재
    # 5) HTML 엔티티 복원
    text = _html.unescape(text)
    # 6) 공백 정리 (문단 개행은 유지)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n\s*", "\n\n", text)
    text = re.sub(r"[ \t]*\n[ \t]*", "\n", text)
    return text.strip()[:limit]


def classify_folder(decoded_name: str) -> str | None:
    """폴더명을 앱 내부 키로 매핑. 관심 없는 폴더는 None."""
    name = decoded_name.strip()
    low = name.lower()
    if name.upper() == "INBOX":
        return "inbox"
    if "보낸" in name:
        return "sent"
    if "광고" in name:
        return "promo"
    if "스팸" in name or "spam" in low:
        return "spam"
    if "임시" in name or "draft" in low:
        return "draft"
    if "지운" in name or "휴지" in name or "trash" in low or "deleted" in low:
        return "trash"
    return None


# 본문 저장 형식. 이 숫자가 올라가면 예전에 받아 둔 메일도 한 번 다시 받는다
# (20KB 에서 잘려 있던 HTML 을 온전한 것으로 바꾸기 위함).
BODY_VERSION = 3
PLAIN_FETCH_LIMIT = 40000
HTML_FETCH_LIMIT = 400000
HTML_STORE_LIMIT = 300000


def parse_paren_list(text: str) -> list:
    """IMAP 의 괄호 목록(BODYSTRUCTURE 응답)을 중첩 리스트로 푼다."""
    start = text.find("(")
    if start < 0:
        return []

    def parse(pos: int) -> tuple[list, int]:
        items: list = []
        pos += 1  # 여는 괄호 건너뛰기
        while pos < len(text):
            ch = text[pos]
            if ch == " ":
                pos += 1
            elif ch == ")":
                return items, pos + 1
            elif ch == "(":
                sub, pos = parse(pos)
                items.append(sub)
            elif ch == '"':
                buf = []
                pos += 1
                while pos < len(text) and text[pos] != '"':
                    if text[pos] == "\\" and pos + 1 < len(text):
                        buf.append(text[pos + 1])
                        pos += 2
                        continue
                    buf.append(text[pos])
                    pos += 1
                items.append("".join(buf))
                pos += 1
            else:
                end = pos
                while end < len(text) and text[end] not in ' ()"':
                    end += 1
                atom = text[pos:end]
                items.append(None if atom.upper() == "NIL" else atom)
                pos = end
        return items, pos

    items, _ = parse(start)
    return items


def _bs_params(raw) -> dict:
    """("CHARSET" "UTF-8") 같은 짝 목록을 사전으로."""
    out: dict[str, str] = {}
    if isinstance(raw, list):
        for i in range(0, len(raw) - 1, 2):
            out[str(raw[i] or "").lower()] = str(raw[i + 1] or "")
    return out


def _bs_part_info(node: list) -> dict:
    def get(i):
        return node[i] if i < len(node) else None

    mime_type = str(get(0) or "").lower()
    subtype = str(get(1) or "").lower()
    params = _bs_params(get(2))
    try:
        size = int(str(get(6) or 0))
    except ValueError:
        size = 0
    # TEXT 파트에는 '줄 수' 가 하나 더 끼어 있어 뒤 항목이 한 칸씩 밀린다
    disp = get(9 if mime_type == "text" else 8)
    disposition = ""
    filename = params.get("name", "")
    if isinstance(disp, list) and disp:
        disposition = str(disp[0] or "").lower()
        filename = _bs_params(disp[1] if len(disp) > 1 else None).get("filename", filename)
    return {
        "type": f"{mime_type}/{subtype}",
        "charset": params.get("charset", ""),
        "cid": str(get(3) or "").strip().strip("<>"),
        "encoding": str(get(5) or "").lower(),
        "size": size,
        "disposition": disposition,
        "filename": decode_mime_words(filename) if filename else "",
    }


def bodystructure_parts(tree: list) -> list[dict]:
    """BODYSTRUCTURE 트리를 [{part, type, encoding, ...}] 평면 목록으로."""

    def walk(node, num: str) -> list[dict]:
        if not isinstance(node, list) or not node:
            return []
        if isinstance(node[0], list):  # 멀티파트: 자식이 앞에 늘어선다
            out = []
            index = 1
            for child in node:
                if not isinstance(child, list):
                    break
                out.extend(walk(child, f"{num}.{index}" if num else str(index)))
                index += 1
            return out
        info = _bs_part_info(node)
        info["part"] = num or "1"
        return [info]

    return walk(tree, "")


def decode_part_bytes(raw: bytes, encoding: str) -> bytes:
    """전송 인코딩만 푼다 (구조에서 알려 준 값이라 짐작할 필요가 없다)."""
    if not raw:
        return b""
    enc = (encoding or "").lower()
    if enc == "base64":
        try:
            stripped = re.sub(rb"\s+", b"", raw)
            return base64.b64decode(stripped + b"=" * (-len(stripped) % 4), validate=False)
        except Exception:
            return raw
    if enc == "quoted-printable":
        try:
            return quopri.decodestring(raw)
        except Exception:
            return raw
    return raw


def decode_part_text(raw: bytes, encoding: str, charset: str = "") -> str:
    data = decode_part_bytes(raw, encoding)
    for cs in ([charset] if charset else []) + ["utf-8", "euc-kr", "cp949"]:
        try:
            return data.decode(cs)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", "replace")


def sanitize_mail_html(text: str, limit: int = HTML_STORE_LIMIT) -> str:
    """메일 HTML 에서 스크립트만 걷어낸다. 표·그림·서식은 그대로 둔다."""
    if not text or "<" not in text:
        return ""
    if not re.search(r"<(html|body|div|table|p|br|img|span|font)\b", text, re.I):
        return ""
    text = re.sub(r"<script[^>]*>.*?</script>", "", text, flags=re.S | re.I)
    text = re.sub(r"\son\w+\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s>]+)", "", text, flags=re.I)
    return text[:limit]


_CSS_HINT = re.compile(r"@import|@media|@font-face|\{\s*[-a-z]+\s*:", re.I)
_CSS_COMMENT = re.compile(r"/\*.*?\*/", re.S)
_CSS_IMPORT = re.compile(r"@(?:import|charset)[^;\n]*;?", re.I)
# 선택자(한 줄, 200자 이내) + { 안에 중괄호 없는 내용 } — 중첩은 바깥에서 여러 번 돌려 벗긴다.
# 공백을 두 군데서 나눠 갖지 않게 써서 역추적이 터지지 않게 한다 (CLAUDE.md 5절).
_CSS_BLOCK = re.compile(r"[^{}\n]{0,200}\{[^{}]*\}")


def _css_block_or_keep(m: "re.Match[str]") -> str:
    """속성(이름: 값)이 든 블록이나 빈 블록이면 CSS 로 보고 지운다. 아니면 그대로."""
    block = m.group(0)
    inner = block.split("{", 1)[1].rstrip("}").strip()
    return " " if (":" in inner or not inner) else block


def strip_css_text(text: str) -> str:
    """평문에 섞여 들어온 CSS 를 걷어 낸다.

    Blackboard 알림 메일('일일 통지', '제출물 수신함')은 평문 파트 맨 앞에 HTML 의 <style> 내용이 그대로 들어 있다.
    목록 미리보기가 앞 300자를 쓰므로 '@import url(...fonts.googleapis...) /* Take care of image borders */' 만 보였다
    (2026-10-02 실측: 78통 중 16통, 진짜 글은 1,111자째부터).
    """
    if not text or not _CSS_HINT.search(text[:3000]):
        return text
    out = _CSS_COMMENT.sub(" ", text)
    out = _CSS_IMPORT.sub(" ", out)
    for _ in range(3):  # @media { a { } } 같은 겹친 블록
        new = _CSS_BLOCK.sub(_css_block_or_keep, out)
        if new == out:
            break
        out = new
    out = re.sub(r"[ \t]+", " ", out)
    out = re.sub(r"\n\s*\n\s*", "\n\n", out).strip()
    # 'table,\n td { … }' 처럼 줄을 넘긴 선택자 목록은 앞부분('table,')만 남는다. 맨 앞의 그런 조각을 뗀다.
    out = re.sub(r"^(?:[A-Za-z0-9_.#*>\[\]=\"\- ]{1,60},\s*)+", "", out)
    # 같은 메일에 '&nbsp;' 같은 HTML 글자 표기가 그대로 남아 있었다
    if re.search(r"&(?:[a-z]+|#\d+);", out):
        import html as _html

        out = _html.unescape(out).replace("\xa0", " ")
    return out.strip()


def tidy_plain_text(text: str, limit: int = 4000) -> str:
    """진짜 평문 파트는 지울 태그가 없다. 공백만 정리한다."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n\s*", "\n\n", text)
    return text.strip()[:limit]


def inline_image_parts(parts: list[dict]) -> list[dict]:
    """본문 안에 박힌 그림 (HTML 이 cid: 로 가리키는 것)."""
    return [
        {
            "part": part["part"],
            "cid": part["cid"],
            "type": part["type"],
            "encoding": part["encoding"],
            "size": part["size"],
        }
        for part in parts
        if part["type"].startswith("image/") and part["cid"]
    ]


def attachment_parts(parts: list[dict]) -> list[dict]:
    """따로 내려받는 첨부 파일."""
    out = []
    for part in parts:
        if part["disposition"] != "attachment" and not part["filename"]:
            continue
        if part["type"].startswith("text/") and not part["filename"]:
            continue
        out.append(
            {
                "part": part["part"],
                "name": part["filename"] or "첨부파일",
                "type": part["type"],
                "size": part["size"],  # 전송 인코딩 뒤 크기 (base64 면 실제의 약 4/3)
                "encoding": part["encoding"],
                # 이름을 파트 머리말까지 보고 정했다는 표시 (없는 예전 '첨부파일' 은 한 번 다시 받는다 — _fetch_with.stale)
                "nameChecked": True,
            }
        )
    return out


def read_people(value: str) -> list[dict]:
    """머리말의 받는 사람·참조 → [{name, email}].

    예전엔 parseaddr 로 읽었는데, 주소가 둘 이상이면 파이썬이 빈 값을 준다. 그래서 여럿이 받은 메일은 받는 사람이
    통째로 비었고, 참조는 받지도 않아 '전체 답장' 이 보낸 사람에게만 갔다(2026-12-23 실측: 998통 중 참조가 있는
    메일 36통, 여럿이 받은 메일 2통. 받는 사람이 빈 나머지는 모두 숨은 참조거나 칸이 없는 메일). 이름은 주소를 나눈 뒤에
    푼다 — 먼저 풀면 '김, 박' 같은 이름 속 쉼표에서 주소가 갈라진다.
    파이썬은 한 곳만 어긋나도(끝의 쉼표, 따옴표 없는 괄호) 모두 버리므로, 비면 다 푼 글에서 주소를 하나씩 찾는다.
    """
    def read(text: str) -> list[dict]:
        out = []
        for name, addr in getaddresses([text]):
            addr = addr.strip()
            if "@" not in addr:
                continue  # 'undisclosed-recipients:;' (모두 숨은 참조)
            name = _one_line(decode_mime_words(name))
            out.append({"name": "" if name.lower() == addr.lower() else name, "email": addr})
        return out

    def scan(text: str) -> list[dict]:
        found: dict[str, dict] = {}
        for m in re.finditer(r"([^<>,;]*)<\s*([^<>\s,;]+@[^<>\s,;]+)\s*>|([\w.+-]+@[\w-]+(?:\.[\w-]+)+)", text):
            name = "" if m[3] or re.search(r"[()\[\]@]", m[1]) else m[1].strip(" \"'")
            addr = m[3] or m[2]
            found.setdefault(addr.lower(), {"name": name, "email": addr})
        return list(found.values())

    value = _one_line(str(value or ""))
    # 규격과 달리 세미콜론으로 나눈 메일도 있다
    return read(value) or read(value.replace(";", ",")) or scan(_one_line(decode_mime_words(value)))


def _one_line(text: str) -> str:
    """줄바꿈 같은 제어 문자를 빈칸으로. 인코딩된 이름에 줄바꿈이 숨어 있으면 답장할 때 참조가 통째로 빠졌다."""
    return re.sub(r"[\x00-\x1f\x7f]+", " ", text).strip()


def recipient_fields(headers: dict[str, str]) -> dict:
    """메일에 적어 두는 받는 사람 칸. toName/toEmail 은 첫 사람(목록·검색용), 모두는 to·cc 에."""
    to, cc = read_people(headers.get("to", "")), read_people(headers.get("cc", ""))
    first = to[0] if to else {"name": "", "email": ""}
    return {"toName": first["name"] or first["email"], "toEmail": first["email"], "to": to, "cc": cc}


def sender_fields(headers: dict[str, str]) -> dict:
    """보낸 사람. 이름에 쉼표·대괄호가 있으면 parseaddr 가 주소까지 버리므로 그때는 주소부터 나눠 읽는다."""
    value = headers.get("from", "")
    name, email = parseaddr(decode_mime_words(value))
    if "@" not in email:
        people = read_people(value)
        if people:
            name, email = people[0]["name"], people[0]["email"]
    return {"fromName": name or email, "fromEmail": email}


def mail_people(mail: dict, field: str = "to") -> list[tuple[str, str]]:
    """저장된 메일의 받는 사람(to)·참조(cc) [(이름, 주소)]. 아직 모두 읽지 못한 예전 메일은 toEmail 하나로."""
    people = mail.get(field)
    if isinstance(people, list):
        return [(str(p.get("name") or ""), str(p["email"])) for p in people if isinstance(p, dict) and p.get("email")]
    if field != "to" or not mail.get("toEmail"):
        return []
    name, addr = str(mail.get("toName") or ""), str(mail["toEmail"])
    return [("" if name == addr else name, addr)]


def _parse_one_message(client, msg_id: int, folder_key: str) -> dict | None:
    fetched = client.fetch_message(msg_id)
    if not fetched["headers"]:
        # 폴더가 안 열렸거나 서버가 거절한 것. 그대로 만들면 '(제목 없음)' 빈 메일이 저장돼 다시 받지도 않는다
        raise RuntimeError("서버가 머리말을 주지 않았습니다")
    headers = parse_headers(fetched["headers"])
    seen = fetched["seen"]
    sender = sender_fields(headers)
    from_name, from_email = sender["fromName"], sender["fromEmail"]
    date_iso = ""
    try:
        date_iso = parsedate_to_datetime(headers.get("date", "")).isoformat()
    except Exception:
        pass
    parts = fetched["parts"]
    raw = fetched["raw"]
    text_part, html_part = fetched["textPart"], fetched["htmlPart"]

    if parts:
        full_body = (
            tidy_plain_text(
                decode_part_text(raw.get(text_part["part"], b""), text_part["encoding"], text_part["charset"])
            )
            if text_part
            else ""
        )
        html_text = (
            decode_part_text(raw.get(html_part["part"], b""), html_part["encoding"], html_part["charset"])
            if html_part
            else ""
        )
        body_html = sanitize_mail_html(html_text)
        # text/html 이라고 적어 놓고 태그 하나 없는 메일이 있다(정원초과 알림이 그랬다).
        # 그런 메일은 HTML 로 그릴 게 없으니 평문으로 삼는다. 안 그러면 본문이 통째로 빈다.
        if not full_body.strip() and not body_html and html_text.strip():
            full_body = tidy_plain_text(html_text)
    else:
        # 구조를 못 읽은 경우에만 예전의 짐작 방식
        full_body = decode_body_snippet(raw.get("1", b""), limit=4000)
        body_html = decode_body_html(raw.get("2", b"")) or decode_body_html(raw.get("1", b""))

    full_body = strip_css_text(full_body)
    if not full_body.strip() and body_html:
        # 그림·표뿐이라 평문이 비는 메일도 있다. 목록 미리보기가 비지 않게.
        full_body = clean_html_to_text(body_html, 4000)

    inline_images = inline_image_parts(parts)
    attachments = attachment_parts(parts)
    return {
        "id": f"{folder_key}:{msg_id}",
        "uid": msg_id,
        "folder": folder_key,
        "messageId": headers.get("message-id", "").strip(),
        "subject": decode_mime_words(headers.get("subject", "(제목 없음)")),
        "fromName": from_name or from_email,
        "fromEmail": from_email,
        **recipient_fields(headers),
        "date": date_iso,
        "isReply": bool(headers.get("in-reply-to")),
        "unread": not seen,
        "snippet": full_body[:300],
        "body": full_body,
        # 원본 HTML (있을 때만). 화면에서 스크립트 막은 iframe 으로 그린다.
        "bodyHtml": body_html,
        # 본문 안의 그림. 열어 볼 때 이 목록을 보고 따로 받아 온다.
        "inlineImages": inline_images,
        "attachments": attachments,
        "hasAttachment": bool(attachments),
        "bodyVersion": BODY_VERSION,
    }


def fetch_inline_images(
    uid: int,
    folder_key: str,
    images: list[dict],
    max_total: int = 12 * 1024 * 1024,
) -> dict[str, bytes]:
    """본문 그림들을 한 번의 접속으로 모두 받아 온다.

    그림마다 따로 접속하면 여섯 장짜리 주간소식 한 통에 로그인을 여섯 번 한다.
    """
    if not images:
        return {}
    if not SCHOOL_EMAIL or not SCHOOL_EMAIL_PASSWORD:
        raise RuntimeError(_missing_account_message(SCHOOL_EMAIL, SCHOOL_EMAIL_PASSWORD))

    with imap_session() as client:
        raw_name = None
        for raw, decoded in client.list_folders():
            if classify_folder(decoded) == folder_key:
                raw_name = raw
                break
        if not client.select_folder(raw_name or "INBOX"):
            return {}

        wanted = []
        budget = max_total
        for image in images:
            # base64 는 원본보다 4/3 커진다. 서버가 알려 준 크기 그대로 달라고 한다.
            size = min(int(image.get("size") or 0) or 2_000_000, budget)
            if size <= 0:
                break
            wanted.append((image["part"], size + 1024))
            budget -= size
        raw_parts = client.fetch_parts(uid, wanted)
        out: dict[str, bytes] = {}
        for image in images:
            blob = raw_parts.get(image["part"])
            if blob:
                out[image["cid"]] = decode_part_bytes(blob, image.get("encoding", ""))
        return out


# ===== 메일에서 행사 날짜 뽑기 (AI 없이) =====
# 행사 날짜(eventDate)는 원래 Gemini 가 뽑았다. 키가 없는 대부분의 사용자에게는 비어 있어서
# 달빛제·세미나·영화제 같은 학교 행사가 캘린더에 하나도 안 나왔다.
# 학교 안내 메일은 날짜를 거의 정해진 모양으로 쓴다:
#   '오는 9월 18일(금)에 개최되는' / '일시: 9월 22일(화), 16:30' / 제목의 '(Sep.22 (Tue), 16:30'
# 이런 모양만 골라 읽는다. 신청 기간·마감일을 행사일로 잘못 잡지 않도록
# '행사처럼 보이는 메일' 에서, '일시·개최·열리는' 같은 말 가까이의 날짜를 먼저 본다.

_EVENT_WORDS = (
    "행사", "축제", "달빛제", "세미나", "특강", "설명회", "공연", "영화제", "콘서트", "간담회",
    "워크숍", "워크샵", "박람회", "캠프", "페스티벌", "festival", "seminar", "colloquium",
    "콜로퀴움", "강연", "포럼", "시상식", "체육대회", "오픈하우스", "부스", "투어",
    # 'Distinguished Lecture Series' 가 '세미나' 라는 말 없이 와서 캘린더에 안 나왔다(2026-10-07 DLS 메일).
    # 그냥 'lecture' 는 수업 메일(Lecture 5 …)까지 걸려서 묶음 말로만 넣는다.
    "lecture series", "distinguished lecture", "special lecture", "invited lecture", "keynote",
    "symposium", "심포지엄",
)
_MONTHS_EN = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
# 날짜 하나: 9월 18일 / 9/18 / 9.18( / 11. 30.(월) / 2026. 9. 18 / Sep.22 / September 22 / November 17th
# 2026-11-12 실측: 'November 17th at 4:30 pm'(EECS&AI Colloquium)·'Nov. 30th'·'11. 30.(월)'(대학원 세미나)를 못 읽어
# 관심 분야 세미나가 캘린더에 안 올라갔다. 서수 꼬리(st·nd·rd·th)와, 요일 괄호 앞 날짜 뒤의 점을 받는다.
_DATE_PATTERNS = [
    re.compile(r"(?:(20\d{2})\s*년\s*)?(\d{1,2})\s*월\s*(\d{1,2})\s*일"),
    re.compile(r"(?:(20\d{2})\s*[./-]\s*)?(\d{1,2})\s*[./]\s*(\d{1,2})(?=\.?\s*[\(（]|\s*\(?[월화수목금토일]|\s*,|\s*~|\s*$|\s)"),
    re.compile(r"\b(?:(20\d{2})\s*)?(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s*(\d{1,2})(?:st|nd|rd|th)?\b", re.I),
]
_TIME_RE = re.compile(r"(?:(오전|오후)\s*)?(\d{1,2})\s*[:시]\s*(\d{2})?(?:\s*분)?\s*(AM|PM|am|pm)?")
# 이 말 뒤에 오는 날짜가 행사일일 가능성이 높다
_EVENT_ANCHORS = re.compile(r"일\s*시|개최|열리는|열립니다|진행되는|진행합니다|Date|When|행사일|일정\s*:|날\s*짜")
# 이 말 가까이의 날짜는 행사일이 아니다 (신청·마감)
_NOT_EVENT = re.compile(r"신청\s*기간|접수\s*기간|마감|까지\s*신청|제출|deadline|~\s*\d", re.I)


def _date_from_match(match: re.Match, pattern_index: int, base: datetime) -> datetime | None:
    year_text, month_text, day_text = match.group(1), match.group(2), match.group(3)
    try:
        month = _MONTHS_EN[month_text[:3].lower()] if pattern_index == 2 else int(month_text)
        day = int(day_text)
        year = int(year_text) if year_text else base.year
        found = datetime(year, month, day)
    except (ValueError, KeyError, TypeError):
        return None
    # 연도를 안 적었는데 메일보다 두 달 넘게 앞이면 다음 해 이야기다
    if not year_text and found < base - timedelta(days=60):
        found = found.replace(year=found.year + 1)
    # 메일 날짜에서 너무 먼 것은 행사일이 아니다 (연혁·다른 해 이야기)
    if abs((found - base).days) > 200:
        return None
    return found


def _time_after(text: str, start: int) -> tuple[int, int] | None:
    """날짜 바로 뒤(40자 안)에 적힌 시각."""
    window = text[start:start + 40]
    match = _TIME_RE.search(window)
    if not match:
        return None
    hour = int(match.group(2))
    minute = int(match.group(3) or 0)
    half = match.group(1) or ""
    ampm = (match.group(4) or "").lower()
    if (half == "오후" or ampm == "pm") and hour < 12:
        hour += 12
    if hour > 23 or minute > 59:
        return None
    return hour, minute


def guess_event_date(subject: str, body: str, mail_date: str = "") -> str:
    """행사 안내 메일이면 행사 날짜(ISO)를, 아니면 빈 문자열."""
    subject = subject or ""
    body = (body or "")[:6000]
    text_all = f"{subject}\n{body}"
    lowered = text_all.lower()
    if not any(word in lowered for word in _EVENT_WORDS):
        return ""
    try:
        base = datetime.fromisoformat(str(mail_date).replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        base = datetime.now()

    def dates_in(text: str) -> list[tuple[int, datetime, int]]:
        found = []
        for index, pattern in enumerate(_DATE_PATTERNS):
            for match in pattern.finditer(text):
                when = _date_from_match(match, index, base)
                if when:
                    found.append((match.start(), when, match.end()))
        found.sort(key=lambda item: item[0])
        return found

    def with_time(text: str, item: tuple[int, datetime, int]) -> str:
        _, when, end = item
        clock = _time_after(text, end)
        if clock:
            when = when.replace(hour=clock[0], minute=clock[1])
            return when.isoformat(timespec="minutes")
        return when.date().isoformat()

    def usable(text: str, item: tuple[int, datetime, int]) -> bool:
        before = text[max(0, item[0] - 25):item[0]]
        return not _NOT_EVENT.search(before)

    # 1) 제목의 날짜 (세미나 메일은 제목에 날짜·시각을 넣는다)
    #    '4:30PM Sep 22' 처럼 시각이 날짜 앞에 오기도 한다
    for item in dates_in(subject):
        if usable(subject, item):
            found = with_time(subject, item)
            if "T" not in found:
                lead = re.search(r"(\d{1,2}):(\d{2})\s*(AM|PM)", subject, re.I)
                if lead:
                    hour = int(lead.group(1)) % 12 + (12 if lead.group(3).upper() == "PM" else 0)
                    found = f"{found}T{hour:02d}:{lead.group(2)}"
                else:
                    # 뇌과학과는 'Seminar - 16:00, October 7(Wed)' 처럼 24시 시각을 날짜 앞에 쓴다
                    lead = re.search(r"(?<![\d:])([01]?\d|2[0-3]):([0-5]\d)(?![\d:])", subject)
                    if lead:
                        found = f"{found}T{int(lead.group(1)):02d}:{lead.group(2)}"
            return found
    # 2) '일시·개최·열리는' 가까이의 날짜
    for anchor in _EVENT_ANCHORS.finditer(body):
        # '오는 10월 14일(수)부터 … DGIST R1 203호에서 「…세미나」 를 개최합니다.' 처럼 날짜가 문장 앞에,
        # '개최' 가 문장 끝에 오면 40자 앞까지만 봐서 못 찾고, 아래 일정 목록의 '10월 19일' 을 잡았다(실측).
        # 그래서 같은 줄이면 200자 앞까지 본다.
        line_start = body.rfind("\n", 0, anchor.start()) + 1
        offset = max(0, min(anchor.start() - 40, max(line_start, anchor.start() - 200)))
        near = body[offset:anchor.end() + 60]
        for item in dates_in(near):
            shifted = (item[0] + offset, item[1], item[2] + offset)
            if usable(body, shifted):
                return with_time(body, shifted)
    return ""


# ===== 세미나 메일에서 연사·발표 제목·장소 뽑기 (AI 없이) =====
# 학과 세미나 안내는 거의 같은 모양이다(2026-10 실제 메일 11통으로 맞춤):
#   '3. Speaker: Prof. Heechan Kim(POSTECH)' / '- 연사: 이평세 교수 (…)' / '4. Venue : E4-114'
#   이름표 없이 번호만: '2. Prof. Jongwoo Lim (Seoul National University)' '3. Next-Generation Battery…' '4. Venue: E7 242'
#   이름표만 한 줄, 값은 다음 줄: '📍 개최 장소' ↵ 'DGIST R1 2층 203호( 국제회의실)'
#   메일 편집기가 글자 사이에 빈칸을 넣어 'Spe a k' 'Venu' 'H o st' 처럼 깨진 이름표도 있다.
_SEMINAR_LABELS = {
    "speaker": ("연사", "발표자", "강연자", "강사", "speaker", "presenter", "lecturer"),
    "title": ("발표제목", "강연제목", "제목", "주제", "title", "topic"),
    "place": ("장소", "개최장소", "venue", "place", "location"),
}
_SEM_BULLET = re.compile(r"^\s*(?:\d{1,2}\s*[.)]|[-•▶·*※]|[①-⑩])\s*")
_SEM_PERSON = re.compile(r"prof\.|professor|교수|ph\.?\s*d|박사|\bdr\.|연구원|대표|ceo", re.I)
_SEM_ROOM = re.compile(
    r"^(?:[A-Z]\d{1,2}(?:\s|-|$)|[A-Z]\d{1,2}\s*\d{2,3})|\d{2,3}\s*호|room\b|hall\b|홀|강당|세미나실|회의실|online|온라인|zoom|webex",
    re.I,
)
_SEM_DATEISH = re.compile(
    r"\d{1,2}\s*월\s*\d{1,2}\s*일|\b20\d{2}\s*[./]|\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s*\d|\d{1,2}\s*:\s*\d{2}",
    re.I,
)


def _sem_label(label: str) -> str | None:
    letters = re.sub(r"[^a-z가-힣]", "", label.lower())
    if not letters or len(letters) > 12:
        return None
    for field, names in _SEMINAR_LABELS.items():
        for name in names:
            if letters == name or letters.startswith(name) or (len(letters) >= 4 and name.startswith(letters)):
                return field
    return None


def _sem_clean(value: str) -> str:
    value = re.sub(r"[『』「」“”\"]", " ", value)
    # '( H o st : Hyosang Lee, Ph.D. )' '(초청자 : 고재원 교수 )' 는 연사가 아니다
    value = re.sub(r"[(（]\s*(?:h\s*o\s*s\s*t\w*|초청자?|hosted)\b[^)）]*[)）]", " ", value, flags=re.I)
    value = re.sub(r"\s+", " ", value).strip(" -:·,")
    value = re.sub(r"\s+([).,])", r"\1", value)
    value = re.sub(r"([(])\s+", r"\1", value)
    # 'E4 -114 호' → 'E4-114호'
    value = re.sub(r"(?<=[A-Za-z0-9])\s*-\s*(?=\d)", "-", value)
    value = re.sub(r"(\d)\s+호", r"\1호", value)
    return value[:160]


# 연사·제목을 뽑을 메일: 발표가 있는 행사만. 공모전·설명회·출결 메일에서 '상금' 이나 '메일 제목' 을
# 발표 제목으로 잘못 뽑았다(실측). 그래서 _EVENT_WORDS 보다 좁게, 제목과 본문 앞부분만 본다.
_TALK_WORDS = (
    "세미나", "seminar", "콜로키움", "콜로퀴움", "colloquium", "특강", "강연",
    "lecture series", "distinguished lecture", "special lecture", "invited lecture",
    "심포지엄", "symposium", "포럼", "forum", "keynote",
)  # 그냥 'lecture' 는 교수학습센터 '강의성찰(Lecture Reflection)' 메일까지 걸렸다


def guess_seminar_info(subject: str, body: str) -> dict[str, str]:
    """세미나·특강 안내 메일이면 {speaker, title, place} 중 찾은 것만. 없으면 빈 dict."""
    text = f"{subject or ''}\n{(body or '')[:1500]}".lower()
    if not any(word in text for word in _TALK_WORDS):
        return {}
    lines = [ln.strip() for ln in re.sub(r"<[^>]+>", " ", (body or "")[:6000]).splitlines()]
    lines = [ln for ln in lines if ln and not ln.startswith(("http", "▶ omn", "base64"))]
    found: dict[str, str] = {}
    loose: list[str] = []  # 이름표 없이 번호만 붙은 줄
    for i, raw in enumerate(lines):
        # 이름표 없는 줄은 '2. Prof. …' 처럼 숫자 번호가 붙은 것만 짐작한다. '- bs101 … · 미제출' 같은
        # 목록(강의성찰 안내)을 발표 제목으로 읽은 적이 있다.
        numbered = bool(re.match(r"^\s*\d{1,2}\s*[.)]", raw))
        line = _SEM_BULLET.sub("", raw)
        line = re.sub(r"^[^\w가-힣(]+", "", line)  # 앞쪽 그림 글자(📍🔹)
        if not line:
            continue
        pair = re.match(r"^(.{1,20}?)\s*[:：]\s*(.*)$", line)
        head, rest, sep = (pair.group(1), pair.group(2), True) if pair else (line, "", False)
        field = _sem_label(head)
        if field and sep and rest.strip():
            found.setdefault(field, _sem_clean(rest))
        elif field and not sep and i + 1 < len(lines) and len(line) <= 12:
            # 이름표만 한 줄: 값은 다음 줄
            found.setdefault(field, _sem_clean(_SEM_BULLET.sub("", lines[i + 1])))
        elif numbered and not sep:
            loose.append(_sem_clean(line))
    # 이름표 없는 줄 짐작은 제목부터 세미나인 메일에서만 한다. 본문 어딘가에 'seminar' 가 든
    # 강의성찰 안내의 '3. 이렇게 써 주시면…' 을 발표 제목으로 읽었다.
    if not any(word in (subject or "").lower() for word in _TALK_WORDS):
        loose = []
    for item in loose:
        if _SEM_DATEISH.search(item) and len(item) < 40:
            continue
        if "speaker" not in found and _SEM_PERSON.search(item) and len(item) <= 120:
            found["speaker"] = item
        elif "place" not in found and _SEM_ROOM.search(item) and len(item) <= 60:
            found["place"] = item
        elif "title" not in found and len(item) >= 15 and not _SEM_PERSON.search(item[:20]):
            found["title"] = item
    # '교수, UNIST' 처럼 이름이 빠진 것은 연사로 쓰지 않는다
    speaker = found.get("speaker", "")
    if speaker and re.match(r"^(교수|prof\.?|professor)\s*[,，]", speaker, re.I):
        found.pop("speaker")
    return {k: v for k, v in found.items() if v and len(v) >= 2}


_RANGE_JOIN = re.compile(r"^\s*(?:\([^)]{0,6}\)\s*)?(?:부터|~|∼|–|—|-)\s*")


def guess_event_end(subject: str, body: str, start_iso: str, mail_date: str = "") -> str:
    """행사 날짜(start_iso) 바로 뒤에 '부터 …까지' / '~' 로 끝나는 날이 적혀 있으면 그 날(YYYY-MM-DD).

    연례 비즈니스 모델 세미나처럼 '10월 14일(수)부터 10월 20일(화)까지 총 5일간' 인 행사를
    하루짜리로 올려 앞의 나흘이 캘린더에 없었다. 2주 넘는 기간은 신청 기간일 가능성이 커서 보지 않는다.
    """
    if not start_iso:
        return ""
    try:
        start = datetime.fromisoformat(start_iso[:10])
        base = datetime.fromisoformat(str(mail_date).replace("Z", "+00:00")).replace(tzinfo=None) if mail_date else start
    except ValueError:
        return ""
    text = f"{subject or ''}\n{(body or '')[:6000]}"
    for index, pattern in enumerate(_DATE_PATTERNS):
        for match in pattern.finditer(text):
            when = _date_from_match(match, index, base)
            if not when or when.date() != start.date():
                continue
            join = _RANGE_JOIN.match(text[match.end():match.end() + 12])
            if not join:
                continue
            tail = text[match.end() + join.end():match.end() + join.end() + 30]
            for index2, pattern2 in enumerate(_DATE_PATTERNS):
                hit = pattern2.match(tail)
                if not hit and index2 == 0:
                    # '10월 14일부터 20일까지' 처럼 달을 생략한 끝날
                    day_only = re.match(r"(\d{1,2})\s*일", tail)
                    if day_only:
                        try:
                            end = start.replace(day=int(day_only.group(1)))
                        except ValueError:
                            end = None
                        if end and 0 < (end - start).days <= 14:
                            return end.date().isoformat()
                if not hit:
                    continue
                end = _date_from_match(hit, index2, start)
                if end and 0 < (end - start).days <= 14:
                    return end.date().isoformat()
    return ""


def guess_event_days(subject: str, body: str, start_iso: str, end_iso: str, mail_date: str = "") -> list[str]:
    """여러 날 행사에서 본문에 날짜를 하나하나 적어 두었으면 그 날들만(주말을 건너뛰는 일정).

    비즈니스 모델 세미나는 '10월 14일부터 20일까지 총 5일간' 이고 14·15·16·19·20 일을 따로 적었다.
    기간 전체로 칠하면 쉬는 토·일까지 행사로 보인다. 적힌 날이 셋 이상일 때만 믿는다.
    """
    try:
        start = datetime.fromisoformat(start_iso[:10])
        end = datetime.fromisoformat(end_iso[:10])
        base = datetime.fromisoformat(str(mail_date).replace("Z", "+00:00")).replace(tzinfo=None) if mail_date else start
    except ValueError:
        return []
    text = f"{subject or ''}\n{(body or '')[:6000]}"
    days = set()
    for index, pattern in enumerate(_DATE_PATTERNS):
        for match in pattern.finditer(text):
            when = _date_from_match(match, index, base)
            if when and start <= when <= end:
                days.add(when.date().isoformat())
    span = (end - start).days + 1
    return sorted(days) if 3 <= len(days) < span else []


def build_contacts(emails: list[dict]) -> list[dict]:
    """메일함에서 본 주소로 자동완성용 연락처 목록 생성 (@dgist 우선, 빈도순)."""
    counts: dict[str, dict] = {}
    for mail in emails:
        pairs = [(mail.get("fromName"), mail.get("fromEmail"))]
        if mail.get("folder") == "sent":
            pairs += mail_people(mail, "to") + mail_people(mail, "cc")
        for name, addr in pairs:
            addr = (addr or "").strip().lower()
            if not addr or "@" not in addr:
                continue
            entry = counts.setdefault(addr, {"email": addr, "name": name or "", "count": 0})
            entry["count"] += 1
            if name and not entry["name"]:
                entry["name"] = name
    contacts = list(counts.values())
    # @dgist.ac.kr 먼저, 그다음 빈도 높은 순
    contacts.sort(key=lambda c: (0 if c["email"].endswith("dgist.ac.kr") else 1, -c["count"], c["email"]))
    return contacts[:300]


def _load_cached_emails() -> dict[str, dict]:
    """지난번에 받아 둔 메일을 id 로 찾을 수 있게 펼친다."""
    try:
        with open(EMAILS_LOG, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    mails = data.get("emails") if isinstance(data, dict) else None
    if not isinstance(mails, list):
        return {}
    return {m["id"]: m for m in mails if isinstance(m, dict) and m.get("id")}


def fetch_school_emails(days: int | None = None, max_count: int | None = None) -> list[dict]:
    """받은편지함 + 보낸편지함 + 광고편지함을 각각 최근 메일 수집.

    예전에는 새로고침할 때마다 49통을 처음부터 다시 받았다. 한 통에 0.135초씩
    걸리니 그것만으로 6.6초다. 메일 목록은 대부분 그대로인데 매번 전부 다시
    받을 이유가 없다.

    이제 서버에는 'UID 목록'만 물어보고(0.08초), 이미 갖고 있는 UID 는
    저장해 둔 것을 그대로 쓴다. 새로 온 것만 받는다.
    읽음 여부는 바뀔 수 있으므로 그 부분만 따로 맞춘다.
    """
    if not SCHOOL_EMAIL or not SCHOOL_EMAIL_PASSWORD:
        raise RuntimeError(_missing_account_message(SCHOOL_EMAIL, SCHOOL_EMAIL_PASSWORD))
    from runtime_config import MAIL_KEEP_DAYS, MAIL_KEEP_MAX

    days = int(days or MAIL_KEEP_DAYS)
    max_count = int(max_count or MAIL_KEEP_MAX)

    print(f"학교 메일 서버 접속 중... ({SCHOOL_IMAP_HOST}) · 최근 {days}일, 폴더마다 {max_count}통까지")
    global _ACTIVE_CLIENT
    with imap_session() as client:
        _ACTIVE_CLIENT = client  # 화면 서버 안에서 돌 때 '멈추기' 가 이 연결을 끊는다 (abort_refresh)
        try:
            return _fetch_with(client, days, max_count)
        finally:
            _ACTIVE_CLIENT = None


def _fetch_headers(client: "MiniIMAP", uids: list[int], names: str) -> dict[int, dict[str, str]]:
    """{UID: 머리말}. 100통씩 한 번에 묻는다 (BODY.PEEK 이라 읽음 표시는 그대로)."""
    out: dict[int, dict[str, str]] = {}
    for i in range(0, len(uids), 100):
        chunk = uids[i : i + 100]
        status, lines = client.cmd(f"UID FETCH {','.join(map(str, chunk))} (UID BODY.PEEK[HEADER.FIELDS ({names})])")
        if status != "OK":
            continue
        pending: bytes | None = None
        for line, literal in lines:
            m = re.search(rb"\bUID (\d+)", line)
            if literal is not None:
                if m:
                    out[int(m.group(1))] = parse_headers(literal)
                else:
                    pending = literal  # 'UID n' 이 리터럴 뒤 줄에 오는 서버
            elif m and pending is not None:
                out[int(m.group(1))] = parse_headers(pending)
                pending = None
    return out


FILL_MAX = 1000  # 한 번에 채우는 통수(998통 12.6초). 채우는 동안 메일 열기·보내기가 기다린다


def _fill_recipients(client: "MiniIMAP", targets: list[tuple[str, str]], emails: list[dict]) -> None:
    """1.12.71 까지 받아 둔 메일(받는 사람 하나, 참조 없음)의 머리말만 물어 받는 사람을 채운다. 본문은 다시 받지 않는다.

    새 메일을 다 받은 뒤 맨 끝에 한다. 여기서 끊겨도 받은 메일은 저장하고, 못 채운 것은 다음 확인 때 채운다."""
    old = [m for m in emails if "cc" not in m][:FILL_MAX]
    try:
        for raw, key in targets:
            mails = {int(m["uid"]): m for m in old if m.get("folder") == key}
            if not mails or not client.select_folder(raw):
                continue
            for uid, headers in _fetch_headers(client, list(mails), "FROM TO CC").items():
                mail = mails.get(uid)
                if mail is None:
                    continue
                fields = recipient_fields(headers)
                if not fields["to"] and "@" in str(mail.get("toEmail") or ""):
                    # 이번에 못 읽었으면 전에 읽은 주소를 지킨다
                    fields = {"to": [{"name": n, "email": a} for n, a in mail_people(mail)], "cc": fields["cc"]}
                if not mail.get("fromEmail"):
                    fields |= sender_fields(headers)
                mail.update(fields)
    except _CONNECTION_ERRORS as exc:
        print(f"  받는 사람을 다 채우지 못했습니다(다음 확인 때 이어서): {exc}")
        close_session(logout=False)


def _fetch_with(client: "MiniIMAP", days: int, max_count: int) -> list[dict]:
    cached = _load_cached_emails()

    # 폴더 발견 및 분류
    targets = []  # (raw, key)
    seen_keys = set()
    for raw, decoded in client.list_folders():
        key = classify_folder(decoded)
        if key and key not in seen_keys:
            targets.append((raw, key))
            seen_keys.add(key)
    if "inbox" not in seen_keys:
        targets.insert(0, ("INBOX", "inbox"))

    since = datetime.now() - timedelta(days=days)
    emails = []
    reused_total = 0
    fetched_total = 0
    # 모든 폴더의 SELECT·검색을 한 번에 보낸다 (MiniIMAP.pipeline 설명). 검색 조건은 search_* 와 같다.
    # 휴지통은 받은 날짜가 아니라 버린 순서로 (search_all 설명 참고)
    date_str = since.strftime("%d-%b-%Y")
    batch = []
    for raw, key in targets:
        batch += [
            f"SELECT {client._quote(raw)}",
            "UID SEARCH NOT DELETED" if key == "trash" else f"UID SEARCH NOT DELETED SINCE {date_str}",
            "UID SEARCH NOT DELETED UNSEEN",
            "UID SEARCH NOT DELETED FLAGGED",
        ]
    answers = client.pipeline(batch)
    # 지금 열려 있는 폴더: 마지막 SELECT 의 폴더 (실패한 SELECT 는 아무 폴더도 안 연 상태로 둔다)
    selected = targets[-1][0] if targets and answers[-4][0] == "OK" else None
    for n, (raw, key) in enumerate(targets):
        (sel_status, _), found, unseen_ans, flagged_ans = answers[4 * n : 4 * n + 4]
        if sel_status != "OK":
            continue
        ids = MiniIMAP.search_ids(*found)[-max_count:]
        unseen = set(MiniIMAP.search_ids(*unseen_ans))
        flagged = set(MiniIMAP.search_ids(*flagged_ans))

        def stale(msg_id: int) -> bool:
            """예전 방식으로 받아 둔 메일은 본문이 잘려 있어 한 번 다시 받는다."""
            mail = cached.get(f"{key}:{msg_id}")
            if not mail:
                return True
            if any(a.get("name") == "첨부파일" and not a.get("nameChecked") for a in mail.get("attachments") or []):
                return True  # 이름을 못 읽었던 첨부(예전 앱이 보낸 것) — 이 메일만 다시 받는다
            return int(mail.get("bodyVersion", 1) or 1) < BODY_VERSION

        fresh = [i for i in ids if stale(i)]
        reused = len(ids) - len(fresh)
        reused_total += reused
        fetched_total += len(fresh)
        if fresh:
            print(f"  [{key}] 새 메일 {len(fresh)}건 받는 중 (이미 있는 {reused}건은 건너뜀)")
            # 검색은 한꺼번에 했으니, 받을 것이 있는 폴더만 다시 연다
            if selected != raw:
                if not client.select_folder(raw):
                    print(f"    [{key}] 폴더를 다시 열지 못해 새 메일을 건너뜁니다")
                    selected = None  # SELECT 가 실패하면 서버에는 열린 폴더가 없다
                    fresh = []
                    ids = [i for i in ids if not stale(i)]
                else:
                    selected = raw
        else:
            print(f"  [{key}] 새 메일 없음 ({reused}건 그대로)")

        for msg_id in reversed(ids):
            mail_id = f"{key}:{msg_id}"
            if not stale(msg_id):
                mail = dict(cached[mail_id])
                # 본문은 그대로 두고 읽음·별표만 서버 기준으로 맞춘다
                mail["unread"] = msg_id in unseen
                mail["starred"] = msg_id in flagged
                emails.append(mail)
                continue
            try:
                mail = _parse_one_message(client, msg_id, key)
                if mail:
                    mail["starred"] = msg_id in flagged
                    emails.append(mail)
            except Exception as e:
                print(f"    메일 {key}:{msg_id} 처리 실패: {e}")

    _fill_recipients(client, targets, emails)
    print(
        f"메일 {len(emails)}건 (새로 받은 것 {fetched_total}건, "
        f"그대로 쓴 것 {reused_total}건, 폴더 {len(targets)}개)"
    )
    return emails


# 2026-10-12 점검: 받은 편지함 60통 중 44통(73%)이 '기타' 였다. 낱말이 한국어뿐이라
# 'Seminar'·'Colloquium'·'Symposium' 세미나 9통이 빠졌고, Blackboard 알림·과목 공지 16통과
# 외부 서비스 인증번호 7통은 갈 곳이 없었다. 또 '지원팀' 을 먼저 봐서 창업지원팀 공모전이 행정이 됐다.
# 그래서 무리를 둘 더하고(수업·LMS, 계정·알림), 내용(행사·진로)을 보낸 부서(행정)보다 먼저 본다.
_CAT_ACCOUNT = re.compile(
    r"verification code|인증\s*번호|인증\s*코드|패스키|passkey|계정\s*생성|account (?:created|security)|"
    r"이메일 주소 인증|verify your|비밀번호 재설정|password reset|새 기기|로그인 알림|security alert|welcome to",
    re.I,
)
_CAT_COURSE = re.compile(
    r"\[\s*20\d{2}_\d\s*학기\s*\]|일일 통지|제출물 수신함|강의\s*성찰|교수학습센터|강의\s*평가|"
    r"과제 (?:제출|마감)|퀴즈|course reflection",
    re.I,
)
_CAT_EVENT = re.compile(
    r"세미나|특강|콜로[퀴키]움|워크[숍샵]|설명회|강연|심포지엄|포럼|학술\s*대회|박람회|마라톤|투어|"
    r"seminar|colloquium|symposium|lecture series|distinguished lecture|keynote|workshop|forum|webinar|"
    r"전문가와 함께하는",
    re.I,
)
_CAT_CAREER = re.compile(
    r"채용|인턴|취업|진로|커리어|모집\s*공고|창업|스타트업|공모전|경진\s*대회|해커톤|트랙|"
    r"career|internship|recruit|hackathon|startup",
    re.I,
)


def rule_based_category(mail: dict) -> str:
    subject = mail.get("subject", "")
    sender = f"{mail.get('fromName', '')} {mail.get('fromEmail', '')}"
    text = f"{subject} {sender}"
    if mail.get("isReply") or re.match(r"^\s*(re|답장|회신)\s*:", subject, re.IGNORECASE):
        return "답신"
    if _CAT_ACCOUNT.search(subject):
        return "계정·알림"
    if "blackboard" in sender.lower() or _CAT_COURSE.search(subject):
        return "수업·LMS"
    if "학생회" in text or "총학" in text:
        return "학생회"
    if "교수" in sender:
        return "교수님"
    if _CAT_EVENT.search(subject):
        return "세미나·행사"
    if _CAT_CAREER.search(subject):
        return "취업·진로"
    if re.search(r"학생팀|학사|행정|지원팀|총무|등록|장학", text):
        return "행정·학생팀"
    if re.search(r"동아리|공연|음악|밴드|오케스트라|축제", text):
        return "동아리·문화"
    return "기타"


def classify_with_gemini(emails: list[dict], interests: str) -> tuple[list[dict], dict]:
    """Gemini로 카테고리/관심도/핵심정보 일괄 추출. 실패 시 규칙 기반으로 대체."""
    for mail in emails:
        mail["category"] = rule_based_category(mail)
        mail["score"] = 0
        mail["summary"] = ""
        mail["info"] = {}

    empty_briefing = {"intro": "", "todo": []}
    if not GEMINI_API_KEY or not emails:
        return emails, empty_briefing

    try:
        from google import genai

        client = genai.Client(api_key=GEMINI_API_KEY)
        compact = [
            {
                "id": mail["id"],
                "from": f"{mail['fromName']} <{mail['fromEmail']}>",
                "subject": mail["subject"],
                "snippet": mail["snippet"][:400],
            }
            for mail in emails
        ]
        today = datetime.now().strftime("%Y-%m-%d")
        prompt = f"""당신은 DGIST 학부생을 위한 AI 뉴스 에디터입니다.
각 이메일을 뉴스 카드로 만들 수 있게 핵심만 추출하세요. 오늘 날짜: {today}

학생의 관심사: {interests}

JSON으로만 답하세요:
{{
  "briefing": {{
    "intro": "메일함을 딱 한 문장으로 요약 (40자 이내, 담백하게. 예: '세미나 5건과 학생회 공지가 새로 왔어요.')",
    "todo": ["마감·신청·참석 등 놓치면 안 되는 것 (예: '~6/12 장학 신청'). 없으면 빈 배열, 최대 3개"]
  }},
  "emails": [{{
    "id": <id>,
    "category": "<카테고리>",
    "score": <0-10 관심사 관련도>,
    "summary": "<제목이 이미 명확하면 빈 문자열. 아니면 핵심만 20자 이내 명사형>",
    "info": {{"일시": "...", "장소": "...", "마감": "..."}},
    "eventDate": "<행사/마감 일시 ISO (예: 2026-06-10T15:30). 있을 때만>"
  }}]
}}

규칙 (간결함이 최우선):
- intro: 딱 한 문장, 40자 이내. 미사여구·수식어 금지.
- todo: 정말 급한 것만. 없으면 [].
- summary: 제목만 봐도 알면 "". 필요할 때만 20자 이내로 아주 짧게. "~합니다/~관련 메일" 같은 군더더기 절대 금지.
- info: 일시·장소·마감만, 실제 있을 때만. 값은 아주 짧게.
- category는 반드시 다음 중 하나: {", ".join(CATEGORIES)}
  ("답신"=학생이 보낸 메일에 대한 답장, "교수님"=교수 개인 발신)
- score: 관심사 관련도. 시스템 자동발송(강의평가·Blackboard 알림)은 0-2점.

이메일 목록:
{json.dumps(compact, ensure_ascii=False)}"""

        response = None
        last_error = None
        for model in ("gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.0-flash"):
            try:
                response = client.models.generate_content(
                    model=model,
                    contents=prompt,
                    config={"response_mime_type": "application/json"},
                )
                break
            except Exception as model_error:  # 쿼터 소진/미지원 모델이면 다음 모델 시도
                last_error = model_error
        if response is None:
            raise last_error
        data = json.loads(response.text)
        by_id = {item.get("id"): item for item in data.get("emails", [])}
        for mail in emails:
            item = by_id.get(mail["id"])
            if not item:
                continue
            category = str(item.get("category", ""))
            if category in CATEGORIES:
                mail["category"] = category
            try:
                mail["score"] = max(0, min(10, int(item.get("score", 0))))
            except (TypeError, ValueError):
                mail["score"] = 0
            mail["summary"] = str(item.get("summary", ""))[:60]
            info = item.get("info")
            if isinstance(info, dict):
                mail["info"] = {
                    str(k)[:10]: str(v)[:40]
                    for k, v in info.items()
                    if str(v).strip() and str(v).strip().lower() not in ("null", "none", "-")
                }
            event_date = str(item.get("eventDate", "") or "").strip()
            if event_date and event_date.lower() not in ("null", "none"):
                mail["eventDate"] = event_date[:25]

        raw_briefing = data.get("briefing")
        if isinstance(raw_briefing, dict):
            briefing = {
                "intro": str(raw_briefing.get("intro", ""))[:120],
                "todo": [
                    str(t)[:60]
                    for t in raw_briefing.get("todo", [])
                    if str(t).strip()
                ][:3],
            }
        else:
            briefing = {"intro": str(raw_briefing or "")[:120], "todo": []}
        print("Gemini 분류 완료")
        return emails, briefing
    except Exception as e:
        print(f"Gemini 분류 실패 (규칙 기반으로 대체): {e}")
        return emails, empty_briefing


FOLDER_RAW_CACHE: dict[str, str] = {}


# ===== 메일 서버 연결 하나를 같이 쓰기 =====
# 예전에는 새로고침(5분마다)은 물론 메일을 열어 읽음 표시·별표·지우기·옮기기·그림 받기·보낸 편지함 사본까지
# 할 때마다 새로 로그인했다. 맥 2대 + Windows 1대가 같은 계정으로 돌자 학교 서버가 맞는 비밀번호를
# 'NO login failure: invalid auth or access denied' 로 거절하기 시작했다(2026-10-21: 이 PC 21:19 성공 →
# 21:28 거절, 같은 비밀번호. 9/27·10/12 에도 같은 일). 이제 한 프로세스는 연결 하나를 열어 두고 같이 쓴다.
#   - 한 번에 한 작업만 쓴다(_SESSION_LOCK). 새로고침이 1초 남짓이라 기다림은 짧다.
#   - 5초 넘게 쉬었으면 NOOP 으로 살아 있는지 보고, 끊겼으면 그때만 다시 로그인한다. 학교 서버는 쉬는 연결을
#     1분보다 짧게 끊는다(2026-10-22 실측: 14:26:23 그림 받기 → 1분 안의 .eml 받기가 4ms 만에 EOF, 14:27:12 다시
#     로그인 → 69초 쉰 14:28:21 새로고침도 다시 로그인). 예전 기준(60초)이면 30초~1분 사이의 첫 동작이 죽은 연결로
#     나가 한 번 실패했다 — 메일을 열면 본문 그림이 깨지고 읽음·별표가 '서버 연결이 끊겼습니다' 로 실패. NOOP 은 왕복 0.1초.
#   - 20분 넘게 쉬었으면 새로 연다 (서버 자동 로그아웃은 보통 30분).
#   - 계정·비밀번호가 바뀌면 새로 로그인한다. 로그인이 거절되면 연결을 남기지 않는다.
#   - 연결 오류가 나면 버린다. 명령을 저절로 다시 보내지는 않는다(복사·넣기는 두 번 하면 두 벌이 된다).
_SESSION: dict = {"client": None, "key": None, "used": 0.0}
_SESSION_LOCK = threading.RLock()
SESSION_CHECK_AFTER = 5
SESSION_MAX_IDLE = 20 * 60
_CONNECTION_ERRORS = (OSError, ConnectionError, ssl.SSLError, EOFError)


def close_session(logout: bool = True) -> None:
    """같이 쓰던 연결을 닫는다 (작업 프로세스가 끝날 때, 끊겼을 때)."""
    with _SESSION_LOCK:
        client, _SESSION["client"], _SESSION["key"] = _SESSION["client"], None, None
    if client is None:
        return
    if logout:
        client.logout()
    for step in (lambda: client.sock.shutdown(socket.SHUT_RDWR), client.sock.close):
        try:
            step()
        except OSError:
            pass


def _session_client(key: tuple) -> "MiniIMAP":
    """_SESSION_LOCK 을 잡은 채로 부른다. 쓸 수 있는 연결을 돌려준다(필요할 때만 로그인)."""
    client = _SESSION["client"]
    idle = time.monotonic() - _SESSION["used"]
    if client is not None and (_SESSION["key"] != key or idle > SESSION_MAX_IDLE):
        close_session(logout=True)
        client = None
    if client is not None and idle > SESSION_CHECK_AFTER:
        try:
            status, _ = client.cmd("NOOP")
            if status != "OK":
                raise ConnectionError("NOOP 실패")
        except Exception:
            close_session(logout=False)
            client = None
    if client is None:
        host, port, account, password = key
        client = MiniIMAP(host, port)
        try:
            client.login(account, password)
        except Exception:
            try:
                client.sock.close()
            except OSError:
                pass
            raise
        _SESSION["client"], _SESSION["key"] = client, key
        print("메일 서버에 로그인했습니다 (이 연결을 계속 씁니다)")
    return client


@contextmanager
def imap_session(account: str | None = None, password: str | None = None,
                 host: str | None = None, port: int | None = None):
    """같이 쓰는 메일 서버 연결. `with imap_session() as client:` 안에서만 쓴다 (LOGOUT 하지 않는다)."""
    account = account or SCHOOL_EMAIL
    password = password or SCHOOL_EMAIL_PASSWORD
    if not account or not password:
        raise RuntimeError(_missing_account_message(account, password))
    key = (host or SCHOOL_IMAP_HOST, int(port or SCHOOL_IMAP_PORT), account, password)
    with _SESSION_LOCK:
        client = _session_client(key)
        try:
            yield client
        except _CONNECTION_ERRORS:
            close_session(logout=False)
            raise
        finally:
            _SESSION["used"] = time.monotonic()


def session_login_count() -> int:
    """점검용: 이 프로세스가 메일 서버에 로그인한 횟수."""
    return MiniIMAP.logins


def recent_logins(seconds: float = 3600) -> int:
    """점검용: 이 프로세스가 지난 seconds 초 동안 메일 서버에 로그인한 횟수."""
    since = time.time() - seconds
    return sum(1 for at in list(MiniIMAP.login_times) if at >= since)


def _folder_raw(client: "MiniIMAP", folder_key: str) -> str | None:
    """앱 폴더키를 서버 raw 폴더명으로."""
    if folder_key == "inbox":
        return "INBOX"
    keyword = {
        "sent": "보낸", "promo": "광고", "spam": "스팸",
        "draft": "임시", "trash": "지운",
    }.get(folder_key)
    if not keyword:
        return "INBOX"
    return client.find_folder(keyword)


def mark_read(uid: int, folder_key: str = "inbox", seen: bool = True) -> dict:
    """메일 읽음/안읽음 표시."""
    with imap_session() as client:
        raw = _folder_raw(client, folder_key) or "INBOX"
        client.select_folder(raw)
        ok = client.store_flag(int(uid), "\\Seen", add=seen)
    return {"ok": ok, "uid": uid, "seen": seen}


def mark_all_read(folder_key: str = "inbox") -> dict:
    """폴더의 안읽은 메일 전부 읽음 처리."""
    with imap_session() as client:
        raw = _folder_raw(client, folder_key) or "INBOX"
        client.select_folder(raw)
        uids = client.search_unseen()
        for uid in uids:
            client.store_flag(uid, "\\Seen", add=True)
    return {"ok": True, "count": len(uids)}


def pending_replies(emails: list[dict], days: int = 3) -> list[dict]:
    """내가 보냈는데 아직 답이 없는 메일.

    교수님께 수강 요청 같은 걸 보내 놓고 잊어버리는 일이 많다.
    보낸 메일 하나하나에 대해 '그 뒤로 그 사람에게서 온 메일이 있는지' 를 본다.
    받은 사람이 여럿이면 아무한테서나 답이 오면 답장이 온 것으로 친다.

    days: 보낸 지 이만큼 지난 것만 챙긴다 (어제 보낸 걸 재촉하면 실례다)
    """
    sent = [m for m in emails if m.get("folder") == "sent"]
    if not sent:
        return []

    # 받은 메일을 보낸사람별로 모아 둔다
    incoming: dict[str, list[str]] = {}
    for mail in emails:
        if mail.get("folder") in ("sent", "draft"):
            continue
        addr = (mail.get("fromEmail") or "").strip().lower()
        if addr:
            incoming.setdefault(addr, []).append(mail.get("date") or "")

    now = datetime.now()
    waiting = []
    for mail in sent:
        sent_at = mail.get("date") or ""
        try:
            when = datetime.fromisoformat(sent_at)
        except ValueError:
            continue
        if when.tzinfo is not None:
            when = when.replace(tzinfo=None)
        age = (now - when).days
        if age < days:
            continue

        targets = [addr.strip().lower() for _name, addr in mail_people(mail)]
        # 받는 사람에 나도 넣었으면 나는 뺀다(내가 나에게 보낸 메일이 답으로 세진다)
        mine = str(mail.get("fromEmail") or "").strip().lower()
        targets = [addr for addr in targets if addr != mine] or targets
        if not targets:
            continue

        replied = False
        for addr in targets:
            for got_at in incoming.get(addr, []):
                try:
                    got = datetime.fromisoformat(got_at)
                except ValueError:
                    continue
                if got.tzinfo is not None:
                    got = got.replace(tzinfo=None)
                if got > when:
                    replied = True
                    break
            if replied:
                break

        if not replied:
            waiting.append(
                {
                    "id": mail.get("id"),
                    "subject": mail.get("subject", ""),
                    "toName": mail.get("toName", ""),
                    "toEmail": mail.get("toEmail", ""),
                    "date": sent_at,
                    "days": age,
                    "messageId": mail.get("messageId", ""),
                }
            )

    waiting.sort(key=lambda x: x["days"], reverse=True)
    return waiting


# ===== 답장할 메일 (2026-11-10) =====
# 사용자: '회신해야 하는 메일을 회신 안 했으면 대시보드나 메일 창에서 알려 줬으면'. pending_replies 의 거울이다.
# - 서버의 \Answered 표시는 못 쓴다: 받은 편지함 275통 중 0통에 붙어 있었다(웹메일·이 앱 모두 안 붙임, 2026-11-10 실측).
#   그래서 '받은 뒤에 그 사람에게 보낸 메일이 보낸 편지함에 있는가' 로 답했는지 본다.
# - 학교 단체 메일도 받는 사람이 나 하나로 찍혀 온다(받은 편지함 60통 모두). 받는 사람 칸으로는 단체 메일을 못 가르므로
#   '사람이 나에게 쓴 메일'(내 메일에 온 답장·교수님 개인 메일·전에 내가 메일을 보낸 사람)만 본다.
# - 그 메일에서 새로 쓴 부분(인용 앞)에 묻는 말·회신 요청이 있을 때만 고른다. 인용까지 보면 내가 쓴 '알려 주시면…' 에 걸렸고,
#   'If you have any questions, please let me know' 같은 끝인사에도 걸렸다(실측: 답신 5통 중 진짜 회신 요청은 1통).
# - AI 는 자동으로 부르지 않는다(메일 AI 방침).
_QUOTE_HEAD = re.compile(
    r"^\s*(?:"
    r"-{2,}\s*\*?\s*(?:원본\s*(?:메일|메시지)|original\s+message|org\.?|forwarded\s+message|전달된\s*메시지|전달\s*메일)\s*\*?\s*-{2,}"
    r"|_{5,}\s*$"
    r"|on\s.{4,160}\bwrote:\s*$"
    r"|\d{4}\s*[년./-].{0,160}작성\s*:\s*$"
    r"|(?:from|sent|sender|보낸\s*사람)\s*:\s*\S"
    r")",
    re.I,
)
# 회신을 바라는 말. '회신 주셔서 감사합니다'·'알려 주셔서' 처럼 고마움을 적은 말에는 걸리지 않게 끝을 '주시기·주세요…' 로 묶는다
_REPLY_ASK = re.compile(
    r"(?:회신|답장|답변|연락)\s*(?:을|를)?\s*(?:부탁|주시기|주세요|주십|주시면|줘(?!서)|바랍|요청|해\s*주)"
    r"|(?:알려|말씀해|확인해|보내|제출해|작성해|정해|골라|선택해|답해)\s*"
    r"(?:주시기|주세요|주시면|주십시오|주실\s*수|줄\s*수|줘(?!서)|주겠|주길|주시겠)"
    r"|확인\s*(?:을\s*)?부탁"
    r"|(?:가능하신|가능한|괜찮으신|괜찮은|되시는|편하신)\s*(?:지|가요)"
    r"|어떠(?:세요|신가요|실까요|십니까|신지)"
    r"|여쭤|여쭙"
    r"|(?:할|될|있을|갈|올|볼|드릴|하실|되실|있으실)\s*까요"
    r"|(?:되|있|하|보|오)나요"
    r"|please\s+(?:reply|respond|confirm|let\s+(?:me|us)\s+know|write\s+back|get\s+back|advise|answer)"
    r"|let\s+(?:me|us)\s+know|write\s+back|get\s+back\s+to\s+(?:me|us)"
    r"|(?:could|would|can|will)\s+you|kindly|\brsvp\b"
    r"|[?？]",
    re.I,
)
# 묻는 꼴이어도 회신을 바라는 게 아닌 끝인사
_REPLY_ASK_SKIP = re.compile(
    r"(?:문의|궁금|질문|어려운|불편|필요한)[^.?!\n]{0,12}?(?:있|생기)[^.?!\n]{0,6}?(?:면|다면|을\s*경우|실\s*경우)"
    r"|if\s+you\s+have\s+(?:any\s+)?(?:further\s+|other\s+|more\s+)?(?:questions?|concerns?|problems?|issues?|trouble)"
    r"|(?:feel\s+free|do\s+not\s+hesitate|don'?t\s+hesitate)\s+to",
    re.I,
)
_AUTO_SENDER = re.compile(
    r"^(?:no-?reply|do-?not-?reply|donotreply|mailer-daemon|postmaster|notifications?|alerts?|newsletter|webmaster|bounce)"
    r"|noreply",
    re.I,
)
# 사람이 보내도 여럿에게 돌리는 분류 — 전에 메일을 보낸 사람이어도 이 분류면 답장할 메일로 치지 않는다
_MASS_CATEGORIES = {"수업·LMS", "학생회", "세미나·행사", "취업·진로", "동아리·문화", "계정·알림"}
_ADDR = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# 여럿에게 쓴 말투. 전에 문의한 부서가 보낸 '[기업탐방] 참가자 모집' 이 '?' 로 걸렸다(2026-11-10) — 말머리 붙은 새 메일도 단체 안내로 본다
_MASS_TEXT = re.compile(r"여러분|구성원|재학생|dear\s+(?:all|students|colleagues|members)|수신\s*거부|unsubscribe", re.I)


def mail_new_part(body: str) -> str:
    """답장·전달 메일에서 새로 쓴 부분(인용·원본 앞)만."""
    out = []
    for line in str(body or "").splitlines():
        if line.lstrip().startswith(">") or _QUOTE_HEAD.match(line):
            break
        out.append(line)
    return "\n".join(out).strip()


def reply_ask_sentence(body: str) -> str:
    """새로 쓴 부분에서 회신을 바라는 첫 문장(없으면 '')."""
    text = re.sub(r"https?://\S+|www\.\S+", " ", mail_new_part(body))
    # 영어 메일은 70자 남짓에서 줄을 꺾어 보낸다('…about it, please' / 'let me know.') — 그러면 끝인사 거르기가 앞 줄만 본다.
    # 길고 문장부호 없이 끝난 줄만 다음 줄과 잇는다. 한국어 메일은 한 줄이 한 문장인 일이 많아 짧은 줄은 그대로 끊는다.
    lines: list[str] = []
    for line in text.splitlines():
        line = " ".join(line.split())
        if lines and len(lines[-1]) >= 55 and lines[-1][-1] not in ".!?。？！" and line:
            lines[-1] += " " + line
        else:
            lines.append(line)
    for sentence in (s for line in lines for s in re.split(r"(?<=[.!?。？！])\s+", line)):
        if len(sentence) < 4 or _REPLY_ASK_SKIP.search(sentence):
            continue
        if _REPLY_ASK.search(sentence):
            return sentence if len(sentence) <= 90 else sentence[:88].rstrip() + "…"
    return ""


# ===== 인증번호 찾기 (2026-11-17) =====
# 생활관·포털·바깥 서비스가 '인증코드는 003490 입니다' 같은 메일을 보낸다. 메일을 열어 숫자를 골라 복사하는 대신
# 목록에서 바로 복사하고, 막 온 것은 저절로 복사되게(app.check_auth_code_alerts) 여기서 숫자를 찾아 둔다.
# 저절로 복사는 클립보드를 덮어쓰므로 '드레스 코드는 크리스마스'(실제 행사 메일) 같은 말에 걸리지 않게
# 낱말은 '인증·확인·보안 + 번호·코드', 'verification code' 처럼 짝으로만 본다.
# 실제 생활관 메일에는 같은 본문에 전화번호(053-720-7882~3)가 함께 있었다 — 이어진 숫자 묶음의 한 토막은 고르지 않는다.
_AUTH_KEY = re.compile(
    r"인증\s*(?:번호|코드)|확인\s*(?:번호|코드)|보안\s*(?:번호|코드)|승인\s*번호|일회용\s*(?:비밀\s*번호|번호|코드)|로그인\s*코드|"
    r"\b(?:verification|authentication|security|confirmation|login|log-?in|sign-?in|sign-?up|one-?time|access|temporary|"
    r"2fa|otp|mfa|auth)\s+(?:pass)?code\b|\bpasscode\b|\bone-?time\s+password\b|\bOTP\b",
    re.I,
)
# 123 456 · 123-456 · ABC-123 · 003490 · A1B2C3 (대문자만 — 낱말을 코드로 잘못 고르지 않게)
_AUTH_TOKEN = re.compile(r"(?<![0-9A-Za-z])(\d{3}[ -]\d{3}|[A-Z0-9]{2,5}-[A-Z0-9]{2,5}|[A-Z0-9]{4,8})")
_AUTH_UNIT_AFTER = re.compile(r"\s*(?:원|년|월|일|시|분|초|개|명|건|회|학|%|달러|won\b|krw\b|usd\b|years?\b|min|sec|hours?\b|days?\b)", re.I)
_AUTH_DATE_AFTER = re.compile(r"\s*[.년/-]\s*\d{1,2}\s*[.월/-]")


def _auth_token_ok(text: str, match: re.Match) -> bool:
    token = match.group(1)
    compact = token.replace(" ", "").replace("-", "")
    if not any(ch.isdigit() for ch in compact):
        return False
    if any(ch.isalpha() for ch in compact) and not 6 <= len(compact) <= 8:
        return False
    start, end = match.start(1), match.end(1)
    nxt = text[end:end + 2]
    if nxt[:1].isascii() and nxt[:1].isalnum():
        return False  # 더 긴 숫자·낱말의 앞 토막 (9자리 학번 등)
    if nxt[:1] in "-./:," and nxt[1:2].isdigit():
        return False  # 날짜·시각·금액·전화번호의 앞 토막
    prev = text[max(0, start - 2):start]
    if prev[-1:] in "-./:," and prev[:1].isdigit():
        return False  # 전화번호·날짜의 뒤 토막 (053-720-7882)
    if prev[-1:] in "#$₩€£":
        return False  # 주문 번호·금액
    if len(compact) == 4 and compact.isdigit() and 1990 <= int(compact) <= 2099:
        return False  # '[2026 DGIST] 확인 코드 안내' 의 연도
    after = text[end:end + 12]
    if _AUTH_UNIT_AFTER.match(after) or _AUTH_DATE_AFTER.match(after):
        return False
    # 주소·메일·링크 안의 숫자 (…/verify?code=123456, 학번@dgist.ac.kr) 는 고르지 않는다
    head = re.search(r"\S*$", text[max(0, start - 80):start]).group(0)
    tail = re.match(r"\S*", text[end:end + 80]).group(0)
    return not re.search(r"@|://|=|www\.|\.(?:com|kr|net|org)\b", head + token + tail, re.I)


def _auth_compact(token: str) -> str:
    # 숫자만 나뉜 것(123 456·123-456)은 붙여서 — 입력 칸 대부분이 숫자만 받는다. ABC-123 은 그대로
    return re.sub(r"[ -]", "", token) if re.fullmatch(r"\d{3}[ -]\d{3}", token) else token


def find_auth_code(subject: str, body: str) -> str:
    """메일 제목·본문에서 인증번호 하나를 고른다. 없으면 빈 문자열.

    '인증번호'·'verification code' 같은 말 바로 뒤(160자 안)에 처음 나오는 코드를 고르고,
    뒤에 없으면 앞 60자 안('123456 is your code')에서 가장 가까운 것을 고른다. 여러 번 나오면 말과 가장 가까운 것.
    """
    text = f"{subject or ''}\n{(body or '')[:6000]}"
    if not _AUTH_KEY.search(text):
        return ""
    best: tuple[int, str] | None = None
    for key in _AUTH_KEY.finditer(text):
        found: tuple[int, str] | None = None
        for match in _AUTH_TOKEN.finditer(text, key.end(), min(len(text), key.end() + 160)):
            if _auth_token_ok(text, match):
                found = (match.start(1) - key.end(), _auth_compact(match.group(1)))
                break
        if found is None:
            for match in reversed(list(_AUTH_TOKEN.finditer(text, max(0, key.start() - 60), key.start()))):
                if _auth_token_ok(text, match):
                    found = (key.start() - match.end(1) + 40, _auth_compact(match.group(1)))
                    break
        if found and (best is None or found[0] < best[0]):
            best = found
        if best and best[0] <= 2:
            break
    return best[1] if best else ""


def _naive_time(value: Any) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(value or ""))
    except ValueError:
        return None
    return when.astimezone().replace(tzinfo=None) if when.tzinfo else when


def replies_needed(emails: list[dict], me: str = "", skip: Any = (), days: int = 14,
                   now: datetime | None = None) -> dict[str, dict]:
    """답장할 메일 {메일 id: {ask, days}}. 받은 지 days 일이 넘은 것과 skip(답장 안 해도 된다고 한 것·이 앱으로 답한 것)은 뺀다."""
    me = str(me or "").strip().lower()
    skip = set(skip or ())
    now = now or datetime.now()
    contacted: set[str] = set()
    sent_to: dict[str, list[datetime]] = {}
    for mail in emails:
        if not isinstance(mail, dict) or mail.get("folder") != "sent":
            continue
        when = _naive_time(mail.get("date"))
        for addr in (a.strip().lower() for _name, a in mail_people(mail)):
            contacted.add(addr)
            if when:
                sent_to.setdefault(addr, []).append(when)
    out: dict[str, dict] = {}
    for mail in emails:
        if not isinstance(mail, dict) or mail.get("folder") != "inbox":
            continue
        mail_id = str(mail.get("id") or "")
        sender = str(mail.get("fromEmail") or "").strip().lower()
        if not mail_id or mail_id in skip or "@" not in sender or sender == me:
            continue
        if _AUTO_SENDER.search(sender.split("@", 1)[0]):
            continue
        when = _naive_time(mail.get("date"))
        if not when or (now - when).days > days:
            continue
        body = str(mail.get("body") or mail.get("snippet") or "")
        category = mail.get("category") or "기타"
        # 내 메일에 온 답장: 보낸 적 있는 사람이거나, 인용된 원문에 내 주소가 있다
        to_my_mail = (bool(mail.get("isReply")) or category == "답신") and (
            sender in contacted or (bool(me) and me in body.lower())
        )
        subject = str(mail.get("subject") or "").strip()
        personal = to_my_mail or category == "교수님" or (
            sender in contacted and category not in _MASS_CATEGORIES and not subject.startswith(("[", "<", "【"))
        )
        if not personal or (not to_my_mail and _MASS_TEXT.search(mail_new_part(body)[:800])):
            continue
        # 숨은 참조로 여럿에게 보낸 메일(받는 사람에 내가 없음)이나 열 명 넘게 받은 메일은 답장하라는 메일이 아니다
        people = {a.strip().lower() for _name, a in mail_people(mail)}
        if not to_my_mail and ((me and me not in people) or len(people) > 10):
            continue
        if any(t > when for t in sent_to.get(sender, [])):
            continue  # 받은 뒤에 그 사람에게 메일을 보냈다 = 답했다
        ask = reply_ask_sentence(body)
        if ask:
            out[mail_id] = {"ask": ask, "days": max(0, (now - when).days)}
    return out


def _chip(name: str, addr: str) -> str:
    """받는 사람 칸에 넣는 '"이름" <주소>' (app.js formatRecipient 와 같은 모양)"""
    name = re.sub(r"[<>\\]", "", _one_line(name).replace('"', "'")).strip()
    return f'"{name}" <{addr}>' if name else addr


def build_reminder(mail: dict) -> dict:
    """리마인드(재확인) 메일 초안.

    원문을 인용해 붙이고 제목에 [Reminder] 를 단다.
    In-Reply-To 를 넣어 받는 쪽 메일함에서 같은 대화로 묶이게 한다.
    """
    subject = str(mail.get("subject", "")).strip()
    if not re.match(r"^\s*\[?reminder\]?", subject, re.IGNORECASE):
        subject = f"[Reminder] {subject}"

    when = str(mail.get("date", ""))[:10]
    quoted = "\n".join(f"> {line}" for line in str(mail.get("body", "")).splitlines()[:40])
    body = (
        f"안녕하세요,\n\n"
        f"{when}에 보내 드린 아래 메일 관련하여 확인 부탁드리고자 다시 연락드립니다.\n"
        f"바쁘신 중에 번거롭게 해 드려 죄송합니다.\n\n"
        f"감사합니다.\n\n"
        f"--- 이전에 보낸 메일 ---\n{quoted}\n"
    )
    return {
        "to": ", ".join(_chip(name, addr) for name, addr in mail_people(mail)),
        "subject": subject,
        "body": body,
        "inReplyTo": mail.get("messageId", ""),
    }


def star_message(uid: int, folder_key: str = "inbox", starred: bool = True) -> dict:
    """별표(\\Flagged). 예전에는 이 앱 안에만 기억해서 폰이나 웹메일에서는 안 보였다.
    서버 플래그로 붙이면 다른 기기에서도 똑같이 보인다. (서버 지원 확인함)"""
    with imap_session() as client:
        raw = _folder_raw(client, folder_key) or "INBOX"
        client.select_folder(raw)
        ok = client.store_flag(int(uid), r"\Flagged", add=starred)
    return {"ok": ok, "uid": uid, "starred": starred}


def move_message(uid: int, folder_key: str, target_folder: str) -> dict:
    """메일을 다른 폴더로 옮긴다.

    이 서버는 MOVE 명령이 없어서 '복사한 뒤 원본에 지운 표시'로 흉내낸다.
    UIDPLUS 도 없어 원본을 실제로 지우지는 못한다(지우면 그 폴더의 지운 표시가
    붙은 메일이 전부 날아간다). 목록에서는 빠지고 서버에는 남는다.
    """
    with imap_session() as client:
        raw = _folder_raw(client, folder_key) or "INBOX"
        if not client.select_folder(raw):
            raise RuntimeError("원래 폴더를 열지 못했습니다.")
        # target_folder 는 화면에서 고른 '실제 폴더 이름(raw)'
        if not client.copy_to(int(uid), target_folder):
            raise RuntimeError("옮길 폴더에 복사하지 못했습니다.")
        client.store_flag(int(uid), r"\Deleted", add=True)
        client.expunge_uid(int(uid))
    return {"ok": True, "uid": uid, "movedTo": target_folder}


def list_mail_folders() -> dict:
    """화면에서 고를 수 있는 폴더 목록."""
    with imap_session() as client:
        folders = [
            {"raw": raw, "name": decoded, "key": classify_folder(decoded) or ""}
            for raw, decoded in client.list_folders()
        ]
    return {"ok": True, "folders": folders}


def create_mail_folder(name: str) -> dict:
    """새 폴더 만들기. (서버 지원 확인함)"""
    clean = str(name or "").strip()
    if not clean or any(ch in clean for ch in '"\\/'):
        raise ValueError("폴더 이름에 쓸 수 없는 글자가 있습니다.")
    with imap_session() as client:
        status, _ = client.cmd(f'CREATE "{clean}"')
    if status != "OK":
        raise RuntimeError("폴더를 만들지 못했습니다. 같은 이름이 이미 있을 수 있습니다.")
    return {"ok": True, "name": clean}


def fetch_raw_message(uid: int, folder_key: str = "inbox") -> bytes:
    """메일 원본(.eml). '이메일을 파일로 저장' 에 쓴다."""
    with imap_session() as client:
        raw = _folder_raw(client, folder_key) or "INBOX"
        client.select_folder(raw)
        status, lines = client.cmd(f"UID FETCH {int(uid)} (BODY.PEEK[])")
        if status != "OK":
            raise RuntimeError("메일 원본을 받지 못했습니다.")
        chunks = [literal for _line, literal in lines if literal]
    if not chunks:
        raise RuntimeError("메일 원본이 비어 있습니다.")
    return max(chunks, key=len)


ATTACH_DOWNLOAD_MAX = 40 * 1024 * 1024
# 보내는 메일 첨부 합계 상한. 학교 SMTP 가 EHLO 에서 SIZE 36700160(35MB, 메일 한 통 전체)을 알린다(2026-10-27 실측).
# 첨부는 base64 로 4/3 배 + 76자마다 줄바꿈이라 약 1.37배 → 원본 25MB 가 약 34.3MB. 그보다 큰 파일은 화면이
# Google Drive 에 올려 링크로 보낸다(web_ui.start_big_upload). 예전엔 화면 10MB · 서버 20MB 로 따로 놀았다.
SEND_ATTACH_MAX = 25 * 1024 * 1024


def fetch_attachment(uid: int, folder_key: str, part: str) -> tuple[str, str, bytes]:
    """첨부 한 개를 (이름, 형식, 내용) 으로. 읽기만(BODY.PEEK).

    예전엔 읽기 화면에 첨부 칸이 없어 받은·보낸 메일의 첨부를 앱에서 볼 수도 받을 수도 없었다(2026-10-25 사용자).
    """
    if not re.fullmatch(r"\d+(?:\.\d+)*", str(part or "")):
        raise ValueError("첨부 번호가 올바르지 않습니다.")
    with imap_session() as client:
        raw = _folder_raw(client, folder_key) or "INBOX"
        if not client.select_folder(raw):
            raise RuntimeError("메일함을 열지 못했습니다.")
        _headers, _seen, parts = client.fetch_structure(int(uid))
        info = next((p for p in parts if p["part"] == part), None)
        if not info:
            raise RuntimeError("첨부를 찾지 못했습니다. 메일을 다시 받은 뒤 해 주세요.")
        if info["size"] > ATTACH_DOWNLOAD_MAX:
            raise RuntimeError("첨부가 너무 커서 앱에서 받을 수 없어요. 학교 웹메일에서 받아 주세요.")
        client._fill_nameless(int(uid), parts)
        data = client.fetch_parts(int(uid), [(part, info["size"] + 4096)]).get(part, b"")
    if not data and info["size"]:
        raise RuntimeError("첨부를 받지 못했습니다.")
    return info["filename"] or "첨부파일", info["type"], decode_part_bytes(data, info["encoding"])


def load_draft(uid: int, folder_key: str = "draft", max_attach: int = 0) -> dict:
    """임시 보관함의 메일을 '메일 쓰기' 에 다시 채울 모양으로 (받는 사람·참조·숨은참조·제목·본문·첨부·번호).

    예전엔 임시 보관함의 메일을 받은 메일처럼 읽기 화면에 띄워 이어 쓸 수 없었다(2026-10-22 사용자).
    목록에 저장한 본문만으로는 숨은참조·첨부 내용·우리 번호 머리말이 없어 서버 원본을 읽는다(BODY.PEEK, 읽기만).
    """
    import email as email_lib
    import html as html_lib
    from email import policy

    msg = email_lib.message_from_bytes(fetch_raw_message(uid, folder_key), policy=policy.default)
    draft_id = str(msg.get(DRAFT_HEADER, "") or msg.get(LEGACY_DRAFT_HEADER, "") or "").strip()
    subject = str(msg.get("Subject", "") or "")
    if draft_id and subject == "(제목 없음)":
        subject = ""  # 우리 앱이 빈 제목 대신 넣은 글자 (build_message)
    html_body, text_body = "", ""
    attachments, inline = [], {}
    total = 0
    for part in msg.walk():
        if part.is_multipart():
            continue
        ctype = part.get_content_type()
        filename = part.get_filename()
        disposition = (part.get_content_disposition() or "").lower()
        if not filename and disposition != "attachment" and ctype in ("text/html", "text/plain"):
            try:
                content = part.get_content()
            except Exception:
                content = (part.get_payload(decode=True) or b"").decode("utf-8", "replace")
            if ctype == "text/html" and not html_body:
                html_body = content
            elif ctype == "text/plain" and not text_body:
                text_body = content
            continue
        data = part.get_payload(decode=True) or b""
        cid = str(part.get("Content-ID", "") or "").strip("<> ")
        if cid and ctype.startswith("image/") and disposition != "attachment":
            inline[cid] = (ctype, data)  # 본문 그림은 편집기에서 보이게 data: 로 넣는다
            continue
        total += len(data)
        if total > (max_attach or SEND_ATTACH_MAX):
            raise ValueError("첨부파일이 25MB 를 넘어 이어 쓸 수 없어요. 웹메일에서 열어 주세요.")
        attachments.append({
            "filename": unicodedata.normalize("NFC", str(filename or "첨부파일")),
            "size": len(data),
            "content": base64.b64encode(data).decode("ascii"),
        })
    if html_body:
        match = re.search(r"<body[^>]*>(.*)</body>", html_body, flags=re.I | re.S)
        body = match.group(1) if match else html_body
        for cid, (ctype, data) in inline.items():
            body = body.replace(f"cid:{cid}", f"data:{ctype};base64,{base64.b64encode(data).decode('ascii')}")
    else:
        body = html_lib.escape(text_body).replace("\r\n", "\n").replace("\n", "<br>")
    return {
        "ok": True,
        "uid": int(uid),
        "draftId": draft_id,
        "to": str(msg.get("To", "") or ""),
        "cc": str(msg.get("Cc", "") or ""),
        "bcc": str(msg.get("Bcc", "") or ""),
        "subject": subject,
        "body": body.strip(),
        "attachments": attachments,
    }


def delete_message(uid: int | list, folder_key: str = "inbox", permanent: bool = False) -> dict:
    """메일(한 통 또는 여러 통)을 휴지통으로 옮긴다.

    이미 휴지통에 있는 메일은 옮길 곳이 없다. 그대로 지우면 영영 사라지므로
    permanent=True 로 분명히 말했을 때만 지운다.

    여러 통은 한 번에: 폴더 목록 1번, SELECT 1번, 'UID COPY 1,2,3' 1번, 'UID STORE' 1번.
    예전에는 한 통마다 요청·폴더 목록 3번·복사·표시를 따로 했고, 지울 때마다 띄운 메일 가져오기가
    연결 잠금을 1.3~1.9초 쥐어(2026-12-05 실측, 718통) 다음 통이 그만큼 기다렸다 — 10통에 20초쯤.
    """
    uids = sorted({int(u) for u in (uid if isinstance(uid, (list, tuple, set)) else [uid])})
    if not uids:
        return {"ok": True, "uids": [], "permanent": bool(permanent)}
    uid_set = ",".join(str(u) for u in uids)
    with imap_session() as client:
        folders = client.list_folders()

        def find(keyword: str) -> str | None:
            return next((raw for raw, decoded in folders if keyword in decoded), None)

        keyword = {"sent": "보낸", "promo": "광고", "spam": "스팸", "draft": "임시", "trash": "지운"}.get(folder_key)
        raw = "INBOX" if folder_key == "inbox" or not keyword else (find(keyword) or "INBOX")
        client.select_folder(raw)
        trash = find("지운") or find("Trash")
        in_trash = bool(trash) and trash == raw

        if in_trash and not permanent:
            return {
                "ok": False,
                "uid": uid,
                "needsConfirm": True,
                "message": "휴지통에서 지우면 되살릴 수 없습니다.",
            }

        if not in_trash and not permanent:
            # 휴지통으로 복사가 된 것을 확인한 뒤에만 원본에 지운 표시를 한다.
            # 예전에는 복사 결과를 보지 않아, 복사가 실패해도 메일이 목록에서 그냥 사라졌다.
            if not trash:
                raise RuntimeError("메일 서버에서 휴지통(지운편지함)을 찾지 못해 지우지 않았습니다.")
            if not client.copy_to(uid_set, trash):
                raise RuntimeError("휴지통으로 옮기지 못해 지우지 않았습니다.")
        client.store_flag(uid_set, r"\Deleted", add=True)
        for one in uids:
            client.expunge_uid(one)
    return {"ok": True, "uid": uids[0], "uids": uids, "permanent": bool(permanent)}


def restore_message(uid: int, folder_key: str = "trash") -> dict:
    """휴지통에 있는 메일을 받은 편지함으로 되돌린다."""
    with imap_session() as client:
        raw = _folder_raw(client, folder_key) or "INBOX"
        if not client.select_folder(raw):
            raise RuntimeError("휴지통을 찾지 못했습니다.")
        client.copy_to(int(uid), "INBOX")
        client.store_flag(int(uid), r"\Deleted", add=True)
        client.expunge_uid(int(uid))
    return {"ok": True, "uid": uid}


def _split_addrs(value: str) -> list[str]:
    """'"이름" <주소>, 주소2; …' → ['이름 <주소>', '주소2'] (헤더에 쓸 모양).

    받는 사람 칸은 칩으로 '"최미연/화학물리학과(학생)" <ckjzzz@dgist.ac.kr>' 처럼 이름을 붙여 넣는다.
    쉼표로만 자르면 이름 속 쉼표에서 깨지므로 email.utils 로 읽는다.
    """
    if not value:
        return []
    out = []
    for name, addr in getaddresses([_one_line(str(value)).replace(";", ",")]):
        addr = addr.strip()
        if "@" not in addr:
            continue
        out.append(formataddr((name.strip(), addr)) if name.strip() else addr)
    return out


def _bare(addrs: list[str]) -> list[str]:
    return [parseaddr(a)[1] for a in addrs if parseaddr(a)[1]]


def build_message(account: str, to_list: list[str], subject: str, body: str,
                  cc_list: list[str] | None = None, html: bool = False,
                  in_reply_to: str = "", references: str = "",
                  attachments: list | None = None, extra_headers: dict | None = None):
    """보내기·임시저장이 함께 쓰는 메일 한 통."""
    import mimetypes
    from email.mime.text import MIMEText
    from email.mime.multipart import MIMEMultipart
    from email.mime.base import MIMEBase
    from email import encoders
    from email.utils import formatdate, make_msgid

    subtype = "html" if html else "plain"
    attachments = attachments or []
    if attachments:
        msg = MIMEMultipart()
        msg.attach(MIMEText(body or "", subtype, "utf-8"))
        total = 0
        for att in attachments:
            # 맥에서 고른 파일은 한글 이름이 풀어 쓴 자모(NFD)로 올 수 있다 — 받는 쪽에서 글자가 갈라지지 않게 모은다
            filename = unicodedata.normalize("NFC", str(att.get("filename", "attachment")))
            try:
                raw = base64.b64decode(att.get("content", ""))
            except Exception:
                continue
            total += len(raw)
            if total > SEND_ATTACH_MAX:
                raise ValueError("첨부파일 총 용량은 25MB를 넘을 수 없어요. 큰 파일은 Drive 링크로 보내 주세요.")
            guessed, _ = mimetypes.guess_type(filename)
            maintype, subtype2 = (guessed.split("/", 1) if guessed else ("application", "octet-stream"))
            encoded = _encoded_filename(filename)
            part = MIMEBase(maintype, subtype2, name=encoded)
            part.set_payload(raw)
            encoders.encode_base64(part)
            part.add_header("Content-Disposition", "attachment", filename=encoded)
            msg.attach(part)
    else:
        msg = MIMEText(body or "", subtype, "utf-8")

    msg["From"] = account
    if to_list:
        msg["To"] = ", ".join(to_list)
    if cc_list:
        msg["Cc"] = ", ".join(cc_list)
    msg["Subject"] = subject or "(제목 없음)"
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=account.split("@")[-1] or "dgist.ac.kr")
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = (references + " " + in_reply_to).strip()
    for key, value in (extra_headers or {}).items():
        msg[key] = value
    return msg


def _message_bytes(msg) -> bytes:
    """IMAP 에 넣을 모양 (줄끝 CRLF).

    받는 사람에게 간 것(msg.as_string, compat32)과 같은 글자로 넣는다. policy.SMTP 는 긴 머리말을 다시 접으며
    첨부 이름을 RFC 2231 꼴로 바꿔 놓아 서버가 이름을 버렸다.
    """
    from email import policy

    return msg.as_bytes(policy=policy.compat32.clone(linesep="\r\n"))


# 1.12.52 까지는 X-Bungeoppang-Draft 로 적었다. 그때 저장한 임시 메일도 이어 쓰고 지울 수 있게 둘 다 읽는다
DRAFT_HEADER = "X-Daling-Draft"
LEGACY_DRAFT_HEADER = "X-Bungeoppang-Draft"


def _drop_old_drafts(client, draft_id: str, replace_uid: int = 0) -> int:
    """우리가 넣었던 같은 임시저장본에 지운 표시만 한다.

    EXPUNGE 는 절대 보내지 않는다(임시 보관함의 지운 표시 전부가 영구 삭제된다).
    앱은 NOT DELETED 로 찾으니 지운 표시만으로 안 보인다.
    replace_uid: 임시 보관함에서 열어 이어 쓰던 메일(웹메일에서 만든 것은 우리 번호 머리말이 없다).
    임시 보관함 안의 번호만 본다(다른 폴더의 같은 번호를 건드리지 않게 이 폴더를 고른 뒤에 표시한다).
    """
    raw = client.find_folder("임시")
    if not raw or not (draft_id or replace_uid) or not client.select_folder(raw):
        return 0
    uids = set(client.search_header(DRAFT_HEADER, draft_id)) if draft_id else set()
    if draft_id:
        uids |= set(client.search_header(LEGACY_DRAFT_HEADER, draft_id))
    if replace_uid and int(replace_uid) > 0:
        uids.add(int(replace_uid))
    n = 0
    for uid in sorted(uids):
        if client.store_flag(uid, "\\Deleted", True):
            n += 1
    return n


def send_email(to_addr: str, subject: str, body: str,
               cc: str = "", bcc: str = "", html: bool = False,
               in_reply_to: str = "", references: str = "",
               attachments: list | None = None,
               account: str | None = None, password: str | None = None,
               host: str | None = None, port: int | None = None,
               imap_host: str | None = None, draft_id: str = "", replace_uid: int = 0) -> dict:
    """SMTP(SSL)로 메일 발송. 참조(cc)/숨은참조(bcc)/첨부파일/HTML 지원.

    보낸 뒤 서버의 '보낸 편지함'에 사본을 넣는다. 예전에는 넣지 않아서
    앱·웹메일 어디에도 보낸 기록이 남지 않았다(사용자는 '안 보내졌다'고 느꼈다).
    attachments: [{"filename": str, "content": base64 str}]
    """
    import smtplib

    account = account or SCHOOL_EMAIL
    password = password or SCHOOL_EMAIL_PASSWORD
    host = host or SCHOOL_SMTP_HOST
    port = int(port or SCHOOL_SMTP_PORT)

    if not account or not password:
        raise RuntimeError(_missing_account_message(account, password))
    to_list = _split_addrs(to_addr)
    cc_list = _split_addrs(cc)
    bcc_list = _split_addrs(bcc)
    if not to_list:
        raise ValueError("받는 사람 주소가 올바르지 않습니다.")
    if ("@" in str(cc or "") and not cc_list) or ("@" in str(bcc or "") and not bcc_list):
        raise ValueError("참조 주소를 읽지 못했어요. 참조 칸을 확인해 주세요.")  # 말없이 빼고 보내지 않는다

    msg = build_message(account, to_list, subject, body, cc_list, html, in_reply_to, references, attachments)
    recipients = _bare(to_list + cc_list + bcc_list)  # bcc는 헤더에 안 넣고 수신자에만 포함
    print(f"메일 발송 중... → {len(recipients)}명, 첨부 {len(attachments or [])}개 ({host}:{port})")
    context = ssl.create_default_context()
    text = msg.as_string(maxheaderlen=78)  # 안 접으면 이름 붙은 참조 13명쯤부터 한 줄이 998자(규격)를 넘는다
    # 시간 제한은 큰 메일을 다 올리는 시간에도 걸린다(sendall 전체). 첨부 25MB 면 메일이 34MB 라 40초로는
    # 느린 망에서 끊긴다 — 크기에 맞춰 늘린다(초당 128KB 바닥). MiniIMAP.append 도 같은 까닭으로 늘린다.
    timeout = 40 + len(text) // (128 * 1024)
    # local_hostname을 ASCII로 고정 (Windows PC 이름에 한글이 있으면 EHLO 인코딩 오류)
    with smtplib.SMTP_SSL(host, port, timeout=timeout, context=context, local_hostname="localhost") as server:
        server.login(account, password)
        refused = server.sendmail(account, recipients, text)
    print(f"메일 발송 완료 (거절 {len(refused)}명)")

    # 보낸 편지함에 사본 + 이 메일의 임시저장본 정리. 실패해도 보내기는 이미 끝났다.
    saved = False
    try:
        with imap_session(account, password, imap_host) as client:
            raw = client.find_folder("보낸")
            if raw:
                saved = client.append(raw, _message_bytes(msg), "(\\Seen)")
            if draft_id or replace_uid:
                _drop_old_drafts(client, draft_id, replace_uid)
    except Exception as exc:
        print(f"보낸 편지함에 사본을 넣지 못했습니다: {exc}")
    return {
        "ok": True,
        "to": ", ".join(to_list),
        "count": len(recipients),
        "subject": msg["Subject"],
        "refused": sorted(refused.keys()) if refused else [],
        "savedToSent": saved,
    }


def discard_draft(draft_id: str, account: str | None = None, password: str | None = None,
                  imap_host: str | None = None, replace_uid: int = 0) -> int:
    """'작성 취소' 한 메일의 서버 임시저장본(자동 저장 포함)에 지운 표시를 한다. EXPUNGE 안 함."""
    account = account or SCHOOL_EMAIL
    password = password or SCHOOL_EMAIL_PASSWORD
    if not (draft_id or replace_uid) or not account or not password:
        return 0
    with imap_session(account, password, imap_host) as client:
        return _drop_old_drafts(client, draft_id, replace_uid)


def save_draft(to_addr: str, subject: str, body: str, cc: str = "", bcc: str = "",
               html: bool = False, attachments: list | None = None,
               account: str | None = None, password: str | None = None,
               imap_host: str | None = None, draft_id: str = "", replace_uid: int = 0) -> dict:
    """서버의 '임시 보관함'에 넣는다. 같은 draft_id 로 넣었던 예전 판(과 이어 쓰던 replace_uid)은 지운 표시."""
    account = account or SCHOOL_EMAIL
    password = password or SCHOOL_EMAIL_PASSWORD
    if not account or not password:
        raise RuntimeError(_missing_account_message(account, password))
    msg = build_message(
        account, _split_addrs(to_addr), subject, body, _split_addrs(cc), html,
        attachments=attachments, extra_headers={DRAFT_HEADER: draft_id} if draft_id else None,
    )
    bcc_list = _split_addrs(bcc)
    if bcc_list:
        msg["Bcc"] = ", ".join(bcc_list)  # 임시저장에서는 숨은참조도 남겨 둔다
    with imap_session(account, password, imap_host) as client:
        raw = client.find_folder("임시")
        if not raw:
            raise RuntimeError("메일 서버에서 임시 보관함을 찾지 못했습니다.")
        replaced = _drop_old_drafts(client, draft_id, replace_uid) if (draft_id or replace_uid) else 0
        ok = client.append(raw, _message_bytes(msg), "(\\Seen \\Draft)")
        if not ok:
            raise RuntimeError("메일 서버가 임시저장을 받아 주지 않았습니다.")
    return {"ok": True, "replaced": replaced}


# 지금 새로고침에 쓰는 연결 (같이 쓰는 연결과 같다). '멈추기'(abort_refresh) 만 이것을 끊는다.
_ACTIVE_CLIENT: "MiniIMAP | None" = None


def close_active() -> None:
    """예전 이름 (web_ui 가 새로고침 끝에 부른다). 같이 쓰는 연결은 닫지 않는다."""
    global _ACTIVE_CLIENT
    _ACTIVE_CLIENT = None

def abort_refresh() -> bool:
    """돌고 있는 새로고침의 연결을 끊는다. 읽던 쪽은 ConnectionError·OSError 로 멈춘다."""
    client = _ACTIVE_CLIENT
    if client is None:
        return False
    # 읽던 쪽은 연결 오류로 멈추고, imap_session 이 이 연결을 버린다 (다음엔 새로 로그인)
    for step in (lambda: client.sock.shutdown(socket.SHUT_RDWR), client.sock.close):
        try:
            step()
        except OSError:
            pass
    return True


def _missing_account_message(account: str, password: str) -> str:
    """메일 계정이 비었을 때 할 말. 비밀번호를 넣어 뒀는데 맥 키체인(리눅스 키링)에서 못 꺼냈으면 '계정을 먼저 입력'
    대신 그 까닭을 말한다 — 2026-10-22 맥: 업데이트 뒤 키체인을 못 읽었는데 화면은 계정을 넣으라고만 했다."""
    if account and not password:
        try:
            import runtime_config
            import secret_store

            reason = runtime_config.SECRET_READ_ERRORS.get("SCHOOL_EMAIL_PASSWORD") or secret_store.last_error()
            if reason:
                return secret_store.read_problem("학교 메일 비밀번호", reason)
        except Exception:
            pass
    return "설정에서 학교 이메일 계정을 먼저 입력해 주세요."


def reload_settings() -> tuple[int, int]:
    """설정 파일을 지금 다시 읽어 계정·서버·보관 기간을 맞춘다. (보관 일수, 폴더당 통수) 를 돌려준다.

    작업을 따로 된 프로세스로 띄우면 켤 때마다 새로 읽었지만, 화면 서버 안에서 돌리면 이 모듈은 한 번만
    불러와지므로 설정에서 비밀번호·보관 기간을 바꿔도 옛 값을 쓴다. 그래서 돌 때마다 부른다.
    """
    global SCHOOL_EMAIL, SCHOOL_EMAIL_PASSWORD, SCHOOL_IMAP_HOST, SCHOOL_IMAP_PORT, GEMINI_API_KEY, EMAIL_INTERESTS
    import runtime_config

    cfg = runtime_config._load_config()
    SCHOOL_EMAIL = str(cfg.get("SCHOOL_EMAIL", ""))
    SCHOOL_EMAIL_PASSWORD = str(cfg.get("SCHOOL_EMAIL_PASSWORD", ""))
    SCHOOL_IMAP_HOST = str(cfg.get("SCHOOL_IMAP_HOST", "mail.dgist.ac.kr"))
    SCHOOL_IMAP_PORT = int(cfg.get("SCHOOL_IMAP_PORT", 993) or 993)
    GEMINI_API_KEY = str(cfg.get("GEMINI_API_KEY", ""))
    EMAIL_INTERESTS = str(cfg.get("EMAIL_INTERESTS", "전공 탐색, 취업, 음악, 세미나"))

    def clamp(key: str, default: int, low: int, high: int) -> int:  # runtime_config._int_setting 과 같은 규칙
        try:
            return min(high, max(low, int(cfg.get(key, default))))
        except (TypeError, ValueError):
            return default

    return clamp("MAIL_KEEP_DAYS", 21, 7, 730), clamp("MAIL_KEEP_MAX", 60, 30, 2000)


# ===== 밥 주는 행사: 30일치 다시 훑기 =====
# 앱에는 폴더마다 60통(MAIL_KEEP_MAX)만 남는다. 2026-11 받은편지함은 245통이라 1주일이면 밀려나고, 밥 행사 메일
# 30통 중 앱에 남은 것은 10통이었다. 서버 검색(SEARCH TEXT·BODY)은 이 서버에서 늘 빈 답이라(실측) 제목만 받아
# 행사·식사 낱말이 있는 것만 본문을 받는다(11월 실측: 245통 중 97통, 밥 행사 31통 모두 잡힘). 읽기만 한다:
# BODY.PEEK 이라 읽음 표시도 안 바뀐다. 하루 한 번, 이미 본 UID 는 건너뛴다.
MEAL_SCAN_LOG = str(AUTOSAVER_DATA_ROOT / "meal_scan.json")
EMAILS_SAVED_LOG = str(AUTOSAVER_DATA_ROOT / "emails_saved.json")  # 마지막으로 쓴 emails.json 의 도장 (_same_as_saved)
MEAL_SCAN_HOURS = 20
MEAL_SCAN_DAYS = 30
MEAL_SCAN_BODIES = 120  # 한 번에 본문을 받는 최대 통수 (첫 훑기는 70통 남짓, 그 뒤로는 하루 열 통 안팎)
_MEAL_SCAN_SUBJECT = re.compile(
    "|".join(re.escape(w) for w in _EVENT_WORDS)
    + r"|제공|개최|모집|참가|참여|탐방|초청|소식|conference|happy\s*hour|talk|오픈|데이\b|축제|교육|프로그램",
    re.I,
)


def _scan_subjects(client: "MiniIMAP", uids: list[int]) -> dict[int, str]:
    """{UID: 제목}"""
    return {uid: decode_mime_words(h.get("subject", "")) for uid, h in _fetch_headers(client, uids, "SUBJECT").items()}


def scan_meal_mails(kept: list[dict], force: bool = False) -> dict:
    """서버 받은편지함 30일치에서, 앱에 남지 않은 밥 주는 행사 메일을 찾아 meal_scan.json 에 기록한다."""
    import meal_events

    now = datetime.now()
    try:
        with open(MEAL_SCAN_LOG, encoding="utf-8") as fh:
            state = json.load(fh)
        if not isinstance(state, dict):
            state = {}
    except (OSError, ValueError):
        state = {}
    try:
        last = datetime.fromisoformat(str(state.get("scannedAt") or ""))
    except ValueError:
        last = None
    if not force and last and now - last < timedelta(hours=MEAL_SCAN_HOURS):
        return {"skipped": True}
    if not SCHOOL_EMAIL or not SCHOOL_EMAIL_PASSWORD:
        return {"skipped": True}
    kept_uids = {int(m["uid"]) for m in kept if m.get("folder") == "inbox" and str(m.get("uid", "")).isdigit()}
    seen = {int(u) for u in state.get("seen") or [] if str(u).isdigit()}
    old = [r for r in state.get("records") or [] if isinstance(r, dict) and meal_events.record_alive(r)]
    since = (now - timedelta(days=MEAL_SCAN_DAYS)).strftime("%d-%b-%Y")
    started = time.monotonic()
    global _ACTIVE_CLIENT
    parsed: list[dict] = []
    with imap_session() as client:
        _ACTIVE_CLIENT = client
        try:
            if not client.select_folder("INBOX"):
                return {"ok": False}
            uids = MiniIMAP.search_ids(*client.cmd(f"UID SEARCH NOT DELETED SINCE {since}"))
            todo = [u for u in uids if u not in kept_uids and u not in seen]
            subjects = _scan_subjects(client, todo)
            wanted = sorted(
                (u for u, s in subjects.items() if _MEAL_SCAN_SUBJECT.search(s) or meal_events._MEAL_WORD.search(s)),
                reverse=True,
            )
            done = set(subjects) - set(wanted)  # 행사 메일이 아닌 것은 다시 볼 필요 없다
            for uid in wanted[:MEAL_SCAN_BODIES]:
                try:
                    mail = _parse_one_message(client, uid, "inbox")
                except _CONNECTION_ERRORS:
                    raise
                except Exception as exc:
                    print(f"    메일 inbox:{uid} 를 읽지 못했습니다: {exc}")
                    mail = None
                done.add(uid)
                if mail:
                    parsed.append(mail)
        finally:
            _ACTIVE_CLIENT = None
    for mail in parsed:
        subject, body, sent = str(mail.get("subject", "")), str(mail.get("body", "")), str(mail.get("date", ""))
        event = guess_event_date(subject, body, sent)
        if event:
            mail["eventDate"] = event
            end = guess_event_end(subject, body, event, sent)
            if end:
                mail["eventEnd"] = end
            mail["seminar"] = guess_seminar_info(subject, body)
    found = [r for r in meal_events.records_of(parsed, source="scan") if meal_events.record_alive(r)]
    records = meal_events.merge_records(found, old)
    payload = {
        "scannedAt": now.isoformat(timespec="seconds"),
        "days": MEAL_SCAN_DAYS,
        "seen": sorted((seen | done) & set(uids)),  # 30일이 지나 검색에서 빠진 UID 는 잊는다
        "records": records,
    }
    atomic_write_json(MEAL_SCAN_LOG, payload, ensure_ascii=False, indent=1)
    took = time.monotonic() - started
    print(
        f"밥 주는 행사 다시 훑기: 서버 {len(uids)}통 중 새로 본 제목 {len(subjects)}통, 본문 {len(parsed)}통 → "
        f"밥 행사 {len(found)}개 ({took:.1f}초)"
    )
    return {"ok": True, "found": len(found), "records": len(records), "bodies": len(parsed), "seconds": round(took, 1)}


def _mails_digest(payload: dict) -> str:
    """받은 시각만 뺀 메일 목록의 도장. 한 통씩 더해, 36MB 글 덩어리를 한꺼번에 만들지 않는다."""
    digest = hashlib.sha1()
    for key in ("interests", "briefing", "contacts"):
        digest.update(json.dumps(payload.get(key), ensure_ascii=False).encode("utf-8", "replace"))
    for mail in payload["emails"]:
        digest.update(json.dumps(mail, ensure_ascii=False).encode("utf-8", "replace"))
    return digest.hexdigest()


def _same_as_saved(digest: str) -> bool:
    """방금 저장해 둔 것과 똑같은지. 앱(읽음 표시·지우기)이 그 뒤로 파일을 고쳤으면 도장이 달라 False.

    날이 바뀌면 같아도 한 번은 새로 쓴다: '며칠째 답장 안 함'·지난 행사 거르기처럼 날짜로 정해지는 것이 파일 도장을 보고 다시 계산된다.
    """
    try:
        with open(EMAILS_SAVED_LOG, encoding="utf-8") as fh:
            saved = json.load(fh)
        st = os.stat(EMAILS_LOG)
        return (saved["digest"] == digest and saved["stamp"] == [st.st_mtime_ns, st.st_size]
                and saved["day"] == datetime.now().strftime("%Y-%m-%d"))
    except (OSError, ValueError, KeyError, TypeError):
        return False


def refresh_emails(days: int | None = None, max_count: int | None = None) -> dict:
    emails = fetch_school_emails(days, max_count)
    interests = EMAIL_INTERESTS or "전공 탐색, 취업, 음악, 세미나"

    # 브리핑/AI 분류는 받은편지함 중심 (보낸·광고는 규칙 기반만)
    inbox_mails = [m for m in emails if m.get("folder") == "inbox"]
    _, briefing = classify_with_gemini(inbox_mails, interests)
    for m in emails:
        if m.get("folder") != "inbox":
            m["category"] = rule_based_category(m)
            m.setdefault("score", 0)
            m.setdefault("summary", "")
            m.setdefault("info", {})

    contacts = build_contacts(emails)
    payload = {
        "updatedAt": datetime.now().isoformat(timespec="seconds"),
        "interests": interests,
        "briefing": briefing,
        "contacts": contacts,
        "emails": emails,
    }
    os.makedirs(os.path.dirname(EMAILS_LOG), exist_ok=True)
    # 5분마다 도는 확인 대부분은 새 메일이 없다. 그때도 36MB 를 통째로 다시 쓰고(하루 10GB 남짓), 화면 서버가 그것을
    # 다시 풀어 목록을 처음부터 만들었다(2026-12-15). 같으면 그대로 둔다. 확인한 때는 health.json 의 lastSuccess 가 갖는다.
    digest = _mails_digest(payload)
    if _same_as_saved(digest):
        print("새로 바뀐 메일이 없습니다.")
    else:
        atomic_write_json(EMAILS_LOG, payload, ensure_ascii=False, indent=2)
        try:
            st = os.stat(EMAILS_LOG)
            atomic_write_json(EMAILS_SAVED_LOG, {
                "digest": digest, "stamp": [st.st_mtime_ns, st.st_size], "day": datetime.now().strftime("%Y-%m-%d")})
        except OSError:
            pass
    recommended = len([m for m in emails if m.get("score", 0) >= 6])
    print(f"저장 완료: 메일 {len(emails)}건, 추천 {recommended}건")
    # 메일 목록을 먼저 저장해 화면이 바로 바뀌게 한 뒤, 하루 한 번만 밥 행사를 30일치로 다시 훑는다
    try:
        scan_meal_mails(emails)
    except Exception as exc:
        print(f"밥 주는 행사 다시 훑기를 건너뜁니다: {exc}")
    return payload


if __name__ == "__main__":
    refresh_emails()
