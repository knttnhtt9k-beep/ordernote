#!/usr/bin/env python3
"""Free, unattended transcription worker.

Runs in GitHub Actions. It reads new audio/video files from one Google Drive
folder, transcribes them locally with Whisper, and writes the result to the
specified Google Sheet. No paid transcription API is called.
"""
from __future__ import annotations

import io
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from urllib.parse import urlparse, parse_qs


SHEET_ID = os.getenv("TRANSCRIPTION_SHEET_ID", "")
FOLDER_ID = os.getenv("TRANSCRIPTION_DRIVE_FOLDER_ID", "")
TAB = os.getenv("TRANSCRIPTION_SHEET_TAB", "文字起こし")
MODEL = os.getenv("WHISPER_MODEL", "small")
MAX_FILES = int(os.getenv("MAX_FILES_PER_RUN", "4"))
JST = ZoneInfo("Asia/Tokyo")

SCOPES = ["https://www.googleapis.com/auth/drive.readonly", "https://www.googleapis.com/auth/spreadsheets"]
MEDIA_TYPES = ("audio/", "video/")
HEADERS = [
    "動画・音声URL", "動画タイトル", "文字起こし全文", "キーワード", "要約", "ステータス",
    "処理日時", "処理済みURL", "入力種別", "実行回数", "エラー詳細", "次回対応",
    "投入日時", "処理待ち時間",
]


def now() -> datetime:
    return datetime.now(timezone.utc).astimezone(JST)


def now_jst() -> str:
    return now().strftime("%Y-%m-%d %H:%M")


