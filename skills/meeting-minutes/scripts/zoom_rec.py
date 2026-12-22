"""Zoom 클라우드 녹화를 Claude 커넥터 · 크롬 없이 Zoom Server-to-Server OAuth 앱 토큰으로 받는다.

처음 한 번: marketplace.zoom.us → Develop → Build App → Server-to-Server OAuth 앱을 만들고
  권한(scope)에 클라우드 녹화 읽기(cloud_recording:read:list_user_recordings:admin,
  cloud_recording:read:recording:admin 또는 옛 이름 recording:read:admin)를 더해 Activate 한다.
  나온 값 셋을 <claude-skills>/.secrets/zoom_s2s.json 에 둔다:
  {"account_id": "…", "client_id": "…", "client_secret": "…", "user": "녹화한 Zoom 사용자 이메일"}

사용:
  zoom_rec.py list <YYYY-MM-DD> [<YYYY-MM-DD> …]          날마다 녹화 목록(한국 시각 순)과, 마지막에 날마다 「대상」 한 줄
  zoom_rec.py get <YYYY-MM-DD> <저장 폴더> [--topic 상시]  제목에 --topic이 든 녹화 하나의
      mp4 · m4a · 받아쓰기(vtt)를 <날짜>_<topic>.mp4/.m4a/.vtt 로 받고 크기를 목록 값과 대조한다.
      같은 제목 녹화가 그날 여럿이면 --at(기본 17:30 전후, 한국 시각)에 시작한 것 하나만 고른다.
  대상은 list와 get이 같은 함수(target)로 고른다. 「그날 회의가 없었다」는 list의 대상 줄로만 판단한다
  (2026-12-11 실행이 목록을 tail로 잘라 첫 줄의 17:30 녹화를 못 보고 12-09 · 12-10을 「없음」으로 넘겼다).
get의 종료 코드
  0  받음. 녹화가 끝난 지 24시간이 넘도록 받아쓰기가 없으면 vtt 없이 받고 그렇다고 알린다(발화자 이름 없이 전사한다).
  3  아직 — 회의 중이거나 녹화 · 받아쓰기를 만드는 중. 기다렸다 다시 돌린다.
  4  말소리 없음 — 처음부터 끝까지 무음인 녹화. 회의가 없던 날이므로 올리지도 쓰지도 않는다(2026-12-11, 7분 무음).
"""
import argparse, base64, json, re, subprocess, sys, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))   # -I로 돌려도 옆 스크립트를 찾게
from transcribe import find_ffmpeg

ROOT = Path(__file__).resolve().parents[3]          # claude-skills
CONF = ROOT / ".secrets" / "zoom_s2s.json"
API = "https://api.zoom.us/v2"


def token(conf):
    basic = base64.b64encode(f"{conf['client_id']}:{conf['client_secret']}".encode()).decode()
    q = urllib.parse.urlencode({"grant_type": "account_credentials", "account_id": conf["account_id"]})
    req = urllib.request.Request(f"https://zoom.us/oauth/token?{q}", method="POST",
                                 headers={"Authorization": f"Basic {basic}"})
    return json.load(urllib.request.urlopen(req, timeout=60))["access_token"]


def get_json(tok, path, **q):
    req = urllib.request.Request(f"{API}{path}?{urllib.parse.urlencode(q)}", headers={"Authorization": f"Bearer {tok}"})
    try:
        return json.load(urllib.request.urlopen(req, timeout=60))
    except urllib.error.HTTPError as e:
        sys.exit(f"Zoom {path} 실패 {e.code}: {e.read().decode('utf-8', 'replace')[:300]}")


def meetings(tok, user, day):
    d = get_json(tok, f"/users/{urllib.parse.quote(user)}/recordings", **{"from": day, "to": day, "page_size": 300})
    return d.get("meetings", [])


def kst_hhmm(utc_iso):
    t = datetime.fromisoformat(utc_iso.replace("Z", "+00:00")) + timedelta(hours=9)
    return t.strftime("%H:%M")


def target(ms, topic, at):
    """그날 쓸 녹화 하나. 없으면 None, 하나로 정하지 못하면 까닭을 담아 LookupError."""
    hits = [m for m in ms if topic in m["topic"]]
    if len(hits) > 1:   # 같은 방을 저녁에 다시 열면 녹화가 여럿 — 정해진 회의(at, 한국 시각)에 시작한 것만 고른다
        regular = [m for m in hits if kst_hhmm(m["start_time"]) in at]
        if len(regular) != 1:
            raise LookupError(f"{topic!r} 녹화 {len(hits)}개({', '.join(sorted(kst_hhmm(m['start_time']) for m in hits))}) "
                              f"가운데 {at[0]}~{at[-1]}에 시작한 것이 {len(regular)}개")
        hits = regular
    return hits[0] if hits else None


