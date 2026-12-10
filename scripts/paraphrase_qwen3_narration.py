"""Offline multilingual narration paraphraser powered by local Qwen3-4B safetensors.

Runs in an isolated short-lived subprocess (/venv/main/bin/python3) while ComfyUI is idle
so GPU VRAM is 100% released upon process exit before CosyVoice3 / ACE-Step / H3 run.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

LANG_LABELS = {
    "en": "English",
    "es": "Spanish (Español)",
    "zh": "Chinese (简体中文)",
    "yue": "Cantonese / Chinese (中文)",
    "fr": "French (Français)",
    "de": "German (Deutsch)",
    "pt": "Portuguese (Português)",
    "it": "Italian (Italiano)",
    "ru": "Russian (Русский)",
    "ja": "Japanese (日本語)",
    "ko": "Korean (한국어)",
}

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_CYRILLIC_RE = re.compile(r"[\u0400-\u04ff]")


def _clean_for_tts(text: str, lang: str) -> str:
    out = (text or "").strip()
    # Strip any leaked <think>...</think> blocks or surrounding quotes/labels
    out = re.sub(r"<think>[\s\S]*?</think>", "", out, flags=re.IGNORECASE).strip()
    out = re.sub(r"^(?:Narration|Voiceover|Rewritten|Paraphrase|旁白|文案)\s*[:：]\s*", "", out, flags=re.IGNORECASE)
    out = out.strip(" \"'“”‘’")
    # Convert scripture chapter:verse (e.g. 12:19) into natural spoken words
    if lang == "en":
        out = re.sub(r"\b(\d{1,3})\s*:\s*(\d{1,3})\b", r"\1 verse \2", out)
    elif lang == "es":
        out = re.sub(r"\b(\d{1,3})\s*:\s*(\d{1,3})\b", r"\1 versículo \2", out)
    # Replace em-dashes and semicolons with natural spoken comma pauses
    out = out.replace("—", ", ").replace("–", ", ").replace("...", ", ")
    out = re.sub(r"\s+", " ", out).strip()
    return out


def _passes_language_check(text: str, lang: str) -> bool:
    if not text or len(text) < 8:
        return False
    if lang not in {"zh", "yue", "ja"} and _CJK_RE.search(text):
        return False
    if lang != "ru" and _CYRILLIC_RE.search(text):
        return False
    if lang in {"zh", "yue"} and len(_CJK_RE.findall(text)) < 4:
        return False
    if lang == "es":
        lower = f" {text.lower()} "
        es_hits = sum(1 for w in (" que ", " no ", " te ", " tu ", " su ", " por ", " para ", " si ", " pero ", " cuando ", " porque ", " alguien ", " vida ") if w in lower)
        en_hits = sum(1 for w in (" the ", " you ", " your ", " when ", " because ", " someone ", " don't ", " they ") if w in lower)
        if en_hits > es_hits:
            return False
    return True


def _ngram_overlap(a: str, b: str, lang: str) -> float:
    if lang in {"zh", "yue", "ja"}:
        ta = [c for c in re.sub(r"\W+", "", a)]
        tb = [c for c in re.sub(r"\W+", "", b)]
        n = 3
    else:
        ta = re.findall(r"\w+", a.lower())
        tb = re.findall(r"\w+", b.lower())
        n = 3
    if len(ta) < n or len(tb) < n:
        return 0.0
    sa = {tuple(ta[i : i + n]) for i in range(len(ta) - n + 1)}
    sb = {tuple(tb[i : i + n]) for i in range(len(tb) - n + 1)}
    if not sb:
        return 0.0
    return len(sa & sb) / max(1, len(sb))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--job", required=True)
    args = parser.parse_args()

    t0 = time.monotonic()
    req = json.loads(Path(args.job).read_text(encoding="utf-8"))
    source_text = str(req["source_text"] or "").strip()
    lang = str(req.get("language") or "en").strip().lower()
    target_units = int(req.get("target_units") or 0)
    weights_path = Path(req.get("weights_path") or "/workspace/ComfyUI/models/text_encoders/qwen_3_4b.safetensors")
    tok_dir = Path(req.get("tokenizer_dir") or "/workspace/ComfyUI/comfy/text_encoders/qwen25_tokenizer")
    out_json = Path(req["output_json"])

    os.environ.update({"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "TOKENIZERS_PARALLELISM": "false"})

    import torch
    from safetensors.torch import load_file
    from transformers import AutoTokenizer, Qwen3Config, Qwen3ForCausalLM

    device = "cuda" if torch.cuda.is_available() else "cpu"
    sd = load_file(str(weights_path), device=device)
    vocab_size, hidden_size = sd["model.embed_tokens.weight"].shape
    inter_size = sd["model.layers.0.mlp.up_proj.weight"].shape[0]
    head_dim = sd["model.layers.0.self_attn.q_norm.weight"].shape[0]
    num_heads = sd["model.layers.0.self_attn.q_proj.weight"].shape[0] // head_dim
    num_kv_heads = sd["model.layers.0.self_attn.k_proj.weight"].shape[0] // head_dim
    num_layers = max(int(k.split(".")[2]) for k in sd if k.startswith("model.layers.")) + 1

    cfg = Qwen3Config(
        vocab_size=vocab_size,
        hidden_size=hidden_size,
        intermediate_size=inter_size,
        num_hidden_layers=num_layers,
        num_attention_heads=num_heads,
        num_key_value_heads=num_kv_heads,
        head_dim=head_dim,
        max_position_embeddings=40960,
        rms_norm_eps=1e-6,
        rope_theta=1000000.0,
        tie_word_embeddings=True,
        dtype=torch.bfloat16,
    )
    with torch.device(device):
        torch.set_default_dtype(torch.bfloat16)
        model = Qwen3ForCausalLM(cfg)
        torch.set_default_dtype(torch.float32)
    model.load_state_dict(sd, assign=True, strict=False)
    model.tie_weights()
    model.eval()
    del sd

    tok = AutoTokenizer.from_pretrained(str(tok_dir), local_files_only=True)
    lang_label = LANG_LABELS.get(lang, f"the exact same language ({lang})")
    is_cjk = lang in {"zh", "yue", "ja"}
    if target_units <= 0:
        if is_cjk:
            target_units = max(12, int(round(len(re.sub(r"\s+", "", source_text)) * 0.92)))
        else:
            target_units = max(8, int(round(len(source_text.split()) * 0.92)))
    unit_kind = "characters" if is_cjk else "words"

    best_text = ""
    for attempt, temp in enumerate((0.45, 0.25, 0.6), start=1):
        sys_msg = (
            f"You are a professional voiceover writer. Rewrite and paraphrase the user's spoken monologue into fresh, "
            f"natural, emotionally resonant spoken phrasing STRICTLY in {lang_label}.\n"
            f"Hard rules:\n"
            f"1. Write 100% in {lang_label} ONLY. Never translate into another language and never insert characters from any other language.\n"
            f"2. Keep the exact same core meaning, emotional tone, and speaker perspective (I / you / we), while rephrasing every sentence with fresh words.\n"
            f"3. Target length: approximately {target_units} {unit_kind} (keep concise so spoken duration fits cleanly).\n"
            f"4. Write numbers out naturally for speech. Output ONLY the final spoken narration text, with no quotes, titles, or notes."
        )
        prompt = (
            f"<|im_start|>system\n{sys_msg}<|im_end|>\n"
            f"<|im_start|>user\nOriginal {lang_label} monologue:\n{source_text}<|im_end|>\n"
            f"<|im_start|>assistant\n<think>\n\n</think>\n\n"
        )
        inputs = tok(prompt, return_tensors="pt").to(device)
        with torch.inference_mode():
            out = model.generate(
                **inputs,
                max_new_tokens=max(80, min(360, target_units * 4)),
                temperature=temp,
                top_p=0.88,
                repetition_penalty=1.08,
                do_sample=True,
                eos_token_id=[151645, 151643],
                pad_token_id=151643,
            )
        cand = _clean_for_tts(tok.decode(out[0][inputs["input_ids"].shape[1] :], skip_special_tokens=True), lang)
        if _passes_language_check(cand, lang):
            best_text = cand
            if _ngram_overlap(source_text, cand, lang) < 0.55:
                break

    payload = {
        "status": "succeeded" if best_text else "fallback_required",
        "language": lang,
        "target_units": target_units,
        "paraphrased_text": best_text,
        "overlap_3gram": round(_ngram_overlap(source_text, best_text, lang), 4) if best_text else None,
        "elapsed_seconds": round(time.monotonic() - t0, 3),
    }
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
