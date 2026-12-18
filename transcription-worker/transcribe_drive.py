#!/usr/bin/env python3
"""Free, unattended transcription worker.

Runs in GitHub Actions. It reads new audio/video files from one Google Drive
folder, transcribes them locally with Whisper, and writes the result to the
specified Google Sheet. No paid transcription API is called.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from faster_whisper import WhisperModel
import google.auth
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload
import io

SHEET_ID = os.environ["TRANSCRIPTION_SHEET_ID"]
FOLDER_ID = os.environ["TRANSCRIPTION_DRIVE_FOLDER_ID"]
TAB = os.getenv("TRANSCRIPTION_SHEET_TAB", "文字起こし")
MODEL = os.getenv("WHISPER_MODEL", "small")
MAX_FILES = int(os.getenv("MAX_FILES_PER_RUN", "2"))

SCOPES = ["https://www.googleapis.com/auth/drive.readonly", "https://www.googleapis.com/auth/spreadsheets"]
MEDIA_TYPES = ("audio/", "video/")
HEADERS = [
    "動画・音声URL", "動画タイトル", "文字起こし全文", "キーワード", "要約", "ステータス",
    "処理日時", "処理済みURL", "入力種別", "実行回数", "エラー詳細", "次回対応",
]


def now_jst() -> str:
    return datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")


def sheet_row(values: list[list[str]], file_id: str) -> int | None:
    needle = f"/d/{file_id}"
    for index, row in enumerate(values[1:], start=2):
        if row and needle in row[0]:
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


def update(sheets, row: int, values: list[str]) -> None:
    sheets.spreadsheets().values().update(
        spreadsheetId=SHEET_ID,
        range=f"'{TAB}'!A{row}:L{row}",
        valueInputOption="RAW",
        body={"values": [values]},
    ).execute()


def append(sheets, values: list[str]) -> None:
    sheets.spreadsheets().values().append(
        spreadsheetId=SHEET_ID,
        range=f"'{TAB}'!A:L",
        valueInputOption="RAW",
        insertDataOption="INSERT_ROWS",
        body={"values": [values]},
    ).execute()


def download(drive, file_id: str, target: Path) -> None:
    request = drive.files().get_media(fileId=file_id)
    with target.open("wb") as out:
        downloader = MediaIoBaseDownload(out, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()


def to_wav(source: Path, output: Path) -> None:
    subprocess.run(
        ["ffmpeg", "-nostdin", "-y", "-i", str(source), "-vn", "-ac", "1", "-ar", "16000", str(output)],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )


def main() -> None:
    # GitHub Actions uses short-lived OIDC credentials.  A JSON key remains
    # supported only for local maintenance, never required in production.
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
        spreadsheetId=SHEET_ID, range=f"'{TAB}'!A:L"
    ).execute().get("values", [])
    if not existing:
        sheets.spreadsheets().values().update(
            spreadsheetId=SHEET_ID, range=f"'{TAB}'!A1:L1", valueInputOption="RAW", body={"values": [HEADERS]}
        ).execute()
        existing = [HEADERS]

    files = drive.files().list(
        q=f"'{FOLDER_ID}' in parents and trashed = false",
        fields="files(id,name,mimeType,modifiedTime,size)",
        orderBy="modifiedTime asc",
        pageSize=100,
    ).execute().get("files", [])
    targets = [f for f in files if f.get("mimeType", "").startswith(MEDIA_TYPES)]
    pending = []
    for item in targets:
        row = sheet_row(existing, item["id"])
        old = existing[row - 1] if row else []
        complete = len(old) > 2 and old[2].strip()
        retries = int(old[9]) if len(old) > 9 and old[9].isdigit() else 0
        # Three failed executions require a human to inspect the source file.
        if not complete and retries < 3:
            pending.append(item)
    targets = pending
    if not targets:
        print("No untranscribed files.")
        return

    model = WhisperModel(MODEL, device="cpu", compute_type="int8")
    for item in targets[:MAX_FILES]:
        file_id, name = item["id"], item["name"]
        url = f"https://drive.google.com/file/d/{file_id}/view"
        row = sheet_row(existing, file_id)
        attempt = 1
        if row:
            old = existing[row - 1]
            attempt = (int(old[9]) if len(old) > 9 and old[9].isdigit() else 0) + 1
        base = [url, name, "", "", "", "処理中", now_jst(), url, "Google Drive投入", str(attempt), "", ""]
        if row:
            update(sheets, row, base)
        else:
            append(sheets, base)
            row = len(existing) + 1
            existing.append(base)
        try:
            with tempfile.TemporaryDirectory() as directory:
                raw = Path(directory) / "source"
                wav = Path(directory) / "audio.wav"
                download(drive, file_id, raw)
                to_wav(raw, wav)
                segments, _ = model.transcribe(str(wav), language="ja", vad_filter=True, beam_size=5)
                text = "\n".join(segment.text.strip() for segment in segments).strip()
            if not text:
                raise RuntimeError("音声を認識できませんでした")
            summary, keywords = compact_summary(text)
            done = [url, name, text, keywords, summary, "文字起こし完了（無料Whisper）", now_jst(), url, "Google Drive投入", str(attempt), "", "完了：元ファイルはDriveに保存されています。"]
            update(sheets, row, done)
            print(f"DONE: {name}")
        except Exception as exc:
            next_step = "次回の自動実行で再試行します。" if attempt < 3 else "3回連続で失敗しました。元動画・音声ファイルが再生できるか確認してください。"
            status = "要再実行：処理エラー" if attempt < 3 else "要確認：3回連続エラー"
            failed = [url, name, "", "", "", status, now_jst(), url, "Google Drive投入", str(attempt), str(exc)[:400], next_step]
            update(sheets, row, failed)
            print(f"FAILED: {name}: {exc}", file=sys.stderr)


if __name__ == "__main__":
    main()
