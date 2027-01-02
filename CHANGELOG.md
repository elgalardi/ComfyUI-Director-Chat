# Changelog

## 1.5.2 (2027-01-02)

- **Chat button**: the chat stays a conversation (questions, the plan, opinions)
  even when the idea already looks complete; the prompt comes with the Prompt
  button or an explicit "do it".
- **Director's Craft**: the seconds given are each clip's length, not the
  story's; a story with several turns spreads over several clips.
- **Export**: with a preset chosen, the exported chat carries that preset's text,
  not the User text left in the hidden field.

## 1.5.1 (2027-01-01)

- **Director's Craft**: "fill the time" now says that one sustained, readable
  action also fills it, so the director does not stack extra events.

## 1.5.0 (2027-01-01)

- **New system prompt H3 Ref2VA Direct (compact)**: the short three-field
  format with the reference labels, in less than half the words, written as
  directing principles; the director makes the choices the user leaves open.
- **Direction Controls**: new **Creativity** control (literal, faithful,
  inventive, wild), added last so saved workflows keep their values; the visual
  look is now asked as a few concrete traits over the whole frame.
- **Clip length**: the LLM is told the clip's real length, on SimpleH3Chain's
  frame lengths (39, 90, 141, 192...), with no 15 s cap; the same in the panel
  and the rewriter.
- **Fixes**: one prompt split by the model into several list entries at its
  sections (`overall_soundscape:`...) is joined back into one card; an answer
  cut off by the token limit is retried instead of kept as a prompt; Max tokens
  applies from the next message; a video error falls back to frames only when
  the model refuses video (timeouts, balance or server errors are shown as
  they are); with local models the chat turns keep the Direction Controls.
- **Video system prompts**: clips open and end in the middle of a movement
  (no held pose, no slowdown). **Director's Craft**: "find the film in the
  idea".
- Tests updated (Windows UTF-8, current inputs).

## 1.4.0 (2026-12-30)

- **Director Chat — Direction Controls** and the chat's `direction` input: the
  old director's controls (genre, situation, motion, look, shots, dialogue,
  outfit, wardrobe, hair & makeup, place, body, era) as one short line each
  after the system prompt. Shots: continuous take or light / medium / heavy cuts.
- **New system prompt H3 Ref2VA Compact (hybrid)**: the compact I2V/T2V format
  with the reference labels cited inline, for the Ref2VA node.
- **Video system prompts** made shorter and general: staging before framing,
  faces, one action per shot, continuity of changes and chained clips; the
  180-degree rule (people keep their side of the frame across cuts); no times
  inside a shot (a time reads as a cut).
- **Director's Craft** rebuilt around "the scene is one world": why before how,
  fill the time, two lines per ten seconds; about half the length.
- Prompt list: chat lines a model puts beside a real H3 prompt are dropped.

## 1.3.0 (2026-12-24)

- **Video system prompts (Ref2VA, I2V, T2V)**: new rules for chained clips
  (open on the first new movement, never on words about continuing; outfits
  named every clip; light wording repeated, never stacked; quiet first and last
  second), changes inside a clip restated in every later shot, a drift from the
  references treated as a failure to restore (never adopted), eyelines between
  people instead of the lens, who/where/what restated per shot, step-by-step
  impacts, group timing, positive wording, faces large enough for identity and
  speech, look left to post. Ref2VA: subjects numbered people first, task types
  in one bracket, chained clips are not `[video continuation]`.
- **Director Chat — H3 Ref2VA Rewriter 9B (Local)** (experimental): LightX2V's
  Ref2VA prompt rewriter as an LLM, alone or rewriting another director's prompts.
- Director's Craft: silent listeners written positively.

## 1.2.0 (2026-12-17)

- **Keep this chat's images** (Settings, per chat, off by default): attachments
  and clip frames go to `input/director_chat_kept/<chat>` (JPEG, 1024 px) instead of
  being deleted when ComfyUI starts. Deleting the chat deletes them; the export
  carries them and the import restores them. The workflow keeps only their names.

## 1.1.0 (2026-12-16)

