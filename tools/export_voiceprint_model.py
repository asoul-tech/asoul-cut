"""把声纹模型转成 ONNX（models/wespeaker-resnet34.onnx）：跑一次就行，转好以后认声音不用 torch。

要 pip install -e ".[voiceprint-export]"，全程 CPU。转完拿合成音频和 pyannote 的结果比一遍，对不上就报错、不留文件。
用法：python tools\\export_voiceprint_model.py [--src pyannote 的 embedding 目录] [--out 输出文件]
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path

os.environ["CUDA_VISIBLE_DEVICES"] = ""

import numpy as np  # noqa: E402
import torch  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
REPO = "pyannote/speaker-diarization-community-1"  # Hugging Face 上要先同意条款、hf auth login


class Net(torch.nn.Module):
    """只导出 fbank 之后的网络：fbank 由 voiceprint.fbank 用 numpy 算。"""

    def __init__(self, resnet):
        super().__init__()
        self.resnet = resnet

    def forward(self, feat):
        return self.resnet(feat)[1]


def main() -> None:
    from asoul_cut.voiceprint import SR, fbank
    from pyannote.audio import Inference, Model

    ap = argparse.ArgumentParser(description="把声纹模型转成 ONNX")
    ap.add_argument("--src", default=str(ROOT / "models" / REPO.split("/")[-1] / "embedding"))
    ap.add_argument("--out", default=str(ROOT / "models" / "wespeaker-resnet34.onnx"))
    a = ap.parse_args()
    src, out = Path(a.src), Path(a.out)
    if not (src / "pytorch_model.bin").exists():
        from huggingface_hub import snapshot_download

        snapshot_download(REPO, local_dir=str(src.parent), allow_patterns=["embedding/*"])

    model = Model.from_pretrained(str(src)).eval()
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".onnx.tmp")
    torch.onnx.export(Net(model.resnet).eval(), (torch.randn(1, 300, 80),), str(tmp), input_names=["feat"],
                      output_names=["emb"], dynamic_axes={"feat": {0: "batch", 1: "frames"}, "emb": {0: "batch"}},
                      opset_version=17, dynamo=False)

    import onnxruntime as ort

    sess = ort.InferenceSession(str(tmp), providers=["CPUExecutionProvider"])
    inf = Inference(model, window="whole", device=torch.device("cpu"))
    rng = np.random.default_rng(0)
    worst = 1.0
    for sec in (0.6, 1.5, 3.0, 10.0):
        x = rng.normal(0, 0.05, int(sec * SR)).astype(np.float32)
        p = np.asarray(inf({"waveform": torch.from_numpy(x[None]), "sample_rate": SR}))
        o = sess.run(None, {"feat": fbank(x)[None]})[0][0]
        worst = min(worst, float(p @ o / (np.linalg.norm(p) * np.linalg.norm(o))))
    del sess  # Windows 上还开着的文件改不了名
    if worst < 0.9999:
        tmp.unlink()
        raise SystemExit(f"转出来的模型和 pyannote 对不上（余弦相似度最低 {worst:.6f}）")
    tmp.replace(out)
    print(f"{out}：{out.stat().st_size / 1e6:.1f} MB，和 pyannote 的余弦相似度最低 {worst:.6f}")


if __name__ == "__main__":
    main()
