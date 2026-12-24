"""Artist and title as read from upload titles and file names. Every name in here is made up."""
from __future__ import annotations

import pytest

from mixcrate.providers.base import split_title

U = "Uploader One"  # a channel whose name is on neither side of a title
FILE = "Unknown Artist"  # what a file name is read with, since no uploader is known


@pytest.mark.parametrize("raw,title", [
    ("Song Name - Guest One Remix", "Song Name - Guest One Remix"),
    ("Other Artist - Song Name", "Other Artist - Song Name"),
    ("Song Name | Part Two", "Song Name | Part Two"),
    ("Song Name (Official Audio)", "Song Name"),
    ("01 Song Name", "01 Song Name"),
])
def test_a_topic_channel_is_the_artist_and_its_titles_stay_whole(raw, title):
    assert split_title(raw, "Some Artist - Topic") == ("Some Artist", title)


@pytest.mark.parametrize("raw,uploader,artist,title", [
    ("Episode One | Chapter 1, A Series", "Channel One", "Channel One", "Episode One | Chapter 1, A Series"),
    ("Night One | Some Artist - Song Name", U, U, "Night One | Some Artist - Song Name"),
    ("Some Artist - Song Name | Live Session", U, "Some Artist", "Song Name | Live Session"),
    ("Song Name - Some Artist | Live Session", "Some Artist", "Some Artist", "Song Name | Live Session"),
    ("Some Artist | Song Name", "Some Artist", "Some Artist", "Song Name"),
    ("Some Artist | Song Name | Live Session", "Some Artist", "Some Artist", "Song Name | Live Session"),
])
def test_a_pipe_starts_the_extras_unless_the_uploader_is_named_before_it(raw, uploader, artist, title):
    assert split_title(raw, uploader) == (artist, title)


@pytest.mark.parametrize("label", [
    "Original Mix", "Extended Mix", "Radio Edit", "Club Mix", "Remix", "Live", "Live Version", "Instrumental",
    "Acoustic", "Acoustic Version", "Acapella", "Extended", "Remaster", "Remastered", "Remastered 2011",
    "2011 Remaster", "2011 Remastered Version", "(Original Mix)",
])
def test_a_version_label_on_the_right_stays_with_the_title(label):
    assert split_title(f"Song Name - {label}", U) == (U, f"Song Name - {label}")


@pytest.mark.parametrize("raw,uploader,artist,title", [
    ("Some Artist - Song Name - Original Mix", U, "Some Artist", "Song Name - Original Mix"),
    ("Some Artist - Live at the Hall", U, "Some Artist", "Live at the Hall"),
    ("Some Artist - Live", "Some Artist", "Some Artist", "Live"),
    ("Some Artist - Remix", "Some Artist Official", "Some Artist", "Remix"),
])
def test_a_version_word_splits_when_more_than_the_label_is_there(raw, uploader, artist, title):
    assert split_title(raw, uploader) == (artist, title)


@pytest.mark.parametrize("raw,uploader,artist", [
    ("Song Name - Some Artist", "Some Artist", "Some Artist"),
    ("Song Name - Some Artist", "SomeArtistVEVO", "Some Artist"),
    ("Song Name - Some Artist", "Some Artist Official", "Some Artist"),
    ("Song Name - Some Artist", "Some Artist Music", "Some Artist"),
    ("Song Name - Some Artist", "Some Artist TV", "Some Artist"),
    ("Song Name - SOME ARTIST", "some-artist", "SOME ARTIST"),
    ("Song Name - Some Ártist", "Some Artist", "Some Ártist"),
    ("Song Name - Some Artist, Guest One", "Some Artist", "Some Artist, Guest One"),
    ("Song Name - Some Artist & Guest One", "Some Artist", "Some Artist & Guest One"),
    ("Song Name - Some Artist x Guest One", "Some Artist", "Some Artist x Guest One"),
    ("Song Name - Some Artist feat. Guest One", "Some Artist", "Some Artist feat. Guest One"),
    ("Song Name (Video Oficial) - Some Artist, Guest One", "Some Artist", "Some Artist, Guest One"),
    ("Song Name \u2013 Some Artist", "Some Artist", "Some Artist"),
])
def test_a_title_that_puts_the_song_first_is_turned_round_on_the_artists_own_channel(raw, uploader, artist):
    assert split_title(raw, uploader) == (artist, "Song Name")


def test_upload_notes_after_the_artist_do_not_hide_a_reversed_title():
    raw = "Project for a dream - Piero Piccioni (Original Score) [LoFilm Music]"
    assert split_title(raw, "Piero Piccioni") == ("Piero Piccioni", "Project for a dream")


def test_an_artist_dash_without_a_preceding_space_still_splits_the_title():
    assert split_title("Leon Ware- Holiday", "Here Is Soul & Funk") == ("Leon Ware", "Holiday")


