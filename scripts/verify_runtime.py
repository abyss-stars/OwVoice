"""验证 OwVoice 运行环境是否满足推理或本地训练所需条件。"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import platform
import shutil
import sys
from pathlib import Path


CORE_IMPORTS = (
    "torch",
    "torchaudio",
    "numpy",
    "scipy",
    "librosa",
    "soundfile",
    "fastapi",
    "uvicorn",
    "requests",
    "pydantic",
    "transformers",
    "huggingface_hub",
    "matplotlib",
    "PySide6",
    "pytorch_lightning",
    "torchmetrics",
    "peft",
    "onnxruntime",
    "nltk",
)

TEXT_IMPORTS = (
    "cn2an",
    "pypinyin",
    "jieba",
    "split_lang",
    "fast_langdetect",
    "wordsegment",
    "g2p_en",
    "pyopenjtalk",
    "opencc",
    "ToJyutping",
    "g2pk2",
    "ko_pron",
)

ENGINE_IMPORTS = (
    "feature_extractor.cnhubert",
    "module.models",
    "AR.models.t2s_lightning_module",
    "text.cleaner",
    "BigVGAN.bigvgan",
)

TRAINING_IMPORTS = (
    "yaml",
    "psutil",
    "tensorboard",
    "gradio",
    "funasr",
    "modelscope",
    "av",
)


def import_group(names: tuple[str, ...]) -> dict[str, str]:
    result: dict[str, str] = {}
    for name in names:
        try:
            importlib.import_module(name)
        except Exception as exc:  # noqa: BLE001 - 展示具体失败模块
            result[name] = f"失败：{type(exc).__name__}: {exc}"
        else:
            result[name] = "通过"
    return result


def add_engine_paths(project_dir: Path) -> None:
    gsv_root = project_dir / "GPT-SoVITS"
    gsv_package = gsv_root / "GPT_SoVITS"
    for path in (gsv_root, gsv_package):
        if path.is_dir() and str(path) not in sys.path:
            sys.path.insert(0, str(path))


def check_files(project_dir: Path, *, training: bool = False) -> dict[str, str]:
    pretrained = project_dir / "GPT-SoVITS" / "GPT_SoVITS" / "pretrained_models"
    required = {
        "engine_api": project_dir / "GPT-SoVITS" / "api.py",
        "ffmpeg": project_dir / "GPT-SoVITS" / "ffmpeg.exe",
        "ffprobe": project_dir / "GPT-SoVITS" / "ffprobe.exe",
        "g2pw": project_dir / "GPT-SoVITS" / "GPT_SoVITS" / "text" / "G2PWModel" / "g2pW.onnx",
        "hubert": pretrained / "chinese-hubert-base" / "config.json",
        "roberta": pretrained / "chinese-roberta-wwm-ext-large" / "config.json",
        "sovits_v4": pretrained / "gsv-v4-pretrained" / "s2Gv4.pth",
        "vocoder_v4": pretrained / "gsv-v4-pretrained" / "vocoder.pth",
        "gpt_base": pretrained / "s1v3.ckpt",
        "nltk_tagger": project_dir / "data" / "nltk_data" / "taggers" / "averaged_perceptron_tagger",
        "nltk_tagger_eng": project_dir / "data" / "nltk_data" / "taggers" / "averaged_perceptron_tagger_eng",
        "nltk_cmudict": project_dir / "data" / "nltk_data" / "corpora" / "cmudict",
    }
    if training:
        required.update(
            {
                "training_script_s1": project_dir / "GPT-SoVITS" / "GPT_SoVITS" / "s1_train.py",
                "training_script_s2": project_dir / "GPT-SoVITS" / "GPT_SoVITS" / "s2_train.py",
                "dataset_script_text": project_dir / "GPT-SoVITS" / "GPT_SoVITS" / "prepare_datasets" / "1-get-text.py",
                "dataset_script_hubert": project_dir / "GPT-SoVITS" / "GPT_SoVITS" / "prepare_datasets" / "2-get-hubert-wav32k.py",
                "dataset_script_sv": project_dir / "GPT-SoVITS" / "GPT_SoVITS" / "prepare_datasets" / "2-get-sv.py",
                "dataset_script_semantic": project_dir / "GPT-SoVITS" / "GPT_SoVITS" / "prepare_datasets" / "3-get-semantic.py",
                "training_config": project_dir / "GPT-SoVITS" / "GPT_SoVITS" / "configs" / "s2v2Pro.json",
                "hubert": project_dir / "GPT-SoVITS" / "GPT_SoVITS" / "pretrained_models" / "chinese-hubert-base" / "config.json",
                "roberta": project_dir / "GPT-SoVITS" / "GPT_SoVITS" / "pretrained_models" / "chinese-roberta-wwm-ext-large" / "config.json",
                "speaker_model": project_dir / "GPT-SoVITS" / "GPT_SoVITS" / "pretrained_models" / "sv" / "pretrained_eres2netv2w24s4ep4.ckpt",
                "sovits_base": project_dir / "GPT-SoVITS" / "GPT_SoVITS" / "pretrained_models" / "v2Pro" / "s2Gv2Pro.pth",
                "sovits_discriminator": project_dir / "GPT-SoVITS" / "GPT_SoVITS" / "pretrained_models" / "v2Pro" / "s2Dv2Pro.pth",
                "gpt_base": project_dir / "GPT-SoVITS" / "GPT_SoVITS" / "pretrained_models" / "s1v3.ckpt",
            }
        )
    result = {
        name: "通过" if (path.is_file() or (name.startswith("nltk_") and path.is_dir())) else f"缺失：{path}"
        for name, path in required.items()
    }
    full_lid = pretrained / "fast_langdetect" / "lid.176.bin"
    result["language_detection_model"] = "通过（full）" if full_lid.is_file() else "通过（lite fallback）"
    return result


GROUPS = (
    ("core_imports", "核心依赖"),
    ("text_imports", "文本依赖"),
    ("engine_imports", "引擎模块"),
    ("training_imports", "训练依赖"),
    ("project_files", "项目文件"),
)


def render_summary(result: dict) -> str:
    """窄行摘要：终端折行越少，越不容易看到宽字符被拆开的假象。"""

    lines = [
        f"Python   {str(result.get('python', '')).split()[0]} · {result.get('platform', '')} · {result.get('machine', '')}",
    ]
    cuda = f"CUDA     {result.get('cuda_available')}"
    if result.get("torch"):
        cuda += f"（torch {result['torch']}"
        cuda += f" / CUDA {result['cuda']}）" if result.get("cuda") else "）"
    lines.append(cuda)
    if result.get("torch_error"):
        lines.append(f"torch    {result['torch_error']}")

    failures: list[str] = []
    for key, label in GROUPS:
        group = result.get(key)
        if not isinstance(group, dict) or not group:
            continue
        total = len(group)
        passed = sum(1 for value in group.values() if str(value).startswith("通过"))
        lines.append(f"{label}   {passed}/{total} 通过")
        failures.extend(f"{label} · {name}：{value}" for name, value in group.items() if not str(value).startswith("通过"))

    lines.append(f"结论     {'通过' if not failures else '未通过'}")
    for item in failures:
        lines.append(f"  · {item}")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-dir", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--skip-files", action="store_true", help="只检查 Python 导入，不检查项目资源文件")
    parser.add_argument("--training", action="store_true", help="额外检查本地训练依赖、脚本和预训练模型")
    parser.add_argument("--json", action="store_true", help="输出完整 JSON（默认只打印摘要）")
    args = parser.parse_args()
    project_dir = args.project_dir.resolve()
    # g2p_en 等文本前缀模块在 import 时会用 nltk.data.find 找词性标注器与 cmudict，
    # 找不到就调 nltk.download()。这里不指定 NLTK_DATA 的话它会联网抓 index.xml，
    # 而 nltk 3.10 的 SSRF 保护会拒绝经代理的抓取，于是最终检查里刷出一大段
    # "Security Violation"。前端启动时会设 NLTK_DATA，校验脚本必须保持一致。
    nltk_data_dir = project_dir / "data" / "nltk_data"
    if nltk_data_dir.is_dir():
        os.environ.setdefault("NLTK_DATA", str(nltk_data_dir))
    add_engine_paths(project_dir)

    result = {
        "python": sys.version,
        "platform": platform.platform(),
        "machine": platform.machine(),
        "cuda_available": False,
        "core_imports": import_group(CORE_IMPORTS),
        "text_imports": import_group(TEXT_IMPORTS),
        "engine_imports": import_group(ENGINE_IMPORTS),
    }
    if args.training:
        result["training_imports"] = import_group(TRAINING_IMPORTS)
    try:
        import torch

        result["cuda_available"] = bool(torch.cuda.is_available())
        result["torch"] = torch.__version__
        result["cuda"] = torch.version.cuda
    except Exception as exc:  # noqa: BLE001
        result["torch_error"] = f"{type(exc).__name__}: {exc}"

    if not args.skip_files:
        result["project_files"] = check_files(project_dir, training=args.training)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(render_summary(result))

    statuses = []
    for group in ("core_imports", "text_imports", "engine_imports", "training_imports"):
        if group not in result:
            continue
        statuses.extend(result[group].values())
    if not args.skip_files:
        statuses.extend(result["project_files"].values())
    return 0 if all(status.startswith("通过") for status in statuses) else 1


if __name__ == "__main__":
    raise SystemExit(main())
