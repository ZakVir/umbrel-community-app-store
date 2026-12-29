#!/usr/bin/env python3
"""Disc rip organizer: watches Rips/inbox, identifies movie vs TV from the
disc label + title durations, moves files into Jellyfin Movies / TV Shows
structure, triggers a Jellyfin scan. Ambiguous discs go to needs-review.
Skip-menus mode: main feature MKV with chapters, extras as separate files."""
import json
import os
import re
import shutil
import struct
import subprocess
import time
import urllib.request
from pathlib import Path

MEDIA = Path(os.environ.get("MEDIA_DIR", "/media"))
RIPS = Path(os.environ.get("RIPS_DIR", "/rips"))
INBOX = RIPS / "inbox"
REVIEW = RIPS / "needs-review"
REPORTS = RIPS / "reports"
FLOW = Path(os.environ.get("DATA_DIR", "/data"))
LOG = FLOW / "organizer.log"
KEY_FILE = FLOW / "jellyfin_api_key"
JELLYFIN = os.environ.get("JELLYFIN_URL", "http://jellyfin_server_1:8096")
POLL = 15
STABLE_SECONDS = 90


def log(msg):
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    print(line, flush=True)
    try:
        with open(LOG, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


# --- minimal MKV duration reader (EBML Segment > Info > Duration) ---
def _read_vint(f, first):
    mask = 0x80
    length = 1
    while length <= 8 and not (first & mask):
        mask >>= 1
        length += 1
    if length > 8:
        return None, 0
    data = bytes([first]) + f.read(length - 1)
    value = data[0] & (mask - 1)
    for b in data[1:]:
        value = (value << 8) | b
    return value, length


def mkv_duration(path):
    """Seconds, or None."""
    try:
        with open(path, "rb") as f:
            scale = 1_000_000  # ns default
            duration = None
            # scan first 2 MB for Info elements; good enough for MakeMKV files
            data = f.read(2_000_000)
        # TimestampScale id 0x2AD7B1, Duration id 0x4489
        i = data.find(b"\x2a\xd7\xb1")
        if i >= 0:
            size = data[i + 3] & 0x7F
            if 0 < size <= 8:
                scale = int.from_bytes(data[i + 4:i + 4 + size], "big") or scale
        j = data.find(b"\x44\x89")
        if j >= 0:
            size = data[j + 2] & 0x7F
            raw = data[j + 3:j + 3 + size]
            if size == 4:
                duration = struct.unpack(">f", raw)[0]
            elif size == 8:
                duration = struct.unpack(">d", raw)[0]
        if duration:
            return duration * scale / 1e9
    except OSError:
        pass
    return None


def clean_label(label):
    s = label.replace("_", " ").replace(".", " ")
    s = re.sub(r"\b(DISC|DISK|DVD|BLURAY|BD|REGION\s*\d|NTSC|PAL|WIDESCREEN|FULLSCREEN|WS|FS)\b.*$",
               "", s, flags=re.I)
    s = re.sub(r"\s+", " ", s).strip(" -")
    if s.isupper() or s.islower():
        s = s.title()
    return s


def jellyfin_key():
    try:
        return KEY_FILE.read_text().strip() or None
    except OSError:
        return None


def jellyfin_post(path, body=None):
    key = jellyfin_key()
    if not key:
        return None
    req = urllib.request.Request(
        JELLYFIN + path,
        data=json.dumps(body).encode() if body is not None else b"",
        headers={"Authorization": f'MediaBrowser Token="{key}"',
                 "Content-Type": "application/json"},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read()
            return json.loads(raw) if raw else {}
    except Exception as e:  # noqa: BLE001
        log(f"jellyfin POST {path} failed: {e}")
        return None


def identify(name, kind):
    """Remote search via Jellyfin metadata providers. Returns (name, year) or None."""
    endpoint = "/Items/RemoteSearch/Movie" if kind == "movie" else "/Items/RemoteSearch/Series"
    res = jellyfin_post(endpoint, {"SearchInfo": {"Name": name}, "ItemId": None})
    if not res:
        # disc labels often have typos (Incredble); try a prefix search
        for cut in (6, 5, 4):
            if len(name) > cut:
                res = jellyfin_post(endpoint, {"SearchInfo": {"Name": name[:cut]},
                                               "ItemId": None})
                if res:
                    break
    if not res:
        return None
    best = None
    for item in res:
        cand = item.get("Name", "")
        score = 0
        a, b = name.lower(), cand.lower()
        if a == b:
            score = 100
        elif a in b or b in a:
            score = 80
        else:
            import difflib
            score = int(difflib.SequenceMatcher(None, a, b).ratio() * 100)
        if any(w.isdigit() for w in b.split()) and not any(w.isdigit() for w in a.split()):
            score -= 25
        if best is None or score > best[0]:
            best = (score, cand, item.get("ProductionYear"))
    if best and best[0] >= 60:
        return best[1], best[2]
    return None


def safe(name):
    return re.sub(r'[\\/:*?"<>|]', "", name).strip()


def disc_dirs():
    dirs = []
    if INBOX.exists():
        dirs += [x for x in INBOX.iterdir() if x.is_dir()]
    if RIPS.exists():
        dirs += [x for x in RIPS.iterdir()
                 if x.is_dir() and x.name not in ("inbox", "needs-review", "reports")]
    return sorted(dirs, key=lambda x: x.name)


def organize(disc_dir):
    mkvs = sorted(disc_dir.rglob("*.mkv"))
    if not mkvs:
        return
    label = disc_dir.name
    titles = []
    for m in mkvs:
        dur = mkv_duration(m)
        titles.append({"path": m, "duration": dur or 0, "size": m.stat().st_size})
    titles.sort(key=lambda t: t["path"].name)
    by_len = sorted(titles, key=lambda t: t["duration"], reverse=True)
    longest = by_len[0]["duration"]
    episode_like = [t for t in titles if 900 <= t["duration"] <= 4200]
    season_m = re.search(r"\bS(?:EASON)?\s*0*(\d{1,2})\b", label, re.I)
    disc_m = re.search(r"\bDISC\s*0*(\d)\b", label, re.I)
    others = [t for t in episode_like if t is not by_len[0]]
    play_all = (len(others) >= 3 and longest > 5400
                and abs(longest - sum(t["duration"] for t in others)) < 0.15 * longest)
    is_tv = bool(season_m) or play_all or (len(episode_like) >= 3 and longest < 5400)
    name = clean_label(re.sub(r"\bS(?:EASON)?\s*\d+\b", "", label, flags=re.I))
    report = {"label": label, "guess": name, "type": "tv" if is_tv else "movie",
              "titles": [{"file": t["path"].name, "minutes": round(t["duration"] / 60, 1)}
                         for t in titles], "moved": [], "time": time.strftime("%Y-%m-%d %H:%M:%S")}

    def to_review(reason):
        REVIEW.mkdir(parents=True, exist_ok=True)
        dest = REVIEW / disc_dir.name
        if dest.exists():
            dest = REVIEW / f"{disc_dir.name}_{int(time.time())}"
        shutil.move(str(disc_dir), str(dest))
        report["result"] = f"needs-review: {reason}"
        log(f"{label}: needs review ({reason})")

    if not name:
        to_review("could not read a title from the disc label")
    elif is_tv:
        season = int(season_m.group(1)) if season_m else 1
        disc_no = int(disc_m.group(1)) if disc_m else 1
        eps = others if play_all else [t for t in titles if t["duration"] >= 600]
        if disc_no > 1:
            to_review(f"season {season} disc {disc_no}: episode offset unknown")
        elif not eps:
            to_review("no episode-length titles found")
        else:
            ident = identify(name, "series")
            show, year = ident if ident else (name, None)
            folder = MEDIA / "TV Shows" / safe(f"{show} ({year})" if year else show) \
                / f"Season {season:02d}"
            folder.mkdir(parents=True, exist_ok=True)
            existing = len(list(folder.glob("*.mkv")))
            for i, t in enumerate(eps, start=existing + 1):
                dest = folder / safe(f"{show} S{season:02d}E{i:02d}") 
                dest = dest.with_suffix(".mkv")
                if dest.exists():
                    to_review(f"{dest.name} already exists")
                    break
                shutil.move(str(t["path"]), str(dest))
                report["moved"].append(str(dest))
            else:
                if play_all:
                    REVIEW.mkdir(parents=True, exist_ok=True)
                    pa_dir = REVIEW / f"{label}-play-all"
                    pa_dir.mkdir(exist_ok=True)
                    shutil.move(str(by_len[0]["path"]), str(pa_dir / by_len[0]["path"].name))
                    report["moved"].append(str(pa_dir / by_len[0]["path"].name))
                report["result"] = f"tv: {show} season {season}, {len(eps)} episodes"
                log(f"{label}: {report['result']}")
    else:
        ident = identify(name, "movie")
        movie, year = ident if ident else (name, None)
        folder_name = safe(f"{movie} ({year})" if year else movie)
        folder = MEDIA / "Movies" / folder_name
        main_dest = folder / f"{folder_name}.mkv"
        if main_dest.exists():
            to_review(f"{folder_name} already in Movies")
        else:
            folder.mkdir(parents=True, exist_ok=True)
            shutil.move(str(by_len[0]["path"]), str(main_dest))
            report["moved"].append(str(main_dest))
            extras = [t for t in by_len[1:] if t["duration"] >= 120]
            if extras:
                ex_dir = folder / "extras"
                ex_dir.mkdir(exist_ok=True)
                for i, t in enumerate(extras, 1):
                    dest = ex_dir / f"Extra {i:02d}.mkv"
                    shutil.move(str(t["path"]), str(dest))
                    report["moved"].append(str(dest))
            report["result"] = f"movie: {folder_name}, {len(extras)} extras"
            log(f"{label}: {report['result']}")

    # clean up leftover small files / empty disc folder
    if disc_dir.exists():
        shutil.rmtree(disc_dir, ignore_errors=True)
    REPORTS.mkdir(parents=True, exist_ok=True)
    (REPORTS / f"{int(time.time())}_{safe(label)}.json").write_text(json.dumps(report, indent=2))
    jellyfin_post("/Library/Refresh")


GUI_HTML = """<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>Disc Ripper</title><style>
*{box-sizing:border-box}body{font-family:-apple-system,system-ui,sans-serif;background:#0b0b0f;color:#f5f5f7;margin:0;padding:32px 20px 60px}
.wrap{max-width:760px;margin:0 auto}
.hero{text-align:center;padding:28px 0 8px}
.disc{width:104px;height:104px;margin:0 auto 18px;border-radius:50%;border:2px solid #3a3a42;position:relative;background:radial-gradient(circle,#1c1c22 0 26%,#26262e 27% 60%,#17171d 61%)}
.disc:after{content:"";position:absolute;inset:38px;border-radius:50%;background:#0b0b0f;border:2px solid #55555f}
.disc:before{content:"";position:absolute;inset:-2px;border-radius:50%;border:3px solid transparent;border-right-color:#e50914;transform:rotate(-20deg)}
.spin{animation:spin 2.4s linear infinite}@keyframes spin{to{transform:rotate(360deg)}}
h1{font-size:34px;margin:0;letter-spacing:-.02em}.sub{color:#98989f;margin:8px 0 0;font-size:15px}
.status{margin:22px auto 0;display:inline-block;padding:9px 18px;border-radius:999px;background:rgba(255,255,255,.07);backdrop-filter:blur(12px);font-size:14px}
.dot{display:inline-block;width:8px;height:8px;border-radius:50%;background:#30d158;margin-right:8px}
.busy .dot{background:#ffd60a}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:14px;margin-top:28px}
@media(max-width:560px){.grid{grid-template-columns:1fr}}
.card{background:rgba(255,255,255,.05);border:1px solid rgba(255,255,255,.07);border-radius:20px;padding:20px}
.card h3{margin:0 0 12px;font-size:13px;text-transform:uppercase;letter-spacing:.12em;color:#98989f;font-weight:600}
ul{list-style:none;margin:0;padding:0}li{padding:8px 0;border-bottom:1px solid rgba(255,255,255,.06);font-size:14px}
li:last-child{border:0}.empty{color:#63636b}
.wide{grid-column:1/-1}
input{width:100%;padding:12px 14px;border-radius:12px;border:1px solid rgba(255,255,255,.12);background:rgba(0,0,0,.35);color:#fff;font-size:14px;margin-bottom:10px}
button{width:100%;padding:12px;border:0;border-radius:12px;background:#e50914;color:#fff;font-size:15px;font-weight:600;cursor:pointer}
pre{white-space:pre-wrap;font-size:12px;color:#98989f;margin:0;max-height:220px;overflow:auto}
.note{color:#63636b;font-size:13px;margin-top:10px}
</style></head><body><div class=wrap>
<div class=hero><div class=disc id=disc></div><h1>Disc Ripper</h1>
<p class=sub>Insert a DVD. It rips, ejects, and organizes itself into Jellyfin.</p>
<div class=status id=status><span class=dot></span>Checking…</div></div>
<div class=grid>
<div class="card wide" id=nowcard style=display:none><h3>Now ripping</h3><div id=now></div></div>
<div class="card wide"><h3>Library</h3><div id=library class=note style=margin:0>Loading…</div></div>
<div class=card><h3>Recent discs</h3><ul id=reports></ul></div>
<div class=card><h3>Needs review</h3><ul id=review></ul></div>
<div class="card wide"><h3>Jellyfin connection</h3><p class=note id=keystate style=margin:0 0 12px></p>
<input id=key placeholder="Jellyfin API key" autocomplete=off>
<button onclick=saveKey()>Save key</button></div>
<div class="card wide"><h3>Activity</h3><pre id=log></pre></div>
</div></div><script>
const $=id=>document.getElementById(id);
async function refresh(){try{const s=await(await fetch('/api/status')).json();
const busy=s.inbox.length>0;
$('disc').className='disc'+(busy?' spin':'');
$('status').className='status'+(busy?' busy':'');
$('status').innerHTML='<span class=dot></span>'+(busy?'Working on '+s.inbox.join(', '):'Ready — waiting for a disc');
$('reports').innerHTML=s.reports.map(r=>'<li>'+r+'</li>').join('')||'<li class=empty>No discs yet</li>';
$('review').innerHTML=s.review.map(r=>'<li>'+r+'</li>').join('')||'<li class=empty>Nothing waiting</li>';
$('keystate').textContent=s.has_key?'Connected. Exact titles, years, and auto scans are on.':'Not connected yet. Discs still organize by label, without year or auto scan.';
$('log').textContent=s.log||'No activity yet.';
$('library').textContent=s.movies+' movies · '+s.shows+' shows · '+s.episodes+' episodes · '+s.free+' free on disk';
const nc=$('nowcard');
if(s.inbox_detail&&s.inbox_detail.length){nc.style.display='';$('now').innerHTML=s.inbox_detail.map(d=>'<div style=margin-bottom:10px><b>'+d.name+'</b> <span class=note>'+d.files+' titles · '+d.size+(d.active&&s.progress?' · '+s.progress.percent+'% done ripping':d.active?' · writing now':' · waiting to organize')+(d.active&&s.progress?'<div style="height:8px;border-radius:99px;background:rgba(255,255,255,.12);margin:10px 0"><div style="height:8px;border-radius:99px;background:#e50914;width:'+s.progress.percent+'%"></div></div>':'')+'</span><ul>'+d.titles.map(t=>'<li>'+t+'</li>').join('')+'</ul></div>').join('');}
else nc.style.display='none';}catch(e){}}
async function saveKey(){await fetch('/api/key',{method:'POST',body:$('key').value});$('key').value='';refresh();}
refresh();setInterval(refresh,8000);
</script></body></html>"""


def gui_server():
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path == "/api/status":
                reports = []
                for f in sorted(REPORTS.glob("*.json"), reverse=True)[:10]:
                    try:
                        r = json.loads(f.read_text())
                        reports.append(f"{r.get('time','')} — {r.get('result','?')}")
                    except Exception:  # noqa: BLE001
                        pass
                def fmt(n):
                    for u in ("B", "KB", "MB", "GB"):
                        if n < 1024:
                            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
                        n /= 1024
                    return f"{n:.1f} TB"
                inbox_detail = []
                if True:
                    for d in disc_dirs():
                        files = sorted(d.rglob("*.mkv"))
                        total = sum(f.stat().st_size for f in files)
                        newest = max((f.stat().st_mtime for f in files), default=0)
                        inbox_detail.append({
                            "name": d.name, "files": len(files), "size": fmt(total),
                            "active": bool(files) and (time.time() - newest < 120),
                            "titles": [f"{f.name} · {fmt(f.stat().st_size)}" for f in files],
                        })
                def count_movies():
                    m = MEDIA / "Movies"
                    return len([x for x in m.iterdir() if x.is_dir()]) if m.exists() else 0
                def count_shows():
                    t = MEDIA / "TV Shows"
                    shows = [x for x in t.iterdir() if x.is_dir()] if t.exists() else []
                    eps = sum(len(list(x.rglob("*.mkv"))) + len(list(x.rglob("*.mp4"))) for x in shows)
                    return len(shows), eps
                shows, episodes = count_shows()
                try:
                    import shutil as _sh
                    free = fmt(_sh.disk_usage(MEDIA).free)
                except Exception:  # noqa: BLE001
                    free = "?"
                progress = None
                pf = RIPS / ".rip-progress.json"
                try:
                    if pf.exists():
                        progress = json.loads(pf.read_text())
                        if time.time() - progress.get("time", 0) > 300:
                            progress = None
                except Exception:  # noqa: BLE001
                    progress = None
                body = json.dumps({
                    "progress": progress,
                    "compressing": COMPRESSING,
                    "inbox": [d["name"] for d in inbox_detail],
                    "inbox_detail": inbox_detail,
                    "review": [p.name for p in REVIEW.iterdir()] if REVIEW.exists() else [],
                    "reports": reports,
                    "has_key": bool(jellyfin_key()),
                    "movies": count_movies(), "shows": shows, "episodes": episodes,
                    "free": free,
                    "log": "\n".join(LOG.read_text(errors="replace").splitlines()[-40:])
                           if LOG.exists() else "",
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
            else:
                body = GUI_HTML.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if self.path == "/api/key":
                key = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode().strip()
                if key:
                    FLOW.mkdir(parents=True, exist_ok=True)
                    KEY_FILE.write_text(key)
                    os.chmod(KEY_FILE, 0o600)
                    log("jellyfin api key saved via GUI")
            self.send_response(204)
            self.end_headers()

    HTTPServer(("0.0.0.0", 8768), H).serve_forever()


COMPRESSING = {"file": None, "percent": None}


def transcode_worker():
    while True:
        try:
            targets = []
            for f in sorted(MEDIA.rglob("*.mkv")):
                if f.stat().st_size > 200_000_000:
                    targets.append(f)
            for f in targets:
                if not f.exists():
                    continue
                probe = subprocess.run(
                    ["ffprobe", "-v", "error", "-select_streams", "v:0",
                     "-show_entries", "stream=codec_name", "-of", "csv=p=0", str(f)],
                    capture_output=True, text=True, timeout=60)
                codec = probe.stdout.strip()
                if codec in ("hevc", "h264", "av1"):
                    continue
                out = f.with_suffix(".mp4")
                tmp = f.with_name(f.stem + ".compressing.mp4")
                if out.exists():
                    continue
                COMPRESSING["file"] = f.name
                COMPRESSING["percent"] = 0
                log(f"compressing+upscaling {f.name} ({codec} -> hevc 720p)")
                dur = mkv_duration(f) or 0
                proc = subprocess.Popen(
                    ["ffmpeg", "-y", "-v", "error", "-progress", "pipe:1",
                     "-i", str(f), "-map", "0:v:0", "-map", "0:a?",
                     "-vf", "scale=-2:720:flags=lanczos,unsharp=5:5:0.6:5:5:0.0",
                     "-c:v", "libx265", "-crf", "20", "-preset", "medium",
                     "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k",
                     "-movflags", "+faststart", str(tmp)],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
                for line in proc.stdout:
                    if line.startswith("out_time_ms=") and dur:
                        try:
                            COMPRESSING["percent"] = min(99, int(
                                int(line.split("=")[1]) / 1e6 / dur * 100))
                        except Exception:  # noqa: BLE001
                            pass
                proc.wait()
                COMPRESSING["file"] = None
                COMPRESSING["percent"] = None
                if proc.returncode == 0 and tmp.exists() and 0 < tmp.stat().st_size < f.stat().st_size:
                    tmp.rename(out)
                    f.unlink()
                    log(f"compressed {out.name}: {out.stat().st_size // 1_000_000} MB")
                    jellyfin_post("/Library/Refresh")
                else:
                    tmp.unlink(missing_ok=True)
                    log(f"compression skipped/failed for {f.name}")
                    time.sleep(3600)
        except Exception as e:  # noqa: BLE001
            log(f"transcode error: {e}")
        time.sleep(60)


def main():
    for d in (INBOX, REVIEW, REPORTS, FLOW):
        d.mkdir(parents=True, exist_ok=True)
    import threading
    threading.Thread(target=gui_server, daemon=True).start()
    threading.Thread(target=transcode_worker, daemon=True).start()
    log("organizer started, GUI on 8768")
    seen = {}
    while True:
        try:
            now = time.time()
            for disc_dir in disc_dirs():
                mkvs = list(disc_dir.rglob("*.mkv"))
                if not mkvs:
                    continue
                total = sum(m.stat().st_size for m in mkvs)
                newest = max(m.stat().st_mtime for m in mkvs)
                prev = seen.get(disc_dir.name)
                if prev and prev[0] == total and now - newest > STABLE_SECONDS:
                    log(f"{disc_dir.name}: stable, organizing")
                    organize(disc_dir)
                    seen.pop(disc_dir.name, None)
                else:
                    seen[disc_dir.name] = (total, now)
        except Exception as e:  # noqa: BLE001
            log(f"error: {e}")
        time.sleep(POLL)


if __name__ == "__main__":
    main()
