#!/usr/bin/env python3
"""Process public SNS URLs without bypassing platform access restrictions."""
from __future__ import annotations

import json
import html
import os
import re
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo
from queue_safety import Archive, canonical_sns, key_for_sns, drive_id, utf16_units, CHUNK_UNITS
from isolated_media import isolated, DEFAULT_SECONDS

TAB = os.getenv("TRANSCRIPTION_SHEET_TAB", "文字起こし")
JST = ZoneInfo("Asia/Tokyo")
MAX_ATTEMPTS = 3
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
CAPTION_CHECK_MARKER = "［字幕優先v2確認済み］"
OLD_CAPTION_MARKER = "［字幕優先v1確認済み］"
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
    if row[5] == "再処理希望" and not row[2].strip():
        row[5:14] = [""] * 9
    return row


def state(row, *, status, attempt, error="", nextstep="", kind=""):
    row = pad(row)
    seen = first_seen(row)
    # Record the new strategy before a request, so the deployment only reopens
    # historical terminal YouTube access failures once, even after a crash.
    if kind.startswith("YouTube") and (status.startswith("要対応：") or status == "処理中"):
        if CAPTION_CHECK_MARKER not in nextstep:
            nextstep += CAPTION_CHECK_MARKER
    return [status, now(), row[0].strip(), kind, str(attempt), error[:900],
            nextstep, seen, wait_text(seen)]


def disposition(row):
    """Return eligible, blocked (new/legacy), exhausted, or terminal."""
    if row[5].startswith("要対応："):
        if (row[5] == "要対応：取得制限" and platform(row[0]) == "YouTube"
                and is_access_error(row[10]) and CAPTION_CHECK_MARKER not in row[11]
                and (OLD_CAPTION_MARKER not in row[11] or
                     "no supported javascript runtime" in row[10].lower())):
            return "caption_upgrade"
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
        self.service = service
        self.values = service.spreadsheets().values()
        self.id = spreadsheet_id
        self.archive = Archive(service, spreadsheet_id)

    def lookup(self,url):
        try:
            return self.archive.load(key_for_sns(url))
        except Exception:
            return None

    def prepare_result(self,url,result):
        key=key_for_sns(url)
        title,text=result[:2]
        try:
            title,text=self.archive.save(key,title,text)
        except Exception:
            if utf16_units(text)>CHUNK_UNITS:
                raise RuntimeError("全文保存庫への書込み失敗。全文はまだ保存されていません。")
            # Keep short results usable if archive access is temporarily unavailable.
            print("::warning::保存庫の書込みに失敗したため、短い本文をメインシートへ直接保存します。")
            display,step=text,"完了（保存庫への二重保存は未確認）"
        else:
            display,step=self.archive.display(key,title,text)
        # Generate from the full verified transcript, not a truncated C preview.
        # If enrichment is temporarily unavailable, keep the transcript and
        # let the independent metadata backfill retry instead of re-transcribing.
        try:
            from transcript_metadata import extract_metadata
            keywords,summary=extract_metadata(text)
        except Exception as exc:
            print(f"::warning::キーワード・要約作成を後続処理へ委任（{type(exc).__name__}）")
            keywords,summary="",""
        return [title,display,keywords,summary],step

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
            # Empty-valued formulas still belong to the user; FORMULA reads
            # distinguish them from genuinely unpopulated cells.
            formulas = self.values.get(spreadsheetId=self.id, range=a1(f"C{n}:E{n}"),
                                      valueRenderOption="FORMULA").execute(num_retries=3).get("values", [])
            raw = (list(formulas[0]) if formulas else []) + [""] * 3
            if raw[0] not in (None, ""):
                print(f"Row {n} has content or formula in C; not overwritten.")
                return False
            data.append({"range": a1(f"B{n}:C{n}"), "values": [result[:2]]})
            for index,column in ((2,"D"),(3,"E")):
                if (len(result)>index and result[index] and not current[index+1].strip()
                        and raw[index-1] in (None,"")):
                    data.append({"range":a1(f"{column}{n}"),"values":[[result[index]]]})
        self.values.batchUpdate(
            spreadsheetId=self.id, body={"valueInputOption": "RAW", "data": data}
        ).execute(num_retries=3)
        if result is not None:
            try:
                from transcript_layout import set_transcript_row_height
                set_transcript_row_height(self.service,self.id,TAB,n,url,result[1])
            except Exception as exc:
                print(f"::warning::本文の表示設定は後続処理で確認（{type(exc).__name__}）")
        return True


def api():
    import google.auth
    from googleapiclient.discovery import build
    credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/spreadsheets"])
    return Sheet(build("sheets", "v4", credentials=credentials, cache_discovery=False),
                 os.environ["TRANSCRIPTION_SHEET_ID"])


