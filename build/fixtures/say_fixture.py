#!/usr/bin/env python3
"""Make a synthetic speech fixture with macOS `say` (plan 5.3; lane L01).

Out: a 16 kHz mono 16-bit WAV of exactly the requested length, and a JSON
manifest of who speaks when. Speakers take turns in the order given, one slot of
--turn-seconds each (the last slot ends at --seconds). Each turn's speech starts
at its slot's start and ends inside the slot; silence fills the rest. Speech that
runs long is said again with fewer words; it is never cut, so the manifest's text
names exactly the words the WAV holds, and a slot that no whole utterance fits
fails the request (nothing is written). The words
are drawn at random (seeded) from a small generic vocabulary in the speaker's
language, so a fixture holds no real speech and no names.

    python3 build/fixtures/say_fixture.py --out f.wav --speaker Samantha:en \\
        --speaker Paulina:es --seconds 300 --turn-seconds 20 [--seed 0] [--manifest f.json]

`say` falls back to its default voice, with exit 0, for a voice that is not
installed, so every voice is checked against `say -v ?` first, together with its
language. It does the same for an installed voice it cannot run at the time, so a
probe in each voice and in the default voice is compared before the turns
(`_refuse_fallen_back`), and each turn not in the default voice with the default voice's
saying of its words (`_refuse_a_fallen_back_turn`). The default voice is told from a voice
that fell back to it by name (`_DefaultVoice`): its probe and turns are never refused, and
once its name is known its own turns are not checked. Standard library only.
"""
import argparse
import itertools
import json
import math
import os
import random
import re
import secrets
import subprocess
import sys
import tempfile
import unicodedata
import wave
from dataclasses import dataclass
from pathlib import Path

RATE = 16000
WORDS_PER_MINUTE = 175
SPEECH_SHARE = 0.8  # the words are sized to fill this share of a slot
TRIES = 4  # attempts to fit a whole utterance inside a turn's slot before the request fails
PROBE = "The quiet river and the yellow bridge."  # said in every voice before the turns

VOCABULARY = {
    "en": ("the morning garden table window river paper coffee bridge yellow quiet market number simple "
           "travel follow carry several small large early late open close light water stone green orange "
           "music letter season winter summer autumn spring north south kitchen station ticket bottle planet "
           "engine pencil basket cloud thunder bicycle harbour island forest valley meadow village corner "
           "minute hour moment reason answer question evening").split(),
    "es": ("la mañana jardín mesa ventana río papel café puente amarillo tranquilo mercado número sencillo "
           "viaje seguir llevar varios pequeño grande temprano tarde abrir cerrar luz agua piedra verde "
           "naranja música carta estación invierno verano otoño primavera norte sur cocina billete botella "
           "planeta motor lápiz cesta nube trueno bicicleta puerto isla bosque valle pradera pueblo esquina "
           "minuto hora momento razón respuesta pregunta noche").split(),
}


@dataclass(frozen=True)
class Speaker:
    voice: str
    language: str


class SaySynth:
    """macOS `say`, writing 16 kHz mono 16-bit WAV."""

    def voices(self) -> dict:
        listing = subprocess.run(["say", "-v", "?"], capture_output=True, text=True, check=True, timeout=60).stdout
        found = (re.match(r"^(.*?)\s+([a-z]{2,3}_[A-Za-z0-9]+)\s+#", line) for line in listing.splitlines())
        return {m.group(1).strip(): m.group(2) for m in found if m}

    def default_voice(self) -> str:
        """The listed name of the voice `say` speaks in when it is given none (the system voice)."""
        script = ('ObjC.import("AppKit"); var s = $.NSSpeechSynthesizer; '
                  'ObjC.unwrap(s.attributesForVoice(s.defaultVoice).objectForKey("VoiceName"))')
        return subprocess.run(["osascript", "-l", "JavaScript", "-e", script], capture_output=True,
                              text=True, check=True, timeout=60).stdout.strip()

    def speak(self, voice: str, text: str, out_path: Path) -> None:
        """One turn of the fixture."""
        self.render(voice, text, out_path)

    def render(self, voice, text: str, out_path: Path) -> None:
        """`text` said as a turn is, in `voice` or, where `voice` is None, in the default voice:
        audio for the fallback checks, compared and never written into a fixture."""
        named = [] if voice is None else ["-v", voice]
        subprocess.run(["say", *named, "-r", str(WORDS_PER_MINUTE), "-o", str(out_path),
                        "--file-format=WAVE", "--data-format=LEI16@16000", "--channels=1", text],
                       check=True, capture_output=True, timeout=600)


