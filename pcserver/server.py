# PCの写真・動画をiPhoneのフォトリールで見るための、家の中だけで使う小さなサーバー
#   - フォトリール（docs/index.html）を配る。PCから配るときだけ「PCの写真・動画を見る」「PCの電源を切る」が出る
#   - 設定した場所（ComfyUIの出力・ビデオ・Eドライブなど）のフォルダを1階層ずつ見せる
#   - 写真は縮小したJPEGにして返す。縮小画像は作ったら保存しておき、次から使い回す
#   - 動画はそのまま少しずつ返す（途中から再生できるよう、ファイルの一部分だけ渡す Range に対応）
#   - 大きな動画は HLS（6秒ほどの切れ端に分けて順に渡す、Apple の配信方式）でも配る。長い動画でも止まりにくい。
#     切れ端は ffmpeg で「切り分けるだけ」（画質は変えない）。作った切れ端は保存して使い回し、合計が上限を超えたら古い順に消す
#   - 動画の一覧用に、動画の1コマを静止画（JPEG）にして返す
#   - iPhoneから頼まれたら、PCの電源を切る（1分の猶予つき。取り消しもできる）
#   - iPhoneから送られた写真・動画を、PCの「ピクチャ\フォトリール\<フォルダ名>」に保存する（スマホの容量を空けるため）
#     保存したものは、最初の画面の「スマホから送った写真」から見られる。中の写真は別のフォルダへ移すこともできる
#     iPhoneの「ショートカット」からも、フォーム形式（フォルダ名と写真をまとめて1回で）で送れる
# 写真・動画や電源の操作は、URLに付けた「鍵」が合っているときだけ受け付ける（同じWi-Fiの他人が使えないように）
#
# 使い方: python server.py            … 起動（設定ファイルが無ければ鍵を作って保存する）
#         python server.py --dry-run  … 電源オフを実際には行わない（試すとき用）
# 見せる場所は %LOCALAPPDATA%\photoreel-pc\config.json の "roots" で、送った写真の保存先は "upload" で変えられる
# （変えたらサーバーを起動し直す）

import email
import email.policy
import filecmp
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import socket
import stat
import subprocess
import sys
import threading
import time
import unicodedata
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from PIL import Image

try:  # 動画を扱う ffmpeg（Python の部品 imageio-ffmpeg に入っているもの）。無ければ HLS と動画の静止画は使わない
    import imageio_ffmpeg
    FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
except Exception:
    FFMPEG = None

try:  # iPhoneの写真の形式（HEIC）も読めるようにする（pillow-heif が入っているときだけ）
    from pillow_heif import register_heif_opener
    register_heif_opener()
    HEIF = (".heic", ".heif")
except ImportError:
    HEIF = ()

HERE = os.path.dirname(os.path.abspath(__file__))
DOCS = os.path.join(os.path.dirname(HERE), "docs")
# 設定・縮小画像・記録の置き場。PCの起動時（ログイン前）に動くと LOCALAPPDATA が無いことがあるので、
# そのときもログイン後と同じ場所（同じ鍵）を使うよう、ユーザーのフォルダから組み立てる
DATA = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local"), "photoreel-pc")
CONFIG = os.path.join(DATA, "config.json")
CACHE = os.path.join(DATA, "cache")
LOG = os.path.join(DATA, "server.log")
IMAGE_EXT = (".png", ".jpg", ".jpeg", ".jfif", ".webp", ".gif", ".bmp") + HEIF
# iPhoneのSafariで再生できる動画の形式（mkv や avi は再生できないので見せない）
VIDEO_TYPES = {".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime"}
SIZES = (300, 2048)  # 縮小画像の大きさ（長い辺のピクセル数）：一覧用 / スライドショー用
SHUTDOWN_SEC = 60
DRY_RUN = "--dry-run" in sys.argv
HIDDEN = stat.FILE_ATTRIBUTE_HIDDEN | stat.FILE_ATTRIBUTE_SYSTEM  # 隠しファイル・システムファイルの印
HLS_MIN = 200 * 1024 * 1024  # これより大きい動画は HLS で配る（小さい動画はそのまま）
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # ffmpeg を動かすときに黒い画面を出さない


