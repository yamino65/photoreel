# PCの写真・動画をiPhoneのフォトリールで見るための、家の中だけで使う小さなサーバー
#   - フォトリール（docs/index.html）を配る。PCから配るときだけ「PCの写真・動画を見る」「PCの電源を切る」が出る
#   - 設定した場所（ComfyUIの出力・ビデオ・Eドライブなど）のフォルダを1階層ずつ見せる
#   - 写真は縮小したJPEGにして返す。縮小画像は作ったら保存しておき、次から使い回す
#   - 動画はそのまま少しずつ返す（途中から再生できるよう、ファイルの一部分だけ渡す Range に対応）
#   - iPhoneから頼まれたら、PCの電源を切る（1分の猶予つき。取り消しもできる）
# 写真・動画や電源の操作は、URLに付けた「鍵」が合っているときだけ受け付ける（同じWi-Fiの他人が使えないように）
#
# 使い方: python server.py            … 起動（設定ファイルが無ければ鍵を作って保存する）
#         python server.py --dry-run  … 電源オフを実際には行わない（試すとき用）
# 見せる場所は %LOCALAPPDATA%\photoreel-pc\config.json の "roots" で変えられる（変えたらサーバーを起動し直す）

import hashlib
import hmac
import io
import json
import os
import secrets
import socket
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
DOCS = os.path.join(os.path.dirname(HERE), "docs")
# 設定・縮小画像・記録の置き場。PCの起動時（ログイン前）に動くと LOCALAPPDATA が無いことがあるので、
# そのときもログイン後と同じ場所（同じ鍵）を使うよう、ユーザーのフォルダから組み立てる
DATA = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local"), "photoreel-pc")
CONFIG = os.path.join(DATA, "config.json")
CACHE = os.path.join(DATA, "cache")
LOG = os.path.join(DATA, "server.log")
IMAGE_EXT = (".png", ".jpg", ".jpeg", ".jfif", ".webp", ".gif", ".bmp")
# iPhoneのSafariで再生できる動画の形式（mkv や avi は再生できないので見せない）
VIDEO_TYPES = {".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime"}
SIZES = (300, 2048)  # 縮小画像の大きさ（長い辺のピクセル数）：一覧用 / スライドショー用
SHUTDOWN_SEC = 60
DRY_RUN = "--dry-run" in sys.argv
HIDDEN = stat.FILE_ATTRIBUTE_HIDDEN | stat.FILE_ATTRIBUTE_SYSTEM  # 隠しファイル・システムファイルの印

os.makedirs(CACHE, exist_ok=True)
_log_lock = threading.Lock()


def log(msg):
    with _log_lock, open(LOG, "a", encoding="utf-8") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")