def is_silent(audio):
    """처음부터 끝까지 말소리가 없으면 True. 무음 녹화의 최대 음량은 -91dB, 실제 회의는 -10dB 안팎이다."""
    err = subprocess.run([find_ffmpeg(), "-hide_banner", "-i", str(audio), "-af", "volumedetect", "-f", "null", "-"],
                         capture_output=True).stderr.decode("utf-8", "replace")
    m = re.search(r"max_volume: (-?[\d.]+) dB", err)
    if not m:
        sys.exit(f"{audio}: 음량을 재지 못함 — {err[-300:]}")
    return float(m.group(1)) < -60


def download(tok, url, out, size):
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {tok}"})
    with urllib.request.urlopen(req, timeout=600) as r, open(out, "wb") as f:
        while chunk := r.read(1 << 20):
            f.write(chunk)
    got = out.stat().st_size
    if size and got != size:
        sys.exit(f"{out}: 받은 크기 {got} ≠ 목록 크기 {size}")
    print(out, got, "bytes")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("list"); p.add_argument("dates", nargs="+")
    g = sub.add_parser("get"); g.add_argument("date"); g.add_argument("dir")
    for q in (p, g):
        q.add_argument("--topic", default="상시")
        q.add_argument("--at", nargs="+", default=["17:28", "17:29", "17:30", "17:31", "17:32"],
                       help="그날 같은 제목 녹화가 여럿일 때 고를 시작 시각(한국 시각 HH:MM)")
    a = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    if not CONF.exists():
        sys.exit(f"Zoom 앱 값 없음: {CONF} — 이 파일 머리말대로 만든다")
    conf = json.loads(CONF.read_text(encoding="utf-8"))
    bad = [k for k in ("account_id", "client_id", "client_secret") if not conf.get(k)]
    if "@" not in conf.get("user", ""):
        bad.append("user(이메일)")
    if bad:
        sys.exit(f"{CONF}: 값이 비었음 — {bad}")
    tok = token(conf)

    if a.cmd == "list":
        verdicts = []
        for day in a.dates:
            ms = sorted(meetings(tok, conf["user"], day), key=lambda m: m["start_time"])
            for m in ms:
                print(day, kst_hhmm(m["start_time"]), f"{m.get('duration')}분", m["topic"], [f["file_type"] for f in m.get("recording_files", [])])
            try:
                t = target(ms, a.topic, a.at)
            except LookupError as e:
                verdicts.append(f"대상 {day}: 정하지 못함 — {e}")
                continue
            verdicts.append(f"대상 {day}: " + (f"{kst_hhmm(t['start_time'])} 시작 {t.get('duration')}분" if t else f"{a.topic!r} 녹화 없음(그날 녹화 {len(ms)}개)"))
        print("\n".join(verdicts))
        return

    try:
        m = target(meetings(tok, conf["user"], a.date), a.topic, a.at)
    except LookupError as e:
        sys.exit(f"{a.date} {e}")
    if not m:
        sys.exit(f"{a.date} 제목에 {a.topic!r}이 든 녹화가 없음")
    files = [f for f in m["recording_files"] if f.get("status") == "completed"]
    if not files:
        print(f"{a.date} 완료된 녹화 파일이 아직 없음 — 회의 중이거나 녹화 처리 중", file=sys.stderr)
        sys.exit(3)
    out = Path(a.dir); out.mkdir(parents=True, exist_ok=True)

    def fetch(kind, ext):
        cand = [f for f in files if f["file_type"] == kind]
        if not cand:
            sys.exit(f"{a.date} {kind} 파일 없음: {[f['file_type'] for f in files]}")
        f = max(cand, key=lambda f: f.get("file_size", 0))   # 화면 · 발표자 보기 여럿이면 가장 큰 것
        path = out / f"{a.date}_{a.topic}.{ext}"
        download(tok, f["download_url"], path, f.get("file_size"))
        return path

    audio = fetch("M4A", "m4a")
    if is_silent(audio):
        print(f"{a.date} 말소리 없음 — {kst_hhmm(m['start_time'])} 녹화 {m.get('duration')}분이 모두 무음", file=sys.stderr)
        sys.exit(4)
    if any(f["file_type"] == "TRANSCRIPT" for f in files):
        fetch("TRANSCRIPT", "vtt")
    else:
        ended = max(datetime.fromisoformat(f["recording_end"].replace("Z", "+00:00")) for f in files)
        if datetime.now(timezone.utc) - ended < timedelta(hours=24):
            print(f"{a.date} 받아쓰기(TRANSCRIPT)가 아직 없음 — 녹화 처리 중", file=sys.stderr)
            sys.exit(3)
        print(f"{a.date} 받아쓰기 없음(끝난 지 24시간 넘음) — vtt 없이 받는다. 발화자 이름 없이 전사한다", file=sys.stderr)
    fetch("MP4", "mp4")


if __name__ == "__main__":
    main()
