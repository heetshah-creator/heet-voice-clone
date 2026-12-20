# Voice clone (web)

Live: https://heet-voice-clone.vercel.app (access code required for every action)

- `/` (`index.html`): type text, pick a saved voice, get MP3 or 8 kHz phone audio.
- `/onboard.html`: add a voice: record or upload → checks → cleaned clip + editable
  transcript → 5 preview lines → name it and save.
- `api/speak.py`: text → speech with a saved Fish voice (`voice_id`, default `FISH_VOICE_ID`).
  Splits into ≤250-char sentence chunks, trims, joins with 0.25 s pauses, −18 LUFS.
- `api/onboard.py`: actions `check`, `preview`, `approve`, `voices` (see the docstring).
  Same checks and cleanup as `../studio/audio.py`. Previews are instant clones (reference sent
  inline, nothing saved); **approve** creates a private Fish voice tagged `voice-studio`
  (enhance_audio_quality off, exact transcript). Fish is the voice library: no other storage.

Generation uses the Fish API (Drama 3). It matched self-hosted Drama 3 in testing; the self-hosted
setup is in `../voice-compare/selfhost/` for production.

## Settings (Vercel → Project → Environment Variables)

`FISH_API_KEY`, `FISH_MODEL` (drama-3), `FISH_VOICE_ID` (default voice), `ACCESS_CODE`,
`SARVAM_API_KEY` (transcripts).

## Limits

- Uploads max 4 MB (Vercel request limit): about 4 minutes of compressed audio. Trim long videos,
  or export just the audio.
- Uploads must contain only the target speaker; no music/crowd/speaker separation yet.
- Anyone with the access code can create voices and spend Fish credit. Change `ACCESS_CODE` and
  redeploy to revoke access.
- No consent step (removed on request): keep consent records for anyone whose voice is cloned
  outside this tool (Fish licence and India's IT Rules 2026 labelling).

## Deploy

```bash
npx vercel --prod
```