def load_config():
    """設定を読む。初回は鍵（合言葉）をランダムに作って保存する"""
    cfg = {"port": 8800}
    if os.path.exists(CONFIG):
        with open(CONFIG, encoding="utf-8") as f:
            cfg.update(json.load(f))
    if "roots" not in cfg:
        # 見せる場所（最初の画面に並ぶ順）。以前の設定の "root"（1か所だけ）からも引き継ぐ
        cfg["roots"] = [
            {"name": "ComfyUI", "path": cfg.pop("root", r"C:\ComfyUI\output")},
            {"name": "ビデオ", "path": os.path.join(os.path.expanduser("~"), "Videos")},
            {"name": "Eドライブ", "path": "E:\\"},
        ]
    if not cfg.get("key"):
        cfg["key"] = secrets.token_urlsafe(12)
    with open(CONFIG, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    return cfg


def lan_ip():
    """家のWi-Fi（LAN）でのこのPCのIPアドレスを調べる（実際には何も送信しない）"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.168.0.1", 9))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


cfg = load_config()
ROOTS = [{"name": r["name"], "path": os.path.realpath(r["path"])} for r in cfg["roots"]]
KEY = cfg["key"]


def safe_path(root, rel):
    """root 番目の場所の中だけを指すパスにする。外を指すパス（../ など）は受け付けない"""
    try:
        base = ROOTS[int(root)]["path"]
        p = os.path.realpath(os.path.join(base, rel or ""))
        if os.path.normcase(os.path.commonpath([p, base])) != os.path.normcase(base):
            return None
        return p
    except (ValueError, IndexError):
        return None  # 番号がおかしい・別のドライブを指している


def is_image(name):
    return name.lower().endswith(IMAGE_EXT)


def video_type(name):
    return VIDEO_TYPES.get(os.path.splitext(name)[1].lower())


def list_dir(root, rel):
    """フォルダの中身：フォルダ（中身が最近変わった順）・動画・写真（名前順）"""
    d = safe_path(root, rel)
    if not d or not os.path.isdir(d):
        return None
    join = lambda n: (rel + "/" if rel else "") + n
    dirs, images, videos = [], [], []
    with os.scandir(d) as it:
        for e in it:
            try:
                st = e.stat()
                if getattr(st, "st_file_attributes", 0) & HIDDEN or e.name.startswith("$"):
                    continue  # ごみ箱や System Volume Information などは見せない
                if e.is_dir():
                    dirs.append({"name": e.name, "path": join(e.name), "mtime": st.st_mtime})
                elif is_image(e.name):
                    images.append({"path": join(e.name)})
                elif video_type(e.name):
                    videos.append({"path": join(e.name), "name": e.name, "size": st.st_size})
            except OSError:
                continue  # 読む権限のないものは飛ばす
    dirs.sort(key=lambda x: x["mtime"], reverse=True)
    for x in dirs:
        del x["mtime"]
    images.sort(key=lambda x: x["path"])
    videos.sort(key=lambda x: x["path"])
    return {"dirs": dirs, "images": images, "videos": videos}


def peek_dir(root, rel):
    """アルバム表示用：フォルダの表紙（名前順で先頭の写真。写真が無ければ先頭の動画）と、写真・動画の数"""
    d = safe_path(root, rel)
    if not d or not os.path.isdir(d):
        return None
    join = lambda n: (rel + "/" if rel else "") + n
    images, videos, dirs = [], [], 0
    try:
        with os.scandir(d) as it:
            for e in it:
                try:
                    if getattr(e.stat(), "st_file_attributes", 0) & HIDDEN or e.name.startswith("$"):
                        continue
                    if e.is_dir():
                        dirs += 1
                    elif is_image(e.name):
                        images.append(e.name)
                    elif video_type(e.name):
                        videos.append(e.name)
                except OSError:
                    continue
    except OSError:
        pass  # 読む権限のないフォルダは「空」として扱う
    cover, kind = None, None
    if images:
        cover, kind = join(min(images)), "image"
    elif videos:
        cover, kind = join(min(videos)), "video"
    elif dirs:
        cover, kind = deep_cover(d, rel, 2)  # 中にフォルダしか無いときは、その中から表紙を探す
    return {"cover": cover, "kind": kind, "images": len(images), "videos": len(videos), "dirs": dirs}


def deep_cover(d, rel, depth):
    """フォルダの中のフォルダ（中身が最近変わった順に最大20個、depth 階層まで）から、最初に見つかった写真か動画を返す"""
    if depth <= 0:
        return None, None
    subs = []
    try:
        with os.scandir(d) as it:
            for e in it:
                try:
                    st = e.stat()
                    if e.is_dir() and not (getattr(st, "st_file_attributes", 0) & HIDDEN) and not e.name.startswith("$"):
                        subs.append((st.st_mtime, e.name))
                except OSError:
                    continue
    except OSError:
        return None, None
    for _, name in sorted(subs, reverse=True)[:20]:
        sd, srel = os.path.join(d, name), (rel + "/" if rel else "") + name
        try:
            with os.scandir(sd) as it:
                names = [e.name for e in it if e.is_file()]
        except OSError:
            continue
        imgs = [n for n in names if is_image(n)]
        if imgs:
            return srel + "/" + min(imgs), "image"
        vids = [n for n in names if video_type(n)]
        if vids:
            return srel + "/" + min(vids), "video"
        found = deep_cover(sd, srel, depth - 1)
        if found[0]:
            return found
    return None, None


def thumb_bytes(root, rel, size):
    """縮小したJPEGを返す。一度作ったものは保存しておき、元の写真が変わっていなければ使い回す"""
    p = safe_path(root, rel)
    if not p or not os.path.isfile(p) or not is_image(p):
        return None
    st = os.stat(p)
    h = hashlib.sha1(f"{p}|{st.st_mtime_ns}|{st.st_size}|{size}".encode()).hexdigest()
    cached = os.path.join(CACHE, h[:2], h + ".jpg")
    if os.path.exists(cached):
        with open(cached, "rb") as f:
            return f.read()
    with Image.open(p) as im:
        im.thumbnail((size, size), Image.LANCZOS)
        if im.mode != "RGB":
            im = im.convert("RGB")  # 透明部分などがあるPNGもJPEGにできるように
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=85 if size <= 300 else 90)
    data = buf.getvalue()
    os.makedirs(os.path.dirname(cached), exist_ok=True)
    tmp = cached + f".{threading.get_ident()}.tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, cached)  # 書きかけのファイルを読まれないように、書き終えてから名前を変える
    return data


def page_bytes(name):
    """フォトリールのページ。PCから配る印を付け、ホーム画面に追加したとき鍵付きのURLで開くよう manifest を外す"""
    with open(os.path.join(DOCS, name), encoding="utf-8") as f:
        html = f.read()
    html = html.replace('<link rel="manifest" href="manifest.webmanifest">', "")
    html = html.replace("<head>", "<head>\n<script>window.PHOTOREEL_PC = true;</script>", 1)
    return html.encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # 1本のつながりで何枚も受け渡す（サムネイルをたくさん読むときに速い）

    def log_message(self, fmt, *args):  # 1リクエストごとの記録は残さない（記録ファイルが膨らむので）
        pass

    def send(self, code, body, ctype, cache=False):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "private, max-age=86400" if cache else "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, obj, code=200):
        self.send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def send_video(self, path, ctype):
        """動画ファイルを返す。iPhoneは「何バイト目から何バイト目まで」と範囲を指定して少しずつ取りに来る"""
        size = os.path.getsize(path)
        start, end, code = 0, size - 1, 200
        rng = self.headers.get("Range", "")
        if rng.startswith("bytes="):
            s, _, e = rng[6:].split(",")[0].strip().partition("-")
            if s:
                start, end = int(s), int(e) if e else size - 1
            else:  # 「最後の◯バイト」という指定
                start = max(0, size - int(e))
            end = min(end, size - 1)
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            code = 206
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Cache-Control", "private, max-age=86400")
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = f.read(min(1 << 20, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)

    def authorized(self, q):
        return hmac.compare_digest(q.get("key", [""])[0].encode(), KEY.encode())

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        arg = lambda name, default="": q.get(name, [default])[0]
        try:
            # ページやアイコン（秘密の情報は入っていないので鍵なしで配る）
            if u.path in ("/", "/index.html"):
                return self.send(200, page_bytes("index.html"), "text/html; charset=utf-8")
            if u.path in ("/icon-180.png", "/icon-512.png"):
                with open(os.path.join(DOCS, u.path[1:]), "rb") as f:
                    return self.send(200, f.read(), "image/png", cache=True)
            if u.path == "/api/ping":
                return self.send_json({"ok": self.authorized(q)})

            # ここから先は鍵が必要
            if not self.authorized(q):
                return self.send_json({"error": "鍵が違います"}, 403)
            if u.path == "/api/roots":
                return self.send_json([{"name": r["name"], "ok": os.path.isdir(r["path"])} for r in ROOTS])
            if u.path == "/api/list":
                r = list_dir(arg("root", "0"), arg("dir"))
                return self.send_json(r) if r is not None else self.send_json({"error": "フォルダがありません"}, 404)
            if u.path == "/api/peek":
                r = peek_dir(arg("root", "0"), arg("dir"))
                return self.send_json(r) if r is not None else self.send_json({"error": "フォルダがありません"}, 404)
            if u.path == "/img":
                size = int(arg("w", "300"))
                size = min(SIZES, key=lambda s: abs(s - size))  # 決まった大きさだけ作る（保存する種類を増やさない）
                data = thumb_bytes(arg("root", "0"), arg("p"), size)
                return self.send(200, data, "image/jpeg", cache=True) if data else self.send_json({"error": "写真がありません"}, 404)
            if u.path == "/video":
                p = safe_path(arg("root", "0"), arg("p"))
                ctype = p and video_type(p)
                if not ctype or not os.path.isfile(p):
                    return self.send_json({"error": "動画がありません"}, 404)
                return self.send_video(p, ctype)
            self.send_json({"error": "not found"}, 404)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass  # iPhone側で読み込みをやめた（動画の先読みを打ち切ったときなど）
        except Exception as e:
            log(f"エラー {u.path}: {e!r}")
            try:
                self.send_json({"error": str(e)}, 500)
            except Exception:
                pass

    def do_POST(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if not self.authorized(q):
            return self.send_json({"error": "鍵が違います"}, 403)
        if u.path == "/api/shutdown":
            cmd = ["shutdown", "/s", "/t", str(SHUTDOWN_SEC), "/c", "iPhoneのフォトリールから電源オフが指示されました"]
        elif u.path == "/api/shutdown/cancel":
            cmd = ["shutdown", "/a"]
        else:
            return self.send_json({"error": "not found"}, 404)
        log(("（試し）" if DRY_RUN else "") + " ".join(cmd[:4]) + f"  from {self.client_address[0]}")
        if DRY_RUN:
            return self.send_json({"ok": True, "seconds": SHUTDOWN_SEC, "dryRun": True})
        r = subprocess.run(cmd, capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        # 取り消すものが無いときの shutdown /a の失敗は、取り消し済みとして扱う
        ok = r.returncode == 0 or u.path.endswith("/cancel")
        self.send_json({"ok": ok, "seconds": SHUTDOWN_SEC}, 200 if ok else 500)


def main():
    port = int(cfg["port"])
    url = f"http://{lan_ip()}:{port}/?key={KEY}"
    # iPhoneで開くURLをファイルにも書いておく（IPアドレスが変わったときに確かめられるように）
    with open(os.path.join(DATA, "url.txt"), "w", encoding="utf-8") as f:
        f.write(url + "\n")
    places = "、".join(f"{r['name']}={r['path']}" for r in ROOTS)
    log(f"起動 {url}  見せる場所: {places}" + ("  （電源オフは試しモード）" if DRY_RUN else ""))
    print("iPhoneのSafariでこのURLを開いてください:\n  " + url, flush=True)
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
