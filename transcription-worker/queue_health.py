"""Run heartbeat and queue visibility in the existing spreadsheet."""
from __future__ import annotations
import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo
from queue_safety import a1, ensure_owned_tab
from transcribe_urls import pad, wait_minutes

TITLE="文字起こし稼働状況"
HEAD=["監視項目","状態・値"]
JST=ZoneInfo("Asia/Tokyo")

def serial_now():
    return (datetime.now(JST).replace(tzinfo=None)-datetime(1899,12,30)).total_seconds()/86400

def classify(rows):
    counts={"待機・再試行":0,"処理中":0,"要対応":0,"完了（表示上）":0,"本文あり・状態要確認":0,"最長待機（分）":0}
    for raw in rows:
        r=pad(raw)
        if not r[0].strip():
            continue
        status=r[5]
        if r[2].strip():
            if status.startswith(("文字起こし完了","完了")) and not r[2].startswith(("【確認結果】","【画面テロップ")):
                counts["完了（表示上）"]+=1
            else:
                counts["本文あり・状態要確認"]+=1
        elif status.startswith(("要対応","要確認","失敗","停止")):
            counts["要対応"]+=1
        elif status=="処理中":
            counts["処理中"]+=1
            counts["最長待機（分）"]=max(counts["最長待機（分）"],wait_minutes(r[12]))
        else:
            counts["待機・再試行"]+=1
            counts["最長待機（分）"]=max(counts["最長待機（分）"],wait_minutes(r[12]))
    return counts

def metadata_missing(rows):
    missing_keywords=missing_summary=0
    for raw in rows:
        r=pad(raw)
        if not r[0].strip() or not r[2].strip() or r[2].startswith(("【確認結果】", "【画面テロップ")):
            continue
        missing_keywords += not bool(r[3].strip())
        missing_summary += not bool(r[4].strip())
    return missing_keywords, missing_summary

def receipt_health(values, sid, tab, rows):
    # O is a sheet-owned formula. A missing or blocked array must be visible,
    # not silently mistaken for successful acceptance of future links.
    try:
        formula = values.get(spreadsheetId=sid, range=a1(tab,"O2"),
                             valueRenderOption="FORMULA").execute(num_retries=2).get("values", [])
        if not formula or not formula[0] or not str(formula[0][0]).upper().startswith("=ARRAYFORMULA("):
            return "要対応：O2の受付表示数式を確認"
        shown = values.get(spreadsheetId=sid, range=a1(tab,f"O2:O{max(2,len(rows)+1)}")).execute(num_retries=2).get("values", [])
        for i, row in enumerate(rows):
            if row and str(row[0] or "").strip():
                val = str(shown[i][0]) if i < len(shown) and shown[i] else ""
                if not val or val.startswith(("#REF!","#ERROR!","#VALUE!","#N/A","#NAME?","#DIV/0!","#NUM!")):
                    return "要対応：O列の受付表示に空欄・数式エラー"
        return "確認済み"
    except Exception as exc:
        return "確認不可：" + type(exc).__name__

def main(mode):
    import google.auth
    from googleapiclient.discovery import build
    sid=os.environ["TRANSCRIPTION_SHEET_ID"]
    tab=os.getenv("TRANSCRIPTION_SHEET_TAB","文字起こし")
    creds,_=google.auth.default(scopes=["https://www.googleapis.com/auth/spreadsheets"])
    service=build("sheets","v4",credentials=creds,cache_discovery=False)
    sheet_id=ensure_owned_tab(service,sid,TITLE,HEAD)
    vs=service.spreadsheets().values()
    rows=vs.get(spreadsheetId=sid,range=a1(tab,"A2:N")).execute(num_retries=3).get("values",[])
    counts=classify(rows)
    missing_keywords,missing_summary=metadata_missing(rows)
    receipt_result=receipt_health(vs,sid,tab,rows)
    labels=[["最終開始"],["最終終了"],["直近実行の結果"],["現在の稼働判定"],["実行ログ"],["SNS処理"],["Drive処理"],
            *[[k] for k in counts],["監視判定の注意"],["キーワード・要約補完処理"],["キーワード未入力（本文あり）"],["要約未入力（本文あり）"],["即時受付表示（O列）"]]
    data=[{"range":a1(TITLE,f"A2:A{len(labels)+1}"),"values":labels}]
    def one(cell,value):
        data.append({"range":a1(TITLE,cell),"values":[[value]]})
    if mode=="start":
        one("B2",serial_now());one("B4","処理中")
        one("B7","実行待ち");one("B8","実行待ち");one("B16","実行待ち")
    else:
        one("B3",serial_now())
        outcomes=[os.getenv("SNS_OUTCOME","skipped"),os.getenv("DRIVE_OUTCOME","skipped"),os.getenv("METADATA_OUTCOME","skipped")]
        one("B4","終了（成功）" if all(v=="success" for v in outcomes) and receipt_result=="確認済み" and not (missing_keywords or missing_summary) else "終了（要確認）")
        one("B7",outcomes[0]);one("B8",outcomes[1]);one("B16",outcomes[2])
    one("B6",f"https://github.com/{os.getenv('GITHUB_REPOSITORY','')}/actions/runs/{os.getenv('GITHUB_RUN_ID','')}")
    for i,v in enumerate(counts.values(),9):
        one(f"B{i}",v)
    one("B17",missing_keywords);one("B18",missing_summary);one("B19",receipt_result)
    one("B15","120分開始なし／処理中145分超で停止疑い。画面を開く・再計算すると判定更新。外部通知ではありません。")
    vs.batchUpdate(spreadsheetId=sid,body={"valueInputOption":"RAW","data":data}).execute(num_retries=3)
    formula='=IF(B2="","未稼働",IF(B4="処理中",IF(NOW()-B2>145/1440,"停止疑い（長時間処理）","処理中"),IF(NOW()-B2>120/1440,"停止疑い（新規実行なし）",B4)))'
    vs.update(spreadsheetId=sid,range=a1(TITLE,"B5"),valueInputOption="USER_ENTERED",body={"values":[[formula]]}).execute(num_retries=3)
    service.spreadsheets().batchUpdate(spreadsheetId=sid,body={"requests":[
      {"repeatCell":{"range":{"sheetId":sheet_id,"startRowIndex":1,"endRowIndex":3,"startColumnIndex":1,"endColumnIndex":2},"cell":{"userEnteredFormat":{"numberFormat":{"type":"DATE_TIME","pattern":"yyyy/mm/dd hh:mm"}}},"fields":"userEnteredFormat.numberFormat"}},
      {"updateDimensionProperties":{"range":{"sheetId":sheet_id,"dimension":"COLUMNS","startIndex":0,"endIndex":1},"properties":{"pixelSize":220},"fields":"pixelSize"}},
      {"updateDimensionProperties":{"range":{"sheetId":sheet_id,"dimension":"COLUMNS","startIndex":1,"endIndex":2},"properties":{"pixelSize":620},"fields":"pixelSize"}}
    ]}).execute(num_retries=3)

if __name__=="__main__":
    main(sys.argv[1])

