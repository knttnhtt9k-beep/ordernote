"""Shared guardrails for the unattended transcription queue."""
from __future__ import annotations
import hashlib
import os
from urllib.parse import urlparse, parse_qs
from datetime import datetime
from zoneinfo import ZoneInfo

ARCHIVE_TITLE = "文字起こし保存庫"
ARCHIVE_HEADERS = ["処理キー", "本文SHA256", "分割番号", "総分割数", "動画タイトル", "保存日時(JST)", "全文（連結用）"]
CHUNK_UNITS = 40000

def hash_text(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()

def utf16_units(value):
    return len(value.encode("utf-16-le")) // 2

def split_text(text, limit=CHUNK_UNITS):
    """Conservative Sheets limit, including supplementary Unicode characters."""
    if limit < 2:
        raise ValueError("limit must allow an entire Unicode character")
    parts, current, units = [], [], 0
    for char in text:
        n = 2 if ord(char) > 0xFFFF else 1
        if units + n > limit:
            parts.append("".join(current))
            current, units = [], 0
        current.append(char)
        units += n
    if current:
        parts.append("".join(current))
    return parts

def canonical_sns(url):
    try:
        p = urlparse(url)
        host = (p.hostname or "").lower()
        path = p.path.rstrip("/")
    except ValueError:
        return url
    if host in {"youtu.be", "youtube.com", "www.youtube.com", "m.youtube.com"}:
        video = (p.path.lstrip("/").split("/")[0] if host == "youtu.be" else
                 p.path.split("/")[2] if p.path.startswith("/shorts/") and len(p.path.split("/")) > 2
                 else (parse_qs(p.query).get("v") or [""])[0])
        if video:
            return "youtube:" + video
    if host in {"instagram.com", "www.instagram.com"}:
        parts = path.split("/")
        if len(parts) >= 3 and parts[1] in {"reel", "reels", "p"}:
            return "instagram:" + parts[2]
    if host in {"x.com", "www.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"}:
        parts = path.split("/")
        if "status" in parts and parts.index("status")+1 < len(parts):
            return "x:" + parts[parts.index("status")+1]
    # Do not strip meaningful query params for other platforms.
    return url

def drive_id(url):
    try:
        p = urlparse(str(url))
        if p.scheme not in ("http", "https") or p.hostname != "drive.google.com":
            return None
        parts = p.path.split("/")
        if len(parts) >= 4 and parts[1:3] == ["file", "d"]:
            return parts[3] or None
        values = parse_qs(p.query).get("id", [])
        return values[0] if len(values) == 1 else None
    except ValueError:
        return None

def key_for_sns(url):
    return hash_text("sns:" + canonical_sns(url))

def key_for_drive(file_id, modified):
    return hash_text("drive:" + file_id + ":" + modified)

def a1(tab, cells):
    return "'" + tab.replace("'", "''") + "'!" + cells

def ensure_owned_tab(service, spreadsheet_id, title, headers):
    """Create only the named system tab; never overwrite an unrelated tab."""
    response = service.spreadsheets().get(
        spreadsheetId=spreadsheet_id, fields="sheets(properties(sheetId,title))"
    ).execute(num_retries=3)
    matches = [s["properties"] for s in response.get("sheets", []) if s["properties"]["title"] == title]
    values = service.spreadsheets().values()
    if not matches:
        response = service.spreadsheets().batchUpdate(
            spreadsheetId=spreadsheet_id, body={"requests":[{"addSheet":{"properties":{
                "title": title, "gridProperties": {"rowCount": 1000, "columnCount": max(8,len(headers)), "frozenRowCount": 1}
            }}}]}
        ).execute()
        sid = response["replies"][0]["addSheet"]["properties"]["sheetId"]
        values.update(spreadsheetId=spreadsheet_id, range=a1(title,"A1:"+chr(64+len(headers))+"1"),
                      valueInputOption="RAW", body={"values":[headers]}).execute(num_retries=3)
        return sid
    found = values.get(spreadsheetId=spreadsheet_id, range=a1(title,"A1:"+chr(64+len(headers))+"1")).execute(num_retries=3).get("values",[])
    if not found:
        # Recover from an interrupted initial tab creation only when the reserved
        # system tab is empty; never overwrite another tab's data.
        contents=values.get(spreadsheetId=spreadsheet_id,range=a1(title,"A:H")).execute(num_retries=3).get("values",[])
        if contents:
            raise RuntimeError(title + "に予期しないデータがあるため更新を停止しました。")
        values.update(spreadsheetId=spreadsheet_id,range=a1(title,"A1:"+chr(64+len(headers))+"1"),
                      valueInputOption="RAW",body={"values":[headers]}).execute(num_retries=3)
        found=[headers]
    if found != [headers]:
        raise RuntimeError(title + "のヘッダーが想定と異なるため安全のため更新を停止しました。")
    return matches[0]["sheetId"]

class Archive:
    """Same spreadsheet, no external sharing or public Actions artifacts.

    A complete checkpoint is verified by reconstructing all numbered chunks and
    checking SHA256. Partial writes are not treated as a correct result.
    """
    def __init__(self, service, spreadsheet_id):
        self.service, self.id = service, spreadsheet_id
        self.values = service.spreadsheets().values()
        self.sid = None
        self._index = None

    def ensure(self):
        if self.sid is None:
            self.sid = ensure_owned_tab(self.service, self.id, ARCHIVE_TITLE, ARCHIVE_HEADERS)

    def index(self):
        self.ensure()
        if self._index is None:
            self._index = self.values.get(spreadsheetId=self.id, range=a1(ARCHIVE_TITLE,"A2:F")).execute(num_retries=3).get("values", [])
        return self._index

    def load(self, key):
        groups = {}
        for number, row in enumerate(self.index(), 2):
            if len(row) < 5 or row[0] != key:
                continue
            try:
                part, total = int(row[2]), int(row[3])
            except (ValueError, TypeError):
                continue
            if not 1 <= part <= total <= 1000:
                continue
            ident = (row[1], total, row[4])
            groups.setdefault(ident, {})[part] = number
        for (digest, total, title), rows in reversed(list(groups.items())):
            if len(rows) != total:
                continue
            ranges = [a1(ARCHIVE_TITLE, f"G{rows[i]}") for i in range(1,total+1)]
            chunks=[]
            for start in range(0,len(ranges),50):
                result = self.values.batchGet(spreadsheetId=self.id, ranges=ranges[start:start+50]).execute(num_retries=3)
                for cell in result.get("valueRanges", []):
                    data=cell.get("values", [])
                    chunks.append(str(data[0][0]) if data and data[0] else "")
            text="".join(chunks)
            if len(chunks)==total and text and hash_text(text)==digest:
                return title,text
        return None

    def save(self, key, title, text):
        if not text:
            raise ValueError("empty transcript")
        existing=self.load(key)
        if existing:
            return existing
        chunks=split_text(text)
        digest=hash_text(text)
        stamp=datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y-%m-%d %H:%M")
        rows=[[key,digest,str(i),str(len(chunks)),title,stamp,chunk] for i,chunk in enumerate(chunks,1)]
        try:
            # Append is not blindly retried: uncertain success is resolved by read-back.
            self.values.append(spreadsheetId=self.id, range=a1(ARCHIVE_TITLE,"A:G"),
                               valueInputOption="RAW", insertDataOption="INSERT_ROWS",
                               body={"values":rows}).execute()
        except Exception:
            self._index=None
            verified=self.load(key)
            if verified:
                return verified
            raise
        self._index=None
        verified=self.load(key)
        if not verified or hash_text(verified[1]) != digest:
            raise RuntimeError("保存庫の全文検証に失敗しました。再処理で復旧します。")
        return verified

    def display(self,key,title,text):
        """For long text, explicitly label the preview and preserve the entire text in the archive."""
        if utf16_units(text) <= CHUNK_UNITS:
            return text, "完了"
        preview=split_text(text,3000)[0]
        label=f"【全文は「{ARCHIVE_TITLE}」タブ】\n処理キー：{key}\n全文を分割保存済み。以下は冒頭のみ。\n\n"
        return label+preview, f"全文は{ARCHIVE_TITLE}の処理キー {key} で検索してください。分割番号順に連結できます。"
