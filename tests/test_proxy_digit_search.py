# -*- coding: utf-8 -*-
"""纯数字 TMDB ID 搜索快通路 `_optimize_digit_search` 单元测试。"""

from __future__ import annotations

import unittest
import urllib.parse

from hub115.proxy.security import split_request_target
from hub115.proxy.server import _optimize_digit_search


def _run(target: str) -> tuple[bool, str | None]:
    path, raw_q = split_request_target(target)
    return _optimize_digit_search(path, raw_q, urllib.parse.parse_qs(raw_q, keep_blank_values=True))


def _types(target: str) -> str:
    _, raw_q = split_request_target(target)
    return urllib.parse.parse_qs(raw_q)["IncludeItemTypes"][0]


class TestDigitSearch(unittest.TestCase):
    def test_non_digit_terms_untouched(self) -> None:
        for term in ("阿凡达", "avatar", "1917abc", "7", " 5 ", "１２３", ""):
            q = urllib.parse.urlencode({"SearchTerm": term, "IncludeItemTypes": "Person"})
            self.assertEqual(_run(f"/emby/Users/u1/Items?{q}"), (False, None), term)
            self.assertEqual(_run(f"/emby/Persons?{urllib.parse.urlencode({'SearchTerm': term})}"), (False, None), term)

    def test_non_media_endpoints_short_circuit(self) -> None:
        for ep in ("/Persons", "/emby/Persons", "/emby/emby/Studios/", "/Genres", "/MusicGenres", "/Artists", "/emby/Artists/AlbumArtists", "/Tags"):
            self.assertEqual(_run(f"{ep}?searchterm=10585&Limit=24"), (True, None), ep)

    def test_pure_non_media_item_types_short_circuit(self) -> None:
        self.assertEqual(_run("/emby/Users/u1/Items?SearchTerm=10585&IncludeItemTypes=Episode"), (True, None))
        self.assertEqual(_run("/Items?SearchTerm=10585&IncludeItemTypes=Audio%2CMusicAlbum&Recursive=true"), (True, None))

    def test_media_only_and_untyped_pass_through(self) -> None:
        for types in ("Movie", "Series", "Movie,Series", "BoxSet", "Playlist"):
            q = urllib.parse.urlencode({"SearchTerm": "1917", "IncludeItemTypes": types})
            self.assertEqual(_run(f"/emby/Users/u1/Items?{q}"), (False, None), types)
        self.assertEqual(_run("/emby/Users/u1/Items?SearchTerm=2046&Recursive=true"), (False, None))

    def test_mixed_top_results_trimmed_preserving_other_params(self) -> None:
        q = urllib.parse.urlencode({
            "SearchTerm": "10585",
            "IncludeItemTypes": "Movie,Series,MusicArtist,MusicAlbum,Audio,Person,Playlist,BoxSet,Video",
            "Fields": "PrimaryImageAspectRatio,BasicSyncInfo",
            "Limit": "24",
            "api_key": "k",
        })
        sc, tgt = _run(f"/emby/Users/u1/Items?{q}")
        self.assertFalse(sc)
        assert tgt is not None
        self.assertTrue(tgt.startswith("/emby/Users/u1/Items?"))
        self.assertEqual(_types(tgt), "Movie,Series,Playlist,BoxSet,Video")
        kept = urllib.parse.parse_qs(split_request_target(tgt)[1])
        self.assertEqual(kept["Fields"], ["PrimaryImageAspectRatio,BasicSyncInfo"])
        self.assertEqual((kept["Limit"], kept["api_key"], kept["SearchTerm"]), (["24"], ["k"], ["10585"]))

    def test_other_endpoints_untouched(self) -> None:
        for ep in ("/emby/Users/u1/Items/Latest", "/emby/Shows/NextUp", "/emby/Items/123/Similar", "/emby/Videos/1/stream"):
            self.assertEqual(_run(f"{ep}?SearchTerm=10585&IncludeItemTypes=Episode"), (False, None), ep)


if __name__ == "__main__":
    unittest.main()
