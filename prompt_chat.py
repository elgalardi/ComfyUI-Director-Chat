"""Director Chat: talk with the LLM inside the node, then pick the prompt that goes on.

The node pauses the workflow (like Easy-Use's PromptAwait): while it waits, the chat in the node is live. Every
message is answered by the connected LLM, with the reference pictures in view. Finished prompts come back as cards
with a Use button; Use sends that prompt, and only that prompt, down the workflow, which then continues.

The conversation is kept in the node (saved with the workflow); New chat starts an empty one and keeps the old
one in Previous chats, where it can be opened again. Seconds per Scene sets the length the prompts are written for;
reasoning lets the LLM think first. Direction Controls are not used here: the conversation decides everything. Use on a card while nothing runs queues the
workflow with that prompt and no waiting. With wait_for_chat off the node never waits: it passes the last chosen
prompt on, which suits queuing several runs. ComfyUI's Cancel (or the node's Stop) ends a waiting chat."""
import json
import math
import os
import queue
import re
import shutil
import sys
import threading
import time

from comfy_api.latest import io

REFS = io.Custom("DIRECTOR_CHAT_REFS")  # the chat's pictures, audio and videos in one cable

MAX_PICTURES = 9
REASONING_TOKENS = 8000
EVENT = "directorchat.state"

# No built-in role: the system prompt the user pastes decides what the chat is for (reference-to-video, i2v, t2v,
# images...). The node only adds how the chat works (format, pictures, script).
DEFAULT_SYSTEM_PROMPT = ""

# Ready-made system prompts (this pack's system_prompts folder, one .txt each); "User" means the text you write
SYSTEM_USER = "User"
SYSTEM_DEFAULT = "H3 Ref2VA (reference to video)"  # what a new chat starts with
SYSTEM_FOLDER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "system_prompts")


OWN_MARK = "★ "  # your saved system prompts show with this mark, after the ready-made ones
OWN_NAME_MAX = 60


def own_system_folder():
    """Where your saved system prompts live: ComfyUI's user folder, so updating the node never touches them."""
    try:
        import folder_paths
        base = folder_paths.get_user_directory()
    except Exception:  # noqa: BLE001 - outside ComfyUI (tests)
        base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "user")
    return os.path.join(base, "director_chat", "system_prompts")


def own_name(name):
    """A safe file name for a saved system prompt ("" when nothing usable is left)."""
    name = str(name or "")
    if name.startswith(OWN_MARK):
        name = name[len(OWN_MARK):]
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", name)
    return " ".join(name.split()).strip(" .")[:OWN_NAME_MAX]


def _txt_names(folder):
    try:
        return sorted((os.path.splitext(n)[0] for n in os.listdir(folder) if n.lower().endswith(".txt")),
                      key=str.lower)
    except OSError:
        return []


def default_system_preset():
    return SYSTEM_DEFAULT if SYSTEM_DEFAULT in _txt_names(SYSTEM_FOLDER) else SYSTEM_USER


def list_system_presets():
    return ([SYSTEM_USER] + _txt_names(SYSTEM_FOLDER)
            + [OWN_MARK + n for n in _txt_names(own_system_folder())])


def load_system_preset(name):
    """The text of a ready-made or saved (★) system prompt, or None for "User" or a name that is not there."""
    name = str(name or "")
    if name.startswith(OWN_MARK):
        folder, name = own_system_folder(), own_name(name)
    else:
        folder, name = SYSTEM_FOLDER, os.path.basename(name)
    if not name or name == SYSTEM_USER:
        return None
    try:
        with open(os.path.join(folder, name + ".txt"), encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return None


def save_own_system(name, text):
    """Saves (or replaces) one of your system prompts; returns its name as the selector shows it."""
    clean = own_name(name)
    if not clean or clean == SYSTEM_USER:
        raise ValueError("give the system prompt a name")
    if not str(text or "").strip():
        raise ValueError("the system prompt is empty")
    folder = own_system_folder()
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, clean + ".txt"), "w", encoding="utf-8") as handle:
        handle.write(str(text).strip() + "\n")
    return OWN_MARK + clean


def delete_own_system(name):
    """Deletes one of your saved system prompts (ready-made ones cannot be deleted)."""
    if not str(name or "").startswith(OWN_MARK):
        raise ValueError("only your own (★) system prompts can be deleted")
    path = os.path.join(own_system_folder(), own_name(name) + ".txt")
    if os.path.isfile(path):
        os.remove(path)


def estimate_tokens(text):
    """About how many tokens a text costs (English with markup runs near 3.8 characters a token; ±10%)."""
    return int(round(len(str(text or "")) / 3.8))


CRAFT_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "director_craft.txt")


def load_craft():
    """Director's Craft: the directing manual added after the system prompt (director_craft.txt)."""
    try:
        with open(CRAFT_FILE, encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return ""


def craft_applies(preset):
    """The manual is for video: a ready-made image preset (H3 Image) leaves it out."""
    return not str(preset or "").lower().startswith("h3 image")


def resolve_system(preset, text, craft=False):
    """The system prompt in use: the chosen ready-made one, or the user's own text; with craft, Director's Craft
    follows it (video presets)."""
    loaded = load_system_preset(preset)
    system = loaded if loaded is not None else str(text or "")
    blocks = [system.rstrip()]
    if craft and craft_applies(preset):
        blocks.append(load_craft())
    return "\n\n".join(b for b in blocks if b).strip() if len(blocks) > 1 else system

def with_direction(system, direction):
    """The system prompt with the Direction Controls block after it (when connected)."""
    direction = str(direction or "").strip()
    return (str(system or "").rstrip() + "\n\n" + direction).strip() if direction else system


_JSON_RULE = ("\n\nCHAT FORMAT: this is a conversation. Return JSON {\"reply\": \"...\", \"prompts\": [...]}. "
              "\"reply\" is what you say to the user, in the user's language. \"prompts\" holds the finished video "
              "prompts you write in this turn, each one complete and ready to use on its own, written as your "
              "instructions above say; leave it empty when you are only talking. Never put a prompt inside "
              "\"reply\".")
_PLAIN_RULE = ("\n\nCHAT FORMAT: this is a conversation. Answer the user in the user's language. When you write a "
               "finished prompt, write it on its own between a line [PROMPT] and a line [/PROMPT], complete "
               "and ready to use on its own, written as your instructions above say. Write several blocks for "
               "several prompts. Never use the markers for anything else.")
_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["reply", "prompts"],
           "properties": {"reply": {"type": "string"}, "prompts": {"type": "array", "items": {"type": "string"}}}}
_BLOCK = re.compile(r"\[PROMPT(?:\s+clip\s*=\s*(\d+))?\]\s*(.*?)\s*(?:\[/PROMPT\]|$)", re.S | re.I)
_SCRIPT_BLOCK = re.compile(r"\[SCRIPT\]\s*(.*?)\s*(?:\[/SCRIPT\]|$)", re.S | re.I)
_BREAKDOWN_BLOCK = re.compile(r"\[BREAKDOWN\]\s*(.*?)\s*(?:\[/BREAKDOWN\]|$)", re.S | re.I)

# The full chat (Director Chat) also handles a script: prompts carry their clip number, and the LLM can write or
# change the script and its breakdown into clips.
_JSON_RULE_FULL = ("\n\nCHAT FORMAT: this is a conversation. Return JSON {\"reply\": \"...\", \"prompts\": [...], "
                   "\"prompt_clips\": [...], \"script\": null, \"breakdown\": null}. \"reply\" is what you say to the "
                   "user, in the user's language. \"prompts\" holds the finished prompts you write in this "
                   "turn, each one complete and ready to use on its own, written as your instructions above say; "
                   "leave it empty when you are only talking, and never put a prompt inside \"reply\". "
                   "\"prompt_clips\" gives, for each prompt in order, the number of the script clip it covers (0 when "
                   "it is not from the script). \"script\" stays null unless the user asks you to write, rewrite or "
                   "change the script: then it is the complete new script as plain text. \"breakdown\" stays null "
                   "unless you write or change the script or the user asks to split it into clips: then it is the "
                   "list of clips in order, one short line each saying what happens in that clip, starting with [CONTINUE] when "
                   "it carries on the clip before it without a cut or [NEW] when it is a new scene.")
_PLAIN_RULE_FULL = ("\n\nCHAT FORMAT: this is a conversation. Answer the user in the user's language. When you write "
                    "a finished prompt, write it on its own between a line [PROMPT clip=N] (N: the script clip "
                    "it covers, 0 when it is not from the script) and a line [/PROMPT], complete and ready to use on "
                    "its own, written as your instructions above say. Only when the user asks you to write, rewrite "
                    "or change the script, give the complete new script between [SCRIPT] and [/SCRIPT]. Only when "
                    "you write or change the script or the user asks to split it into clips, give the clips between "
                    "[BREAKDOWN] and [/BREAKDOWN], one numbered line per clip, starting with [CONTINUE] or [NEW]. Never use the markers for anything "
                    "else.")
_SCHEMA_FULL = {"type": "object", "additionalProperties": False,
                "required": ["reply", "prompts", "prompt_clips", "script", "breakdown"],
                "properties": {"reply": {"type": "string"}, "prompts": {"type": "array", "items": {"type": "string"}},
                               "prompt_clips": {"type": "array", "items": {"type": "integer"}},
                               "script": {"type": ["string", "null"]},
                               "breakdown": {"type": ["array", "null"], "items": {"type": "string"}}}}

# Auto mode: the chat reviews the newest clip and writes the next prompt itself, with a verdict and the scene mode
_SCHEMA_AUTO = {"type": "object", "additionalProperties": False,
                "required": _SCHEMA_FULL["required"] + ["verdict", "problem", "continue"],
                "properties": dict(_SCHEMA_FULL["properties"],
                                   verdict={"type": "string", "enum": ["ok", "error", "none"]},
                                   problem={"type": "string"}, **{"continue": {"type": "boolean"}})}
_JSON_RULE_AUTO = (" This turn also needs \"verdict\" (\"ok\", \"error\" or \"none\"), \"problem\" (one short "
                   "line, empty when there is none) and \"continue\" (true or false), as AUTO MODE says.")
_PLAIN_RULE_AUTO = (" This turn also needs, on their own lines: [VERDICT ok], [VERDICT error: what is wrong] or "
                    "[VERDICT none], and [CONTINUE yes] or [CONTINUE no], as AUTO MODE says.")
_VERDICT = re.compile(r"\[VERDICT\s+(ok|error|none)\s*:?\s*(.*?)\]", re.I)
_CONTINUE = re.compile(r"\[CONTINUE\s+(yes|no|true|false)\s*\]", re.I)
AUTO_RULE = ("\n\nAUTO MODE: the user left you making the story alone, one clip per turn, following the CLIP PLAN. "
             "Each turn: (1) REVIEW the clip just generated, when its frames are attached (they are in order; the "
             "last one is where it ended). Compare them with what that clip should show in the SCRIPT and CLIP PLAN "
             "and with the clips before it. verdict \"error\" only for a clear failure that ruins the clip: another "
             "person or face than before, a deformed face, body or hands, the planned action did not happen, frozen "
             "or broken video, place, outfit or light that breaks the continuity, text or a watermark. Small "
             "imperfections are \"ok\". \"none\" when there is nothing to review. problem: what is wrong, in one "
             "line. (2) Write exactly ONE prompt, with its clip number: after an error, the SAME clip again, fixing "
             "the problem (say more clearly what must happen and what must not); otherwise the clip the turn names "
             "as next; no prompt when it says every clip is done. continue: true when your prompt carries on the "
             "newest clip without a cut (same place and moment, the action goes on from its last frame), false for "
             "a new scene; when the CLIP PLAN marks the clip [CONTINUE] or [NEW], follow the mark unless the Clip Bin "
             "has nothing to continue. With continue true, start exactly at that last frame and write only what happens next. "
             "reply: one or two short sentences for the user, in the user's language: what you saw and what comes "
             "next.")
AUTO_RETRIES = 2  # failed attempts of one clip that are tried again; then the auto mode stops and waits for the user
REVIEW_FRACTIONS = tuple(n / 7 for n in range(7))  # 7 across the clip and the last frame: 8 to review a clip



AUTO_MAX = 20  # automatic clips one Send 🎞 can chain


REVIEW_RETRIES = 2  # Auto with Review: corrected takes of one clip before it stops


FRESH_START = (" This is a fresh start, not a continuation: whatever happened in earlier stories or clips of this chat (clothes changed or removed, wet or dirty skin, positions, place, props, time of day) does not carry over unless these words ask for it; keep only the characters and references the user still uses, as they are defined by their references.")


MODE_NOTES = {  # what the user asked for with the button they pressed (told with that message only)
    "chat": "CHAT: the user is talking the idea through. Answer in words (questions, the plan, opinions) and write no "
            "prompt, even when the idea already looks complete, unless this message clearly asks for the prompt now "
            "(\"do it\", \"give me the prompt\", \"hazlo\", \"dale\"): then write it in this turn. "
            "Never say a prompt is here when you wrote none.",
    "prompt": "PROMPT: write at least one finished prompt in this turn: a NEW scene, not a continuation of the last "
              "clip, unless the user's words say otherwise. Do not ask for permission or confirmation: write it."
              + FRESH_START,
    "continue": "CONTINUE: write at least one finished prompt in this turn for the next clip, continuing the last "
                "clip without a cut from its last frame (shown above), unless the user's words say otherwise. Do not "
                "ask for permission or confirmation: write it.",
}


# SimpleH3Chain's masked continuation (masked_av, transfer_av, composed_av; also its default when the workflow
# has no Context node): the clip's selected length is H3's raw length, and its first 39 frames repeat the end of
# the previous clip, fixed, then are cut away. Other context types add the overlap or start after a cut.
MASKED_CONTEXT_TYPES = ("masked_av", "transfer_av", "composed_av")
MASKED_CONTEXT_FRAMES = 39


def continue_overlap(graph):
    """Frames of the previous clip repeated at the head of a continued clip, read from the workflow (0: none)."""
    if not isinstance(graph, dict):
        return 0
    nodes = [n for n in graph.values() if isinstance(n, dict)]
    contexts = [n for n in nodes if n.get("class_type") == "SimpleH3ChainContext"]
    if contexts:
        kinds = {(n.get("inputs") or {}).get("context_type", "masked_av") for n in contexts}
        masked = any(not isinstance(k, str) or k in MASKED_CONTEXT_TYPES for k in kinds)
        return MASKED_CONTEXT_FRAMES if masked else 0
    simple = any(str(n.get("class_type", "")).startswith("SimpleH3") for n in nodes)
    return MASKED_CONTEXT_FRAMES if simple else 0


H3_MAX_FRAMES = 3592  # largest 17k+5 length H3's socket takes


def h3_frames(seconds):
    """The frames a clip of this length really has, the way SimpleH3Chain makes it: 24 fps, on the lengths that are
    both 17k+5 and on the audio grid (39, 90, 141, 192, 243...), nearest one, the longer on a tie."""
    wanted = max(5, int(math.ceil(float(seconds) * 24 - 1e-9)))
    return min(range(39, H3_MAX_FRAMES + 1, 51), key=lambda n: (abs(n - wanted), -n))


def overlap_note(seconds, overlap):
    """Continue: the first part of the clip is the end of the previous one; only the rest is new."""
    if not overlap or not seconds:
        return ""
    total = h3_frames(seconds)
    if total <= overlap:
        return ""
    head, whole, new = overlap / 24.0, total / 24.0, (total - overlap) / 24.0
    return (f"\n\nCONTINUATION TIMING: a clip that continues the previous one (Continue) is {whole:.2f} s long, but "
            f"its first {head:.1f} s are the last moment of the previous clip, repeated and fixed, and they are cut "
            "away afterwards. In such a prompt, open [Shot 1] on that "
            f"exact last state and motion, with no new action, no new line of dialogue and no cut before {head:.1f} s "
            "(a line already being spoken may finish). The new part, the only part the viewer sees, runs from "
            f"{head:.1f} s to the end: about {new:.1f} s. Plan the events, the dialogue and the length of the "
            f"description for those {new:.1f} s; timestamps still count from 0 over the whole {whole:.2f} s. A new "
            "scene (Use) is not cut: it uses its whole length.")


def opening_note(total, standalone=False):
    """Prompt with Auto: the first automatic turn opens the story with a new scene. standalone: a chat without the
    Clip Bin, which never sees the clips."""
    after = ("after each clip is made you will write the next one, carrying the story on (you will not see the "
             "clips)" if standalone else
             "after each clip you will see its frames and write the next one, continuing it without a cut")
    return (f"[AUTO 1/{total}: the user lets you tell this story alone in {total} clips, one per turn; {after}. Now write exactly "
            "ONE prompt: the FIRST clip, a new scene that opens the story the user asks for in THIS message (if "
            "earlier stories in this chat are different, they are finished)."
            + FRESH_START + plan_request(total) + " Write the FIRST clip now"
            + (" and closes it in this single clip." if total <= 1 else "; do not end the story yet.")
            + " reply: one short line for the user, in their language.]")


def plan_request(total):
    """Auto, first turn: split the idea over the clips before writing the first one."""
    if total <= 1:
        return ""
    return (f" FIRST split the whole idea into {total} parts, one per clip, with a clear progression (opening, "
            "build-up, peak, close); each part is what fits in ONE clip of the scene length you were given (about "
            "one main action every 2-3 seconds): do not crowd the first clip with what belongs to later ones. Put "
            f"that split at the end of your reply (your words to the user, never inside the prompt), one line per clip, exactly as 'Clip 1: <what happens>' ... "
            f"'Clip {total}: <what happens>', in the user's language. Then write the prompt for Clip 1 only.")


def parse_plan(text, total):
    """The per-clip split an Auto run's first reply ends with ('Clip N: ...' lines), as a list or None."""
    parts = {}
    for match in re.finditer(r"^\s*[-*•]?\s*\**\s*clip\s*(\d+)\s*\**\s*[:\-–—·.]\s*(.+?)\s*$", str(text or ""),
                             re.IGNORECASE | re.MULTILINE):
        number = int(match.group(1))
        if 1 <= number <= total and number not in parts:
            parts[number] = match.group(2).strip(" *_").strip()[:400]
    return [parts[n] for n in range(1, total + 1)] if len(parts) == total and total > 1 else None


_PLAN_LINE = re.compile(r"^\s*[-*•]?\s*\**\s*clip\s*\d+\s*\**\s*[:\-–—·.]\s*\S", re.I)


def plan_out_of_prompt(prompt):
    """An Auto plan the LLM left at the end of the prompt instead of the reply: (prompt without it, the plan lines).
    Only a closing block of two or more 'Clip N: ...' lines counts (a heading such as 'Plan:' just before goes too)."""
    lines = str(prompt or "").rstrip().split("\n")
    end = len(lines)
    while end and (_PLAN_LINE.match(lines[end - 1]) or not lines[end - 1].strip()):
        end -= 1
    plan = [line.strip() for line in lines[end:] if line.strip()]
    if len(plan) < 2:
        return prompt, []
    if end and re.fullmatch(r"[\s*#_]*(plan|split|clips?|reparto|divisi[oó]n)[\w\s]*:?[\s*_]*", lines[end - 1], re.I):
        end -= 1
    return "\n".join(lines[:end]).rstrip(), plan


