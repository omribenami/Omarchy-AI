"""Cut satellite training recordings (voice/satellite.py, record-word and
record-room) into the clips openWakeWord's training takes.

    python scripts/wake_training/cut_clips.py CAPTURE_DIR OUT_DIR

record-word WAVs: one clip per spoken word, found by its loudness on the
first channel, written from both channels (the detector hears both).
record-room WAVs: 2 s pieces of the room, to be taught as "not the word".
OUT_DIR gets positive/ and room/, and a zip of both for the notebook."""

import pathlib
import sys
import wave
import zipfile

import numpy as np

RATE = 16000
FRAME = 320  # 20 ms
MIN_WORD, MAX_WORD = 0.3, 2.0  # seconds of speech that can be one word
PAD = 0.25  # seconds kept around it
GAP = 0.35  # quieter than this long: the next word
ROOM_PIECE = 2.0


def read(path):
    with wave.open(str(path)) as recording:
        frames = np.frombuffer(
            recording.readframes(recording.getnframes()), dtype="<i2"
        )
        return frames.reshape(-1, recording.getnchannels())


def write(path, samples):
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(RATE)
        out.writeframes(np.asarray(samples, dtype="<i2").tobytes())


def channels(audio):
    """The channels that hold sound: a one-channel device's second is silence."""
    return [c for c in range(audio.shape[1]) if np.any(audio[:, c])]


def words(signal):
    """(start, end) samples of each stretch loud enough above the room."""
    usable = len(signal) // FRAME * FRAME
    rms = np.sqrt(
        (signal[:usable].astype(np.float32).reshape(-1, FRAME) ** 2).mean(axis=1)
    )
    level = max(np.percentile(rms, 20) * 4, np.percentile(rms, 95) * 0.25)
    loud = rms >= level
    found, start, quiet = [], None, 0
    for i, on in enumerate(loud):
        if on:
            start = i if start is None else start
            quiet = 0
        elif start is not None:
            quiet += 1
            if quiet * FRAME / RATE >= GAP:
                found.append((start, i - quiet + 1))
                start, quiet = None, 0
    if start is not None:
        found.append((start, len(loud)))
    return [
        (a * FRAME, b * FRAME)
        for a, b in found
        if MIN_WORD <= (b - a) * FRAME / RATE <= MAX_WORD
    ]


def main(captures, out):
    captures, out = pathlib.Path(captures).expanduser(), pathlib.Path(out).expanduser()
    (out / "positive").mkdir(parents=True, exist_ok=True)
    (out / "room").mkdir(parents=True, exist_ok=True)
    count = {"positive": 0, "room": 0}
    for path in sorted(captures.glob("*-record-word.wav")):
        audio = read(path)
        pad = int(PAD * RATE)
        for start, end in words(audio[:, 0]):
            a, b = max(0, start - pad), min(len(audio), end + pad)
            for channel in channels(audio):
                write(
                    out
                    / "positive"
                    / f"{path.stem}-{count['positive']:04d}-ch{channel}.wav",
                    audio[a:b, channel],
                )
            count["positive"] += 1
    piece = int(ROOM_PIECE * RATE)
    for path in sorted(captures.glob("*-record-room.wav")):
        audio = read(path)
        for start in range(0, len(audio) - piece, piece):
            for channel in channels(audio):
                write(
                    out / "room" / f"{path.stem}-{start // piece:04d}-ch{channel}.wav",
                    audio[start : start + piece, channel],
                )
            count["room"] += 1
    with zipfile.ZipFile(out / "house_clips.zip", "w", zipfile.ZIP_DEFLATED) as archive:
        for clip in sorted((out / "positive").glob("*.wav")) + sorted(
            (out / "room").glob("*.wav")
        ):
            archive.write(clip, clip.relative_to(out))
    print(
        f"{count['positive']} words (x channels) in {out / 'positive'}, {count['room']} room pieces in "
        f"{out / 'room'}; upload {out / 'house_clips.zip'} to the notebook"
    )


if __name__ == "__main__":
    main(*sys.argv[1:3])