def _clean_caption(value):
    # WEBVTT may contain formatting tags AND timestamps within each cue.
    # Strip tags and normalize whitespace; decode entities only afterwards.
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]*>", "", value))).strip()


def _timestamp_ms(value):
    parts=value.replace(",", ".").split(":")
    if len(parts) not in (2,3):
        raise ValueError("invalid caption timestamp")
    return round((float(parts[-1])+60*int(parts[-2])+(3600*int(parts[-3]) if len(parts)==3 else 0))*1000)


def parse_caption(path):
    """Return clean full text and last timed cue; no timestamps in transcript.

    Rolling automatic captions repeat preceding text as they update. Only
    suppress adjacent overlapping fragments, not distinct repeated sentences.
    """
    with Path(path).open(encoding="utf-8-sig") as handle:
        data=handle.read(32*1024*1024+1)
    if len(data)>32*1024*1024:
        raise ValueError("subtitle exceeds processing limit")
    cues=[]
    if Path(path).suffix.lower()==".json3":
        payload=json.loads(data)
        for event in payload.get("events", []):
            if not isinstance(event,dict) or not event.get("segs"):
                continue
            text=_clean_caption("".join(str(s.get("utf8", "")) for s in event["segs"] if isinstance(s,dict)))
            if not text:
                continue
            start=int(event.get("tStartMs",0))
            end=start+max(0,int(event.get("dDurationMs",0)))
            cues.append((start,end,text))
    else:
        # Cue identifiers and WEBVTT header/STYLE/NOTE blocks are not text.
        for block in re.split(r"\n\s*\n", data.replace("\r\n","\n").replace("\r","\n")):
            lines=block.splitlines()
            if not lines or lines[0].startswith(("WEBVTT","STYLE","NOTE","REGION")):
                continue
            for i,line in enumerate(lines[:2]):
                m=re.match(r"^\s*((?:\d+:)?\d{2}:\d{2}[.,]\d{3})\s+-->\s+((?:\d+:)?\d{2}:\d{2}[.,]\d{3})(?:\s|$)",line+" ")
                if m:
                    text=_clean_caption(" ".join(lines[i+1:]))
                    if text:
                        cues.append((_timestamp_ms(m.group(1)),_timestamp_ms(m.group(2)),text))
                    break
    cues.sort(key=lambda c:c[0])
    result=[]
    previous=""
    prior_end=-10000
    last_end=0
    for start,end,text in cues:
        last_end=max(last_end,end)
        # Many VTT rolling cues end exactly at the next cue's start. A small
        # tolerance handles sub-second updates while not suppressing later speech.
        if previous and start<=prior_end+250:
            if text==previous:
                previous=text
                prior_end=max(prior_end,end)
                continue
            overlap=0
            for length in range(min(len(previous),len(text),500),3,-1):
                if previous[-length:]==text[:length]:
                    overlap=length
                    break
            if overlap:
                addition=text[overlap:]
                if addition.strip():
                    # Use the exact suffix rather than re-writing the former cue.
                    result[-1]+=addition
                previous=text
                prior_end=max(prior_end,end)
                continue
        result.append(text)
        previous=text
        prior_end=end
    return "\n".join(part for part in result if part.strip()).strip(),last_end


def _translated_track(entry):
    # YouTube machine translations have tlang in timedtext URLs. Such versions
    # are not original transcripts and are never saved as if they were.
    try:
        params=parse_qs(urlparse(str(entry.get("url", ""))).query)
        return "tlang" in params
    except (TypeError,ValueError):
        return True


def caption_choices(info):
    """Prefer Japanese original captions, then another native-language track.

    Original author-provided subtitles are also valid; reject machine-translated
    tracks and any format this parser cannot verify.
    """
    native=str(info.get("language") or "").lower().split("-")[0]
    choices=[]
    for source,automatic in (("subtitles",False),("automatic_captions",True)):
        groups=info.get(source) or {}
        if not isinstance(groups,dict):
            continue
        for language,tracks in groups.items():
            if not isinstance(language,str) or not re.fullmatch(r"[A-Za-z]{2,8}(?:-[A-Za-z0-9]{1,8})*",language):
                continue
            if not isinstance(tracks,list):
                continue
            supported=[t for t in tracks if isinstance(t,dict) and t.get("ext") in ("json3","vtt")]
            if not supported or any(_translated_track(t) for t in supported):
                continue
            base=language.lower().split("-")[0]
            score=(0 if base=="ja" else 1 if base==native else 2,automatic,
                   not language.endswith("-orig"),base!="en",language)
            choices.append((score,language,automatic))
    return [(lang,automatic) for _,lang,automatic in sorted(choices)]


def _caption_error(proc):
    error=" ".join((proc.stderr or "").splitlines())[-900:]
    if is_access_error(error) or "http error 429" in error.lower() or "too many requests" in error.lower():
        # Do not attempt a media request after an access challenge/rate-limit.
        # This is not evidence that the video lacks captions.
        raise RuntimeError(error)


