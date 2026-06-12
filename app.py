#!/usr/bin/env python3
"""구형 안드로이드폰 정리 도구 — ADB 기반 로컬 웹 UI.

실행: python3 app.py  →  http://localhost:8765
의존성 없음 (Python 표준 라이브러리만 사용).
"""
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = 8765
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
BACKUP_ROOT = os.path.join(BASE_DIR, "backups")

# adb 경로: PATH 우선, 없으면 SDK 기본 위치
ADB = shutil.which("adb") or os.path.expanduser("~/Android/Sdk/platform-tools/adb")

MEDIA_DIRS = ["/sdcard/DCIM", "/sdcard/Pictures", "/sdcard/Movies",
              "/sdcard/Download", "/sdcard/WhatsApp", "/sdcard/KakaoTalk"]

jobs = {}  # job_id -> {status, log[], started, ended}
jobs_lock = threading.Lock()


# ---------------------------------------------------------------- adb 헬퍼

# 기기 미지정 시 동작해야 하는 명령 (무선+USB 중복 연결 대비, 나머지는 -s 지정)
NO_DEVICE_CMDS = {"devices", "kill-server", "start-server", "pair",
                  "connect", "disconnect", "mdns", "version"}
_serial_cache = {"serial": None, "ts": 0.0}


def adb(*args, timeout=60):
    """adb 명령 실행, (returncode, output) 반환. 기기 명령은 -s로 대상 고정."""
    cmd = [ADB]
    if args and args[0] not in NO_DEVICE_CMDS:
        s = device_serial()
        if s:
            cmd += ["-s", s]
    cmd += list(args)
    try:
        r = subprocess.run(cmd, capture_output=True, text=True,
                           errors="replace", timeout=timeout)
        return r.returncode, (r.stdout + r.stderr).strip()
    except subprocess.TimeoutExpired:
        return -1, "timeout"
    except FileNotFoundError:
        return -1, f"adb를 찾을 수 없습니다: {ADB}"


def shq(path):
    """기기 쉘용 단일 인용 escaping."""
    return "'" + path.replace("'", "'\\''") + "'"


def adb_shell(cmd, timeout=60):
    return adb("shell", cmd, timeout=timeout)


def device_serial():
    """연결된 기기 시리얼 (2초 캐시). 같은 폰이 USB+무선으로 중복돼도 첫 기기 고정."""
    now = time.time()
    if now - _serial_cache["ts"] < 2:
        return _serial_cache["serial"]
    rc, out = adb("devices")
    serial = None
    if rc == 0:
        for line in out.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 2 and parts[1] == "device":
                serial = parts[0]
                break
    _serial_cache.update(serial=serial, ts=now)
    return serial


# ---------------------------------------------------------------- 기기 정보

def get_device_info():
    serial = device_serial()
    if not serial:
        rc, out = adb("devices")
        unauthorized = "unauthorized" in out
        return {"connected": False, "unauthorized": unauthorized, "raw": out}
    props = {}
    for key, prop in [("model", "ro.product.model"),
                      ("brand", "ro.product.brand"),
                      ("android", "ro.build.version.release"),
                      ("sdk", "ro.build.version.sdk")]:
        rc, out = adb_shell(f"getprop {prop}")
        props[key] = out if rc == 0 else "?"
    # df: toybox/toolbox 출력 형식이 달라 관련 라인만 그대로 전달
    rc, out = adb_shell("df -h 2>/dev/null || df")
    df_lines = [l for l in out.splitlines()
                if re.search(r"sdcard|storage|/data|emulated|Filesystem", l)]
    return {"connected": True, "serial": serial, **props, "df": df_lines}


# ---------------------------------------------------------------- 파일 목록

# toybox:  drwxrwx--x  4 root sdcard_rw  4096 2020-01-01 10:00 Android
# toolbox: drwxrwx--x    root sdcard_rw       2014-05-12 10:00 Android  (구형, 디렉터리는 크기 없음)
LS_RE = re.compile(
    r"^([\-dlcbspw][rwxstST\-]{9}\+?)\s+(?:(\d+)\s+)?(\S+)\s+(\S+)\s+"
    r"(?:(\d+)\s+)?(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2})(?::\d{2})?\s+(.+)$")


