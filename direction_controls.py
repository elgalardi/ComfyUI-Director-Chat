"""Director Chat — Direction Controls: the old director's controls (genre, situation, motion, look, dialogue, outfit,
wardrobe, hair & makeup, place, body, era, shots) as one node. Each choice becomes one plain sentence that Director
Chat adds after its system prompt; "none" sends nothing, so the director decides from the request."""
from __future__ import annotations

import random

from comfy_api.latest import io

from . import direction_choices as dc

HEADER = "DIRECTION CONTROLS (apply every one of these in every prompt):"


def _usable(values):
    return [v for v in values if "18+" not in str(v) and str(v).lower() not in ("auto", "none")]


GENRES = _usable(dc.GENRES) + [g for g in dc.NEW_GENRES if g not in dc.GENRES]
MOTIONS = _usable(dc.MOTION_STYLES)
LOOKS = _usable(dc.VISUAL_LOOKS)
ERAS = [e for e in dc.ERA_CHOICES if e != "Auto"]
POOLS = {"genre": GENRES, "situation": dc.SITUATIONS, "motion_style": MOTIONS, "visual_look": LOOKS,
         "outfit_style": dc.OUTFIT_STYLES, "era": ERAS}
ERA_WORDS = {"Present day": "the present day", "Medieval": "medieval times", "Renaissance": "the Renaissance",
             "Victorian": "the Victorian era", "Stone Age": "the Stone Age", "Feudal Japan": "feudal Japan"}
DENSITY = {"Sparse": "Only a few short spoken lines in the whole piece.",
           "Balanced": "Each main character speaks once or twice.",
           "Dense": "The characters talk almost all the time."}
KEEP = {"wardrobe": "Clothes: each character wears exactly the outfit of their reference picture; describe it.",
        "hair_makeup": "Hair and makeup: exactly as in each character's reference picture.",
        "environment": "The place: exactly the place shown in the reference picture.",
        "body_proportions": "Body build: exactly as in each character's reference picture."}
NEW = {"wardrobe": "Clothes: new outfits, not the ones in the reference pictures (those show only who the people "
                   "are); describe what each character wears.",
       "hair_makeup": "Hair and makeup: a new look, not the one in the reference pictures; describe it.",
       "environment": "The place: a new setting, not the one in the reference pictures; describe it.",
       "body_proportions": "Body build: may differ from the reference pictures; faces and ages stay the same."}
GARMENTS = "describe each garment by what it is, its cut, fabric and colour, without using the style's name as a label."


def _off(value):
    return str(value or "").strip().lower() in ("", "none", "auto")


def _era(value):
    if value in ERA_WORDS:
        return ERA_WORDS[value]
    return f"the {value}" if value[:1].isdigit() else value


def direction_text(seed=0, **choices):
    """The block for the LLM ('' when every control is none). Random picks are drawn from the seed."""
    c = {k: str(v or "none").strip() for k, v in choices.items()}
    for key, pool in POOLS.items():
        if c.get(key, "").lower() == "random":
            c[key] = random.Random(f"{int(seed or 0)}:{key}").choice(pool)
    lines = []
    if not _off(c.get("genre")):
        lines.append(f"Genre: {c['genre']}. The story, tone and ending are those of this genre.")
    if not _off(c.get("situation")):
        lines.append(f"The story is this situation: {c['situation']}. Everything happens within it.")
    if not _off(c.get("era")):
        lines.append(f"Everything is set in {_era(c['era'])}: clothes, hair, places, objects and technology belong "
                     f"to that time, whatever time the reference pictures show.")
    if not _off(c.get("motion_style")):
        lines.append(f"Movement: {c['motion_style']}. The bodies and the camera move this way throughout.")
    if not _off(c.get("visual_look")):
        lines.append(f"Visual look: {c['visual_look']}. Camera, colour and grade follow it throughout.")
    shots = c.get("shots", "none")
    single_camera = (c.get("visual_look") in dc.SINGLE_CAMERA_LOOKS or c.get("genre") in dc.SINGLE_CAMERA_GENRES
                     or c.get("motion_style") in dc.SINGLE_CAMERA_MOTIONS)
    if shots == "Continuous Take" or (shots == "none" and single_camera):
        lines.append("One continuous take: each clip is a single unbroken shot from the first frame to the last; "
                     "the camera may move, the shot never changes.")
    elif shots == "Cuts":
        lines.append("Cuts: each clip is edited into several shots, each a new angle or moment, with the same "
                     "people, clothes, positions and light across every cut.")
    dialogue = c.get("dialogue", "none")
    if dialogue == "No dialogue":
        lines.append("No dialogue: nobody speaks; the story is told through actions, looks and sound only.")
    elif not _off(dialogue):
        lines.append(f"All spoken lines are in {dialogue}.")
    if dialogue != "No dialogue" and c.get("dialogue_density") in DENSITY:
        lines.append(DENSITY[c["dialogue_density"]])
    for key in ("wardrobe", "hair_makeup", "environment", "body_proportions"):
        value = c.get(key, "none")
        if value == "Keep Reference":
            lines.append(KEEP[key])
        elif value in ("Create New", "Creative Adaptation"):
            lines.append(NEW[key])
    if not _off(c.get("outfit_style")):
        if c.get("wardrobe") == "Keep Reference":
            lines.append(f"Each character's outfit is restyled as {c['outfit_style']}, keeping its colours and "
                         f"fabrics; {GARMENTS}")
        else:
            lines.append(f"Every character wears {c['outfit_style']} clothing; {GARMENTS}")
    if c.get("situation") in dc.ADULT_SITUATIONS:
        lines.append("Every character is a consenting adult (18+).")
    return (HEADER + "\n" + "\n".join("- " + line for line in lines)) if lines else ""