def skip_name(name):
    """一覧に出さない名前：ごみ箱など（$で始まる）、Macの圧縮ファイルに入っている管理用のもの（__MACOSX・._で始まる）"""
    return name.startswith(("$", "._")) or name == "__MACOSX"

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
    if not cfg.get("upload"):
        # iPhoneから送られた写真の保存先（この中にフォルダを作って分ける）
        cfg["upload"] = os.path.join(os.path.expanduser("~"), "Pictures", "フォトリール")
    if not cfg.get("hls_dir"):
        cfg["hls_dir"] = os.path.join(DATA, "hls")  # 長い動画の切れ端の置き場
    cfg.setdefault("hls_max_gb", 20)              # 切れ端の合計の上限（GB）。超えたら古い順に消す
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
UPLOAD = os.path.realpath(cfg["upload"])
os.makedirs(UPLOAD, exist_ok=True)
# 最初の画面のいちばん前に「スマホから送った写真」を置く（upload: True の場所にだけ、送る・移すができる）
ROOTS = [{"name": "スマホから送った写真", "path": UPLOAD, "upload": True}] + [
    {"name": r["name"], "path": os.path.realpath(r["path"])} for r in cfg["roots"]
    if os.path.normcase(os.path.realpath(r["path"])) != os.path.normcase(UPLOAD)]
KEY = cfg["key"]
HLS_DIR = cfg["hls_dir"]
HLS_MAX = float(cfg["hls_max_gb"]) * 1e9
UPLOAD_EXT = IMAGE_EXT + tuple(VIDEO_TYPES)  # 送ってよいファイルの種類
_save_lock = threading.Lock()  # 同じ名前のファイルを同時に作らないように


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
    """フォルダの中身：フォルダ（中身が最近変わった順）・動画（名前順）・写真（エクスプローラーの「日付」の古い順）"""
    d = safe_path(root, rel)
    if not d or not os.path.isdir(d):
        return None
    join = lambda n: (rel + "/" if rel else "") + n
    dirs, images, videos = [], [], []
    with os.scandir(d) as it:
        for e in it:
            try:
                st = e.stat()
                if getattr(st, "st_file_attributes", 0) & HIDDEN or skip_name(e.name):
                    continue  # ごみ箱や System Volume Information などは見せない
                if e.is_dir():
                    dirs.append({"name": e.name, "path": join(e.name), "mtime": st.st_mtime})
                elif is_image(e.name):
                    images.append({"path": join(e.name), "date": item_date(e.path, st)})
                elif video_type(e.name):
                    videos.append({"path": join(e.name), "name": e.name, "size": st.st_size,
                                   "hls": bool(FFMPEG) and st.st_size >= HLS_MIN})
            except OSError:
                continue  # 読む権限のないものは飛ばす
    dirs.sort(key=lambda x: x["mtime"], reverse=True)
    for x in dirs:
        del x["mtime"]
    images.sort(key=lambda x: (x.pop("date"), x["path"]))  # 同じ日付なら名前順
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
                    if getattr(e.stat(), "st_file_attributes", 0) & HIDDEN or skip_name(e.name):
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
                    if e.is_dir() and not (getattr(st, "st_file_attributes", 0) & HIDDEN) and not skip_name(e.name):
                        subs.append((st.st_mtime, e.name))
                except OSError:
                    continue
    except OSError:
        return None, None
    for _, name in sorted(subs, reverse=True)[:20]:
        sd, srel = os.path.join(d, name), (rel + "/" if rel else "") + name
        try:
            with os.scandir(sd) as it:
                names = [e.name for e in it if e.is_file() and not skip_name(e.name)]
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


def clean_name(name):
    """フォルダ名・ファイル名として使えない文字（\\ / : * ? " < > |）を取り除く。使えない名前なら空にする"""
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "", name or "").strip().rstrip(". ")
    return "" if not name or name.startswith(".") else name[:100]


