# Director Chat

> **Note:** I'm not a professional developer. I built this for my own MiniMax H3
> workflow, so it may have bugs or rough edges. If something breaks, please
> open an issue with your workflow and the console error, and I'll do my best
> to fix it.

A chat with an LLM inside a ComfyUI node that writes and directs prompts. The
workflow pauses at the chat: talk the idea through, ask for prompts, and press
**Use** on the card you want. Only that prompt goes on, and the workflow
continues.

It is made first for **MiniMax H3** video: ready-made system prompts for H3
Ref2VA, I2V, T2V and Image, reference pictures sized for H3, and with
[ComfyUI-SimpleH3Chain](https://github.com/elgalardi/ComfyUI-SimpleH3Chain)
(Clip Bin, Previous Clip) it continues clips, runs whole sequences on its own
and reviews them. With your own system prompt it directs prompts for any other
model.

Works with any LLM: OpenRouter, any OpenAI-compatible API, Ollama, a local Qwen
or an LLM loaded from a CLIP.

## Nodes

All in the **Director Chat** category.

- **Director Chat**: the chat, described below.
- **Director Chat (Simple)**: the same chat (references, saved chats, Auto)
  for any workflow, without ComfyUI-SimpleH3Chain: no Clip Bin, no 🎞
  Continue or Review. Outputs `edit_prompt` and `references`. With Auto, the
  chat writes the next clip of the story when each run ends; it does not see
  the clips, so each one is its own shot.
- **LLM providers**: give the chat its `LLMMODEL`.
  - `Director Chat — OpenRouter`: API key in the node or `OPENROUTER_API_KEY`.
  - `Director Chat — LLM (API)`: any OpenAI-compatible chat-completions API.
  - `Director Chat — Ollama (Local)`: a local Ollama vision model. Press
    **🔄 Ollama models** to pick one of the models installed on the server
    (👁 marks the ones that read images); the `model` field stays text, so
    you can also type a tag by hand.
  - `Director Chat — Qwen3-VL (Local ComfyUI)`: a local Qwen LLM.
  - `Director Chat — LLM from CLIP (Local)`: a CLIP from any Load CLIP node
    used as an LLM; it writes plain text and prompts are marked
    `[PROMPT]…[/PROMPT]`.
  - `Director Chat — H3 Ref2VA Rewriter 9B (Local)` (experimental): LightX2V's
    Qwen3.5-9B Ref2VA prompt rewriter, run in ComfyUI on your `qwen3.5_9b`
    text encoder with the rewriter as a LoRA
    ([nynxz/Qwen3.5-9B](https://huggingface.co/nynxz/Qwen3.5-9B): the
    `minimax-h3-prompt-rewriter-9b-ref2va` LoRA, optionally the HauhauCS
    uncensored one) in `models/loras`. Connect the Load CLIP that H3 uses,
    before Plato's Key. **director off**: the rewriter writes the prompt from
    your message and reference pictures (it cannot chat). **director on**: the
    LLM connected to `director_llm` chats as usual and the rewriter rewrites
    each of its prompts; the reply shows the director's original. The first
    run downloads MiniMax's official Ref2VA guide (its system prompt).
- **Director Chat — Prompt Preview**: shows a prompt without saving it and
  passes it on.
- **Director Chat — Direction Controls**: creativity (literal, faithful,
  inventive, wild), genre, situation, motion style,
  visual look, shots (continuous take, or light 1-2 / medium 2-4 / heavy 4-6
  shots per clip), dialogue language and density, outfit style, wardrobe,
  hair & makeup, environment, body and era. Connect its `direction` to the
  chat's `direction` input: each choice is one short line after the system
  prompt for every message; `none` sends nothing. Changes apply from the next
  run.

Keys belong in the provider node or the environment, never in a shared
workflow. External providers can charge for use.

**What is specific to MiniMax H3**: the H3 system prompts, the
`picture_1…picture_9` outputs (sized for H3 Reference to Video) and everything
that uses the Clip Bin of ComfyUI-SimpleH3Chain (🎞 Continue, Auto, Review, the
clip sent as video, the prompts kept with each clip), which shows only when
that pack is installed. Everything else works with any model.

### Continuity: Director Chat + SimpleH3Chain

The continuity workflows (clips that carry on one another, 🎞 Continue, Auto
and Review) run on
[ComfyUI-SimpleH3Chain](https://github.com/elgalardi/ComfyUI-SimpleH3Chain);
its `example_workflows` have them ready (Ref2VA, I2V and T2V, one pass). The
single-clip workflows in this pack's `example_workflows` need only Director
Chat. The example workflows use the core node Model Attention Backend: they need a recent ComfyUI (0.38 or newer).

What the Clip Bin does for the chat:

- Every finished clip goes to the **Clip Bin**, which keeps it with the
  chat prompt that made it.
- On 🎞 Continue (and each Auto turn) the chat takes the **newest clip of the
  Bin** and sends the LLM still frames of it: four moments across the clip
  and its last frame, each a separate picture with its time (Review uses 8
  moments and the last frame). With *Send the clip as video* on, the clip
  itself goes too. These frames are only for the LLM, so it keeps the same
  people, outfits, place, light and look; they never go to H3 as references.
- The LLM writes the next prompt, and on the H3 side Simple H3 Previous Clip
  carries on that same clip (its saved latent), so the join is seamless. A
  continued clip loses its first ~1.6 s, which overlap the previous one; the
  chat tells the LLM.

## Director Chat

Three tabs:

- **Chat**: the conversation and nine reference slots.
  A slot opens a browser of ComfyUI/input: enter and leave folders, create
  one (＋ Folder), upload pictures into the open folder (or drop them there),
  search in it and below, and click a picture to use it; it reopens in the last
  folder. 🗑 on a picture or a folder (asks first) moves it to
  `input/_papelera`, emptied when ComfyUI starts, and empties the slots that
  used it. Drop a file on a slot, drag slots to reorder, ✎ to label one for the
  LLM; ✕ only takes it out of the chat, the file stays. The LLM
  sees the slots as `<Picture N>` on every message and is told which picture
  is new. Outputs `picture_1…picture_9` give the same pictures resized for
  MiniMax H3 Reference to Video; empty slots give nothing.
  Under them, two **reference videos** (🎬 1–2) for motion, choreography,
  camera or a scene, picked with the same browser (videos with their length,
  hover to play, 🔍 to watch). ✎ labels one, ✂ chooses the part that is used
  (up to 15 s, ▶ plays just that part), 🔊 says whether its sound goes with
  it, →🔉 saves the sound of that part as a .wav next to the video and puts it
  in an Audio slot (the video then stops carrying it). The LLM sees 6 frames
  of each with their time. Outputs `video_1`, `video_2` (the part, 24 fps,
  768 short edge as MiniMax H3 sizes it) and `video_audio_1`, `video_audio_2`
  go to `ref_video` and `ref_video_audio` of Reference to Video. MiniMax H3
  numbers the videos' sounds first: with a video's sound on, it is
  `<Audio 1>` and the samples follow (the slots show their real number).
  Then three **audio samples** (🔊 1–3) for voices and sounds, picked
  with the same browser (it then lists audio files with their length, ▶ to
  listen). ✎ labels one for the LLM (*Ana's voice*, *rain*), ✂ chooses the
  part that is used (start and length, ▶ to hear it), ✕ takes it out. The LLM
  cannot hear them: it is told each one's label and length as `<Audio N>`.
  Outputs `audio_1…audio_3` give the cut parts: connect them to `ref_audio`
  of MiniMax H3 Reference to Video (Ref2VA only; it takes 3 at most).
- **System**: the system prompt.
- **Settings**: every switch, each with a line saying what it does:
  Director's Craft, send the clip as video, reasoning, wait for
  the chat and max tokens.

> **Tip: stop before you change anything.** While the chat waits for you,
> its workflow run is already going, with the values it had when it started.
> To change or add pictures, videos or audio, or any setting of the workflow
> (resolution, seconds per scene, LoRAs…), press **Stop** first, make the
> changes, and send again so a new run starts with them; for references, make
> sure the chat received them (ask it what it sees now) before you go on.
> Otherwise the clip you are about to make still uses the old values.

### System prompts

`system_preset` picks the system prompt (a new chat starts on H3 Ref2VA):

- **User**: your own text. The chat starts with an empty system prompt; the
  one you paste decides what it is for and how its prompts are built.
- Ready-made prompts from `system_prompts/`, written from MiniMax's official
  H3 prompt guide: H3 Ref2VA (reference to video), H3 Ref2VA Compact
  (hybrid: the short three-field I2V/T2V format with `<Picture N>`,
  `<Audio N>` and `<Video N>` cited where they are used, for the Ref2VA node),
  H3 Ref2VA Direct (compact) (the same short format in less than half the
  words, written as general directing principles that leave the open choices
  to the director), H3 I2V (image to video, also first/last frame), H3 T2V (text to video) and
  H3 Image (text to image and edits). They are shown read-only. Drop a `.txt` in that folder and it
  becomes another choice.
- **Your saved prompts (★)**: press 💾 next to the selector, give a name, and
  the text is saved as `★ name`, ready in any workflow. They live in
  `ComfyUI/user/director_chat/system_prompts/`, so updating the node never
  deletes them. Edit one and press 💾 again to replace it (or give a new name
  for a copy); saving from a ready-made prompt makes one of yours. 🗑 deletes
  it (a second click confirms) and leaves its text in User. A chat you export
  with a ★ prompt carries its text, and comes in as User where it is missing.

Under the text, the size of the system prompt in tokens, and what really goes
with every message once Director's Craft is added (an
estimate, ±10%; the exact count is in the grey line under each reply).

**Director's Craft** (Settings tab, off by default) adds a storytelling and
directing manual after the system prompt for video. It is built around one
idea: every clip lives in a small world where everything belongs (why the
camera is there, who else is around, what happened just before, why people act
and dress as they do), and the reason something happens matters more than how
it looks. It grows a short idea into a story sized to clips and gives the plan
first; inside each clip every second has something concrete happening; about
two short lines per ten seconds; intimate scenes and short repairs. Format,
continuity and framing rules stay in the system prompts.
It is left out with the H3 Image preset. It lives in `director_craft.txt`;
edit it to make it yours.

The node only adds how the chat works. Connect **Seconds per Scene** for
video and the LLM is told the scene length: the real length of the clip, on the
same frame lengths SimpleH3Chain makes (7 s is told as 8.00 s, 192 frames).

### Three ways to send

- **💬 Chat** (Enter): just talk. The LLM answers in words and writes no
  prompt unless you ask for it in words ("do it", "give me the prompt");
  a prompt it writes is always kept.
- Under each reply a small line says whether the LLM reasoned, the tokens
  sent → received and, when the provider reports it (OpenRouter), the cost
  (see Tokens and cost).
- **✦ Prompt** (Ctrl+Enter): asks for a prompt of a new scene.
- **🎞 Continue** (shown when SimpleH3Chain is installed): asks for the next
  clip's prompt, carrying on the newest Clip Bin clip without a cut. It sends
  your message with frames of that clip, for the LLM only: four moments
  across it and its last frame, each its own picture with its time, so it
  keeps identities, outfits, place, light and look. The Clip Bin folder is
  read from the workflow's Simple H3 Previous Clip or Clip Bin node.
- **A continued clip is shorter than its seconds.** With SimpleH3Chain's
  masked context (masked_av, its default) the first 39 frames (~1.6 s) of a
  continued clip repeat the end of the previous one for a seamless join and
  are cut away: 10 s gives ~8.5 s of new video. The chat reads the Context
  node of the workflow and tells the LLM, so it opens on the previous clip's
  last moment and puts the new action and dialogue in the part that stays
  (hover 🎞 Continue to see the numbers). A new scene (Use) keeps its whole
  length.

### Using prompts

- Each prompt card has **Use** (a new scene) and **Continue**. Continue turns
  on the `continue` output: with Simple H3 Previous Clip the run continues from
  the newest clip of the Clip Bin. On the next message the LLM is told whether
  the last prompt was used as a new scene or continued.
- Sending or **Use** while nothing runs queues the workflow.
- With `wait_for_chat` off, the last chosen prompt goes on without waiting
  (for queuing several runs).
- **Stop** or ComfyUI's Cancel ends a waiting chat.

**Send the clip as video** (Settings, off by default): 🎞 Continue and the
Auto review also send the clip itself, 480p with its sound, to LLMs that take
video through OpenRouter or an OpenAI-compatible API (Gemini, for one). The
LLM then sees motion, timing, lip-sync and who is speaking, which still frames
cannot show. If the LLM refuses it, the frames are used and it says so once.
Ollama and local LLMs always get the frames.

### Auto

The number under 🎞 Continue (0 = off) makes the chat write N clips alone:

- **✦ Prompt with Auto N**: the first clip opens the story as a new scene
  (no clip needed in the Bin); the other N-1 carry it on.
- **🎞 Continue with Auto N**: all N clips carry on the newest Bin clip.

Each turn it looks at the clip before (its frames), writes one prompt that
carries on without a cut toward what you asked in the chat (the last one
closes the story), sends it and, when the run ends, starts the next run.

Anything you type while it runs goes into the next turn. It stops after N
clips, with Stop, when the workflow fails or is cancelled, when no new clip
reaches the Bin, or when the LLM writes no prompt.

**Review** (the box under Auto) makes each turn check the newest clip first,
on 8 moments and its last frame (9 separate pictures), for clear failures only: anatomy
(hands, faces, bodies), the asked action not happening, a person's identity
or outfit changing, broken video. The LLM starts its answer with
`REVIEW: OK`, `REVIEW: REDO - <what is wrong>` or `REVIEW: STOP - <why>`:

- OK: it writes the next prompt as usual.
- REDO: the clip is moved to the Bin's `rejected` folder (with a .txt of the
  problem and its prompt) and made again with a corrected prompt, from the
  clip before it. Up to 2 corrected takes per clip; then it stops.
- STOP: it cannot be fixed; the auto mode stops and says why.

After the last clip one more turn checks it. The LLM sees still frames, not
motion or sound, and with a fixed seed a corrected take can fail the same
way: keep the seed on randomize.

### Attachments

Attach images to a message (📎, Ctrl+V, or drop on the chat) to show the LLM
a result or an error. They are sent as `<Attachment N>`, never as reference
pictures, and the LLM sees the images of the last 3 messages that have any.
Attachments and clip frames live in `input/director_chat` and are deleted each time
ComfyUI starts.

**Keep this chat's images** (Settings, per chat, off by default) keeps a
conversation whole: its attachments and clip frames are copied to
`input/director_chat_kept/<chat>` (JPEG, 1024 px), where they stay until you delete
the chat, and its export (⤓) carries them inside, so it opens complete on
another computer. Only their names go into the workflow. It works from the
moment you switch it on: images already deleted do not come back.

### Chats

The conversation is saved with the workflow. New chat keeps the current one
under Previous chats (up to 20). 🗑 lists them so you tick the ones to delete.
**✎** renames the open chat (empty = its first words); the name stays with it
in Previous chats, in exports and imports, and names the exported file.

**⤓ Export** saves the chat to a `.json` file: the conversation, the prompts
actually sent on (Use, Continue and Auto) in order, the system prompt and the
reference pictures, videos and audio (by their file name in ComfyUI/input). **⤒ Import** loads
it again in any workflow; the chat that was open goes to Previous chats.

With SimpleH3Chain's Clip Bin, each clip keeps the chat prompt that made it
(shown on its card), and a final saves the prompts of its clips, in order, in
`<final>.prompts.txt` next to the video.

### LLM answers

Reasoning (Settings, off by default) lets the LLM think first, with at least 8000
tokens of room. API and Ollama providers answer in JSON; H3 LLM from CLIP
answers in plain text.

### Tokens and cost

Under each reply a small grey line tells you what that answer cost, for any
provider:

```
🧠 reasoned · 1,850 tokens · 24,300 → 4,100 tokens · $0.061
no reasoning · 8,014 → 1,281 tokens
```

- **🧠 reasoned / no reasoning**: whether the LLM thought before answering.
  Some models always think, even with Reasoning off in Settings; this line is
  how you know. The number after it is how many tokens the thinking took.
- **First number (sent)**: everything the node sent to the LLM for this one
  answer: the system prompt, Director's Craft when on, the
  notes about your references, the pictures (each one counts as a few hundred
  tokens) and **the whole conversation so far**. The LLM has no memory of its
  own: it reads the whole chat again every time.
- **Second number (received)**: what the LLM wrote: its reply and the prompt,
  plus the thinking when it reasoned.
- **$**: the price of this answer, shown only when the provider reports it
  (OpenRouter does; Venice and local models show tokens only). Local models
  (Ollama, CLIP, Qwen local) cost nothing.

To keep it cheap:

- **🧹 Close stage** (next to New chat): when one part of the story is done
  (say six scenes in one place) and you change place, characters or
  direction, press it. From then on the LLM gets the earlier prompts as one
  line each instead of rereading them in full, and keeps the conversation
  (your tastes, decisions, characters) as context; it is also told that a new
  stage begins, so it does not carry over the old place, outfits or state. A
  dashed line marks the cut. You still see the old prompts (dimmed, click to
  open) and can Use them. Close as many stages as you like.
- **Saver mode** (Settings): the same, automatically: earlier prompts go as one
  line, only the last 2 replies' prompts in full; a clip's frames go once and
  then only its last frame; reference videos send 3 frames instead of 6.
- **Prompt caching** works on its own: most providers bill the repeated start
  of a request (system prompt, references, earlier messages) much cheaper; the
  node marks it for Claude and Gemini, which need it. The usage line then
  shows how much came from the cache.
- **Start a New chat for each new story.** The sent number grows with every
  message, because the whole chat goes again each time: a long chat can send
  30,000 tokens or more per answer. Your references stay; only the
  conversation starts over.
- **Received tokens cost more**: most providers charge 3 to 5 times more for
  each token the LLM writes than for each one it reads, and thinking counts as
  written. Leave Reasoning off unless the prompts need it.
- **Pictures you no longer need** still go with every message: remove them
  from the references.
- To estimate a price yourself: (sent × input price + received × output
  price) ÷ 1,000,000, with the model's prices per million tokens from its
  provider's page.

### Outputs

Director Chat keeps four: the chosen prompt (`edit_prompt`),
`continuous_scene_count`, `continue` and `references`, one cable with the
pictures, audio and videos. Connect `references` to **Director Chat —
References** and put that node next to the nodes that use them: it opens the
cable into `picture_1…picture_9`, `audio_1…audio_3`, `video_1`, `video_2`,
`video_audio_1`, `video_audio_2` (empty slots give nothing), and the
diagnostics `validation`, `usage_stats`, `debug_request` and `raw_response`
(the conversation as text). The outputs named in the sections above are the
ones of that node. Director Chat (Simple) keeps two: `edit_prompt` and
`references`.

## Install / update

Clone this repository into ComfyUI's `custom_nodes` folder and restart
ComfyUI; update with `git pull`. ComfyUI supplies the Python dependencies.

Coming from ComfyUI-VisionPromptAssistant: Director Chat is its chat on its
own. Workflows made with the old nodes (H3 Prompt Chat, the H3 LLM providers,
Preview Vision Prompt) open with the Director Chat nodes automatically, with
their settings. Both packs can stay installed while you move over.

## Tests

From the ComfyUI folder:

```
python custom_nodes/ComfyUI-Director-Chat/tests/test_prompt_chat.py
```

The other files in `tests/` run the same way.

## Support

If this saves you time, you can buy me a coffee on
[Ko-fi](https://ko-fi.com/davidgalardi). Thank you!

[![ko-fi](https://ko-fi.com/img/githubbutton_sm.svg)](https://ko-fi.com/davidgalardi)