- Director Chat — Ollama: **🔄 Ollama models** lists the models installed on
  the server (`/api/tags`) and writes the one you pick into `model`; 👁 marks
  the models that read images. The field stays text, so saved workflows and
  remote servers work as before. Thanks to Gruetzi579 for the idea (#1).
- The Ollama node no longer starts with a model filled in: pick one from the
  list or type its tag. Saved workflows keep theirs.

## 1.0.0 (2026-12-16)

- First release on its own: the chat of ComfyUI-VisionPromptAssistant 4.0,
  renamed Director Chat, with its LLM providers and a prompt preview node.
  Node names, web routes and the attachment folder changed so both packs can
  be installed together; old workflows open with the new nodes automatically.
- Everything the chat had: 💬 Chat / ✦ Prompt / 🎞 Continue, Auto with Review,
  Director's Craft, the clip sent as video, the input browser,
  export/import and the H3 system prompts.
- Audio samples: three slots under the pictures for voices and sounds, chosen
  from ComfyUI/input with the same browser (audio files, their length, ▶ to
  listen), labelled for the LLM and cut to the part that is used. The LLM is
  told them as `<Audio 1…3>`; outputs `audio_1…audio_3` go to `ref_audio` of
  MiniMax H3 Reference to Video.
- Reference videos: two slots (browser with length and hover preview, label,
  cut up to 15 s with a player for the part, its sound on or off, →🔉 to
  take the sound to an Audio slot). The LLM sees 6 frames of each; outputs
  `video_1/2` (24 fps, 768 short edge) and `video_audio_1/2` go to Ref2VA.
  The audio samples' `<Audio N>` follow the videos' sounds, as in H3.
- No adult guide in the node: adult content, if wanted, goes in your own
  system prompt (💾 saves it).
- Continue knows the join: with SimpleH3Chain's masked context the first
  ~1.6 s of a continued clip repeat the previous one and are cut away; the
  chat reads it from the workflow and tells the LLM to open on that moment
  and fit the new action in the rest (shown on the 🎞 Continue tooltip).
- Image viewer: 🔍 on references and the browser, click on chat thumbnails.
- ✎ renames a chat: the name shows in Previous chats, goes with exports and
  imports, and names the exported file.
- System tab: 💾 saves your system prompt as ★ name (in ComfyUI/user, safe
  from updates), 🗑 deletes it; a token counter shows the system prompt and
  what goes with every message with the guides. Exported chats carry a ★
  prompt's text.
- Loose section names in a prompt (" detailed_description:", "Detailed
  description:") are written exactly; scraps a model leaves beside a real
  prompt ("reply_debug_placeholder") no longer show as cards.
- Fix: Auto turns now get the 4000-token room too (they carry no mode). An
  answer cut off by its limit (or a thinking model that spent it all
  thinking) is asked once more with more room, without stopping the run.
- An Auto plan the LLM writes both in its reply and in the prompt shows once.
  A new stage (🧹) reminds the LLM that the references still define the
  characters.
- Models that refuse an optional parameter (temperature, seed... on some
  reasoning models) get the request again without it, remembered for the
  session, instead of failing (API and OpenRouter).
- Fix: field names some models leave in the prompts list ("reply", "prompts")
  no longer show as prompt cards; an object instead of a list is read too.
- Fix: prompts left out by 🧹 or the saver mode are listed in a node note on
  the next message, not inside the LLM's own reply (the model copied that
  shape and stopped filling the prompt card). Prompt, Continue and Auto turns
  get at least 4000 tokens of room; an answer cut off by Max tokens says so.
- 🧹 Close stage: earlier prompts reach the LLM as one line each, the
  conversation stays as context and a new stage begins. Saver mode (Settings)
  does it automatically (last 2 replies in full), sends a clip's frames once
  and 3 frames per reference video. Prompt caching marks for Claude and
  Gemini; the usage line shows cached tokens.
- Director Chat (Simple) is now the full chat for any workflow, without
  SimpleH3Chain: its own references, saved chats and Auto (the next clip is
  written when each run ends, without seeing it). No Continue, Review or Clip
  Bin; outputs edit_prompt and references.
- Auto: 'Clip N:' plan lines the LLM leaves at the end of the prompt move to
  its reply (the prompt stays clean and the run still follows the plan).
- A prompt the LLM writes inside its reply (small local models do) becomes a
  prompt card with Use, in any mode.
- Local LLMs (Ollama, CLIP, Qwen local) get a short director brief in 💬 Chat;
  the full format rules come with ✦ Prompt and 🎞 Continuar.
- Under each reply: whether the LLM reasoned, tokens sent → received and the
  cost when the provider reports it (OpenRouter does; Venice and others show
  tokens).
- Prompt length follows the clip: about 35 words of description per second
  (about 200 for 5 s, 350 for 10 s, 500 for 15 s), fewer events in short clips.
- Director's Craft: every movement says its direction on screen (toward or
  away from the camera, left or right); no "they talk" without the exact
  words (silence is written); voice samples are used for the characters who
  speak; lines carry their language tag and the local speech; one turn of the
  story per clip.
- 💬 Chat keeps a prompt the LLM writes when you ask for it in words; ✦ Prompt
  and 🎞 Continuar write without asking for confirmation.
- OpenRouter models that require reasoning (e.g. Claude Opus 5.5) get it at
  low effort instead of failing.
- Fewer outputs: Director Chat gives `edit_prompt`, `continuous_scene_count`,
  `continue` and `references` (one cable); the new node **Director Chat —
  References** opens it into the pictures, audio, videos, the videos' sounds
  and the diagnostics.
- Auto spreads the idea over the clips: its first turn splits it into one
  part per clip ("Clip 1: …" lines at the end of the reply, shown in the chat),
  writes only Clip 1, and every later turn is reminded of the split and of
  which part comes next (a redo keeps the same part).
- ✦ Prompt (and Auto started with it) is a fresh start: the LLM is told that
  states left by earlier stories of the same chat (clothes, wet skin,
  positions, place, props) do not carry over unless asked; later Auto turns
  follow the request that started that Auto run.
- Pictures, audio and videos each fold away on their own (▾ Imágenes · Audios · Videos, with their count); the slots go in that order.
- Local Qwen provider: its CLIP loader now lives in the providers module (it
  was lost when the old directors were removed).
- A new chat starts on the H3 Ref2VA system prompt with Director's Craft off.
- `example_workflows/`: MiniMax H3 R2V, I2V and T2V with Director Chat (Simple), from
  the official templates without subgraphs; they show up in ComfyUI's Templates.
