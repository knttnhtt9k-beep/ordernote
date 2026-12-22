import unittest
from unittest.mock import patch

from transcript_metadata import extract_metadata, legacy_drive_keywords
import backfill_metadata as backfill
import transcribe_drive as drive_worker

DRIVE = "https://drive.google.com/file/d/source/view"
SNS = "https://www.instagram.com/reel/example/"
TEXT = "恋愛オーダーノートの自動文字起こしテストです。音声データをGoogleドライブから取得して、無料の音声認識で文字に変換します。"


def arow(url=SNS, text=TEXT, keyword="", summary="", status="文字起こし完了（Instagram／無料Whisper）", kind="Instagram 公開URL"):
    return [url, "動画", text, keyword, summary, status, "", url, kind]


class Request:
    def __init__(self, action):
        self.action = action
    def execute(self, **kwargs):
        return self.action()


class FakeValues:
    def __init__(self, rows):
        self.rows = [list(row) for row in rows]
        self.writes = []
        self.changed = None
    def get(self, **kwargs):
        if kwargs["range"].endswith("A1:E1"):
            return Request(lambda: {"values": [backfill.EXPECTED_COLUMNS]})
        if kwargs["range"].endswith("A2:I"):
            return Request(lambda: {"values": [r[:] for r in self.rows]})
        raise AssertionError(kwargs)
    def batchGet(self, **kwargs):
        assert kwargs["valueRenderOption"] == "FORMULA"
        def action():
            if self.changed:
                self.changed(self.rows)
                self.changed = None
            result = []
            for rg in kwargs["ranges"]:
                number = int(rg.rsplit("I", 1)[1])
                result.append({"values": [self.rows[number - 2][:]]})
            return {"valueRanges": result}
        return Request(action)
    def batchUpdate(self, **kwargs):
        def action():
            for change in kwargs["body"]["data"]:
                cell = change["range"].split("!")[-1]
                column = ord(cell[0]) - ord("A")
                row = int(cell[1:]) - 2
                assert column in (3, 4)
                self.writes.append(cell)
                self.rows[row][column] = change["values"][0][0]
            return {}
        return Request(action)


class FakeService:
    def __init__(self, rows):
        self.store = FakeValues(rows)
    def spreadsheets(self):
        return self
    def values(self):
        return self.store


class TestMetadata(unittest.TestCase):
    def test_japanese_terms_are_compact_and_source_based(self):
        keywords, summary = extract_metadata(TEXT)
        self.assertTrue(keywords)
        terms = keywords.split("、")
        self.assertTrue(any(len(t) > 2 for t in terms))
        self.assertTrue(all(2 <= len(t) <= 18 and t in TEXT for t in terms))
        self.assertTrue(any("音声" in t or "文字起こし" in t for t in terms))
        self.assertNotIn(TEXT, keywords)
        self.assertTrue(summary)

    def test_no_dependency_fallback_still_extracts_keywords(self):
        with patch("transcript_metadata.tokenizer", return_value=None):
            keywords, summary = extract_metadata(TEXT)
        self.assertIn("恋愛オーダーノート", keywords)
        self.assertIn("文字起こし", keywords)
        self.assertTrue(summary)

    def test_long_summary_compact_without_empty(self):
        text = " ".join(f"人間関係における心理的境界線の重要性を学びます。感情の変化を理解する第{i}回の説明です。" for i in range(100))
        keywords, summary = extract_metadata(text)
        self.assertTrue(keywords)
        self.assertTrue(summary)
        self.assertLessEqual(len(summary), 420)

    def test_blank_and_exact_legacy_only_then_idempotent(self):
        legacy = legacy_drive_keywords(TEXT)
        self.assertNotEqual(legacy, "")
        service = FakeService([
            arow(), arow(DRIVE, keyword=legacy, summary="既存要約", status="文字起こし完了（無料Whisper）", kind="Google Drive投入"),
            arow(DRIVE, keyword="手動キーワード", summary="手動要約", status="文字起こし完了（無料Whisper）", kind="Google Drive投入"),
            arow(keyword='=""', summary="保存済"),
            arow(text="【確認結果】字幕なし"),
            arow(text="【画面テロップで確認できた範囲】何かの内容", status="一部記録"),
            arow(text=""),
        ])
        before = [r[:] for r in service.store.rows]
        self.assertEqual(backfill.run(service, "sheet", "tab"), 0)
        after = service.store.rows
        self.assertIn("D2", service.store.writes)
        self.assertIn("E2", service.store.writes)
        self.assertIn("D3", service.store.writes)
        self.assertNotIn("E3", service.store.writes)
        self.assertNotEqual(after[1][3], legacy)
        self.assertEqual(after[2:], before[2:])
        self.assertTrue(all(r[:3] == s[:3] and r[5:] == s[5:] for r, s in zip(before, after)))
        service.store.writes.clear()
        self.assertEqual(backfill.run(service, "sheet", "tab"), 0)
        self.assertFalse(service.store.writes)

    def test_user_change_after_planning_is_never_overwritten(self):
        service = FakeService([arow()])
        service.store.changed = lambda rows: rows[0].__setitem__(3, "入力された手動キーワード")
        self.assertEqual(backfill.run(service, "sheet", "tab"), 0)
        self.assertEqual(service.store.rows[0][3], "入力された手動キーワード")
        self.assertFalse(service.store.writes)

    def test_preview_uses_verified_archive(self):
        key = "a" * 64
        preview = "【全文は「文字起こし保存庫」タブ】\n処理キー：" + key + "\n全文を分割保存済み。以下は冒頭のみ。\n\n冒頭"
        row = backfill.pad(arow(text=preview))
        class Archive:
            def load(self, k):
                self.assert_key = k
                return "タイトル", TEXT
            def display(self, k, title, text):
                return preview, "完了"
        archive = Archive()
        self.assertEqual(backfill.source_text(row, archive), TEXT)
        self.assertEqual(archive.assert_key, key)
        self.assertTrue(backfill.proposed(row, archive)["D"])
        with self.assertRaises(RuntimeError):
            backfill.source_text(backfill.pad(arow(text=preview + "改変")), archive)

    def test_drive_writer_never_flattens_existing_formula_or_manual_cells(self):
        class Values:
            def __init__(self):
                self.data = []
            def get(self, **kwargs):
                assert kwargs["valueRenderOption"] == "FORMULA"
                return Request(lambda: {"values": [[DRIVE, "", "", '=""', "既存要約"]]})
            def batchUpdate(self, **kwargs):
                self.data = kwargs["body"]["data"]
                return Request(lambda: {})
        class Sheets:
            store = Values()
            def spreadsheets(self): return self
            def values(self): return self.store
        sheets = Sheets()
        data = [DRIVE, "タイトル", TEXT, "新規", "新規要約"] + ["状態"] + [""] * 8
        self.assertTrue(drive_worker.update(sheets, 20, data))
        self.assertEqual([d["range"].split("!")[-1] for d in sheets.store.data], ["B20:C20", "F20:N20"])


if __name__ == "__main__":
    unittest.main()