def list_dir(path):
    # 끝에 / 를 붙여 심볼릭 링크(/sdcard 등)는 링크가 아닌 내용물을 나열
    rc, out = adb_shell(f"ls -la {shq(path.rstrip('/') + '/')}")
    if rc != 0 or "No such file" in out or "Permission denied" in out.splitlines()[0:1]:
        return None, out
    entries = []
    for line in out.splitlines():
        m = LS_RE.match(line.rstrip())
        if not m:
            continue
        perms, _links, owner, group, size, date, hhmm, name = m.groups()
        if name in (".", ".."):
            continue
        is_dir = perms.startswith("d")
        is_link = perms.startswith("l")
        target = None
        if is_link and " -> " in name:
            name, target = name.split(" -> ", 1)
        entries.append({
            "name": name, "dir": is_dir, "link": is_link, "target": target,
            "size": int(size) if size else None,
            "mtime": f"{date} {hhmm}",
        })
    entries.sort(key=lambda e: (not e["dir"], e["name"].lower()))
    return entries, None


def du_analyze(path):
    """하위 1단계 폴더별 용량(KB). toybox du → 구형 toolbox 순으로 시도."""
    for cmd in (f"du -k -d 1 {shq(path)} 2>/dev/null",
                f"du -k -d1 {shq(path)} 2>/dev/null",
                f"du -k {shq(path)}/* 2>/dev/null"):
        rc, out = adb_shell(cmd, timeout=300)
        rows = []
        for line in out.splitlines():
            m = re.match(r"^(\d+)\s+(.+)$", line.strip())
            if m:
                rows.append({"kb": int(m.group(1)), "path": m.group(2)})
        if rows:
            rows.sort(key=lambda r: -r["kb"])
            return rows
    return []


# ---------------------------------------------------------------- 앱 목록

def list_apps(app_type="user"):
    flag = "-3" if app_type == "user" else "-s"
    rc, out = adb_shell(f"pm list packages {flag} -f")
    if rc != 0:
        return None, out
    apps = []
    paths = {}
    for line in out.splitlines():
        # package:/data/app/com.foo-1/base.apk=com.foo
        m = re.match(r"^package:(.+)=([\w.]+)$", line.strip())
        if m:
            apk, pkg = m.group(1), m.group(2)
            apps.append({"package": pkg, "apk": apk, "size": None})
            paths[apk] = pkg
    # 앱/데이터/캐시 크기: dumpsys diskstats 한 번으로 전체 조회
    stats = diskstats_sizes()
    if stats:
        for a in apps:
            s = stats.get(a["package"], {})
            a["size"] = s.get("app")
            a["data"] = s.get("data")
            a["cache"] = s.get("cache")
    else:
        # 구형 기기 폴백: apk 파일 크기를 ls -l 로 50개씩 묶어 조회
        apk_list = list(paths.keys())
        sizes = {}
        for i in range(0, len(apk_list), 50):
            chunk = apk_list[i:i + 50]
            rc, out = adb_shell("ls -l " + " ".join(shq(p) for p in chunk), timeout=120)
            for line in out.splitlines():
                m = LS_RE.match(line.rstrip())
                if m and m.group(5):
                    # 출력의 파일명이 전체 경로일 수도, basename일 수도 있음
                    name = m.group(8)
                    for p in chunk:
                        if name == p or p.endswith("/" + name):
                            sizes[p] = int(m.group(5))
        for a in apps:
            a["size"] = sizes.get(a["apk"])
            a["data"] = a["cache"] = None
    apps.sort(key=lambda a: -((a["size"] or 0) + (a["data"] or 0) + (a["cache"] or 0)))
    return apps, None


ICON_CACHE = os.path.join(BASE_DIR, "icon-cache")


