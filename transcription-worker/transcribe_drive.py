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
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from urllib.parse import urlparse, parse_qs
from queue_safety import Archive, drive_id, key_for_drive, utf16_units, CHUNK_UNITS
from isolated_media import isolated, DEFAULT_SECONDS
from transcript_metadata import extract_metadata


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


def sheet_rows(values, file_id):
    return [index for index,row in enumerate(values[1:],2) if row and drive_id(row[0])==file_id]

def sheet_row(values: list[list[str]], file_id: str) -> int | None:
    matches=sheet_rows(values,file_id)
    return matches[0] if matches else None


def update(sheets, row: int, values: list[str]) -> bool:
    # Only update a still-matching row; do not overwrite a new URL or a transcript.
    current = sheets.spreadsheets().values().get(
        spreadsheetId=SHEET_ID, range=f"'{TAB}'!A{row}:N{row}", valueRenderOption="FORMULA"
    ).execute(num_retries=3).get("values", [])
    current = list(current[0]) if current else []
    current += [""] * (len(HEADERS) - len(current))
    file_id = values[0].split("/d/")[1].split("/")[0]
    if sheet_row([[], current], file_id) is None or str(current[2]).strip():
        print(f"Row {row} changed during processing; not overwritten.")
        return False
    data = [
        {"range": f"'{TAB}'!B{row}:C{row}", "values": [values[1:3]]},
        {"range": f"'{TAB}'!F{row}:N{row}", "values": [values[5:14]]},
    ]
    # Metadata is filled only when the cell has no user-entered value/formula.
    # A formula that displays an empty string is not an empty input cell.
    for col in (3, 4):
        if current[col] in ("", None) and values[col]:
            data.append({"range": f"'{TAB}'!{chr(65+col)}{row}", "values": [[values[col]]]})
    sheets.spreadsheets().values().batchUpdate(
        spreadsheetId=SHEET_ID, body={"valueInputOption": "RAW", "data": data}
    ).execute(num_retries=3)
    if values[2]:
        try:
            from transcript_layout import set_transcript_row_height
            set_transcript_row_height(sheets, SHEET_ID, TAB, row, values[0], values[2])
        except Exception as exc:
            # A presentation failure must not invalidate a saved transcript.
            print(f"::warning::{row}行目: 行表示の自動調整を確認できません ({type(exc).__name__})")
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
    request = drive.files().get_media(fileId=file_id,supportsAllDrives=True)
    with target.open("wb") as out:
        downloader = MediaIoBaseDownload(out, request)
        done = False
        while not done:
            _, done = downloader.next_chunk(num_retries=3)
            if out.tell()>900*1024*1024:
                raise RuntimeError("ファイル容量上限：元動画を短いファイルに分割してください。")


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
    from google.oauth2 import service_account
    from googleapiclient.discovery import build

    if not SHEET_ID or not FOLDER_ID:
        raise RuntimeError("Missing transcription sheet or Drive folder ID")
    key_json=os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON")
    if key_json:
        import json
        credentials=service_account.Credentials.from_service_account_info(json.loads(key_json),scopes=SCOPES)
    else:
        credentials,_=google.auth.default(scopes=SCOPES)
    drive=build("drive","v3",credentials=credentials,cache_discovery=False)
    sheets=build("sheets","v4",credentials=credentials,cache_discovery=False)
    archive=Archive(sheets,SHEET_ID)
    started=time.monotonic()
    issues=[]

    def read_rows():
        return sheets.spreadsheets().values().get(spreadsheetId=SHEET_ID,range=f"'{TAB}'!A:N").execute(num_retries=3).get("values",[])

    def safe_update(row,values):
        try:
            return update(sheets,row,values)
        except Exception as exc:
            issues.append(f"{row}行目: Sheets書込み失敗（{type(exc).__name__}）")
            return False

    def normalized(row):
        r=["" if x is None else str(x) for x in row]
        return r+[""]*max(0,len(HEADERS)-len(r))

    def retry_count(old,file_id):
        if old[5]=="再処理希望" or (old[7] and drive_id(old[7])!=file_id):
            return 0
        return int(old[9]) if old[9].isdigit() else 0

    def prior_error(old,file_id):
        return "" if old[5]=="再処理希望" or (old[7] and drive_id(old[7])!=file_id) else old[10]

    def status_row(item,status,attempt,error="",step="",text="",title=None,keywords="",summary=""):
        file_id=item["id"]
        url=f"https://drive.google.com/file/d/{file_id}/view"
        modified=item.get("modifiedTime")
        submitted=to_jst(modified).strftime("%Y-%m-%d %H:%M") if modified else now_jst()
        wait=waiting_time(modified)[0] if modified else ""
        return [url,title or item.get("name") or "Drive動画",text,keywords,summary,status,now_jst(),url,
                "Google Drive投入",str(attempt),error[:400],step,submitted,wait]

    def checkpoint(item):
        try:
            return archive.load(key_for_drive(item["id"],item.get("modifiedTime","")))
        except Exception:
            return None

    def finish(item,targets,attempt,result):
        title,text=result
        key=key_for_drive(item["id"],item.get("modifiedTime",""))
        try:
            title,text=archive.save(key,title,text)
            display,step=archive.display(key,title,text)
        except Exception:
            if utf16_units(text)>CHUNK_UNITS:
                raise RuntimeError("全文保存庫への書込み失敗。全文はまだ保存されていません。")
            display,step=text,"完了（保存庫への二重保存は未確認）"
            print("::warning::保存庫の書込みに失敗したためメインシートへ直接保存します。")
        keywords,summary=extract_metadata(text)
        for n in targets:
            safe_update(n,status_row(item,"文字起こし完了（無料Whisper）",attempt,step=step,text=display,title=title,
                                     keywords=keywords,summary=summary))

    existing=read_rows()
    if not existing:
        sheets.spreadsheets().values().update(spreadsheetId=SHEET_ID,range=f"'{TAB}'!A1:N1",
          valueInputOption="RAW",body={"values":[HEADERS]}).execute(num_retries=3)
        existing=[HEADERS]

    files={}
    token=None
    while True:
        options=dict(q=f"'{FOLDER_ID}' in parents and trashed = false",
                     fields="nextPageToken,files(id,name,mimeType,modifiedTime,size)",
                     orderBy="modifiedTime asc",pageSize=100,supportsAllDrives=True,includeItemsFromAllDrives=True)
        if token:
            options["pageToken"]=token
        page=drive.files().list(**options).execute(num_retries=3)
        for item in page.get("files",[]):
            if item.get("mimeType","").startswith(MEDIA_TYPES):
                files[item["id"]]=item
        token=page.get("nextPageToken")
        if not token:
            break

    # Process Drive URLs explicitly entered in this queue even if the file was
    # not placed in the intake folder. Access remains subject to existing permissions.
    for n,raw in enumerate(existing[1:],2):
        row=normalized(raw)
        fid=drive_id(row[0])
        if not fid or fid in files or row[2].strip():
            continue
        if row[5].startswith("要対応：Drive") and drive_id(row[7])==fid:
            continue
        try:
            item=drive.files().get(fileId=fid,fields="id,name,mimeType,modifiedTime,size,trashed",supportsAllDrives=True).execute(num_retries=3)
            if item.get("trashed") or not item.get("mimeType","").startswith(MEDIA_TYPES):
                raise RuntimeError("音声・動画ファイルではない、または削除済みです。")
            files[fid]=item
        except Exception as exc:
            err=str(exc)
            code=getattr(getattr(exc,"resp",None),"status",None)
            count=retry_count(row,fid)+1
            terminal=code in (401,403,404) or "音声・動画ファイルではない" in err or count>=3
            status="要対応：Drive権限・ファイル確認" if terminal else f"再試行待ち：Drive情報取得（{count}/3）"
            item={"id":fid,"name":row[1] or "Drive動画"}
            safe_update(n,status_row(item,status,count,error=err,step="共有権限とファイルを確認し、修正後F列を再処理希望にしてください。" if terminal else "次回の自動確認で再試行します。"))
            issues.append(f"{n}行目: {status}")

    pending=[]
    for item in files.values():
        fid=item["id"]
        all_rows=sheet_rows(existing,fid)
        if not all_rows:
            waiting=status_row(item,"処理待ち",0,step="次回の自動実行で順次処理します。")
            try:
                append(sheets,waiting)
            except Exception:
                # Never blindly repeat an uncertain append.
                existing=read_rows()
                if not sheet_rows(existing,fid):
                    issues.append("Drive新規行の追加失敗")
                    continue
            existing=read_rows()
            all_rows=sheet_rows(existing,fid)
            if not all_rows:
                issues.append("Drive新規行の位置確認失敗")
                continue
        targets=[n for n in all_rows if not normalized(existing[n-1])[2].strip()]
        if not targets:
            continue
        # A completed checkpoint or verified normal-text sibling row can recover
        # duplicate Drive submissions without an additional paid/CPU job.
        cached=checkpoint(item)
        if not cached:
            for n in all_rows:
                old=normalized(existing[n-1])
                if old[2].strip() and "文字起こし完了" in old[5] and "無料Whisper" in old[5] and drive_id(old[7])==fid and not old[2].startswith("【全文は"):
                    cached=(old[1] or item["name"],old[2])
                    break
        if cached:
            try:
                finish(item,targets,0,cached)
            except Exception as exc:
                issues.append(f"Drive {targets[0]}行目: {type(exc).__name__}")
            continue
        eligible=[]
        for n in targets:
            old=normalized(existing[n-1])
            same_source=drive_id(old[7])==fid
            if old[5].startswith("要対応：") and same_source:
                continue
            count=retry_count(old,fid)
            if count>=3:
                if old[5]=="処理中":
                    safe_update(n,status_row(item,"要対応：3回処理中断",count,error="前回の処理が中断されました。",
                     step="元ファイルを確認し、必要なら分割後F列を再処理希望にしてください。"))
                    issues.append(f"{n}行目: 3回処理中断")
                continue
            if int(item.get("size") or 0)>900*1024*1024:
                safe_update(n,status_row(item,"要対応：容量上限",count,error="900MiB超のファイル",
                                         step="元動画を短く分割して再投入してください。"))
                issues.append(f"{n}行目: 容量上限")
                continue
            wait,delayed=waiting_time(item["modifiedTime"])
            if safe_update(n,status_row(item,"遅延：待機"+wait if delayed else "待機中："+wait,count,
                           error=prior_error(old,fid),step="次回の自動実行で順次処理します。")):
                eligible.append((n,count))
        if eligible:
            pending.append((0 if waiting_time(item["modifiedTime"])[1] else 1,max(c for _,c in eligible),item,eligible))

    pending.sort(key=lambda entry:(entry[0],entry[1]))
    processed=0
    for _,previous,item,eligible in pending[:MAX_FILES]:
        if processed and 3600-(time.monotonic()-started)<DEFAULT_SECONDS+60:
            break
        primary=eligible[0][0]
        attempt=previous+1
        if not safe_update(primary,status_row(item,"処理中",attempt,step="文字起こしを実行中です。")):
            continue
        processed+=1
        try:
            result=isolated(item["id"],"drive",item["name"])
            finish(item,[n for n,_ in eligible],attempt,result)
        except Exception as exc:
            err=str(exc)
            oversized=any(x in err for x in ("ファイル容量上限","音声時間上限","処理時間上限"))
            status="要対応：長尺・容量上限" if oversized else "要対応：3回失敗" if attempt>=3 else "再試行待ち"
            step="元動画を短く分割して再投入してください。" if oversized else (
                 "元ファイルを確認しF列を再処理希望にしてください。" if attempt>=3 else "次回自動実行で再試行します。")
            for n,_ in eligible:
                safe_update(n,status_row(item,status,attempt,error=err,step=step))
            issues.append(f"{primary}行目: {status}")

    summary_path=os.getenv("GITHUB_STEP_SUMMARY")
    message=f"Drive文字起こし: 待機 {len(pending)}件 / 実行 {processed}件"
    print(message)
    if summary_path:
        with open(summary_path,"a",encoding="utf-8") as out:
            out.write(message+"\n\n"+"\n".join(issues)+"\n")
    for issue in issues:
        print("::error::"+issue,file=sys.stderr)
    if issues:
        raise SystemExit(1)


if __name__ == "__main__":
    main()


