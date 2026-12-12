#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tool-onluyen v7: Terminal UI tự động giải và nộp bài tập + đề tự luyện/thi thử onluyen.vn
Nâng cấp từ v6:
  1. Tự động trích xuất và hiển thị điểm số ngay sau khi nộp bài (không cần mở lại web)
  2. Cache model lỗi (404/400) & cooldown key dính 429 để chạy mượt và nhanh hơn
  3. Tách systemInstruction + chuẩn hóa parser đáp án trắc nghiệm / đúng-sai / điền số
"""

import os
import sys
import re
import json
import time
import base64
import hashlib
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, List, Any, Optional, Tuple, Set

import requests
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.progress import Progress, SpinnerColumn, TextColumn, BarColumn, TimeElapsedColumn
from rich.prompt import Prompt

console = Console()

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/130.0.0.0 Safari/537.36"
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ENV_FILE_PATH = os.path.join(BASE_DIR, ".env")
DEBUG_FILE_PATH = os.path.join(BASE_DIR, "debug_onluyen.json")
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"

_ENV_LOCK = threading.Lock()
_IMG_LOCK = threading.Lock()
_CONSOLE_LOCK = threading.Lock()
_THREAD_LOCAL = threading.local()


def _get_thread_session() -> requests.Session:
    sess = getattr(_THREAD_LOCAL, "session", None)
    if sess is None:
        sess = requests.Session()
        sess.headers.update({"User-Agent": DEFAULT_USER_AGENT})
        _THREAD_LOCAL.session = sess
    return sess


def safe_print(*args, **kwargs):
    with _CONSOLE_LOCK:
        console.print(*args, **kwargs)


def extract_score_value(payload: Any) -> Optional[Any]:
    """Dò tìm điểm số ở nhiều cấu trúc JSON khác nhau của hệ thống."""
    score_keys = ("totalScore", "score", "point", "points", "mark", "marks", "diem")
    container_keys = ("data", "result", "submission", "attempt", "detail", "summary")

    def _walk(obj: Any, depth: int = 0) -> Optional[Any]:
        if depth > 4 or obj is None:
            return None
        if isinstance(obj, dict):
            for k in score_keys:
                if k in obj and obj[k] is not None and obj[k] != "":
                    return obj[k]
            for ck in container_keys:
                if ck in obj and isinstance(obj[ck], (dict, list)):
                    found = _walk(obj[ck], depth + 1)
                    if found is not None:
                        return found
            for v in obj.values():
                if isinstance(v, (dict, list)):
                    found = _walk(v, depth + 1)
                    if found is not None:
                        return found
        elif isinstance(obj, list):
            for item in obj:
                found = _walk(item, depth + 1)
                if found is not None:
                    return found
        return None

    return _walk(payload, 0)


def format_duration(seconds: int) -> str:
    seconds = max(0, int(seconds))
    mins, secs = divmod(seconds, 60)
    hrs, mins = divmod(mins, 60)
    if hrs > 0:
        return f"{hrs}g {mins}p {secs}s"
    return f"{mins}p {secs}s"


# ==============================================================================
# QUẢN LÝ CẤU HÌNH .ENV
# ==============================================================================
def load_env_config() -> Dict[str, str]:
    config: Dict[str, str] = {}
    with _ENV_LOCK:
        if os.path.exists(ENV_FILE_PATH):
            try:
                with open(ENV_FILE_PATH, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if line and not line.startswith("#") and "=" in line:
                            k, v = line.split("=", 1)
                            config[k.strip()] = v.strip().strip("'\"")
            except Exception:
                pass
    return config


def save_env_config(updates: Dict[str, str]):
    with _ENV_LOCK:
        current: Dict[str, str] = {}
        if os.path.exists(ENV_FILE_PATH):
            try:
                with open(ENV_FILE_PATH, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if line and not line.startswith("#") and "=" in line:
                            k, v = line.split("=", 1)
                            current[k.strip()] = v.strip().strip("'\"")
            except Exception:
                pass
        current.update(updates)
        with open(ENV_FILE_PATH, "w", encoding="utf-8") as f:
            f.write("# Cấu hình tài khoản Onluyen & Danh sách Gemini Keys (tự động cập nhật)\n")
            for k, v in current.items():
                f.write(f"{k}={v}\n")


def get_gemini_keys_from_env(env_cfg: Dict[str, str]) -> List[str]:
    raw_multi = env_cfg.get("GEMINI_API_KEYS", "")
    raw_single = env_cfg.get("GEMINI_API_KEY", "") or os.environ.get("GEMINI_API_KEY", "")
    keys: List[str] = []
    for part in (raw_multi + "," + raw_single).split(","):
        k = part.strip()
        if k and k not in keys:
            keys.append(k)
    return keys


def _save_image_bytes(raw_bytes: bytes, mime: str, ext: str, source_ref: str) -> Dict[str, str]:
    h = hashlib.md5(raw_bytes).hexdigest()
    short_h = h[:12]
    b64data = base64.b64encode(raw_bytes).decode("utf-8")
    with _IMG_LOCK:
        cache_dir = os.path.join(BASE_DIR, "onluyen_img")
        os.makedirs(cache_dir, exist_ok=True)
        img_path = os.path.join(cache_dir, f"{short_h}.{ext}")
        if not os.path.exists(img_path):
            with open(img_path, "wb") as f:
                f.write(raw_bytes)
    return {
        "hash": h,
        "mime_type": mime,
        "b64_data": b64data,
        "path": img_path or source_ref,
    }


def extract_images_and_clean_html(raw_html: str) -> Tuple[str, List[Dict[str, str]]]:
    """Tách ảnh base64/URL (khử trùng lặp theo MD5) và chuyển HTML sang văn bản rõ cấu trúc."""
    if not raw_html:
        return "", []

    extracted_images: List[Dict[str, str]] = []
    seen_hashes = set()
    img_counter = 0

    def _append_unique(img_obj: Dict[str, str], label: str) -> str:
        nonlocal img_counter
        h = img_obj["hash"]
        if h not in seen_hashes:
            seen_hashes.add(h)
            extracted_images.append(img_obj)
            img_counter += 1
            return f" [Hình {img_counter}: {label}] "
        return f" [Hình (đã đính kèm): {label}] "

    def _repl(match: re.Match) -> str:
        src = match.group(1).strip()
        if src.startswith("data:image"):
            try:
                parts = src.split(",", 1)
                if len(parts) == 2:
                    header, b64data = parts
                    mime = "image/png"
                    ext = "png"
                    if "image/jpeg" in header or "image/jpg" in header:
                        mime = "image/jpeg"
                        ext = "jpg"
                    elif "image/webp" in header:
                        mime = "image/webp"
                        ext = "webp"
                    elif "image/gif" in header:
                        mime = "image/gif"
                        ext = "gif"

                    raw_bytes = base64.b64decode(b64data)
                    img_obj = _save_image_bytes(raw_bytes, mime, ext, "base64")
                    return _append_unique(img_obj, "ảnh đề bài")
            except Exception:
                return " [Hình ảnh] "
        elif src.startswith("http"):
            try:
                r = _get_thread_session().get(src, timeout=15)
                if r.status_code == 200 and r.content:
                    mime = r.headers.get("Content-Type", "image/png").split(";")[0].strip()
                    if not mime.startswith("image/"):
                        mime = "image/png"
                    ext = mime.split("/")[-1].replace("jpeg", "jpg")
                    img_obj = _save_image_bytes(r.content, mime, ext, src)
                    return _append_unique(img_obj, "ảnh từ URL")
            except Exception:
                pass
        return f" [Hình ảnh: {src}] "

    cleaned = re.sub(r'<img[^>]+src=["\']([^"\']+)["\'][^>]*>', _repl, raw_html, flags=re.IGNORECASE)
    cleaned = re.sub(r'</t[dh]>\s*<t[dh][^>]*>', " | ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"</tr>", "\n", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"<(?:br|p|div|li|tr|h[1-6])[^>]*>", "\n", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"</(?:p|div|li|table|tr)>", "\n", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)

    replacements = {
        "&nbsp;": " ",
        "&lt;": "<",
        "&gt;": ">",
        "&amp;": "&",
        "&quot;": '"',
        "&#39;": "'",
        "&apos;": "'",
        "&times;": "×",
        "&divide;": "÷",
        "&le;": "≤",
        "&ge;": "≥",
    }
    for ent, val in replacements.items():
        cleaned = cleaned.replace(ent, val)

    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in cleaned.split("\n")]
    lines = [line for line in lines if line]
    return "\n".join(lines), extracted_images


# ==============================================================================
# ONLUYEN API CLIENT
# ==============================================================================
class OnluyenClient:
    LOGIN_URL = "https://oauth.onluyen.vn/api/account/login"
    BASE_API = "https://api-elb.onluyen.vn/api"

    def __init__(self, username: str = "", password: str = ""):
        env_cfg = load_env_config()
        self.username = username
        self.password = password
        self.token = ""
        self.user_id = ""
        self.display_name = ""
        self.school_id = env_cfg.get("SCHOOL_ID", "1273")
        self.school_year = env_cfg.get("SCHOOL_YEAR", "2026")
        self.code_app = "SCHOOL"
        self.session = requests.Session()
        self.session.headers.update({
            "Accept": "application/json, text/plain, */*",
            "Origin": "https://app.onluyen.vn",
            "Referer": "https://app.onluyen.vn/",
            "User-Agent": DEFAULT_USER_AGENT,
        })

    def _auth_headers(self) -> Dict[str, str]:
        headers = {
            "Accept": "application/json, text/plain, */*",
            "Origin": "https://app.onluyen.vn",
            "Referer": "https://app.onluyen.vn/",
            "User-Agent": DEFAULT_USER_AGENT,
            "School-Year": str(self.school_year),
            "School-Id": str(self.school_id),
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if self.user_id:
            headers["User-Id"] = str(self.user_id)
        return headers

    def _apply_token(self, raw_token: str):
        clean_tok = raw_token.strip()
        if clean_tok.lower().startswith("bearer "):
            clean_tok = clean_tok[7:].strip()
        self.token = clean_tok

        if "." in self.token:
            try:
                parts = self.token.split(".")
                if len(parts) >= 2:
                    payload_part = parts[1]
                    padded = payload_part + "=" * (-len(payload_part) % 4)
                    decoded = json.loads(base64.urlsafe_b64decode(padded.encode()).decode("utf-8"))
                    self.user_id = str(decoded.get("sub") or decoded.get("userId") or self.user_id)
                    self.display_name = str(
                        decoded.get("name")
                        or decoded.get("displayName")
                        or decoded.get("unique_name")
                        or self.display_name
                    )
                    if decoded.get("schoolId"):
                        self.school_id = str(decoded.get("schoolId"))
            except Exception:
                pass

        env_cfg = load_env_config()
        self.school_id = env_cfg.get("SCHOOL_ID", self.school_id)
        self.school_year = env_cfg.get("SCHOOL_YEAR", self.school_year)
        self.session.headers.update(self._auth_headers())

    def login(self, username: Optional[str] = None, password: Optional[str] = None) -> bool:
        env_cfg = load_env_config()
        saved_token = env_cfg.get("ONLUYEN_TOKEN", "").strip()
        if saved_token and len(saved_token) > 30:
            self._apply_token(saved_token)
            try:
                test_res = self.session.get(
                    f"{self.BASE_API}/school-online/assignment/assign-student-pending",
                    timeout=20,
                )
                if test_res.status_code == 200:
                    return True
                safe_print(f"[yellow]Token trong .env hết hạn (HTTP {test_res.status_code}), thử đăng nhập lại...[/yellow]")
            except Exception:
                pass

        u = username or self.username
        p = password or self.password
        if not u or not p:
            return False

        payload = {"userName": u, "password": p, "codeApp": self.code_app}
        try:
            res = self.session.post(self.LOGIN_URL, json=payload, timeout=25)
            if res.status_code == 200:
                data = res.json()
                tok = data.get("access_token", "")
                if tok:
                    self.username = u
                    self.password = p
                    self._apply_token(tok)
                    return True
        except Exception as e:
            safe_print(f"[red]Lỗi đăng nhập: {e}[/red]")
        return False

    # --- NHÁNH 1: BÀI TẬP THẦY CÔ GIAO ---
    def get_assignments(self, filter_status: str = "all", page_size: int = 50) -> List[Dict[str, Any]]:
        if filter_status == "done":
            url = f"{self.BASE_API}/school-online/assignment/assign-student-suggest?pageIndex=1&pageSize={page_size}"
        else:
            url = f"{self.BASE_API}/school-online/assignment/assign-student-pending"

        try:
            res = self.session.get(url, timeout=25)
        except Exception as e:
            safe_print(f"[red]Lỗi kết nối API: {e}[/red]")
            return []

        if res.status_code != 200:
            safe_print(f"[red]Lỗi API ({res.status_code}): {res.text[:200]}[/red]")
            return []

        raw_data = res.json().get("data", [])
        items = raw_data.get("data", []) if isinstance(raw_data, dict) else raw_data

        result = []
        for item in items:
            st = item.get("status", 0)
            if filter_status == "todo" and st not in (0, 1):
                continue
            if filter_status == "done" and st not in (2, 3):
                continue

            status_desc = "Đã nộp" if st in (2, 3) else "Đang làm" if st == 1 else "Chưa làm"
            result.append({
                "assignId": item.get("assign") or item.get("assignId"),
                "name": item.get("name"),
                "className": item.get("className", ""),
                "status": st,
                "statusText": status_desc,
                "totalScore": item.get("totalScore"),
                "score": item.get("score"),
            })
        return result

    def get_test_data(self, assign_id: str) -> Optional[Dict[str, Any]]:
        url_doing = f"{self.BASE_API}/school-online/assignment/doing/{assign_id}"
        res = self.session.get(url_doing, timeout=30)
        if res.status_code == 200 and res.json().get("data"):
            return res.json().get("data")

        url_start = f"{self.BASE_API}/school-online/assignment/start/{assign_id}"
        self.session.post(url_start, json={}, timeout=25)

        res = self.session.get(url_doing, timeout=30)
        if res.status_code == 200:
            return res.json().get("data")

        url_detail = f"{self.BASE_API}/school-online/assignment/detail/{assign_id}"
        res_detail = self.session.get(url_detail, timeout=30)
        if res_detail.status_code == 200:
            return res_detail.json().get("data")

        return None

    def upload_to_s3(self, put_url: str, s3_answers: List[Dict[str, Any]]) -> bool:
        if not put_url:
            safe_print("[red]Lỗi: Server không trả về preSignedUrlAnswer![/red]")
            return False
        headers = {
            "Content-Type": "application/json",
            "Origin": "https://app.onluyen.vn",
            "Referer": "https://app.onluyen.vn/",
        }
        payload_bytes = json.dumps(s3_answers, ensure_ascii=False).encode("utf-8")
        res = requests.put(put_url, data=payload_bytes, headers=headers, timeout=30)
        if res.status_code != 200:
            safe_print(f"[red]S3 trả về lỗi HTTP {res.status_code}: {res.text[:200]}[/red]")
        return res.status_code == 200

    def submit_assignment(self, assign_id: str) -> Dict[str, Any]:
        url = f"{self.BASE_API}/school-online/assignment/submit/{assign_id}"
        res = self.session.put(url, json={}, timeout=30)
        if res.status_code == 200:
            try:
                return res.json()
            except Exception:
                return {"success": True}
        return {"success": False, "message": f"HTTP {res.status_code}: {res.text}"}

    def get_result_detail(self, assign_id: str) -> Optional[Dict[str, Any]]:
        url = f"{self.BASE_API}/school-online/assignment/detail/{assign_id}"
        res = self.session.get(url, timeout=25)
        if res.status_code == 200:
            return res.json().get("data")
        return None

    def fetch_assignment_score_with_retry(self, assign_id: str, submit_res: Dict[str, Any], attempts: int = 3) -> Optional[Any]:
        score = extract_score_value(submit_res)
        if score is not None:
            return score
        for i in range(attempts):
            detail = self.get_result_detail(assign_id) or {}
            score = extract_score_value(detail)
            if score is not None:
                return score
            if i < attempts - 1:
                time.sleep(0.8)
        return None

    # --- NHÁNH 2: ĐỀ TỰ LUYỆN & THI THỬ ---
    def get_practice_test_questions(self, test_id: str) -> List[Dict[str, Any]]:
        url = f"{self.BASE_API}/tests/questions/{test_id}"
        try:
            res = self.session.get(url, timeout=30)
            if res.status_code == 200:
                body = res.json()
                if isinstance(body, list):
                    return body
                data = body.get("data")
                if isinstance(data, list):
                    return data
                if isinstance(data, dict):
                    return data.get("questions") or data.get("steps") or data.get("data") or []
                return body.get("questions") or body.get("steps") or []
            safe_print(f"[red]Lỗi lấy danh sách câu hỏi đề thi ({res.status_code}): {res.text[:200]}[/red]")
        except Exception as e:
            safe_print(f"[red]Lỗi kết nối lấy câu hỏi: {e}[/red]")
        return []

    def get_practice_step_detail(self, test_id: str, step_id: str) -> Optional[Dict[str, Any]]:
        url = f"{self.BASE_API}/tests/questions/detail/{test_id}/{step_id}"
        try:
            res = _get_thread_session().get(url, headers=self._auth_headers(), timeout=25)
            if res.status_code == 200:
                return res.json()
        except Exception:
            pass
        return None

    def send_practice_answer(self, payload: Dict[str, Any]) -> bool:
        url = f"{self.BASE_API}/tests/sendanswer"
        try:
            res = _get_thread_session().post(url, json=payload, headers=self._auth_headers(), timeout=25)
            return res.status_code == 200
        except Exception:
            return False

    def pause_practice_test(self, test_id: str) -> bool:
        url = f"{self.BASE_API}/tests/pause/{test_id}"
        try:
            res = self.session.get(url, timeout=25)
            return res.status_code == 200
        except Exception:
            return False

    def submit_practice_test(self, test_id: str) -> Dict[str, Any]:
        candidates = [
            ("GET", f"{self.BASE_API}/tests/submit/{test_id}"),
            ("POST", f"{self.BASE_API}/tests/submit/{test_id}"),
            ("PUT", f"{self.BASE_API}/tests/submit/{test_id}"),
            ("POST", f"{self.BASE_API}/tests/finish/{test_id}"),
        ]
        for method, url in candidates:
            try:
                if method == "GET":
                    res = self.session.get(url, timeout=25)
                elif method == "POST":
                    res = self.session.post(url, json={}, timeout=25)
                else:
                    res = self.session.put(url, json={}, timeout=25)
                if res.status_code == 200:
                    try:
                        return res.json()
                    except Exception:
                        return {"success": True}
            except Exception:
                pass
        return {"success": False, "message": "Không gọi được API nộp bài tự động. Hãy chọn chế độ Tạm dừng (1) rồi bấm nộp trên web."}


# ==============================================================================
# AI SOLVER: MULTI-KEY ROTATION + COOLDOWN + MODEL CACHE + THREAD-SAFE
# ==============================================================================
class GeminiSolver:
    FALLBACK_MODELS = [
        "gemini-3.5-flash-lite",
        "gemini-3.5-flash",
        "gemini-4-hydrogen",
        "gemini-4-neon",
        "gemini-3.8-flash",
    ]
    SYSTEM_RULE = (
        "Bạn là gia sư giải bài tập trắc nghiệm và tự luận tiếng Việt chính xác cao. "
        "Luôn đọc kỹ từ khóa phủ định (không, sai, ngoại trừ, chưa đúng), đơn vị, số liệu và hình ảnh. "
        "Trình bày ngắn gọn, rõ ý và luôn đặt đáp án chốt vào thẻ <ans>...</ans> ở cuối."
    )

    def __init__(self, api_keys: List[str], model: str = DEFAULT_GEMINI_MODEL):
        self.api_keys = [k.strip() for k in api_keys if k.strip()]
        self.model = model.strip() or DEFAULT_GEMINI_MODEL
        self._lock = threading.Lock()
        self._worker_counter = 0
        self._cooldown_until: Dict[str, float] = {k: 0.0 for k in self.api_keys}
        self._bad_models: Set[str] = set()

    def next_worker_offset(self) -> int:
        with self._lock:
            off = self._worker_counter
            self._worker_counter += 1
            return off

    def _get_snapshot(self, preferred_idx: int) -> Tuple[str, int, int, float, List[str]]:
        with self._lock:
            n = len(self.api_keys)
            if n == 0:
                return "", 0, 0, 0.0, [self.model]
            real_idx = preferred_idx % n
            cur_key = self.api_keys[real_idx]
            cd_left = max(0.0, self._cooldown_until.get(cur_key, 0.0) - time.monotonic())
            base_list = [self.model] + [m for m in self.FALLBACK_MODELS if m != self.model]
            models_to_try = [m for m in base_list if m not in self._bad_models]
            if not models_to_try:
                self._bad_models.clear()
                models_to_try = base_list
            return cur_key, real_idx, real_idx + 1, cd_left, models_to_try

    def _promote_model(self, m_name: str):
        with self._lock:
            if m_name != self.model:
                self.model = m_name

    def _mark_key_cooldown(self, key: str, seconds: float = 12.0):
        with self._lock:
            self._cooldown_until[key] = max(self._cooldown_until.get(key, 0.0), time.monotonic() + seconds)

    def _mark_model_invalid(self, model_name: str):
        with self._lock:
            if model_name != self.model:
                self._bad_models.add(model_name)

    def _call_rest(self, api_key: str, model_name: str, prompt: str, images: List[Dict[str, str]]) -> Tuple[int, str]:
        endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={api_key}"
        headers = {"Content-Type": "application/json"}
        parts: List[Dict[str, Any]] = [{"text": prompt}]
        for img in images:
            parts.append({
                "inlineData": {
                    "mimeType": img["mime_type"],
                    "data": img["b64_data"],
                }
            })

        payload = {
            "systemInstruction": {"parts": [{"text": self.SYSTEM_RULE}]},
            "contents": [{"parts": parts}],
            "generationConfig": {
                "temperature": 0.1,
                "maxOutputTokens": 2048,
            },
        }
        try:
            res = _get_thread_session().post(endpoint, headers=headers, json=payload, timeout=75)
            if res.status_code == 200:
                data = res.json()
                candidates = data.get("candidates", [])
                if candidates:
                    res_parts = candidates[0].get("content", {}).get("parts", [])
                    joined = "".join(p.get("text", "") for p in res_parts if isinstance(p, dict)).strip()
                    return 200, joined
                return 200, ""
            return res.status_code, res.text[:200]
        except Exception as e:
            return 0, str(e)

    def _call(self, prompt: str, images: Optional[List[Dict[str, str]]] = None) -> str:
        images = images or []
        if not self.api_keys:
            return ""

        base_idx = getattr(_THREAD_LOCAL, "key_offset", None)
        if base_idx is None:
            base_idx = self.next_worker_offset()
            _THREAD_LOCAL.key_offset = base_idx

        n_keys = len(self.api_keys)
        for _ in range(3):
            for step in range(n_keys):
                cur_key, real_idx, k_num, cd_left, models_to_try = self._get_snapshot(base_idx + step)
                if cd_left > 0 and n_keys > 1:
                    continue
                for m_name in models_to_try:
                    status, result = self._call_rest(cur_key, m_name, prompt, images)
                    if status == 200 and result:
                        self._promote_model(m_name)
                        _THREAD_LOCAL.key_offset = real_idx
                        return result
                    if status == 429:
                        self._mark_key_cooldown(cur_key, seconds=12.0)
                        safe_print(f"[yellow]Key #{k_num}/{n_keys} chạm 429 trên {m_name}, đổi key...[/yellow]")
                        break
                    if status in (404, 400):
                        self._mark_model_invalid(m_name)
                        continue
                    if status in (503, 500):
                        continue
                    time.sleep(0.8)

            safe_print("[yellow]⏳ Toàn bộ dàn Key/Model đang bận hoặc chạm giới hạn phút. Đang tạm nghỉ 25 giây...[/yellow]")
            time.sleep(25)

        return ""

    @staticmethod
    def _extract_ans_tag(raw: str) -> str:
        m = re.search(r"<ans>(.*?)</ans>", raw, flags=re.IGNORECASE | re.DOTALL)
        return m.group(1).strip() if m else ""

    def solve_choice(self, question: str, options: List[str], images: List[Dict[str, str]]) -> str:
        num_opts = max(1, len(options))
        valid_letters = [chr(65 + i) for i in range(min(num_opts, 8))]
        prompt = (
            f"Câu hỏi:\n{question}\n\n"
            "Các lựa chọn:\n" + "\n".join(options) + "\n\n"
            f"Hãy chọn ĐÚNG MỘT chữ cái đúng nhất ({', '.join(valid_letters)}) và đặt vào thẻ <ans>...</ans>.\n"
            "Ví dụ: <ans>B</ans>"
        )
        raw = self._call(prompt, images=images)
        tagged = self._extract_ans_tag(raw).upper()
        m = re.search(r"\b([A-H])\b", tagged)
        if m and m.group(1) in valid_letters:
            return m.group(1)

        m_fallback = re.findall(r"(?:đáp án|chọn|phương án)\s*(?:là|:)?\s*\b([A-H])\b", raw.upper())
        for cand in reversed(m_fallback):
            if cand in valid_letters:
                return cand

        m_any = re.findall(r"\b([A-H])\b", raw.upper())
        for cand in reversed(m_any):
            if cand in valid_letters:
                return cand

        return valid_letters[0]

    def solve_true_false(self, question: str, statements: List[str], images: List[Dict[str, str]]) -> List[str]:
        n = len(statements)
        if n == 0:
            return []
        prompt = (
            f"Đề bài:\n{question}\n\n"
            "Các ý cần đánh giá:\n" + "\n".join([f"{i+1}. {st}" for i, st in enumerate(statements)]) + "\n\n"
            f"Đánh giá từng ý là Đ (Đúng) hoặc S (Sai), liệt kê đủ {n} kết quả cách nhau bởi dấu phẩy "
            f"trong thẻ <ans>...</ans>. Ví dụ: <ans>Đ, S, Đ, S</ans>"
        )
        raw = self._call(prompt, images=images)
        tagged = self._extract_ans_tag(raw)
        target_str = tagged if tagged else raw

        res: List[str] = []
        line_matches = re.findall(r"(?:^|\n)\s*\d+[\.\):\-]?\s*(Đúng|Sai|Đ|S|True|False)\b", target_str, flags=re.IGNORECASE)
        if len(line_matches) == n:
            for tok in line_matches:
                t_up = tok.strip().upper()
                res.append("Đ" if t_up in ("Đ", "ĐÚNG", "TRUE") else "S")
            return res

        tokens = [t.strip().upper() for t in re.split(r"[,;\n]+", target_str) if t.strip()]
        for tok in tokens:
            if re.search(r"\b(Đ|ĐÚNG|TRUE)\b", tok) or tok.startswith("Đ"):
                res.append("Đ")
            elif re.search(r"\b(S|SAI|FALSE)\b", tok) or tok.startswith("S"):
                res.append("S")
            if len(res) == n:
                break

        if len(res) < n:
            missing_stmts = statements[len(res):]
            retry_prompt = (
                f"Đề bài:\n{question}\n"
                "Trả lời chính xác Đ hoặc S (cách nhau bởi dấu phẩy) cho các ý sau:\n"
                + "\n".join([f"{i+1}. {st}" for i, st in enumerate(missing_stmts)])
                + "\nChỉ đặt kết quả trong <ans>...</ans>, ví dụ <ans>Đ, S</ans>."
            )
            retry_raw = self._call(retry_prompt, images=images)
            retry_tag = self._extract_ans_tag(retry_raw) or retry_raw
            for tok in [t.strip().upper() for t in re.split(r"[,;\n]+", retry_tag) if t.strip()]:
                if "S" in tok and "Đ" not in tok:
                    res.append("S")
                elif "Đ" in tok or "D" in tok:
                    res.append("Đ")
                if len(res) == n:
                    break

        while len(res) < n:
            res.append("S")
        return res[:n]

    def solve_text(self, question: str, images: List[Dict[str, str]]) -> str:
        prompt = (
            f"Câu hỏi:\n{question}\n\n"
            "Hãy giải ngắn gọn và đặt ĐÁP SỐ CUỐI CÙNG gọn nhất vào thẻ <ans>...</ans>.\n"
            "Dùng dấu phẩy ',' cho số thập phân (ví dụ: <ans>0,15</ans>, <ans>-12</ans>, <ans>125</ans>)."
        )
        raw = self._call(prompt, images=images)
        ans = self._extract_ans_tag(raw)
        if not ans:
            nums = re.findall(r"-?\d+(?:[.,]\d+)?", raw)
            ans = nums[-1] if nums else "0"

        ans = ans.replace(".", ",").strip()
        ans = re.sub(r"^(?:đáp án\s*[:=]?\s*)", "", ans, flags=re.IGNORECASE).strip()
        return ans if ans else "0"


# ==============================================================================
# HÀM PHỤ TRỢ PARSE CÂU HỎI & TÍNH SỐ LUỒNG GỢI Ý
# ==============================================================================
def recommended_workers(num_keys: int, total_q: int) -> int:
    if total_q <= 1:
        return 1
    if num_keys >= 10:
        return min(12, total_q)
    if num_keys >= 4:
        return min(8, max(4, num_keys), total_q)
    return min(4, max(2, num_keys * 2), total_q)


def parse_raw_questions(raw_list: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    questions = []
    for idx, item in enumerate(raw_list):
        std = item.get("dataStandard", {})
        vi = std.get("languagesData", {}).get("vi", {})
        q_id = (
            item.get("id")
            or std.get("id")
            or std.get("stepId")
            or item.get("stepId")
        )
        ta = std.get("typeAnswer", 0)
        q_text, q_images = extract_images_and_clean_html(vi.get("content", ""))

        raw_options = vi.get("options", [])
        options = []
        existing_hashes = {im["hash"] for im in q_images}
        for opt_idx, opt in enumerate(raw_options):
            raw_id = opt.get("idOption")
            safe_id = raw_id if raw_id is not None else opt_idx
            opt_text, opt_imgs = extract_images_and_clean_html(opt.get("content", ""))
            for im in opt_imgs:
                if im["hash"] not in existing_hashes:
                    existing_hashes.add(im["hash"])
                    q_images.append(im)
            options.append({
                "idOption": safe_id,
                "text": opt_text,
            })

        if ta == 1:
            q_type = "true_false"
        elif ta in (2, 3, 4, 5) or len(options) == 0:
            q_type = "text"
        else:
            q_type = "choice"

        questions.append({
            "index": idx + 1,
            "id": q_id,
            "type": q_type,
            "typeAnswer": ta,
            "content": q_text,
            "images": q_images,
            "options": options,
        })
    return questions


def extract_test_id(user_input: str) -> str:
    clean = user_input.strip()
    m = re.search(r"([a-f0-9]{24})", clean, flags=re.IGNORECASE)
    if m:
        return m.group(1)
    return clean


def _solve_single_assignment_question(
    q: Dict[str, Any],
    solver: GeminiSolver,
    min_per_q: float,
) -> Tuple[int, Dict[str, Any]]:
    t0 = time.time()
    idx = q["index"]
    q_id = q["id"]
    q_type = q["type"]
    q_imgs = q["images"]
    now_ts = int(time.time())

    if q_type == "choice":
        opts_text = [f"{chr(65+i)}. {opt['text']}" for i, opt in enumerate(q["options"])]
        ans_letter = solver.solve_choice(q["content"], opts_text, q_imgs)
        letter_idx = ord(ans_letter.upper()) - 65
        if not (0 <= letter_idx < len(q["options"])):
            letter_idx = 0
        chosen_opt_id = q["options"][letter_idx]["idOption"]
        ans_obj = {
            "optionId": [chosen_opt_id],
            "optionText": [],
            "id": q_id,
            "isSkip": False,
            "studentDoRight": None,
            "timeUpdate": now_ts,
            "lang": "vi",
        }
    elif q_type == "true_false":
        stmts = [opt["text"] for opt in q["options"]]
        tf_list = solver.solve_true_false(q["content"], stmts, q_imgs)
        opt_texts = ["true" if v == "Đ" else "false" for v in tf_list]
        ans_obj = {
            "optionId": [],
            "optionText": opt_texts,
            "id": q_id,
            "isSkip": False,
            "studentDoRight": None,
            "timeUpdate": now_ts,
            "lang": "vi",
        }
    else:
        text_ans = str(solver.solve_text(q["content"], q_imgs)).strip()
        ans_obj = {
            "optionId": [],
            "optionText": [text_ans],
            "id": q_id,
            "isSkip": False,
            "studentDoRight": None,
            "timeUpdate": now_ts,
            "lang": "vi",
        }

    if min_per_q > 0:
        spent = time.time() - t0
        if min_per_q > spent:
            time.sleep(min_per_q - spent)

    return idx, ans_obj


# ==============================================================================
# WORKFLOW 1: BÀI TẬP THẦY CÔ GIAO (SCHOOL-ONLINE / S3) - ĐA LUỒNG
# ==============================================================================
def do_solve_assignment_workflow(client: OnluyenClient, solver: GeminiSolver):
    env_config = load_env_config()
    with console.status("[cyan]Đang tải danh sách bài tập chưa làm...[/cyan]"):
        assignments = client.get_assignments(filter_status="todo")

    if not assignments:
        console.print("[yellow]Không tìm thấy bài tập nào chưa làm trong tài khoản![/yellow]")
        return

    table = Table(title="Danh sách bài tập thầy cô giao", border_style="blue")
    table.add_column("STT", style="cyan", width=5)
    table.add_column("Tên bài tập", style="white")
    table.add_column("Lớp", style="yellow", width=15)
    table.add_column("Trạng thái", style="green", width=12)

    for i, a in enumerate(assignments, 1):
        table.add_row(str(i), a["name"], a.get("className", ""), a["statusText"])

    console.print(table)
    idx_choice = Prompt.ask(f"[bold cyan]Chọn số thứ tự bài muốn làm (1 - {len(assignments)})[/bold cyan]", default="1")
    try:
        chosen_assignment = assignments[int(idx_choice) - 1]
    except Exception:
        console.print("[red]Lựa chọn không hợp lệ.[/red]")
        return

    assign_id = chosen_assignment["assignId"]
    console.print(f"\n[bold]Bắt đầu làm bài:[/bold] [yellow]{chosen_assignment['name']}[/yellow] (ID: {assign_id})")

    with console.status("[cyan]Đang tải câu hỏi...[/cyan]"):
        test_data = client.get_test_data(assign_id)

    if not test_data or not test_data.get("data"):
        console.print("[bold red]Không tải được dữ liệu câu hỏi![/bold red]")
        return

    questions_raw = test_data.get("data", [])
    put_url = test_data.get("preSignedUrlAnswer", "")
    start_time = test_data.get("startTime", int(time.time()))
    questions = parse_raw_questions(questions_raw)
    total_q = len(questions)

    console.print(f"[green]✓ Đã tải {total_q} câu hỏi.[/green]")

    default_workers = recommended_workers(len(solver.api_keys), total_q)
    workers = int(Prompt.ask("Số luồng giải song song (tối đa 12)", default=str(default_workers)))
    workers = max(1, min(workers, 12, total_q))

    console.print("\n[bold cyan]─── CẤU HÌNH THỜI GIAN LÀM BÀI ───[/bold cyan]")
    console.print("  [bold]1.[/bold] Giải tốc độ tối đa đa luồng")
    console.print("  [bold]2.[/bold] Chia đều tổng thời gian làm bài")
    console.print("  [bold]3.[/bold] Tùy chỉnh cố định số giây tối thiểu mỗi câu")
    pacing_choice = Prompt.ask("Chọn kiểu phân bổ", choices=["1", "2", "3"], default="1")

    delay_per_question = 0.0
    target_total_minutes = float(env_config.get("DEFAULT_WAIT_MINUTES", "10"))

    if pacing_choice == "2":
        m_str = Prompt.ask("Tổng thời gian làm bài (phút)", default=str(int(target_total_minutes)))
        target_total_minutes = float(m_str)
        delay_per_question = max(0.2, (target_total_minutes * 60) / max(1, total_q))
    elif pacing_choice == "3":
        s_str = Prompt.ask("Số giây mỗi câu (giây)", default="0.5")
        delay_per_question = float(s_str)

    console.print("\n[bold cyan]─── CHẾ ĐỘ NỘP BÀI KHI LÀM XONG ───[/bold cyan]")
    console.print("  [bold]1.[/bold] Tự động nộp bài sau khi làm xong")
    console.print("  [bold]2.[/bold] Hẹn giờ nộp bài")
    console.print("  [bold]3.[/bold] KHÔNG nộp bài (Chỉ lưu đáp án lên server, mở tab mới để xem & tự nộp)")
    submit_mode = Prompt.ask("Chọn chế độ nộp", choices=["1", "2", "3"], default="1")

    target_wait_seconds = 0
    if submit_mode == "2":
        w_min = Prompt.ask("Số phút làm bài mong muốn trước khi submit", default=str(int(target_total_minutes)))
        target_wait_seconds = int(float(w_min) * 60)

    solve_t0 = time.perf_counter()
    console.print(
        f"\n[bold green]► BẮT ĐẦU GIẢI {total_q} CÂU HỎI ({workers} LUỒNG) "
        f"BẰNG {solver.model} ({len(solver.api_keys)} Keys)...[/bold green]"
    )

    indexed_results: Dict[int, Dict[str, Any]] = {}
    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TextColumn("[progress.percentage]{task.percentage:>3.0f}%"),
        TimeElapsedColumn(),
        console=console,
    ) as progress:
        task = progress.add_task(f"[cyan]Đang giải song song ({workers} luồng)...", total=total_q)

        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = {
                executor.submit(_solve_single_assignment_question, q, solver, delay_per_question): q["index"]
                for q in questions
            }
            for fut in as_completed(futures):
                q_idx = futures[fut]
                try:
                    idx_res, ans_obj = fut.result()
                    indexed_results[idx_res] = ans_obj
                except Exception as e:
                    safe_print(f"[red]Lỗi giải câu {q_idx}: {e}[/red]")
                with _CONSOLE_LOCK:
                    progress.advance(task)

    s3_answers = [indexed_results[q["index"]] for q in questions if q["index"] in indexed_results]
    solve_elapsed = int(round(time.perf_counter() - solve_t0))

    try:
        with open(DEBUG_FILE_PATH, "w", encoding="utf-8") as df:
            json.dump({
                "assignId": assign_id,
                "putUrl": put_url,
                "s3AnswersSent": s3_answers,
            }, df, ensure_ascii=False, indent=2)
    except Exception:
        pass

    console.print(f"\n[bold green]✓ Đã hoàn thành giải {len(s3_answers)}/{total_q} câu hỏi trong {format_duration(solve_elapsed)}![/bold green]")

    with console.status("[cyan]Đang đồng bộ đáp án lên server Onluyen (AWS S3)...[/cyan]"):
        saved = client.upload_to_s3(put_url, s3_answers)

    if saved:
        console.print("[bold green]✓ Đã lưu đáp án thành công lên hệ thống![/bold green]")
    else:
        console.print("[bold red]Không thể lưu đáp án lên S3. Vui lòng kiểm tra lại mạng.[/bold red]")
        return

    if submit_mode == "3":
        console.print(Panel.fit(
            "[bold yellow]CHẾ ĐỘ KHÔNG NỘP BÀI[/bold yellow]\n"
            f"Đã giải {len(s3_answers)}/{total_q} câu và lưu đáp án lên hệ thống.\n"
            "Hãy mở một TAB ẨN DANH mới đăng nhập vào app.onluyen.vn để xem & tự bấm nộp bài.",
            border_style="yellow",
        ))
        return

    now = int(time.time())
    elapsed = now - start_time
    remaining = max(0, target_wait_seconds - elapsed)

    if remaining > 0:
        minutes_left = remaining // 60
        secs_left = remaining % 60
        console.print(f"\n[yellow]⏳ Đang đếm ngược thời gian nộp bài: còn {minutes_left:02d}:{secs_left:02d} nữa ({remaining}s)...[/yellow]")
        with Progress(console=console) as progress:
            wait_task = progress.add_task("[cyan]Đang chờ thời gian nộp bài...", total=remaining)
            while remaining > 0:
                time.sleep(1)
                remaining -= 1
                progress.advance(wait_task)

    with console.status("[cyan]Đang gửi lệnh nộp bài chính thức (PUT)...[/cyan]"):
        res = client.submit_assignment(assign_id)

    if res.get("success") or res.get("status") == 1:
        with console.status("[cyan]Đang lấy điểm số của bạn...[/cyan]"):
            score = client.fetch_assignment_score_with_retry(assign_id, res, attempts=3)
        score_line = f"[bold green]{score}[/bold green] / 10" if score is not None else "[yellow]Đã nộp (vào mục [3] Xem kết quả nếu điểm cập nhật chậm)[/yellow]"
        console.print(Panel.fit(
            f"[bold green]🎉 NỘP BÀI THÀNH CÔNG![/bold green]\n"
            f"[bold]Bài tập:[/bold] {chosen_assignment['name']}\n"
            f"[bold]Số câu đã làm:[/bold] {len(s3_answers)}/{total_q} | [bold]Thời gian giải:[/bold] {format_duration(solve_elapsed)}\n"
            f"[bold cyan]Điểm số của bạn:[/bold cyan] {score_line}",
            border_style="green",
        ))
    else:
        console.print(f"[bold red]Nộp bài chưa thành công:[/bold red] {res.get('message')}")


# ==============================================================================
# WORKFLOW 2: ĐỀ TỰ LUYỆN & THI THỬ (/api/tests/...) - ĐA LUỒNG
# ==============================================================================
def _solve_single_practice_step(
    client: OnluyenClient,
    solver: GeminiSolver,
    test_id: str,
    item: Dict[str, Any],
    delay_sec: float,
) -> bool:
    step_id = item.get("stepId") or item.get("id")
    if not step_id:
        return False

    detail_wrap = client.get_practice_step_detail(test_id, step_id)
    if not detail_wrap:
        return False

    std = detail_wrap.get("dataStandard") or detail_wrap.get("data", {}).get("dataStandard") or detail_wrap
    ta = std.get("typeAnswer", 0)
    q_html = std.get("question") or std.get("content") or item.get("title") or ""
    q_text, q_imgs = extract_images_and_clean_html(q_html)

    raw_opts = std.get("options", [])
    options = []
    seen_hashes = {im["hash"] for im in q_imgs}
    for opt_idx, opt in enumerate(raw_opts):
        safe_id = opt.get("idOption") if opt.get("idOption") is not None else opt_idx
        opt_text, opt_imgs = extract_images_and_clean_html(opt.get("content", ""))
        for im in opt_imgs:
            if im["hash"] not in seen_hashes:
                seen_hashes.add(im["hash"])
                q_imgs.append(im)
        options.append({"idOption": safe_id, "text": opt_text})

    payload = {
        "stepId": step_id,
        "testId": test_id,
        "isAnswer": False,
        "idOption": 0,
        "dataOptionId": [],
        "dataOptionText": [],
        "dataState": "",
        "isSkip": False,
        "problemHierarchyId": "",
        "problemId": "",
        "textAnswer": "",
    }

    if ta == 1:
        stmts = [o["text"] for o in options]
        tf_list = solver.solve_true_false(q_text, stmts, q_imgs)
        opt_texts = ["true" if v == "Đ" else "false" for v in tf_list]
        true_ids = [options[i]["idOption"] for i, v in enumerate(tf_list) if v == "Đ"]
        payload["dataOptionId"] = true_ids
        payload["dataOptionText"] = opt_texts
    elif ta in (2, 3, 4, 5) or len(options) == 0:
        ans_txt = solver.solve_text(q_text, q_imgs)
        payload["dataOptionText"] = [ans_txt]
        payload["textAnswer"] = ans_txt
    else:
        opts_text = [f"{chr(65+i)}. {o['text']}" for i, o in enumerate(options)]
        ans_letter = solver.solve_choice(q_text, opts_text, q_imgs)
        letter_idx = ord(ans_letter.upper()) - 65
        if not (0 <= letter_idx < len(options)):
            letter_idx = 0
        chosen_id = options[letter_idx]["idOption"]
        payload["idOption"] = chosen_id
        payload["dataOptionId"] = [chosen_id]

    ok = client.send_practice_answer(payload)
    if delay_sec > 0:
        time.sleep(delay_sec)
    return ok


def do_solve_practice_test_workflow(client: OnluyenClient, solver: GeminiSolver):
    console.print(Panel.fit(
        "[bold cyan]CHẾ ĐỘ LÀM ĐỀ TỰ LUYỆN & THI THỬ[/bold cyan]\n"
        "Mở đề thi thử trên trình duyệt, copy nguyên đường link trên thanh địa chỉ (hoặc mã testId 24 ký tự) dán vào bên dưới.",
        border_style="cyan",
    ))
    raw_link = Prompt.ask("[bold green]Dán link đề thi hoặc mã testId[/bold green]")
    test_id = extract_test_id(raw_link)
    if not test_id:
        console.print("[red]Không nhận diện được mã đề thi (testId)![/red]")
        return

    with console.status(f"[cyan]Đang tải danh sách câu hỏi của đề {test_id}...[/cyan]"):
        step_list = client.get_practice_test_questions(test_id)

    if not step_list:
        console.print("[bold red]Không lấy được danh sách câu hỏi! Hãy chắc chắn bạn đã bấm 'Bắt đầu làm bài' trên web trước đó.[/bold red]")
        return

    total_q = len(step_list)
    console.print(f"[green]✓ Đã tìm thấy {total_q} câu hỏi trong đề thi.[/green]")

    default_workers = recommended_workers(len(solver.api_keys), total_q)
    workers = int(Prompt.ask("Số luồng xử lý song song (tối đa 12)", default=str(default_workers)))
    workers = max(1, min(workers, 12, total_q))

    delay_sec = float(Prompt.ask("Số giây nghỉ sau mỗi câu ở từng luồng (0 = tối đa)", default="0.2"))
    console.print("\n[bold cyan]─── CHẾ ĐỘ SAU KHI GIẢI XONG ───[/bold cyan]")
    console.print("  [bold]1.[/bold] Tạm dừng & Lưu tiến độ (/api/tests/pause) để bạn lên web kiểm tra & bấm Nộp")
    console.print("  [bold]2.[/bold] Thử gọi API tự động nộp bài ngay")
    finish_mode = Prompt.ask("Chọn chế độ", choices=["1", "2"], default="1")

    solve_t0 = time.perf_counter()
    console.print(f"\n[bold green]► BẮT ĐẦU GIẢI {total_q} CÂU HỎI TỰ LUYỆN ({workers} LUỒNG) BẰNG {solver.model}...[/bold green]")
    solved_count = 0

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TextColumn("[progress.percentage]{task.percentage:>3.0f}%"),
        TimeElapsedColumn(),
        console=console,
    ) as progress:
        task = progress.add_task(f"[cyan]Đang xử lý đề thi ({workers} luồng)...", total=total_q)

        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = [
                executor.submit(_solve_single_practice_step, client, solver, test_id, item, delay_sec)
                for item in step_list
            ]
            for fut in as_completed(futures):
                try:
                    if fut.result():
                        solved_count += 1
                except Exception:
                    pass
                with _CONSOLE_LOCK:
                    progress.advance(task)

    solve_elapsed = int(round(time.perf_counter() - solve_t0))
    console.print(f"\n[bold green]✓ Đã gửi thành công {solved_count}/{total_q} câu trả lời trong {format_duration(solve_elapsed)}![/bold green]")

    if finish_mode == "1":
        client.pause_practice_test(test_id)
        console.print(Panel.fit(
            "[bold yellow]ĐÃ LƯU TOÀN BỘ ĐÁP ÁN ĐỀ TỰ LUYỆN[/bold yellow]\n"
            f"Đã gửi {solved_count}/{total_q} câu trả lời.\n"
            "Bạn hãy quay lại trình duyệt (nhấn F5 tải lại trang đề thi đó) để xem toàn bộ đáp án đã chọn và bấm nút Nộp bài nhé!",
            border_style="yellow",
        ))
    else:
        res = client.submit_practice_test(test_id)
        if res.get("success") or res.get("status") == 1:
            score = extract_score_value(res)
            score_txt = f"\n[bold cyan]Điểm số của bạn:[/bold cyan] [bold green]{score}[/bold green]" if score is not None else ""
            console.print(Panel.fit(
                f"[bold green]🎉 ĐÃ NỘP ĐỀ TỰ LUYỆN THÀNH CÔNG![/bold green]\n"
                f"[bold]Số câu đã gửi:[/bold] {solved_count}/{total_q} | [bold]Thời gian giải:[/bold] {format_duration(solve_elapsed)}{score_txt}",
                border_style="green",
            ))
        else:
            client.pause_practice_test(test_id)
            console.print(f"[yellow]{res.get('message')}[/yellow]")


def do_view_results(client: OnluyenClient):
    with console.status("[cyan]Đang tải danh sách bài đã nộp...[/cyan]"):
        assignments = client.get_assignments(filter_status="done")

    if not assignments:
        console.print("[yellow]Chưa có bài tập nào đã nộp![/yellow]")
        return

    table = Table(title="Danh sách bài đã nộp", border_style="green")
    table.add_column("STT", style="cyan", width=5)
    table.add_column("Tên bài tập", style="white")
    table.add_column("Điểm số", style="bold green", width=10)
    table.add_column("Trạng thái", style="magenta", width=12)

    for i, a in enumerate(assignments, 1):
        raw_score = extract_score_value(a)
        score_str = str(raw_score) if raw_score is not None else "Đã nộp"
        table.add_row(str(i), a["name"], score_str, a["statusText"])

    console.print(table)


def do_config_menu(client: OnluyenClient) -> Dict[str, str]:
    env_config = load_env_config()
    while True:
        cfg_table = Table(title="BẢNG CẤU HÌNH HỆ THỐNG (.env)", border_style="magenta")
        cfg_table.add_column("Tùy chọn", style="cyan", width=34)
        cfg_table.add_column("Giá trị hiện tại", style="yellow")
        cfg_table.add_column("Mô tả", style="dim")

        u = env_config.get("ONLUYEN_USERNAME", "")
        p = env_config.get("ONLUYEN_PASSWORD", "")
        masked_p = "*" * min(len(p), 8) if p else "(chưa cài)"
        tok = env_config.get("ONLUYEN_TOKEN", "")
        masked_tok = f"{tok[:15]}...{tok[-6:]}" if len(tok) > 25 else "(chưa cài)"
        keys = get_gemini_keys_from_env(env_config)
        keys_desc = f"Đang nạp {len(keys)} Keys" if keys else "(chưa cài)"
        model = env_config.get("GEMINI_MODEL", DEFAULT_GEMINI_MODEL)
        school_id = env_config.get("SCHOOL_ID", client.school_id)
        school_year = env_config.get("SCHOOL_YEAR", client.school_year)
        def_wait = env_config.get("DEFAULT_WAIT_MINUTES", "10")

        cfg_table.add_row("[1] Tài khoản Onluyen", u or "(chưa cài)", "SĐT hoặc Email đăng nhập")
        cfg_table.add_row("[2] Mật khẩu Onluyen", masked_p, "Mật khẩu bảo mật")
        cfg_table.add_row("[3] Danh sách Gemini API Keys", keys_desc, "Nhập nhiều Key cách nhau bằng dấu phẩy")
        cfg_table.add_row("[4] Gemini Model chính", model, "Gemini 3.5 / Gemini 4 (Hydrogen, Neon...)")
        cfg_table.add_row("[5] Thời gian làm bài hẹn giờ", f"{def_wait} phút", "Số phút làm bài trước khi nộp")
        cfg_table.add_row("[6] Mã trường (School ID)", school_id, "Mã trường học kết nối")
        cfg_table.add_row("[7] Năm học (School Year)", school_year, "Niên khóa hiện tại")
        cfg_table.add_row("[8] Bearer Token trực tiếp", masked_tok, "Dán từ tab Network nếu lỗi 401")
        cfg_table.add_row("[0] Lưu & Quay lại Menu chính", "", "Áp dụng toàn bộ cài đặt")

        console.print(cfg_table)
        sub_choice = Prompt.ask(
            "[bold green]Chọn mục muốn chỉnh sửa (0-8)[/bold green]",
            choices=["1", "2", "3", "4", "5", "6", "7", "8", "0"],
            default="0",
        )

        if sub_choice == "0":
            break
        if sub_choice == "1":
            new_u = Prompt.ask("Nhập tài khoản mới", default=u)
            save_env_config({"ONLUYEN_USERNAME": new_u})
            env_config["ONLUYEN_USERNAME"] = new_u
        elif sub_choice == "2":
            new_p = Prompt.ask("Nhập mật khẩu mới", password=True)
            if new_p:
                save_env_config({"ONLUYEN_PASSWORD": new_p})
                env_config["ONLUYEN_PASSWORD"] = new_p
        elif sub_choice == "3":
            console.print("[dim]Mẹo: Bạn có thể dán 1 Key hoặc nhiều Key cách nhau bằng dấu phẩy (ví dụ: AIzaSy1..., AIzaSy2...)[/dim]")
            new_k = Prompt.ask("Dán danh sách Gemini API Keys", default=",".join(keys))
            cleaned_keys = [x.strip() for x in new_k.split(",") if x.strip()]
            joined = ",".join(cleaned_keys)
            first_k = cleaned_keys[0] if cleaned_keys else ""
            save_env_config({"GEMINI_API_KEYS": joined, "GEMINI_API_KEY": first_k})
            env_config["GEMINI_API_KEYS"] = joined
            env_config["GEMINI_API_KEY"] = first_k
        elif sub_choice == "4":
            console.print("  [bold]1.[/bold] gemini-3.5-flash-lite (Nhanh & miễn phí cao nhất)")
            console.print("  [bold]2.[/bold] gemini-3.5-flash (Thông minh hơn)")
            console.print("  [bold]3.[/bold] gemini-4-hydrogen (Gemini 4 tốc độ cao)")
            console.print("  [bold]4.[/bold] gemini-4-neon (Gemini 4 suy luận & toán tốt nhất)")
            console.print("  [bold]5.[/bold] gemini-4-carbon (Gemini 4 suy luận sâu)")
            console.print("  [bold]6.[/bold] Nhập tên model khác")
            m_pick = Prompt.ask("Chọn model", choices=["1", "2", "3", "4", "5", "6"], default="1")
            model_map = {
                "1": "gemini-3.5-flash-lite",
                "2": "gemini-3.5-flash",
                "3": "gemini-4-hydrogen",
                "4": "gemini-4-neon",
                "5": "gemini-4-carbon",
            }
            chosen_m = model_map.get(m_pick) or Prompt.ask("Nhập tên model đầy đủ", default=model)
            save_env_config({"GEMINI_MODEL": chosen_m})
            env_config["GEMINI_MODEL"] = chosen_m
        elif sub_choice == "5":
            new_w = Prompt.ask("Số phút hẹn giờ mặc định khi nộp bài", default=def_wait)
            save_env_config({"DEFAULT_WAIT_MINUTES": new_w})
            env_config["DEFAULT_WAIT_MINUTES"] = new_w
        elif sub_choice == "6":
            new_sid = Prompt.ask("Mã trường (School ID)", default=school_id)
            save_env_config({"SCHOOL_ID": new_sid})
            client.school_id = new_sid
            env_config["SCHOOL_ID"] = new_sid
        elif sub_choice == "7":
            new_sy = Prompt.ask("Năm học (School Year)", default=school_year)
            save_env_config({"SCHOOL_YEAR": new_sy})
            client.school_year = new_sy
            env_config["SCHOOL_YEAR"] = new_sy
        elif sub_choice == "8":
            new_tok = Prompt.ask("Dán chuỗi Authorization Bearer Token mới")
            if new_tok:
                save_env_config({"ONLUYEN_TOKEN": new_tok})
                env_config["ONLUYEN_TOKEN"] = new_tok
                client._apply_token(new_tok)

    console.print("[bold green]✓ Cấu hình đã được lưu vào file .env thành công![/bold green]")
    return env_config


def main():
    console.print(Panel.fit(
        "[bold cyan]TOOL ONLUYEN v7 - TERMINAL UI[/bold cyan]\n"
        "[dim]Đa luồng tối đa 12 workers, tự báo điểm sau khi nộp & tối ưu xoay Key/Model[/dim]",
        border_style="cyan",
    ))

    env_config = load_env_config()
    saved_u = env_config.get("ONLUYEN_USERNAME", "")
    saved_p = env_config.get("ONLUYEN_PASSWORD", "")
    saved_tok = env_config.get("ONLUYEN_TOKEN", "")
    saved_keys = get_gemini_keys_from_env(env_config)
    saved_model = env_config.get("GEMINI_MODEL", DEFAULT_GEMINI_MODEL)

    client = OnluyenClient()
    if not saved_tok and (not saved_u or not saved_p):
        console.print("[yellow]Chưa tìm thấy tài khoản trong file .env, vui lòng nhập:[/yellow]")
        username = Prompt.ask("[bold green]Tài khoản Onluyen (SĐT/Email)[/bold green]", default=saved_u)
        password = Prompt.ask("[bold green]Mật khẩu Onluyen[/bold green]", default=saved_p, password=True)
        save_env_config({"ONLUYEN_USERNAME": username, "ONLUYEN_PASSWORD": password})
    else:
        username = saved_u
        password = saved_p
        console.print(f"[dim]Đã nạp cấu hình từ .env ({username or 'Token'})[/dim]")

    with console.status("[cyan]Đang kết nối Onluyen.vn...[/cyan]"):
        if not client.login(username, password):
            console.print("[bold red]Đăng nhập thất bại! Hãy dán ONLUYEN_TOKEN mới vào .env hoặc nhập lại tài khoản:[/bold red]")
            username = Prompt.ask("[bold green]Nhập lại tài khoản[/bold green]")
            password = Prompt.ask("[bold green]Nhập lại mật khẩu[/bold green]", password=True)
            if client.login(username, password):
                save_env_config({"ONLUYEN_USERNAME": username, "ONLUYEN_PASSWORD": password})
            else:
                return

    console.print(f"[bold green]✓ Kết nối thành công:[/bold green] {client.display_name or client.username} (Trường ID: {client.school_id})")

    if not saved_keys:
        console.print("\n[yellow]Chưa có Gemini API Key trong file .env.[/yellow]")
        raw_k = Prompt.ask("[bold green]Dán Gemini API Key (có thể nhập nhiều Key cách nhau bằng dấu phẩy)[/bold green]").strip()
        saved_keys = [x.strip() for x in raw_k.split(",") if x.strip()]
        if saved_keys:
            save_env_config({"GEMINI_API_KEYS": ",".join(saved_keys), "GEMINI_API_KEY": saved_keys[0], "GEMINI_MODEL": saved_model})

    solver: Optional[GeminiSolver] = None
    if saved_keys:
        solver = GeminiSolver(api_keys=saved_keys, model=saved_model)
        console.print(f"[bold green]✓ Đã kích hoạt Google Gemini Solver[/bold green] (Model: [cyan]{solver.model}[/cyan] | [yellow]{len(saved_keys)} Keys[/yellow])")

    while True:
        console.print("\n[bold cyan]═══ MENU CHỨC NĂNG (v7) ═══[/bold cyan]")
        console.print("  [bold]1.[/bold] Làm Bài tập thầy cô giao (school-online / S3)")
        console.print("  [bold]2.[/bold] Làm Đề Tự luyện & Thi thử (dán link hoặc testId)")
        console.print("  [bold]3.[/bold] Xem kết quả các bài tập đã nộp")
        console.print("  [bold]4.[/bold] Cấu hình hệ thống (Multi-Key, Model, .env)")
        console.print("  [bold]5.[/bold] Đổi tài khoản Onluyen")
        console.print("  [bold]0.[/bold] [dim]Thoát chương trình[/dim]")

        choice = Prompt.ask("[bold green]Chọn chức năng[/bold green]", choices=["1", "2", "3", "4", "5", "0"], default="1")

        if choice == "0":
            console.print("[cyan]Tạm biệt![/cyan]")
            break
        if choice == "4":
            env_config = do_config_menu(client)
            cur_keys = get_gemini_keys_from_env(env_config)
            cur_model = env_config.get("GEMINI_MODEL", DEFAULT_GEMINI_MODEL)
            if cur_keys:
                solver = GeminiSolver(api_keys=cur_keys, model=cur_model)
                console.print(f"[green]✓ Đã cập nhật Solver (Model: {solver.model} | {len(cur_keys)} Keys)[/green]")
            continue
        if choice in ("1", "2"):
            if solver is None:
                raw_k = Prompt.ask("[bold green]Nhập Gemini API Key (từ Google AI Studio)[/bold green]").strip()
                k_list = [x.strip() for x in raw_k.split(",") if x.strip()]
                if not k_list:
                    console.print("[red]Cần có Gemini API Key để giải bài.[/red]")
                    continue
                save_env_config({"GEMINI_API_KEYS": ",".join(k_list), "GEMINI_API_KEY": k_list[0], "GEMINI_MODEL": saved_model})
                solver = GeminiSolver(api_keys=k_list, model=saved_model)

            if choice == "1":
                do_solve_assignment_workflow(client, solver)
            else:
                do_solve_practice_test_workflow(client, solver)
        elif choice == "3":
            do_view_results(client)
        elif choice == "5":
            new_u = Prompt.ask("[bold green]Nhập tài khoản mới[/bold green]")
            new_p = Prompt.ask("[bold green]Nhập mật khẩu mới[/bold green]", password=True)
            if client.login(new_u, new_p):
                save_env_config({"ONLUYEN_USERNAME": new_u, "ONLUYEN_PASSWORD": new_p})
                console.print(f"[bold green]✓ Đã đăng nhập và lưu tài khoản mới:[/bold green] {client.display_name}")
            else:
                console.print("[bold red]Đăng nhập thất bại với tài khoản mới![/bold red]")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        console.print("\n[yellow]Đã hủy thao tác.[/yellow]")
        sys.exit(0)