def upload_folder(folder):
    """保存先（スマホから送った写真）の中のフォルダ。無ければ作る。folder が空なら保存先そのもの"""
    folder = clean_name(folder)
    d = os.path.join(UPLOAD, folder) if folder else UPLOAD
    os.makedirs(d, exist_ok=True)
    return d, folder


def free_path(d, name):
    """d の中で name を使える名前にする。同じ名前があれば「名前_1.jpg」のように番号を付ける"""
    base, ext = os.path.splitext(name)
    p, n = os.path.join(d, name), 0
    while os.path.exists(p):
        n += 1
        p = os.path.join(d, f"{base}_{n}{ext}")
    return p


def taken_time(path):
    """写真の中に記録された撮影日時（EXIF）を、時刻の数値で返す。記録が無ければ None"""
    try:
        with Image.open(path) as im:
            exif = im.getexif()
        # 0x9003 = 撮影した日時（写真の詳しい情報の中）、0x0132 = 写真の日時（基本の情報の中）
        text = exif.get_ifd(0x8769).get(0x9003) or exif.get(0x0132)
        return time.mktime(time.strptime(str(text).strip("\x00 ")[:19], "%Y:%m:%d %H:%M:%S"))
    except Exception:
        return None


_date_cache = {}  # 写真ごとの「日付」（中身が変わっていなければ、読み直さずに使い回す）


def item_date(path, st):
    """エクスプローラーの「日付」列と同じ日付：撮影日時が記録されていればそれ、
    無ければ「作成日時」と「更新日時」の早いほう（PCにコピーした写真なら、ふつうはコピーした日時）"""
    k = (path, st.st_mtime_ns, st.st_size)
    if k not in _date_cache:
        created = getattr(st, "st_birthtime", st.st_ctime)  # Windowsでは st_ctime が作成日時
        _date_cache[k] = taken_time(path) or min(created, st.st_mtime)
    return _date_cache[k]


MAX_FORM = 512 * 1024 * 1024  # フォーム形式で一度に受け取る量の上限（いったん全部メモリに読むため）
SNIFF_EXT = {"JPEG": ".jpg", "PNG": ".png", "GIF": ".gif", "WEBP": ".webp", "BMP": ".bmp", "HEIF": ".heic"}


def store(d, tmp, name):
    """受け取り終えた一時ファイル tmp を、d の中に name の名前で保存する（失敗したら tmp は呼び出し側が消す）。
    ・名前に写真の拡張子が無いとき（ショートカットから送ると付かないことがある）は、中身から種類を調べて付ける
    ・中身がまったく同じファイルがすでにあれば（送り直したときなど）、保存しない"""
    name = clean_name(os.path.basename((name or "").replace("\\", "/"))) or "photo"
    if not name.lower().endswith(UPLOAD_EXT):
        try:
            with Image.open(tmp) as im:
                ext = SNIFF_EXT.get(im.format, "")
        except Exception:
            ext = ""
        if not ext or ext not in UPLOAD_EXT:
            return {"error": f"この種類のファイルは保存できません: {name}"}
        name = os.path.splitext(name)[0] + ext if os.path.splitext(name)[1].lower() in (".heic", ".heif") else name + ext
    size = os.path.getsize(tmp)
    for e in os.scandir(d):
        if e.is_file() and e.path != tmp and e.stat().st_size == size and filecmp.cmp(tmp, e.path, shallow=False):
            return {"ok": True, "skipped": True, "name": e.name}
    with _save_lock:
        p = free_path(d, name)
        os.replace(tmp, p)  # 全部受け取ってから本当の名前にする（途中で切れたものを写真として見せない）
    return {"ok": True, "name": os.path.basename(p)}


