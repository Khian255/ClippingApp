# Third-party notices for local moment scoring

## FluidCut local

`moment_ranker.py` adapts the local signal scoring ideas and weights from
`fluidcut/signals.py` in FluidCut local, commit
`d49737da085d72f93231f75f95e02be59d9cf659`:

- Source: https://github.com/kumard3/fluidcut-local
- License: MIT, Copyright (c) 2026 Cyphen Innovations Private Limited
- Full text: `licenses/fluidcut-local-LICENSE.txt`

The original scores a whole media file; this adaptation scores a shortlist of
candidate windows and adds optional YAMNet sound-event detection. It is not
affiliated with or endorsed by FluidCut.

## YAMNet ONNX model

The optional audio reaction model is downloaded at runtime, only when a clip
is audio-checked:

- URL: https://huggingface.co/zeropointnine/yamnet-onnx/resolve/ac2ca3bd45d12ec1f19f1144205ea529b4e9dedf/yamnet.onnx
- SHA-256: `1510041dce24a2e9e84ec546807ac408ae496da6d1ed41bc3ccba649623f8e19`
- Repository: https://huggingface.co/zeropointnine/yamnet-onnx
- Model card metadata: `license: apache-2.0`
- Upstream model: Google YAMNet, https://www.kaggle.com/models/google/yamnet

The Hugging Face repository is an ONNX conversion of Google's YAMNet model. Its
model card declares Apache-2.0; the repository tree does not include a separate
license file. The standard Apache License 2.0 text is included in
`licenses/yamnet-onnx-LICENSE.txt`.

The downloaded file is cached in `work/models/yamnet-ac2ca3bd.onnx` (ignored by
git). If the download is unavailable or fails verification, the app continues
without it and uses loudness, chat and speech signals.
