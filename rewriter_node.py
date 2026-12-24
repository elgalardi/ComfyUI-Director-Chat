"""H3 Ref2VA Rewriter 9B (local) as an LLM for Director Chat.

LightX2V's Qwen3.5-9B Ref2VA prompt rewriter, run inside ComfyUI on a stock Qwen3.5-9B text encoder with the
rewriter re-expressed as a LoRA (nynxz/Qwen3.5-9B). It is fed exactly the request format it was trained on
(LightX2V's Ref2VA prefix + MiniMax's official Ref2VA writing guide as the system prompt; duration on H3's frame
grid, aspect ratio, the request and the ordered reference pictures in the user turn), greedy, thinking off.

Two ways to use it:
- director off: the rewriter writes the prompt straight from the user's message and the reference pictures.
- director on: the director LLM connected to this node answers the chat as usual (its own system prompt and
  rules), then every prompt it writes is passed through the rewriter.
"""
from __future__ import annotations

import base64
import io as binary_io
import json
import math
import os
import re

import numpy as np
import torch
from PIL import Image

import comfy.sd
import comfy.utils
import folder_paths
from comfy_api.latest import io

HERE = os.path.dirname(os.path.abspath(__file__))
GUIDE_FILE = os.path.join(HERE, "rewriter", "VIDEO_PROMPT_WRITING_GUIDE_ref_en.txt")
NONE = "(none)"

# LightX2V's Ref2VA training prefix (as used by their inference script), followed by the official guide.
REF_PREFIX = (
    "You enhance prompts for reference-conditioned video and audio generation (Ref2VA). "
    "Infer reference roles from the user's prompt and supplied media. "
    "Preserve intent and explicit constraints while adding relevant visual and sound details. "
    "Follow the guide below and return only its six sections in order, "
    "with plain-text headers on separate lines and no Markdown fences.\n\n"
)
VISION = "<|vision_start|><|image_pad|><|vision_end|>"
REWRITTEN = "(Prompt rewritten by the H3 Ref2VA Rewriter 9B.)"
_ORIGINAL = re.compile(r"--- Director's original(?: \d+)? ---\n")
_PICTURE_LABEL = re.compile(r"^<Picture (\d+)>")
_SECTIONS = ("subject_definitions", "summary", "retention_analysis", "detailed_description", "overall_soundscape",
             "non_diegetic_music")


def h3_seconds(seconds):
    """H3's real length for a requested length: 24 fps on the 17k+5 frame grid (5 to 362 frames)."""
    wanted = max(5, int(math.ceil(float(seconds) * 24 - 1e-9)))
    return min(362, wanted + (5 - wanted % 17) % 17) / 24.0


GUIDE_URL = ("https://raw.githubusercontent.com/MiniMax-AI/MiniMax-H3/main/skills/h3-prompt-writing/references/"
             "ref-en.txt")


def _guide():
    """MiniMax's official Ref2VA writing guide (the rewriter's system prompt), fetched once from MiniMax's repo."""
    if not os.path.isfile(GUIDE_FILE):
        import urllib.request
        try:
            with urllib.request.urlopen(GUIDE_URL, timeout=30) as response:
                text = response.read().decode("utf-8")
        except Exception as error:  # noqa: BLE001 - told to the user in the chat
            raise RuntimeError(f"H3 Rewriter: could not download MiniMax's Ref2VA guide ({error}). Save {GUIDE_URL} "
                               f"as {GUIDE_FILE} and try again.") from error
        if "retention_analysis" not in text:
            raise RuntimeError("H3 Rewriter: the downloaded Ref2VA guide does not look right; try again later.")
        os.makedirs(os.path.dirname(GUIDE_FILE), exist_ok=True)
        with open(GUIDE_FILE, "w", encoding="utf-8") as f:
            f.write(text)
        return text
    with open(GUIDE_FILE, encoding="utf-8") as f:
        return f.read()