def to_jst(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(JST)


def waiting_time(value: str) -> tuple[str, bool]:
    seconds = max(0, int((now() - to_jst(value)).total_seconds()))
    if seconds < 3600:
        return f"{max(1, seconds // 60)}分", False
    hours, remainder = divmod(seconds // 60, 60)
    return f"{hours}時間{remainder}分", seconds >= 7200


def sheet_row(values: list[list[str]], file_id: str) -> int | None:
    for index, row in enumerate(values[1:], start=2):
        if not row:
            continue
        try:
            url = urlparse(str(row[0]))
            if url.hostname != "drive.google.com" or url.scheme not in ("https", "http"):
                continue
        except ValueError:
            continue
        parts = url.path.split("/")
        if (len(parts) >= 4 and parts[1:3] == ["file", "d"] and parts[3] == file_id
                or parse_qs(url.query).get("id") == [file_id]):
            return index
    return None


def compact_summary(text: str) -> tuple[str, str]:
    clean = re.sub(r"\s+", " ", text).strip()
    sentences = re.split(r"(?<=[。！？])", clean)
    summary = "".join(s for s in sentences if s.strip())[:420]
    words = re.findall(r"[一-龠ぁ-んァ-ヶー]{2,}", clean)
    stop = {"これ", "それ", "ため", "こと", "よう", "もの", "です", "ます", "さん", "いる", "ある", "する"}
    ranked: list[str] = []
    for word in words:
        if word not in stop and word not in ranked:
            ranked.append(word)
    return summary or "要約を生成できませんでした。", "、".join(ranked[:8])


def update(sheets, row: int, values: list[str]) -> bool:
    # Only update a still-matching row; do not overwrite a new URL or a transcript.
    current = sheets.spreadsheets().values().get(
        spreadsheetId=SHEET_ID, range=f"'{TAB}'!A{row}:N{row}"
    ).execute(num_retries=3).get("values", [])
    current = list(current[0]) if current else []
    current += [""] * (len(HEADERS) - len(current))
    file_id = values[0].split("/d/")[1].split("/")[0]
    if sheet_row([[], current], file_id) is None or str(current[2]).strip():
        print(f"Row {row} changed during processing; not overwritten.")
        return False
    values = list(values)
    for col in (3, 4):
        if current[col]:
            values[col] = current[col]
    sheets.spreadsheets().values().update(
        spreadsheetId=SHEET_ID,
        range=f"'{TAB}'!B{row}:N{row}",
        valueInputOption="RAW",
        body={"values": [values[1:]]},
    ).execute(num_retries=3)
    return True


def append(sheets, values: list[str]) -> None:
    sheets.spreadsheets().values().append(
        spreadsheetId=SHEET_ID,
        range=f"'{TAB}'!A:N",
        valueInputOption="RAW",
        insertDataOption="INSERT_ROWS",
        body={"values": [values]},
    ).execute()


def download(drive, file_id: str, target: Path) -> None:
    from googleapiclient.http import MediaIoBaseDownload
    request = drive.files().get_media(fileId=file_id)
    with target.open("wb") as out:
        downloader = MediaIoBaseDownload(out, request)
        done = False
        while not done:
            _, done = downloader.next_chunk(num_retries=3)


def to_wav(source: Path, output: Path) -> None:
    subprocess.run(
        ["ffmpeg", "-nostdin", "-y", "-i", str(source), "-vn", "-ac", "1", "-ar", "16000", str(output)],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        timeout=600,
    )


def main() -> None:
    import google.auth
    from faster_whisper import WhisperModel
    from google.oauth2 import service_account
    from googleapiclient.discovery import build

    if not SHEET_ID or not FOLDER_ID:
        raise RuntimeError("Missing transcription sheet or Drive folder ID")
    # GitHub Actions uses short-lived OIDC credentials. A JSON key is optional
    # for local maintenance only and is never required in production.
    key_json = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON")
    if key_json:
        import json
        credentials = service_account.Credentials.from_service_account_info(
            json.loads(key_json), scopes=SCOPES
        )
    else:
        credentials, _ = google.auth.default(scopes=SCOPES)

    drive = build("drive", "v3", credentials=credentials, cache_discovery=False)
    sheets = build("sheets", "v4", credentials=credentials, cache_discovery=False)
    existing = sheets.spreadsheets().values().get(
        spreadsheetId=SHEET_ID, range=f"'{TAB}'!A:N"
    ).execute().get("values", [])
    if not existing:
        sheets.spreadsheets().values().update(
            spreadsheetId=SHEET_ID, range=f"'{TAB}'!A1:N1", valueInputOption="RAW", body={"values": [HEADERS]}
        ).execute()
        existing = [HEADERS]
    elif len(existing[0]) < len(HEADERS):
        sheets.spreadsheets().values().update(
            spreadsheetId=SHEET_ID, range=f"'{TAB}'!A1:N1", valueInputOption="RAW", body={"values": [HEADERS]}
        ).execute()
        existing[0] = HEADERS

    files = []
    token = None
    while True:
        options = dict(q=f"'{FOLDER_ID}' in parents and trashed = false",
                       fields="nextPageToken,files(id,name,mimeType,modifiedTime,size)",
                       orderBy="modifiedTime asc", pageSize=100)
        if token:
            options["pageToken"] = token
        response = drive.files().list(**options).execute(num_retries=3)
        files.extend(response.get("files", []))
        token = response.get("nextPageToken")
        if not token:
            break
    media_files = [f for f in files if f.get("mimeType", "").startswith(MEDIA_TYPES)]

    # Every discovered file is visible in the sheet immediately, including files
    # waiting behind the per-run processing limit.
    pending = []
    issues = []
    for item in media_files:
        file_id, name = item["id"], item["name"]
        url = f"https://drive.google.com/file/d/{file_id}/view"
        uploaded = to_jst(item["modifiedTime"]).strftime("%Y-%m-%d %H:%M")
        wait, delayed = waiting_time(item["modifiedTime"])
        row = sheet_row(existing, file_id)
        old = list(existing[row - 1]) if row else []
        old += [""] * (len(HEADERS) - len(old))
        complete = bool(str(old[2]).strip())
        if complete:
            continue
        # Replacing a failed public URL with this Drive URL is an explicit
        # new source, so inherited SNS retry counts must not prevent recovery.
        if old[7] and sheet_row([[], [old[7]]], file_id) is None:
            old[5:14] = [""] * 9
        retries = int(old[9]) if str(old[9]).isdigit() else 0
        if retries >= 3:
            if old[5] == "処理中":
                failed = [url, name, "", "", "", "要確認：3回連続エラー", now_jst(), url,
                          "Google Drive投入", str(retries), "前回の処理が中断されました。",
                          "元動画・音声ファイルを確認してください。", uploaded, wait]
                if update(sheets, row, failed):
                    issues.append(f"{row}行目: 3回処理失敗")
            continue

        status = f"遅延：待機{wait}" if delayed else f"待機中：{wait}"
        next_step = f"投入から{wait}待機中。次回の自動実行で順次処理します。"
        waiting = [url, name, "", "", "", status, now_jst(), url, "Google Drive投入", str(retries), old[10], next_step, uploaded, wait]
        if row:
            if not update(sheets, row, waiting):
                continue
            existing[row - 1] = waiting
        else:
            append(sheets, waiting)
            # Drive append may skip empty rows; use actual sheet row positions.
            existing = sheets.spreadsheets().values().get(
                spreadsheetId=SHEET_ID, range=f"'{TAB}'!A:N"
            ).execute(num_retries=3).get("values", [])
            row = sheet_row(existing, file_id)
            if row is None:
                raise RuntimeError("Drive item was appended but could not be located.")
        pending.append((retries, item))

    if not pending:
        print("No untranscribed files.")
        if issues:
            raise SystemExit(1)
        return

    model = None
    pending.sort(key=lambda entry: entry[0])
    for _, item in pending[:MAX_FILES]:
        file_id, name = item["id"], item["name"]
        url = f"https://drive.google.com/file/d/{file_id}/view"
        uploaded = to_jst(item["modifiedTime"]).strftime("%Y-%m-%d %H:%M")
        wait, _ = waiting_time(item["modifiedTime"])
        row = sheet_row(existing, file_id)
        if row is None:
            continue
        old = list(existing[row - 1])
        old += [""] * (len(HEADERS) - len(old))
        attempt = (int(old[9]) if str(old[9]).isdigit() else 0) + 1
        base = [url, name, "", "", "", "処理中", now_jst(), url, "Google Drive投入", str(attempt), "", "文字起こしを実行中です。", uploaded, wait]
        if not update(sheets, row, base):
            continue
        existing[row - 1] = base
        try:
            if model is None:
                model = WhisperModel(MODEL, device="cpu", compute_type="int8")
            with tempfile.TemporaryDirectory() as directory:
                raw = Path(directory) / "source"
                wav = Path(directory) / "audio.wav"
                download(drive, file_id, raw)
                to_wav(raw, wav)
                segments, _ = model.transcribe(str(wav), language="ja", vad_filter=True, beam_size=5)
                text = "\n".join(segment.text.strip() for segment in segments).strip()
            if not text:
                raise RuntimeError("音声を認識できませんでした")
            if len(text) > 49000:
                raise RuntimeError("文字数上限：1セルに保存できません。元ファイルを分割してください。")
            summary, keywords = compact_summary(text)
            done = [url, name, text, keywords, summary, "文字起こし完了（無料Whisper）", now_jst(), url, "Google Drive投入", str(attempt), "", "完了：元ファイルはDriveに保存されています。", uploaded, wait]
            if update(sheets, row, done):
                print(f"DONE: row {row}")
        except Exception as exc:
            next_step = "次回の自動実行で再試行します。" if attempt < 3 else "3回連続で失敗しました。元動画・音声ファイルが再生できるか確認してください。"
            status = "要再実行：処理エラー" if attempt < 3 else "要確認：3回連続エラー"
            failed = [url, name, "", "", "", status, now_jst(), url, "Google Drive投入", str(attempt), str(exc)[:400], next_step, uploaded, wait]
            update(sheets, row, failed)
            message = f"Drive文字起こし {row}行目: {status}"
            issues.append(message)
            print(f"::error::{message}", file=sys.stderr)

    if issues:
        summary_path = os.getenv("GITHUB_STEP_SUMMARY")
        if summary_path:
            with open(summary_path, "a", encoding="utf-8") as out:
                out.write("Drive文字起こしエラー：\n\n" + "\n".join(issues) + "\n")
        raise SystemExit(1)


if __name__ == "__main__":
    main()

