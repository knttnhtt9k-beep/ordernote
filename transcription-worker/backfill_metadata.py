"""Repair missing/known legacy metadata in the existing transcription sheet.

- Never touches A:C or F:N.
- FORMULA value-render mode prevents flattening even invisible formula results.
- Existing nonempty cells are respected except exact, verified old Drive output.
- Archive previews use verified full text; placeholder/partial records are skipped.
"""
from __future__ import annotations

import os
import re
import sys

from queue_safety import Archive, drive_id, a1
from transcript_metadata import extract_metadata, legacy_drive_keywords

DEFAULT_LIMIT = 100
EXPECTED_COLUMNS = ["動画・音声URL", "動画タイトル", "文字起こし全文", "キーワード", "要約"]
PREVIEW_MARKER = "【全文は「文字起こし保存庫」タブ】"
PLACEHOLDERS = ("【確認結果】", "【画面テロップ", "【取得不可", "【文字起こし不可")
PARTIAL_STATUSES = ("一部記録", "要元動画", "要対応：取得制限", "文字起こし不可")


def pad(row):
    row = list(row[:9]) + [""] * max(0, 9 - len(row))
    return tuple("" if v is None else str(v) for v in row)


def nonempty(value):
    # A whitespace-only manually entered value is still an explicit cell
    # entry. Preserve it as well as formulas and non-string cell values.
    return value != ""


def is_legacy_drive(row):
    # Only exact outputs from the former program can be safely replaced.
    # Never replace a manual/non-Drive keyword or an existing good API result.
    url, _, text, keyword, _, status, _, source, kind = row
    fid = drive_id(url)
    return (fid and fid == drive_id(source) and kind == "Google Drive投入"
            and status == "文字起こし完了（無料Whisper）"
            and not keyword.startswith("=")
            and bool(keyword) and keyword == legacy_drive_keywords(text))


def source_text(row, archive):
    if not row[0].strip() or row[0].startswith("=") or not row[2].strip() or row[2].startswith("="):
        return None
    text, status = row[2], row[5]
    if text.startswith(PLACEHOLDERS) or status.startswith(PARTIAL_STATUSES):
        return None
    if text.startswith(PREVIEW_MARKER):
        # The key alone is insufficient; verify full text/digest and that the
        # preview exactly matches this row before using archived content.
        match = re.search(r"^処理キー：([0-9a-f]{64})$", text, re.M)
        if not match:
            raise RuntimeError("保存庫プレビューの処理キーを確認できません")
        result = archive.load(match.group(1))
        if not result or archive.display(match.group(1), result[0], result[1])[0] != text:
            raise RuntimeError("保存庫の全文を検証できません")
        return result[1]
    return text


def proposed(row, archive):
    # If both cells are occupied, no extraction except narrowly identified
    # legacy Drive output. Existing summaries are never rewritten.
    legacy = is_legacy_drive(row)
    want_keyword = not nonempty(row[3]) or legacy
    want_summary = not nonempty(row[4])
    if not (want_keyword or want_summary):
        return {}
    text = source_text(row, archive)
    if text is None:
        return {}
    keyword, summary = extract_metadata(text)
    result = {}
    if want_keyword and keyword and keyword != row[3]:
        result["D"] = keyword
    if want_summary and summary and summary != row[4]:
        result["E"] = summary
    return result


def read_current(values, sid, tab, numbers):
    ranges = [a1(tab, f"A{n}:I{n}") for n in numbers]
    got = values.batchGet(spreadsheetId=sid, ranges=ranges, valueRenderOption="FORMULA").execute(num_retries=3)
    value_ranges = got.get("valueRanges", [])
    if len(value_ranges) != len(numbers):
        raise RuntimeError("メタデータ再読込行数が一致しません")
    return {number: pad((entry.get("values") or [[]])[0]) for number, entry in zip(numbers, value_ranges)}


def run(service, sid, tab, limit=DEFAULT_LIMIT):
    values = service.spreadsheets().values()
    archive = Archive(service, sid)
    header = values.get(spreadsheetId=sid, range=a1(tab, "A1:E1"), valueRenderOption="FORMULA").execute(num_retries=3).get("values", [])
    if header != [EXPECTED_COLUMNS]:
        raise RuntimeError("文字起こし列の見出しが想定外のため更新しません")
    rows = values.get(spreadsheetId=sid, range=a1(tab, "A2:I"), valueRenderOption="FORMULA").execute(num_retries=3).get("values", [])
    planned, errors = {}, []
    for number, raw in enumerate(rows, 2):
        row = pad(raw)
        try:
            update = proposed(row, archive)
        except Exception as exc:
            # Do not leak the transcript or URL in GitHub logs.
            errors.append(f"{number}行目: 抽出不可 ({type(exc).__name__})")
            continue
        if update:
            planned[number] = (row, update)
        if len(planned) >= limit:
            break
    # Batched read-before-write and readback; later human edits are skipped,
    # and each request touches only explicitly blank/verified legacy D/E cells.
    updated, skipped, cells = 0, 0, 0
    numbers = list(planned)
    for offset in range(0, len(numbers), 20):
        group = numbers[offset:offset + 20]
        current = read_current(values, sid, tab, group)
        changes = {}
        data = []
        for n in group:
            prior, update = planned[n]
            if current[n] != prior:
                skipped += 1
                continue
            changes[n] = update
            for col, val in update.items():
                data.append({"range": a1(tab, f"{col}{n}"), "values": [[val]]})
        if not data:
            continue
        try:
            values.batchUpdate(spreadsheetId=sid, body={"valueInputOption": "RAW", "data": data}).execute(num_retries=3)
        except Exception as exc:
            # Verify any uncertain write before considering it a failure.
            errors.append(f"メタデータ書込み応答不明 ({type(exc).__name__})")
        after = read_current(values, sid, tab, list(changes))
        for n, update in changes.items():
            prior = planned[n][0]
            if after[n][0] != prior[0] or after[n][2] != prior[2]:
                errors.append(f"{n}行目: 確認時にURL/本文変更")
            elif all(after[n][ord(col) - ord("A")] == val for col, val in update.items()):
                updated += 1
                cells += len(update)
            else:
                errors.append(f"{n}行目: 書込み確認不一致")
    message = f"キーワード・要約補完: 候補 {len(planned)}件 / 検証済み更新 {updated}件 ({cells}セル) / 変更検知で保留 {skipped}件"
    print(message)
    for issue in errors:
        print("::error::" + issue, file=sys.stderr)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(message + "\n\n" + "\n".join(errors) + "\n")
    return 1 if errors else 0


def main():
    import google.auth
    from googleapiclient.discovery import build
    sid = os.environ["TRANSCRIPTION_SHEET_ID"]
    tab = os.getenv("TRANSCRIPTION_SHEET_TAB", "文字起こし")
    credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/spreadsheets"])
    service = build("sheets", "v4", credentials=credentials, cache_discovery=False)
    return run(service, sid, tab)


if __name__ == "__main__":
    raise SystemExit(main())