def list_upload_folders():
    """保存先の中のフォルダ名（中身が最近変わった順）"""
    out = []
    with os.scandir(UPLOAD) as it:
        for e in it:
            if e.is_dir() and not e.name.startswith((".", "$")):
                out.append((e.stat().st_mtime, e.name))
    return [n for _, n in sorted(out, reverse=True)]


def video_thumb(root, rel):
    """動画の一覧用の静止画（1秒目のコマを幅300pxのJPEGに）。作ったものは保存して使い回す"""
    p = safe_path(root, rel)
    if not FFMPEG or not p or not os.path.isfile(p) or not video_type(p):
        return None
    st = os.stat(p)
    h = hashlib.sha1(f"{p}|{st.st_mtime_ns}|{st.st_size}|vthumb".encode()).hexdigest()
    cached = os.path.join(CACHE, h[:2], h + ".jpg")
    if not os.path.exists(cached):
        os.makedirs(os.path.dirname(cached), exist_ok=True)
        tmp = cached + f".{threading.get_ident()}.tmp.jpg"
        for t in ("1", "0"):  # 1秒より短い動画は最初のコマで
            subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-ss", t, "-i", p, "-frames:v", "1",
                            "-vf", "scale=300:-2", "-q:v", "4", tmp], capture_output=True, timeout=60, creationflags=NO_WINDOW)
            if os.path.exists(tmp) and os.path.getsize(tmp):
                os.replace(tmp, cached)
                break
        if os.path.exists(tmp):
            os.remove(tmp)
    if not os.path.exists(cached):
        return None
    with open(cached, "rb") as f:
        return f.read()


_hls_jobs = {}  # 切り分け中の動画（id → ffmpeg の処理）
_hls_lock = threading.Lock()


def hls_start(root, rel):
    """動画の切り分けを始める（済んでいれば何もしない）。(id, 状態) を返す。
    状態: ready＝再生を始めてよい / wait＝もう少し待つ / error＝失敗"""
    p = safe_path(root, rel)
    if not FFMPEG or not p or not os.path.isfile(p) or not video_type(p):
        return None, "error"
    st = os.stat(p)
    hid = hashlib.sha1(f"{p}|{st.st_mtime_ns}|{st.st_size}".encode()).hexdigest()[:20]
    d = os.path.join(HLS_DIR, hid)
    with _hls_lock:
        job = _hls_jobs.get(hid)
        # 済んだもの・失敗したもの（"error" の印）は作り直さない（失敗したものは印を消せば作り直す）
        if not job and not os.path.exists(os.path.join(d, "done")) and not os.path.exists(os.path.join(d, "error")):
            # 前回の途中で終わったものは消して作り直す
            if os.path.isdir(d):
                for n in os.listdir(d):
                    os.remove(os.path.join(d, n))
            os.makedirs(d, exist_ok=True)
            job = threading.Thread(target=_hls_make, args=(p, d, hid), daemon=True)
            _hls_jobs[hid] = job
            job.start()
    os.utime(d)  # 最後に使った日時（古い順に消すときの目安）
    if os.path.exists(os.path.join(d, "error")):
        return hid, "error"
    if os.path.exists(os.path.join(d, "done")):
        return hid, "ready"
    # 切れ端が2つ以上できていれば、再生を始められる
    try:
        with open(os.path.join(d, "index.m3u8"), encoding="utf-8") as f:
            ready = sum(1 for line in f if line.startswith("seg")) >= 2
    except OSError:
        ready = False
    return hid, "ready" if ready else "wait"


