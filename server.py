#!/usr/bin/env python3
"""画像仕分けビューア（ローカル専用）

使い方:  python3 server.py  → ブラウザで http://127.0.0.1:8765 を開く
- 対象はピクチャフォルダ配下だけ。外のファイルには触らない。
- 削除は「ゴミ箱へ移動」だけ。完全削除はしない。
- すべての操作は actions.log に記録され、Z キーで1つずつ取り消せる。
"""
import hashlib
import json
import mimetypes
import os
import re
import shutil
import sys
import time
import urllib.parse
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.realpath(os.path.expanduser(sys.argv[1] if len(sys.argv) > 1 else "~/Pictures"))
TRASH = os.path.expanduser("~/.Trash")
HERE = os.path.dirname(os.path.abspath(__file__))
LOG = os.environ.get("SORTER_LOG") or os.path.join(HERE, "actions.log")
PORT = int(os.environ.get("SORTER_PORT", 8765))
EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".avif", ".bmp", ".heic", ".tif", ".tiff"}
VEXT = {".mp4", ".m4v", ".mov", ".webm", ".mkv", ".avi", ".wmv", ".flv", ".mpg", ".mpeg", ".3gp"}
MEDIA = EXT | VEXT  # 一覧・移動・重複チェックは動画も対象。似てる画像は画像だけ
for _t, _e in (("video/mp4", ".m4v"), ("video/x-matroska", ".mkv"), ("video/webm", ".webm"), ("video/x-msvideo", ".avi")):
    mimetypes.add_type(_t, _e)

undo_stack = []  # [(kind, src, dst)]

# ---- お気に入り = Finder の「タグ」 ----
# ファイル自体に付くので、移動・名前変更しても消えず、Finder のサイドバーからも一覧できる。
import ctypes
import plistlib

FAV_TAG = os.environ.get("SORTER_FAV_TAG", "お気に入り")
FAV_COLOR = 5  # Finder のタグ色: 1灰 2緑 3紫 4青 5黄 6赤 7橙
TAG_ATTR = b"com.apple.metadata:_kMDItemUserTags"
_libc = ctypes.CDLL(None, use_errno=True)
_libc.getxattr.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.c_int]
_libc.getxattr.restype = ctypes.c_ssize_t
_libc.setxattr.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.c_int]
_libc.removexattr.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]


def get_tags(path):
    p = os.fsencode(path)
    n = _libc.getxattr(p, TAG_ATTR, None, 0, 0, 0)
    if n <= 0:
        return []
    buf = ctypes.create_string_buffer(n)
    if _libc.getxattr(p, TAG_ATTR, buf, n, 0, 0) <= 0:
        return []
    try:
        return list(plistlib.loads(buf.raw))
    except Exception:
        return []


def set_tags(path, tags):
    p = os.fsencode(path)
    if not tags:
        _libc.removexattr(p, TAG_ATTR, 0)
        return
    data = plistlib.dumps(tags, fmt=plistlib.FMT_BINARY)
    if _libc.setxattr(p, TAG_ATTR, data, len(data), 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "タグを書き込めなかった")


def is_fav(path):
    return any(t.split("\n")[0] == FAV_TAG for t in get_tags(path))


def set_fav(path, on):
    tags = [t for t in get_tags(path) if t.split("\n")[0] != FAV_TAG]  # 他のタグはそのまま残す
    if on:
        tags.append(f"{FAV_TAG}\n{FAV_COLOR}")
    set_tags(path, tags)


def list_favs():
    out = []
    for r, ds, fs in os.walk(ROOT):
        ds[:] = sorted(d for d in ds if not is_skipped_dir(os.path.join(r, d)))
        for f in fs:
            p = os.path.join(r, f)
            if os.path.splitext(f)[1].lower() in MEDIA and not f.startswith(".") and is_fav(p):
                st = os.stat(p)
                out.append({"path": rel(p), "name": f, "size": st.st_size, "mtime": st.st_mtime,
                            "btime": getattr(st, "st_birthtime", st.st_mtime), "fav": True, "v": ver(st)})
    return out


def ver(st):
    """ファイルの版。中身が変わる（更新・入れ替え）と変わる"""
    return f"{st.st_ino:x}-{st.st_mtime_ns:x}-{st.st_size:x}"