@pytest.mark.parametrize("raw,uploader,artist,title", [
    ("Some Artist - Song Name", "Some Artist", "Some Artist", "Song Name"),
    ("Some Artist - Some Artist", "Some Artist", "Some Artist", "Some Artist"),
    ("Other Artist - Song Name", U, "Other Artist", "Song Name"),
    ("Song Name - Guest One & Some Artist", "Some Artist", "Song Name", "Guest One & Some Artist"),
    ("Song Name - Some Artist", "", "Song Name", "Some Artist"),
])
def test_the_left_side_stays_the_artist_in_every_other_title(raw, uploader, artist, title):
    assert split_title(raw, uploader) == (artist, title)


@pytest.mark.parametrize("label", [
    "(Official Video)", "[Official Audio]", "(Official Music Video)", "(Video Oficial)", "[Vídeo Oficial]",
    "(Audio Oficial)", "(Performance Video)", "(Lyric Video)", "(Lyrical Video)", "(Letra)", "(Visualizer)",
    "(Official M/V)", "(MV)", "(HD)", "[4K Remaster]", "(Official Video) [4K Remaster]", "(Free Download)",
])
def test_a_video_label_in_brackets_is_dropped(label):
    assert split_title(f"Some Artist - Song Name {label}", U) == ("Some Artist", "Song Name")


@pytest.mark.parametrize("raw,title", [
    ("Some Artist - Song Name (Guest One Remix)", "Song Name (Guest One Remix)"),
    ("Some Artist - Song Name (Live at the Hall)", "Song Name (Live at the Hall)"),
    ("Some Artist - Song Name (Extended Mix)", "Song Name (Extended Mix)"),
    ("Some Artist - Song Name (Acoustic)", "Song Name (Acoustic)"),
    ("Some Artist - Song Name (Guest One Remix) (Official Video)", "Song Name (Guest One Remix)"),
    ("Some Artist - Song Name (Official Live Video)", "Song Name (Official Live Video)"),
    ("Some Artist - Song Name (Official Remix)", "Song Name (Official Remix)"),
    ("Some Artist - Song Name (Live Performance Video)", "Song Name (Live Performance Video)"),
    ("Some Artist - Song Name (MV Mix)", "Song Name (MV Mix)"),
])
def test_a_bracket_that_names_another_recording_is_kept(raw, title):
    assert split_title(raw, U) == ("Some Artist", title)


@pytest.mark.parametrize("raw,title", [
    ("Some Artist - Song Name (Official Video [HD])", "Song Name"),
    ("Some Artist - Song Name [Official Video (4K)]", "Song Name"),
    ("Some Artist - Song Name (Guest One Remix [Official Video])", "Song Name (Guest One Remix)"),
    ("Some Artist - Song Name (Live [HD])", "Song Name (Live)"),
])
def test_a_label_in_a_bracket_inside_a_bracket_is_dropped(raw, title):
    assert split_title(raw, U) == ("Some Artist", title)


def test_a_bracket_left_open_stays_in_the_title():
    raw = "Some Artist - Song Name (Official Video"
    assert split_title(raw, U) == ("Some Artist", "Song Name (Official Video")


@pytest.mark.parametrize("ending", [
    "Official Video", "- Official Music Video", "| Official Lyric Video", "Official Audio",
    "Official Visualizer", "Official MV", "Official Performance Video", "Music Video", "Lyric Video",
    "Performance Video", "Video Oficial", "- VIDEO OFICIAL", "Vídeo Oficial", "Audio Oficial", "Video Lyric",
    "M/V",
    "#newmusic", "#newmusic #dance", "(Official Video) #newmusic", "Official Video #newmusic",
])
def test_a_video_label_or_hashtags_at_the_end_are_dropped(ending):
    assert split_title(f"Some Artist - Song Name {ending}", U) == ("Some Artist", "Song Name")


def test_a_label_after_the_only_dash_leaves_the_uploader_as_the_artist():
    assert split_title("Song Name - VIDEO OFICIAL", "Label One") == ("Label One", "Song Name")
    assert split_title("Song Name - (Official Video)", "Some Artist") == ("Some Artist", "Song Name")
    assert split_title("Song Name | Official Video", "Some Artist") == ("Some Artist", "Song Name")


@pytest.mark.parametrize("raw,uploader,artist,title", [
    ("Some Artist - The Video", U, "Some Artist", "The Video"),
    ("Some Artist - Audio", U, "Some Artist", "Audio"),
    ("Some Artist - Song Name Lyrics", U, "Some Artist", "Song Name Lyrics"),
    ("Some Artist - The MV", U, "Some Artist", "The MV"),
    ("Some Artist - Song Name #9", U, "Some Artist", "Song Name #9"),
    ("Some Artist - Song #1 Hit", U, "Some Artist", "Song #1 Hit"),
    ("Some Artist - #Hashtag", U, "Some Artist", "#Hashtag"),
    ("#one #two", U, U, "#one #two"),
    ("Official Video", U, U, "Official Video"),
    ("(Official Video)", U, U, "(Official Video)"),
])
def test_words_that_are_the_title_itself_are_kept(raw, uploader, artist, title):
    assert split_title(raw, uploader) == (artist, title)