class DirectorChatDirectionControls(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        def combo(id_, name, values, tip, rand=True):
            return io.Combo.Input(id_, display_name=name, default="none", tooltip=tip,
                                  options=["none", *(["Random"] if rand else []), *values])
        keep = ["Keep Reference", "Create New"]
        return io.Schema(
            node_id="DirectorChatDirectionControls",
            display_name="Director Chat — Direction Controls",
            category="Director Chat",
            search_aliases=["direction controls", "genre", "visual look", "motion style"],
            description="Connect to Director Chat's direction input. Each control becomes one sentence after the "
                        "system prompt; none sends nothing. Changes apply from the next run of the workflow. Your "
                        "own words in the chat win.",
            inputs=[
                combo("genre", "Genre", GENRES, "Story, tone and ending of this genre."),
                combo("situation", "Situation", dc.SITUATIONS, "The premise: what is happening and where."),
                combo("motion_style", "Motion Style", MOTIONS, "How the bodies and the camera move."),
                combo("visual_look", "Visual Look", LOOKS, "Camera, film and colour treatment. Fixed-camera looks "
                                                           "(CCTV, webcam...) also mean one continuous take."),
                combo("shots", "Shots", ["Continuous Take", "Cuts"], "One unbroken shot per clip, or cuts with "
                                                                     "continuity.", rand=False),
                combo("dialogue", "Dialogue", dc.DIALOGUE_OPTIONS, "No dialogue, or the language of every line.",
                      rand=False),
                combo("dialogue_density", "Dialogue Density", ["Sparse", "Balanced", "Dense"],
                      "How much they talk. Ignored with No dialogue.", rand=False),
                combo("outfit_style", "Outfit Style", dc.OUTFIT_STYLES, "Clothing style. With Wardrobe Keep "
                      "Reference the reference clothes are restyled to it."),
                combo("wardrobe", "Wardrobe", keep, "The outfit of each reference picture, or new clothes.",
                      rand=False),
                combo("hair_makeup", "Hair & Makeup", keep, "As in the reference pictures, or a new look.",
                      rand=False),
                combo("environment", "Environment", keep, "The place of the reference picture, or a new one.",
                      rand=False),
                combo("body_proportions", "Body Proportions", ["Keep Reference", "Creative Adaptation"],
                      "The body of each reference picture, or changes that keep face and age.", rand=False),
                combo("era", "Era", ERAS, "The period of the story's world (clothes, places, objects)."),
                io.Int.Input("seed", default=0, min=0, max=0xffffffffffffffff, control_after_generate=True,
                             tooltip="Draws the Random choices."),
            ],
            outputs=[io.String.Output("direction")],
        )

    @classmethod
    def execute(cls, seed=0, **choices) -> io.NodeOutput:
        return io.NodeOutput(direction_text(seed=seed, **choices))