def is_skipped_dir(path):
    """アプリやゲームのフォルダは対象外（中の画像は素材なので触らない）"""
    name = os.path.basename(path)
    if name.startswith(".") or name.endswith((".app", ".photoslibrary", ".photolibrary")):
        return True
    try:
        entries = set(os.listdir(path))
    except OSError:
        return True
    markers = {"index.html", "package.json", "Game.exe", "plugins", "Contents", "www", "project.godot"}
    return bool(entries & markers)


def safe(rel):
    p = os.path.realpath(os.path.join(ROOT, rel))
    if p != ROOT and not p.startswith(ROOT + os.sep):
        raise ValueError("outside root")
    return p


def rel(p):
    r = os.path.relpath(p, ROOT)
    return "" if r == "." else r


def unique_dest(folder, name):
    base, ext = os.path.splitext(name)
    dst = os.path.join(folder, name)
    i = 1
    while os.path.exists(dst):
        dst = os.path.join(folder, f"{base} ({i}){ext}")
        i += 1
    return dst


def log(kind, src, dst):
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps({"t": time.strftime("%Y-%m-%d %H:%M:%S"), "kind": kind, "src": src, "dst": dst}, ensure_ascii=False) + "\n")


def list_folders():
    out = []
    for r, ds, _ in os.walk(ROOT):
        keep = []
        for d in sorted(ds):
            full = os.path.join(r, d)
            if is_skipped_dir(full):
                continue
            keep.append(d)
            out.append(rel(full))
        ds[:] = keep
    return out


def list_images(folder):
    d = safe(folder)
    items = []
    for name in os.listdir(d):
        p = os.path.join(d, name)
        if os.path.isfile(p) and os.path.splitext(name)[1].lower() in MEDIA and not name.startswith("."):
            st = os.stat(p)
            items.append({"path": rel(p), "name": name, "size": st.st_size, "mtime": st.st_mtime,
                          "btime": getattr(st, "st_birthtime", st.st_mtime), "fav": is_fav(p), "v": ver(st)})
    items.sort(key=lambda x: natural_key(x["name"]))
    return items


def natural_key(s):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


def find_dupes(folder):
    """中身が完全に同じ画像を探す。サイズが同じものだけハッシュするので速い。"""
    start = safe(folder)
    bysize = defaultdict(list)
    for r, ds, fs in os.walk(start):
        ds[:] = [d for d in ds if not is_skipped_dir(os.path.join(r, d))]
        for f in fs:
            if os.path.splitext(f)[1].lower() in MEDIA and not f.startswith("."):
                p = os.path.join(r, f)
                bysize[os.path.getsize(p)].append(p)
    groups = []
    for size, ps in bysize.items():
        if len(ps) < 2:
            continue
        byhash = defaultdict(list)
        for p in ps:
            h = hashlib.sha256()
            with open(p, "rb") as fh:
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    h.update(chunk)
            byhash[h.hexdigest()].append(p)
        for g in byhash.values():
            if len(g) > 1:
                # 残す候補: フォルダ分け済み(深い階層)のもの → 名前に「コピー」や (1) が無いもの → 古いもの
                def score(p):
                    n = os.path.basename(p)
                    copyish = bool(re.search(r"(コピー|copy|\(\d+\))", n, re.I))
                    return (-p.count(os.sep), copyish, os.path.getmtime(p))
                g.sort(key=score)
                groups.append({"size": size, "keep": rel(g[0]), "copies": [rel(x) for x in g[1:]]})
    groups.sort(key=lambda g: -g["size"] * len(g["copies"]))
    return groups


def apply_renames(pairs):
    """[(src, dst)] を一斉に名前変更。名前の入れ替え（A→B, B→A）でも壊れないよう一度仮名を経由する。"""
    tag = f".sorter-tmp-{os.getpid()}-{int(time.time() * 1000)}"
    temps = []
    for i, (src, dst) in enumerate(pairs):
        tmp = os.path.join(os.path.dirname(src), f"{tag}-{i}")
        os.rename(src, tmp)
        temps.append((tmp, dst))
    for tmp, dst in temps:
        os.rename(tmp, dst)