def _decode(url):
    if not str(url).startswith("data:image/"):
        return None
    with Image.open(binary_io.BytesIO(base64.b64decode(url.split(",", 1)[1]))) as image:
        pixels = np.array(image.convert("RGB"), copy=True)
    return torch.from_numpy(pixels).float().unsqueeze(0) / 255.0


def _parts(message):
    content = message.get("content", "")
    return [{"type": "text", "text": content}] if isinstance(content, str) else list(content or [])


def references_from_payload(payload):
    """The reference pictures (in <Picture N> order) and the last frame of the previous clip, when attached."""
    users = [m for m in payload.get("messages") or [] if m.get("role") == "user"]
    pictures, last_frame = {}, None
    if users:
        label = None
        for part in _parts(users[0]):
            if part.get("type") == "text":
                match = _PICTURE_LABEL.match(str(part.get("text", "")).strip())
                label = int(match.group(1)) if match else None
            elif part.get("type") == "image_url" and label is not None:
                image = _decode(part["image_url"]["url"])
                if image is not None:
                    pictures[label] = image
                label = None
        label = None
        for part in _parts(users[-1]):
            if part.get("type") == "text":
                label = "LAST FRAME of the last clip" in str(part.get("text", ""))
            elif part.get("type") == "image_url" and label:
                image = _decode(part["image_url"]["url"])
                if image is not None:
                    last_frame = image
                label = None
    return [pictures[n] for n in sorted(pictures)], last_frame


def seconds_from_payload(payload):
    system = next((m for m in payload.get("messages") or [] if m.get("role") == "system"), {})
    text = system.get("content") if isinstance(system.get("content"), str) else ""
    match = re.search(r"LENGTH: every video prompt is for one ([\d.]+)-second scene", text or "")
    return float(match.group(1)) if match else 10.0


def rewriter_messages(request, pictures, last_frame, seconds, aspect_ratio):
    """The ChatML prompt and its images, in LightX2V's Ref2VA request format."""
    request = re.sub(r"<(Picture|Video|Audio)\s+(\d+)>",
                     lambda m: {"Picture": "image", "Video": "video", "Audio": "audio"}[m[1]] + " " + m[2], request)
    if last_frame is not None:
        request += ("\nThis clip continues the previous clip without a cut, from the state described above. The "
                    "previous clip is attached by the workflow itself: it is not one of the supplied references.")
    user = (f"Target video duration: {h3_seconds(seconds):.6f} seconds.\nTarget aspect ratio: {aspect_ratio}.\n"
            "Use the supplied references in their labelled roles, following their individual instructions. "
            "Do not infer unheard audio contents.\nOriginal prompt:\n" + request.strip() + "\n")
    images = []
    for number, image in enumerate(pictures, 1):
        user += f"image {number}:\n{VISION}\n"
        images.append(image)
    prompt = (f"<|im_start|>system\n{REF_PREFIX}{_guide()}<|im_end|>\n<|im_start|>user\n{user}<|im_end|>\n"
              "<|im_start|>assistant\n<think>\n\n</think>\n\n")
    return prompt, images


def unknown_labels(text, pictures):
    """Labels the prompt cites that H3 will not get (pictures past the connected ones, any video or audio)."""
    bad = sorted({m[0] for m in re.finditer(r"<Picture (\d+)>", text) if int(m[1]) > pictures})
    bad += sorted(set(re.findall(r"<(?:Video|Audio) \d+>", text)))
    return [f"{label} (no such reference)" for label in bad]


def clean_history(payload):
    """The director sees its own earlier prompts, not the rewritten ones (otherwise it starts copying the H3 format
    and the rewriter notes)."""
    messages = []
    for message in payload.get("messages") or []:
        content = message.get("content")
        if message.get("role") == "assistant" and isinstance(content, str) and REWRITTEN in content:
            try:
                data = json.loads(content)
            except ValueError:
                data = None
            if isinstance(data, dict) and isinstance(data.get("reply"), str):
                parts = data["reply"].split(REWRITTEN)
                originals = [o.strip() for part in parts[1:] for o in _ORIGINAL.split(part)[1:] if o.strip()]
                data["reply"] = parts[0].strip()
                if originals and data.get("prompts"):
                    data["prompts"] = originals[:len(data["prompts"])]
                message = dict(message, content=json.dumps(data, ensure_ascii=False))
        messages.append(message)
    return dict(payload, messages=messages)


