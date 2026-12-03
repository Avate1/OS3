#!/usr/bin/env python3
"""O4 uploader: publish images + metadata manifests to the University host over SSH/rsync,
build a static gallery, and move uploaded files to uploaded/.

Auth: SSH key only (no passwords stored). One-time setup on the Pi:
  ssh-keygen -t ed25519 -f ~/.ssh/os3_upload_ed25519 -N ""
  ssh-copy-id -i ~/.ssh/os3_upload_ed25519.pub USER@HOST
then set [upload] enabled=true and remote=USER@HOST:/path in config/os3.conf

  python3 bin/uploader.py              # upload everything pending
  python3 bin/uploader.py --local-only # just build the gallery locally (no server yet)
"""
import argparse
import hashlib
import html
import json
import shutil
import subprocess
from pathlib import Path

import os3common as c

RAW_EXT = {".cr2", ".cr3", ".nef", ".arw", ".dng", ".raf"}
WEB_EXT = {".jpg", ".jpeg", ".png"}


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def ready(meta_path: Path) -> bool:
    """True once every image named in the sidecar is on disk.

    With download = after_pass the pipeline writes the JSON sidecar at capture time and fetches
    the image from the card after the pass. The hourly uploader must not publish (and move away)
    a sidecar whose image has not arrived yet, or the later download cannot update it.
    (Review finding F3)
    """
    try:
        files = json.loads(meta_path.read_text()).get("files", [])
    except (OSError, ValueError):
        return False
    return bool(files) and all((meta_path.parent / f).exists() for f in files)


def pending(images: Path):
    for meta in sorted(images.rglob("*.json")):
        if "soak" in meta.parts:
            continue
        if not ready(meta):
            c.log(f"skipping {meta.name}: image not downloaded yet")
            continue
        yield meta


class single_instance:
    """Advisory lock so the hourly timer and the end-of-night call never run together
    (two instances would race on shutil.move). POSIX only; a no-op on Windows. (Finding F4)"""

    def __init__(self, path: Path):
        self.path = path
        self.fh = None

    def __enter__(self):
        try:
            import fcntl
        except ImportError:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = open(self.path, "w")
        try:
            fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False

    def __exit__(self, *exc):
        if self.fh:
            self.fh.close()


def build_manifest(meta_path: Path) -> dict:
    meta = json.loads(meta_path.read_text())
    meta["checksums_sha256"] = {f: sha256(meta_path.parent / f) for f in meta.get("files", [])
                                if (meta_path.parent / f).exists()}
    return meta