def _hls_make(src, d, hid):
    """ffmpeg で動画を6秒ほどの切れ端に分ける（映像・音声はそのまま写すだけで、作り直さない）"""
    try:
        probe = subprocess.run([FFMPEG, "-hide_banner", "-i", src], capture_output=True, text=True,
                               encoding="utf-8", errors="replace", creationflags=NO_WINDOW).stderr
        # HEVC（H.265）の映像は、iPhoneが読める印（hvc1）を付ける必要がある
        tag = ["-tag:v", "hvc1"] if re.search(r"Video: hevc", probe) else []
        video = ["-c", "copy", *tag]
        if _bad_timing(src):
            # 時刻が壊れたコマがあると、写すだけでは iPhone が再生できない。映像だけ作り直す（音声は写すだけ）
            video = ["-c:v", "hevc_nvenc", "-preset", "p4", "-rc", "vbr", "-cq", "24", "-b:v", "0",
                     "-maxrate", "20M", "-bufsize", "40M", "-pix_fmt", "yuv420p", "-tag:v", "hvc1",
                     "-force_key_frames", "expr:gte(t,n_forced*6)", "-fps_mode", "passthrough", "-c:a", "copy"]
            log(f"時刻がずれた動画なので映像を作り直します {os.path.basename(src)}")
        cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-i", src,
               "-map", "0:v:0", "-map", "0:a:0?", *video,
               "-f", "hls", "-hls_time", "6", "-hls_playlist_type", "event",
               "-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", "init.mp4",
               "-hls_segment_filename", "seg%05d.m4s", "index.m3u8"]  # 書き出し先は下の cwd（切れ端のフォルダ）
        # ffmpeg は場所を「/」だけで区切るため、「\」まじりの場所を渡すと init.mp4 が別のフォルダに書かれる。
        # 切れ端のフォルダで動かし、名前だけを渡す
        r = subprocess.run(cmd, cwd=d, capture_output=True, text=True, encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
        if r.returncode != 0 and "hevc_nvenc" in cmd:
            # NVIDIA の GPU が使えないときは、CPU（x264）で作り直す
            for n in os.listdir(d):
                os.remove(os.path.join(d, n))
            i = cmd.index("hevc_nvenc")
            cmd[i:i + 17] = ["libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p"]
            r = subprocess.run(cmd, cwd=d, capture_output=True, text=True, encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
        if r.returncode != 0:
            raise RuntimeError(r.stderr[-300:])
        open(os.path.join(d, "done"), "w").close()
        log(f"動画を切り分けました {os.path.basename(src)}")
    except Exception as e:
        open(os.path.join(d, "error"), "w").close()
        log(f"動画の切り分けに失敗 {os.path.basename(src)}: {e!r}")
    finally:
        with _hls_lock:
            _hls_jobs.pop(hid, None)
        hls_cleanup()


def _bad_timing(src):
    """最初のコマで「並べる順の時刻」と「表示する時刻」が2秒以上ずれていれば True。
    途中に時刻の壊れたコマがあると、ffmpeg がそれに合わせて全部のコマをずらすため、こうなる"""
    try:
        r = subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-copyts", "-i", src, "-map", "0:v:0",
                            "-c", "copy", "-frames:v", "1", "-f", "framemd5", "-"],
                           capture_output=True, text=True, timeout=60, creationflags=NO_WINDOW)
        tb = re.search(r"^#tb 0: (\d+)/(\d+)", r.stdout, re.M)
        row = next(l for l in r.stdout.splitlines() if l and not l.startswith("#"))
        dts, pts = (int(x) for x in row.split(",")[1:3])
        return (pts - dts) * int(tb.group(1)) / int(tb.group(2)) > 2
    except Exception:
        return False


def hls_cleanup():
    """切れ端の合計が上限を超えていたら、最後に使ったのが古いものから消す（切り分け中のものは消さない）"""
    try:
        items = []
        for e in os.scandir(HLS_DIR):
            if e.is_dir() and e.name not in _hls_jobs:
                size = sum(f.stat().st_size for f in os.scandir(e.path) if f.is_file())
                items.append((e.stat().st_mtime, size, e.path))
        total = sum(x[1] for x in items)
        for _, size, path in sorted(items):
            if total <= HLS_MAX:
                break
            for f in os.scandir(path):
                os.remove(f.path)
            os.rmdir(path)
            total -= size
    except OSError as e:
        log(f"切れ端の片付けに失敗: {e!r}")