def public_captions(url,directory):
    """Try ordinary public captions before any audio download.

    No cookies, login challenge solving, private endpoints or proxy rotation.
    Returns (title, body) only for an actual, interpretable subtitle response.
    """
    if platform(url)!="YouTube":
        return None
    common=["yt-dlp","--ignore-config","--js-runtimes","node","--no-playlist","--socket-timeout","25","--retries","1",
            "--skip-download","--no-progress"]
    try:
        info_proc=subprocess.run(common+["--dump-single-json","--",url],text=True,
                                 stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=90)
    except subprocess.TimeoutExpired:
        return None
    _caption_error(info_proc)
    if info_proc.returncode:
        return None
    try:
        info=json.loads(info_proc.stdout)
        title=str(info.get("title") or "")[:180]
        duration=float(info.get("duration") or 0)
        choices=caption_choices(info)
    except (ValueError,TypeError,AttributeError):
        return None
    # A maximum of two tracks (e.g. human Japanese, then original automatic)
    # keeps the caption strategy within the per-item process time budget.
    for i,(language,automatic) in enumerate(choices[:2]):
        root=Path(directory)/f"captions_{i}"
        root.mkdir()
        try:
            proc=subprocess.run(common+["--write-auto-subs" if automatic else "--write-subs",
                                 "--sub-langs","^"+re.escape(language)+"$","--sub-format","json3/vtt",
                                 "-o",str(root/"captions.%(ext)s"),"--",url],text=True,
                                 stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=150)
        except subprocess.TimeoutExpired:
            continue
        _caption_error(proc)
        if proc.returncode:
            continue
        for path in sorted(root.glob("captions.*")):
            if path.suffix.lower() not in (".json3",".vtt") or path.stat().st_size>32*1024*1024:
                continue
            try:
                text,last_end=parse_caption(path)
            except (ValueError,TypeError,AttributeError,OSError):
                continue
            if not any(char.isalnum() for char in text):
                continue
            # A single tiny initial fragment of a long video is not proof of
            # completed transcription. Fall back to ordinary audio extraction.
            if duration>=120 and (last_end<duration*500 or len(text.strip())<20):
                continue
            return title,text
    return None


