"""Regression tests for caption-first YouTube, source labelling and safe D:E writes."""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import isolated_media as media
import transcribe_urls as sns
from test_queue_recovery import BOT, IG, YT, MemorySheet, row


def track(language="ja", translated=False):
    url="https://www.youtube.com/api/timedtext?lang="+language
    if translated:
        url += "&tlang=en"
    return {"ext":"json3","url":url}


def metadata():
    return {
        "title":"日本語の動画",
        "language":"ja",
        "duration":10,
        "subtitles":{"ja":[track()]},
        "automatic_captions":{"en":[track(translated=True)],"ja-orig":[track()]},
    }


def caption_json():
    return {"events":[
      {"tStartMs":0,"dDurationMs":3000,"segs":[{"utf8":"こんにちは、みなさん。"}]},
      {"tStartMs":2000,"dDurationMs":3000,"segs":[{"utf8":"こんにちは、みなさん。今日のお話です。"}]},
      {"tStartMs":8000,"dDurationMs":1500,"segs":[{"utf8":"ありがとうございました。"}]}]}


class CaptionPriorityTest(unittest.TestCase):
    def test_metadata_prioritizes_original_japanese_and_rejects_translations(self):
        info=metadata()
        self.assertEqual(sns.caption_choices(info),[("ja",False),("ja-orig",True)])
        info["subtitles"]={}
        info["automatic_captions"]={"en-orig":[track("en")],"ja":[track("en",translated=True)]}
        self.assertEqual(sns.caption_choices(info),[("en-orig",True)])
        info["automatic_captions"]={"fr-orig":[track("fr")]}
        self.assertEqual(sns.caption_choices(info),[("fr-orig",True)])

    def test_json3_rolling_cues_no_timestamps(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"captions.ja.json3"
            path.write_text(json.dumps(caption_json(),ensure_ascii=False),encoding="utf-8")
            text,end=sns.parse_caption(path)
        self.assertEqual(text,"こんにちは、みなさん。今日のお話です。\nありがとうございました。")
        self.assertEqual(end,9500)

    def test_vtt_rolling_and_tags(self):
        fixture="""WEBVTT
Kind: captions
Language: ja

00:00:01.000 --> 00:00:03.000 align:start
こんにちは、<c>みなさん。</c>

00:00:02.750 --> 00:00:04.750
こんにちは、みなさん。<00:00:03.500>今日は&amp;明日。

00:00:09.000 --> 00:00:11.000
こんにちは、みなさん。
"""
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"captions.ja.vtt"
            path.write_text(fixture,encoding="utf-8")
            text,end=sns.parse_caption(path)
        self.assertEqual(text,"こんにちは、みなさん。今日は&明日。\nこんにちは、みなさん。")
        self.assertEqual(end,11000)

    def test_standard_caption_only_download_yields_text(self):
        def call(command,**kwargs):
            self.assertIn("--ignore-config",command)
            self.assertIn("--skip-download",command)
            self.assertNotIn("--cookies",command)
            if "--dump-single-json" in command:
                return SimpleNamespace(returncode=0,stdout=json.dumps(metadata()),stderr="")
            self.assertIn("--write-subs",command)
            self.assertEqual(command[command.index("--sub-langs")+1],"^ja$")
            output=command[command.index("-o")+1]
            Path(output.replace("%(ext)s","ja.json3")).write_text(json.dumps(caption_json()),encoding="utf-8")
            return SimpleNamespace(returncode=0,stdout="",stderr="")
        with tempfile.TemporaryDirectory() as tmp, patch.object(sns.subprocess,"run",side_effect=call) as proc:
            title,text=sns.public_captions(YT,tmp)
        self.assertEqual(title,"日本語の動画")
        self.assertTrue(text.startswith("こんにちは"))
        self.assertEqual(proc.call_count,2)

    def test_no_caption_or_non_youtube_uses_audio_path(self):
        info={"title":"動画","duration":10}
        proc=SimpleNamespace(returncode=0,stdout=json.dumps(info),stderr="")
        with tempfile.TemporaryDirectory() as tmp,patch.object(sns.subprocess,"run",return_value=proc) as call:
            self.assertIsNone(sns.public_captions(IG,tmp))
            call.assert_not_called()
            self.assertIsNone(sns.public_captions(YT,tmp))
            self.assertEqual(call.call_count,1)

    def test_access_restriction_never_attempts_audio(self):
        blocked=SimpleNamespace(returncode=1,stdout="",stderr=BOT)
        with tempfile.TemporaryDirectory() as tmp:
            req=Path(tmp)/"req.json"; dest=Path(tmp)/"response.json"
            req.write_text(json.dumps({"kind":"sns","source":YT,"fallback":"動画"}))
            with patch.object(sns.subprocess,"run",return_value=blocked),patch.object(sns,"download") as dl:
                media.child(req,dest)
                dl.assert_not_called()
            self.assertIn(BOT,json.loads(dest.read_text())["error"])

    def test_caption_success_does_not_invoke_audio_or_whisper(self):
        with tempfile.TemporaryDirectory() as tmp:
            req=Path(tmp)/"req.json"; dest=Path(tmp)/"response.json"
            req.write_text(json.dumps({"kind":"sns","source":YT,"fallback":"動画"}))
            with patch.object(sns,"public_captions",return_value=("タイトル","全文")),patch.object(sns,"download") as dl:
                media.child(req,dest)
                dl.assert_not_called()
            self.assertEqual(json.loads(dest.read_text()),{"title":"タイトル","text":"全文","method":"captions"})

    def test_runtime_migration_retries_only_old_missing_runtime(self):
        original=row(YT,status="要対応：取得制限",source=YT,attempts="2",
                     error="Sign in to confirm you are not a bot",action=sns.OLD_CAPTION_MARKER)
        self.assertEqual(sns.disposition(original),"terminal")
        original[10]="No supported JavaScript runtime could be found. "+original[10]
        self.assertEqual(sns.disposition(original),"caption_upgrade")
        original[11]=sns.CAPTION_CHECK_MARKER
        self.assertEqual(sns.disposition(original),"terminal")

    def test_upgrade_previous_terminal_once_and_reuse_new_marker(self):
        sheet=MemorySheet([row(YT,status="要対応：取得制限",source=YT,attempts="1",error=BOT),
                           row(IG)])
        called=[]
        def process(url,_):
            called.append(url)
            if url==YT:
                raise RuntimeError(BOT)
            return ["動画","全文"]
        self.assertEqual(sns.run(sheet,process),1)
        self.assertIn(sns.CAPTION_CHECK_MARKER,sheet.data[0][11])
        self.assertEqual(sheet.data[0][9],"2")
        self.assertEqual(sns.run(sheet,process),0)
        self.assertEqual(called.count(YT),1)
        self.assertEqual(sheet.data[1][2],"全文")

    def test_upgrade_success_source_and_duplicate_label(self):
        same="https://youtube.com/watch?v=testvideo"
        sheet=MemorySheet([row(YT,status="要対応：取得制限",source=YT,attempts="1",error=BOT),row(same)])
        self.assertEqual(sns.run(sheet,lambda *_:["動画","全文","captions"]),0)
        self.assertEqual(sheet.data[0][2],"全文")
        self.assertIn("公開字幕",sheet.data[0][5])
        self.assertIn("公開字幕",sheet.data[1][5])


class SNSMetadataWriteTest(unittest.TestCase):
    def test_metadata_only_written_to_physically_empty_cells(self):
        s=sns.Sheet.__new__(sns.Sheet);s.id="fake";s.service=MagicMock()
        s.values=MagicMock()
        s.current=lambda n:sns.pad([IG,"","","",""])
        # D has an empty-valued formula, E is genuinely empty.
        s.values.get.return_value.execute.return_value={"values":[["",'=IF(TRUE,"","")',""]]}
        self.assertTrue(s.write(2,IG,[""]*9,["title","text","keywords","summary"]))
        data=s.values.batchUpdate.call_args.kwargs["body"]["data"]
        self.assertEqual([d["range"] for d in data],[sns.a1("F2:N2"),sns.a1("B2:C2"),sns.a1("E2")])
        self.assertEqual(data[-1]["values"],[["summary"]])

    def test_c_formula_never_overwritten(self):
        s=sns.Sheet.__new__(sns.Sheet);s.id="fake";s.values=MagicMock()
        s.current=lambda n:sns.pad([IG,"","","",""])
        s.values.get.return_value.execute.return_value={"values":[['=IF(TRUE,"","")']]}
        self.assertFalse(s.write(2,IG,[""]*9,["title","text","keywords","summary"]))
        s.values.batchUpdate.assert_not_called()


if __name__=="__main__":
    unittest.main()