# --------------------------------------------------------------------------- HTTPS backend
class HttpsTarget:
    """Upload over HTTPS with PUT (works with WebDAV servers such as Nextcloud/ownCloud,
    or a small endpoint on the University host). TLS certificates are always verified.

    Auth (secrets come from the environment, i.e. /etc/os3/secrets.env, never the repo):
      https_user set  -> HTTP Basic with OS3_UPLOAD_PASSWORD (e.g. a Nextcloud app password)
      otherwise       -> Authorization: Bearer OS3_UPLOAD_TOKEN
    """

    def __init__(self, cfg):
        import base64
        import os
        self.base = cfg.get("upload", "https_url", fallback="").strip().rstrip("/")
        if not self.base.lower().startswith("https://"):
            raise SystemExit("[upload] https_url must start with https://")
        self.mkcol = cfg.getboolean("upload", "https_mkcol", fallback=True)
        user = cfg.get("upload", "https_user", fallback="").strip()
        if user:
            pw = os.environ.get("OS3_UPLOAD_PASSWORD", "")
            self.auth = "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()
        else:
            self.auth = "Bearer " + os.environ.get("OS3_UPLOAD_TOKEN", "")
        self._made: set[str] = set()

    def url(self, rel: str) -> str:
        from urllib.parse import quote
        return self.base + "/" + quote(rel.replace("\\", "/").strip("/"))

    def _req(self, method, url, data=None, headers=None, timeout=300):
        import urllib.error
        import urllib.request
        req = urllib.request.Request(url, data=data, method=method,
                                     headers={"Authorization": self.auth, **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status
        except urllib.error.HTTPError as e:
            return e.code

    def ensure_dir(self, rel_dir: str):
        if not self.mkcol or rel_dir in ("", "."):
            return
        parts = Path(rel_dir).parts
        for i in range(1, len(parts) + 1):
            d = "/".join(parts[:i])
            if d in self._made:
                continue
            code = self._req("MKCOL", self.url(d) + "/")
            if code not in (201, 405, 301, 200):      # 405 = already exists
                raise OSError(f"MKCOL {d} -> HTTP {code}")
            self._made.add(d)

    def put(self, f: Path, rel_dir: str, retries: int = 3) -> bool:
        import time
        dest = self.url(f"{rel_dir}/{f.name}" if rel_dir not in ("", ".") else f.name)
        for attempt in range(retries):
            try:
                with open(f, "rb") as fh:
                    code = self._req("PUT", dest, data=fh, headers={
                        "Content-Length": str(f.stat().st_size),
                        "Content-Type": "application/octet-stream",
                        "X-OS3-SHA256": sha256(f)})
                if code in (200, 201, 204):
                    return True
                c.log(f"PUT {f.name} -> HTTP {code}")
                if code in (401, 403):
                    return False                   # wrong credentials: retrying won't help
            except OSError as e:
                c.log(f"PUT {f.name} failed: {e}")
            time.sleep(5 * (attempt + 1))
        return False

    def upload(self, files: list[Path], rel_dir: str) -> bool:
        try:
            self.ensure_dir(rel_dir)
        except OSError as e:
            c.log(str(e))
            return False
        return all(self.put(f, rel_dir) for f in files)


def build_gallery(root: Path, title="OS3 Observations"):
    entries = []
    for m in sorted(root.rglob("*.json"), reverse=True):
        if m.name in ("manifest.json",):
            continue
        try:
            d = json.loads(m.read_text())
        except ValueError:
            continue
        rel = m.parent.relative_to(root)
        web = next((f for f in d.get("files", []) if Path(f).suffix.lower() in WEB_EXT), None)
        tq = d.get("time_quality", {}) or {}
        entries.append({"meta": str(rel / m.name), "img": str(rel / web) if web else None,
                        "files": [str(rel / f) for f in d.get("files", [])],
                        "target": d.get("target", d.get("stem")), "utc": d.get("cmd_start_utc"),
                        "pps": tq.get("pps_locked"), "offset": tq.get("system_offset_s")})
    cards = []
    for e in entries:
        img = (f'<a href="{html.escape(e["img"])}"><img loading="lazy" src="{html.escape(e["img"])}"></a>'
               if e["img"] else '<div class="noimg">RAW only</div>')
        links = " ".join(f'<a href="{html.escape(f)}">{html.escape(Path(f).suffix[1:].upper())}</a>'
                         for f in e["files"])
        off = f'{e["offset"]:.1e} s' if isinstance(e["offset"], (int, float)) else "n/a"
        cards.append(f'<figure>{img}<figcaption><b>{html.escape(str(e["target"]))}</b><br>'
                     f'{html.escape(str(e["utc"]))}<br>PPS: {"yes" if e["pps"] else "no"} · offset {off}<br>'
                     f'{links} <a href="{html.escape(e["meta"])}">JSON</a></figcaption></figure>')
    page = f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{title}</title>
<style>body{{font-family:system-ui,sans-serif;margin:2rem;background:#0d1117;color:#e6edf3}}
a{{color:#79c0ff}}main{{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:1rem}}
figure{{margin:0;background:#161b22;border-radius:8px;overflow:hidden}}img{{width:100%;display:block}}
figcaption{{padding:.6rem;font-size:.85rem;line-height:1.4}}.noimg{{padding:3rem;text-align:center;color:#8b949e}}</style>
</head><body><h1>{title}</h1><p>{len(entries)} observations · timestamps GPS/PPS-disciplined UTC</p>
<main>{''.join(cards)}</main></body></html>"""
    (root / "index.html").write_text(page)
    return len(entries)


def main():
    cfg = c.load_config()
    ap = argparse.ArgumentParser()
    ap.add_argument("--local-only", action="store_true")
    a = ap.parse_args()
    images = c.cfg_path(cfg, "paths", "images", "images")
    uploaded = c.cfg_path(cfg, "paths", "uploaded", "uploaded")
    logs = c.cfg_path(cfg, "paths", "logs", "logs")
    remote = cfg.get("upload", "remote", fallback="").strip()
    key = str(Path(cfg.get("upload", "ssh_key", fallback="~/.ssh/os3_upload_ed25519")).expanduser())
    ssh = f"ssh -i {key} -o BatchMode=yes -o ConnectTimeout=20 -o StrictHostKeyChecking=accept-new"

    method = cfg.get("upload", "method", fallback="rsync").strip().lower()
    https = None
    if not a.local_only:
        if method == "https":
            https = HttpsTarget(cfg)
        elif not remote:
            c.die("[upload] remote not set; use --local-only or configure it")

    with single_instance(logs / ".uploader.lock") as got_lock:
        if not got_lock:
            c.log("another uploader is running; exiting")
            return 0
        return _upload_all(a, cfg, images, uploaded, logs, remote, ssh, https)


def _upload_all(a, cfg, images, uploaded, logs, remote, ssh, https):
    ok = fail = 0
    for meta_path in pending(images):
        manifest = build_manifest(meta_path)
        c.write_json(meta_path, manifest)
        rel_dir = meta_path.parent.relative_to(images)
        files = [meta_path.parent / f for f in manifest.get("files", [])] + [meta_path]
        files = [f for f in files if f.exists()]
        success = True
        if https is not None:
            success = https.upload(files, str(rel_dir))
            if not success:
                c.log(f"upload failed for {meta_path.name}")
        elif not a.local_only:
            r = c.run(["rsync", "-a", "--partial", "--mkpath", "--checksum", "-e", ssh,
                       *map(str, files), f"{remote.rstrip('/')}/{rel_dir}/"], timeout=1800)
            success = r.returncode == 0
            if not success:
                c.log(f"upload failed for {meta_path.name}: {r.stderr.strip()[-300:]}")
        c.append_csv(logs / "uploads.csv", {"utc": c.iso(), "item": meta_path.stem,
                                            "files": len(files), "bytes": sum(f.stat().st_size for f in files),
                                            "ok": success, "local_only": a.local_only})
        if success:
            dest = uploaded / rel_dir
            dest.mkdir(parents=True, exist_ok=True)
            for f in files:
                if a.local_only:
                    # preview only: copy, so the files are still pending for the real upload
                    # (moving them here silently marked them as published. Finding F2)
                    shutil.copy2(str(f), dest / f.name)
                else:
                    shutil.move(str(f), dest / f.name)
            ok += 1
        else:
            fail += 1

    n = build_gallery(uploaded)
    c.log(f"gallery: {n} entries -> {uploaded / 'index.html'}")
    if https is not None:
        if not https.put(uploaded / "index.html", ""):
            fail += 1
    elif not a.local_only and remote:
        r = c.run(["rsync", "-a", "-e", ssh, str(uploaded / "index.html"), f"{remote.rstrip('/')}/"])
        if r.returncode != 0:
            fail += 1
    c.log(f"upload done: {ok} ok, {fail} failed")
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
