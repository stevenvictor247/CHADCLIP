"""An owned test source with real speech: macOS `say` clips joined with short pauses over a generated moving test pattern."""

import json
import shutil
import subprocess
from pathlib import Path

PHRASES = [
    "Welcome back to the show everybody, today we are talking about clipping campaigns.",
    "The first rule is simple, always read the brief before you cut a single frame.",
    "Did you know that most rejected clips fail because of missing disclosure labels?",
    "Aurora Studios released a new trailer this week and the fans are going wild.",
    "Here is the trick, keep the hook inside the first three seconds.",
    "Never use music that you do not have the rights to post.",
    "Captions should stay clear of the buttons at the bottom of the screen.",
    "That is how you turn one long conversation into a short clip people share.",
]
PAUSE_S = 0.4


def _run(*cmd):
    subprocess.run([str(c) for c in cmd], check=True, capture_output=True)


def _duration(path) -> float:
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                       capture_output=True, text=True)
    try:
        return float(r.stdout.strip())
    except ValueError:   # e.g. `say` blocked in a sandbox writes an empty file
        return 0.0


def _speech_clip(text: str, out_wav: Path, has_say: bool) -> bool:
    """Write the phrase as 48k mono wav; True if it is real speech (False: a tone stood in)."""
    if has_say:
        aiff = out_wav.with_suffix(".aiff")
        subprocess.run(["say", "-v", "Samantha", "-o", str(aiff), text], capture_output=True)
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(aiff), "-ar", "48000", "-ac", "1", str(out_wav)],
                       capture_output=True)
        aiff.unlink(missing_ok=True)
        if _duration(out_wav) > 0.3:
            return True
    # no speech engine: a tone whose length follows the text, so timings still make sense
    _run("ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"sine=frequency=220:duration={len(text.split()) * 0.4}",
         "-ar", "48000", "-ac", "1", out_wav)
    return False


def make_spoken_fixture(dir, seconds: int = 75) -> dict:
    """Build source.mp4 (1280x720, 30 fps) and transcript.json in `dir`.

    Returns {"path", "words", "transcript_text", "known_words", "has_speech", "duration", "transcript_path"};
    words are {"start","end","text"} with times spread over each phrase by character count."""
    d = Path(dir)
    d.mkdir(parents=True, exist_ok=True)
    has_say = shutil.which("say") is not None
    spoke = has_say
    pause = d / "pause.wav"
    _run("ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"anullsrc=r=48000:cl=mono", "-t", PAUSE_S, pause)

    parts, words, segments, t, i = [], [], [], 0.0, 0
    while t < seconds:
        text = PHRASES[i % len(PHRASES)]
        wav = d / f"phrase{i}.wav"
        spoke = _speech_clip(text, wav, has_say) and spoke
        has_say = has_say and spoke   # once `say` fails, stop trying it
        dur = _duration(wav)
        toks = text.split()
        total = sum(len(w) for w in toks)
        at = t
        for w in toks:
            span = dur * len(w) / total
            words.append({"start": round(at, 2), "end": round(at + span, 2), "text": w})
            at += span
        segments.append({"start": round(t, 2), "end": round(t + dur, 2), "text": text})
        parts += [wav, pause]
        t += dur + PAUSE_S
        i += 1

    listing = d / "concat.txt"
    listing.write_text("".join(f"file '{p.name}'\n" for p in parts))
    audio = d / "speech.wav"
    _run("ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", listing, "-c", "copy", audio)
    total = _duration(audio)
    out = d / "source.mp4"
    _run("ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=size=1280x720:rate=30:duration={total:.2f}",
         "-i", audio, "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
         "-shortest", out)
    for p in set(parts) | {listing, audio}:
        p.unlink(missing_ok=True)

    known = sorted({w["text"].strip(".,?!").lower() for w in words})
    transcript = {"segments": segments, "words": words}
    (d / "transcript.json").write_text(json.dumps(transcript))
    return {"path": str(out), "words": words, "transcript_text": " ".join(s["text"] for s in segments),
            "known_words": known, "has_speech": spoke, "duration": total,
            "transcript_path": str(d / "transcript.json")}