def _resolve_voice(voice: str, installed: dict) -> str:
    """The installed name for `voice`: an exact listed name, or the one name it starts ("Samantha (...)")."""
    if voice in installed:
        return voice
    matches = {name for name in installed if name.split(" (")[0] == voice}
    if len(matches) != 1:
        raise ValueError(f"voice not installed (see `say -v ?`): {voice}")
    return matches.pop()


def _check(speakers, seconds, turn_seconds, installed) -> list:
    """The speakers with each voice's installed name, or ValueError for a bad request."""
    if not speakers:
        raise ValueError("at least one speaker is needed")
    if not (math.isfinite(seconds) and math.isfinite(turn_seconds)):
        raise ValueError("--seconds and --turn-seconds must be finite numbers")
    if seconds <= 0 or turn_seconds <= 0:
        raise ValueError("--seconds and --turn-seconds must be above 0")
    if round(seconds * RATE) < 1 or round(turn_seconds * RATE) < 1:
        raise ValueError(f"--seconds and --turn-seconds must each be at least one sample (1/{RATE} s)")
    resolved = [_resolve_voice(s.voice, installed) for s in speakers]
    if len(set(resolved)) != len(resolved):
        raise ValueError("each speaker needs a voice of its own")
    for speaker, name in zip(speakers, resolved):
        if speaker.language not in VOCABULARY:
            raise ValueError(f"language must be one of {sorted(VOCABULARY)}: {speaker.language}")
        if installed[name].split("_")[0] != speaker.language:
            raise ValueError(f"voice {speaker.voice} speaks {installed[name]}, not {speaker.language}")
    return [Speaker(name, speaker.language) for speaker, name in zip(speakers, resolved)]


def _text(rng: random.Random, language: str, count: int) -> str:
    words = [rng.choice(VOCABULARY[language]) for _ in range(count)]
    sentences, i = [], 0
    while i < len(words):
        n = rng.randint(5, 10)
        chunk = words[i:i + n]
        sentences.append(" ".join([chunk[0].capitalize(), *chunk[1:]]) + ".")
        i += n
    return " ".join(sentences)


def _read_pcm(path: Path) -> bytes:
    with wave.open(str(path), "rb") as w:
        if (w.getnchannels(), w.getsampwidth(), w.getframerate()) != (1, 2, RATE):
            raise RuntimeError(f"say wrote {w.getnchannels()} ch, {8 * w.getsampwidth()} bit, {w.getframerate()} Hz")
        return w.readframes(w.getnframes())


class _DefaultVoice:
    """The default voice's name, asked of `synth` once, and only when a check finds a voice
    said as the default voice: a run in which nothing is said alike never starts `osascript`.
    The checks decide by this name, never by bytes alone, because the default voice asked for
    by name need not say a text as it does with no voice named (MacinTalk voices give a
    second rendering now and then)."""

    def __init__(self, synth):
        self._synth, self._name = synth, None

    @property
    def name(self) -> str:
        if self._name is None:
            name = self._synth.default_voice()
            if not name:   # no voice is listed as "", so every match would be refused under it
                raise RuntimeError("macOS did not name its default voice")
            self._name = name
        return self._name

    def known_to_be(self, voice: str) -> bool:
        """True when the name has been asked already and is `voice`; never asks."""
        return self._name is not None and self._name == voice


def _refuse_fallen_back(synth, speakers: list, default: _DefaultVoice, scratch: Path) -> None:
    """Before the turns: the probe said in each speaker's voice and in the default voice.
    `say` says a voice it cannot run in its default voice and exits 0 (it did so, for minutes
    at a time, with installed voices), so a voice whose probe is the default voice's, byte
    for byte, is refused by name, unless it is the default voice by name too; so are two
    voices whose probes are the same (one replaced by the other)."""
    def said(voice):
        synth.render(voice, PROBE, scratch)
        return _read_pcm(scratch)
    unnamed = said(None)
    probes = {s.voice: said(s.voice) for s in speakers}
    for voice, pcm in probes.items():
        if pcm == unnamed and voice != default.name:
            raise ValueError(f"voice {voice} falls back to the default voice ({default.name}): "
                             "its probe is the default voice's, byte for byte")
    for a, b in itertools.combinations(probes, 2):
        if probes[a] == probes[b]:
            raise ValueError(f"voices {a} and {b} say the probe alike, byte for byte: macOS has "
                             "replaced one with the other")


