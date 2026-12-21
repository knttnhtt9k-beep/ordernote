#!/usr/bin/env python3
"""Process public SNS URLs without bypassing platform access restrictions."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

TAB = os.getenv("TRANSCRIPTION_SHEET_TAB", "文字起こし")
JST = ZoneInfo("Asia/Tokyo")
MAX_ATTEMPTS = 3
MAX_CELLS_TEXT = 49000
LIMIT = int(os.getenv("MAX_URLS_PER_RUN", "6"))
MODEL = os.getenv("WHISPER_MODEL", "small")
SOURCES = {
    "Instagram": (("instagram.com", "www.instagram.com"), ("/reel/", "/reels/", "/p/")),
    "YouTube": (("youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"), ("/watch", "/shorts/", "/")),
    "TikTok": (("tiktok.com", "www.tiktok.com", "vm.tiktok.com", "vt.tiktok.com"), ("/",)),
    "X": (("x.com", "www.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"), ("/",)),
    "Facebook": (("facebook.com", "www.facebook.com", "m.facebook.com", "fb.watch"), ("/",)),
}
ACCESS_ERROR = (
    "sign in to confirm", "not a bot", "login required", "log in", "login to",
    "private video", "private account", "private post", "not available without",
    "authentication required", "requires authentication", "age-restricted",
    "age restricted", "video unavailable", "video has been removed",
    "not available in your country", "only available for registered users",
    "not available in your region", "members-only", "this video is private",
    "cookies are required", "http error 401", "http error 403",
)
FALLBACK = "権利を有する元動画・音声を文字起こし投入フォルダへアップロードし、同じ行のA列をDrive共有URLに差し替えてください。"
MISSING_AUDIO = "音声を認識できませんでした"


def now() -> str:
    return datetime.now(JST).strftime("%Y-%m-%d %H:%M")


def pad(row):
    return ["" if v is None else str(v) for v in row[:14]] + [""] * max(0, 14 - len(row))


def platform(url):
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return None
        host = parsed.hostname.lower()
        for name, (hosts, paths) in SOURCES.items():
            if host in hosts and any(parsed.path.startswith(p) for p in paths):
                if name == "YouTube" and host != "youtu.be" and not (
                    parsed.path == "/watch" or parsed.path.startswith("/shorts/")
                ):
                    return None
                return name
    except ValueError:
        pass
    return None


def attempts(row):
    try:
        return max(0, int(row[9]))
    except (ValueError, TypeError):
        return 0


def is_access_error(message):
    return any(marker in message.lower() for marker in ACCESS_ERROR)


def first_seen(row):
    for fmt in ("%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M JST", "%Y/%m/%d %H:%M"):
        try:
            datetime.strptime(row[12], fmt)
            return row[12]
        except ValueError:
            pass
    return now()  # actual first observed time; never invent past submission dates


def wait_minutes(seen):
    for fmt in ("%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M JST", "%Y/%m/%d %H:%M"):
        try:
            minutes = max(0, int((datetime.now(JST) - datetime.strptime(seen, fmt).replace(tzinfo=JST)).total_seconds() / 60))
            return minutes
        except ValueError:
            pass
    return 0


def wait_text(seen):
    minutes = wait_minutes(seen)
    return f"{minutes // 60}時間{minutes % 60}分" if minutes >= 60 else f"{minutes}分"


def normalize(row):
    row = pad(row)
    # A user may replace a failed SNS URL with a different URL in the same row.
    # Reset old tracking only if H explicitly identifies a different source.
    if row[7] and row[7].strip() != row[0].strip():
        row[5:14] = [""] * 9
    return row


def state(row, *, status, attempt, error="", nextstep="", kind=""):
    row = pad(row)
    seen = first_seen(row)
    return [status, now(), row[0].strip(), kind, str(attempt), error[:900],
            nextstep, seen, wait_text(seen)]


def disposition(row):
    """Return eligible, blocked (new/legacy), exhausted, or terminal."""
    if row[5].startswith("要対応："):
        return "terminal"
    if is_access_error(row[10]):
        return "blocked"
    if attempts(row) >= MAX_ATTEMPTS or "3回連続" in row[11]:
        return "exhausted"
    return "eligible"


def a1(cells):
    return "'" + TAB.replace("'", "''") + "'!" + cells


class Sheet:
    def __init__(self, service, spreadsheet_id):
        self.values = service.spreadsheets().values()
        self.id = spreadsheet_id

    def rows(self):
        return self.values.get(spreadsheetId=self.id, range=a1("A2:N")).execute(num_retries=3).get("values", [])

    def current(self, n):
        rows = self.values.get(spreadsheetId=self.id, range=a1(f"A{n}:N{n}")).execute(num_retries=3).get("values", [])
        return pad(rows[0] if rows else [])

    def write(self, n, url, meta, result=None):
        # Never replace the user's A column or an already populated transcript.
        current = self.current(n)
        if current[0].strip() != url or current[2].strip():
            print(f"Row {n} changed during processing; not overwritten.")
            return False
        data = [{"range": a1(f"F{n}:N{n}"), "values": [meta]}]
        if result is not None:
            data.append({"range": a1(f"B{n}:C{n}"), "values": [result]})
        self.values.batchUpdate(
            spreadsheetId=self.id, body={"valueInputOption": "RAW", "data": data}
        ).execute(num_retries=3)
        return True


def api():
    import google.auth
    from googleapiclient.discovery import build
    credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/spreadsheets"])
    return Sheet(build("sheets", "v4", credentials=credentials, cache_discovery=False),
                 os.environ["TRANSCRIPTION_SHEET_ID"])


def download(url, directory):
    out = str(Path(directory) / "source.%(ext)s")
    # Standard public media access only; no saved browser credentials, proxies,
    # or automation to challenge/evade a login or bot restriction.
    p = subprocess.run(
        ["yt-dlp", "--no-playlist", "--no-warnings", "--no-progress",
         "--restrict-filenames", "--socket-timeout", "30", "--retries", "2",
         "--fragment-retries", "2", "--write-info-json", "-f", "bestaudio/best",
         "-o", out, "--", url],
        text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=600,
    )
    if p.returncode:
        raise RuntimeError(" ".join((p.stderr or p.stdout or "音声を取得できませんでした").splitlines())[-900:])
    root = Path(directory)
    candidates = [p for p in root.iterdir() if p.is_file() and p.name.startswith("source.")
                  and not p.name.endswith((".json", ".part", ".ytdl"))]
    if not candidates:
        raise RuntimeError("音声ファイルを取得できませんでした")
    title = ""
    for info in root.glob("source*.info.json"):
        try:
            title = str(json.loads(info.read_text(encoding="utf-8")).get("title") or "")[:180]
        except (ValueError, OSError):
            pass
        break
    return max(candidates, key=lambda p: p.stat().st_size), title


def to_wav(source, directory):
    target = Path(directory) / "audio.wav"
    p = subprocess.run(
        ["ffmpeg", "-nostdin", "-y", "-i", str(source), "-vn", "-ac", "1",
         "-ar", "16000", str(target)], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        timeout=600,
    )
    if p.returncode:
        raise RuntimeError("音声変換に失敗しました")
    return target


def default_processor():
    whisper = None

    def process(url, fallback):
        nonlocal whisper
        with tempfile.TemporaryDirectory() as directory:
            source, title = download(url, directory)
            wav = to_wav(source, directory)
            if whisper is None:
                from faster_whisper import WhisperModel
                whisper = WhisperModel(MODEL, device="cpu", compute_type="int8")
            segments, _ = whisper.transcribe(str(wav), language="ja", vad_filter=True, beam_size=5)
            text = "\n".join(s.text.strip() for s in segments if s.text.strip()).strip()
        if not text:
            raise RuntimeError(MISSING_AUDIO)
        if len(text) > MAX_CELLS_TEXT:
            raise RuntimeError("文字数上限：1セルに保存できません。元ファイルを分割してください。")
        return [title or fallback, text]
    return process


def report(message, error=False):
    print(("::error::" if error else "") + message)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(message + "\n\n")


def run(sheet, process, limit=LIMIT, budget_seconds=2500):
    queue = []
    issues = []
    terminal_count = 0
    started = time.monotonic()
    for n, raw in enumerate(sheet.rows(), start=2):
        row = normalize(raw)
        url = row[0].strip()
        service = platform(url)
        if not service or row[2].strip():
            continue
        kind = f"{service} 公開URL"
        attempt = attempts(row)
        action = disposition(row)
        if action == "terminal":
            terminal_count += 1
            continue
        if action in ("blocked", "exhausted"):
            blocked = action == "blocked"
            status = "要対応：取得制限" if blocked else "要対応：3回失敗"
            count = max(1, attempt) if blocked else MAX_ATTEMPTS
            if sheet.write(n, url, state(row, status=status, attempt=count, error=row[10], kind=kind, nextstep=FALLBACK)):
                issues.append(f"{n}行目: {status}")
            continue
        if row[5] != "処理中":
            label = f"再試行待ち（{attempt}/{MAX_ATTEMPTS}）" if attempt else "処理待ち"
            if wait_minutes(first_seen(row)) >= 120:
                label = "遅延：" + label
            meta = state(row, status=label, attempt=attempt, error=row[10], kind=kind,
                         nextstep="次回の自動処理で順次実行します。")
            sheet.write(n, url, meta)
            row[12] = meta[7]
        queue.append((attempt, n, url, kind, row))

    # Fresh work first, then prior retries; one inaccessible URL never owns the queue.
    queue.sort(key=lambda job: (job[0], job[1]))
    completed = attempted = 0
    for previous, n, url, kind, row in queue[:limit]:
        if time.monotonic() - started >= budget_seconds:
            break
        attempt = previous + 1
        if not sheet.write(n, url, state(row, status="処理中", attempt=attempt,
                                         kind=kind, nextstep="音声取得・文字起こし中")):
            continue
        attempted += 1
        try:
            result = process(url, kind.replace(" 公開URL", "動画"))
        except Exception as exc:
            error = " ".join(str(exc).splitlines())[:900]
            blocked = is_access_error(error)
            too_long = "文字数上限" in error
            terminal = blocked or too_long or attempt >= MAX_ATTEMPTS
            status = ("要対応：取得制限" if blocked else "要対応：文字数上限" if too_long
                      else "要対応：3回失敗" if terminal else f"再試行待ち（{attempt}/{MAX_ATTEMPTS}）")
            nextstep = FALLBACK if terminal else "次回の自動確認で再試行します。"
            if too_long:
                nextstep = "元音声を短く分割して投入し直してください。"
            sheet.write(n, url, state(row, status=status, attempt=attempt,
                                      error=error, kind=kind, nextstep=nextstep))
            issues.append(f"{n}行目: {status}")
            continue
        if sheet.write(n, url, state(row, status=f"文字起こし完了（{kind.replace(' 公開URL', '')}／無料Whisper）",
                                     attempt=attempt, kind=kind, nextstep="完了"), result):
            completed += 1

    report(f"SNS文字起こし: 待機 {len(queue)}件 / 実行 {attempted}件 / 完了 {completed}件 / 未着手上限 {len(queue) - attempted}件 / 既知の要対応 {terminal_count}件")
    for issue in issues:
        report(issue, error=True)
    # Report newly failed work to GitHub Actions instead of a misleading green run.
    return 1 if issues else 0


if __name__ == "__main__":
    raise SystemExit(run(api(), default_processor()))
