"""Library search ranking.

library._score() carries a lot of deliberate, non-obvious behaviour -
a word-match tier above a containment tier above the raw ratio, an
asymmetric SequenceMatcher orientation, and a screening cutoff that
returns 0.0 rather than the true score. All of it was documented only
in comments, and a comment cannot fail.
"""

import difflib

import pytest

from musicbot import library
from library_fakes import library_index, library_song

INDEX = library_index(
    {
        "Radiohead": {
            "OK Computer": [
                library_song("Airbag"),
                library_song("Karma Police"),
            ],
            "In Rainbows": [library_song("Nude")],
        },
        "The Beatles": {"Abbey Road": [library_song("Come Together")]},
        "Theo": {"Short": [library_song("Track")]},
    }
)


def score(query, candidate, cutoff=0.0):
    query = query.casefold()
    matcher = difflib.SequenceMatcher()
    matcher.set_seq2(query)
    return library._score(
        matcher, library._word_pattern(query), query, candidate, cutoff
    )


class TestScore:
    def test_exact_match_scores_one(self):
        assert score("airbag", "Airbag") == pytest.approx(1.0)

    def test_whole_word_outranks_a_fragment(self):
        """Coverage alone reads a short query as a better hit the
        shorter the candidate is, so without the word tier a search for
        "the" buries The Beatles under any short name containing those
        letters."""
        assert score("the", "The Beatles") > score("the", "Theo")

    def test_containment_beats_the_bare_ratio(self):
        # The example pair of the _score docstring: when the figure or
        # a floor assertion fails here, correct that docstring too.
        query, candidate = "bow", "In Rainbows"
        folded = candidate.casefold()
        # the candidate first, as _score has it: ratio() isn't symmetric
        bare_ratio = difflib.SequenceMatcher(
            None, folded, query.casefold()
        ).ratio()
        # a fragment, not a whole word, so the word tier can't take it
        assert not library._word_pattern(query.casefold()).search(folded)
        assert round(bare_ratio, 2) == 0.43
        assert bare_ratio < library._SCORE_FLOOR
        assert score(query, candidate) >= library._SCORE_FLOOR
        assert score(query, candidate) > bare_ratio

    def test_unrelated_candidate_falls_below_the_floor(self):
        assert score("zzzzz", "OK Computer") < library._SCORE_FLOOR

    def test_empty_candidate_scores_zero(self):
        assert score("anything", "") == 0.0

    def test_cutoff_screens_without_changing_what_survives(self):
        """_score returns 0.0 for anything that cannot reach the
        cutoff. Callers only ever compare against the floor, so a
        screened candidate must be one that would have failed anyway."""
        for candidate in ("Airbag", "OK Computer", "Theo", "zzz"):
            exact = score("computer", candidate)
            screened = score(
                "computer", candidate, cutoff=library._SCORE_FLOOR
            )
            if exact >= library._SCORE_FLOOR:
                assert screened == pytest.approx(exact)
            else:
                assert screened < library._SCORE_FLOOR


class TestWordPattern:
    def test_none_when_the_query_is_not_word_bounded(self):
        r"""\b sits between a word and a non-word character, so "!!!"
        (a real band name) could never match one."""
        assert library._word_pattern("!!!") is None

    def test_pattern_for_an_ordinary_query(self):
        assert library._word_pattern("the") is not None

    def test_regex_metacharacters_are_escaped(self):
        # word-bounded at both ends, so a pattern is built, but the "."
        # must not be left as a regex wildcard
        pattern = library._word_pattern("a.b")
        assert pattern.search("a.b")
        assert not pattern.search("axb")


class TestSearch:
    def test_finds_an_artist_album_and_song(self):
        assert INDEX.search("Radiohead")[0].kind == "artist"
        assert INDEX.search("OK Computer")[0].kind == "album"
        assert INDEX.search("Karma Police")[0].kind == "song"

    def test_results_are_ordered_best_first(self):
        results = INDEX.search("Radiohead", limit=5)
        assert [r.score for r in results] == sorted(
            (r.score for r in results), reverse=True
        )

    def test_limit_is_honoured(self):
        assert len(INDEX.search("a", limit=2)) <= 2

    @pytest.mark.parametrize("limit", [0, -1])
    def test_non_positive_limit_returns_nothing(self, limit):
        """keep() indexes a heap of the best `limit` scores, which a
        non-positive limit would leave permanently empty."""
        assert INDEX.search("Radiohead", limit=limit) == []

    def test_blank_query_returns_nothing(self):
        assert INDEX.search("   ") == []

    def test_nonsense_query_returns_nothing(self):
        assert INDEX.search("qqqqzzzzxxxx") == []

    def test_long_query_is_capped_not_rejected(self):
        assert INDEX.search("a" * 5000) == []

    def test_a_song_hit_carries_its_whole_path(self):
        hit = INDEX.search("Karma Police")[0]
        assert hit.artist == "Radiohead"
        assert hit.album == "OK Computer"
        assert hit.filename in INDEX.songs(hit.artist, hit.album)[1].filename

        artist_hit = INDEX.search("Radiohead")[0]
        assert artist_hit.album is None
        assert artist_hit.filename is None

    def test_screening_does_not_change_results(self):
        """The rising cutoff is an optimisation. Whatever it prunes
        must not have made the list, so a large limit (which keeps the
        cutoff at the floor) has to agree with a small one."""
        broad = INDEX.search("the", limit=50)
        narrow = INDEX.search("the", limit=2)
        assert [(r.kind, r.label) for r in broad[:2]] == [
            (r.kind, r.label) for r in narrow
        ]

    def test_album_wins_a_tie_against_its_own_track(self):
        index = library_index(
            {"A": {"Same Name": [library_song("Same Name")]}}
        )
        assert index.search("Same Name")[0].kind == "album"
