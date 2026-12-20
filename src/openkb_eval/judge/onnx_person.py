"""Local ONNX token classifier for Chinese person-name spans."""

import json
from hashlib import sha256
from pathlib import Path


class OnnxPersonModel:
    """Read BIO PERSON tags and preserve offsets in the input text."""

    def __init__(self, directory: Path) -> None:
        import onnxruntime as ort
        from tokenizers import Tokenizer

        model = directory / "onnx" / "model_quantized.onnx"
        tokenizer = directory / "tokenizer.json"
        config = directory / "config.json"
        settings = json.loads(config.read_text(encoding="utf-8"))
        labels = settings["id2label"]
        self._begin = next(int(index) for index, tag in labels.items() if tag == "B-PER")
        self._inside = next(int(index) for index, tag in labels.items() if tag == "I-PER")
        self._label_count = len(labels)
        self._tokenizer = Tokenizer.from_file(str(tokenizer))
        self._tokenizer.no_padding()
        self._tokenizer.enable_truncation(max_length=512, stride=64)
        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        self._session = ort.InferenceSession(
            str(model), sess_options=options, providers=["CPUExecutionProvider"]
        )
        self.version = "chinese-bert-mini-onnx/" + "/".join(
            sha256(path.read_bytes()).hexdigest() for path in (model, tokenizer, config)
        )

    def spans(self, text: str) -> list[tuple[int, int]]:
        import numpy as np

        encoding = self._tokenizer.encode(text)
        # Prefer the prediction furthest from a window edge on overlapping tokens.
        tokens: dict[tuple[int, int], tuple[int, int]] = {}
        for window in (encoding, *encoding.overflowing):
            arrays = {
                "input_ids": window.ids,
                "attention_mask": window.attention_mask,
                "token_type_ids": window.type_ids,
            }
            feed = {
                item.name: np.asarray([arrays[item.name]], dtype=np.int64)
                for item in self._session.get_inputs()
            }
            try:
                logits = self._session.run(["logits"], feed)[0]
            except Exception:
                raise RuntimeError("本地姓名模型推理失败") from None
            if (
                logits.shape != (1, len(window.ids), self._label_count)
                or not np.isfinite(logits).all()
            ):
                raise ValueError("本地姓名模型输出无效")
            for index, (offset, tag) in enumerate(
                zip(window.offsets, logits[0].argmax(axis=-1), strict=True)
            ):
                if offset[0] == offset[1]:
                    continue
                distance = min(index, len(window.ids) - index - 1)
                if offset not in tokens or distance > tokens[offset][0]:
                    tokens[offset] = (distance, int(tag))
        spans = []
        active = None
        for (start, end), (_, tag) in sorted(tokens.items()):
            if tag == self._inside and active and active[1] == start:
                active = (active[0], end)
                continue
            if active:
                spans.append(active)
            active = (start, end) if tag == self._begin else None
        if active:
            spans.append(active)
        return spans