def _refuse_a_fallen_back_turn(synth, speaker: Speaker, default: _DefaultVoice, text: str, pcm: bytes,
                               scratch: Path, turn: int) -> None:
    """A voice can fall back after its probe: a turn that is the default voice's saying of
    the same words, byte for byte, is refused, unless the voice is the default voice by name.
    Costs one more `say` call per turn."""
    synth.render(None, text, scratch)
    if _read_pcm(scratch) == pcm and speaker.voice != default.name:
        raise ValueError(f"turn {turn}: voice {speaker.voice} fell back to the default voice part way "
                         "through: the turn is the default voice's, byte for byte")


def _speak_within(synth, speaker: Speaker, frames: int, rng: random.Random, scratch: Path, turn: int):
    """One whole utterance for turn `turn`'s slot of `frames` samples: (text, pcm), len(pcm) // 2 <= frames.

    Raises ValueError when none of TRIES utterances fits: audio is never cut, so the
    text always names exactly the words the audio holds.
    """
    count = max(1, int(frames / RATE * SPEECH_SHARE * WORDS_PER_MINUTE / 60))
    shortest = None
    for _ in range(TRIES):
        text = _text(rng, speaker.language, count)
        synth.speak(speaker.voice, text, scratch)
        pcm = _read_pcm(scratch)
        said = len(pcm) // 2
        if said <= frames:
            return text, pcm
        shortest = said if shortest is None else min(shortest, said)
        count = max(1, int(count * frames / said * 0.9))
    raise ValueError(f"turn {turn}: no whole utterance fits its {frames / RATE:g} s slot (the shortest of "
                     f"{TRIES} tries took {shortest / RATE:g} s); change --seconds or --turn-seconds")


def _reserve(final: Path, finals: list):
    """A new empty file beside `final`, for staging or for the last run's file: (path, fd).
    Its name is random and it is created only if it did not exist, so it is this run's own;
    a name that is the same file as any of `finals`, however they are spelt, is never used."""
    while True:
        path = final.with_name(f".say_fixture-{secrets.token_hex(8)}.partial")
        if any(_same_file(path, other) for other in finals):
            continue
        try:
            return path, os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
        except FileExistsError:
            continue


def _publish(staged: list, finals: list) -> None:
    """Move each (staging file, final name) of `staged` into place, as one step. A final
    name's last-run file is first moved to a reserved name (a folder cannot be moved onto a
    file, so a folder at a final name fails the step); when any rename fails, each final
    name already changed gets its last-run file back, or loses the new one where there was
    none, before the error goes on. A last-run file that cannot be put back stays under its
    reserved name."""
    done = []  # (final name, its last-run file's reserved name or None), in order
    try:
        for staging, final in staged:
            last = None
            if os.path.lexists(final):
                last, fd = _reserve(final, finals)
                os.close(fd)
                try:
                    os.replace(final, last)
                except BaseException:
                    os.unlink(last)
                    raise
            done.append((final, last))
            os.replace(staging, final)
    except BaseException:
        for final, last in reversed(done):
            try:
                if last is None:
                    final.unlink(missing_ok=True)
                else:
                    os.replace(last, final)
            except OSError:
                pass  # the error that stopped the step is the one raised
        raise
    for _, last in done:
        if last is not None:
            os.unlink(last)


