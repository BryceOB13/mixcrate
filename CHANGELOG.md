# Changelog

## Unreleased

- Folder structures: by playlist, artist, genre, tempo, key or month, in one folder, or your own.
  Playlist folders are the new default. **Move them** in the page, or `mixcrate library arrange`,
  moves saved tracks. Pick a structure and four example tracks travel into its folders.
- `MixCrate library.csv` lists how, when and where every track arrived, and the same is kept in each
  file's tags.
- A player that stays while you change tabs.
- Library: sliders for BPM and energy, a key picker, artist, playlist and tag filters, sortable
  columns, covers, and details for each track. The Artists tab is now part of it.
- The Library lists the songs on your playlists that are missing, with the reason and the date of the last
  try. Reasons are kept as each song finishes, and a song leaves the list once it is saved.
- Plan a set: drag tracks into another order with clashes marked as they move, take tracks out, undo,
  and save as a playlist. Plan from a playlist or from what the Library shows.
- Set plans weigh tempo, key, energy, vocals, artists and room to blend, then improve the whole order.
  Claude or a model on your own computer can plan a set too.
- Download matching now rejects unrequested clean, remix, sped-up and other recording variants,
  searches ten candidates per source, and verifies the actual audio duration before filing it.
  A mislabeled upload that differs by more than five seconds is deleted and the next candidate is
  tried; candidate errors retain the individual reasons for the failure.
- Built-in YouTube and SoundCloud search and audio acquisition can work without yt-dlp.
  SoundCloud progressive and HLS streams work natively; YouTube accepts directly supplied audio
  URLs. yt-dlp is included in every installation as a fallback for other stream forms, and its
  terminal command is installed alongside MixCrate.

- New page for `mixcrate web`: paste or drop links, see each one as a crate of tracks, and
  download everything that is ready with one button.
- The browser enables yt-dlp downloading at startup, and the quick-start and Docker installs include
  it. The Add music workflow is link-only; artist-profile import remains separate.
- Deezer tracks and metadata-only setlist rows can fetch a suitably matched recording, with the
  same fallback and weak-match protection as Spotify.
- Choose where music is saved and which folders are checked for songs you already have, from
  the page or in `mixcrate.yaml`. The defaults are `~/Downloads/MixCrate`, `~/Downloads` and
  `~/Desktop`.
- Library, Plan a set and Artists tabs in the page.
- Deezer tracks, albums, playlists and artist pages.
- Whole YouTube playlists, and a channel's videos, live and releases tabs. Spotify playlists up to
  100 tracks, and the releases on an artist page. Every tab of a SoundCloud profile. Short and share
  links, and links without `https://`.
- Internet Archive collections and searches, with one track per recording.
- Podcast episodes keep their whole title and get their show, season, number, length and artwork.
- Pages that hold an album are filed as one, with track numbers and the page's cover. Web `.m3u` and
  `.pls` files are read as playlists.
- PLS and text setlists, and the CSV columns that playlist exporters write.
- A list that could only be read in part says so, and syncing it removes nothing.
- Names guessed from a file name or page are replaced by the file's own tags.
- `MixCrate.command` starts the page with a double-click on a Mac.

## 0.1.0

- Track lists from Spotify, SoundCloud and YouTube links, CSV and M3U setlists, with no API keys
  needed for public links.
- Audio from Internet Archive items, podcast feeds, crawled web pages and direct links.
- One folder layout with tags, cover art and playlist files.
- BPM, beat grid, key, loudness, energy, structure and cue point analysis.
- Set planning by tempo, key and energy curve, with M3U8 and Rekordbox XML export.
- Command line and a local web page.
