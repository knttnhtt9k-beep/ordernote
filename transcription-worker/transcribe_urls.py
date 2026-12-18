#!/usr/bin/env python3
import os, subprocess, tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
import google.auth
from faster_whisper import WhisperModel
from googleapiclient.discovery import build
SHEET_ID=os.environ['TRANSCRIPTION_SHEET_ID']; TAB=os.getenv('TRANSCRIPTION_SHEET_TAB','文字起こし'); LIMIT=int(os.getenv('MAX_URLS_PER_RUN','2')); MODEL=os.getenv('WHISPER_MODEL','small'); JST=ZoneInfo('Asia/Tokyo')
HEAD=['動画・音声URL','動画タイトル','文字起こし全文','キーワード','要約','ステータス','最終更新','元ファイル/URL','入力種別','再試行回数','エラー詳細','次の対応','投入日時','処理待ち時間']
SOURCES={'Instagram':('instagram.com/reel/','instagram.com/reels/','instagram.com/p/'),'YouTube':('youtube.com/watch','youtube.com/shorts/','youtu.be/'),'TikTok':('tiktok.com/',),'X':('x.com/','twitter.com/'),'Facebook':('facebook.com/reel/','facebook.com/watch/','fb.watch/')}
def now(): return datetime.now(JST).strftime('%Y/%m/%d %H:%M JST')
def platform(url):
 low=url.lower(); return next((n for n,k in SOURCES.items() if any(x in low for x in k)),None)
def pad(r): return list(r)+['']*(14-len(r))
def api():
 c,_=google.auth.default(scopes=['https://www.googleapis.com/auth/spreadsheets']); return build('sheets','v4',credentials=c,cache_discovery=False)
def put(a,n,r): a.spreadsheets().values().update(spreadsheetId=SHEET_ID,range=f'{TAB}!A{n}:N{n}',valueInputOption='RAW',body={'values':[r[:14]]}).execute()
def record(old,title='',text='',status='',kind='',retry=0,error='',nextstep=''):
 r=pad(old); r[1:12]=[title,text,r[3],r[4],status,now(),r[0],kind,str(retry),error,nextstep]; r[12]=r[12] or 'URL入力'; r[13]=''; return r
def video_title(url,fallback):
 p=subprocess.run(['yt-dlp','--no-playlist','--skip-download','--print','%(title)s',url],text=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=120); lines=p.stdout.strip().splitlines(); return lines[-1][:180] if p.returncode==0 and lines else fallback
def download(url,d):
 out=str(Path(d)/'source.%(ext)s'); p=subprocess.run(['yt-dlp','--no-playlist','--no-warnings','--restrict-filenames','-f','bestaudio/best','-o',out,url],text=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=600)
 if p.returncode: raise RuntimeError(' '.join((p.stderr or p.stdout or '音声を取得できませんでした').splitlines())[-900:])
 files=[x for x in Path(d).iterdir() if x.is_file()]
 if not files: raise RuntimeError('音声ファイルを取得できませんでした')
 return max(files,key=lambda x:x.stat().st_size)
def to_wav(src,d):
 target=Path(d)/'audio.wav'; p=subprocess.run(['ffmpeg','-y','-i',str(src),'-vn','-ac','1','-ar','16000',str(target)],stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=600)
 if p.returncode: raise RuntimeError('音声変換に失敗しました')
 return target
def text_of(model,src):
 seg,_=model.transcribe(str(src),language='ja',vad_filter=True,beam_size=5); text=''.join(s.text for s in seg).strip()
 if not text: raise RuntimeError('音声は取得できましたが、文字として判定できませんでした')
 return text
def main():
 a=api(); a.spreadsheets().values().update(spreadsheetId=SHEET_ID,range=f'{TAB}!A1:N1',valueInputOption='RAW',body={'values':[HEAD]}).execute(); rows=a.spreadsheets().values().get(spreadsheetId=SHEET_ID,range=f'{TAB}!A2:N').execute().get('values',[]); queue=[]
 for n,old in enumerate(rows,start=2):
  old=pad(old); service=platform(old[0].strip())
  try: retry=int(old[9] or 0)
  except ValueError: retry=0
  if service and not old[2].strip() and retry<3: queue.append((n,old,service,retry))
 if not queue: print('No eligible public social URLs'); return
 whisper=None
 for n,old,service,retry in queue[:LIMIT]:
  url=old[0].strip(); name=video_title(url,f'{service}動画'); kind=f'{service} 公開URL'; put(a,n,record(old,name,'','処理中',kind,retry,'','公開動画の音声を取得中'))
  try:
   with tempfile.TemporaryDirectory() as d:
    src=to_wav(download(url,d),d)
    if whisper is None: whisper=WhisperModel(MODEL,device='cpu',compute_type='int8')
    text=text_of(whisper,src)
   put(a,n,record(old,name,text,f'文字起こし完了（{service}／無料Whisper）',kind,retry,'','完了')); print(f'completed row {n}')
  except Exception as exc:
   retry+=1; error=' '.join(str(exc).splitlines())[:900]; terminal=retry>=3; status='要対応：公開設定・URLを確認' if terminal else f'再試行待ち（{retry}/3）'; step='公開投稿か確認してください。非公開・年齢制限・ログイン必須の場合は、元動画を投入フォルダへアップロードしてください。' if terminal else '次回の自動確認で再試行します。'; put(a,n,record(old,name,'',status,kind,retry,error,step)); print(f'failed row {n}: {error}')
if __name__=='__main__': main()