# ===== フォルダの検索 =====
# 見せる場所の中のフォルダを全部たどって、名前の一覧（索引）を作っておく。
# 検索のたびに全部をたどると遅いので、索引から探す。索引が1分より古ければ、裏で作り直す（作り直す間は古い索引で答える）
_dir_index = {"t": 0, "items": [], "building": False}
_dir_lock = threading.Lock()
_dir_ready = threading.Event()  # 最初の索引ができたら立つ


def norm_text(s):
    """比べるための形にそろえる：全角・半角、大文字・小文字、カタカナ・ひらがなの違いをなくす"""
    s = unicodedata.normalize("NFKC", s).casefold()
    return "".join(chr(ord(c) - 0x60) if "ァ" <= c <= "ヶ" else c for c in s)


def _build_dir_index():
    items = []
    roots = {os.path.normcase(r["path"]) for r in ROOTS}
    for ri, r in enumerate(ROOTS):
        stack = [""]
        while stack:
            rel = stack.pop()
            try:
                with os.scandir(os.path.join(r["path"], rel) if rel else r["path"]) as it:
                    for e in it:
                        try:
                            if skip_name(e.name) or not e.is_dir():
                                continue
                            if getattr(e.stat(), "st_file_attributes", 0) & HIDDEN:
                                continue  # ごみ箱や System Volume Information など
                        except OSError:
                            continue
                        if os.path.normcase(e.path) in roots:
                            continue  # 別の場所として見せているフォルダ（ピクチャの中のフォトリールなど）は二重に出さない
                        sub = rel + "/" + e.name if rel else e.name
                        items.append((ri, sub, norm_text(e.name), norm_text(r["name"] + "/" + sub)))
                        stack.append(sub)
            except OSError:
                continue  # 読む権限のないフォルダは飛ばす
    return items


def _refresh_dir_index():
    try:
        items = _build_dir_index()
        with _dir_lock:
            _dir_index.update(items=items, t=time.time())
    except Exception as e:
        log(f"フォルダの索引を作れませんでした: {e!r}")
    finally:
        with _dir_lock:
            _dir_index["building"] = False
        _dir_ready.set()


def refresh_dir_index(max_age=60):
    """索引が max_age 秒より古ければ、裏で作り直しを始める"""
    with _dir_lock:
        if _dir_index["building"] or time.time() - _dir_index["t"] < max_age:
            return
        _dir_index["building"] = True
    threading.Thread(target=_refresh_dir_index, daemon=True).start()


