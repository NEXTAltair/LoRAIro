"""filter_caption_like_tags のスコアリングと DB 更新の回帰テスト (関数分割前後で挙動を固定する)。"""

import sqlite3
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import filter_caption_like_tags as tool


class ScoreTagTests(unittest.TestCase):
    def assert_score(self, tag: str, score: int, reasons: list[str]) -> None:
        result = tool._score_tag(tag)
        self.assertEqual((result.score, result.reasons), (score, reasons))

    def test_plain_tag_has_no_signal(self):
        self.assert_score("1girl", 0, [])

    def test_sentence_collects_strong_and_weak_signals_in_order(self):
        self.assert_score(
            "A girl is standing, and the sky is blue.",
            12,
            [
                "contains_is",
                "contains_a",
                "contains_the",
                "comma_1",
                "punct_.",
                "contains_and",
                "words_8plus",
                "len_40plus",
            ],
        )

    def test_romanized_title_exclaim_is_penalized(self):
        self.assert_score(
            "kono subarashii sekai ni shukufuku wo!",
            -1,
            ["punct_!", "words_4plus", "romanized_title_exclaim_combo"],
        )

    def test_colon_title_is_penalized(self):
        self.assert_score(
            "the x: y",
            -1,
            ["contains_the", "punct_:", "romanized_title_colon", "romanized_title_colon_definite"],
        )

    def test_mid_exclaim_franchise_title_is_penalized(self):
        self.assert_score(
            "yu-gi-oh! the movie",
            1,
            ["contains_the", "punct_!", "romanized_title_mid_exclaim"],
        )

    def test_escaped_paren_character_tag_is_penalized(self):
        self.assert_score(
            "name\\(series\\)",
            -7,
            [
                "escaped_paren",
                "escaped_paren_short_tag_bias",
                "escaped_paren_title_pattern",
                "escaped_paren_name_descriptor",
            ],
        )

    def test_tilde_wrapped_title_is_penalized(self):
        self.assert_score("~a b c d e f~", -1, ["words_4plus", "romanized_title_tilde_wrap"])


class DatabaseUpdateTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.executescript(
            """
            CREATE TABLE tags (image_id INT, model_id INT, tag TEXT, existing INT, is_edited_manually INT);
            CREATE TABLE captions (
                image_id INT, model_id INT, caption TEXT, existing INT, is_edited_manually INT,
                UNIQUE (image_id, model_id, caption)
            );
            INSERT INTO tags VALUES (1, 1, 'long sentence', 0, 0), (2, 1, 'long sentence', 0, 0),
                                    (3, 1, '1girl', 0, 0);
            """
        )

    def tearDown(self):
        self.conn.close()

    def test_move_to_captions_dry_run_keeps_data(self):
        tool._move_to_captions(self.conn, ["long sentence"], apply=False)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tags").fetchone()[0], 3)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM captions").fetchone()[0], 0)

    def test_move_to_captions_apply_moves_rows(self):
        tool._move_to_captions(self.conn, ["long sentence"], apply=True)
        self.assertEqual(self.conn.execute("SELECT tag FROM tags").fetchall(), [("1girl",)])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM captions").fetchone()[0], 2)

    def test_delete_tags_removes_only_targets(self):
        tool._delete_tags(self.conn, ["long sentence"])
        self.assertEqual(self.conn.execute("SELECT tag FROM tags").fetchall(), [("1girl",)])


if __name__ == "__main__":
    unittest.main()
