import unittest
import transcribe_urls as worker

YT = "https://youtu.be/testvideo"
IG = "https://www.instagram.com/reel/test1/"
IG2 = "https://www.instagram.com/reel/test2/"
IG3 = "https://www.instagram.com/reel/test3/"
BOT = "Sign in to confirm you’re not a bot."
class MemorySheet:
    def __init__(self, rows):
        self.data = [worker.pad(row) for row in rows]
        self.writes = []
    def rows(self):
        return [row[:] for row in self.data]
    def write(self, n, url, meta, result=None):
        row = self.data[n - 2]
        if row[0].strip() != url or row[2].strip():
            return False
        row[5:14] = meta
        if result is not None:
            row[1:3] = result
        self.writes.append((n, meta[0]))
        return True

def row(url, status="", source="", attempts="", error="", action="", text=""):
    r = worker.pad([url])
    r[2] = text
    r[5] = status
    r[7] = source
    r[9] = attempts
    r[10] = error
    r[11] = action
    return r

class QueueRecovery(unittest.TestCase):
    def test_legacy_bot_and_failed_rows_do_not_block_later_urls(self):
        sheet = MemorySheet([row(IG, error="音声を認識できませんでした", action="3回連続で失敗しました。"),
                             row(YT, error=BOT), row(IG2), row(IG3)])
        processed = []
        def transcribe(url, fallback):
            processed.append(url)
            return [fallback, "文字起こし"]
        self.assertEqual(worker.run(sheet, transcribe), 1)
        self.assertEqual(processed, [IG2, IG3])
        self.assertEqual(sheet.data[0][5], "要対応：3回失敗")
        self.assertEqual(sheet.data[1][5], "要対応：取得制限")
        self.assertIn("Drive", sheet.data[1][11])
        self.assertEqual(sheet.data[2][2], "文字起こし")
        self.assertEqual(sheet.data[3][2], "文字起こし")
        self.assertEqual(worker.run(sheet, transcribe), 0)
        self.assertEqual(processed, [IG2, IG3])

    def test_new_access_error_does_not_stop_following_row(self):
        sheet = MemorySheet([row(YT), row(IG)])
        def transcribe(url, fallback):
            if url == YT:
                raise RuntimeError(BOT)
            return ["投稿", "全文"]
        self.assertEqual(worker.run(sheet, transcribe), 1)
        self.assertEqual(sheet.data[0][5], "要対応：取得制限")
        self.assertEqual(sheet.data[0][9], "1")
        self.assertEqual(sheet.data[1][2], "全文")

    def test_transient_failure_retries_at_most_three_attempts(self):
        sheet = MemorySheet([row(IG)])
        calls = []
        def transcribe(url, fallback):
            calls.append(url)
            raise RuntimeError("Temporary network error")
        for expected in (1, 2, 3):
            self.assertEqual(worker.run(sheet, transcribe), 1)
            self.assertEqual(sheet.data[0][9], str(expected))
        self.assertEqual(sheet.data[0][5], "要対応：3回失敗")
        self.assertEqual(worker.run(sheet, transcribe), 0)
        self.assertEqual(len(calls), 3)

    def test_fresh_work_before_retry_and_unprocessed_status(self):
        sheet = MemorySheet([row(IG, attempts="1", source=IG),
                             row(IG2), row(IG3)])
        visited = []
        def transcribe(url, fallback):
            visited.append(url)
            return ["タイトル", "全文"]
        worker.run(sheet, transcribe, limit=1)
        self.assertEqual(visited, [IG2])
        self.assertEqual(sheet.data[0][5], "再試行待ち（1/3）")
        self.assertEqual(sheet.data[2][5], "処理待ち")
        self.assertTrue(sheet.data[2][12])

    def test_interrupted_third_attempt_becomes_terminal(self):
        sheet = MemorySheet([row(IG, status="処理中", source=IG, attempts="3")])
        self.assertEqual(worker.run(sheet, lambda *_: self.fail("unexpected processing")), 1)
        self.assertEqual(sheet.data[0][5], "要対応：3回失敗")

    def test_changed_url_restarts_attempts(self):
        sheet = MemorySheet([row(IG2, status="要対応：取得制限", source=YT,
                                 attempts="3", error=BOT)])
        self.assertEqual(worker.run(sheet, lambda *_: ["タイトル", "全文"]), 0)
        self.assertEqual(sheet.data[0][2], "全文")
        self.assertEqual(sheet.data[0][9], "1")
        self.assertEqual(sheet.data[0][7], IG2)

    def test_existing_transcript_preserved_and_drive_skipped(self):
        existing = row(YT, text="手動で保存した内容")
        sheet = MemorySheet([existing, row("https://drive.google.com/file/d/id/view")])
        self.assertEqual(worker.run(sheet, lambda *_: self.fail("unexpected processing")), 0)
        self.assertEqual(sheet.data[0], existing)
        self.assertFalse(sheet.writes)

    def test_row_change_mid_processing_is_never_overwritten(self):
        sheet = MemorySheet([row(IG)])
        def transcribe(url, fallback):
            sheet.data[0][0] = IG2
            return ["タイトル", "全文"]
        self.assertEqual(worker.run(sheet, transcribe), 0)
        self.assertEqual(sheet.data[0][0], IG2)
        self.assertEqual(sheet.data[0][2], "")

    def test_lookalike_hosts_not_processed(self):
        self.assertIsNone(worker.platform("https://example.com/instagram.com/reel/fake"))
        self.assertIsNone(worker.platform("https://youtube.com.example.com/watch?v=a"))
        self.assertEqual(worker.platform(YT), "YouTube")
        self.assertEqual(worker.platform(IG), "Instagram")

if __name__ == "__main__":
    unittest.main()

class DriveSourceRecovery(unittest.TestCase):
    def test_drive_id_matching_and_malformed_url(self):
        import transcribe_drive as drive
        rows = [[], ["https://[broken"], ["https://drive.google.com/file/d/abc-other/view"],
                ["https://evil.example/file/d/abc/view"], ["https://drive.google.com/open?id=abc"]]
        self.assertEqual(drive.sheet_row(rows, "abc"), 5)
        self.assertIsNone(drive.sheet_row(rows, "ab"))

    def test_waiting_status_for_aged_public_url(self):
        sheet = MemorySheet([row(IG)])
        sheet.data[0][12] = "2020-01-01 00:00"
        worker.run(sheet, lambda *_: self.fail("unexpected processing"), limit=0)
        self.assertEqual(sheet.data[0][5], "遅延：処理待ち")
        self.assertTrue(sheet.data[0][13].endswith("分"))