def latest_plan(messages):
    """The split of the current Auto run: the newest one an assistant message holds."""
    for message in reversed(messages or []):
        if message.get("role") == "assistant" and isinstance(message.get("plan"), list):
            return message["plan"]
    return None


def plan_note(plan, clip, redo=None):
    """What the LLM planned for this clip (and for a redone one), so it neither forgets nor runs ahead."""
    if not plan or not (1 <= clip <= len(plan)):
        return ""
    lines = "; ".join(f"Clip {n}: {part}" + (" (done)" if n < clip else "")
                      for n, part in enumerate(plan, 1))
    text = (f" YOUR PLAN for this Auto run: {lines}. The next clip is Clip {clip}: write only its part "
            f"({plan[clip - 1]}), keep the later parts for their own clips. Adjust the plan only if what happened "
            "in the clips forces it.")
    if redo and 1 <= redo <= len(plan):
        text += f" A redo is the same part as before: Clip {redo} ({plan[redo - 1]})."
    return text


def chain_note(step, total, review=False, retry=0, fresh=False, opening=False, plan=None, standalone=False):
    """Auto: the hidden instructions of one automatic turn (step of total). fresh: the chain began with Prompt, so
    its first turn opens the story; opening: the clip being reviewed is that opening one. standalone: a chat
    without the Clip Bin (Director Chat (Simple)): it never sees the clips, it only carries the story on."""
    if fresh and step == 1:
        return opening_note(total, standalone)
    if standalone:
        last = step >= total
        return (f"[AUTO {step}/{total}: the user lets you tell the story alone, one clip per turn. The clip of your "
                "last prompt has been made; you cannot see it. Write exactly ONE prompt: the next clip of the story, "
                "its own shot that picks up right after your last prompt (same people, outfits and place unless the "
                "story moves on), written complete on its own, as your instructions say"
                + (". This is the last automatic clip: bring the story to a close." if last else
                   "; do not end the story yet.")
                + plan_note(plan, step)
                + " reply: one short line for the user, in their language: what comes next.]")
    if review:
        note = review_note(step, total, retry, opening)
        extra = plan_request(total) if step == 1 else plan_note(plan, step, redo=step - 1 if step > 1 else None)
        return note[:-1] + extra + "]" if extra and note.endswith("]") else note
    last = step >= total
    return (f"[AUTO {step}/{total}: the user lets you carry the story on alone, one clip per turn. The frames show "
            "where the newest clip ended. Write exactly ONE prompt: the next clip, continuing without a cut from its "
            "last frame (same people, outfits, place and light), moving the story toward what the user asked in this "
            "chat" + (". This is the last automatic clip: bring the story to a close." if last else
                      "; do not end the story yet.")
            + (plan_request(total) if step == 1 else plan_note(plan, step))
            + " If the frames show a clear failure (another face or person, a deformed body, broken video), say it "
            "in one short line. reply: one short line for the user, in their language: what you saw and what comes "
            "next.]")


def review_note(step, total, retry=0, opening=False):
    """Auto with Review: check the newest clip first, then go on, redo it or stop."""
    last = step >= total
    left = REVIEW_RETRIES - retry
    if step > total:  # the last clip is made: check it once more
        return ("[AUTO FINAL CHECK: the last automatic clip is done. The frames show it. Review it as before, only "
                "for clear failures (anatomy, the asked action not happening, identity or outfit changes, broken "
                "video). Start your reply with exactly one of:\n"
                "REVIEW: OK - <a few words>  (write no prompt: the auto mode ends)\n"
                + ("REVIEW: REDO - <what is wrong>  (write ONE corrected prompt, again a NEW scene that tells the "
                   "whole story; " if opening else
                   "REVIEW: REDO - <what is wrong>  (write ONE corrected prompt for this same last part, starting "
                   "where it started, closing the story; ")
                + (f"{left} corrected take(s) left)\n" if left > 0 else "none left: answer STOP instead)\n")
                + "REVIEW: STOP - <why it cannot be fixed>  (no prompt)\n"
                "Then one short line for the user in their language.]")
    return (f"[AUTO {step}/{total} WITH REVIEW: the user lets you carry the story on alone, one clip per turn, and "
            "trusts you to catch failed clips. The frames show the newest clip (moments in order, each "
            "its own picture, then its last frame); look at each one closely. FIRST review it, strictly but only for clear failures: anatomy (hands, fingers, faces, limbs, "
            "bodies melting, merging or missing), the action its prompt asked for not happening or a different "
            "one, a person's identity or outfit changing, someone appearing or vanishing, broken video (smears, "
            "frozen frames, glitches). Taste, small imperfections and things you cannot see in still frames are "
            "not failures. Start your reply with exactly one of:\n"
            "REVIEW: OK - <a few words>\n"
            "REVIEW: REDO - <what is wrong, precisely>\n"
            "REVIEW: STOP - <why it cannot be fixed>\n"
            "OK: write exactly ONE prompt, the next clip, continuing without a cut from its last frame (same people, "
            "outfits, place and light), moving the story toward what the user asked in the message that started this Auto run (▶ Auto 1/…)"
            + (". This is the last automatic clip: bring the story to a close." if last else
               "; do not end the story yet.")
            + ("\nREDO: this clip, the opening one, will be thrown away. Write exactly ONE corrected prompt for the "
               "opening, again a NEW scene (not a continuation), rewritten to avoid the failure:" if opening else
               "\nREDO: this clip will be thrown away. Write exactly ONE corrected prompt for the SAME part of the "
               "story, starting where it started (its first moment shows that point), rewritten to avoid the "
               "failure:")
            + " simpler or clearer action, fewer simultaneous movements, explicit hands and body positions, "
            "nothing that invites the error. "
            + (f"You have {left} corrected take(s) left for this clip; after that the auto mode stops."
               if left > 0 else "No corrected takes are left: if this clip failed, answer REVIEW: STOP.")
            + "\nSTOP: write no prompt; say in one short line what keeps failing, for the user.\n"
            "After the REVIEW line, one short line for the user in their language: what you saw and what comes next."
            "]")


def parse_review(text):
    """The verdict an auto review starts its reply with: (verdict, issue) or (None, '')."""
    match = re.search(r"REVIEW:\s*(OK|REDO|STOP)\b\s*[-–—:]?\s*([^\n]*)", str(text or ""), re.IGNORECASE)
    return (match.group(1).lower(), match.group(2).strip()) if match else (None, "")


SCRIPT_TAB = False  # the Script tab (script, ▶ Clip, auto mode) is switched off for now: the chat alone decides
SCRIPT_LIMIT = 40000  # characters
SCRIPT_CLIPS = 60


def clean_script(data):
    """The node's script: mode (paste / generate), its text, the brief for generating it, the clips and one undo."""
    data = data if isinstance(data, dict) else {}
    brief = data.get("brief") if isinstance(data.get("brief"), dict) else {}
    clips = []
    for item in data.get("clips") or []:
        if isinstance(item, dict) and str(item.get("summary") or "").strip():
            clips.append({"summary": re.sub(r"\s+", " ", str(item["summary"])).strip()[:300],
                          "done": bool(item.get("done")),
                          "link": item.get("link") if item.get("link") in ("continue", "new") else ""})
    try:
        seconds = max(0, min(3600, int(float(brief.get("seconds") or 0))))
    except (TypeError, ValueError):
        seconds = 0
    undo = data.get("undo")
    return {"mode": "generate" if data.get("mode") == "generate" else "paste",
            "text": str(data.get("text") or "")[:SCRIPT_LIMIT],
            "brief": {"idea": str(brief.get("idea") or "")[:2000], "seconds": seconds,
                      "tone": str(brief.get("tone") or "")[:300]},
            "clips": clips[:SCRIPT_CLIPS], "undo": None if undo is None else str(undo)[:SCRIPT_LIMIT],
            "based_on": str(data.get("based_on") or "")[:SCRIPT_LIMIT], "auto": clean_auto(data.get("auto")),
            "draft": bool(data.get("draft")), "request": clean_request(data.get("request")),
            "error": str(data.get("error") or "")[:500]}


def clean_request(data):
    """A script the Script tab asked for (Generate), not written yet."""
    if not isinstance(data, dict) or not str(data.get("idea") or "").strip():
        return None
    try:
        seconds = max(5, min(3600, int(float(data.get("seconds") or 60))))
        clip = max(1.0, min(60.0, float(data.get("clip_seconds") or 10)))
    except (TypeError, ValueError):
        return None
    return {"idea": str(data["idea"]).strip()[:2000], "seconds": seconds, "clip_seconds": clip,
            "tone": str(data.get("tone") or "").strip()[:300]}


def clean_auto(data):
    """Auto mode: on, the Clip Bin it reviews, failed attempts per clip, and the clip being generated
    (waiting: its number and the newest Clip Bin file before it, to see whether it arrived)."""
    data = data if isinstance(data, dict) else {}
    retries = {}
    for key, value in (data.get("retries") or {}).items() if isinstance(data.get("retries"), dict) else []:
        try:
            retries[str(int(key))] = max(0, min(99, int(value)))
        except (TypeError, ValueError):
            pass
    waiting = data.get("waiting") if isinstance(data.get("waiting"), dict) else None
    try:
        waiting = {"clip": max(1, int(waiting["clip"])), "after": os.path.basename(str(waiting.get("after") or ""))}
    except (TypeError, ValueError, KeyError):
        waiting = None
    return {"on": bool(data.get("on")), "bin": str(data.get("bin") or "")[:300], "retries": retries,
            "waiting": waiting}


def script_from(text):
    try:
        return clean_script(json.loads(text) if str(text or "").strip() else {})
    except (TypeError, ValueError):
        return clean_script({})


_LINK = re.compile(r"^\s*(?:\d+[.)]\s*)?\[(CONTINUE|CONTIN[UÚ]A|NEW(?: SCENE)?|ESCENA NUEVA|NUEVA)\]\s*", re.I)


def clip_line(line):
    """A breakdown line: "[CONTINUE] what happens" carries on the clip before it without a cut, "[NEW] ..." is a
    new scene; without a mark the chat decides."""
    found = _LINK.match(str(line))
    link = "" if not found else ("new" if found.group(1).upper().startswith(("NEW", "ESCENA", "NUEVA")) else "continue")
    return {"summary": _LINK.sub("", str(line)).strip(), "link": link}


def apply_script_change(script, text=None, breakdown=None):
    """A new script and/or breakdown from the LLM; the old text is kept for one undo, done clips stay done."""
    script = clean_script(script)
    if text and text.strip() and text.strip() != script["text"].strip():
        script["undo"] = script["text"]
        script["text"] = text.strip()[:SCRIPT_LIMIT]
    if breakdown:
        old = script["clips"] if script["based_on"] == script["text"] else []  # another script: nothing is done
        script["clips"] = [dict(clip_line(line), done=index < len(old) and old[index]["done"])
                           for index, line in enumerate(breakdown[:SCRIPT_CLIPS])]
        script["based_on"] = script["text"]
    return clean_script(script)


def mark_clip_done(script, clip):
    script = clean_script(script)
    try:
        index = int(clip) - 1
    except (TypeError, ValueError):
        return script
    if 0 <= index < len(script["clips"]):
        script["clips"][index]["done"] = True
    return script


SCRIPT_WRITER = (
    "You are a screenwriter and director. Write the script of a short video from the user's idea, to be shot clip "
    "by clip by a video model that sees each clip's prompt on its own.\n\n"
    "STORY SHEET first, under that title, short:\n"
    "- Look: rendering style (one for the whole video), palette, light, texture.\n"
    "- Places: each one in a line (what it looks like, time of day, light sources).\n"
    "- Characters: for each one, the visual lock (face, hair, body, skin, marks), the signature outfit, and one "
    "line each for voice (register, pace, texture) and movement (gesture, carriage). With reference pictures, "
    "describe the people and places as they are in them and name the picture.\n"
    "- Rules: what never changes (identity, outfit unless the story changes it on screen, the look).\n\n"
    "Then the SCRIPT, one block per clip, starting with a line \"CLIP N - CONTINUE\" (it carries on the clip "
    "before it without a cut: same place, moment and state, starting where it ended) or \"CLIP N - NEW SCENE\" "
    "(another place or time, or a deliberate cut). Each clip:\n"
    "- Heading: INT./EXT. PLACE - TIME.\n"
    "- Shots: at most 2 shots up to 6 seconds, 3 up to 10, about one cut every 3-4 seconds beyond. One continuous "
    "shot when nothing new needs showing. Every cut has a reason (reveal, reaction, emphasis) and a size (wide, "
    "medium, close-up, insert).\n"
    "- Camera: one move per shot with its purpose (slow push-in for tension, static for calm, handheld for "
    "urgency, tracking to follow, orbit to reveal). Keep the 180-degree line and screen direction.\n"
    "- Blocking: where each character is, where they move and look; the state they end the clip in (pose, "
    "position, outfit, props), because the next clip starts from it.\n"
    "- Action: short present-tense lines of what can be seen and heard, about one main action every 2-3 seconds.\n"
    "- Dialogue: CHARACTER in capitals, the line, delivery in brackets. One speaker at a time, about 2.5 words a "
    "second with pauses; short lines with subtext rather than explanations.\n"
    "- Sound: ambience and the key sounds; music only if it matters.\n\n"
    "Story: a beginning, a development and an ending; every clip has a purpose (setup, escalation, turn, payoff). "
    "Follow the idea and the tone; add only what the story needs. Dialogue in the language the user asks for, or "
    "the idea's language; the rest of the script in that same language. Direction, not prompts: say what is seen "
    "and how it is filmed, plainly; the prompts are written later.\n"
    "\"breakdown\": one short line per clip, in order, starting with [CONTINUE] or [NEW] as the clip's heading "
    "says, then what happens in it.")
_SCRIPT_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["script", "breakdown"],
                  "properties": {"script": {"type": "string"},
                                 "breakdown": {"type": "array", "items": {"type": "string"}}}}