def fetch_play_meta(pkg):
    """Play 스토어에서 앱 이름·설명·아이콘을 받아 디스크 캐시. {name, desc, icon} 반환."""
    if not re.match(r"^[\w.]+$", pkg):
        return {"missing": True}
    os.makedirs(ICON_CACHE, exist_ok=True)
    meta_path = os.path.join(ICON_CACHE, pkg + ".json")
    if os.path.exists(meta_path):
        with open(meta_path, encoding="utf-8") as f:
            return json.load(f)
    import urllib.request
    meta = {"missing": True}
    try:
        url = f"https://play.google.com/store/apps/details?id={urllib.parse.quote(pkg)}&hl=ko"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        html = urllib.request.urlopen(req, timeout=10).read().decode("utf-8", "replace")
        name = desc = None
        m = re.search(r'property="og:title"\s+content="([^"]+)"', html)
        if m:
            name = re.sub(r"\s*-\s*Google Play.*$", "", unescape_html(m.group(1)))
        m = re.search(r'property="og:description"\s+content="([^"]+)"', html)
        if m:
            desc = unescape_html(m.group(1))[:200]
        icon = False
        m = re.search(r'property="og:image"\s+content="([^"]+)"', html)
        if m:
            icon_url = re.sub(r"=w\d+(-h\d+)?.*$", "", m.group(1)) + "=w96"
            req = urllib.request.Request(icon_url, headers={"User-Agent": "Mozilla/5.0"})
            data = urllib.request.urlopen(req, timeout=10).read()
            with open(os.path.join(ICON_CACHE, pkg + ".img"), "wb") as f:
                f.write(data)
            icon = True
        if name:
            meta = {"name": name, "desc": desc or "", "icon": icon}
    except Exception:
        pass  # 스토어에 없거나 네트워크 오류 → missing으로 캐시
    with open(meta_path, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False)
    return meta


def unescape_html(s):
    import html
    return html.unescape(s)


def get_app_icon(pkg):
    """캐시된 아이콘 반환. (bytes, mime) 또는 (None, None)."""
    meta = fetch_play_meta(pkg)
    if not meta.get("icon"):
        return None, None
    with open(os.path.join(ICON_CACHE, pkg + ".img"), "rb") as f:
        data = f.read()
    return data, sniff_mime(data)


def sniff_mime(data):
    if data[:4] == b"RIFF":
        return "image/webp"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    return "image/png"


def diskstats_sizes():
    """dumpsys diskstats → {pkg: {app, data, cache}} (bytes). 미지원 기기는 {}."""
    rc, out = adb_shell("dumpsys diskstats", timeout=120)
    if rc != 0:
        return {}
    arrays = {}
    for key, label in [("names", "Package Names:"), ("app", "App Sizes:"),
                       ("data", "App Data Sizes:"), ("cache", "Cache Sizes:")]:
        m = re.search(re.escape(label) + r"\s*(\[.*?\])", out)
        if not m:
            return {}
        try:
            arrays[key] = json.loads(m.group(1))
        except json.JSONDecodeError:
            return {}
    result = {}
    for i, pkg in enumerate(arrays["names"]):
        try:
            # 중복 패키지(다중 사용자)는 크기 합산
            r = result.setdefault(pkg, {"app": 0, "data": 0, "cache": 0})
            r["app"] += arrays["app"][i]
            r["data"] += arrays["data"][i]
            r["cache"] += arrays["cache"][i]
        except IndexError:
            break
    return result


def app_detail(pkg):
    rc, out = adb_shell(f"dumpsys package {shq(pkg)}", timeout=30)
    info = {}
    for key in ("versionName", "firstInstallTime", "lastUpdateTime"):
        m = re.search(rf"{key}=(\S+(?: \S+)?)", out)
        if m:
            info[key] = m.group(1)
    return info


# ---------------------------------------------------------------- 백그라운드 작업

def new_job(title):
    job_id = uuid.uuid4().hex[:12]
    with jobs_lock:
        jobs[job_id] = {"id": job_id, "title": title, "status": "running",
                        "log": [], "started": time.time(), "ended": None}
    return job_id


def job_log(job_id, msg):
    with jobs_lock:
        j = jobs.get(job_id)
        if j:
            j["log"].append(msg)
            if len(j["log"]) > 500:
                j["log"] = j["log"][-300:]


def job_finish(job_id, status="done"):
    with jobs_lock:
        j = jobs.get(job_id)
        if j:
            j["status"] = status
            j["ended"] = time.time()


def run_adb_streaming(job_id, args, timeout=7200):
    """adb 장기 명령(pull/backup)을 실행하며 출력을 job 로그로 스트리밍."""
    serial = device_serial()
    args = (["-s", serial] if serial else []) + list(args)
    proc = subprocess.Popen([ADB, *args], stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, errors="replace")
    buf = ""
    start = time.time()
    while True:
        ch = proc.stdout.read(1)
        if ch == "" and proc.poll() is not None:
            break
        if time.time() - start > timeout:
            proc.kill()
            job_log(job_id, "!! 시간 초과로 중단")
            return 1
        if ch in ("\n", "\r"):
            if buf.strip():
                job_log(job_id, buf.strip())
            buf = ""
        else:
            buf += ch
    if buf.strip():
        job_log(job_id, buf.strip())
    return proc.returncode


