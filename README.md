# Channel automation starter

Makes one short explainer video per day: plan -> script -> voice + visuals -> mp4.
A ledger remembers every video so the AI never repeats a story.
All free tools. Runs on your own PC.

## Files

| File | Job |
|---|---|
| `bible.md` | Your series bible. The most important file. Edit it first. |
| `make_plan.py` | One time: creates the 200-day plan in `plan.json` |
| `make_script.py` | Writes today's screenplay to `out/dayN.json` (you can edit it) |
| `make_video.py` | Turns `out/dayN.json` into `out/dayN.mp4` |
| `ledger.py` | Records what you posted (the channel's memory) |
| `common.py` | Shared helpers |

## Setup (about 45 minutes)

### 1. Install the tools
- Python 3.11 or newer (python.org). On Windows, tick "Add Python to PATH".
- ffmpeg:
  - Windows: `winget install Gyan.FFmpeg` (then reopen the terminal)
  - Mac: `brew install ffmpeg`
  - Linux: `sudo apt install ffmpeg`
- Check: `ffmpeg -version` and `python --version` should both work.

### 2. Install the Python packages
Open a terminal inside this folder:
```
pip install -r requirements.txt
```

### 3. Get two free keys
- Gemini: https://aistudio.google.com (Get API key)
- Pexels: https://www.pexels.com/api (free stock video)

Copy `.env.example` to `.env` and paste both keys in. Never share `.env`.
If Gemini says the model name is wrong, put the current free "flash" model
name from AI Studio into `GEMINI_MODEL` in `.env`.

### 4. Edit `bible.md`
- Replace `[CHANNEL NAME]`.
- Replace the example script with 2-3 scripts you love (the AI copies their rhythm).
- Adjust tone and banned phrases to your taste.

### 5. Create the 200-day plan
```
python make_plan.py
```
Takes a few minutes. If it stops on a rate limit, run it again, it resumes.
Open `plan.json` and fix any episode you do not like.

### 6. Write your first script
```
python make_script.py
```
Read the output. Open `out/day1.json` and edit any line you want
(narration, visual search words, title, caption). Check the "facts to verify" list.

### 7. Make the video
```
python make_video.py
```
Watch `out/day1.mp4`. If it is not good enough, tweak and re-run (see Tuning).

### 8. Post it and record it
Upload manually to YouTube Shorts, Instagram Reels and Facebook Reels, using
the title, caption and hashtags in `out/day1.json`. Then:
```
python ledger.py add 1 --yt YOUTUBE_ID --ig INSTAGRAM_ID --fb FACEBOOK_ID
```
IDs are optional for now. Recording the day is what matters: the next script
reads the ledger so it will not repeat itself.

## Daily routine until full automation
```
python make_script.py     # edit out/dayN.json if you want
python make_video.py
# post it, then:
python ledger.py add N
```
Tip: make 3-5 videos ahead in one sitting so a busy day never breaks the streak.

## Tuning
- Voice: set `TTS_VOICE` in `.env`. English `en-US-AndrewNeural`, `en-IN-NeerjaNeural`,
  `en-IN-PrabhatNeural`. Tamil `ta-IN-PallaviNeural`, `ta-IN-ValluvarNeural`.
  Hindi `hi-IN-SwaraNeural`, `hi-IN-MadhurNeural`. List all: `edge-tts --list-voices`.
  For Tamil or Hindi, also write the bible in that language and tell the AI to write narration in it.
- Speed: `TTS_RATE=+10%` speaks faster.
- Music: drop royalty-free `.mp3` files into the `music/` folder (YouTube Audio Library
  is fine). One is picked at random, quietly. Volume: `MUSIC_VOLUME`.
- Captions: font size and position are in `ASS_HEAD` inside `make_video.py`.
- Bad stock clips: change the beat's `visual` words in `out/dayN.json` and re-run.

## Automation roadmap (next days)
1. **Telegram approval bot:** sends you the script, you reply "ok" or an edited
   version, auto-approves after a few hours if you do not answer.
2. **GitHub Actions daily schedule:** runs script + video; commits `ledger.db`
   back to the repo after each run (this also stops GitHub pausing the
   schedule after 60 days of no activity).
3. **YouTube upload API:** in Google Cloud, publish the OAuth app to
   **Production**, or the login token expires every 7 days. Uploads from new API
   projects may stay private until Google's audit passes, so keep manual
   upload as a fallback.
4. **Instagram + Facebook Reels API:** needs an Instagram Professional account
   linked to a Facebook Page and a Meta developer app. Instagram fetches the
   video from a public URL, so use Cloudflare R2 free storage.
5. **Analytics loop:** weekly job writes views back into the ledger so the AI
   learns what works.
6. **Failure alerts** to Telegram, and a buffer of 5-7 finished videos.

## Rules that keep the channel alive
- One niche, one voice, one video a day at first.
- Keep reviewing scripts. Check facts. Wrong facts kill trust fast.
- Use only royalty-free music and clips.
- Never post the same video with the same text everywhere: change the caption per platform.