def rename_batch(paths, prefix, start=1):
    """指定した順番で「prefix_001.jpg」のような連番に名前を付け直す"""
    prefix = re.sub(r'[/\\:]', "_", prefix.strip())
    if not paths:
        raise ValueError("画像が選ばれてないよ")
    srcs = [safe(p) for p in paths]
    folder = os.path.dirname(srcs[0])
    if any(os.path.dirname(s) != folder for s in srcs) or len(set(srcs)) != len(srcs):
        raise ValueError("同じフォルダの画像だけ名前を付けられるよ")
    for s in srcs:
        if not os.path.isfile(s):
            raise FileNotFoundError(rel(s))
    digits = max(3, len(str(start + len(srcs) - 1)))
    pairs = []
    for i, s in enumerate(srcs):
        ext = os.path.splitext(s)[1].lower()
        num = str(start + i).zfill(digits)
        name = f"{prefix}_{num}{ext}" if prefix else f"{num}{ext}"
        pairs.append((s, os.path.join(folder, name)))
    batch = {s.lower() for s in srcs}  # macOS は大文字小文字を区別しないので小文字で比較
    clash = [rel(d) for _, d in pairs if os.path.exists(d) and d.lower() not in batch]
    if clash:
        raise ValueError(f"同じ名前のファイルが既にあるよ: {clash[0]}（名前を変えてね）")
    pairs = [(s, d) for s, d in pairs if s != d]
    if pairs:
        apply_renames(pairs)
        undo_stack.append(("rename", pairs, None))
        for s, d in pairs:
            log("rename", s, d)
    return {"ok": True, "count": len(srcs), "changed": len(pairs)}


# ---- 似てる画像（知覚ハッシュ dHash） ----
# 画像を 9x8 の白黒に縮めて「隣より明るいか」の 64bit にする。
# リサイズ・再圧縮・ちょっとした色味の違いなら近い値になる。
# 一度計算した値は .cache/hashes.json に保存して、2回目以降は速くする。
import threading

CACHE = os.environ.get("SORTER_CACHE") or os.path.join(HERE, ".cache", "hashes.json")
MAX_DIST = 12  # これより遠いペアは保存しない
sim_job = {"key": None, "running": False, "done": 0, "total": 0, "pairs": None, "error": None}
sim_lock = threading.Lock()


def dhash(path):
    from PIL import Image  # Pillow が無くても他の機能は動くよう、ここで読み込む
    with Image.open(path) as im:
        w, h = im.size  # 本来の解像度（draft の前に取る）
        im.draft("L", (64, 64))  # JPEG は縮小しながら読み込めるので速い
        g = im.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
        px = g.tobytes()  # 白黒なので 1px = 1byte
    bits = 0
    for row in range(8):
        for col in range(8):
            bits = (bits << 1) | (px[row * 9 + col] > px[row * 9 + col + 1])
    return bits, w, h