def download(url, directory):
    out = str(Path(directory) / "source.%(ext)s")
    # Standard public media access only; no saved browser credentials, proxies,
    # or automation to challenge/evade a login or bot restriction.
    p = subprocess.run(
        ["yt-dlp", "--ignore-config", "--js-runtimes", "node", "--no-playlist", "--no-warnings", "--no-progress",
         "--restrict-filenames", "--socket-timeout", "30", "--retries", "2",
         "--fragment-retries", "2", "--max-filesize", "900M", "--write-info-json", "-f", "bestaudio/best",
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
    def process(url, fallback):
        return isolated(url, "sns", fallback)
    return process


def report(message, error=False):
    print(("::error::" if error else "") + message)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(message + "\n\n")


def run(sheet, process, limit=LIMIT, budget_seconds=2500):
    queue, issues = [], []
    terminal_count = completed = attempted = 0
    started = time.monotonic()
    raw_rows = sheet.rows()
    # Reuse only clearly completed (not partial/manual placeholder) historical SNS results.
    verified = {}
    for raw in raw_rows:
        r=pad(raw)
        if (platform(r[0]) and r[2].strip() and "文字起こし完了" in r[5]
                and any(method in r[5] for method in ("無料Whisper","公開字幕","保存庫復元"))
                and r[7] and canonical_sns(r[7])==canonical_sns(r[0]) and not r[2].startswith("【全文は")):
            method="captions" if "公開字幕" in r[5] else "whisper" if "無料Whisper" in r[5] else "archive"
            verified[canonical_sns(r[0])]=(r[1],r[2],method)

    def write(n,url,meta,result=None):
        try:
            return sheet.write(n,url,meta,result)
        except Exception as exc:
            # Do not process a row if it cannot be marked in progress; do not hide failure.
            issues.append(f"{n}行目: Sheets書込み失敗（{type(exc).__name__}）")
            return False

    def lookup(url):
        cached=verified.get(canonical_sns(url))
        if cached:
            return list(cached)
        if hasattr(sheet,"lookup"):
            result=sheet.lookup(url)
            if result:
                return list(result)+["archive"] if len(result)==2 else list(result)
        return None

    def complete(n,url,row,kind,attempt,result):
        nonlocal completed
        method=result[2] if len(result)>2 else "whisper"
        label={"captions":"公開字幕","archive":"保存庫復元"}.get(method,"無料Whisper")
        try:
            # Archive and verify before the main row. If the row update fails, the
            # next run can recover from this checkpoint without repeating Whisper.
            if hasattr(sheet,"prepare_result"):
                display,step=sheet.prepare_result(url,result)
            else:
                display,step=result[:2],"完了"
        except Exception as exc:
            return fail(n,url,row,kind,attempt,exc)
        if write(n,url,state(row,status=f"文字起こし完了（{kind.replace(' 公開URL','')}／{label}）",
                            attempt=attempt,kind=kind,nextstep=step),display):
            completed+=1
            verified[canonical_sns(url)]=[*result[:2],method]
            return True
        return False

    def fail(n,url,row,kind,attempt,exc):
        error=" ".join(str(exc).splitlines())[:900]
        blocked=is_access_error(error)
        oversized=any(x in error for x in ("ファイル容量上限","音声時間上限","処理時間上限"))
        terminal=blocked or oversized or attempt>=MAX_ATTEMPTS
        status=("要対応：取得制限" if blocked else "要対応：長尺・容量上限" if oversized
                else "要対応：3回失敗" if terminal else f"再試行待ち（{attempt}/{MAX_ATTEMPTS}）")
        step=("元動画を短く分割して再投入してください。" if oversized else FALLBACK if terminal
              else "次回の自動確認で再試行します。")
        write(n,url,state(row,status=status,attempt=attempt,error=error,kind=kind,nextstep=step))
        issues.append(f"{n}行目: {status}")
        return False

    for n,raw in enumerate(raw_rows,2):
        row=normalize(raw)
        url=row[0].strip()
        if not url or row[2].strip():
            continue
        service=platform(url)
        if not service:
            if drive_id(url):
                continue  # handled by Drive worker
            if row[5]!="要対応：URL形式":
                write(n,url,state(row,status="要対応：URL形式",attempt=0,error="対応する動画・音声URLとして認識できません。",
                                  kind="URL入力",nextstep="公開SNS投稿URLまたはDriveの音声・動画共有URLを確認してください。"))
                issues.append(f"{n}行目: URL形式")
            continue
        kind=f"{service} 公開URL"
        attempt=attempts(row)
        # Recover already saved text even if a previous write failed at attempt 3.
        cached=lookup(url)
        if cached:
            complete(n,url,row,kind,attempt,cached)
            continue
        action=disposition(row)
        if action=="caption_upgrade":
            # Leave the terminal row untouched until actually selected in the
            # time budget. Mark the new strategy only immediately before retry.
            queue.append((min(attempt,MAX_ATTEMPTS-1),n,url,kind,row))
            continue
        if action=="terminal":
            terminal_count+=1
            continue
        if action in ("blocked","exhausted"):
            blocked=action=="blocked"
            status="要対応：取得制限" if blocked else "要対応：3回失敗"
            count=max(1,attempt) if blocked else MAX_ATTEMPTS
            if write(n,url,state(row,status=status,attempt=count,error=row[10],kind=kind,nextstep=FALLBACK)):
                issues.append(f"{n}行目: {status}")
            continue
        if row[5]!="処理中":
            label=f"再試行待ち（{attempt}/{MAX_ATTEMPTS}）" if attempt else "処理待ち"
            if wait_minutes(first_seen(row))>=120:
                label="遅延："+label
            meta=state(row,status=label,attempt=attempt,error=row[10],kind=kind,nextstep="次回の自動処理で順次実行します。")
            if not write(n,url,meta):
                continue
            row[12]=meta[7]
        queue.append((attempt,n,url,kind,row))

    # Aged retries get priority once 4h old, so continuous fresh work cannot starve them.
    queue.sort(key=lambda job:(0 if wait_minutes(first_seen(job[4]))>=240 else 1,job[0],job[1]))
    for previous,n,url,kind,row in queue[:limit]:
        remaining=budget_seconds-(time.monotonic()-started)
        if remaining<0 or (attempted and remaining<DEFAULT_SECONDS+60):
            break
        cached=lookup(url)
        if cached:
            complete(n,url,row,kind,previous,cached)
            continue
        attempt=previous+1
        processing_hint="公開字幕を優先確認・必要時に音声文字起こし" if kind.startswith("YouTube") else "音声取得・文字起こし中"
        if not write(n,url,state(row,status="処理中",attempt=attempt,kind=kind,nextstep=processing_hint)):
            continue
        attempted+=1
        try:
            result=process(url,kind.replace(" 公開URL","動画"))
        except Exception as exc:
            fail(n,url,row,kind,attempt,exc)
            continue
        complete(n,url,row,kind,attempt,result)

    report(f"SNS文字起こし: 待機 {len(queue)}件 / 実行 {attempted}件 / 完了 {completed}件 / 既知の要対応 {terminal_count}件")
    for issue in issues:
        report(issue,error=True)
    return 1 if issues else 0


if __name__ == "__main__":
    raise SystemExit(run(api(), default_processor()))

