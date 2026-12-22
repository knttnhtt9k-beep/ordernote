"""Keep newly written transcripts readable without modifying the saved text."""
from __future__ import annotations

import math
import unicodedata

from queue_safety import a1

MIN_HEIGHT = 72
MAX_HEIGHT = 950


def estimated_height(text: str, column_width: int = 400) -> int:
    # 10-point font: roughly 7 pixels per Latin grapheme, 14 per wide character.
    # This is an estimate, not a replacement for the full cell or saved archive.
    capacity = max(12, (column_width - 20) // 7)
    count = 0
    for line in text.splitlines() or [""]:
        units = sum(0 if unicodedata.combining(char) else
                    2 if unicodedata.east_asian_width(char) in ("F", "W", "A") else 1
                    for char in line)
        count += max(1, math.ceil(units / capacity))
    return max(MIN_HEIGHT, min(MAX_HEIGHT, 18 * count + 15))


def set_transcript_row_height(service, spreadsheet_id, tab, row, url, text):
    """Best-effort formatting of a just-completed row; never shrink an existing row."""
    if not str(text).strip() or row < 2:
        return False
    try:
        api = service.spreadsheets()
        row_range = a1(tab, f"A{row}:C{row}")
        values = api.values().get(spreadsheetId=spreadsheet_id, range=row_range).execute(num_retries=2).get("values", [])
        current = values[0] if values else []
        if len(current) < 3 or str(current[0]).strip() != str(url).strip() or current[2] != text:
            return False
        grid = api.get(spreadsheetId=spreadsheet_id, ranges=[row_range],
                       fields="sheets(properties(sheetId,title),data(rowMetadata(pixelSize),columnMetadata(pixelSize)))",
                       includeGridData=True).execute(num_retries=2)
        target = next(s for s in grid["sheets"] if s["properties"]["title"] == tab)
        sid = target["properties"]["sheetId"]
        cell_grid = target.get("data", [{}])[0]
        cols = cell_grid.get("columnMetadata", [])
        width = cols[2].get("pixelSize", 400) if len(cols) > 2 else 400
        height = estimated_height(text, width)
        existing = cell_grid.get("rowMetadata", [{}])[0].get("pixelSize", 0)
        requests = [{"repeatCell": {"range": {"sheetId": sid, "startRowIndex": row-1,
                                             "endRowIndex": row, "startColumnIndex": 2, "endColumnIndex": 3},
                                    "cell": {"userEnteredFormat": {"wrapStrategy": "WRAP", "verticalAlignment": "TOP"}},
                                    "fields": "userEnteredFormat.wrapStrategy,userEnteredFormat.verticalAlignment"}}]
        if existing < height:
            requests.append({"updateDimensionProperties": {
                "range": {"sheetId": sid, "dimension": "ROWS", "startIndex": row-1, "endIndex": row},
                "properties": {"pixelSize": height}, "fields": "pixelSize"}})
        api.batchUpdate(spreadsheetId=spreadsheet_id, body={"requests": requests}).execute(num_retries=2)
        return True
    except Exception as e:
        print(f"::warning::{row}行目: 表示調整未確認（{type(e).__name__}）。本文は保持されています。")
        return False
