# Voice Conversion

Voice conversion turns speech into the same speech in another voice. It is its own capability, `VOICE_CONVERSION`, next to `TTS`, `ASR`, `TRANSLATION`, `VAD` and direct speech translation. It takes sound and returns sound. It never sees text.

Cloned text to speech is different: it reads text aloud in a saved voice, so it already sounds like that person. The usual translation path stays VAD, ASR, translation, cloned TTS. Conversion adds delay and can blur pronunciation, so it isn't added to that path, and no measurement so far shows a reason to change that.

## Signal paths

| Path | Route | Default |
| --- | --- | --- |
| Live voice | `BUS_PHYSICAL_MIC` → conversion → `BUS_VIRTUAL_MIC`, or `BUS_LOCAL_MONITOR` to try a voice | Off until started |
| My translated speech | direct translation audio → conversion → `BUS_VIRTUAL_MIC` | Off |
| Translated speech I hear | direct translation audio → conversion → `BUS_LOCAL_MONITOR` | Off |
| Stock text to speech | TTS audio → conversion → the usual bus | Off, and always skipped for a cloned voice |

Live voice uses no ASR, translation or TTS. It frees the translation models while it runs and can't run at the same time as live translation. The runtime refuses a route whose output would return to the microphone.

Translated captions don't depend on conversion. They continue if it fails.

## Saved voices

A voice profile's `reference.wav` is the only source of the voice, for TTS cloning and for every conversion model. Conversion never writes to it. What a model derives from it goes in `vc/<provider>/` inside the profile:

- `conditioning.wav`: the reference, trimmed and resampled for that model.
- `conditioning.json`: a fingerprint of the reference and the model's recipe.

The derived voice is rebuilt when the fingerprint no longer matches, so a new recording is used from the next stream. The `vc` folder can be deleted at any time.

## Models

Models are described by JSON manifests in `runtime/voice_conversion_manifests`. The runtime and the client have no code for a particular model. Downloads are pinned by size and SHA-256.

| Model | How it runs | License | Download |
| --- | --- | --- | --- |
| Chatterbox | Moving window, graphics card | [MIT](https://github.com/resemble-ai/chatterbox/blob/master/LICENSE) | 2.1 GB |
| MeanVC2 | Streams by itself, graphics card or CPU | [Apache-2.0, with speaker parts under CC BY-SA 3.0](https://huggingface.co/ASLP-lab/MeanVC2) | 342 MB |
| Seed-VC | Moving window, graphics card | [GPL-3.0](https://github.com/Plachtaa/seed-vc/blob/main/LICENSE) | 3.1 GB |
| Tone Color | Moving window, graphics card | [MIT](https://github.com/myshell-ai/OpenVoice/blob/main/LICENSE) | 66 MB |

All four run on [audio.cpp](https://github.com/0xShug0/audio.cpp) in a worker process that the runtime owns. The worker talks over its standard input and output, opens no port, and ends with the runtime. One conversion model is loaded at a time.

The packaged engine is for Windows (x64, Vulkan). On another system, set these before starting the runtime:

- `VOXPASSPORT_AUDIOCPP_LIBRARY`: path to an audio.cpp shared library with ABI 0.2.
- `VOXPASSPORT_VC_BACKEND`: `vulkan`, `cuda`, `metal` or `cpu`, to override the choice of backend.

No model is recommended yet. See [Measurements](#measurements).

To add a model that audio.cpp supports, add a manifest. For another engine or a remote service, implement `VoiceConversionProvider` in `runtime/inference/voice_conversion/contract.py` and name it as the manifest's `adapter`.

## Failures

- **The PC can't keep up.** The queue is bounded. The oldest speech is dropped, so the delay can't grow. The state becomes `behind`.
- **The model fails before any converted sound has come out.** It is loaded again once and the same speech is retried.
- **The model fails after sound has come out.** The stream stops with an error. Nothing is replayed.
- **After a failure** the output is silent. VoxPassport doesn't switch to another model, another voice or your own voice. Your own voice is sent only when you choose "Send my own voice".
- **A model fails while you switch to it.** The previous model and voice are restored.
- **You interrupt.** Queued converted speech is dropped.

Error codes are listed in `VoiceConversionErrorCode`.

## Diagnostics

`GET /api/voice-conversion`, and `voice_conversion` in `GET /api/status`, report the chosen model and voice, whether it's loaded, stream state, sample rates, queue, dropped blocks, gaps, processing time, estimated delay, and where the model runs. They hold no voice recordings. The estimated delay leaves out the sound devices' own buffers.

## Measurements

```text
python benchmarks/voice_conversion_benchmark.py --install --speech speech.wav --voice voice.wav --output benchmarks/voice_conversion
```

It sends the speech block by block through the same worker the app uses and writes the converted sound and a JSON report. Use the PC that will run the model.

The "Voice Conversion Models" workflow runs MeanVC2 and Tone Color this way on a Windows build machine that has no graphics card. It proves that the models load and convert. It says nothing about speed on a graphics card.

| Date | Model | Machine | Typical work per 160 ms | Slowest 5% | Added delay | Memory |
| --- | --- | --- | --- | --- | --- | --- |
| 2026-12-24 | MeanVC2 | GitHub Windows runner, CPU only | 70 ms | 117 ms | 390 ms | 515 MB |
| 2026-12-24 | Tone Color | GitHub Windows runner, CPU only | 13,220 ms | 13,644 ms | Can't keep up | 128 MB |

Not measured yet: any graphics card, Romanian, speaker similarity, video memory, and a call through the virtual microphone.
