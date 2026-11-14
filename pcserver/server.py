# PCの写真をiPhoneのフォトリールで見るための、家の中だけで使う小さなサーバー
#   - フォトリール（docs/index.html）を配る。PCから配るときだけ「PCの写真から選ぶ」「PCの電源を切る」が出る
#   - 写真フォルダの一覧と、縮小した画像（JPEG）を返す。縮小画像は作ったら保存しておき、次から使い回す
#   - iPhoneから頼まれたら、PCの電源を切る（1分の猶予つき。取り消しもできる）
# 写真や電源の操作は、URLに付けた「鍵」が合っているときだけ受け付ける（同じWi-Fiの他人が使えないように）
#
# 使い方: python server.py            … 起動（設定ファイルが無ければ鍵を作って保存する）
#         python server.py --dry-run  … 電源オフを実際には行わない（試すとき用）

import hashlib
import hmac
import io
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
DOCS = os.path.join(os.path.dirname(HERE), "docs")
DATA = os.path.join(os.environ.get("LOCALAPPDATA", HERE), "photoreel-pc")  # 設定・縮小画像・記録の置き場
CONFIG = os.path.join(DATA, "config.json")
CACHE = os.path.join(DATA, "cache")
LOG = os.path.join(DATA, "server.log")
IMAGE_EXT = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")
SIZES = (300, 2048)  # 縮小画像の大きさ（長い辺のピクセル数）：一覧用 / スライドショー用
SHUTDOWN_SEC = 60
DRY_RUN = "--dry-run" in sys.argv

os.makedirs(CACHE, exist_ok=True)
_log_lock = threading.Lock()


def log(msg):
    with _log_lock, open(LOG, "a", encoding="utf-8") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")


def load_config():
    """設定を読む。初回は鍵（合言葉）をランダムに作って保存する"""
    cfg = {"root": r"C:\ComfyUI\output", "port": 8800}
    if os.path.exists(CONFIG):
        with open(CONFIG, encoding="utf-8") as f:
            cfg.update(json.load(f))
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
ROOT = os.path.realpath(cfg["root"])
KEY = cfg["key"]


def safe_path(rel):
    """写真フォルダの外を指すパス（../ など）を受け付けない"""
    p = os.path.realpath(os.path.join(ROOT, rel or ""))
    if p != ROOT and not p.startswith(ROOT + os.sep):
        return None
    return p


def is_image(name):
    return name.lower().endswith(IMAGE_EXT)


def list_folders():
    """写真が入っているフォルダの一覧（写真が最近増えたものが先）。表紙には最後の写真を使う"""
    out = []
    for dirpath, dirnames, filenames in os.walk(ROOT):
        imgs = sorted(f for f in filenames if is_image(f))
        if imgs:
            rel = os.path.relpath(dirpath, ROOT)
            rel = "" if rel == "." else rel.replace(os.sep, "/")
            # フォルダの更新時刻は、中のファイルが増えたり消えたりすると新しくなる
            out.append({"path": rel, "count": len(imgs), "cover": (rel + "/" if rel else "") + imgs[-1],
                        "mtime": os.stat(dirpath).st_mtime})
    out.sort(key=lambda x: x["mtime"], reverse=True)
    for x in out:
        del x["mtime"]
    return out


def list_images(rel):
    d = safe_path(rel)
    if not d or not os.path.isdir(d):
        return None
    names = sorted(f for f in os.listdir(d) if is_image(f))
    return [{"path": (rel + "/" if rel else "") + n} for n in names]


def thumb_bytes(rel, size):
    """縮小したJPEGを返す。一度作ったものは保存しておき、元の写真が変わっていなければ使い回す"""
    p = safe_path(rel)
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

    def authorized(self, q):
        return hmac.compare_digest(q.get("key", [""])[0].encode(), KEY.encode())

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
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
            if u.path == "/api/folders":
                return self.send_json(list_folders())
            if u.path == "/api/images":
                r = list_images(q.get("dir", [""])[0])
                return self.send_json(r) if r is not None else self.send_json({"error": "フォルダがありません"}, 404)
            if u.path == "/img":
                size = int(q.get("w", ["300"])[0])
                size = min(SIZES, key=lambda s: abs(s - size))  # 決まった大きさだけ作る（保存する種類を増やさない）
                data = thumb_bytes(q.get("p", [""])[0], size)
                return self.send(200, data, "image/jpeg", cache=True) if data else self.send_json({"error": "写真がありません"}, 404)
            self.send_json({"error": "not found"}, 404)
        except (BrokenPipeError, ConnectionResetError):
            pass  # iPhone側で読み込みをやめた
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
    log(f"起動 {url}  写真フォルダ: {ROOT}" + ("  （電源オフは試しモード）" if DRY_RUN else ""))
    print("iPhoneのSafariでこのURLを開いてください:\n  " + url, flush=True)
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
