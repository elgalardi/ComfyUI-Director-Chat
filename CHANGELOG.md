# Changelog

## 1.0.0 (unreleased)

- First release on its own: the chat of ComfyUI-VisionPromptAssistant 4.0,
  renamed Director Chat, with its LLM providers and a prompt preview node.
  Node names, web routes and the attachment folder changed so both packs can
  be installed together; old workflows open with the new nodes automatically.
- Everything the chat had: 💬 Chat / ✦ Prompt / 🎞 Continue, Auto with Review,
  Director's Craft, Adult realism, the clip sent as video, the input browser,
  export/import and the H3 system prompts.
- Audio samples: three slots under the pictures for voices and sounds, chosen
  from ComfyUI/input with the same browser (audio files, their length, ▶ to
  listen), labelled for the LLM and cut to the part that is used. The LLM is
  told them as `<Audio 1…3>`; outputs `audio_1…audio_3` go to `ref_audio` of
  MiniMax H3 Reference to Video.
- Image viewer: 🔍 on references and the browser, click on chat thumbnails.
- Local Qwen provider: its CLIP loader now lives in the providers module (it
  was lost when the old directors were removed).
