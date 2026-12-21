import unittest
from unittest.mock import patch, MagicMock
from queue_safety import *
import transcribe_urls as sns
import queue_health as health
import isolated_media as media
from test_queue_recovery import MemorySheet,row,IG,IG2,YT,BOT

class MockRequest:
    def __init__(self,f):
        self.f=f
    def execute(self,**kwargs):
        return self.f()

class FakeValues:
    def __init__(self):
        self.rows=[]
        self.append_calls=0
        self.uncertain=False
    def get(self,**kwargs):
        return MockRequest(lambda: {"values":[r[:6] for r in self.rows]})
    def batchGet(self,**kwargs):
        def action():
            return {"valueRanges":[{"values":[[self.rows[int(r.rsplit("G",1)[1])-2][6]]]} for r in kwargs["ranges"]]}
        return MockRequest(action)
    def append(self,**kwargs):
        def action():
            self.append_calls+=1
            self.rows.extend(kwargs["body"]["values"])
            if self.uncertain:
                raise TimeoutError("lost response after write")
            return {}
        return MockRequest(action)

def archive_fixture():
    a=Archive.__new__(Archive)
    a.values=FakeValues();a.sid=10;a.id="fake";a._index=None
    return a

class OperationalSafety(unittest.TestCase):
    def test_full_long_unicode_text_preserved(self):
        long="日本語😀"*15000
        parts=split_text(long)
        self.assertGreater(len(parts),1)
        self.assertEqual("".join(parts),long)
        self.assertTrue(all(utf16_units(x)<=CHUNK_UNITS for x in parts))
        a=archive_fixture()
        self.assertEqual(a.save("key","動画",long),("動画",long))
        self.assertEqual(a.load("key"),("動画",long))
        display,step=a.display("key","動画",long)
        self.assertLess(utf16_units(display),CHUNK_UNITS)
        self.assertIn("全文は",display)
        self.assertIn("key",step)
        a.save("key","動画",long)
        self.assertEqual(a.values.append_calls,1)

    def test_incomplete_or_corrupt_checkpoint_not_used(self):
        a=archive_fixture()
        text="abc"+"日本語"*18000
        a.save("key","動画",text)
        a.values.rows[0][6]="破損"
        self.assertIsNone(a.load("key"))
        a.values.rows.pop()
        a._index=None
        self.assertIsNone(a.load("key"))

    def test_uncertain_append_readback_prevents_duplicate(self):
        a=archive_fixture();a.values.uncertain=True
        self.assertEqual(a.save("key","動画","本文"),("動画","本文"))
        self.assertEqual(a.values.append_calls,1)
        self.assertEqual(a.save("key","動画","本文"),("動画","本文"))
        self.assertEqual(a.values.append_calls,1)

    def test_same_video_different_url_dedup(self):
        first="https://youtu.be/sample?si=x"
        second="https://www.youtube.com/watch?v=sample"
        self.assertEqual(key_for_sns(first),key_for_sns(second))
        sheet=MemorySheet([row(first),row(second)])
        visited=[]
        self.assertEqual(sns.run(sheet,lambda url,_:(visited.append(url) or ["動画","本文"])),0)
        self.assertEqual(len(visited),1)
        self.assertEqual(sheet.data[1][2],"本文")

    def test_checkpoint_recovers_after_third_attempt(self):
        class RecoverySheet(MemorySheet):
            def lookup(self,url):
                return ["動画","保存済み全文"]
        sheet=RecoverySheet([row(IG,status="処理中",source=IG,attempts="3")])
        sns.run(sheet,lambda *_:self.fail("should not rerun"))
        self.assertEqual(sheet.data[0][2],"保存済み全文")

    def test_manual_retry_resets_old_terminal_error(self):
        sheet=MemorySheet([row(YT,status="再処理希望",source=YT,attempts="3",error=BOT)])
        self.assertEqual(sns.run(sheet,lambda *_:["動画","本文"]),0)
        self.assertEqual(sheet.data[0][9],"1")

    def test_unsupported_url_visible_and_later_valid_url_keeps_moving(self):
        sheet=MemorySheet([row("https://example.com/no-video"),row(IG)])
        self.assertEqual(sns.run(sheet,lambda *_:["動画","本文"]),1)
        self.assertEqual(sheet.data[0][5],"要対応：URL形式")
        self.assertEqual(sheet.data[1][2],"本文")

    def test_row_write_exception_does_not_stop_following_rows(self):
        class ProtectedSheet(MemorySheet):
            def write(self,n,url,meta,result=None):
                if n==2:
                    raise PermissionError()
                return super().write(n,url,meta,result)
        sheet=ProtectedSheet([row(IG),row(IG2)])
        self.assertEqual(sns.run(sheet,lambda *_:["動画","本文"]),1)
        self.assertEqual(sheet.data[0][2],"")
        self.assertEqual(sheet.data[1][2],"本文")

    def test_health_does_not_treat_placeholder_as_completed(self):
        rows=[row(IG,status="文字起こし完了（無料Whisper）",text="本文"),
              row(IG2,status="一部記録",text="【画面テロップ】"),
              row(YT,status="要対応：取得制限"),row("https://youtu.be/another")]
        counts=health.classify(rows)
        self.assertEqual(counts["完了（表示上）"],1)
        self.assertEqual(counts["本文あり・状態要確認"],1)
        self.assertEqual(counts["待機・再試行"],1)
        self.assertEqual(counts["要対応"],1)

    def test_timeout_kills_only_child_group(self):
        dummy=MagicMock()
        dummy.pid=12345
        from subprocess import TimeoutExpired
        dummy.wait.side_effect=[TimeoutExpired("child",1),0]
        with patch.object(media.subprocess,"Popen",return_value=dummy), patch.object(media.os,"killpg") as kill:
            with self.assertRaisesRegex(RuntimeError,"処理時間上限"):
                media.isolated("mock-id","drive","動画",seconds=1)
            kill.assert_called_once_with(dummy.pid,media.signal.SIGKILL)

if __name__=="__main__":
    unittest.main()