def clean_output(text):
    text = str(text or "")
    if "</think>" in text:
        text = text.rsplit("</think>", 1)[1]
    text = re.sub(r"^```[\w-]*\s*\n?|\n?\s*```$", "", text.strip()).strip()
    found = re.search(r"(?im)^\s*subject_definitions\s*:", text)
    return text[found.start():].strip() if found else text


class RewriterConnection:
    def __init__(self, clip, director, aspect_ratio, director_llm):
        self.clip = clip
        self.director = bool(director)
        self.aspect_ratio = aspect_ratio
        self.director_llm = director_llm
        self.model = "H3 Ref2VA Rewriter 9B" + (" + director" if self.director else "")
        self.context = {}

    def h3_set_context(self, **context):
        """Director Chat tells the rewriter what the user asked this turn (the payload holds it only inside notes)."""
        self.context = dict(context)

    def rewrite(self, request, payload):
        pictures, last_frame = references_from_payload(payload)
        seconds = float(self.context.get("seconds") or seconds_from_payload(payload))
        prompt, images = rewriter_messages(request, pictures, last_frame, seconds, self.aspect_ratio)
        clip = self.clip
        tokens = clip.tokenize(prompt, images=images, skip_template=True, min_length=1)
        generated = clip.generate(tokens, do_sample=False, max_length=max(4096, int(payload.get("max_tokens") or 0)),
                                  temperature=1.0, top_k=1, top_p=1.0, min_p=0.0, repetition_penalty=1.0,
                                  presence_penalty=0.0, seed=int(payload.get("seed", 0)))
        text = clean_output(clip.decode(generated))
        missing = [f"missing {name}" for name in _SECTIONS if not re.search(rf"(?im)^\s*{name}\s*:", text)]
        if not text or len(missing) == len(_SECTIONS):
            said = re.sub(r"\s+", " ", text)[:300] or "(nothing)"
            raise RuntimeError(f"H3 Rewriter: the model did not write an H3 prompt. It wrote: \u00ab{said}\u00bb")
        return text, missing + unknown_labels(text, len(pictures))

    def h3_chat_completion(self, payload):
        from . import llm_providers as sd
        if self.director:
            if self.director_llm is None:
                raise RuntimeError("H3 Rewriter: director is on, but no director LLM is connected to the rewriter node.")
            result = sd._external_llm_request(self.director_llm, clean_history(payload))
            content = (((result or {}).get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            text = content if isinstance(content, str) else "".join(
                str(p.get("text", "")) if isinstance(p, dict) else str(p) for p in content)
            from .prompt_chat import parse_full
            said = parse_full(text)
            if not said["prompts"]:
                return result  # a chat turn without prompts: the director's answer as it is
            rewritten = []
            notes = []
            for prompt in said["prompts"]:
                new, problems = self.rewrite(prompt, payload)
                rewritten.append(new)
                notes += problems
            originals = "\n\n".join(
                (f"--- Director's original {i} ---\n" if len(said["prompts"]) > 1 else "--- Director's original ---\n")
                + p.strip() for i, p in enumerate(said["prompts"], 1))
            warn = ("\n\nCheck: " + "; ".join(dict.fromkeys(notes)) + ".") if notes else ""
            data = {"reply": (said["reply"] + warn + "\n\n" + REWRITTEN + "\n\n" + originals).strip(),
                    "prompts": rewritten, "prompt_clips": said["clips"][:len(rewritten)],
                    "script": said["script"], "breakdown": said["breakdown"]}
            if said["verdict"] is not None:
                data.update(verdict=said["verdict"], problem=said["problem"], **{"continue": bool(said["continue"])})
            out = dict(result or {})
            out["choices"] = [{"message": {"content": json.dumps(data, ensure_ascii=False)}, "finish_reason": "stop"}]
            return out
        request = str(self.context.get("request") or "").strip()
        if not request and references_from_payload(payload)[1] is not None:
            request = "Continue the scene naturally from where the previous clip ended."
        if not request:
            raise RuntimeError("H3 Rewriter: it only writes prompts from a chat message. For scripts or plans, turn "
                               "director on and connect a director LLM.")
        text, missing = self.rewrite(request, payload)
        reply = "Prompt written by the H3 Ref2VA Rewriter 9B (director off)."
        if missing:
            reply += " Check: " + "; ".join(missing) + "."
        content = json.dumps({"reply": reply, "prompts": [text]}, ensure_ascii=False)
        return {"choices": [{"message": {"content": content}, "finish_reason": "stop"}], "usage": {}}


def _loras():
    return [NONE] + folder_paths.get_filename_list("loras")


def _pick(names, *words):
    for name in names:
        low = name.lower()
        if all(w in low for w in words):
            return name
    return NONE


class H3RewriterModel(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        names = _loras()
        return io.Schema(
            node_id="DirectorChatH3Rewriter",
            display_name="Director Chat — H3 Ref2VA Rewriter 9B (Local)",
            category="Director Chat",
            description=("LightX2V's Qwen3.5-9B Ref2VA prompt rewriter as the LLM of Director Chat, run in ComfyUI. "
                         "Connect the Load CLIP with qwen3.5_9b (the same one H3 uses, before Plato's Key) and pick the rewriter LoRA. "
                         "Director off: the rewriter writes the prompt from your message. Director on: the director "
                         "LLM below chats and writes as usual, then the rewriter rewrites each prompt."),
            inputs=[
                io.Clip.Input("clip", tooltip="Qwen3.5-9B from a Load CLIP node (any type, e.g. minimax; take it before Plato's Key)."),
                io.Combo.Input("rewriter_lora", options=names, default=_pick(names, "rewriter", "ref2va")),
                io.Float.Input("rewriter_strength", default=1.0, min=0.0, max=2.0, step=0.05,
                               tooltip="The rewriter was trained at 1.0."),
                io.Combo.Input("uncensored_lora", options=names, default=_pick(names, "hauhaucs"),
                               tooltip="Optional: removes refusals (nynxz HauhauCS LoRA)."),
                io.Float.Input("uncensored_strength", default=1.0, min=0.0, max=2.0, step=0.05),
                io.Boolean.Input("director", default=False,
                                 tooltip="On: the director LLM writes in the chat as usual and the rewriter rewrites "
                                         "its prompts. Off: the rewriter writes the prompt from your message."),
                io.Combo.Input("aspect_ratio", options=["16:9", "9:16"], default="16:9"),
                io.Custom("LLMMODEL").Input("director_llm", optional=True,
                                            tooltip="The LLM that directs when director is on (OpenRouter, API...)."),
            ],
            outputs=[io.Custom("LLMMODEL").Output("llm_model")],
        )

    @classmethod
    def execute(cls, clip, rewriter_lora, rewriter_strength, uncensored_lora, uncensored_strength, director,
                aspect_ratio, director_llm=None):
        if clip is None:
            raise ValueError("Connect a CLIP (Qwen3.5-9B) to the H3 Rewriter node.")
        if rewriter_lora == NONE:
            raise ValueError("Pick the rewriter LoRA (minimax-h3-prompt-rewriter-9b-ref2va...).")
        for name, strength in ((rewriter_lora, rewriter_strength), (uncensored_lora, uncensored_strength)):
            if name == NONE or not strength:
                continue
            lora = comfy.utils.load_torch_file(folder_paths.get_full_path_or_raise("loras", name), safe_load=True)
            _, clip = comfy.sd.load_lora_for_models(None, clip, lora, 0.0, float(strength))
        return io.NodeOutput(RewriterConnection(clip, director, aspect_ratio, director_llm))