def media_backup_worker(job_id, dirs, organize, delete_after):
    serial = device_serial() or "unknown"
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dest_root = os.path.join(BACKUP_ROOT, serial, "media-" + stamp)
    os.makedirs(dest_root, exist_ok=True)
    pulled_dirs = []
    for d in dirs:
        rc, _ = adb_shell(f"ls {shq(d)} >/dev/null 2>&1 && echo OK")
        job_log(job_id, f"== {d} 백업 시작")
        rc = run_adb_streaming(job_id, ["pull", "-a", d, dest_root])
        if rc == 0:
            pulled_dirs.append(d)
            job_log(job_id, f"== {d} 완료")
        else:
            job_log(job_id, f"!! {d} 실패 (코드 {rc}) — 이 폴더는 삭제하지 않습니다")
    if organize:
        job_log(job_id, "== 날짜별(YYYY-MM) 폴더 정리 중")
        media_ext = re.compile(r"\.(jpe?g|png|gif|webp|heic|mp4|3gp|avi|mov|mkv)$", re.I)
        moved = 0
        for root, _, files in os.walk(dest_root):
            for f in files:
                if not media_ext.search(f):
                    continue
                src = os.path.join(root, f)
                ym = time.strftime("%Y-%m", time.localtime(os.path.getmtime(src)))
                tdir = os.path.join(dest_root, "_by-date", ym)
                os.makedirs(tdir, exist_ok=True)
                tgt = os.path.join(tdir, f)
                n = 1
                while os.path.exists(tgt):
                    base, ext = os.path.splitext(f)
                    tgt = os.path.join(tdir, f"{base}_{n}{ext}")
                    n += 1
                shutil.move(src, tgt)
                moved += 1
        job_log(job_id, f"== {moved}개 파일을 _by-date/YYYY-MM 으로 정리")
    if delete_after and pulled_dirs:
        job_log(job_id, "== 백업 성공한 폴더를 폰에서 삭제")
        for d in pulled_dirs:
            rc, out = adb_shell(f"rm -rf {shq(d)}", timeout=600)
            job_log(job_id, f"   rm -rf {d}: {'OK' if rc == 0 else out}")
    job_log(job_id, f"== 저장 위치: {dest_root}")
    job_finish(job_id)


def full_backup_worker(job_id, include_ab):
    serial = device_serial() or "unknown"
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dest_root = os.path.join(BACKUP_ROOT, serial, "full-" + stamp)
    os.makedirs(dest_root, exist_ok=True)
    job_log(job_id, "== /sdcard 전체 pull 시작 (용량에 따라 오래 걸립니다)")
    rc = run_adb_streaming(job_id, ["pull", "-a", "/sdcard", dest_root])
    job_log(job_id, f"== /sdcard pull {'완료' if rc == 0 else f'실패 (코드 {rc})'}")
    if include_ab:
        ab_path = os.path.join(dest_root, "device-backup.ab")
        job_log(job_id, "== adb backup 시작 — ★폰 화면에서 '내 데이터 백업'을 눌러 승인하세요★")
        rc = run_adb_streaming(job_id, ["backup", "-apk", "-shared", "-all", "-f", ab_path])
        size = os.path.getsize(ab_path) if os.path.exists(ab_path) else 0
        if size > 1024:
            job_log(job_id, f"== adb backup 완료 ({size // (1024 * 1024)} MB)")
        else:
            job_log(job_id, "!! adb backup 결과가 비어 있음 — 폰에서 승인하지 않았거나 미지원 기기")
    job_log(job_id, f"== 저장 위치: {dest_root}")
    job_log(job_id, "== 공장초기화는 폰에서 직접: 설정 > 백업 및 재설정 > 공장 초기화")
    job_finish(job_id)


def pull_files_worker(job_id, paths):
    serial = device_serial() or "unknown"
    dest_root = os.path.join(BACKUP_ROOT, serial, "files")
    os.makedirs(dest_root, exist_ok=True)
    for p in paths:
        job_log(job_id, f"== pull {p}")
        run_adb_streaming(job_id, ["pull", "-a", p, dest_root])
    job_log(job_id, f"== 저장 위치: {dest_root}")
    job_finish(job_id)


