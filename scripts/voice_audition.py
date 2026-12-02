from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import soundfile as sf
from kokoro_onnx import Kokoro


PREVIEW_TEXT = (
    "Good morning. This is the AISCALPER paper-trading journal. "
    "Today we explain the market catalyst, the evidence behind the trade, "
    "the actual entry and exit, and the difference between realised and "
    "unrealised profit and loss. We also show the paper account's remaining "
    "cash and total equity. This is simulated paper trading, not investment advice."
)

VOICES = {
    "af_heart": "American English female voice; model index grade A",
    "af_bella": "American English female voice; model index grade A-",
    "am_michael": "American English male voice; model index grade C+",
}


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate free Kokoro English voice auditions.")
    parser.add_argument("--model", type=Path, default=Path("kokoro-v1.0.onnx"))
    parser.add_argument("--voices", type=Path, default=Path("voices-v1.0.bin"))
    parser.add_argument("--output", type=Path, default=Path("voice-audition"))
    args = parser.parse_args()
    if not args.model.is_file() or not args.voices.is_file():
        parser.error("Kokoro model and voice files must exist.")
    args.output.mkdir(parents=True, exist_ok=True)
    model = Kokoro(str(args.model), str(args.voices))
    for voice, description in VOICES.items():
        samples, rate = model.create(PREVIEW_TEXT, voice=voice, speed=1.0, lang="en-us")
        audio = np.asarray(samples, dtype=np.float32).reshape(-1)
        if audio.size == 0:
            raise RuntimeError(f"Voice {voice} produced an empty sample.")
        path = args.output / f"{voice}.wav"
        sf.write(path, audio, int(rate), subtype="PCM_16")
        print(f"Created {path.name} ({description}; {len(audio) / float(rate):.1f}s).")
    notes = [
        "# AISCALPER English voice audition",
        "",
        "Both files read the same script at the same normal speed.",
        "",
        "- `af_heart.wav` — American English female voice; model index grade A.",
        "- `af_bella.wav` — American English female voice; model index grade A-.",
        "- `am_michael.wav` — American English male voice; model index grade C+.",
        "",
        "Model: Kokoro 82M, ONNX v1.0. Model weights: Apache-2.0. Runtime: kokoro-onnx 0.6.1, MIT.",
        "Choose the voice by listening for naturalness, pronunciation, pacing and clarity.",
        "No trade data, private account information, or paid speech service is used in this audition.",
        "",
    ]
    (args.output / "README.md").write_text("\n".join(notes), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