def make_fixture(out_wav: Path, speakers: list, seconds: float, turn_seconds: float, *,
                 seed: int = 0, synth=None, manifest_path=None) -> dict:
    """Write the WAV to `out_wav` and return its manifest, written to `manifest_path` too
    when one is given. Each is written to a staging file of its own (`_reserve`) and both
    are moved into place by one step (`_publish`) only once both are written, so a failure
    leaves the last run's pair as it was, or no pair where there was none."""
    synth = synth or SaySynth()
    requested = list(speakers)  # recorded as `voice`, the name callers look a speaker up by
    speakers = _check(requested, seconds, turn_seconds, synth.voices())  # said by, and recorded as `say_voice`
    default = _DefaultVoice(synth)
    with tempfile.TemporaryDirectory() as tmp:
        _refuse_fallen_back(synth, speakers, default, Path(tmp) / "probe.wav")
    rng = random.Random(seed)
    total, slot = round(seconds * RATE), round(turn_seconds * RATE)
    turns = []
    out_wav = Path(out_wav)
    finals = [out_wav] if manifest_path is None else [out_wav, Path(manifest_path)]
    staged = []  # (staging file, final name) of each output written so far
    try:
        path, fd = _reserve(out_wav, finals)
        staged.append((path, out_wav))
        with tempfile.TemporaryDirectory() as tmp, os.fdopen(fd, "wb") as raw, wave.open(raw, "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(RATE)
            start = 0
            while start < total:
                frames = min(slot, total - start)
                index = len(turns) % len(speakers)
                text, pcm = _speak_within(synth, speakers[index], frames, rng, Path(tmp) / "turn.wav", len(turns) + 1)
                if not default.known_to_be(speakers[index].voice):   # the default voice's turns are its own
                    _refuse_a_fallen_back_turn(synth, speakers[index], default, text, pcm,
                                               Path(tmp) / "default.wav", len(turns) + 1)
                out.writeframes(pcm + bytes(2 * frames - len(pcm)))
                turns.append({"speaker": f"S{index + 1}", "start_s": start / RATE,
                              "end_s": (start + len(pcm) // 2) / RATE, "text": text})
                start += frames
        manifest = _manifest(total, turn_seconds, seed, requested, speakers, turns)
        if manifest_path is not None:
            path, fd = _reserve(finals[1], finals)
            staged.append((path, finals[1]))
            with os.fdopen(fd, "wb") as raw:
                raw.write((json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        _publish(staged, finals)
    finally:
        for path, _ in staged:  # moved into place already, unless the run failed
            path.unlink(missing_ok=True)
    return manifest


def _manifest(total: int, turn_seconds: float, seed: int, requested: list, said: list, turns: list) -> dict:
    """Each speaker's `voice` is the name asked for and `say_voice` the name `say -v ?` lists for it."""
    return {
        "generator": "build/fixtures/say_fixture.py",
        "sample_rate": RATE, "channels": 1, "sample_width_bytes": 2,
        "seconds": total / RATE, "turn_seconds": turn_seconds, "seed": seed,
        "words_per_minute": WORDS_PER_MINUTE,
        "speakers": [{"id": f"S{i + 1}", "voice": r.voice, "say_voice": s.voice, "language": s.language}
                     for i, (r, s) in enumerate(zip(requested, said))],
        "turns": turns,
    }


def _same_file(a: Path, b: Path) -> bool:
    """True when `a` and `b` name one file, links followed: the same resolved path, the same
    existing file, or the same folder on disk and the same name as the folder compares names
    (APFS ignores Unicode normalisation, and case unless the volume is case-sensitive)."""
    a, b = Path(a).resolve(), Path(b).resolve()
    if a == b or (a.exists() and b.exists() and os.path.samefile(a, b)):
        return True
    try:
        same_folder = os.path.samefile(a.parent, b.parent)
    except OSError:
        return False
    try:
        case_sensitive = os.pathconf(a.parent, "PC_CASE_SENSITIVE") == 1
    except (OSError, ValueError):
        case_sensitive = False

    def fold(name):
        name = unicodedata.normalize("NFD", name)
        return name if case_sensitive else unicodedata.normalize("NFD", name.casefold())
    return same_folder and fold(a.name) == fold(b.name)


def _speaker(arg: str) -> Speaker:
    voice, sep, language = arg.rpartition(":")
    if not sep or not voice:
        raise argparse.ArgumentTypeError(f"expected VOICE:LANGUAGE, got {arg}")
    return Speaker(voice, language)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", type=Path, required=True, help="the WAV to write")
    parser.add_argument("--manifest", type=Path, help="the JSON manifest (default: --out with .json)")
    parser.add_argument("--speaker", type=_speaker, action="append", required=True,
                        help="VOICE:LANGUAGE, once per speaker, in turn order (LANGUAGE: en or es)")
    parser.add_argument("--seconds", type=float, required=True, help="length of the fixture")
    parser.add_argument("--turn-seconds", type=float, required=True, help="length of each turn's slot")
    parser.add_argument("--seed", type=int, default=0, help="seed for the words")
    args = parser.parse_args(argv)
    manifest_path = args.manifest or args.out.with_suffix(".json")
    if _same_file(args.out, manifest_path):
        print(f"say_fixture: --manifest {manifest_path} names the same file as --out", file=sys.stderr)
        return 2
    try:
        make_fixture(args.out, args.speaker, args.seconds, args.turn_seconds, seed=args.seed,
                     manifest_path=manifest_path)
    except (ValueError, OSError, subprocess.SubprocessError, RuntimeError) as error:
        # A bad request, a failed or timed-out `say`, an unexpected WAV, a failed write: a
        # message and exit 2, never a traceback. make_fixture has removed its staging files
        # and left the last run's pair as it was.
        print(f"say_fixture: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
