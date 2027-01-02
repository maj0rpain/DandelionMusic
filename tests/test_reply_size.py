"""The size rules for replies, driven with plain values."""

import pytest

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

    @pytest.mark.parametrize("blank", ["", " \t"], ids=["empty", "spaces"])
    def test_a_blank_line_beside_a_full_text_gives_no_blank_text(self, blank):
        full = "x" * 2000

        assert reply_size.split_lines([blank, full, blank]) == [full]


class TestLinkFieldValue:
    def test_a_short_link_is_unchanged(self):
        assert (
            reply_size.link_value("Song", "https://example.com/x")
            == "[Song](https://example.com/x)"
        )

    def test_a_long_name_is_cut_and_the_url_kept_whole(self):
        # 4 units of link punctuation and 20 of URL leave 1000
        url = "https://example.com/"

        value = reply_size.link_value("n" * 1001, url)

        assert value == "[" + "n" * 999 + "…](https://example.com/)"
        assert utf16_units(value) == 1024

    def test_a_link_exactly_at_the_limit_is_unchanged(self):
        value = reply_size.link_value("n" * 1000, "https://example.com/")

        assert value == "[" + "n" * 1000 + "](https://example.com/)"

    def test_an_emoji_name_is_cut_by_its_utf16_size(self):
        value = reply_size.link_value(
            "\U0001f600" * 501, "https://example.com/"
        )

        assert value == "[" + "\U0001f600" * 499 + "…](https://example.com/)"
        assert utf16_units(value) == 1023

    def test_a_url_with_room_for_one_character_still_links(self):
        url = "u" * 1018

        assert reply_size.link_value("name", url) == f"[n…]({url})"

    def test_no_room_for_any_of_the_name_gives_the_name_alone(self):
        assert reply_size.link_value("name", "u" * 1019) == "name"
        # an emoji needs two units, so one unit of room is none
        assert reply_size.link_value("\U0001f600" * 9, "u" * 1018) == (
            "\U0001f600" * 9
        )

    def test_a_name_shown_alone_is_cut_to_the_limit(self):
        value = reply_size.link_value("n" * 1025, "u" * 2000)

        assert value == "n" * 1023 + "…"


def _page_units(title, page):
    return utf16_units(title) + sum(
        utf16_units(name) + utf16_units(value) for name, value in page
    )


class TestFieldsIntoPages:
    def test_short_fields_page_25_to_a_page(self):
        fields = [(str(i), "value") for i in range(1, 61)]

        assert reply_size.split_fields("Title", fields) == [
            fields[:25],
            fields[25:50],
            fields[50:],
        ]

    def test_long_fields_break_a_page_before_the_embed_limit(self):
        fields = [(str(i), "x" * 1024) for i in range(1, 31)]

        pages = reply_size.split_fields("t" * 256, fields)

        assert all(pages)
        assert all(_page_units("t" * 256, page) <= 6000 for page in pages)
        assert [field for page in pages for field in page] == fields

    def test_a_page_is_filled_up_to_the_embed_limit(self):
        # the title and six such fields are 6000 units exactly
        fields = [("1", "x" * 989)] * 7
        title = "t" * 60

        assert reply_size.split_fields(title, fields) == [
            fields[:6],
            fields[6:],
        ]
        assert reply_size.split_fields(title + "t", fields) == [
            fields[:5],
            fields[5:],
        ]

    def test_emoji_fields_are_paged_by_their_utf16_size(self):
        # 1001 units a field: five to a page, where characters would
        # let eleven in
        fields = [("1", "\U0001f600" * 500)] * 11

        pages = reply_size.split_fields("Title", fields)

        assert [len(page) for page in pages] == [5, 5, 1]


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