@pytest.mark.parametrize("prefix", ["A1.", "B2)", "AA1.", "01", "01.", "01 -", "09)", "3.", "12.", "12)",
                                    "Track 4 -", "Track 04.", "track 12:"])
def test_a_track_position_in_front_of_artist_and_title_is_dropped(prefix):
    assert split_title(f"{prefix} Some Artist - Song Name", U) == ("Some Artist", "Song Name")


@pytest.mark.parametrize("raw,uploader", [
    ("Track 4 - Song Name", U),
    ("track 12 \u2013 Song Name", U),
    ("02 - Song Name", FILE),
])
def test_a_track_position_with_a_dash_after_it_is_not_taken_for_the_artist(raw, uploader):
    assert split_title(raw, uploader) == (uploader, "Song Name")


@pytest.mark.parametrize("raw", ["03 Song Name", "07 Summer Mix", "A1. Song Name", "B2) Song Name",
                                 "3. Song Name", "Track 04. Song Name", "Track 4: Song Name"])
def test_a_number_in_front_of_a_lone_title_is_kept(raw):
    assert split_title(raw, FILE) == (FILE, raw)
    assert split_title(raw, U) == (U, raw)


@pytest.mark.parametrize("raw,uploader,artist,title", [
    ("88", U, U, "88"),
    ("5. Etude", U, U, "5. Etude"),
    ("10 Song Name", U, U, "10 Song Name"),
    ("7 Paper Boats - Song Name", U, "7 Paper Boats", "Song Name"),
    ("12 Some Artist - Song Name", U, "12 Some Artist", "Song Name"),
    ("A1 Some Artist - Song Name", U, "A1 Some Artist", "Song Name"),
    ("01 - 99 Things", U, "01", "99 Things"),
    ("03 Someone - Song Name", "03 Someone", "03 Someone", "Song Name"),
])
def test_a_number_that_may_belong_to_a_name_is_kept(raw, uploader, artist, title):
    assert split_title(raw, uploader) == (artist, title)


def test_a_dash_between_two_years_is_part_of_the_title():
    raw = "Summer Mix 2005 - 2008 by Some Artist"
    assert split_title(raw, U) == (U, raw)
    assert split_title("Some Artist 2005 - Song Name", U) == ("Some Artist 2005", "Song Name")
    assert split_title("Some Artist - 1999", U) == ("Some Artist", "1999")


def test_a_very_long_title_is_read_like_a_short_one():
    open_brackets = "Song Name " + "(official " * 400
    assert split_title(open_brackets, U) == (U, open_brackets.rstrip())
    assert split_title("Some Artist" + " " * 5000 + "- Song Name", U) == ("Some Artist", "Song Name")
    assert split_title("Song Name - " + "TV" * 2000, "Some Artist") == ("Song Name", "TV" * 2000)


def test_spaces_and_zero_width_characters_at_the_ends_are_dropped():
    for raw in ("Some Artist - Song Name (Video Oficial) \u200b\u2060", "\ufeffSome Artist - Song Name  "):
        assert split_title(raw, U) == ("Some Artist", "Song Name")


@pytest.mark.parametrize("name,artist,title", [
    ("01 Some Artist - Song Name", "Some Artist", "Song Name"),
    ("A1. Some Artist - Song Name", "Some Artist", "Song Name"),
    ("Some Artist - Song Name (Extended Mix)", "Some Artist", "Song Name (Extended Mix)"),
    ("Some Artist - Song Name (Guest One Remix)", "Some Artist", "Song Name (Guest One Remix)"),
    ("Some Artist - Song Name", "Some Artist", "Song Name"),
    ("Song Name", FILE, "Song Name"),
    ("Song Name - Original Mix", FILE, "Song Name - Original Mix"),
])
def test_a_file_name_is_read_as_artist_and_title(name, artist, title):
    assert split_title(name, FILE) == (artist, title)


@pytest.mark.parametrize("raw,uploader,artist,title", [
    ("Some Artist - Song Name (Official Video)", U, "Some Artist", "Song Name"),
    ("Some Artist - Song Name (Guest One Remix)", U, "Some Artist", "Song Name (Guest One Remix)"),
    ("Premiere: Some Artist - Song Name", U, "Some Artist", "Song Name"),
    ("Some Artist \u2013 Song Name", U, "Some Artist", "Song Name"),
    ("Some Artist · Song Name", U, "Some Artist", "Song Name"),
    ("Some Artist-Song Name", U, U, "Some Artist-Song Name"),
    ("Song Name", U, U, "Song Name"),
    ("Song Name", "", "Unknown Artist", "Song Name"),
    ("", U, U, ""),
])
def test_titles_read_as_they_did_before(raw, uploader, artist, title):
    assert split_title(raw, uploader) == (artist, title)
