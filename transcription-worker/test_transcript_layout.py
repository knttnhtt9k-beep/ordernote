import unittest

from transcript_layout import estimated_height, MIN_HEIGHT, MAX_HEIGHT
from queue_health import metadata_missing
from test_queue_recovery import row, IG

class LayoutTests(unittest.TestCase):
    def test_readable_lines(self):
        self.assertEqual(estimated_height("短い文字"), MIN_HEIGHT)
        self.assertGreater(estimated_height("長文です\n"*35), 600)
        self.assertEqual(estimated_height("恋愛"*10000), MAX_HEIGHT)

    def test_uses_width(self):
        text="長い日本語の文章"*40
        self.assertGreater(estimated_height(text,200),estimated_height(text,600))

    def test_metadata_counts_actual_text_only(self):
        body=row(IG,text="本文があります")
        special=row(IG,text="【確認結果】本文なし")
        blank=row(IG)
        body[3]="本文"
        self.assertEqual(metadata_missing([special,blank,body]),(0,1))

if __name__=="__main__":
    unittest.main()