def write_script(llm, request, pictures_content, max_tokens=4000, reasoning=False):
    """Script tab, Generate: the script and its clips, written apart from the chat (nothing goes into it)."""
    plain = _plain_mode(llm)
    count = max(1, round(request["seconds"] / request["clip_seconds"]))
    system = (SCRIPT_WRITER
              + ("\n\nAnswer with the script between a line [SCRIPT] and a line [/SCRIPT], then the clips, one per "
                 "line, between [BREAKDOWN] and [/BREAKDOWN]. Nothing else." if plain else
                 "\n\nReturn JSON {\"script\": \"...\", \"breakdown\": [...]}."))
    ask = (f"Idea: {request['idea']}\nTotal length: {request['seconds']} seconds, in clips of "
           f"{request['clip_seconds']:g} seconds ({count} clips)."
           + (f"\nTone, ending and other wishes: {request['tone']}" if request["tone"] else ""))
    content = list(pictures_content or []) + [{"type": "text", "text": ask}] if pictures_content else ask
    payload = {"messages": [{"role": "system", "content": system}, {"role": "user", "content": content}],
               "max_tokens": int(max_tokens), "temperature": 0.8, "reasoning": {"enabled": bool(reasoning)}}
    if not plain:
        payload["response_format"] = {"type": "json_schema", "json_schema": {
            "name": "h3_script", "strict": True, "schema": _SCRIPT_SCHEMA}}
    response = llm.h3_chat_completion(payload)
    content = (((response or {}).get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    out = parse_full(content if isinstance(content, str) else str(content))
    if not out["script"]:
        raise ValueError("the LLM did not return a script")
    return out["script"], out["breakdown"] or []


def script_block(script, seconds):
    """The script and its clip plan, as the LLM reads them."""
    if script and script.get("draft"):
        return ("\n\nSCRIPT: the user is preparing a script in the Script tab; it is not in use yet. Do not write "
                "prompts from it until the user starts it.")
    if not script or (not script["text"].strip() and not script["clips"]):
        return ("\n\nSCRIPT: there is no script yet. If the user asks you to write one, write it so each part fits "
                f"one {float(seconds):g}-second clip, and give its breakdown into clips.")
    block = ""
    if script["text"].strip():
        block += ("\n\nSCRIPT (the story the user wants turned into clips. Follow it: what happens and in what order. "
                  "Spoken lines are used word for word, in their language. You decide only how it is filmed: "
                  "camera, rhythm, light, sound):\n<<<SCRIPT\n" + script["text"].strip() + "\nSCRIPT>>>")
    if script["clips"]:
        nxt = next((n for n, c in enumerate(script["clips"], 1) if not c["done"]), None)
        marks = {"continue": "[CONTINUE] ", "new": "[NEW] "}
        lines = [f"{'done ' if c['done'] else ('NEXT ' if n == nxt else '     ')}Clip {n}: "
                 f"{marks.get(c.get('link'), '')}{c['summary']}" for n, c in enumerate(script["clips"], 1)]
        block += (f"\n\nCLIP PLAN ({float(seconds):g}-second clips):\n" + "\n".join(lines)
                  + "\nWrite one clip per prompt and give its number in the clip field. When the user says next, "
                  "write the prompt for the NEXT clip. [CONTINUE] clips carry on the clip before them without a cut: "
                  "start where it ended and do not re-establish the scene. [NEW] clips are a new scene."
                  + ("" if nxt else " Every clip is done."))
    else:
        block += ("\n\nCLIP PLAN: not split yet. If the user asks for prompts from the script, first give the "
                  f"breakdown into {float(seconds):g}-second clips.")
    return block


_SECTION_FIX = re.compile(r"^[ \t#>*_-]*(subject[ _]definitions|summary|retention[ _]analysis|detailed[ _]description|"
                          r"overall[ _]soundscape|non[ _-]?diegetic[ _]music|integrated[ _]multimodal[ _]description)"
                          r"[ \t*_]*:", re.I | re.M)


def clean_prompt_list(prompts):
    """Section names written loosely (" detailed_description:", "Detailed description:") get their exact form, and
    scraps a model leaves beside a real prompt ("reply_debug_placeholder") are dropped."""
    fixed = [_SECTION_FIX.sub(lambda m: re.sub(r"[ -]+", "_", m.group(1).lower()).replace("nondiegetic", "non_diegetic")
                              + ":", p) for p in prompts]
    # a model sometimes splits one prompt into list entries at its sections: an entry that starts with a later
    # section (overall_soundscape:, summary:...) belongs to the prompt before it
    joined = []
    for prompt in fixed:
        first = _SECTION_FIX.match(prompt.lstrip())
        if joined and first and first.group(1).lower() not in _FIRST_SECTIONS:
            joined[-1] = joined[-1].rstrip() + "\n\n" + prompt.strip()
        else:
            joined.append(prompt)
    fixed = joined
    if any(len(p) >= 200 for p in fixed):
        fixed = [p for p in fixed if len(p.strip()) >= 40]
    # a model sometimes puts its reply ("reply: ...", "Listo...") in the prompt list too: once one entry is a real
    # H3 prompt (it has section names), entries without any are chat text, not prompts
    if any(_SECTION_FIX.search(p) for p in fixed):
        fixed = [p for p in fixed if _SECTION_FIX.search(p)]
    return fixed


_FIRST_SECTIONS = ("integrated_multimodal_description", "subject_definitions")


_SCHEMA_KEYS = {"reply", "prompts", "prompt_clips", "script", "breakdown", "verdict", "problem", "continue"}


def parse_full(content):
    """Everything the LLM wrote: reply, prompts, their clip numbers, and a new script or breakdown when given."""
    if isinstance(content, list):
        content = "".join(str(p.get("text", "")) if isinstance(p, dict) else str(p) for p in content)
    text = str(content or "").strip()
    if "</think>" in text:
        text = text.rsplit("</think>", 1)[1].strip()
    out = {"reply": "", "prompts": [], "clips": [], "script": None, "breakdown": None, "verdict": None,
           "problem": "", "continue": None}
    bare = re.sub(r"^```[\w-]*\s*\n?|\n?\s*```$", "", text).strip()
    if bare[:1] == "{":
        try:
            data = json.loads(bare[:bare.rfind("}") + 1])
            if isinstance(data, dict) and any(k in data for k in ("reply", "prompts", "script", "breakdown")):
                prompts = data.get("prompts") or []
                if isinstance(prompts, dict):  # some models nest the object: keep its texts
                    prompts = [v for v in prompts.values() if isinstance(v, str)]
                prompts = [prompts] if isinstance(prompts, str) else prompts
                # stray field names or scraps some models leave in the list ("reply", "prompts") are not prompts
                prompts = [p for p in prompts if isinstance(p, str) and p.strip().lower() not in _SCHEMA_KEYS]
                prompts = clean_prompt_list(prompts)
                numbers = data.get("prompt_clips") if isinstance(data.get("prompt_clips"), list) else []
                for index, prompt in enumerate(prompts):
                    if str(prompt).strip():
                        out["prompts"].append(str(prompt).strip())
                        try:
                            out["clips"].append(max(0, int(numbers[index])))
                        except (IndexError, TypeError, ValueError):
                            out["clips"].append(0)
                out["reply"] = str(data.get("reply") or "").strip()
                if isinstance(data.get("script"), str) and data["script"].strip():
                    out["script"] = data["script"].strip()
                if isinstance(data.get("breakdown"), list):
                    out["breakdown"] = [str(b).strip() for b in data["breakdown"] if str(b).strip()] or None
                if str(data.get("verdict") or "").lower() in ("ok", "error", "none"):
                    out["verdict"] = str(data["verdict"]).lower()
                out["problem"] = str(data.get("problem") or "").strip()[:500]
                if isinstance(data.get("continue"), bool):
                    out["continue"] = data["continue"]
                return out
        except ValueError:
            pass
    script = _SCRIPT_BLOCK.search(text)
    if script and script.group(1).strip():
        out["script"] = script.group(1).strip()
    breakdown = _BREAKDOWN_BLOCK.search(text)
    if breakdown:
        lines = [re.sub(r"^\s*(?:clip\s*)?\d+\s*[.):-]\s*", "", line, flags=re.I).strip()
                 for line in breakdown.group(1).splitlines()]
        out["breakdown"] = [line for line in lines if line] or None
    for number, block in _BLOCK.findall(text):
        if block.strip():
            out["prompts"].append(block.strip())
            out["clips"].append(int(number) if number else 0)
    verdict = _VERDICT.search(text)
    if verdict:
        out["verdict"], out["problem"] = verdict.group(1).lower(), verdict.group(2).strip()[:500]
    carry = _CONTINUE.search(text)
    if carry:
        out["continue"] = carry.group(1).lower() in ("yes", "true")
    text = _CONTINUE.sub("", _VERDICT.sub("", text)).strip()
    rest = _BREAKDOWN_BLOCK.sub("", _SCRIPT_BLOCK.sub("", text))
    out["reply"] = _BLOCK.sub("", rest).strip() if (out["prompts"] or rest != text) else text
    return out

_sessions = {}
_lock = threading.Lock()

SKILL_NONE = "none"  # the old skill menu: kept so saved workflows load; skills are no longer used


def _state(text):
    """The chat saved in the node: messages, the chosen prompt and the one-shot 'go' flag."""
    try:
        data = json.loads(text) if str(text or "").strip() else {}
    except (TypeError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    messages = []
    for item in data.get("messages") or []:
        if isinstance(item, dict) and item.get("role") in ("user", "assistant"):
            message = {"role": item["role"], "text": str(item.get("text") or "")}
            if item["role"] == "assistant":
                prompts = [str(p) for p in item.get("prompts") or []]
                numbers = item.get("clips") if isinstance(item.get("clips"), list) else []
                message["prompts"], clips = [], []
                for index, prompt in enumerate(prompts):
                    if prompt.strip():
                        message["prompts"].append(prompt)
                        try:
                            clips.append(max(0, int(numbers[index])))
                        except (IndexError, TypeError, ValueError):
                            clips.append(0)
                if any(clips):
                    message["clips"] = clips
                if item.get("script_changed"):
                    message["script_changed"] = True
                if item.get("continuous"):
                    message["continuous"] = True
                if isinstance(item.get("auto"), dict):
                    message["auto"] = {"verdict": str(item["auto"].get("verdict") or "")[:10],
                                       "continue": bool(item["auto"].get("continue"))}
                if item.get("error"):
                    message["error"] = True
                if isinstance(item.get("plan"), list) and 1 < len(item["plan"]) <= 60:
                    message["plan"] = [str(part)[:400] for part in item["plan"]]  # an Auto run's split per clip
                if clean_usage(item.get("usage")):
                    message["usage"] = clean_usage(item["usage"])
                if item.get("closed"):
                    message["closed"] = True  # its prompts belong to a closed stage (🧹)
            else:
                if item.get("note"):
                    message["note"] = str(item["note"])  # told to the LLM, not shown in the chat
                if item.get("mode") in MODE_NOTES:
                    message["mode"] = item["mode"]  # the button it was sent with: Chat, Prompt, Continue
                images = clean_attachments(item.get("images"))
                if images:
                    message["images"] = images
                    frames = clean_frames(item.get("frames"), len(images))
                    if frames:
                        message["frames"] = frames
                if item.get("auto"):
                    message["auto"] = True
            if item.get("stage_end"):
                message["stage_end"] = True  # 🧹: a stage of the chat closes after this message
            messages.append(message)
    seen = [str(h) for h in data.get("seen") or [] if isinstance(h, str)]
    used = data.get("used") if isinstance(data.get("used"), dict) else None
    return {"messages": messages, "chosen": str(data.get("chosen") or ""), "go": bool(data.get("go")), "seen": seen,
            "cont": bool(data.get("cont")), "used": used}


ATTACHMENT_RULE = ("\n\nATTACHMENTS: images labelled <Attachment N> (pictures the user attached, frames of a "
                   "generated clip) are for your eyes only: the video model never receives them. Never write "
                   "<Attachment N> in a prompt, nor define, cite or preserve one. The video model receives only the "
                   "reference pictures (<Picture N>) and, with Continue, the previous clip itself. To use what an "
                   "attachment shows, describe it in words (e.g. \"starting from the previous clip's last moment, "
                   "where ...\").")
_ATTACHMENT_LABEL = re.compile(r"<\s*Attachment\s*\d+\s*>", re.I)


def strip_attachments(prompt):
    """Last guard: a prompt never reaches the video model with an <Attachment N> label it cannot resolve."""
    if not _ATTACHMENT_LABEL.search(prompt):
        return prompt
    kept = [line for line in prompt.split("\n")
            if not re.match(r"\s*<\s*Attachment\s*\d+\s*>\s*(?:\(|:|is\b)", line, re.I)]  # its own lines go
    return _ATTACHMENT_LABEL.sub("the previous clip", "\n".join(kept))


CONTINUE_RULE = ("\n\nCONTINUATION: each prompt the user picks is sent either as a new scene (Use) or as a "
                 "continuation (Continue). With Continue, the new clip starts exactly where the previous clip ended: "
                 "the video model sees its last moments (people, place, light, motion and sound) and carries them "
                 "on. When the user wants to continue, write the next moment: begin where the previous clip ended, "
                 "do not re-establish or re-introduce what is already on screen, and keep identities, outfits, place "
                 "and light unless the user asks for a change. A new scene is written as usual.")


def used_note(used):
    """Tells the LLM what the user did with the prompt they picked, once, on their next message."""
    if not isinstance(used, dict):
        return ""
    how = "as a continuation of the previous clip" if used.get("continue") else "as a new scene"
    return f"Note from the node: since your last answer the user generated a clip from the prompt they picked, {how}."


def picture_hashes(pictures):
    """A short fingerprint per picture, to notice which ones are new since the chat last ran."""
    import hashlib
    hashes = []
    for image in pictures or []:
        try:
            sample = image[0, ::8, ::8, :].mul(255).round().to("cpu").numpy().astype("uint8")
            hashes.append(hashlib.sha1(str(tuple(image.shape)).encode() + sample.tobytes()).hexdigest()[:16])
        except Exception:  # noqa: BLE001
            hashes.append("")
    return hashes


def picture_note(seen, current):
    """What changed in the pictures since the chat last ran, for the LLM; '' when nothing did."""
    if not seen or seen == current:
        return ""
    added = [n for n, h in enumerate(current, 1) if h and h not in seen]
    gone = sum(1 for h in seen if h and h not in current)
    parts = []
    if added:
        names = ", ".join(f"<Picture {n}>" for n in added)
        parts.append(f"{names} {'was' if len(added) == 1 else 'were'} just added by the user: look at "
                     f"{'it' if len(added) == 1 else 'them'} now. When the user speaks of a new picture, this is it")
    if gone:
        parts.append(f"{gone} picture(s) from earlier in the chat are no longer among the reference pictures")
    kept = [h for h in current if h and h in seen]
    if (added or gone) and kept != [h for h in seen if h in kept]:
        parts.append("the other pictures changed place: use the numbers as they are now")
    if not added and not gone:
        parts.append("the pictures were reordered: use the numbers as they are now")
    return "Note from the node: " + "; ".join(parts) + "."


ATTACH_FOLDER = "director_chat"
ATTACH_MAX = 16  # images in one message: your attachments plus up to 9 frames of a clip
ATTACH_RECENT = 3  # the LLM sees the images of the last 3 messages that have any; older ones are only mentioned
_attach_cache = {}


KEPT_FOLDER = "director_chat_kept"  # images of chats with "Keep this chat's images" on: never cleared at startup
KEPT_SIDE = 1024  # kept images are stored as JPEG, longest side 1024 (what the LLM gets anyway)
_CHAT_ID = re.compile(r"^[A-Za-z0-9_-]{1,40}$")


def safe_chat_id(value):
    """A chat id usable as a folder name, or None."""
    value = str(value or "").strip()
    return value if _CHAT_ID.match(value) else None


def attachment_subfolder(subfolder):
    """director_chat, or director_chat_kept/<chat id>; anything else falls back to director_chat."""
    subfolder = str(subfolder or "").replace("\\", "/").strip("/")
    if subfolder.startswith(KEPT_FOLDER + "/") and safe_chat_id(subfolder[len(KEPT_FOLDER) + 1:]):
        return subfolder
    return ATTACH_FOLDER


def attachment_path(name, subfolder=ATTACH_FOLDER):
    """Where an attached image lives (it may be gone), or None outside ComfyUI."""
    try:
        import folder_paths
        root = folder_paths.get_input_directory()
    except Exception:  # noqa: BLE001 - outside ComfyUI
        return None
    return os.path.join(root, *attachment_subfolder(subfolder).split("/"), os.path.basename(str(name or "")))


def clean_attachments(items):
    """Images the user attached in the chat: files in ComfyUI/input/director_chat (or director_chat_kept/<chat id>
    for a chat that keeps its images), by name only."""
    out = []
    for item in items or []:
        if isinstance(item, dict):
            name = os.path.basename(str(item.get("name") or ""))
            if name and not name.startswith(".") and os.path.splitext(name)[1].lower() in (
                    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"):
                out.append({"name": name, "subfolder": attachment_subfolder(item.get("subfolder"))})
    return out[-ATTACH_MAX:]  # the frames come last: they are kept


def keep_images(chat_id, names, root):
    """Copies a chat's images out of input/director_chat (cleared at every start) into
    input/director_chat_kept/<chat id>, as JPEG with the longest side KEPT_SIDE. Returns {old name: new item};
    a file that is already gone is left out."""
    chat_id = safe_chat_id(chat_id)
    if not chat_id:
        raise ValueError("bad chat id")
    from PIL import Image
    target = os.path.join(root, KEPT_FOLDER, chat_id)
    os.makedirs(target, exist_ok=True)
    kept = {}
    for name in dict.fromkeys(os.path.basename(str(n or "")) for n in names or []):
        source = os.path.join(root, ATTACH_FOLDER, name)
        if not name or name.startswith(".") or not os.path.isfile(source):
            continue
        new = os.path.splitext(name)[0] + ".jpg"
        path = os.path.join(target, new)
        if not os.path.isfile(path):
            try:
                with Image.open(source) as picture:
                    picture = picture.convert("RGB")
                    picture.thumbnail((KEPT_SIDE, KEPT_SIDE))
                    picture.save(path, format="JPEG", quality=90)
            except Exception:  # noqa: BLE001 - not a readable image
                continue
        kept[name] = {"name": new, "subfolder": f"{KEPT_FOLDER}/{chat_id}"}
    return kept


def drop_kept(chat_ids, root):
    """Deletes the kept images of chats that were deleted. Returns how many folders went."""
    import shutil
    removed = 0
    for chat_id in chat_ids or []:
        chat_id = safe_chat_id(chat_id)
        folder = os.path.join(root, KEPT_FOLDER, chat_id) if chat_id else None
        if folder and os.path.isdir(folder):
            shutil.rmtree(folder, ignore_errors=True)
            removed += 1
    return removed


def kept_data(items, root):
    """The kept images of a chat as {"<subfolder>/<name>": data URL}, for an export that carries them."""
    import base64
    out = {}
    for item in items or []:
        if not isinstance(item, dict):
            continue
        subfolder = attachment_subfolder(item.get("subfolder"))
        name = os.path.basename(str(item.get("name") or ""))
        if subfolder == ATTACH_FOLDER or not name:
            continue
        try:
            with open(os.path.join(root, *subfolder.split("/"), name), "rb") as handle:
                out[f"{subfolder}/{name}"] = "data:image/jpeg;base64," + base64.b64encode(handle.read()).decode("ascii")
        except OSError:
            pass
    return out


def restore_kept(chat_id, images, root):
    """Writes the images of an imported chat into input/director_chat_kept/<chat id>. Returns {key: new item}."""
    import base64
    chat_id = safe_chat_id(chat_id)
    if not chat_id:
        raise ValueError("bad chat id")
    target = os.path.join(root, KEPT_FOLDER, chat_id)
    os.makedirs(target, exist_ok=True)
    out = {}
    for key, url in (images or {}).items():
        name = os.path.basename(str(key or ""))
        text = str(url or "")
        if not name or name.startswith(".") or not text.startswith("data:image/") or "," not in text:
            continue
        if os.path.splitext(name)[1].lower() not in (".jpg", ".jpeg", ".png", ".webp"):
            continue
        try:
            data = base64.b64decode(text.split(",", 1)[1], validate=True)
        except (ValueError, TypeError):
            continue
        with open(os.path.join(target, name), "wb") as handle:
            handle.write(data)
        out[key] = {"name": name, "subfolder": f"{KEPT_FOLDER}/{chat_id}"}
    return out


def clear_attachments(folder=None):
    """Each ComfyUI session starts clean: the images attached in the chat and the clip frames it read (all in
    input/h3_chat) are deleted when ComfyUI starts. Old chats keep their text; their images are gone."""
    if folder is None:
        try:
            import folder_paths
            folder = os.path.join(folder_paths.get_input_directory(), ATTACH_FOLDER)
        except Exception:  # noqa: BLE001 - outside ComfyUI
            return 0
    removed = 0
    try:
        names = os.listdir(folder)
    except OSError:
        return 0
    for name in names:
        path = os.path.join(folder, name)
        if os.path.isfile(path):
            try:
                os.unlink(path)
                removed += 1
            except OSError:
                pass
    return removed


def attachment_url(name, subfolder=ATTACH_FOLDER):
    """The attached image as a data URL (longest side 1024), or None when the file is gone."""
    path = attachment_path(name, subfolder)
    if path is None:
        return None
    try:
        stamp = os.path.getmtime(path)
    except OSError:
        return None
    cached = _attach_cache.get(path)
    if cached and cached[0] == stamp:
        return cached[1]
    import base64
    import io as bytes_io
    from PIL import Image
    try:
        with Image.open(path) as picture:
            picture = picture.convert("RGB")
            picture.thumbnail((1024, 1024))
            buffer = bytes_io.BytesIO()
            picture.save(buffer, format="JPEG", quality=90)
    except Exception:  # noqa: BLE001 - not a readable image: treated as gone
        return None
    url = "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")
    _attach_cache[path] = (stamp, url)
    return url


# Send ⤳: frames of the newest Clip Bin clip (SimpleH3Chain), so the LLM sees how the last clip ended
FRAME_FRACTIONS = (0.0, 0.25, 0.5, 0.75)  # spread over the clip, small; then the last frame, large
FRAME_SMALL = 768  # each frame its own image, big enough to see hands and faces
FRAME_LAST = 1024
BIN_FILE = "bin.json"  # SimpleH3Chain's Clip Bin: <output>/<bin name>/bin.json and clips/


def clean_frames(data, image_count):
    """The marker of a message with frames of a clip (Send 🎞): its last len(times) images are the frames, the
    clip's last frame last."""
    if not isinstance(data, dict) or not isinstance(data.get("times"), list):
        return None
    times = []
    for value in data["times"][:max(len(REVIEW_FRACTIONS), len(REVIEW_CLIP_FRACTIONS)) + 1]:
        try:
            times.append(round(max(0.0, float(value)), 2))
        except (TypeError, ValueError):
            return None
    if not times or len(times) > image_count:
        return None
    out = {"clip": os.path.basename(str(data.get("clip") or ""))[:120], "times": times}
    video = os.path.basename(str(data.get("video") or ""))
    if video.lower().endswith(".mp4"):
        out["video"] = video  # the clip itself, small, for LLMs that take video (Settings: send video)
    return out


def frame_images(frames):
    """How many of a message's images (the last ones) are frames of a clip."""
    return len(frames["times"]) if frames else 0


def _safe_bin_name(value):
    """As SimpleH3Chain's clip_bin.safe_bin_name, so both find the same folder."""
    text = str(value or "").replace("\\", "/").strip().strip("/")
    parts = [re.sub(r"[^A-Za-z0-9 ._-]+", "_", part).strip(" ._-") for part in text.split("/")]
    parts = [part[:96] for part in parts if part]
    return "/".join(parts[:6]) or "Clip_Bin"


def _clip_bin_module():
    """SimpleH3Chain's clip_bin module when it is loaded: reading the bin through it also starts each ComfyUI
    session with an empty bin, as the Clip Bin does."""
    for name, module in list(sys.modules.items()):
        if name.endswith(".clip_bin") and all(hasattr(module, a) for a in ("listing", "bin_dir", "SESSION_START")):
            return module
    return None


def newest_bin_clip(bin_name, root=None):
    """Path of the newest clip in the Clip Bin (the one Simple H3 Previous Clip continues), or None."""
    module = _clip_bin_module() if root is None else None
    if module is not None:
        clips = module.listing(bin_name)["clips"]
        return os.path.join(module.bin_dir(bin_name), "clips", clips[-1]["file"]) if clips else None
    if root is None:
        import folder_paths
        root = folder_paths.get_output_directory()
    root = os.path.abspath(root)
    directory = os.path.abspath(os.path.join(root, _safe_bin_name(bin_name)))
    if os.path.commonpath([root, directory]) != root or directory == root:
        raise ValueError("the Clip Bin must be a folder inside ComfyUI's output folder")
    try:
        with open(os.path.join(directory, BIN_FILE), encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    clips = data.get("clips") if isinstance(data, dict) else None
    for clip in reversed(clips if isinstance(clips, list) else []):
        if isinstance(clip, dict) and isinstance(clip.get("file"), str):
            path = os.path.join(directory, "clips", os.path.basename(clip["file"]))
            if os.path.isfile(path):
                return path
    return None


VIDEO_SHORT_SIDE = 480  # the clip sent as video: small, with its sound


def _ffmpeg():
    module = _clip_bin_module()
    if module is not None and hasattr(module, "find_ffmpeg"):
        found = module.find_ffmpeg()
        if found:
            return found
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # noqa: BLE001
        return None


def clip_video(path, folder):
    """A small copy of the clip (480p, H.264 + AAC) for LLMs that watch video. Returns its file name."""
    import subprocess
    ffmpeg = _ffmpeg()
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found")
    name = f"clip_{int(time.time() * 1000)}.mp4"
    target = os.path.join(folder, name)
    short = VIDEO_SHORT_SIDE
    scale = f"scale='if(gt(iw,ih),-2,{short})':'if(gt(iw,ih),{short},-2)'"
    result = subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-i", path, "-vf", scale, "-c:v", "libx264",
                             "-preset", "veryfast", "-crf", "30", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "64k",
                             "-movflags", "+faststart", target], capture_output=True, text=True)
    if result.returncode or not os.path.isfile(target):
        raise RuntimeError((result.stderr or "ffmpeg failed").strip()[-300:])
    return name


def video_url(name):
    """The clip copy as a data URL, or None when the file is gone."""
    try:
        import folder_paths
        path = os.path.join(folder_paths.get_input_directory(), ATTACH_FOLDER, os.path.basename(name))
        with open(path, "rb") as handle:
            data = handle.read()
    except Exception:  # noqa: BLE001
        return None
    import base64
    return "data:video/mp4;base64," + base64.b64encode(data).decode("ascii")


def takes_video(llm):
    """Providers that can pass a video on (OpenRouter, an OpenAI-compatible API); the model itself must take it."""
    return type(llm).__name__ in ("OpenRouterConnection", "H3LLMModelAPIConnection")


VIDEO_RULE = ("[The last clip is also attached as a VIDEO with its sound (after the frames' place): watch it. "
              "It shows what still frames cannot: motion, timing, whether the asked action happens, lip-sync, who "
              "is speaking and whether the voice matches the mouth.]")


def clip_frames(path, folder, fractions=FRAME_FRACTIONS):
    """Save frames spread over the video (small) and its last frame (large) in folder.
    Returns ([file names], [times in seconds])."""
    import av
    with av.open(path) as container:
        total = sum(1 for packet in container.demux(container.streams.video[0]) if packet.size)
    if total < 1:
        raise ValueError("the clip has no video frames")
    wanted = {min(total - 1, int(round(fraction * (total - 1)))): n for n, fraction in enumerate(fractions)}
    picked, last = {}, None
    with av.open(path) as container:
        for index, frame in enumerate(container.decode(video=0)):
            if index in wanted and wanted[index] not in picked:
                picked[wanted[index]] = (frame.to_image(), float(frame.time or 0.0))
            last = (frame, float(frame.time or 0.0))
    if last is None:
        raise ValueError("the clip could not be read")
    os.makedirs(folder, exist_ok=True)
    stem = f"frame_{int(time.time() * 1000)}"
    names, times = [], []
    shots = [picked[n] + (FRAME_SMALL,) for n in sorted(picked)] + [(last[0].to_image(), last[1], FRAME_LAST)]
    for number, (picture, at, size) in enumerate(shots):
        picture = picture.convert("RGB")
        picture.thumbnail((size, size))
        name = f"{stem}_{number}.jpg"
        picture.save(os.path.join(folder, name), format="JPEG", quality=92)
        names.append(name)
        times.append(round(at, 2))
    return names, times


def reject_bin_clip(bin_name, file, problem, root=None):
    """Auto mode: move a failed clip out of the Clip Bin into its rejected folder, with a note of what was wrong."""
    module = _clip_bin_module()
    if module is not None and hasattr(module, "reject_clip"):  # SimpleH3Chain's own, under its lock
        return module.reject_clip(bin_name, file, problem, root=root)
    if root is None:
        import folder_paths
        root = folder_paths.get_output_directory()
    directory = os.path.join(os.path.abspath(root), _safe_bin_name(bin_name))
    file = os.path.basename(str(file or ""))
    path = os.path.join(directory, "clips", file)
    rejected = os.path.join(directory, "rejected")
    os.makedirs(rejected, exist_ok=True)
    target = os.path.join(rejected, file)
    if os.path.exists(target):
        stem, ext = os.path.splitext(file)
        target = os.path.join(rejected, f"{stem}_{int(time.time())}{ext}")
    shutil.move(path, target)  # an OSError (Windows still playing it) stops the auto mode
    try:
        os.unlink(path + ".h3ctx.safetensors")  # its saved latent (Save Scene & Final): never continued now
    except OSError:
        pass
    with open(os.path.splitext(target)[0] + ".txt", "w", encoding="utf-8") as handle:
        handle.write(str(problem or "rejected by the auto mode") + "\n")
    index = os.path.join(directory, BIN_FILE)
    try:
        with open(index, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        data = {}
    if isinstance(data, dict) and isinstance(data.get("clips"), list):
        data["clips"] = [c for c in data["clips"] if not (isinstance(c, dict) and c.get("file") == file)]
        temporary = index + ".tmp"
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=1)
        os.replace(temporary, index)
    return target


REVIEW_CLIP_FRACTIONS = (0.0, 0.14, 0.28, 0.42, 0.56, 0.7, 0.82, 0.92)  # Auto with Review: 8 moments to check


FRAMES_RULE = ("[The user pressed Send 🎞: the frames above are from the last clip generated ({clip}): "
               "moments across it in order, each its own picture, then its LAST FRAME. They are visual context for you "
               "only, so the next prompt keeps what the clip established: the people's identity, their outfits and "
               "the state they are in now (changed, wet, torn, removed...), the place, the light and the look. "
               "Whether the next clip carries on this one without a cut or is a new shot or scene is decided by "
               "the user's message: if they want the action to go on, start exactly from the last frame and write "
               "only what happens next; if they ask for another shot or scene, write that, keeping these details. "
               "Describe what you see in words; never cite the frames in a prompt.]")


REF_SIZE = 1024  # as the workflow's Optional Reference Resize: 1024x1024 total pixels, lanczos, divisible by 32
REF_EXT = (".png", ".jpg", ".jpeg", ".webp", ".bmp")
_ref_cache = {}


def _input_root():
    import folder_paths
    return os.path.abspath(folder_paths.get_input_directory())


def clean_references(items, limit=MAX_PICTURES):
    """The node's reference pictures: files in ComfyUI/input (any sub-folder), in order, with an optional label."""
    out = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        name = os.path.basename(str(item.get("name") or ""))
        sub = str(item.get("subfolder") or "").replace("\\", "/").strip("/")
        if not name or os.path.splitext(name)[1].lower() not in REF_EXT or ".." in sub.split("/"):
            continue
        label = re.sub(r"\s+", " ", str(item.get("label") or "")).strip()[:60]
        out.append({"name": name, "subfolder": sub, "label": label})
    return out[:limit]


def references_from(text):
    try:
        return clean_references(json.loads(text) if str(text or "").strip() else [])
    except (TypeError, ValueError):
        return []


def reference_path(ref, root=None):
    root = os.path.abspath(root or _input_root())
    path = os.path.abspath(os.path.join(root, ref.get("subfolder") or "", ref["name"]))
    return path if os.path.commonpath([root, path]) == root else ""


def reference_key(ref, root=None):
    """Identifies a reference and its version: a new file, or the same file changed, gets a new key."""
    path = reference_path(ref, root)
    try:
        return f"{ref.get('subfolder') or ''}/{ref['name']}:{int(os.path.getmtime(path))}"
    except (OSError, TypeError):
        return ""


def _image_url(path):
    """A picture file as a JPEG data URL (longest side 1024), cached by file version; None when unreadable."""
    try:
        stamp = os.path.getmtime(path)
    except OSError:
        return None
    cached = _ref_cache.get(path)
    if cached and cached[0] == stamp:
        return cached[1]
    import base64
    import io as bytes_io
    from PIL import Image, ImageOps
    try:
        with Image.open(path) as picture:
            picture = ImageOps.exif_transpose(picture).convert("RGB")
            picture.thumbnail((1024, 1024))
            buffer = bytes_io.BytesIO()
            picture.save(buffer, format="JPEG", quality=90)
    except Exception:  # noqa: BLE001
        return None
    url = "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")
    _ref_cache[path] = (stamp, url)
    return url


def reference_content(refs, root=None):
    """The reference pictures as the LLM sees them: <Picture N> (label), in the node's order."""
    content = []
    for number, ref in enumerate(refs, 1):
        url = _image_url(reference_path(ref, root))
        label = f"<Picture {number}>" + (f" ({ref['label']})" if ref.get("label") else "")
        if url:
            content += [{"type": "text", "text": label + ":"}, {"type": "image_url", "image_url": {"url": url}}]
        else:
            content.append({"type": "text", "text": f"[{label}: the file {ref['name']} cannot be read]"})
    return content


def load_reference(ref, root=None):
    """The reference as an IMAGE, resized exactly like the workflow's Optional Reference Resize."""
    import numpy as np
    import torch
    from PIL import Image, ImageOps
    from .optional_reference_resize import OptionalReferenceResize
    path = reference_path(ref, root)
    if not path or not os.path.isfile(path):
        return None
    with Image.open(path) as picture:
        picture = ImageOps.exif_transpose(picture).convert("RGB")
        array = np.asarray(picture, dtype=np.float32) / 255.0
    image = torch.from_numpy(array)[None, ...]
    return OptionalReferenceResize.execute(image=image, width=REF_SIZE, height=REF_SIZE, upscale_method="lanczos",
                                           keep_proportion="total_pixels", divisible_by=32).result[0]


MAX_AUDIOS = 3  # MiniMax H3 Reference to Video takes up to 3 standalone audios (ref_audio_1..3): <Audio 1..3>
AUDIO_EXT = (".wav", ".mp3", ".flac", ".ogg", ".m4a", ".opus", ".aac")
_audio_seconds_cache = {}


def _seconds(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return round(max(0.0, min(number, 36000.0)), 2) if number == number else 0.0


def clean_audios(items, limit=MAX_AUDIOS):
    """The node's audio samples: files in ComfyUI/input, in order, each with a label and the part to use
    (start and length in seconds; length 0 = to the end)."""
    out = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        name = os.path.basename(str(item.get("name") or ""))
        sub = str(item.get("subfolder") or "").replace("\\", "/").strip("/")
        if not name or os.path.splitext(name)[1].lower() not in AUDIO_EXT or ".." in sub.split("/"):
            continue
        label = re.sub(r"\s+", " ", str(item.get("label") or "")).strip()[:60]
        out.append({"name": name, "subfolder": sub, "label": label,
                    "start": _seconds(item.get("start")), "length": _seconds(item.get("length"))})
    return out[:limit]


def audios_from(text):
    try:
        return clean_audios(json.loads(text) if str(text or "").strip() else [])
    except (TypeError, ValueError):
        return []


def audio_seconds(path):
    """How long an audio file is, in seconds (None when it cannot be read). Cached by file version."""
    try:
        stamp = os.path.getmtime(path)
    except OSError:
        return None
    cached = _audio_seconds_cache.get(path)
    if cached and cached[0] == stamp:
        return cached[1]
    seconds = None
    try:
        import av
        with av.open(path) as container:
            stream = next((s for s in container.streams if s.type == "audio"), None)
            if stream is not None and stream.duration and stream.time_base:
                seconds = float(stream.duration * stream.time_base)
            elif container.duration:
                seconds = container.duration / 1_000_000
    except Exception:  # noqa: BLE001
        seconds = None
    seconds = round(seconds, 2) if seconds else None
    _audio_seconds_cache[path] = (stamp, seconds)
    return seconds


def audio_span(ref, total=None):
    """The (start, end) seconds of the sample that is used."""
    start = ref.get("start") or 0.0
    end = start + ref["length"] if ref.get("length") else total
    if total is not None:
        start = min(start, total)
        end = min(end if end is not None else total, total)
    return start, end


def audio_note(audios, root=None, first=1):
    """What the LLM is told about the audio samples: it cannot hear them, so their label, length and file. first:
    the number of the first sample (after the sounds of the reference videos)."""
    if not audios:
        return ""
    lines = []
    for number, ref in enumerate(audios, first):
        total = audio_seconds(reference_path(ref, root))
        start, end = audio_span(ref, total)
        length = f"{end - start:.1f} s" if end is not None else "length unknown"
        part = f" (seconds {start:g}-{end:g} of the file)" if (ref.get("start") or ref.get("length")) and end else ""
        what = f" — {ref['label']}" if ref.get("label") else " — no label: ask the user what it is before using it"
        lines.append(f"<Audio {number}>{what}: {length}{part}, file {ref['name']}")
    return ("\n\nAUDIO REFERENCES: the video model also gets these audio samples, in this order, as "
            + ", ".join(f"<Audio {n}>" for n in range(first, first + len(audios)))
            + ". You cannot hear them: what each one is comes from the user's label.\n" + "\n".join(lines)
            + "\nUse a tag only where that sound belongs: a voice sample is the timbre of a speaker (\"<Audio 1> is "
              "the voice-timbre reference for <Subject 1> (S1)\") and that speaker's lines are spoken with it; a "
              "sound or music sample is cited where it is heard. Never use an <Audio N> that is not listed here.")


def load_audio_ref(ref, root=None):
    """The sample as an AUDIO ({waveform [1, C, L], sample_rate}), cut to its start and length."""
    import torch
    path = reference_path(ref, root)
    if not path or not os.path.isfile(path):
        return None
    try:
        from comfy_extras.nodes_audio import load as load_audio_file
    except ImportError:  # outside ComfyUI (tests)
        import av
        import numpy as np

        def load_audio_file(file):
            with av.open(file) as container:
                stream = container.streams.audio[0]
                rate = stream.codec_context.sample_rate
                parts = []
                for frame in container.decode(stream):
                    data = frame.to_ndarray()
                    if data.shape[0] != stream.channels:
                        data = data.reshape(-1, stream.channels).T
                    parts.append(torch.from_numpy(np.ascontiguousarray(data)))
            wav = torch.cat(parts, dim=1)
            if not wav.dtype.is_floating_point:
                wav = wav.float() / (2 ** 15 if wav.dtype == torch.int16 else 2 ** 31)
            return wav, rate
    waveform, rate = load_audio_file(path)
    total = waveform.shape[-1] / rate
    start, end = audio_span(ref, total)
    first, last = int(round(start * rate)), int(round((end if end is not None else total) * rate))
    if last - first < 1:
        first, last = 0, waveform.shape[-1]
    return {"waveform": waveform[..., first:last].float().unsqueeze(0).contiguous(), "sample_rate": rate}


MAX_VIDEOS = 2  # reference videos of the chat (MiniMax H3 Reference to Video takes 3; each one is heavy)
VIDEO_EXT = (".mp4", ".webm", ".mov", ".mkv", ".avi", ".m4v")
VIDEO_MAX_SECONDS = 15.0  # the model's reference videos: 2-15 s
VIDEO_FPS = 24
VIDEO_SHORT_EDGE = 768  # as MiniMax H3 sizes reference videos: 768 short edge, 768x1344 area at most, /32, never up
VIDEO_MAX_AREA = 768 * 1344
VIDEO_LLM_FRAMES = 6  # frames of each reference video the LLM sees
_video_info_cache = {}
_video_frames_cache = {}


def clean_videos(items, limit=MAX_VIDEOS):
    """The node's reference videos: files in ComfyUI/input, in order, each with a label, the part to use (start
    and length in seconds; length 0 = to the end) and whether its sound goes with it."""
    out = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        name = os.path.basename(str(item.get("name") or ""))
        sub = str(item.get("subfolder") or "").replace("\\", "/").strip("/")
        if not name or os.path.splitext(name)[1].lower() not in VIDEO_EXT or ".." in sub.split("/"):
            continue
        label = re.sub(r"\s+", " ", str(item.get("label") or "")).strip()[:60]
        out.append({"name": name, "subfolder": sub, "label": label, "start": _seconds(item.get("start")),
                    "length": _seconds(item.get("length")), "sound": item.get("sound") is not False})
    return out[:limit]


def videos_from(text):
    try:
        return clean_videos(json.loads(text) if str(text or "").strip() else [])
    except (TypeError, ValueError):
        return []


def video_info(path):
    """{"seconds", "width", "height", "audio"} of a video file (None when it cannot be read). Cached by version."""
    try:
        stamp = os.path.getmtime(path)
    except OSError:
        return None
    cached = _video_info_cache.get(path)
    if cached and cached[0] == stamp:
        return cached[1]
    info = None
    try:
        import av
        with av.open(path) as container:
            stream = container.streams.video[0]
            seconds = None
            if stream.duration and stream.time_base:
                seconds = float(stream.duration * stream.time_base)
            elif container.duration:
                seconds = container.duration / 1_000_000
            info = {"seconds": round(seconds, 2) if seconds else None, "width": stream.codec_context.width,
                    "height": stream.codec_context.height, "audio": bool(container.streams.audio)}
    except Exception:  # noqa: BLE001
        info = None
    _video_info_cache[path] = (stamp, info)
    return info


def video_span(ref, total=None):
    """The (start, end) seconds of the part used: at most VIDEO_MAX_SECONDS."""
    start = ref.get("start") or 0.0
    if total is not None:
        start = min(start, max(0.0, total - 0.2))
    end = start + ref["length"] if ref.get("length") else (total if total is not None else start + VIDEO_MAX_SECONDS)
    if total is not None:
        end = min(end, total)
    return start, min(end, start + VIDEO_MAX_SECONDS)


def video_canvas(width, height):
    """The size MiniMax H3 gives a reference video (768 short edge, area cap, /32), never larger than the file."""
    ratio = width / height
    w, h = (VIDEO_SHORT_EDGE * ratio, VIDEO_SHORT_EDGE) if ratio >= 1 else (VIDEO_SHORT_EDGE, VIDEO_SHORT_EDGE / ratio)
    if w * h > VIDEO_MAX_AREA:
        scale = (VIDEO_MAX_AREA / (w * h)) ** 0.5
        w, h = w * scale, h * scale
    if width * height < w * h:
        w, h = width, height
    return max(32, int(round(w / 32)) * 32), max(32, int(round(h / 32)) * 32)


def video_sound_tags(videos, root=None):
    """For each video, the <Audio N> number its sound gets (None without sound): MiniMax H3 numbers the videos'
    soundtracks first, in order, then the standalone audio samples."""
    tags, number = [], 0
    for ref in videos or []:
        info = video_info(reference_path(ref, root)) or {}
        if ref.get("sound", True) and info.get("audio"):
            number += 1
            tags.append(number)
        else:
            tags.append(None)
    return tags


def _run_ffmpeg(args, binary=False):
    import subprocess
    ffmpeg = _ffmpeg()
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found")
    result = subprocess.run([ffmpeg, "-y", "-loglevel", "error"] + args, capture_output=True, text=not binary)
    if result.returncode:
        error = result.stderr.decode("utf-8", "replace") if binary else result.stderr
        raise RuntimeError((error or "ffmpeg failed").strip()[-300:])
    return result.stdout


def video_frame_urls(ref, root=None, count=VIDEO_LLM_FRAMES):
    """count frames spread over the part used, as (seconds into the part, JPEG data URL). Cached."""
    import base64
    path = reference_path(ref, root)
    info = video_info(path)
    if not info:
        return []
    start, end = video_span(ref, info["seconds"])
    key = (path, os.path.getmtime(path), start, end, count)
    if key in _video_frames_cache:
        return _video_frames_cache[key]
    span = max(0.0, end - start)
    times = [span * n / max(1, count - 1) for n in range(count)] if span > 0.3 else [0.0]
    times[-1] = max(0.0, times[-1] - 0.05)
    frames = []
    for at in times:
        data = _run_ffmpeg(["-ss", f"{start + at:.3f}", "-i", path, "-frames:v", "1",
                            "-vf", "scale='if(gt(iw,ih),-2,640)':'if(gt(iw,ih),640,-2)'", "-q:v", "4",
                            "-f", "image2pipe", "-vcodec", "mjpeg", "-"], binary=True)
        if data:
            frames.append((round(at, 1), "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii")))
    _video_frames_cache[key] = frames
    return frames


def video_content(videos, root=None, count=None):
    """The reference videos as the LLM sees them: frames of each <Video N>, with their time (count: fewer frames,
    for the saver mode)."""
    content = []
    tags = video_sound_tags(videos, root)
    for number, ref in enumerate(videos or [], 1):
        info = video_info(reference_path(ref, root)) or {}
        start, end = video_span(ref, info.get("seconds"))
        label = f"<Video {number}>" + (f" ({ref['label']})" if ref.get("label") else "")
        try:
            frames = video_frame_urls(ref, root, count) if count else video_frame_urls(ref, root)
        except Exception:  # noqa: BLE001
            frames = []
        if not frames:
            content.append({"type": "text", "text": f"[{label}: the file {ref['name']} cannot be read]"})
            continue
        sound = f", its sound is <Audio {tags[number - 1]}>" if tags[number - 1] else ", no sound"
        content.append({"type": "text", "text": f"{label}: {len(frames)} frames of its {end - start:.1f} s{sound}:"})
        for at, url in frames:
            content += [{"type": "text", "text": f"{label} at {at:g} s:"}, {"type": "image_url", "image_url": {"url": url}}]
    return content


def video_note(videos, root=None):
    if not videos:
        return ""
    tags = video_sound_tags(videos, root)
    lines = []
    for number, ref in enumerate(videos, 1):
        info = video_info(reference_path(ref, root)) or {}
        start, end = video_span(ref, info.get("seconds"))
        what = f" — {ref['label']}" if ref.get("label") else ""
        sound = f"; its sound goes with it as <Audio {tags[number - 1]}>" if tags[number - 1] else "; no sound"
        lines.append(f"<Video {number}>{what}: {end - start:.1f} s{sound}")
    return ("\n\nREFERENCE VIDEOS: the video model also gets these videos, in this order, as "
            + ", ".join(f"<Video {n}>" for n in range(1, len(videos) + 1))
            + ". You see some frames of each, with their time, to get an idea of them (motion happens between "
              "them).\n" + "\n".join(lines)
            + "\nUse <Video N> for what is copied or referenced from that video (motion, choreography, camera move, "
              "setting, style). A video's sound is its own <Audio N>, numbered before the audio samples.")


def load_video_ref(ref, root=None):
    """The part used as (IMAGE frames at 24 fps, sized like MiniMax H3 does; AUDIO of the same part or None)."""
    import numpy as np
    import torch
    path = reference_path(ref, root)
    info = video_info(path) if path and os.path.isfile(path) else None
    if not info:
        return None, None
    start, end = video_span(ref, info["seconds"])
    width, height = video_canvas(info["width"], info["height"])
    span = ["-ss", f"{start:.3f}", "-t", f"{max(0.2, end - start):.3f}", "-i", path]
    raw = _run_ffmpeg(span + ["-an", "-vf", f"fps={VIDEO_FPS},scale={width}:{height}:flags=lanczos",
                              "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], binary=True)
    frames = np.frombuffer(raw, dtype=np.uint8)
    count = frames.size // (width * height * 3)
    if count < 1:
        return None, None
    images = torch.from_numpy(frames[:count * width * height * 3].reshape(count, height, width, 3).copy()).float() / 255.0
    sound = None
    if ref.get("sound", True) and info.get("audio"):
        rate = 48000
        pcm = _run_ffmpeg(span + ["-vn", "-ac", "2", "-ar", str(rate), "-f", "f32le", "-"], binary=True)
        samples = np.frombuffer(pcm, dtype=np.float32)
        if samples.size >= 2:
            wave = torch.from_numpy(samples[: samples.size // 2 * 2].reshape(-1, 2).T.copy())
            sound = {"waveform": wave.unsqueeze(0), "sample_rate": rate}
    return images, sound


def video_to_sample(ref, root=None):
    """Save the sound of the part used as a WAV next to the video. Returns the audio item for a sample slot."""
    root = os.path.abspath(root or _input_root())
    path = reference_path(ref, root)
    info = video_info(path) if path and os.path.isfile(path) else None
    if not info or not info.get("audio"):
        raise ValueError("this video has no sound")
    start, end = video_span(ref, info["seconds"])
    stem = os.path.splitext(ref["name"])[0]
    name = f"{stem}_audio_{start:g}-{end:g}s.wav".replace(":", "")
    target = os.path.join(os.path.dirname(path), name)
    _run_ffmpeg(["-ss", f"{start:.3f}", "-t", f"{max(0.2, end - start):.3f}", "-i", path, "-vn", "-ac", "2",
                 "-ar", "48000", "-c:a", "pcm_s16le", target])
    return {"name": name, "subfolder": ref.get("subfolder") or "", "label": ref.get("label") or "",
            "start": 0, "length": 0, "seconds": audio_seconds(target)}


TRASH_FOLDER = "_papelera"  # pictures and folders deleted from the chat's browser; emptied when ComfyUI starts
_HIDDEN_INPUT = {ATTACH_FOLDER, KEPT_FOLDER, TRASH_FOLDER}


def _hidden_dir(rel, name):
    return name.startswith(".") or (not rel and name in _HIDDEN_INPUT)


def input_path(rel, root=None):
    """An absolute path inside ComfyUI/input for a relative one ("chars/ana/front.png"), or ValueError when it
    would leave input or reach the chat's own folders."""
    root = os.path.abspath(root or _input_root())
    rel = str(rel or "").replace("\\", "/").strip("/")
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts) or (parts and parts[0] in _HIDDEN_INPUT) or any(":" in p for p in parts):
        raise ValueError("outside ComfyUI/input")
    path = os.path.abspath(os.path.join(root, *parts)) if parts else root
    if os.path.commonpath([root, path]) != root:
        raise ValueError("outside ComfyUI/input")
    return path


def browse_input(folder="", query="", root=None, limit=300, kind="picture"):
    """The chat's browser: the sub-folders and pictures (or with kind "audio", audio files with their length) of one
    folder of ComfyUI/input, or with a query, the files whose path matches it in that folder and below. Newest
    first."""
    root = os.path.abspath(root or _input_root())
    audio = kind == "audio"
    video = kind == "video"
    exts = AUDIO_EXT if audio else VIDEO_EXT if video else REF_EXT
    base = input_path(folder, root)
    if not os.path.isdir(base):
        raise FileNotFoundError("that folder is not there")
    rel_base = os.path.relpath(base, root).replace("\\", "/")
    rel_base = "" if rel_base == "." else rel_base
    query = str(query or "").strip().lower()
    folders, images = [], []

    def picture(full, rel):
        try:
            return {"name": os.path.basename(full), "subfolder": rel, "mtime": int(os.path.getmtime(full))}
        except OSError:
            return None

    if query:
        for current, dirs, files in os.walk(base):
            rel = os.path.relpath(current, root).replace("\\", "/")
            rel = "" if rel == "." else rel
            dirs[:] = [d for d in dirs if not _hidden_dir(rel, d)]
            for name in files:
                if os.path.splitext(name)[1].lower() in exts and query in f"{rel}/{name}".lower():
                    item = picture(os.path.join(current, name), rel)
                    if item:
                        images.append(item)
    else:
        for entry in os.scandir(base):
            if entry.is_dir() and not _hidden_dir(rel_base, entry.name):
                count = 0
                for _current, dirs, files in os.walk(entry.path):
                    dirs[:] = [d for d in dirs if not d.startswith(".")]
                    count += sum(1 for f in files if os.path.splitext(f)[1].lower() in exts)
                folders.append({"name": entry.name, "pictures": count})
            elif entry.is_file() and os.path.splitext(entry.name)[1].lower() in exts:
                item = picture(entry.path, rel_base)
                if item:
                    images.append(item)
    folders.sort(key=lambda f: f["name"].lower())
    images.sort(key=lambda item: -item["mtime"])
    if audio:
        for item in images[:limit]:
            item["seconds"] = audio_seconds(os.path.join(root, item["subfolder"], item["name"]))
    if video:
        for item in images[:limit]:
            info = video_info(os.path.join(root, item["subfolder"], item["name"])) or {}
            item["seconds"], item["audio"] = info.get("seconds"), info.get("audio")
    return {"folder": rel_base, "folders": folders, "images": images[:limit], "more": len(images) > limit}


def make_input_folder(folder, name, root=None):
    """A new sub-folder of ComfyUI/input (in `folder`). Returns its relative path."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", str(name or "")).strip().rstrip(".")
    if not name or name.startswith("."):
        raise ValueError("write a folder name")
    root = os.path.abspath(root or _input_root())
    rel = "/".join(p for p in (str(folder or "").strip("/"), name) if p)
    path = input_path(rel, root)
    os.makedirs(path, exist_ok=True)
    return os.path.relpath(path, root).replace("\\", "/")


def trash_input(rel, root=None):
    """Move a picture or a whole folder of ComfyUI/input to input/_papelera (recoverable until ComfyUI restarts).
    Returns {"path", "pictures"}: how many pictures went with it."""
    root = os.path.abspath(root or _input_root())
    path = input_path(rel, root)
    if path == root:
        raise ValueError("the input folder itself cannot be deleted")
    if not os.path.exists(path):
        raise FileNotFoundError("it is not there any more")
    if os.path.isdir(path):
        pictures = sum(sum(1 for f in files if os.path.splitext(f)[1].lower() in REF_EXT)
                       for _c, _d, files in os.walk(path))
    elif os.path.splitext(path)[1].lower() in REF_EXT:
        pictures = 1
    else:
        raise ValueError("only pictures and folders can be deleted here")
    trash = os.path.join(root, TRASH_FOLDER)
    os.makedirs(trash, exist_ok=True)
    stamp = time.strftime("%H%M%S")
    target = os.path.join(trash, f"{stamp}_" + os.path.relpath(path, root).replace("\\", "/").replace("/", "__"))
    n = 1
    while os.path.exists(target):
        target = os.path.join(trash, f"{stamp}_{n}_" + os.path.basename(path))
        n += 1
    shutil.move(path, target)
    return {"path": os.path.relpath(path, root).replace("\\", "/"), "pictures": pictures}


def empty_trash(root=None):
    """Each ComfyUI session empties input/_papelera."""
    try:
        trash = os.path.join(os.path.abspath(root or _input_root()), TRASH_FOLDER)
    except Exception:  # noqa: BLE001 - outside ComfyUI
        return
    if os.path.isdir(trash):
        shutil.rmtree(trash, ignore_errors=True)


def list_inputs(root=None, limit=600):
    """Pictures in ComfyUI/input for the node's picker, newest first (chat attachments left out)."""
    root = os.path.abspath(root or _input_root())
    found = []
    for folder, dirs, files in os.walk(root):
        rel = os.path.relpath(folder, root).replace("\\", "/")
        rel = "" if rel == "." else rel
        dirs[:] = [d for d in dirs if not _hidden_dir(rel, d) and rel.count("/") < 2]
        for name in files:
            if os.path.splitext(name)[1].lower() in REF_EXT:
                try:
                    found.append({"name": name, "subfolder": rel,
                                  "mtime": int(os.path.getmtime(os.path.join(folder, name)))})
                except OSError:
                    pass
    found.sort(key=lambda item: -item["mtime"])
    return found[:limit]


def parse_reply(content):
    """(reply, prompts) from what the LLM wrote: the chat JSON, or plain text with [PROMPT] blocks."""
    out = parse_full(content)
    return out["reply"], out["prompts"]


def transcript(messages):
    lines = []
    for message in messages:
        who = "User" if message["role"] == "user" else "Assistant"
        lines.append(f"{who}: {message['text']}".rstrip())
        for image in message.get("images") or []:
            lines.append(f"[image: {image['name']}]")
        for number, prompt in enumerate(message.get("prompts") or [], 1):
            lines.append(f"[Prompt {number}]\n{prompt}")
    return "\n\n".join(lines)


def _send(node, status, session, note=""):
    holder = session.get("script_settings")
    session["script"] = holder.get("script") if isinstance(holder, dict) else None
    try:
        from server import PromptServer
        PromptServer.instance.send_sync(EVENT, {"node": str(node), "status": status, "note": note,
                                                "messages": session["messages"], "chosen": session["chosen"],
                                                "pictures": session.get("pictures", 0),
                                                "seen": session.get("seen", []), "fresh": session.get("fresh", []),
                                                "used": session.get("used"), "script": session.get("script")})
    except Exception:  # noqa: BLE001 - no server (tests) or no browser: the chat still works
        pass


_CHOSEN = {}  # ComfyUI prompt id -> {"prompt", "continue"}: what the chat chose in that run (the last few runs)


def _current_prompt_id():
    try:
        from server import PromptServer
        return getattr(PromptServer.instance, "last_prompt_id", None)
    except Exception:  # noqa: BLE001 - outside ComfyUI
        return None


def _remember_choice(prompt, continued, prompt_id=None):
    prompt_id = _current_prompt_id() if prompt_id is None else prompt_id
    if prompt_id is None or not str(prompt or "").strip():
        return
    with _lock:
        _CHOSEN[str(prompt_id)] = {"prompt": str(prompt).strip(), "continue": bool(continued)}
        while len(_CHOSEN) > 20:
            _CHOSEN.pop(next(iter(_CHOSEN)))


def h3chat_chosen(prompt_id):
    """The prompt the chat chose in the run `prompt_id`, or None. SimpleH3Chain's Clip Bin keeps it with the clip
    that run makes, so a final knows the prompt of each of its clips."""
    with _lock:
        found = _CHOSEN.get(str(prompt_id))
    return dict(found) if found else None


def _frames(value):
    try:
        return int(value.shape[0]) if value is not None and len(value.shape) >= 4 else 0
    except Exception:  # noqa: BLE001
        return 0


def _connected_pictures(grown, legacy=None):
    """The connected reference pictures in slot order (reference_image_0, _1, ...), empty slots skipped, so the
    N-th connected picture is <Picture N> exactly as in MiniMax H3 Reference to Video."""
    slots = dict(grown or {})
    for name, value in (legacy or {}).items():
        if re.fullmatch(r"reference_image_\d+", name) and name not in slots:
            slots[name] = value

    def order(name):
        match = re.search(r"(\d+)$", name)
        return int(match.group(1)) if match else 0
    return [slots[name] for name in sorted(slots, key=order) if _frames(slots[name])][:MAX_PICTURES]


_NOT_VIDEO = re.compile(r"time ?out|timed out|credit|balance|quota|payment|insufficient|rate.?limit|\b429\b|"
                        r"\b5\d\d\b|overload|connect|unavailable|unauthori[sz]ed|\b40[13]\b", re.I)
_VIDEO_WORDS = re.compile(r"video|modalit|content.?type|media|unsupported|not support|invalid|input|bad request|"
                          r"\b4(00|15|22)\b", re.I)  # with a video attached, a bare 400 is most likely about it


def video_refused(error):
    """An error that says the model does not take video (and not a timeout, balance, limit or server error)."""
    text = f"{type(error).__name__}: {error}"
    return not _NOT_VIDEO.search(text) and bool(_VIDEO_WORDS.search(text))


LOCAL_LLMS = ("H3OllamaModelConnection", "ClipLLMConnection", "QwenLocalConnection")
# Chat with a small local model: the full format rules make it write a prompt even to "hello", so a Chat turn gets
# a short director brief instead; the full rules come with Prompt and Continue.
LITE_CHAT = ("You are a film director talking with the user about a short video they want to make with the MiniMax "
             "H3 video model. Talk with them in their language, briefly and naturally: react to their idea, ask "
             "what is missing and suggest concrete choices for the story, characters, place, light, shots, "
             "movement and dialogue. Use the reference pictures, voices and videos you are told about. Do not write "
             "a video prompt in this turn and do not use prompt sections or headings: the user presses the Prompt "
             "button when they want it.")
PROMPT_SECTIONS = ("subject_definitions", "summary", "retention_analysis", "detailed_description",
                   "overall_soundscape", "non_diegetic_music", "integrated_multimodal_description")
_SECTION_LINE = re.compile(r"^[ \t#>*_-]*(" + "|".join(PROMPT_SECTIONS) + r")[ \t*_]*:[ \t*_]*:?", re.I | re.M)


def prompt_in_reply(reply):
    """A model that wrote its prompt inside the reply (small local ones do): (reply before it, the prompt), or
    (reply, '') when there is none. It needs three of the prompt's sections to count."""
    found = list(_SECTION_LINE.finditer(str(reply or "")))
    if len({match.group(1).lower() for match in found}) < 3:
        return reply, ""
    prompt = _SECTION_LINE.sub(lambda match: match.group(1).lower() + ":", reply[found[0].start():])
    prompt = re.sub(r"\n{3,}", "\n\n", prompt.replace("**", "")).strip()
    return reply[:found[0].start()].rstrip(" \n*#:"), prompt


def _plain_mode(llm):
    """Local CLIP models cannot be forced into JSON: they write plain text with [PROMPT] blocks."""
    return type(llm).__name__ == "ClipLLMConnection"


def _picture_content(pictures):
    from . import llm_providers as sd
    content = []
    for number, image in enumerate(pictures, 1):
        content.append({"type": "text", "text": f"<Picture {number}>:"})
        content.append({"type": "image_url", "image_url": {"url": sd._image_data_url(image[:1], 1024)}})
    return content


def usage_info(result):
    """What one LLM call cost, from the answer any OpenAI-style API gives (OpenRouter, Venice, Ollama...):
    tokens in and out, reasoning tokens, whether it reasoned, and the cost when the provider says it."""
    result = result if isinstance(result, dict) else {}
    usage = result.get("usage") if isinstance(result.get("usage"), dict) else {}
    message = ((result.get("choices") or [{}])[0] or {}).get("message") or {}

    def number(*values):
        for value in values:
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
                return value
        return None
    details = usage.get("completion_tokens_details") if isinstance(usage.get("completion_tokens_details"), dict) else {}
    sent = usage.get("prompt_tokens_details") if isinstance(usage.get("prompt_tokens_details"), dict) else {}
    info = {"in": number(usage.get("prompt_tokens"), usage.get("input_tokens")),
            "cached": number(sent.get("cached_tokens"), usage.get("cache_read_input_tokens")) or None,
            "out": number(usage.get("completion_tokens"), usage.get("output_tokens")),
            "reasoning": number(details.get("reasoning_tokens"), usage.get("reasoning_tokens")),
            "cost": number(usage.get("cost"))}
    thought = message.get("reasoning") or message.get("reasoning_content") or message.get("thinking") \
        or ("</think>" in str(message.get("content") or ""))
    info["reasoned"] = bool(info["reasoning"]) or bool(thought)
    return {key: value for key, value in info.items() if value is not None}


def clean_usage(usage):
    """A saved message's usage, kept only as plain numbers."""
    if not isinstance(usage, dict):
        return None
    out = {key: usage[key] for key in ("in", "cached", "out", "reasoning", "cost")
           if isinstance(usage.get(key), (int, float)) and not isinstance(usage.get(key), bool) and usage[key] >= 0}
    out["reasoned"] = bool(usage.get("reasoned"))
    return out


CUT_OFF_RETRY_TOKENS = 16000  # an answer cut off by its limit is asked once more with up to this much room
PROMPT_TOKENS = 4000  # a Prompt, Continue or Auto turn gets at least this much room (only what is written is billed)
SAVER_KEEP = 2  # saver mode: the prompts of the last 2 replies go in full, older ones as one line each
SAVER_VIDEO_FRAMES = 3  # and 3 frames per reference video instead of 6
NEW_STAGE = ("NEW STAGE: the user closed the earlier part of this chat; its prompts are only listed above, one line "
             "each. What comes now is a new stage: do not carry over the place, outfits, positions or state of the "
             "earlier prompts unless the user's words ask for it. The conversation above still tells you the user's "
             "tastes, decisions and characters, and the references you are shown still define them: keep citing "
             "them (<Picture N>, <Audio N>) for identity, never write a referenced person as text-defined.")


def prompt_line(prompt, limit=160):
    """An earlier prompt in one line, for a closed stage or the saver mode."""
    text = " ".join(str(prompt or "").split())
    text = re.sub(r"^(subject_definitions|integrated_multimodal_description)\s*:\s*", "", text, flags=re.I)
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + "…"


def short_prompts(messages, saver=False):
    """Indexes of the replies whose prompts go to the LLM as one line: those before a closed stage (🧹) and, in the
    saver mode, all but the last SAVER_KEEP replies with prompts."""
    with_prompts = [i for i, m in enumerate(messages) if m["role"] == "assistant" and m.get("prompts")]
    short = {i for i in with_prompts if messages[i].get("closed")}
    if saver:
        short |= set(with_prompts[:-SAVER_KEEP])
    return short


def answer(llm, system, messages, pictures_content, max_tokens, temperature=0.7, seconds=10.0, reasoning=False,
           auto_pictures=False, continuation=False, script=None, extras=None, auto=False, video=False, overlap=0,
           audios=None, videos=None, videos_content=None, saver=False):
    """One LLM turn over the whole conversation. Returns (reply, prompts). With script (the full chat) the LLM also
    numbers its prompts by script clip and may give a new script or breakdown: they go into extras."""
    from . import llm_providers as sd
    plain = _plain_mode(llm)
    asked = next((m for m in reversed(messages) if m["role"] == "user"), {})
    if type(llm).__name__ in LOCAL_LLMS and asked.get("mode") == "chat" and not auto and script is None:
        controls = str(system or "").find("DIRECTION CONTROLS")
        system = LITE_CHAT + ("\n\n" + str(system)[controls:] if controls >= 0 else "")  # the controls still hold
    length = f"\n\nLENGTH: every video prompt is for one {float(seconds):g}-second scene." if seconds else ""
    count = sum(1 for part in pictures_content or [] if part.get("type") == "image_url")
    missing = ("say you cannot see it and ask the user to add it to the reference pictures of the chat node"
               if auto_pictures
               else "say you cannot see it: pictures connected while the chat is waiting reach you only after the "
                    "user presses Stop and sends again")
    if count:
        length += (f"\n\nREFERENCE PICTURES: you can see exactly {count} picture(s), labelled "
                   + ", ".join(f"<Picture {n}>" for n in range(1, count + 1))
                   + f". Describe only what is really in them. If the user mentions another picture, {missing}. "
                   "Never invent a picture.")
    else:
        length += (f"\n\nREFERENCE PICTURES: you cannot see any picture. If the user mentions one, {missing}. "
                   "Never invent a picture.")
    length += video_note(videos)
    length += audio_note(audios, first=1 + sum(1 for tag in video_sound_tags(videos) if tag))
    length += ATTACHMENT_RULE
    chat = [{"role": "system", "content": str(system or "").strip()
             + length + (CONTINUE_RULE + overlap_note(seconds, overlap) if continuation else "")
             + (script_block(script, seconds or 10.0) if script is not None else "")
             + (AUTO_RULE if auto else "")
             + ((_PLAIN_RULE_FULL if plain else _JSON_RULE_FULL) if script is not None
                else (_PLAIN_RULE if plain else _JSON_RULE))
             + ((_PLAIN_RULE_AUTO if plain else _JSON_RULE_AUTO) if auto else "")}]
    chat[0]["content"] = chat[0]["content"].strip()
    first_user = True
    with_images = [i for i, m in enumerate(messages) if m["role"] == "user" and m.get("images")]
    shown = set(with_images[-ATTACH_RECENT:])
    with_frames = [i for i, m in enumerate(messages) if m["role"] == "user" and m.get("frames")]
    latest_frames = with_frames[-1] if with_frames else -1  # older clip frames are only mentioned
    attachment = 0
    last_user = max((i for i, m in enumerate(messages) if m["role"] == "user"), default=-1)
    short = short_prompts(messages, saver)
    # the one-line versions go as a node note on the next user message: put inside the assistant's own reply they
    # taught the model to write its prompts in the reply (and the format broke)
    left_out = {}
    for i in sorted(short):
        after = next((j for j in range(i + 1, len(messages)) if messages[j]["role"] == "user"), None)
        if after is not None:
            left_out.setdefault(after, []).extend(prompt_line(p) for p in messages[i].get("prompts") or [])
    stage_starts = {next((j for j in range(i + 1, len(messages)) if messages[j]["role"] == "user"), None)
                    for i, m in enumerate(messages) if m.get("stage_end")}
    for index, message in enumerate(messages):
        if message.get("error"):
            continue
        if message["role"] == "user":
            said = f"[{message['note']}]\n\n{message['text']}" if message.get("note") else message["text"]
            if index in left_out:
                listed = "; ".join(f"({n}) {line}" for n, line in enumerate(left_out[index], 1))
                said = (f"[Note from the node: your reply above also gave {len(left_out[index])} finished prompt(s), "
                        f"left out here to save space (they were complete and correctly formatted): {listed}]"
                        f"\n\n{said}")
            if index in stage_starts:
                said = f"[{NEW_STAGE}]\n\n{said}"
            if index == last_user and message.get("mode") in MODE_NOTES:  # the button pressed, for this turn
                said = f"[{MODE_NOTES[message['mode']]}]\n\n{said}"
            parts = (list(pictures_content or []) + list(videos_content or [])) if first_user else []
            images = message.get("images") or []
            frames = message.get("frames")
            first_frame = len(images) - frame_images(frames)
            for at, image in enumerate(images):
                attachment += 1
                label = (f"<Attachment {attachment}>: an image the user attached to this message to show you "
                         "something (a result, an error, an idea). It is not a reference picture for the video")
                if at >= first_frame:
                    when = frames["times"][at - first_frame]
                    label = (f"<Attachment {attachment}>: LAST FRAME of the last clip, at {when:g}s: the next clip "
                             "starts exactly here" if at == len(images) - 1 else
                             f"<Attachment {attachment}>: frame of the last clip at {when:g}s")
                visible = index in shown and (at < first_frame or index == latest_frames)
                if saver and at >= first_frame and index != last_user and at != len(images) - 1:
                    visible = False  # saver: a clip's frames go once, then only its last frame
                url = attachment_url(image["name"], image.get("subfolder")) if visible else None
                if url:
                    parts += [{"type": "text", "text": label + ":"}, {"type": "image_url", "image_url": {"url": url}}]
                else:
                    parts.append({"type": "text", "text": f"[{label}; it was shown earlier and is no longer "
                                                          "displayed.]" if not visible else
                                  f"[{label}; the file is no longer available.]"})
            if frames and index == latest_frames and index in shown and not message.get("auto"):
                said = FRAMES_RULE.format(clip=frames["clip"] or "the newest clip of the Clip Bin") + "\n\n" + said
                clip_url = video_url(frames["video"]) if video and frames.get("video") else None
                if clip_url:
                    parts += [{"type": "text", "text": "<Last clip video>: the last clip itself, with its sound:"},
                              {"type": "video_url", "video_url": {"url": clip_url}}]
                    said = VIDEO_RULE + "\n\n" + said
                    if extras is not None:
                        extras["video_sent"] = True
            if parts:
                chat.append({"role": "user", "content": parts + [{"type": "text", "text": said or "(see the image)"}]})
            else:
                chat.append({"role": "user", "content": said})
            first_user = False
        else:
            prompts = message.get("prompts") or []
            if index in short and prompts:  # a closed stage or the saver mode: told in the next user message
                message = dict(message, prompts=[])
                prompts = []
            clips = list(message.get("clips") or []) + [0] * len(prompts)
            changed = "(the script and its clips written here are now the SCRIPT and CLIP PLAN above)"
            if plain and script is not None:
                said = message["text"] + (f"\n{changed}" if message.get("script_changed") else "") + "".join(
                    f"\n[PROMPT clip={clips[i]}]\n{p}\n[/PROMPT]" for i, p in enumerate(prompts))
            elif plain:
                said = message["text"] + "".join(f"\n[PROMPT]\n{p}\n[/PROMPT]" for p in prompts)
            elif script is not None:  # earlier turns in the same JSON shape, so the model keeps it
                shape = {"reply": message["text"], "prompts": prompts, "prompt_clips": clips[:len(prompts)],
                         "script": changed if message.get("script_changed") else None, "breakdown": None}
                if auto:
                    done = message.get("auto") or {}
                    shape.update(verdict=done.get("verdict") or "none", problem="",
                                 **{"continue": bool(done.get("continue"))})
                said = json.dumps(shape, ensure_ascii=False)
            else:
                said = json.dumps({"reply": message["text"], "prompts": prompts}, ensure_ascii=False)
            chat.append({"role": "assistant", "content": said})
    tokens = max(int(max_tokens), REASONING_TOKENS) if reasoning else int(max_tokens)  # thinking needs room
    if asked.get("mode") in ("prompt", "continue") or auto or "[AUTO " in str(asked.get("note") or ""):
        tokens = max(tokens, PROMPT_TOKENS)  # a full H3 prompt plus the reply must fit, or the JSON breaks
    tell = getattr(llm, "h3_set_context", None)
    if callable(tell):  # the H3 Rewriter needs the user's own words of this turn and the scene length
        tell(request=str(asked.get("text") or ""), seconds=float(seconds or 0))
    payload = {"messages": chat, "max_tokens": tokens, "temperature": float(temperature),
               "seed": len(messages), "reasoning": {"enabled": bool(reasoning)}}
    if not plain:
        payload["response_format"] = {"type": "json_schema", "json_schema": {
            "name": "h3_prompt_chat", "strict": True,
            "schema": _SCHEMA_AUTO if auto else _SCHEMA_FULL if script is not None else _SCHEMA}}
    def ask_once(body):
        result = sd._external_llm_request(llm, body)
        if extras is not None:
            extras["usage"] = usage_info(result)
        try:
            text = sd._completion_content(result, body, llm, "Director Chat")
        except RuntimeError as error:  # a thinking model that spent all its room thinking returns no text
            if '"length"' in str(error) or "max_tokens" in str(error):
                return None
            raise
        said = parse_full(text)
        finish = str((((result or {}).get("choices") or [{}])[0] or {}).get("finish_reason") or "").lower()
        return None if finish in ("length", "max_tokens") else said  # cut off: even a prompt in it is unfinished

    out = ask_once(payload)
    if out is None and tokens < CUT_OFF_RETRY_TOKENS:  # cut off: once more with room to spare, without asking
        payload = dict(payload, max_tokens=min(max(tokens * 2, 8000), CUT_OFF_RETRY_TOKENS))
        out = ask_once(payload)
    if out is None:
        raise RuntimeError(f"the answer was cut off at {payload['max_tokens']} tokens before the prompt was "
                           "complete, even after one retry with more room. Raise Max tokens in Settings, or "
                           "turn Reasoning off.")
    moved = []
    for index, prompt in enumerate(out["prompts"]):
        out["prompts"][index], plan = plan_out_of_prompt(prompt)
        moved += plan
    already = sum(1 for line in out["reply"].splitlines() if _PLAN_LINE.match(line))
    if moved and already < len(moved):  # the Auto split belongs to the reply (once: some models write it twice)
        out["reply"] = (out["reply"].rstrip() + "\n\n" + "\n".join(moved)).strip()
    if not out["prompts"]:
        said, found = prompt_in_reply(out["reply"])
        if found:
            out["reply"], out["prompts"] = said or "Prompt:", [found]
    out["prompts"] = [strip_attachments(prompt) for prompt in out["prompts"]]
    if not out["reply"] and not out["prompts"] and not out["script"] and not out["breakdown"]:
        raise RuntimeError("the LLM answered with nothing")
    if extras is not None:
        extras.update(out)
    return out["reply"], out["prompts"]


def post_action(node, action, text="", settings=None, images=None, frames=None):
    """Called by the browser (route) while the node waits. Returns an error text, or '' when accepted.
    settings: the node's current system prompt and reasoning switch, applied from this action on."""
    with _lock:
        session = _sessions.get(str(node))
    if session is None:
        return "the chat is not running"
    if action not in ("send", "use", "replace", "stop", "auto", "draft"):
        return "unknown action"
    images = clean_attachments(images)
    if action == "send" and not str(text or "").strip() and not images:
        return "empty message"
    if action == "use" and not str(text or "").strip():
        return "empty prompt"
    if action == "replace":
        try:
            json.loads(text)
        except (TypeError, ValueError):
            return "bad chat"
    session["inbox"].put((action, str(text or ""), dict(settings or {}, images=images,
                                                         frames=clean_frames(frames, len(images)))))
    return ""


def session_state(node):
    with _lock:
        session = _sessions.get(str(node))
    if session is None:
        return {"node": str(node), "status": "idle"}
    return {"node": str(node), "status": session["status"], "messages": session["messages"],
            "chosen": session["chosen"], "note": "", "pictures": session.get("pictures", 0),
            "script": (session.get("script_settings") or {}).get("script")}


def run_chat(node, state, llm, settings, pictures_content, max_tokens, interrupted=None, poll=0.2, hashes=None):
    """Wait for the user's messages and answer them until a prompt is chosen. Returns (prompt, messages, calls)."""
    session = {"inbox": queue.Queue(), "messages": state["messages"], "chosen": state["chosen"], "status": "waiting",
               "pictures": sum(1 for part in pictures_content or [] if part.get("type") == "image_url"),
               "calls": 0, "seen": list(hashes or []), "fresh": []}
    if hashes is not None and state["messages"]:
        note = picture_note(state.get("seen") or [], session["seen"])
        if note:
            session["fresh"] = [n for n, h in enumerate(session["seen"], 1) if h and h not in state["seen"]]
            if state["messages"][-1]["role"] == "user":
                state["messages"][-1]["note"] = note  # the message that restarted the chat
            else:
                session["note_next"] = note
    if state.get("used") and state["messages"]:
        note = used_note(state["used"])
        if state["messages"][-1]["role"] == "user":
            message = state["messages"][-1]
            message["note"] = (message.get("note", "") + " " + note).strip()
        else:
            session["note_next"] = (session.get("note_next", "") + " " + note).strip()
    session["used"] = None  # told once
    node = str(node)
    with _lock:
        _sessions[node] = session

    live = "references" in settings  # the node's own pictures: read on every message, so changes apply at once
    session["script_settings"] = settings
    if live:
        session["seen"] = list(state.get("seen") or [])

    def reply(auto=False):
        session["status"] = "thinking"
        _send(node, "thinking", session)
        session["calls"] += 1
        content = pictures_content
        if live:
            refs = settings.get("references") or []
            keys = [reference_key(ref) for ref in refs]
            earlier = any(m["role"] == "assistant" and not m.get("error") for m in session["messages"])
            note = picture_note(session["seen"], keys) if earlier else ""
            session["fresh"] = [n for n, k in enumerate(keys, 1) if k and k not in session["seen"]] if note else []
            if note and session["messages"] and session["messages"][-1]["role"] == "user":
                old = session["messages"][-1].get("note")  # keep an auto turn's instructions
                session["messages"][-1]["note"] = f"{note} {old}" if old and note not in old else old or note
            session["seen"] = keys
            content = reference_content(refs)
            session["pictures"] = len(refs)
        videos_content = (video_content(settings.get("videos"),
                                        count=SAVER_VIDEO_FRAMES if settings.get("saver") else None)
                          if settings.get("videos") else None)
        try:
            extras = {}
            video = bool(settings.get("video")) and takes_video(llm) and not session.get("video_off")
            ask = lambda with_video: answer(  # noqa: E731
                llm, with_direction(settings.get("system"), settings.get("direction")), session["messages"],
                content, settings.get("max_tokens") or max_tokens,
                seconds=settings.get("seconds"), reasoning=settings.get("reasoning", False),
                auto_pictures=settings.get("auto_pictures", False), continuation=settings.get("continuation", False), overlap=settings.get("overlap", 0),
                script=settings.get("script"), extras=extras, auto=auto, video=with_video,
                audios=settings.get("audios"), videos=settings.get("videos"), videos_content=videos_content,
                saver=bool(settings.get("saver")))
            video_note = ""
            try:
                said, prompts = ask(video)
            except Exception as error:  # noqa: BLE001 - a model that does not take video: frames only from now on
                if not extras.get("video_sent") or not video_refused(error):
                    raise
                session["video_off"] = True
                extras.clear()
                video_note = (f"ⓘ This LLM did not take the video ({type(error).__name__}); the frames were sent "
                              "instead, and will be from now on in this session.\n\n")
                said, prompts = ask(False)
            said = video_note + said
            asked = next((m for m in reversed(session["messages"]) if m["role"] == "user"), {})
            # Chat: words, but a prompt the LLM wrote anyway (asked for in words) is kept: it cost a call.
            message = {"role": "assistant", "text": said, "prompts": prompts}
            plan = (settings.get("script") or {}).get("clips") or []
            first = (extras.get("clips") or [0])[0] if prompts else 0
            if first and 0 < first <= len(plan) and plan[first - 1].get("link") == "continue":
                message["continuous"] = True  # the script says this clip carries on the one before it
            if any(extras.get("clips") or []):
                message["clips"] = extras["clips"]
            if "script" in settings and (extras.get("script") or extras.get("breakdown")):
                settings["script"] = apply_script_change(settings["script"], extras.get("script"),
                                                         extras.get("breakdown"))
                message["script_changed"] = True
                settings["script"]["draft"] = False  # changed in the chat: it is the chat's script now
            if auto:
                message["auto"] = {"verdict": extras.get("verdict") or "none",
                                   "continue": bool(extras.get("continue"))}
            if extras.get("usage"):
                message["usage"] = clean_usage(extras["usage"])  # shown under the reply: reasoned? tokens, cost
            session["messages"].append(message)
        except Exception as error:  # noqa: BLE001 - the chat stays open: the user can write again
            session["messages"].append({"role": "assistant", "error": True, "prompts": [],
                                        "text": f"{type(error).__name__}: {str(error)[:400]}"})
            extras = None
        session["status"] = "waiting"
        _send(node, "waiting", session)
        return extras

    def draft():
        """Script tab, Generate: write the script apart from the chat; it waits in the tab until the user uses it."""
        script = settings["script"]
        request = script["request"]
        session["status"] = "thinking"
        _send(node, "thinking", session)
        session["calls"] += 1
        content = reference_content(settings.get("references") or []) if live else pictures_content
        try:
            text, breakdown = write_script(llm, request, content, max(settings.get("max_tokens") or max_tokens, 4000),
                                           settings.get("reasoning", False))
            script = apply_script_change(script, text, breakdown or None)
            script["draft"], script["error"] = True, ""
        except Exception as error:  # noqa: BLE001 - shown in the Script tab
            script["error"] = f"{type(error).__name__}: {str(error)[:300]}"
        script["request"] = None
        script["auto"] = settings["script"]["auto"]
        settings["script"] = clean_script(script)
        session["status"] = "waiting"
        _send(node, "waiting", session)

    def stop_auto(why):
        script = settings["script"]
        script["auto"]["on"] = False
        script["auto"]["waiting"] = None
        session["messages"].append({"role": "assistant", "prompts": [], "text": f"■ Auto stopped: {why}"})
        _send(node, "waiting", session)

    def auto_turn():
        """One auto step: review the clip that arrived, then pick the next prompt. Returns the prompt, or None
        when the auto mode stopped (the chat then waits for the user as usual)."""
        script = settings["script"]
        auto = script["auto"]
        if not script["clips"]:
            stop_auto("the script has no clips. Split it into clips first.")
            return None
        try:
            newest = newest_bin_clip(auto["bin"])
        except Exception as error:  # noqa: BLE001
            stop_auto(f"the Clip Bin cannot be read ({error}).")
            return None
        newest_file = os.path.basename(newest) if newest else ""
        review = None
        if auto["waiting"]:
            if not newest or newest_file == auto["waiting"]["after"]:
                stop_auto(f"no new clip reached the Clip Bin for Clip {auto['waiting']['clip']}. Check that the "
                          "workflow saves its clips in the Clip Bin \"" + auto["bin"] + "\".")
                return None
            review = auto["waiting"]["clip"]
        if review is None:
            pending = next((n for n, c in enumerate(script["clips"], 1) if not c["done"]), None)
            if pending is None:
                stop_auto("every clip of the script is done.")
                return None
            after_ok = pending
            text = f"▶ Auto: write Clip {pending}."
            detail = (f"[AUTO MODE turn. Nothing to review: verdict none. Write the prompt for Clip {pending}."
                      + (" The pictures are frames of the newest clip of the Clip Bin: decide whether Clip "
                         f"{pending} continues it." if newest else " The Clip Bin is empty: continue false.") + "]")
        else:
            after_ok = next((n for n, c in enumerate(script["clips"], 1) if not c["done"] and n != review), None)
            text = f"▶ Auto: review Clip {review}, then " + (f"Clip {after_ok}." if after_ok else "finish.")
            detail = (f"[AUTO MODE turn. The pictures are frames of Clip {review}, just generated: review it. If it "
                      f"has an error, write Clip {review} again. If it is ok, "
                      + (f"write the prompt for Clip {after_ok}." if after_ok else
                         "every clip is done: write no prompt.") + "]")
        message = {"role": "user", "text": text, "note": detail, "auto": True}
        if newest:
            folder = os.path.join(_input_root(), ATTACH_FOLDER)
            try:
                names, times = clip_frames(newest, folder, REVIEW_FRACTIONS if review else FRAME_FRACTIONS)
                message["images"] = [{"name": n, "subfolder": ATTACH_FOLDER} for n in names]
                message["frames"] = {"clip": newest_file, "times": times}
            except Exception as error:  # noqa: BLE001
                stop_auto(f"the frames of {newest_file} cannot be read ({type(error).__name__}: {error}).")
                return None
        pending_note = session.pop("note_next", "")
        if pending_note:
            message["note"] = pending_note + " " + message["note"]
        session["messages"].append(message)
        extras = reply(auto=True)
        if extras is None:
            stop_auto("the LLM call failed (see above).")
            return None
        verdict = extras.get("verdict") or "none"
        if review and verdict == "error":
            tries = auto["retries"].get(str(review), 0) + 1
            auto["retries"][str(review)] = tries
            if tries > AUTO_RETRIES:
                stop_auto(f"Clip {review} failed {tries} times ({extras.get('problem') or 'error'}). It stays in "
                          "the Clip Bin so you can look at it.")
                return None
            try:
                reject_bin_clip(auto["bin"], newest_file, extras.get("problem"))
            except Exception as error:  # noqa: BLE001
                stop_auto(f"{newest_file} could not be moved to rejected ({error}).")
                return None
            target = review
            label = f"✗ Clip {review}: {extras.get('problem') or 'error'} → moved to rejected, try {tries + 1}"
        else:
            if review:
                script = mark_clip_done(script, review)
                script["auto"] = auto
                settings["script"] = script
            if not after_ok:
                stop_auto("every clip of the script is done. Assemble the final from the Clip Bin.")
                return None
            target = after_ok
            label = (f"✓ Clip {review} → " if review else "") + f"Clip {target}"
        prompts = session["messages"][-1].get("prompts") or []
        clips = session["messages"][-1].get("clips") or []
        chosen = next((p for p, c in zip(prompts, clips) if c == target), prompts[0] if prompts else None)
        if not chosen:
            stop_auto(f"the LLM wrote no prompt for Clip {target}.")
            return None
        carry = bool(extras.get("continue")) and bool(newest_bin_clip(auto["bin"]))
        session["messages"][-1]["text"] = (session["messages"][-1]["text"] + "\n\n" + label
                                           + (" (Continue ⤳)" if carry else " (new scene)")).strip()
        try:
            after = newest_bin_clip(auto["bin"])
        except Exception:  # noqa: BLE001
            after = None
        auto["waiting"] = {"clip": target, "after": os.path.basename(after) if after else ""}
        settings["continue"] = carry
        session["used"] = {"continue": carry}
        session["chosen"] = chosen
        session["status"] = "done"
        _send(node, "done", session)
        return chosen

    try:
        _send(node, "waiting", session)
        if "script" in settings and settings["script"]["request"]:
            draft()
        if "script" in settings and settings["script"]["auto"]["on"]:
            chosen = auto_turn()
            if chosen:
                return chosen, session["messages"], session["calls"]
        elif session["messages"] and session["messages"][-1]["role"] == "user":
            reply()  # a message written while nothing was running
        while True:
            if interrupted is not None:
                interrupted()
            try:
                action, text, changes = session["inbox"].get(timeout=poll)
            except queue.Empty:
                continue
            settings.update({key: changes[key] for key in ("system", "reasoning", "video", "saver", "max_tokens")
                             if changes.get(key) is not None})
            if live and changes.get("references") is not None:
                settings["references"] = clean_references(changes["references"])
                session["pictures"] = len(settings["references"])
            if "audios" in settings and changes.get("audios") is not None:
                settings["audios"] = clean_audios(changes["audios"])
            if "videos" in settings and changes.get("videos") is not None:
                settings["videos"] = clean_videos(changes["videos"])
            if "script" in settings and isinstance(changes.get("script"), dict):
                settings["script"] = clean_script(changes["script"])
            if action == "send":
                chain = changes.get("auto") if isinstance(changes.get("auto"), dict) else None
                message = {"role": "user", "text": text.strip()}
                if not chain and changes.get("mode") in MODE_NOTES:
                    message["mode"] = changes["mode"]
                if changes.get("images"):
                    message["images"] = changes["images"]
                    if changes.get("frames"):
                        message["frames"] = changes["frames"]
                pending_note = session.pop("note_next", "")
                if pending_note:
                    message["note"] = pending_note
                if chain:  # the frames keep FRAMES_RULE; the note says to carry on without a cut
                    message["note"] = (message.get("note", "") + " "
                                       + chain_note(chain["step"], chain["total"], chain.get("review"),
                                                    chain.get("retry", 0), chain.get("fresh"),
                                                    chain.get("opening"),
                                                    latest_plan(session["messages"]),
                                                    standalone=not settings.get("continuation"))).strip()
                session["messages"].append(message)
                reply()
                last = session["messages"][-1]
                if chain and chain["step"] == 1 and last["role"] == "assistant" and not last.get("error"):
                    split = parse_plan(last.get("text", ""), int(chain["total"]))
                    if split:
                        last["plan"] = split  # the later turns of this Auto run follow it
                stop_why = ""
                finished = False
                opens = bool(chain and chain.get("fresh") and chain["step"] == 1)  # Prompt + Auto: no clip yet
                if chain and chain.get("review") and not opens and last["role"] == "assistant" and not last.get("error"):
                    verdict, issue = parse_review(last.get("text", ""))
                    if verdict is None and last.get("prompts"):
                        verdict = "ok"  # no REVIEW line: taken as passed
                    if verdict == "redo" and chain.get("retry", 0) >= REVIEW_RETRIES:
                        verdict, issue = "stop", f"still failing after {REVIEW_RETRIES} corrected takes: {issue}"
                    last["review"] = {"verdict": verdict or "stop", "issue": issue, "clip": chain.get("clip", ""),
                                      "retry": chain.get("retry", 0)}
                    if verdict == "ok" and chain["step"] > chain["total"]:
                        finished = True  # the final check passed: nothing more to make
                        last["prompts"] = []
                    elif verdict == "redo" and last.get("prompts"):
                        try:
                            reject_bin_clip(chain.get("bin"), chain.get("clip"), issue)
                        except Exception as error:  # noqa: BLE001 - the clip stays; the run must not go on
                            stop_why = f"could not reject {chain.get('clip')}: {type(error).__name__}: {error}"
                    elif verdict != "ok":
                        stop_why = issue or "the review found a problem it cannot fix"
                        last["prompts"] = []
                    if stop_why:
                        last["review"]["verdict"] = "stop"
                        last["prompts"] = []
                if chain and not stop_why and last["role"] == "assistant" and last.get("prompts"):
                    redo_opening = (last.get("review") or {}).get("verdict") == "redo" and chain.get("opening")
                    # the opening clip is a new scene; the rest carry on (only with the Clip Bin: Simple cuts)
                    carry = not opens and not redo_opening and bool(settings.get("continuation"))
                    settings["continue"] = carry
                    session["used"] = {"continue": carry}
                    session["chosen"] = last["prompts"][0]
                    session["status"] = "done"
                    _send(node, "done", session)
                    return session["chosen"], session["messages"], session["calls"]
                if chain:
                    session["messages"].append({"role": "assistant", "prompts": [], "text": (
                        "✓ Auto finished: the last clip passed the review." if finished else
                        "■ Auto stopped: " + (stop_why or "the LLM wrote no prompt."))})
                    _send(node, "waiting", session)
            elif action == "replace":  # New chat, or another saved chat opened
                loaded = _state(text)
                session["messages"][:] = loaded["messages"]
                session["chosen"] = loaded["chosen"]
                _send(node, "waiting", session)
            elif action == "stop":
                raise InterruptedError("chat stopped")
            elif action == "draft" and "script" in settings and settings["script"]["request"]:
                draft()
            elif action == "auto" and "script" in settings and settings["script"]["auto"]["on"]:
                chosen = auto_turn()
                if chosen:
                    return chosen, session["messages"], session["calls"]
            elif action == "use":
                if "script" in settings:
                    settings["script"] = mark_clip_done(settings["script"], changes.get("clip"))
                settings["continue"] = bool(changes.get("continue"))
                session["used"] = {"continue": settings["continue"]}
                session["chosen"] = text.strip()
                session["status"] = "done"
                _send(node, "done", session)
                return session["chosen"], session["messages"], session["calls"]
    except BaseException:
        session["status"] = "stopped"
        _send(node, "stopped", session)
        raise
    finally:
        with _lock:
            if _sessions.get(node) is session:
                del _sessions[node]


def _interrupt_check():
    import comfy.model_management as mm
    mm.throw_exception_if_processing_interrupted()


class DirectorChat(io.ComfyNode):
    """Chat with the LLM to shape the idea, then send one of its prompts down the workflow."""

    NODE_ID = "DirectorChat"
    DISPLAY_NAME = "Director Chat"
    DESCRIPTION = ("Pauses the workflow and opens a chat with the LLM inside the node. Shape the idea, ask for prompts, "
                   "and press Use on the one you want: only that prompt goes on and the workflow continues. Up to 9 "
                   "reference pictures. Keeps previous chats.")

    SKILLS = True  # the chat's own references (pictures, audio, video), kept chats and auto mode
    BIN = True  # uses SimpleH3Chain's Clip Bin: Continue, Review, the continue output (not Director Chat (Simple))

    @classmethod
    def define_schema(cls):
        extra = [io.Combo.Input("skill", options=[SKILL_NONE], default=SKILL_NONE, advanced=True,
                                tooltip="No longer used (the Script tab's screenwriter replaced the skills); kept so "
                                        "saved workflows load."),
                 io.String.Input("references", multiline=True, dynamic_prompts=False, default="", advanced=True,
                                 tooltip="The node's reference pictures (managed by the chat)."),
                 io.String.Input("script", multiline=True, dynamic_prompts=False, default="", advanced=True,
                                 tooltip="The node's script and its clips (managed by the Script tab).")] \
            if cls.SKILLS else []
        pictures_in = [] if cls.SKILLS else [
            io.Autogrow.Input("reference_images", optional=True, template=io.Autogrow.TemplatePrefix(
                input=io.Image.Input("reference_image", tooltip="Reference picture the LLM sees. Connecting one adds "
                                                                "the next slot (up to 9); they become <Picture 1>, "
                                                                "<Picture 2>..."),
                prefix="reference_image_", min=0, max=MAX_PICTURES))]
        continue_out = [io.Boolean.Output("continue", tooltip="On when the prompt was sent with Continue: connect it "
                                                              "to Simple H3 Previous Clip so the run continues from "
                                                              "the newest clip of the Clip Bin.")] \
            if cls.SKILLS and cls.BIN else []
        audio_in = [io.String.Input("audio_refs", multiline=True, dynamic_prompts=False, default="", advanced=True,
                                    tooltip="The node's audio samples (managed by the chat)."),
                    io.String.Input("video_refs", multiline=True, dynamic_prompts=False, default="", advanced=True,
                                    tooltip="The node's reference videos (managed by the chat).")] if cls.SKILLS else []
        videos_out = ([io.Image.Output(f"video_{n}", tooltip=f"Reference video {n} of the node: the part chosen, at "
                                                              "24 fps, sized as MiniMax H3 does (768 short edge). "
                                                              f"Connect it to ref_video_{n} of MiniMax H3 Reference "
                                                              f"to Video (<Video {n}>). Nothing when the slot is "
                                                              "empty.") for n in range(1, MAX_VIDEOS + 1)]
                      + [io.Audio.Output(f"video_audio_{n}", tooltip=f"The sound of video {n} (same part), when "
                                                                      "its 🔊 is on: connect it to "
                                                                      f"ref_video_audio_{n}.")
                         for n in range(1, MAX_VIDEOS + 1)]) if cls.SKILLS else []
        audios_out = [io.Audio.Output(f"audio_{n}", tooltip=f"Audio sample {n} of the node, cut to its start and "
                                                            "length: connect it to ref_audio_"
                                                            f"{n} of MiniMax H3 Reference to Video (<Audio {n}>). "
                                                            "Nothing when the slot is empty.")
                      for n in range(1, MAX_AUDIOS + 1)] if cls.SKILLS else []
        pictures_out = [io.Image.Output(f"picture_{n}", tooltip=f"Reference picture {n} of the node, resized like "
                                                                 "Optional Reference Resize (1024, total pixels, "
                                                                 "lanczos, /32). Nothing when the slot is empty.")
                        for n in range(1, MAX_PICTURES + 1)] if cls.SKILLS else []
        return io.Schema(
            node_id=cls.NODE_ID,
            display_name=cls.DISPLAY_NAME,
            category="Director Chat",
            search_aliases=["prompt chat", "chat director", "h3 chat", "talk to llm"],
            description=cls.DESCRIPTION,
            inputs=[
                io.Custom("LLMMODEL").Input("llm"),
            ] + pictures_in + [
                io.Float.Input("seconds_per_scene", display_name="Seconds per Scene", default=10.0, min=1.0,
                               max=60.0, step=0.5, force_input=True, optional=True,
                               tooltip="Length of the scene the prompts are written for. Leave it unconnected "
                                       "when the prompts are not for video (the script then uses 10-second clips)."),
                io.String.Input("system_prompt", multiline=True, dynamic_prompts=False, default=DEFAULT_SYSTEM_PROMPT,
                                tooltip="Your instructions for the LLM. Edits apply from the next message."),
                io.Boolean.Input("wait_for_chat", default=True,
                                 tooltip="On: the workflow waits here for the chat. Off: the last chosen prompt goes "
                                         "on without waiting (for queuing several runs)."),
                io.Int.Input("max_tokens", default=2000, min=256, max=16000, advanced=True),
                io.String.Input("chat_state", multiline=True, dynamic_prompts=False, default="", advanced=True,
                                tooltip="The saved conversation (managed by the chat)."),
                # New inputs go last: saved workflows keep their values in order.
                io.Boolean.Input("reasoning", default=False,
                                 tooltip="Let the LLM think before answering: slower and more tokens, often a better "
                                         "final prompt. Applies from the next message."),
            ] + extra + [
                io.Combo.Input("system_preset", options=list_system_presets(), default=default_system_preset(),
                               tooltip="Which system prompt the LLM gets: User is the text you write in system_prompt; "
                                       "the others are ready-made prompts for MiniMax H3 (Ref2VA, I2V, T2V, Image) "
                                       "from this pack's system_prompts folder."),
                io.Boolean.Input("director_craft", default=False,
                                 tooltip="Director's Craft: a storytelling and directing manual (grows a short "
                                         "idea into a full story and a clip plan, scene craft, dialogue, repairs) added "
                                         "after the system prompt "
                                         "for video. Left out with the H3 Image preset. Edit director_craft.txt to "
                                         "change it."),
            ] + ([io.Boolean.Input("send_video", default=False,
                                   tooltip="🎞 Continue and the Auto review also send the clip itself (480p, with "
                                           "sound) to LLMs that take video (e.g. Gemini on OpenRouter). If the LLM "
                                           "does not take it, the frames are used.")] if cls.BIN else []) + audio_in
               + [io.Boolean.Input("saver", default=False,
                                   tooltip="Saver mode: earlier prompts go to the LLM as one line each (the last "
                                           "2 replies in full), a clip's frames go once and then only its last "
                                           "frame, and reference videos send 3 frames instead of 6. Cheaper "
                                           "long chats; the chat you see does not change.")]
               + [io.String.Input("direction", force_input=True, optional=True,
                                  tooltip="Connect Director Chat — Direction Controls: its choices are added after "
                                          "the system prompt for every message (changes apply from the next run).")],
            outputs=[io.String.Output("edit_prompt")]
                    + ([io.Int.Output("continuous_scene_count")] if cls.BIN else []) + continue_out
                    + [REFS.Output("references", tooltip="The pictures, audio and videos of the chat (and its "
                                                          "diagnostics) in one cable: connect it to Director Chat — "
                                                          "References, which opens it into its outputs.")],
            hidden=[io.Hidden.unique_id, io.Hidden.prompt],
            is_output_node=True,
        )

    @classmethod
    def validate_inputs(cls, skill=SKILL_NONE, system_preset=SYSTEM_USER):
        return True  # an old workflow's skill name must not stop the workflow: skills are no longer used

    @classmethod
    def fingerprint_inputs(cls, wait_for_chat=True, chat_state="", **_):
        state = _state(chat_state)
        if wait_for_chat and not state["go"]:
            return time.time()  # a waiting chat always opens again
        return chat_state

    @classmethod
    def execute(cls, llm=None, reference_images=None, seconds_per_scene=None, system_prompt=DEFAULT_SYSTEM_PROMPT,
                wait_for_chat=True, reasoning=False, max_tokens=2000, chat_state="", skill=SKILL_NONE, references="",
                script="", system_preset=SYSTEM_USER, director_craft=False, send_video=False,
                audio_refs="", video_refs="", saver=False, direction="", unique_id=None, **_ignored):
        state = _state(chat_state)
        refs = references_from(references) if cls.SKILLS else None
        audios = audios_from(audio_refs) if cls.SKILLS else None
        videos = videos_from(video_refs) if cls.SKILLS else None
        if unique_id is None:
            unique_id = getattr(getattr(cls, "hidden", None), "unique_id", None)
        if state["go"] and state["chosen"]:
            return cls._out(state["chosen"], "Use pressed on a saved prompt, no waiting", 0, state["messages"],
                            refs=refs, continued=state["cont"], audios=audios, videos=videos)
        if not wait_for_chat:
            if not state["chosen"]:
                raise RuntimeError("Director Chat: no prompt has been chosen yet. Turn on wait_for_chat, talk with "
                                   "the LLM and press Use on a prompt.")
            return cls._out(state["chosen"], "wait_for_chat off: last chosen prompt passed on", 0, state["messages"],
                            refs=refs, continued=state["cont"], audios=audios, videos=videos)
        if llm is None:
            raise RuntimeError("Director Chat: connect an LLM model.")
        settings = {"system": resolve_system(system_preset, system_prompt, director_craft),
                    "reasoning": bool(reasoning), "video": bool(send_video), "saver": bool(saver),
                    "auto_pictures": cls.SKILLS, "continuation": cls.SKILLS and cls.BIN,
                    "seconds": max(1.0, float(seconds_per_scene)) if seconds_per_scene else None,
                    "direction": str(direction or "").strip()}
        if cls.SKILLS and cls.BIN:
            settings["overlap"] = continue_overlap(getattr(getattr(cls, "hidden", None), "prompt", None))
        if cls.SKILLS:
            settings["references"] = refs  # the node's own pictures, updated live by the chat
            settings["audios"] = audios  # and its audio samples
            settings["videos"] = videos  # and its reference videos
            if SCRIPT_TAB:
                settings["script"] = script_from(script)
            content = []
        else:
            content = _picture_content(_connected_pictures(reference_images, _ignored))
        try:
            prompt, messages, calls = run_chat(unique_id if unique_id is not None else "0", state, llm, settings,
                                               content, max_tokens, interrupted=_interrupt_check)
        except InterruptedError:  # Stop in the chat: a normal cancel, not an error
            import comfy.model_management as mm
            raise mm.InterruptProcessingException()
        return cls._out(prompt, "continued in the chat" if settings.get("continue") else "chosen in the chat", calls,
                        messages, refs=settings.get("references") if cls.SKILLS else None,
                        continued=settings.get("continue", False), audios=settings.get("audios"),
                        videos=settings.get("videos"),
                        pictures=None if cls.SKILLS else sum(1 for p in content if p.get("type") == "image_url"))

    @classmethod
    def _out(cls, prompt, how, calls, messages, refs=None, pictures=None, continued=False, audios=None,
             videos=None):
        _remember_choice(prompt, continued)
        if refs is not None:
            pictures = len(refs)
        validation = f"Director Chat · {how} · {len(messages)} message(s)" + (
            f" · {pictures} picture(s)" if pictures is not None else "")
        values = [prompt, validation, f"{calls} call(s) this run", 1, "", transcript(messages)]
        if cls.SKILLS:
            images = []
            for ref in (refs or [])[:MAX_PICTURES]:
                try:
                    images.append(load_reference(ref))
                except Exception:  # noqa: BLE001 - an unreadable file leaves its slot empty
                    images.append(None)
            values += images + [None] * (MAX_PICTURES - len(images)) + [bool(continued)]
            sounds = []
            for ref in (audios or [])[:MAX_AUDIOS]:
                try:
                    sounds.append(load_audio_ref(ref))
                except Exception:  # noqa: BLE001 - an unreadable file leaves its slot empty
                    sounds.append(None)
            values += sounds + [None] * (MAX_AUDIOS - len(sounds))
            clips, tracks = [], []
            for ref in (videos or [])[:MAX_VIDEOS]:
                try:
                    frames, sound = load_video_ref(ref)
                except Exception:  # noqa: BLE001 - an unreadable file leaves its slot empty
                    frames, sound = None, None
                clips.append(frames)
                tracks.append(sound)
            values += (clips + [None] * (MAX_VIDEOS - len(clips))) + (tracks + [None] * (MAX_VIDEOS - len(tracks)))
            if videos:
                validation += f" · {len(videos)} video(s)"
            if audios:
                validation += f" · {len(audios)} audio(s)"
            values[1] = validation
        bundle = {"validation": values[1], "usage_stats": values[2], "debug_request": values[4],
                  "raw_response": values[5]}
        if not cls.SKILLS:
            return io.NodeOutput(values[0], values[3], bundle)
        bundle.update(pictures=values[6:15], audios=values[16:19], videos=values[19:21], video_audios=values[21:23])
        if not cls.BIN:
            return io.NodeOutput(values[0], bundle)
        return io.NodeOutput(values[0], values[3], values[15], bundle)


class DirectorChatReferences(io.ComfyNode):
    """Opens the chat's references cable into pictures, audio and videos, next to the nodes that use them."""

    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="DirectorChatReferences",
            display_name="Director Chat — References",
            category="Director Chat",
            search_aliases=["chat references", "director references", "pictures audio video"],
            description="Opens the `references` cable of Director Chat into its pictures, audio samples, videos and "
                        "the videos' sounds (empty slots give nothing), plus the chat's diagnostics. Put it next to "
                        "MiniMax H3 Reference to Video.",
            inputs=[REFS.Input("references")],
            outputs=[io.Image.Output(f"picture_{n}", tooltip=f"Reference picture {n} (<Picture {n}>), resized like "
                                                              "Optional Reference Resize (1024, total pixels, /32).")
                     for n in range(1, MAX_PICTURES + 1)]
                    + [io.Audio.Output(f"audio_{n}", tooltip=f"Audio sample {n}, cut to its part: ref_audio_{n} "
                                                              "of Reference to Video (its <Audio N> comes after the "
                                                              "videos' sounds).") for n in range(1, MAX_AUDIOS + 1)]
                    + [io.Image.Output(f"video_{n}", tooltip=f"Reference video {n} (<Video {n}>): the part chosen, "
                                                              "24 fps, 768 short edge: ref_video_"
                                                              f"{n}.") for n in range(1, MAX_VIDEOS + 1)]
                    + [io.Audio.Output(f"video_audio_{n}", tooltip=f"The sound of video {n} when its 🔊 is on: "
                                                                    f"ref_video_audio_{n}.")
                       for n in range(1, MAX_VIDEOS + 1)]
                    + [io.String.Output("validation"), io.String.Output("usage_stats"),
                       io.String.Output("debug_request"),
                       io.String.Output("raw_response", tooltip="The whole conversation as text.")],
        )

    @classmethod
    def execute(cls, references=None) -> io.NodeOutput:
        bundle = references if isinstance(references, dict) else {}

        def part(key, size):
            items = list(bundle.get(key) or [])[:size]
            return items + [None] * (size - len(items))
        return io.NodeOutput(*part("pictures", MAX_PICTURES), *part("audios", MAX_AUDIOS),
                             *part("videos", MAX_VIDEOS), *part("video_audios", MAX_VIDEOS),
                             str(bundle.get("validation") or ""), str(bundle.get("usage_stats") or ""),
                             str(bundle.get("debug_request") or ""), str(bundle.get("raw_response") or ""))


class DirectorChatSimple(DirectorChat):
    """The same chat for any workflow: no SimpleH3Chain, no Clip Bin. Auto writes the clips one per run without
    seeing them; every prompt is its own shot."""
    NODE_ID = "DirectorChatSimple"
    BIN = False
    DISPLAY_NAME = "Director Chat (Simple)"
    DESCRIPTION = ("Director Chat for any workflow, without SimpleH3Chain: pauses the workflow and opens a chat with the "
                   "LLM inside the node, with its own reference pictures, audio and videos and saved chats. Press Use "
                   "on a prompt and the workflow goes on. Auto writes the next clip of the story after each run "
                   "(it does not see the clips).")


# ComfyUI caches each node's schema facts (return types, names, ...) on the class the first time it reads them; a
# subclass would inherit DirectorChat's cache and be validated with the full node's outputs. Give Simple its own.
for _base in io.ComfyNode.__mro__:
    for _name, _value in list(vars(_base).items()):
        if _name.startswith("_") and _name[1:2].isupper() and _value is None:
            setattr(DirectorChatSimple, _name, None)


def _register_routes():
    try:
        from aiohttp import web
        from server import PromptServer
        routes = PromptServer.instance.routes
    except Exception:  # noqa: BLE001 - imported outside ComfyUI (tests)
        return
    clear_attachments()  # a new ComfyUI session: no attachments or clip frames from the last one
    empty_trash()  # and no pictures deleted in the last one

    @routes.post("/directorchat/action")
    async def _action(request):
        try:
            data = await request.json()
        except Exception:  # noqa: BLE001
            return web.json_response({"ok": False, "error": "bad request"}, status=400)
        settings = {}
        if data.get("system") is not None or data.get("system_preset") is not None:
            settings["system"] = resolve_system(data.get("system_preset"), data.get("system"),
                                                data.get("director_craft") is True)
        if data.get("reasoning") is not None:
            settings["reasoning"] = bool(data["reasoning"])
        if data.get("send_video") is not None:
            settings["video"] = bool(data["send_video"])
        if data.get("saver") is not None:
            settings["saver"] = bool(data["saver"])
        try:
            settings["max_tokens"] = max(256, min(16000, int(data["max_tokens"])))
        except (KeyError, TypeError, ValueError):
            pass
        if isinstance(data.get("references"), list):
            settings["references"] = data["references"]
        if isinstance(data.get("audio_refs"), list):
            settings["audios"] = data["audio_refs"]
        if isinstance(data.get("video_refs"), list):
            settings["videos"] = data["video_refs"]
        if data.get("continue") is not None:
            settings["continue"] = bool(data["continue"])
        if isinstance(data.get("script"), dict):
            settings["script"] = data["script"]
        if data.get("clip") is not None:
            settings["clip"] = data["clip"]
        if data.get("mode") in MODE_NOTES:
            settings["mode"] = data["mode"]
        auto = data.get("auto")
        if isinstance(auto, dict):
            try:
                total = max(1, min(AUTO_MAX, int(auto.get("total"))))
                review = bool(auto.get("review"))
                settings["auto"] = {"step": max(1, min(total + (1 if review else 0), int(auto.get("step")))),
                                    "total": total,
                                    "review": review, "fresh": bool(auto.get("fresh")),
                                    "opening": bool(auto.get("opening")),
                                    "retry": max(0, min(REVIEW_RETRIES + 1, int(auto.get("retry") or 0))),
                                    "bin": str(auto.get("bin") or ""), "clip": os.path.basename(str(auto.get("clip") or ""))}
            except (TypeError, ValueError):
                pass
        error = post_action(data.get("node"), data.get("action"), data.get("text", ""), settings,
                            data.get("images") if isinstance(data.get("images"), list) else None,
                            data.get("frames"))
        return web.json_response({"ok": not error, "error": error})

    @routes.post("/directorchat/clip_frames")
    async def _clip_frames(request):
        try:
            data = await request.json()
            path = newest_bin_clip(data.get("bin_name"))
            if not path:
                return web.json_response({"ok": False, "error": "the Clip Bin has no clip yet"})
            import asyncio
            import folder_paths
            folder = os.path.join(folder_paths.get_input_directory(), ATTACH_FOLDER)
            fractions = REVIEW_CLIP_FRACTIONS if data.get("review") else FRAME_FRACTIONS
            loop = asyncio.get_running_loop()
            names, times = await loop.run_in_executor(None, clip_frames, path, folder, fractions)
            video, video_error = None, None
            if data.get("video"):  # Settings: send video. Frames are made too: the fallback if the LLM refuses it
                try:
                    video = await loop.run_in_executor(None, clip_video, path, folder)
                except Exception as error:  # noqa: BLE001
                    video_error = f"{type(error).__name__}: {error}"[:200]
        except Exception as error:  # noqa: BLE001
            return web.json_response({"ok": False, "error": f"{type(error).__name__}: {error}"})
        return web.json_response({"ok": True, "clip": os.path.basename(path), "times": times, "video": video,
                                  "video_error": video_error,
                                  "images": [{"name": name, "subfolder": ATTACH_FOLDER} for name in names]})

    @routes.get("/directorchat/system_preset")
    async def _system_preset(request):
        text = load_system_preset(request.query.get("name", ""))
        return web.json_response({"ok": text is not None, "text": text or ""})

    @routes.get("/directorchat/system_presets")
    async def _system_presets(request):
        # the selector's names, and the token size of the guides that come after the system prompt
        return web.json_response({"names": list_system_presets(),
                                  "craft_tokens": estimate_tokens(load_craft())})

    @routes.post("/directorchat/system_preset_save")
    async def _system_preset_save(request):
        data = await request.json()
        try:
            name = save_own_system(data.get("name"), data.get("text"))
        except (ValueError, OSError) as error:
            return web.json_response({"ok": False, "error": str(error)})
        return web.json_response({"ok": True, "name": name, "names": list_system_presets()})

    @routes.post("/directorchat/system_preset_delete")
    async def _system_preset_delete(request):
        data = await request.json()
        try:
            delete_own_system(data.get("name"))
        except (ValueError, OSError) as error:
            return web.json_response({"ok": False, "error": str(error)})
        return web.json_response({"ok": True, "names": list_system_presets()})

    @routes.post("/directorchat/kept")
    async def _kept(request):
        """Keep this chat's images: keep (copy out of the startup-cleared folder), drop (chats deleted), data (for
        an export), restore (from an import)."""
        try:
            data = await request.json()
            root = _input_root()
            action = data.get("action")
            if action == "keep":
                return web.json_response({"ok": True, "kept": keep_images(data.get("chat_id"), data.get("names"), root)})
            if action == "drop":
                return web.json_response({"ok": True, "removed": drop_kept(data.get("chat_ids"), root)})
            if action == "data":
                return web.json_response({"ok": True, "images": kept_data(data.get("items"), root)})
            if action == "restore":
                return web.json_response({"ok": True, "kept": restore_kept(data.get("chat_id"), data.get("images"), root)})
            return web.json_response({"ok": False, "error": "unknown action"})
        except Exception as error:  # noqa: BLE001
            return web.json_response({"ok": False, "error": str(error)})

    @routes.post("/directorchat/ollama_models")
    async def _ollama_models(request):
        """The models installed on the Ollama server of a Director Chat — Ollama node, for its 🔄 button."""
        try:
            from . import llm_providers as providers
            data = await request.json()
            import asyncio
            models = await asyncio.get_running_loop().run_in_executor(
                None, providers.ollama_models, str(data.get("server_url") or ""), str(data.get("api_key") or ""))
            return web.json_response({"ok": True, "models": models})
        except Exception as error:  # noqa: BLE001
            return web.json_response({"ok": False, "error": str(error), "models": []})

    @routes.get("/directorchat/inputs")
    async def _inputs(request):
        try:
            return web.json_response({"ok": True, "images": list_inputs()})
        except Exception as error:  # noqa: BLE001
            return web.json_response({"ok": False, "error": str(error), "images": []})

    @routes.get("/directorchat/browse")
    async def _browse(request):
        try:
            data = browse_input(request.query.get("folder", ""), request.query.get("q", ""),
                                kind=request.query.get("kind", "picture"))
            return web.json_response(dict(data, ok=True))
        except Exception as error:  # noqa: BLE001
            return web.json_response({"ok": False, "error": str(error)})

    @routes.get("/directorchat/video_info")
    async def _video_info(request):
        try:
            path = input_path(request.query.get("path", ""))
            if os.path.splitext(path)[1].lower() not in VIDEO_EXT or not os.path.isfile(path):
                raise FileNotFoundError("not a video file in input")
            info = video_info(path)
            if not info:
                raise ValueError("the video cannot be read")
            return web.json_response(dict(info, ok=True))
        except Exception as error:  # noqa: BLE001
            return web.json_response({"ok": False, "error": str(error)})

    @routes.post("/directorchat/video_to_sample")
    async def _video_to_sample(request):
        try:
            data = await request.json()
            refs = clean_videos([data.get("video")])
            if not refs:
                raise ValueError("not a video of ComfyUI/input")
            import asyncio
            item = await asyncio.get_running_loop().run_in_executor(None, video_to_sample, refs[0])
            return web.json_response({"ok": True, "audio": item})
        except Exception as error:  # noqa: BLE001
            return web.json_response({"ok": False, "error": f"{type(error).__name__}: {error}"})

    @routes.get("/directorchat/audio_info")
    async def _audio_info(request):
        try:
            path = input_path(request.query.get("path", ""))
            if os.path.splitext(path)[1].lower() not in AUDIO_EXT or not os.path.isfile(path):
                raise FileNotFoundError("not an audio file in input")
            return web.json_response({"ok": True, "seconds": audio_seconds(path)})
        except Exception as error:  # noqa: BLE001
            return web.json_response({"ok": False, "error": str(error)})

    @routes.post("/directorchat/input_folder")
    async def _input_folder(request):
        try:
            data = await request.json()
            return web.json_response({"ok": True, "folder": make_input_folder(data.get("folder"), data.get("name"))})
        except Exception as error:  # noqa: BLE001
            return web.json_response({"ok": False, "error": str(error)})

    @routes.post("/directorchat/input_trash")
    async def _input_trash(request):
        try:
            data = await request.json()
            return web.json_response(dict(trash_input(data.get("path")), ok=True))
        except Exception as error:  # noqa: BLE001
            return web.json_response({"ok": False, "error": f"{type(error).__name__}: {error}"})

    @routes.get("/directorchat/state")
    async def _get_state(request):
        return web.json_response(session_state(request.query.get("node", "")))


_register_routes()
