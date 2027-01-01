"""The size rules for replies, driven with plain values."""

from musicbot import reply_size

from helpers import imported_names, imported_roots, utf16_units


class TestLinesIntoMessages:
    def test_lines_that_fit_come_back_as_one_text_unchanged(self):
        assert reply_size.split_lines(["Heading:", "- a", "", "- b"]) == [
            "Heading:\n- a\n\n- b"
        ]

    def test_a_long_list_is_split_between_whole_lines(self):
        lines = [f"- {i} " + "x" * 250 for i in range(40)]

        texts = reply_size.split_lines(lines)

        assert len(texts) > 1
        assert all(utf16_units(text) <= 2000 for text in texts)
        assert "\n".join(texts) == "\n".join(lines)

    def test_a_text_is_filled_up_to_the_limit(self):
        assert reply_size.split_lines(["abcd", "efghi", "j"], 10) == [
            "abcd\nefghi",
            "j",
        ]

    def test_emoji_lines_are_split_by_their_utf16_size(self):
        pair = "\U0001f600" * 2

        # 4 units a line: two lines and their break are 9, not 5
        assert reply_size.split_lines([pair, pair, pair], 9) == [
            f"{pair}\n{pair}",
            pair,
        ]

    def test_a_line_over_the_limit_is_cut_with_an_ellipsis(self):
        texts = reply_size.split_lines(["a", "b" * 2001, "c"])

        assert texts == ["a", "b" * 1999 + "…", "c"]

    def test_a_line_exactly_at_the_limit_is_kept_whole(self):
        assert reply_size.split_lines(["b" * 2000]) == ["b" * 2000]

    def test_an_emoji_line_over_the_limit_is_cut_within_it(self):
        # 1000 emoji fit; one more leaves room for 999 and the ellipsis
        assert reply_size.split_lines(["\U0001f600" * 1001]) == [
            "\U0001f600" * 999 + "…"
        ]


class TestTheSeam:
    def test_imports_nothing_from_discord(self):
        assert "discord" not in imported_roots(reply_size)

    def test_imports_only_trim_from_the_project(self):
        project_names = {
            name
            for name in imported_names(reply_size)
            # "" is the root of a relative import
            if name.split(".")[0] in {"musicbot", "config", ""}
        }
        assert project_names == {
            "musicbot.library_display",
            "musicbot.library_display.trim",
        }
