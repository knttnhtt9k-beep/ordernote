"""Isolate slow/hung media processing to a killable process group."""
from __future__ import annotations
import json
import os
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

# Set a per-item bound below the workflow step bound, leaving time to record status.
DEFAULT_SECONDS = int(os.getenv("MAX_MEDIA_JOB_SECONDS", "1500"))
MAX_MEDIA_BYTES = int(os.getenv("MAX_MEDIA_BYTES", str(900 * 1024 * 1024)))

def isolated(source, kind, fallback, seconds=DEFAULT_SECONDS):
    seconds=max(1,int(seconds))
    with tempfile.TemporaryDirectory() as tmp:
        request=Path(tmp)/"request.json"
        result=Path(tmp)/"result.json"
        request.write_text(json.dumps({"source":source,"kind":kind,"fallback":fallback}),encoding="utf-8")
        proc=subprocess.Popen([sys.executable,str(Path(__file__).resolve()),str(request),str(result)],
                              stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)
        def stop_child():
            try:
                os.killpg(proc.pid,signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
        previous_handler=signal.getsignal(signal.SIGTERM)
        def terminated(signum,frame):
            raise SystemExit(128+signum)
        signal.signal(signal.SIGTERM,terminated)
        try:
            proc.wait(timeout=seconds)
        except subprocess.TimeoutExpired:
            stop_child()
            raise RuntimeError("処理時間上限：長尺または処理遅延。元動画を分割して再投入してください。")
        except BaseException:
            stop_child()
            raise
        finally:
            signal.signal(signal.SIGTERM,previous_handler)
        if not result.exists():
            raise RuntimeError("文字起こし子プロセス中断（メモリ不足等）。")
        payload=json.loads(result.read_text(encoding="utf-8"))
        if "error" in payload:
            raise RuntimeError(payload["error"])
        if proc.returncode or not payload.get("text"):
            raise RuntimeError("音声認識処理が正常終了しませんでした。")
        result=[payload["title"],payload["text"]]
        if kind=="sns":
            result.append(payload.get("method", "whisper"))
        return result

def child(req, dest):
    try:
        item=json.loads(req.read_text(encoding="utf-8"))
        name=item["fallback"]
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            if item["kind"]=="sns":
                from transcribe_urls import download, public_captions, to_wav
                captions=public_captions(item["source"],folder)
                if captions:
                    name,text=captions
                    dest.write_text(json.dumps({"title":name or item["fallback"],"text":text,
                                                "method":"captions"},ensure_ascii=False),encoding="utf-8")
                    return
                source,title=download(item["source"],folder)
                name=title or name
                if source.stat().st_size>MAX_MEDIA_BYTES:
                    raise RuntimeError("ファイル容量上限：元動画を短いファイルに分割してください。")
                wav=to_wav(source,folder)
            else:
                import google.auth
                from googleapiclient.discovery import build
                from google.oauth2 import service_account
                from transcribe_drive import download, to_wav, SCOPES
                key=os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON")
                creds=service_account.Credentials.from_service_account_info(json.loads(key),scopes=SCOPES) if key else google.auth.default(scopes=SCOPES)[0]
                drive=build("drive","v3",credentials=creds,cache_discovery=False)
                props=drive.files().get(fileId=item["source"], fields="size,name",supportsAllDrives=True).execute(num_retries=3)
                if int(props.get("size") or 0)>MAX_MEDIA_BYTES:
                    raise RuntimeError("ファイル容量上限：元動画を短いファイルに分割してください。")
                name=props.get("name") or name
                source=root/"source"; wav=root/"audio.wav"
                download(drive,item["source"],source)
                if source.stat().st_size>MAX_MEDIA_BYTES:
                    raise RuntimeError("ファイル容量上限：元動画を短いファイルに分割してください。")
                to_wav(source,wav)
            # A very long WAV would consume excessive disk/memory in a shared runner.
            # 16 kHz, mono PCM is about 32 KB/s. No silent truncation.
            if wav.stat().st_size>360*1024*1024:
                raise RuntimeError("音声時間上限：元動画を短いファイルに分割してください。")
            from faster_whisper import WhisperModel
            model=WhisperModel(os.getenv("WHISPER_MODEL","small"),device="cpu",compute_type="int8")
            segments,_=model.transcribe(str(wav),language="ja",vad_filter=True,beam_size=5)
            text="\n".join(s.text.strip() for s in segments if s.text.strip()).strip()
        if not text:
            raise RuntimeError("音声を認識できませんでした")
        dest.write_text(json.dumps({"title":name,"text":text,"method":"whisper"},ensure_ascii=False),encoding="utf-8")
    except Exception as e:
        dest.write_text(json.dumps({"error":" ".join(str(e).splitlines())[:900]},ensure_ascii=False),encoding="utf-8")

if __name__=="__main__":
    child(Path(sys.argv[1]),Path(sys.argv[2]))