# ---------------------------------------------------------------- HTTP 핸들러

class Handler(BaseHTTPRequestHandler):

    def log_message(self, fmt, *args):  # 콘솔 소음 줄이기
        pass

    def send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        return json.loads(self.rfile.read(length))

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(url.query)
        route = url.path

        if route == "/":
            try:
                with open(os.path.join(BASE_DIR, "static", "index.html"), "rb") as f:
                    body = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except FileNotFoundError:
                self.send_json({"error": "static/index.html 없음"}, 500)
        elif route == "/api/device":
            self.send_json(get_device_info())
        elif route == "/api/files":
            path = q.get("path", ["/sdcard"])[0]
            entries, err = list_dir(path)
            if entries is None:
                self.send_json({"error": err}, 400)
            else:
                self.send_json({"path": path, "entries": entries})
        elif route == "/api/storage":
            path = q.get("path", ["/sdcard"])[0]
            self.send_json({"path": path, "rows": du_analyze(path)})
        elif route == "/api/apps":
            apps, err = list_apps(q.get("type", ["user"])[0])
            if apps is None:
                self.send_json({"error": err}, 400)
            else:
                self.send_json({"apps": apps})
        elif route == "/api/app-detail":
            self.send_json(app_detail(q.get("package", [""])[0]))
        elif route == "/api/app-meta":
            self.send_json(fetch_play_meta(q.get("package", [""])[0]))
        elif route == "/api/app-icon":
            data, mime = get_app_icon(q.get("package", [""])[0])
            if data is None:
                self.send_json({"error": "no icon"}, 404)
            else:
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "max-age=86400")
                self.end_headers()
                self.wfile.write(data)
        elif route.startswith("/api/jobs/"):
            job_id = route.rsplit("/", 1)[1]
            with jobs_lock:
                j = jobs.get(job_id)
                self.send_json(dict(j) if j else {"error": "no such job"},
                               200 if j else 404)
        else:
            self.send_json({"error": "not found"}, 404)

    def do_POST(self):
        route = urllib.parse.urlparse(self.path).path
        try:
            body = self.read_body()
        except (ValueError, json.JSONDecodeError):
            self.send_json({"error": "bad json"}, 400)
            return

        if route == "/api/files/delete":
            paths = body.get("paths") or []
            results = []
            for p in paths:
                if not p.startswith("/sdcard") and not p.startswith("/storage"):
                    results.append({"path": p, "ok": False,
                                    "msg": "/sdcard, /storage 밖은 삭제 금지"})
                    continue
                rc, out = adb_shell(f"rm -rf {shq(p)}", timeout=600)
                results.append({"path": p, "ok": rc == 0, "msg": out})
            self.send_json({"results": results})
        elif route == "/api/files/pull":
            paths = body.get("paths") or []
            job_id = new_job("선택 파일 PC로 복사")
            threading.Thread(target=pull_files_worker, args=(job_id, paths),
                             daemon=True).start()
            self.send_json({"job": job_id})
        elif route == "/api/apps/uninstall":
            results = []
            for pkg in body.get("packages") or []:
                rc, out = adb("uninstall", pkg, timeout=120)
                results.append({"package": pkg,
                                "ok": rc == 0 and "Success" in out, "msg": out})
            self.send_json({"results": results})
        elif route == "/api/backup/media":
            dirs = body.get("dirs") or MEDIA_DIRS
            job_id = new_job("사진/동영상 백업")
            threading.Thread(target=media_backup_worker,
                             args=(job_id, dirs, bool(body.get("organize")),
                                   bool(body.get("delete_after"))),
                             daemon=True).start()
            self.send_json({"job": job_id})
        elif route == "/api/backup/full":
            job_id = new_job("전체 백업")
            threading.Thread(target=full_backup_worker,
                             args=(job_id, bool(body.get("include_ab", True))),
                             daemon=True).start()
            self.send_json({"job": job_id})
        else:
            self.send_json({"error": "not found"}, 404)


def main():
    os.makedirs(BACKUP_ROOT, exist_ok=True)
    print(f"adb: {ADB}")
    print(f"백업 저장 위치: {BACKUP_ROOT}")
    print(f"브라우저에서 열기 → http://localhost:{PORT}")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
