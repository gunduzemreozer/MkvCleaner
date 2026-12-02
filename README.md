# MkvCleaner

MkvCleaner is a command-line tool for inspecting and remuxing MKV movies on macOS and Windows. It helps you keep the tracks you want, find a Turkish subtitle that matches your copy of the film, and create a new MKV without re-encoding the video or audio.

## Quick start

Install [Python 3.13 or newer](https://www.python.org/downloads/) and [MKVToolNix](https://mkvtoolnix.download/). Make sure `mkvmerge` is on your `PATH`. The project uses the Python standard library.

From the repository folder, open the menu:

| macOS | Windows PowerShell |
| --- | --- |
| `python3 main.py` | `py main.py` |

The interface starts in English. Select **7 · Language / Dil** to switch to Turkish. MkvCleaner remembers the choice in the local, Git-ignored `.mkvcleaner-ui.json` file. Select a task number, then paste the MKV path or drag the file into the terminal when prompted.

| Menu | Action |
| --- | --- |
| **1** | Inspect the video, audio, and subtitle tracks and their default flags. |
| **2** | Find a Turkish subtitle, check its timing, and save a matching `.tr.srt`. |
| **3** | Choose tracks and defaults, optionally add subtitles, and remux after confirmation. |
| **4** | Find and verify a Turkish subtitle, then carry it into the remux workflow. |
| **5** | Check the timing of an existing Turkish SRT. Press Enter at the SRT prompt to use an embedded track. |
| **6** | Show the command guide. |
| **7** | Choose English or Turkish for the interface. |
| **8** | Clean subtitle caches and transcript reports in a folder, optionally including subfolders. |
| **0** | Exit. |

Use **4** to find a Turkish subtitle and remux the movie in one workflow. Choose the MKV once. A verified `.tr.srt` is added to the remux preview automatically. If that file already exists, the menu asks whether to reuse it as-is. If subtitle preparation fails or timing is uncertain, the workflow stops before remux. You still choose the retained tracks and confirm before writing the new MKV.

To run the two steps separately, use **2**, then select the saved `.tr.srt` at the `Add external subtitle?` prompt in **3**. Use **1** to inspect the new MKV.

The interface setting affects menus and application messages. The automatic subtitle finder searches for Turkish subtitles in either interface language.

Confirmation prompts show `[y/N]` in both languages. Enter `y` to confirm, or press Enter to decline.

## Commands

The examples use `python3`. In Windows PowerShell, use `py`. Replace the example file names with your own paths.

| Task | Command |
| --- | --- |
| Open the menu | `python3 main.py` |
| Inspect an MKV | `python3 main.py --analyze-only "Movie.mkv"` |
| Preview track choices | `python3 main.py "Movie.mkv"` |
| Remux after confirmation | `python3 main.py --remux "Movie.mkv"` |
| Look up the film title and original language, then preview | `python3 main.py --lookup-title "Movie.mkv"` |
| Look up the title and remux with a suggested output name | `python3 main.py --remux --lookup-title "Movie.mkv"` |
| Use a custom output name | `python3 main.py --remux --output-name "New name" "Movie.mkv"` |
| Find and verify a Turkish subtitle | `python3 subtitle_sync.py --find-turkish "Movie.mkv"` |
| Try every eligible Turkish candidate on the first results page, within quota | `python3 subtitle_sync.py --find-turkish --try-all "Movie.mkv"` |
| Check an external Turkish SRT | `python3 subtitle_sync.py "Movie.mkv" "Movie.tr.srt"` |
| Check an embedded Turkish SRT | `python3 subtitle_sync.py "Movie.mkv"` |
| List subtitle candidates | `python3 subtitle_search.py "Movie.mkv"` |
| List Turkish candidates by IMDb ID | `python3 subtitle_search.py --language tr tt15398776` |
| Show script options | `python3 main.py --help`, `python3 subtitle_sync.py --help`, or `python3 subtitle_search.py --help` |
| Show the application version | `python3 main.py --version` |

## Subtitle setup

- For timing checks, install [FFmpeg](https://ffmpeg.org/download.html) and [whisper.cpp](https://github.com/ggml-org/whisper.cpp). Put `ffmpeg` and `whisper-cli` on your `PATH`. Extracting embedded subtitles also uses MKVToolNix's `mkvextract`.
- Supply an English or multilingual whisper.cpp model with `--model "/path/to/model.bin"`. The default model location on macOS is `~/Library/Caches/MkvCleaner/ggml-base.en-q5_1.bin`. The model is installed separately.
- To search or download subtitles, register an [OpenSubtitles API consumer](https://www.opensubtitles.com/consumers). Create `.env.local` in the repository folder and add your own key. Git ignores this file.

```dotenv
OPENSUBTITLES_API_KEY=your_key_here
```

### How timing is checked

MkvCleaner uses short samples of English dialogue to verify an English SRT against the movie. It then compares the Turkish subtitle's timing against that reference across the film. Timing checks report alignment, a fixed offset, a supported frame-rate correction, or an uncertain result. A positive offset moves subtitles later. Translation accuracy is outside the timing check.

The automatic finder uses an embedded full English SRT when available. With English dialogue and no embedded full English SRT, it can try up to two online English references. After a reference is verified, it checks the first three Turkish candidates and expands the search when the match is weak or unclear. It applies a supported correction when needed, then saves the best match as `.tr.srt`. An uncertain result leaves no output file.

Existing SRTs are preserved. Use `--output` to save a found subtitle elsewhere, `--encoding cp1254` to check a Windows-1254 SRT, and `--audio-id` or `--reference-id` to select specific English tracks. Embedded SRTs are cached in `.mkvcleaner-subtitle-cache/` next to the movie. `--save-transcripts` writes a diagnostic report containing sampled dialogue.

When you run a subtitle check, MkvCleaner clears extracted SRT cache entries written more than seven days ago in that folder. A successful remux also clears cache entries it can match to that source MKV. For immediate cleanup, choose **8**, give a movie folder or MKV path, and optionally search subfolders. The program lists the cache locations and total size before asking for confirmation. This manual option also removes generated transcript reports. The program removes an empty cache directory and leaves MKVs, sidecar subtitles, and other hidden files alone.

### What goes online

Film lookup sends the inferred or approved title to Wikipedia and uses Wikidata for film metadata. OpenSubtitles search uses a film identifier or title and a fingerprint computed from small regions of the MKV. Media and audio samples are processed locally. Search-only mode lists candidates without downloading subtitles, and offline timing checks use local tracks or a supplied SRT.

## Track selection and remux

- Track suggestions keep the movie's original-language and Turkish audio and subtitles. English is kept automatically when it is the original language. MkvCleaner uses explicit original-language metadata or a confirmed online match where reliable and asks when the evidence is unclear. It accepts common ISO language aliases and BCP 47 tags.
- You can override track choices and default flags. Normal full Turkish subtitles are suggested as the default when available. External SRT, ASS, SSA, SUP/PGS, and VTT files can be added as selectable subtitle tracks.
- Remux previews list the intended output and estimated storage changes. The source MKV is preserved. The new file is normally named `Movie.cleaned.mkv` and is published after metadata checks pass. Plan for enough free space to hold the new copy alongside the source.
- The metadata checks cover retained and added tracks, codec details, track flags, attachments, and chapters. HDR and Dolby Vision playback can also be checked in a compatible player.

Adjust the defaults in [config.json](config.json).

## Develop and test

```bash
python3 -m unittest discover -v
```

Tests use temporary files, mocked media metadata, and mocked API responses. They can run without a movie library or external media tools.