def search_dirs(q, limit=100):
    """名前に q の言葉がすべて入っているフォルダ（場所の名前や上のフォルダの名前に入っていてもよい）。
    フォルダ自身の名前に入っているものを先に、その中では浅い（道のりが短い）ものを先に並べる"""
    words = norm_text(q).split()
    if not words:
        return []
    refresh_dir_index()
    _dir_ready.wait(30)  # 最初の1回だけ、索引ができるのを待つ
    with _dir_lock:
        items = _dir_index["items"]
    hits = [x for x in items if all(w in x[3] for w in words)]
    hits.sort(key=lambda x: (not all(w in x[2] for w in words), x[1].count("/"), len(x[1])))
    out = []
    for ri, sub, _, _ in hits[:limit]:
        parts = sub.split("/")
        out.append({"root": ri, "path": sub, "name": parts[-1],
                    "where": " › ".join([ROOTS[ri]["name"]] + parts[:-1])})  # どこにあるか（例: ComfyUI › 2026）
    return {"dirs": out, "total": len(hits)}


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

    def send_hls(self, path):
        """HLS の目次（index.m3u8）と切れ端を返す。
        目次の中の切れ端の名前には鍵を付け足す（iPhoneは目次に書かれた名前のまま取りに来るため）"""
        parts = path.split("/")  # ["", "hls", id, 名前]
        if len(parts) != 4 or not re.fullmatch(r"[0-9a-f]{20}", parts[2]) or not re.fullmatch(r"[\w.]+", parts[3]):
            return self.send_json({"error": "not found"}, 404)
        f = os.path.join(HLS_DIR, parts[2], parts[3])
        if not os.path.isfile(f):
            return self.send_json({"error": "not found"}, 404)
        if parts[3] == "index.m3u8":
            with open(f, encoding="utf-8") as fp:
                lines = fp.read().splitlines()
            out = []
            for line in lines:
                if line and not line.startswith("#"):
                    line += "?key=" + KEY
                elif line.startswith("#EXT-X-MAP:"):
                    line = line.replace('init.mp4"', 'init.mp4?key=' + KEY + '"')
                out.append(line)
                if line == "#EXTM3U":
                    out.append("#EXT-X-START:TIME-OFFSET=0")  # 切り分け中でも最初から再生する
            return self.send(200, ("\n".join(out) + "\n").encode("utf-8"), "application/vnd.apple.mpegurl")
        ctype = "video/mp4" if parts[3].endswith(".mp4") else "video/iso.segment"
        with open(f, "rb") as fp:
            return self.send(200, fp.read(), ctype, cache=True)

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
                return self.send_json([{"name": r["name"], "ok": os.path.isdir(r["path"]), "upload": r.get("upload", False)}
                                       for r in ROOTS])
            if u.path == "/api/folders":
                return self.send_json({"folders": list_upload_folders(), "exts": UPLOAD_EXT})
            if u.path == "/api/list":
                r = list_dir(arg("root", "0"), arg("dir"))
                return self.send_json(r) if r is not None else self.send_json({"error": "フォルダがありません"}, 404)
            if u.path == "/api/search":
                return self.send_json(search_dirs(arg("q")) or {"dirs": [], "total": 0})
            if u.path == "/api/peek":
                r = peek_dir(arg("root", "0"), arg("dir"))
                return self.send_json(r) if r is not None else self.send_json({"error": "フォルダがありません"}, 404)
            if u.path == "/img":
                size = int(arg("w", "300"))
                size = min(SIZES, key=lambda s: abs(s - size))  # 決まった大きさだけ作る（保存する種類を増やさない）
                data = thumb_bytes(arg("root", "0"), arg("p"), size)
                return self.send(200, data, "image/jpeg", cache=True) if data else self.send_json({"error": "写真がありません"}, 404)
            if u.path == "/vthumb":
                data = video_thumb(arg("root", "0"), arg("p"))
                return self.send(200, data, "image/jpeg", cache=True) if data else self.send_json({"error": "作れません"}, 404)
            if u.path == "/api/hls":
                hid, state = hls_start(arg("root", "0"), arg("p"))
                return self.send_json({"state": state, "url": f"/hls/{hid}/index.m3u8" if hid else None})
            if u.path.startswith("/hls/"):
                return self.send_hls(u.path)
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

    def read_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def do_POST(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        arg = lambda name, default="": q.get(name, [default])[0]
        if not self.authorized(q):
            return self.send_json({"error": "鍵が違います"}, 403)
        try:
            if u.path == "/api/upload":
                if self.headers.get("Content-Type", "").startswith("multipart/form-data"):
                    return self.receive_form(arg("folder"))  # iPhoneの「ショートカット」から
                return self.receive_upload(arg("folder"), arg("name"))
            if u.path == "/api/move":
                return self.move_files(self.read_json())
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return  # iPhone側で送るのをやめた
        except Exception as e:
            log(f"エラー {u.path}: {e!r}")
            return self.send_json({"error": str(e)}, 500)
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

    def receive_upload(self, folder, name):
        """フォトリールのページから送られた1ファイル（中身そのものが本文）を、保存先のフォルダに元の名前のまま保存する"""
        size = int(self.headers.get("Content-Length") or -1)
        if size < 0:
            return self.send_json({"error": "大きさがわかりません"}, 411)
        d, folder = upload_folder(folder)
        tmp, left = os.path.join(d, secrets.token_hex(8) + ".part"), size  # .part = 受け取り中（写真としては見せない）
        try:
            with open(tmp, "wb") as f:
                while left > 0:
                    chunk = self.rfile.read(min(1 << 20, left))
                    if not chunk:
                        raise ConnectionAbortedError("途中で切れました")
                    f.write(chunk)
                    left -= len(chunk)
            r = store(d, tmp, name)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
        return self.send_json({**r, "folder": folder}, 415 if "error" in r else 200)

    def receive_form(self, folder):
        """iPhoneの「ショートカット」から、フォーム形式で送られた写真を保存する。
        フォームの項目: folder（フォルダ名。URLの ?folder= でもよい）、file（写真。いくつでも）"""
        size = int(self.headers.get("Content-Length") or -1)
        if size < 0:
            return self.send_json({"error": "大きさがわかりません"}, 411)
        if size > MAX_FORM:
            self.rfile.read(size)
            return self.send_json({"error": "一度に送る量が多すぎます"}, 413)
        body = self.rfile.read(size)
        # メールと同じ「部品に分かれた形式」なので、メール用の部品で読み解く
        head = b"Content-Type: " + self.headers["Content-Type"].encode() + b"\r\n\r\n"
        msg = email.message_from_bytes(head + body, policy=email.policy.HTTP)
        files = []
        for part in msg.iter_parts():
            field = part.get_param("name", header="content-disposition") or ""
            data = part.get_payload(decode=True) or b""
            if part.get_filename() is not None or field == "file":
                files.append((part.get_filename() or field, data))
            elif field == "folder":
                folder = data.decode("utf-8", "replace").strip()
        if not files:
            return self.send_json({"error": "写真が入っていません"}, 400)
        d, folder = upload_folder(clean_name(folder) or time.strftime("%Y-%m-%d"))  # 名前が無ければ今日の日付
        saved, skipped, errors = [], 0, []
        for name, data in files:
            tmp = os.path.join(d, secrets.token_hex(8) + ".part")
            try:
                with open(tmp, "wb") as f:
                    f.write(data)
                r = store(d, tmp, name)
            finally:
                if os.path.exists(tmp):
                    os.remove(tmp)
            if "error" in r:
                errors.append(r["error"])
            elif r.get("skipped"):
                skipped += 1
            else:
                saved.append(r["name"])
        log(f"ショートカットから受信 {folder}: 保存 {len(saved)}・済み {skipped}・失敗 {len(errors)}")
        return self.send_json({"ok": not errors, "folder": folder, "saved": saved, "skipped": skipped, "errors": errors},
                              200 if not errors else 415)

    def move_files(self, body):
        """保存先の中の写真・動画を、別のフォルダ（無ければ作る）へ移す"""
        to = clean_name(body.get("to"))
        if not to:
            return self.send_json({"error": "フォルダ名が使えません"}, 400)
        d, _ = upload_folder(to)
        moved = 0
        for rel in body.get("files", []):
            src = safe_path(0, rel)  # 0 番目 = 保存先。その外のファイルは動かさない
            if not src or not os.path.isfile(src) or os.path.normcase(os.path.dirname(src)) == os.path.normcase(d):
                continue
            with _save_lock:
                dst = free_path(d, os.path.basename(src))
                os.rename(src, dst)
            moved += 1
        log(f"移動 {moved}件 → {to}")
        return self.send_json({"ok": True, "moved": moved, "to": to})

def main():
    port = int(cfg["port"])
    url = f"http://{lan_ip()}:{port}/?key={KEY}"
    # iPhoneで開くURLをファイルにも書いておく（IPアドレスが変わったときに確かめられるように）
    with open(os.path.join(DATA, "url.txt"), "w", encoding="utf-8") as f:
        f.write(url + "\n")
    places = "、".join(f"{r['name']}={r['path']}" for r in ROOTS)
    log(f"起動 {url}  見せる場所: {places}" + ("  （電源オフは試しモード）" if DRY_RUN else ""))
    print("iPhoneのSafariでこのURLを開いてください:\n  " + url, flush=True)
    refresh_dir_index()  # フォルダの検索に使う索引を、先に作っておく
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
