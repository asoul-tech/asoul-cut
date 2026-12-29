"""FunASR 后端：Paraformer-zh + fsmn-vad + ct-punc，自带分句时间戳。速度极快，口语/噪声下准确率不如 Qwen3-ASR。"""

from __future__ import annotations

from pathlib import Path

import numpy as np


def model_name(cfg: dict) -> str:
    a = cfg["asr"]
    return f"{a['model']}+{a['vad_model']}+{a['punc_model']}"


class Transcriber:
    def __init__(self, cfg: dict, log=print, live: bool = False):
        from funasr import AutoModel

        a = cfg["asr"]
        log(f"  加载 {model_name(cfg)}")
        self.batch_size_s = a["batch_size_s"]
        self.model = AutoModel(
            model=a["model"], vad_model=a["vad_model"], punc_model=a["punc_model"],
            device=a["device"], disable_update=True, disable_pbar=True,
        )

    def __call__(self, audio: np.ndarray | str, offset: float = 0.0) -> list[dict]:
        res = self.model.generate(input=audio, batch_size_s=self.batch_size_s, sentence_timestamp=True)
        segs = []
        for s in res[0].get("sentence_info", []):
            text = s["text"].strip()
            if text:
                segs.append({"s": round(s["start"] / 1000 + offset, 3), "e": round(s["end"] / 1000 + offset, 3), "t": text})
        return segs

    def trim(self) -> None:
        pass

    def close(self) -> None:
        del self.model


def transcribe(wav: Path, cfg: dict, log) -> list[dict]:
    tr = Transcriber(cfg, log)
    try:
        return tr(str(wav))
    finally:
        tr.close()