def load_cache():
    try:
        with open(CACHE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


cache_lock = threading.Lock()


def hash_paths(paths, progress=None):
    """画像ごとの (path, hash, 幅, 高さ, サイズ) を返す。計算済みはキャッシュから。"""
    with cache_lock:
        cache = load_cache()
    entries, changed = [], False
    for i, p in enumerate(paths):
        if progress:
            progress(i)
        try:
            st = os.stat(p)
        except OSError:
            continue
        c = cache.get(p)
        if c and c[0] == st.st_size and c[1] == st.st_mtime:
            h, w, hh = c[2], c[3], c[4]
        else:
            try:
                h, w, hh = dhash(p)
            except Exception:
                continue  # 読めない形式(HEIC など)は飛ばす
            cache[p] = [st.st_size, st.st_mtime, h, w, hh]
            changed = True
        entries.append((p, h, w, hh, st.st_size))
    if changed:
        with cache_lock:
            merged = load_cache()
            merged.update(cache)
            os.makedirs(os.path.dirname(CACHE), exist_ok=True)
            with open(CACHE, "w", encoding="utf-8") as f:
                json.dump(merged, f)
    return entries


def folder_hashes(folder):
    """「似てる順」用: フォルダ直下（またはお気に入り）の画像のハッシュを16進で返す"""
    try:
        import PIL  # noqa: F401
    except ImportError:
        raise ValueError("似てる順には Pillow が必要だよ。start.command から起動すると自動で入るよ")
    if folder == "__fav__":
        paths = [os.path.join(ROOT, x["path"]) for x in list_favs()]
    else:
        paths = [os.path.join(ROOT, x["path"]) for x in list_images(folder)]
    paths = [p for p in paths if os.path.splitext(p)[1].lower() in EXT]
    return {rel(p): format(h, "016x") for p, h, _, _, _ in hash_paths(paths)}


def run_similar(start, key):
    try:
        paths = []
        for r, ds, fs in os.walk(start):
            ds[:] = [d for d in ds if not is_skipped_dir(os.path.join(r, d))]
            for f in fs:
                if os.path.splitext(f)[1].lower() in EXT and not f.startswith("."):
                    paths.append(os.path.join(r, f))
        sim_job["total"] = len(paths)
        entries = hash_paths(paths, lambda i: sim_job.__setitem__("done", i))
        # 総当たりで比べる（8000枚で数秒〜十数秒）
        pairs = []
        hs = [e[1] for e in entries]
        for i in range(len(entries)):
            hi = hs[i]
            for j in range(i + 1, len(entries)):
                d = (hi ^ hs[j]).bit_count()
                if d <= MAX_DIST:
                    pairs.append((d, i, j))
        pairs.sort()
        out = []
        for d, i, j in pairs:
            a, b = entries[i], entries[j]
            # 解像度が大きい方（同じならファイルが大きい方）を「残す候補」として左に
            if (b[2] * b[3], b[4]) > (a[2] * a[3], a[4]):
                a, b = b, a
            out.append({"dist": d, "keep": rel(a[0]), "path": rel(b[0]), "name": os.path.basename(b[0]),
                        "size": b[4], "keepSize": a[4], "wh": [b[2], b[3]], "keepWh": [a[2], a[3]]})
        sim_job["pairs"] = out
        sim_job["done"] = sim_job["total"]
    except Exception as e:
        sim_job["error"] = str(e)
    finally:
        sim_job["running"] = False


def similar(folder, th, refresh=False):
    start = safe(folder)
    with sim_lock:
        if sim_job["key"] != start or refresh or (sim_job["pairs"] is None and not sim_job["running"]):
            if not sim_job["running"]:
                try:
                    import PIL  # noqa: F401
                except ImportError:
                    return {"status": "error", "error": "似てる画像チェックには Pillow が必要だよ。start.command から起動すると自動で入るよ"}
                sim_job.update(key=start, running=True, done=0, total=0, pairs=None, error=None)
                threading.Thread(target=run_similar, args=(start, start), daemon=True).start()
    if sim_job["error"]:
        return {"status": "error", "error": sim_job["error"]}
    if sim_job["running"] or sim_job["pairs"] is None:
        return {"status": "running", "done": sim_job["done"], "total": sim_job["total"]}
    # 既に消された/動かされたファイルを含むペアは除く
    pairs = [p for p in sim_job["pairs"] if p["dist"] <= th
             and os.path.exists(os.path.join(ROOT, p["path"])) and os.path.exists(os.path.join(ROOT, p["keep"]))]
    return {"status": "done", "pairs": pairs[:3000], "total": len(pairs)}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, p, versioned=False):
        """ファイルを少しずつ送る。動画のシーク（Range）にも対応。
        URL に版(v)が付いていればブラウザに覚えさせて、先読みした画像をそのまま使えるようにする"""
        st = os.stat(p)
        size, etag = st.st_size, f'"{ver(st)}"'
        if self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.end_headers()
            return
        start, end, code = 0, size - 1, 200
        m = re.match(r"bytes=(\d*)-(\d*)$", self.headers.get("Range", ""))
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            code = 206
        self.send_response(code)
        self.send_header("Content-Type", mimetypes.guess_type(p)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", "private, max-age=86400" if versioned else "no-cache")
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        try:
            with open(p, "rb") as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = f.read(min(1 << 20, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass  # 動画を次に切り替えると途中で切られるのは普通

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = dict(urllib.parse.parse_qsl(u.query))
        try:
            if u.path == "/":
                with open(os.path.join(HERE, "index.html"), "rb") as f:
                    return self.send(200, f.read(), "text/html; charset=utf-8")
            if u.path == "/api/folders":
                return self.send(200, {"root": ROOT, "folders": list_folders()})
            if u.path == "/api/images":
                return self.send(200, list_images(q.get("folder", "")))
            if u.path == "/api/favs":
                return self.send(200, list_favs())
            if u.path == "/api/hashes":
                return self.send(200, folder_hashes(q.get("folder", "")))
            if u.path == "/api/similar":
                return self.send(200, similar(q.get("folder", ""), int(q.get("th", 8)), q.get("refresh") == "1"))
            if u.path == "/api/dupes":
                return self.send(200, find_dupes(q.get("folder", "")))
            if u.path == "/img":
                return self.send_file(safe(q["p"]), "v" in q)
        except FileNotFoundError:
            return self.send(404, {"error": "見つからない"})
        except Exception as e:
            return self.send(400, {"error": str(e)})
        self.send(404, {"error": "not found"})

    def do_POST(self):
        # 他サイトからの操作を防ぐ
        origin = self.headers.get("Origin", "")
        if origin and origin not in (f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}"):
            return self.send(403, {"error": "forbidden"})
        n = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(n) or b"{}")
        try:
            if self.path == "/api/trash":
                src = safe(body["path"])
                if not os.path.isfile(src):
                    raise FileNotFoundError(body["path"])
                dst = unique_dest(TRASH, os.path.basename(src))
                shutil.move(src, dst)
                undo_stack.append(("trash", src, dst))
                log("trash", src, dst)
                return self.send(200, {"ok": True})
            if self.path == "/api/move":
                src = safe(body["path"])
                folder = safe(body["folder"])
                if not os.path.isfile(src):
                    raise FileNotFoundError(body["path"])
                if os.path.dirname(src) == folder:
                    return self.send(200, {"ok": True, "same": True})
                os.makedirs(folder, exist_ok=True)
                dst = unique_dest(folder, os.path.basename(src))
                shutil.move(src, dst)
                undo_stack.append(("move", src, dst))
                log("move", src, dst)
                return self.send(200, {"ok": True, "dst": rel(dst)})
            if self.path == "/api/mkdir":
                folder = safe(body["folder"])
                os.makedirs(folder, exist_ok=True)
                return self.send(200, {"ok": True, "folder": rel(folder)})
            if self.path in ("/api/rename_folder", "/api/delete_folder"):
                src = safe(body["folder"])
                if src == ROOT or not os.path.isdir(src):
                    raise ValueError("このフォルダは変更できないよ")
                if self.path == "/api/rename_folder":
                    name = re.sub(r'[/\\:]', "_", body["name"].strip())
                    if not name or name.startswith("."):
                        raise ValueError("フォルダ名が空だよ")
                    dst = os.path.join(os.path.dirname(src), name)
                    if os.path.exists(dst) and dst.lower() != src.lower():
                        raise ValueError(f"「{name}」はもうあるよ")
                    os.rename(src, dst)
                    undo_stack.append(("move", src, dst))
                    log("rename-folder", src, dst)
                    return self.send(200, {"ok": True, "folder": rel(dst)})
                count = sum(len(fs) for _, _, fs in os.walk(src))
                if body.get("confirm_count") != count:  # 確認した時から中身が変わっていたら止める
                    return self.send(200, {"ok": False, "count": count})
                dst = unique_dest(TRASH, os.path.basename(src))
                shutil.move(src, dst)
                undo_stack.append(("trash", src, dst))
                log("trash-folder", src, dst)
                return self.send(200, {"ok": True, "count": count})
            if self.path == "/api/fav":
                p = safe(body["path"])
                if not os.path.isfile(p):
                    raise FileNotFoundError(body["path"])
                set_fav(p, bool(body["on"]))
                log("fav-on" if body["on"] else "fav-off", p, "")
                return self.send(200, {"ok": True, "fav": is_fav(p)})
            if self.path == "/api/rename_batch":
                return self.send(200, rename_batch(body["paths"], body["prefix"], int(body.get("start", 1))))
            if self.path == "/api/undo":
                if not undo_stack:
                    return self.send(200, {"ok": False, "msg": "取り消せる操作はないよ"})
                if undo_stack[-1][0] == "rename":
                    _, pairs, _ = undo_stack.pop()
                    apply_renames([(dst, src) for src, dst in pairs])
                    log("undo-rename", len(pairs), "")
                    return self.send(200, {"ok": True, "path": rel(pairs[0][0]), "kind": "rename"})
                kind, src, dst = undo_stack.pop()
                if os.path.exists(src):
                    return self.send(200, {"ok": False, "msg": "元の場所に同名ファイルがあるので戻せなかった"})
                shutil.move(dst, src)
                log("undo-" + kind, dst, src)
                return self.send(200, {"ok": True, "path": rel(src), "kind": kind})
        except Exception as e:
            return self.send(400, {"error": str(e)})
        self.send(404, {"error": "not found"})


if __name__ == "__main__":
    print(f"対象フォルダ: {ROOT}")
    print(f"ブラウザで開いてね → http://127.0.0.1:{PORT}")
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
