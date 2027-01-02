"""Offline checks for Director Chat with a fake LLM. Needs ComfyUI on the path (comfy_api); skipped otherwise."""
import tempfile
import importlib
import json
import os
import sys
import threading
import time
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
try:
    _argv, sys.argv = sys.argv[:], ["test", "--cpu"]
    try:
        import comfy.options
        comfy.options.enable_args_parsing()
        import comfy.cli_args  # noqa: F401
    finally:
        sys.argv = _argv
    import comfy_api.latest  # noqa: F401
    sys.path.insert(0, str(ROOT.parent))
    chat = importlib.import_module(ROOT.name + ".prompt_chat")
except Exception as error:  # noqa: BLE001
    chat = None
    REASON = f"ComfyUI not importable: {error}"



def flat(result):
    """The chat's outputs plus what Director Chat — References opens, in the old one-node order."""
    prompt, count, cont, bundle = result
    opened = chat.DirectorChatReferences.execute(references=bundle).result
    pictures, audios, videos = opened[:9], opened[9:12], opened[12:16]
    validation, usage, debug, raw = opened[16:]
    return (prompt, validation, usage, count, debug, raw) + tuple(pictures) + (cont,) + tuple(audios) + tuple(videos)


class FakeLLM:
    def __init__(self, replies):
        self.replies, self.payloads = list(replies), []

    def h3_chat_completion(self, payload):
        self.payloads.append(payload)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return {"choices": [{"message": {"content": reply}}], "usage": {}}


class ClipLLMConnection(FakeLLM):  # same class name as the local CLIP connection: plain-text mode
    pass


@unittest.skipIf(chat is None, "ComfyUI not importable")
class PromptChatTests(unittest.TestCase):
    def test_prompt_split_at_sections_is_joined(self):
        body = "integrated_multimodal_description: [Shot 1] " + "a woman waits by the window " * 10
        out = chat.clean_prompt_list([body, "overall_soundscape: Rain on the glass and a distant train passing.",
                                      "non_diegetic_music: N/A"])
        self.assertEqual(len(out), 1)
        self.assertIn("overall_soundscape: Rain", out[0])
        self.assertTrue(out[0].rstrip().endswith("non_diegetic_music: N/A"))
        whole = body + "\n\noverall_soundscape: Rain.\n\nnon_diegetic_music: N/A"
        self.assertEqual(len(chat.clean_prompt_list([whole, whole])), 2)

    def drive(self, node, actions, state=None, llm=None, settings=None, bin=True):
        result = {}
        settings = settings or {"system": "SYS", "seconds": 10.0}
        if bin:
            settings.setdefault("continuation", True)  # Director Chat with the Clip Bin (Simple has none)

        def worker():
            try:
                result["out"] = chat.run_chat(node, chat._state(json.dumps(state or {})), llm,
                                              settings, [], 500,
                                              poll=0.02)
            except BaseException as error:  # noqa: BLE001
                result["error"] = error
        thread = threading.Thread(target=worker)
        thread.start()
        for action in actions:
            for _ in range(200):
                status = chat.session_state(node)["status"]
                if status == "waiting":
                    break
                time.sleep(0.01)
            self.assertEqual(chat.post_action(node, *action), "")
        thread.join(5)
        self.assertFalse(thread.is_alive())
        return result

    def test_conversation_then_use(self):
        llm = FakeLLM([json.dumps({"reply": "What mood?", "prompts": []}),
                       json.dumps({"reply": "Here it is.", "prompts": ["A rainy neon street at night."]})])
        result = self.drive("7", [("send", "a city at night"), ("send", "moody, write it"),
                                  ("use", "A rainy neon street at night, edited.")], llm=llm)
        prompt, messages, calls = result["out"]
        self.assertEqual(calls, 2)
        self.assertEqual(prompt, "A rainy neon street at night, edited.")
        self.assertEqual([m["role"] for m in messages], ["user", "assistant", "user", "assistant"])
        self.assertEqual(messages[3]["prompts"], ["A rainy neon street at night."])
        second = llm.payloads[1]["messages"]
        self.assertIn("CHAT FORMAT", second[0]["content"])
        self.assertEqual(json.loads(second[2]["content"])["reply"], "What mood?")
        self.assertIn("response_format", llm.payloads[0])
        self.assertEqual(chat.session_state("7")["status"], "idle")

    def test_send_clip_with_auto_writes_and_sends_the_next_prompt(self):
        llm = FakeLLM([json.dumps({"reply": "She turns to him.", "prompts": ["NEXT CLIP", "other"]}),
                       json.dumps({"reply": "No prompt this time.", "prompts": []})])
        settings = {"system": "SYS", "seconds": 10.0}
        result = self.drive("31", [("send", "▶ Auto 1/3", {"auto": {"step": 1, "total": 3}})],
                            llm=llm, settings=settings)
        prompt, messages, calls = result["out"]
        self.assertEqual((prompt, calls), ("NEXT CLIP", 1))  # the first prompt goes on at once
        self.assertTrue(settings["continue"])  # always carries on the newest clip
        self.assertIn("AUTO 1/3", messages[0]["note"])
        said = llm.payloads[0]["messages"][-1]["content"]
        self.assertIn("do not end the story yet", said)
        self.assertIn("last automatic clip", chat.chain_note(3, 3))
        # no prompt: the auto turn stops and the chat waits for the user
        result = self.drive("32", [("send", "▶ Auto 3/3", {"auto": {"step": 3, "total": 3}}), ("use", "P")],
                            llm=llm)
        _, messages, _ = result["out"]
        self.assertIn("Auto stopped", messages[-1]["text"])

    def test_auto_review_redoes_a_failed_clip_and_stops_when_it_cannot(self):
        rejected = []
        original = chat.reject_bin_clip
        chat.reject_bin_clip = lambda bin_name, file, problem, root=None: rejected.append((bin_name, file, problem))
        try:
            redo = json.dumps({"reply": "REVIEW: REDO - her left hand melts into the cup\nRetrying, simpler.",
                               "prompts": ["CORRECTED"]})
            auto = {"step": 2, "total": 3, "review": True, "retry": 0, "bin": "B/Bin", "clip": "take_0002.mp4"}
            settings = {"system": "SYS"}
            result = self.drive("41", [("send", "▶ Auto 2/3", {"auto": auto})], llm=FakeLLM([redo]),
                                settings=settings)
            prompt, messages, _ = result["out"]
            self.assertEqual(prompt, "CORRECTED")
            self.assertEqual(rejected, [("B/Bin", "take_0002.mp4", "her left hand melts into the cup")])
            self.assertEqual(messages[-1]["review"]["verdict"], "redo")
            self.assertIn("2 corrected take(s) left", messages[0]["note"])
            # out of corrected takes: a REDO becomes a stop, nothing is rejected, the chat waits
            auto = dict(auto, retry=2)
            result = self.drive("42", [("send", "▶ Auto 2/3", {"auto": auto}), ("use", "P")],
                                llm=FakeLLM([redo]))
            _, messages, _ = result["out"]
            self.assertIn("■ Auto stopped: still failing after 2 corrected takes", messages[-1]["text"])
            self.assertEqual(len(rejected), 1)
            # the final check passes: no prompt, the auto mode ends
            ok = json.dumps({"reply": "REVIEW: OK - clean", "prompts": []})
            auto = {"step": 4, "total": 3, "review": True, "retry": 0, "bin": "B/Bin", "clip": "take_0004.mp4"}
            result = self.drive("43", [("send", "▶ Auto · final check", {"auto": auto}), ("use", "P")],
                                llm=FakeLLM([ok]))
            _, messages, _ = result["out"]
            self.assertTrue(messages[-1]["text"].startswith("✓ Auto finished"))
            self.assertIn("FINAL CHECK", messages[-3]["note"])
        finally:
            chat.reject_bin_clip = original
        self.assertEqual(chat.parse_review("REVIEW: STOP — faces keep changing"), ("stop", "faces keep changing"))

    def test_send_video_and_fallback_to_frames(self):
        names = ["vf_0.png", "vf_1.png"]
        originals = chat.attachment_url, chat.video_url
        chat.attachment_url = lambda name, subfolder=None: f"data:image/jpeg;base64,{name}"
        chat.video_url = lambda name: "data:video/mp4;base64,AAAA"
        self.addCleanup(lambda: (setattr(chat, "attachment_url", originals[0]), setattr(chat, "video_url", originals[1])))
        marker = {"clip": "take_0003.mp4", "times": [0, 9.9], "video": "clip_1.mp4"}

        class VideoLLM(FakeLLM):
            pass
        VideoLLM.__name__ = "OpenRouterConnection"
        llm = VideoLLM([json.dumps({"reply": "watched", "prompts": ["P"]})])
        self.drive("61", [("send", "sigue", {"send_video": True, "video": True}, [{"name": n} for n in names], marker),
                          ("use", "P")], llm=llm, settings={"system": "SYS", "video": True})
        sent = json.dumps(llm.payloads[0]["messages"][-1])
        self.assertIn("video_url", sent)
        self.assertIn("data:video/mp4;base64,", sent)
        self.assertIn("VIDEO with its sound", sent)

        class Refuses(VideoLLM):
            def h3_chat_completion(self, payload):
                if "video_url" in json.dumps(payload):
                    raise RuntimeError("video not supported")
                return super().h3_chat_completion(payload)
        Refuses.__name__ = "OpenRouterConnection"
        llm = Refuses([json.dumps({"reply": "from frames", "prompts": ["P"]})])
        result = self.drive("62", [("send", "sigue", {}, [{"name": n} for n in names], marker), ("use", "P")],
                            llm=llm, settings={"system": "SYS", "video": True})
        _, messages, _ = result["out"]
        self.assertTrue(messages[1]["text"].startswith("ⓘ This LLM did not take the video"))
        self.assertNotIn("video_url", json.dumps(llm.payloads[-1]))
        # a provider that cannot pass video (Ollama, local) never gets it
        llm = FakeLLM([json.dumps({"reply": "frames", "prompts": ["P"]})])
        self.drive("63", [("send", "sigue", {}, [{"name": n} for n in names], marker), ("use", "P")], llm=llm,
                   settings={"system": "SYS", "video": True})
        self.assertNotIn("video_url", json.dumps(llm.payloads[0]))

    def test_unsupported_parameters_are_left_out(self):
        from importlib import import_module
        sd = import_module(chat.__package__ + ".llm_providers")
        error = ('LLM Model (API) returned HTTP 400: {"error":{"message":"The requested parameter values are not '
                 'supported for this model: temperature, seed.","param":"temperature","unsupported_parameters":'
                 '["temperature","seed"]}}')
        sent = []

        def send(body):
            sent.append(body)
            if "temperature" in body or "seed" in body:
                raise RuntimeError(error)
            return {"ok": True}

        class Owner:
            pass
        owner = Owner()
        payload = {"messages": [], "temperature": 0.7, "seed": 3, "max_tokens": 10}
        self.assertEqual(sd._send_dropping_unsupported(owner, payload, send), {"ok": True})
        self.assertEqual(sent[-1], {"messages": [], "max_tokens": 10})
        self.assertEqual(len(sd._send_dropping_unsupported(owner, payload, send) and sent), 3)  # remembered: no retry
        with self.assertRaises(RuntimeError):  # other errors still fail
            sd._send_dropping_unsupported(Owner(), payload, lambda body: (_ for _ in ()).throw(RuntimeError("HTTP 401")))

    def test_saved_system_prompts(self):
        import tempfile
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(chat, "own_system_folder", lambda: folder):
            name = chat.save_own_system("Mi Ref2VA / novela", "RULES\n")
            self.assertEqual(name, "★ Mi Ref2VA novela")
            self.assertIn(name, chat.list_system_presets())
            self.assertEqual(chat.load_system_preset(name), "RULES")
            self.assertTrue(chat.resolve_system(name, "ignored", craft=False).startswith("RULES"))
            self.assertEqual(chat.save_own_system("★ Mi Ref2VA novela", "NEW"), name)  # same name replaces
            self.assertEqual(chat.load_system_preset(name), "NEW")
            with self.assertRaises(ValueError):
                chat.delete_own_system("H3 Ref2VA (reference to video)")  # ready-made ones stay
            with self.assertRaises(ValueError):
                chat.save_own_system("  ", "x")
            chat.delete_own_system(name)
            self.assertNotIn(name, chat.list_system_presets())
            self.assertIsNone(chat.load_system_preset(name))
        self.assertEqual(chat.estimate_tokens("x" * 380), 100)

    def test_stray_items_in_the_prompts_list(self):
        real = "subject_definitions:\n<Subject 1> is the woman. summary: a scene."
        out = chat.parse_full(json.dumps({"reply": "ok", "prompts": [real, "reply", "prompts", ""]}))
        self.assertEqual(out["prompts"], [real])
        out = chat.parse_full(json.dumps({"reply": "ok", "prompts": {"prompt": real}}))
        self.assertEqual(out["prompts"], [real])
        long = "subject_definitions:\nA\n\n detailed_description:\n" + "word " * 60 + "\nDetailed description: x\nnon-diegetic music: N/A"
        out = chat.parse_full(json.dumps({"reply": "ok", "prompts": [long, "reply_debug_placeholder"]}))
        self.assertEqual(len(out["prompts"]), 1)
        self.assertIn("\ndetailed_description:\n", out["prompts"][0])
        self.assertIn("\ndetailed_description: x", out["prompts"][0])
        self.assertIn("\nnon_diegetic_music: N/A", out["prompts"][0])

    def test_cut_off_answers_and_prompt_room(self):
        class Cut(FakeLLM):
            def h3_chat_completion(self, payload):
                self.payloads.append(payload)
                return {"choices": [{"message": {"content": '{"reply": "x subject_definitions:'},
                                     "finish_reason": "length"}], "usage": {}}
        llm = Cut([])
        with self.assertRaises(RuntimeError) as caught:
            chat.answer(llm, "S", [{"role": "user", "text": "go", "mode": "prompt"}], [], 2000)
        self.assertIn("cut off", str(caught.exception))
        self.assertEqual(llm.payloads[0]["max_tokens"], chat.PROMPT_TOKENS)
        self.assertEqual(llm.payloads[1]["max_tokens"], 8000)  # retried once with more room
        self.assertEqual(len(llm.payloads), 2)
        # an Auto turn (no mode on the message) also gets the room, and a retry that fits is used
        class CutOnce(FakeLLM):
            def h3_chat_completion(self, payload):
                self.payloads.append(payload)
                if len(self.payloads) == 1:
                    return {"choices": [{"message": {"content": ""}, "finish_reason": "length"}], "usage": {}}
                return {"choices": [{"message": {"content": json.dumps({"reply": "ok", "prompts": ["P"]})}}]}
        llm = CutOnce([])
        out = chat.answer(llm, "S", [{"role": "user", "text": "▶ Auto 1/3", "note": "[AUTO 1/3: ...]"}], [], 2000)
        self.assertIn("P", json.dumps(out))
        self.assertEqual([p["max_tokens"] for p in llm.payloads], [chat.PROMPT_TOKENS, 8000])
        llm = FakeLLM([json.dumps({"reply": "hi", "prompts": []})])
        chat.answer(llm, "S", [{"role": "user", "text": "hola", "mode": "chat"}], [], 2000)
        self.assertEqual(llm.payloads[0]["max_tokens"], 2000)

    def test_cut_off_prompt_is_not_taken_as_finished(self):
        class CutPrompt(FakeLLM):
            def h3_chat_completion(self, payload):
                self.payloads.append(payload)
                if len(self.payloads) == 1:
                    return {"choices": [{"message": {"content": "Here.\n[PROMPT]\nintegrated_multimodal_description: "
                                                                "[Shot 1] She starts to"}, "finish_reason": "length"}]}
                return {"choices": [{"message": {"content": "Here.\n[PROMPT]\nintegrated_multimodal_description: "
                                                            "[Shot 1] She starts to walk.\n[/PROMPT]"}}]}
        llm = CutPrompt([])
        llm.plain = True
        try:
            reply, prompts = chat.answer(llm, "S", [{"role": "user", "text": "go", "mode": "prompt"}], [], 2000)
        except RuntimeError:
            reply, prompts = "", []
        self.assertEqual(len(llm.payloads), 2)  # retried, not kept
        if prompts:
            self.assertTrue(prompts[0].endswith("walk."))

    def test_video_refused_only_on_video_errors(self):
        self.assertTrue(chat.video_refused(RuntimeError("HTTP 400: video input is not supported")))
        self.assertTrue(chat.video_refused(RuntimeError("HTTP 400 Bad Request")))
        for text in ("Read timed out", "HTTP 402 insufficient credits", "HTTP 503 Service Unavailable",
                     "HTTP 429 rate limit"):
            self.assertFalse(chat.video_refused(RuntimeError(text)), text)

    def test_close_stage_and_saver_mode(self):
        long = "subject_definitions:\n" + "word " * 300
        messages = [{"role": "user", "text": "a"}, {"role": "assistant", "text": "one", "prompts": [long + "ONE"]},
                    {"role": "user", "text": "b"}, {"role": "assistant", "text": "two", "prompts": [long + "TWO"]},
                    {"role": "user", "text": "c"}, {"role": "assistant", "text": "three", "prompts": [long + "THREE"]},
                    {"role": "user", "text": "d"}]

        def sent(msgs, saver=False):
            llm = FakeLLM([json.dumps({"reply": "ok", "prompts": []})])
            chat.answer(llm, "S", msgs, [], 500, saver=saver)
            return llm.payloads[0]["messages"]
        full = json.dumps(sent(messages))
        self.assertIn("ONE", full)
        saver = sent(messages, saver=True)
        self.assertNotIn("ONE", json.dumps(saver))  # the oldest reply goes as one line
        self.assertEqual(json.loads(saver[2]["content"])["prompts"], [])  # never put inside the reply
        self.assertNotIn("word word", saver[2]["content"])
        self.assertIn("left out here to save space", saver[3]["content"])
        self.assertIn("(1) word word", saver[3]["content"])
        self.assertIn("TWO", json.dumps(saver))
        self.assertIn("THREE", json.dumps(saver))
        # 🧹: closed replies go as one line; the next user message opens a new stage
        closed = [dict(m) for m in messages]
        for m in closed[:4]:
            if m["role"] == "assistant":
                m["closed"] = True
        closed[3]["stage_end"] = True
        out = sent(closed)
        self.assertNotIn("TWO", json.dumps(out))
        self.assertIn("THREE", json.dumps(out))
        self.assertTrue(out[5]["content"].startswith("[NEW STAGE"))
        self.assertNotIn("NEW STAGE", out[3]["content"])
        state = chat._state(json.dumps({"messages": closed}))
        self.assertTrue(state["messages"][1]["closed"] and state["messages"][3]["stage_end"])
        # cache marks for Claude and Gemini only
        from importlib import import_module
        sd = import_module(chat.__package__ + ".llm_providers") if chat.__package__ else None
        if sd:
            req = {"model": "anthropic/claude-opus-5.5", "messages": [{"role": "system", "content": "S"},
                   {"role": "user", "content": "u1"}, {"role": "assistant", "content": "a1"},
                   {"role": "user", "content": "u2"}]}
            marked = sd._with_cache_marks(req)["messages"]
            self.assertEqual(marked[0]["content"][-1]["cache_control"], {"type": "ephemeral"})
            self.assertEqual(marked[2]["content"][-1]["cache_control"], {"type": "ephemeral"})
            self.assertEqual(marked[3]["content"], "u2")  # the newest message is not marked
            self.assertIs(sd._with_cache_marks(dict(req, model="x-ai/grok-4.7"))["messages"], req["messages"])
        info = chat.usage_info({"choices": [{"message": {"content": "x"}}], "usage": {
            "prompt_tokens": 100, "completion_tokens": 5, "prompt_tokens_details": {"cached_tokens": 80}}})
        self.assertEqual(info["cached"], 80)

    def test_simple_auto_carries_the_story_without_the_clips(self):
        settings = {"system": "SYS", "seconds": 10.0}
        opening = {"step": 1, "total": 3, "review": False, "retry": 0, "bin": "", "clip": "", "fresh": True}
        llm = FakeLLM([json.dumps({"reply": "Abro.\nClip 1: a\nClip 2: b\nClip 3: c", "prompts": ["ONE"]})])
        result = self.drive("50s", [("send", "▶ Auto 1/3 · idea", {"auto": opening})], llm=llm, settings=settings,
                            bin=False)
        self.assertEqual(result["out"][0], "ONE")
        self.assertFalse(settings["continue"])
        note = result["out"][1][0]["note"]
        self.assertIn("you will not see the clips", note)
        state = {"messages": result["out"][1], "chosen": "ONE"}
        step = dict(opening, step=2)
        llm = FakeLLM([json.dumps({"reply": "Sigue.", "prompts": ["TWO"]})])
        result = self.drive("50s", [("send", "▶ Auto 2/3", {"auto": step})], state=state, llm=llm, settings=settings,
                            bin=False)
        self.assertEqual(result["out"][0], "TWO")
        self.assertFalse(settings["continue"])  # Simple: every clip is its own shot
        note = result["out"][1][-2]["note"]
        self.assertIn("you cannot see it", note)
        self.assertIn("b", note)  # the plan for clip 2
        self.assertNotIn("CONTINUATION:", llm.payloads[0]["messages"][0]["content"])

    def test_simple_keeps_its_own_outputs(self):
        self.assertEqual(len(chat.DirectorChat.RETURN_TYPES), 4)  # the full node is read first, as ComfyUI may
        self.assertEqual(list(chat.DirectorChatSimple.RETURN_TYPES), ["STRING", "DIRECTOR_CHAT_REFS"])
        self.assertEqual(list(chat.DirectorChatSimple.RETURN_NAMES), ["edit_prompt", "references"])

    def test_continued_clips_are_shorter_and_the_llm_knows(self):
        masked = {"1": {"class_type": "SimpleH3ChainContext", "inputs": {"context_type": "masked_av"}}}
        cut = {"1": {"class_type": "SimpleH3ChainContext", "inputs": {"context_type": "masked_cut"}}}
        bare = {"1": {"class_type": "SimpleH3PreviousClip", "inputs": {}}}
        self.assertEqual(chat.continue_overlap(masked), 39)
        self.assertEqual(chat.continue_overlap(cut), 0)
        self.assertEqual(chat.continue_overlap(bare), 39)  # SimpleH3Chain's default with no Context node
        self.assertEqual(chat.continue_overlap({"1": {"class_type": "KSampler"}}), 0)
        self.assertEqual(chat.continue_overlap(None), 0)
        self.assertEqual(chat.h3_frames(10), 243)
        self.assertEqual([chat.h3_frames(x) for x in (3, 5, 7, 12, 15, 20, 30)], [90, 141, 192, 294, 345, 498, 702])
        self.assertIn("29.25 s long", chat.overlap_note(30, 39))  # past 15 s, the real length, not a 362 cap
        note = chat.overlap_note(10, 39)
        self.assertIn("10.12 s long", note)
        self.assertIn("first 1.6 s", note)
        self.assertIn("about 8.5 s", note)
        self.assertEqual(chat.overlap_note(10, 0), "")
        settings = {"system": "SYS", "seconds": 10.0, "overlap": 39}
        llm = FakeLLM([json.dumps({"reply": "Sigue.", "prompts": ["NEXT"]})])
        self.drive("51o", [("send", "sigue", {"mode": "continue"}), ("use", "P")], llm=llm, settings=settings)
        self.assertIn("CONTINUATION TIMING", llm.payloads[0]["messages"][0]["content"])
        settings = {"system": "SYS", "seconds": 10.0, "overlap": 39}
        llm = FakeLLM([json.dumps({"reply": "Sigue.", "prompts": ["NEXT"]})])
        self.drive("51p", [("send", "sigue", {"mode": "continue"}), ("use", "P")], llm=llm, settings=settings, bin=False)
        self.assertNotIn("CONTINUATION TIMING", llm.payloads[0]["messages"][0]["content"])  # Simple: no Continue

    def test_plan_left_in_the_prompt_goes_to_the_reply(self):
        prompt = "subject_definitions:\nA\n\nnon_diegetic_music:\nN/A\n\n**Plan:**\nClip 1: they meet\nClip 2: they leave"
        clean, plan = chat.plan_out_of_prompt(prompt)
        self.assertEqual(clean, "subject_definitions:\nA\n\nnon_diegetic_music:\nN/A")
        self.assertEqual(plan, ["Clip 1: they meet", "Clip 2: they leave"])
        self.assertEqual(chat.plan_out_of_prompt("x\nClip 1: one"), ("x\nClip 1: one", []))
        llm = FakeLLM([json.dumps({"reply": "Opening.", "prompts": [prompt]})])
        result = self.drive("50q", [("send", "go", {"mode": "prompt"}), ("use", "P")], llm=llm)
        _, messages, _ = result["out"]
        self.assertNotIn("Clip 1", messages[1]["prompts"][0])
        self.assertEqual(chat.parse_plan(messages[1]["text"], 2), ["they meet", "they leave"])
        # a plan already in the reply is not written there twice
        llm = FakeLLM([json.dumps({"reply": "Opening.\nClip 1: they meet\nClip 2: they leave", "prompts": [prompt]})])
        result = self.drive("50r", [("send", "go", {"mode": "prompt"}), ("use", "P")], llm=llm)
        said = result["out"][1][1]["text"]
        self.assertEqual(said.count("Clip 1:"), 1)
        self.assertNotIn("Clip 1", result["out"][1][1]["prompts"][0])

    def test_prompt_written_inside_the_reply_becomes_a_card(self):
        reply = ("Entendido. Aqui tienes:\n\n**subject_definitions:**\n<Subject 1> is the man.\n\n**summary:**\nA walk."
                 "\n\n**detailed_description:**\n[Shot 1] At 00:00.000 he walks.\n\n**non_diegetic_music:**\nN/A")
        said, prompt = chat.prompt_in_reply(reply)
        self.assertEqual(said, "Entendido. Aqui tienes")
        self.assertTrue(prompt.startswith("subject_definitions:\n<Subject 1>"))
        self.assertIn("detailed_description:\n[Shot 1]", prompt)
        self.assertNotIn("**", prompt)
        self.assertEqual(chat.prompt_in_reply("We could open with a summary: a walk."), ("We could open with a summary: a walk.", ""))
        llm = FakeLLM([json.dumps({"reply": reply, "prompts": []})])
        result = self.drive("50p", [("send", "hola", {"mode": "chat"}), ("use", "P")], llm=llm)
        _, messages, _ = result["out"]
        self.assertEqual(len(messages[1]["prompts"]), 1)

    def test_local_models_chat_with_a_short_brief(self):
        class H3OllamaModelConnection(FakeLLM):
            pass
        llm = H3OllamaModelConnection([json.dumps({"reply": "Hola", "prompts": []}),
                                       json.dumps({"reply": "ok", "prompts": ["P1"]})])
        self.drive("50l", [("send", "hola", {"mode": "chat"}), ("send", "go", {"mode": "prompt"}), ("use", "P")],
                   llm=llm, settings={"system": "FULL RULES"})
        self.assertTrue(llm.payloads[0]["messages"][0]["content"].startswith("You are a film director talking"))
        self.assertNotIn("18 or older", llm.payloads[0]["messages"][0]["content"])
        self.assertTrue(llm.payloads[1]["messages"][0]["content"].startswith("FULL RULES"))

    def test_usage_under_each_reply(self):
        # OpenRouter style: tokens, reasoning tokens and cost
        info = chat.usage_info({"choices": [{"message": {"content": "x", "reasoning": "hmm"}}],
                                "usage": {"prompt_tokens": 1200, "completion_tokens": 300, "cost": 0.0123,
                                          "completion_tokens_details": {"reasoning_tokens": 180}}})
        self.assertEqual(info, {"in": 1200, "out": 300, "reasoning": 180, "cost": 0.0123, "reasoned": True})
        # Venice / any OpenAI-style API without cost or reasoning
        self.assertEqual(chat.usage_info({"choices": [{"message": {"content": "x"}}],
                                          "usage": {"prompt_tokens": 10, "completion_tokens": 5}}),
                         {"in": 10, "out": 5, "reasoned": False})
        # a <think> block in the text counts as reasoning
        self.assertTrue(chat.usage_info({"choices": [{"message": {"content": "<think>a</think>{}"}}]})["reasoned"])
        # the chat keeps it on the reply, and a saved chat keeps it too
        llm = FakeLLM([json.dumps({"reply": "hi", "prompts": []})])
        result = self.drive("50u", [("send", "hola", {"mode": "chat"}), ("use", "P")], llm=llm)
        _, messages, _ = result["out"]
        self.assertEqual(messages[1]["usage"], {"reasoned": False})
        saved = chat._state(json.dumps({"messages": [{"role": "assistant", "text": "t", "usage":
                                        {"in": 5, "out": 2, "cost": 0.001, "reasoned": True, "junk": "x"}}]}))
        self.assertEqual(saved["messages"][0]["usage"], {"in": 5, "out": 2, "cost": 0.001, "reasoned": True})

    def test_chat_prompt_and_continue_buttons(self):
        # Chat: told to write no prompt unless asked in words; a prompt it writes anyway is kept (it cost a call)
        llm = FakeLLM([json.dumps({"reply": "Sure, here is one.", "prompts": ["ASKED"]})])
        result = self.drive("51", [("send", "hazlo", {"mode": "chat"}), ("use", "P")], llm=llm)
        _, messages, _ = result["out"]
        self.assertEqual(messages[1]["prompts"], ["ASKED"])
        self.assertIn("CHAT: the user is talking the idea through", llm.payloads[0]["messages"][-1]["content"][0]["text"]
                      if isinstance(llm.payloads[0]["messages"][-1]["content"], list)
                      else llm.payloads[0]["messages"][-1]["content"])
        self.assertEqual(messages[0]["mode"], "chat")
        # Prompt: told to write one; only the latest message carries its button's note
        llm = FakeLLM([json.dumps({"reply": "ok", "prompts": []}), json.dumps({"reply": "here", "prompts": ["P1"]})])
        result = self.drive("52", [("send", "hola", {"mode": "chat"}), ("send", "go", {"mode": "prompt"}),
                                   ("use", "P")], llm=llm)
        sent = json.dumps(llm.payloads[1]["messages"])
        self.assertIn("PROMPT: write at least one", sent)
        self.assertNotIn("CHAT: the user is talking the idea through", sent)
        self.assertIn("Do not ask for permission", sent)

    def test_prompt_with_auto_opens_then_carries_on(self):
        rejected = []
        original = chat.reject_bin_clip
        chat.reject_bin_clip = lambda bin_name, file, problem, root=None: rejected.append(file)
        try:
            opening = {"step": 1, "total": 4, "review": True, "retry": 0, "bin": "B", "clip": "", "fresh": True}
            settings = {"system": "SYS"}
            llm = FakeLLM([json.dumps({"reply": "Opening.", "prompts": ["OPENING"]})])
            result = self.drive("53", [("send", "▶ Auto 1/4", {"auto": opening})], llm=llm, settings=settings)
            self.assertEqual(result["out"][0], "OPENING")
            self.assertFalse(settings["continue"])  # a new scene
            self.assertIn("FIRST clip, a new scene", result["out"][1][0]["note"])
            # its review says REDO: the corrected opening is again a new scene
            step2 = dict(opening, step=2, opening=True, clip="take_0001.mp4")
            llm = FakeLLM([json.dumps({"reply": "REVIEW: REDO - extra arm", "prompts": ["OPENING 2"]})])
            settings = {"system": "SYS"}
            result = self.drive("54", [("send", "▶ Auto 2/4", {"auto": step2})], llm=llm, settings=settings)
            self.assertEqual((result["out"][0], settings["continue"], rejected), ("OPENING 2", False, ["take_0001.mp4"]))
            self.assertIn("again a NEW scene", result["out"][1][0]["note"])
            # it passes: the next clip carries it on
            llm = FakeLLM([json.dumps({"reply": "REVIEW: OK - fine", "prompts": ["CLIP 2"]})])
            settings = {"system": "SYS"}
            result = self.drive("55", [("send", "▶ Auto 2/4", {"auto": dict(step2, retry=1)})], llm=llm,
                                settings=settings)
            self.assertEqual((result["out"][0], settings["continue"]), ("CLIP 2", True))
        finally:
            chat.reject_bin_clip = original

    def test_input_browser_folders_and_trash(self):
        from PIL import Image
        with tempfile.TemporaryDirectory() as root:
            def picture(rel):
                path = os.path.join(root, *rel.split("/"))
                os.makedirs(os.path.dirname(path), exist_ok=True)
                Image.new("RGB", (8, 8)).save(path)
            for rel in ("top.png", "chars/ana/front.png", "chars/ana/side.jpg", "chars/leo.png",
                        "director_chat/attached.png", "notes/readme.txt"):
                if rel.endswith(".txt"):
                    os.makedirs(os.path.join(root, "notes"), exist_ok=True)
                    open(os.path.join(root, "notes", "readme.txt"), "w").close()
                else:
                    picture(rel)
            top = chat.browse_input("", root=root)
            self.assertEqual([(f["name"], f["pictures"]) for f in top["folders"]], [("chars", 3), ("notes", 0)])
            self.assertEqual([i["name"] for i in top["images"]], ["top.png"])  # the chat's folder stays hidden
            chars = chat.browse_input("chars", root=root)
            self.assertEqual(([f["name"] for f in chars["folders"]], [i["name"] for i in chars["images"]]),
                             (["ana"], ["leo.png"]))
            found = chat.browse_input("chars", "front", root=root)["images"]
            self.assertEqual([(i["subfolder"], i["name"]) for i in found], [("chars/ana", "front.png")])
            for bad in ("../outside", "chars/../../x", "director_chat", "_papelera", "C:/Windows"):
                with self.assertRaises(ValueError):
                    chat.input_path(bad, root)
            self.assertEqual(chat.make_input_folder("chars", "mia", root=root), "chars/mia")
            with self.assertRaises(ValueError):
                chat.make_input_folder("", "..", root=root)
            self.assertEqual(chat.trash_input("chars/leo.png", root=root), {"path": "chars/leo.png", "pictures": 1})
            self.assertEqual(chat.trash_input("chars/ana", root=root)["pictures"], 2)
            self.assertFalse(os.path.exists(os.path.join(root, "chars", "ana")))
            self.assertEqual(len(os.listdir(os.path.join(root, chat.TRASH_FOLDER))), 2)  # recoverable
            self.assertEqual(chat.browse_input("", root=root)["folders"][0]["name"], "chars")  # the trash is hidden
            with self.assertRaises(ValueError):
                chat.trash_input("", root=root)
            with self.assertRaises(ValueError):
                chat.trash_input("notes/readme.txt", root=root)  # only pictures and folders
            chat.empty_trash(root)
            self.assertFalse(os.path.exists(os.path.join(root, chat.TRASH_FOLDER)))

    def test_director_craft_follows_the_system_prompt_for_video(self):
        craft = chat.load_craft()
        self.assertIn("THE SCENE IS ONE WORLD", craft)
        ref = chat.resolve_system("H3 Ref2VA (reference to video)", "", True)
        self.assertTrue(ref.startswith("You write prompts for MiniMax H3"))
        self.assertTrue(ref.endswith(craft))
        self.assertEqual(chat.resolve_system("User", "Mine.", True), "Mine.\n\n" + craft)
        self.assertEqual(chat.resolve_system("User", "Mine.", False), "Mine.")
        self.assertNotIn("GOLDEN RULES", chat.resolve_system("H3 Image (text to image, edit)", "", True))
        self.assertFalse(hasattr(chat, "ADULT_LIMITS"))  # no adult guide or fixed limits in the node

    def test_the_chosen_prompt_is_kept_for_the_clip_bin(self):
        chat._remember_choice("She smiles.", True, prompt_id="run-1")
        chat._remember_choice("", False, prompt_id="run-2")  # nothing chosen: nothing kept
        self.assertEqual(chat.h3chat_chosen("run-1"), {"prompt": "She smiles.", "continue": True})
        self.assertIsNone(chat.h3chat_chosen("run-2"))
        self.assertIsNone(chat.h3chat_chosen("another run"))  # a run without the chat records nothing

    def test_pending_message_answered_first_and_errors_keep_chat_open(self):
        llm = FakeLLM([RuntimeError("provider down"), json.dumps({"reply": "ok", "prompts": ["P"]})])
        state = {"messages": [{"role": "user", "text": "hi"}]}
        result = self.drive("8", [("send", "again"), ("use", "P")], state=state, llm=llm)
        _, messages, _calls = result["out"]
        self.assertTrue(messages[1]["error"])
        sent = [m["role"] for m in llm.payloads[1]["messages"]]
        self.assertEqual(sent, ["system", "user", "user"])  # the error message is not sent back to the LLM

    def test_plain_mode_for_local_clip(self):
        llm = ClipLLMConnection(["Sure.\n[PROMPT]\nShot one.\n[/PROMPT]\n[PROMPT]\nShot two.\n[/PROMPT]"])
        result = self.drive("9", [("send", "two prompts"), ("use", "Shot two.")], llm=llm)
        _, messages, _calls = result["out"]
        self.assertEqual(messages[1]["prompts"], ["Shot one.", "Shot two."])
        self.assertEqual(messages[1]["text"], "Sure.")
        self.assertNotIn("response_format", llm.payloads[0])
        self.assertIn("[PROMPT]", llm.payloads[0]["messages"][0]["content"])

    def test_stop_and_clear(self):
        llm = FakeLLM([])
        result = self.drive("10", [("replace", '{"messages": []}'), ("stop",)],
                            state={"messages": [{"role": "assistant", "text": "x"}]}, llm=llm)
        self.assertIsInstance(result["error"], InterruptedError)

    def test_new_chat_length_and_reasoning(self):
        llm = FakeLLM([json.dumps({"reply": "a", "prompts": []}), json.dumps({"reply": "b", "prompts": ["P"]})])
        saved = json.dumps({"messages": [{"role": "user", "text": "old idea"},
                                         {"role": "assistant", "text": "old", "prompts": ["OLD"]}], "chosen": "OLD"})
        result = self.drive("11", [("send", "first"), ("replace", saved),
                                   ("send", "second", {"reasoning": True, "system": "NEW SYS"}), ("use", "P")],
                            llm=llm, settings={"system": "SYS", "seconds": 6.0, "reasoning": False})
        _, messages, _ = result["out"]
        self.assertEqual([m["text"] for m in messages], ["old idea", "old", "second", "b"])
        first, second = llm.payloads
        self.assertIn("one 6-second scene", first["messages"][0]["content"])
        self.assertIn("you cannot see any picture", first["messages"][0]["content"])
        self.assertFalse(first["reasoning"]["enabled"])
        self.assertEqual(first["max_tokens"], 500)
        self.assertTrue(second["reasoning"]["enabled"])
        self.assertEqual(second["max_tokens"], chat.REASONING_TOKENS)
        self.assertTrue(second["messages"][0]["content"].startswith("NEW SYS"))
        self.assertEqual([m["role"] for m in second["messages"]], ["system", "user", "assistant", "user"])
        self.assertTrue(chat.post_action("x", "replace", "not json"))

    def test_pictures_are_counted_for_the_llm(self):
        llm = FakeLLM([json.dumps({"reply": "ok", "prompts": []})])
        pictures = [{"type": "text", "text": "<Picture 1>:"}, {"type": "image_url", "image_url": {"url": "x"}},
                    {"type": "text", "text": "<Picture 2>:"}, {"type": "image_url", "image_url": {"url": "y"}}]
        result = {}

        def worker():
            result["out"] = chat.run_chat("12", chat._state("{}"), llm, {"system": "S"}, pictures, 500, poll=0.02)
        thread = threading.Thread(target=worker)
        thread.start()
        for _ in range(200):
            if chat.session_state("12")["status"] == "waiting":
                break
            time.sleep(0.01)
        self.assertEqual(chat.session_state("12")["pictures"], 2)
        chat.post_action("12", "send", "hi")
        for _ in range(200):
            if len(llm.payloads) and chat.session_state("12")["status"] == "waiting":
                break
            time.sleep(0.01)
        chat.post_action("12", "use", "P")
        thread.join(5)
        system = llm.payloads[0]["messages"][0]["content"]
        self.assertIn("exactly 2 picture(s), labelled <Picture 1>, <Picture 2>", system)
        self.assertIn("Never invent a picture", system)

    def test_skills_are_gone(self):
        llm = FakeLLM([json.dumps({"reply": "a", "prompts": []})])
        result = self.drive("13", [("send", "one", {"skill": "Noir"}), ("use", "P")], llm=llm,
                            settings={"system": "SYS", "skill": "Noir"})
        self.assertIn("out", result)
        self.assertEqual(llm.payloads[0]["messages"][0]["content"].split("\n\n")[0], "SYS")
        self.assertNotIn("CREATIVE BIBLE", llm.payloads[0]["messages"][0]["content"])

    def test_clip_marks(self):
        self.assertEqual(chat.clip_line("[CONTINUE] she sits"), {"summary": "she sits", "link": "continue"})
        self.assertEqual(chat.clip_line("2. [NEW] the street"), {"summary": "the street", "link": "new"})
        self.assertEqual(chat.clip_line("[Continúa] sigue"), {"summary": "sigue", "link": "continue"})
        self.assertEqual(chat.clip_line("plain"), {"summary": "plain", "link": ""})
        script = chat.apply_script_change(chat.clean_script({}), "S", ["[NEW] a", "[CONTINUE] b"])
        self.assertEqual([c["link"] for c in script["clips"]], ["new", "continue"])
        block = chat.script_block(script, 10)
        self.assertIn("NEXT Clip 1: [NEW] a", block)
        self.assertIn("Clip 2: [CONTINUE] b", block)
        # a prompt for a [CONTINUE] clip: Continue is the main button on its card
        llm = FakeLLM([json.dumps({"reply": "r", "prompts": ["P2"], "prompt_clips": [2], "script": None,
                                   "breakdown": None})])
        result = self.drive("14", [("send", "clip 2"), ("use", "P2")], llm=llm,
                            settings={"system": "S", "script": script})
        self.assertTrue(result["out"][1][1]["continuous"])
        self.assertIn("STORY SHEET", chat.SCRIPT_WRITER)
        self.assertIn("CLIP N - CONTINUE", chat.SCRIPT_WRITER)

    def test_skill_input_only_on_the_full_chat(self):
        full = [i.id for i in chat.DirectorChat.define_schema().inputs]
        simple = [i.id for i in chat.DirectorChatSimple.define_schema().inputs]
        self.assertEqual(full[-10:], ["skill", "references", "script", "system_preset", "director_craft", "send_video",
                                      "audio_refs", "video_refs", "saver", "direction"])
        self.assertNotIn("reference_images", full)  # the full chat has its own pictures
        self.assertEqual(simple[-9:], ["skill", "references", "script", "system_preset", "director_craft",
                                       "audio_refs", "video_refs", "saver", "direction"])  # Simple: same chat, no Clip Bin
        outputs = [o.id for o in chat.DirectorChat.define_schema().outputs]
        self.assertEqual(outputs, ["edit_prompt", "continuous_scene_count", "continue", "references"])
        opened = [o.id for o in chat.DirectorChatReferences.define_schema().outputs]
        self.assertEqual(opened[:9], [f"picture_{n}" for n in range(1, 10)])
        self.assertEqual(opened[9:], ["audio_1", "audio_2", "audio_3", "video_1", "video_2", "video_audio_1",
                                      "video_audio_2", "validation", "usage_stats", "debug_request", "raw_response"])
        self.assertEqual([o.id for o in chat.DirectorChatSimple.define_schema().outputs],
                         ["edit_prompt", "references"])
        empty = chat.DirectorChatReferences.execute(references=None).result
        self.assertEqual(empty[:16], (None,) * 16)
        self.assertEqual(len(chat.DirectorChatSimple.define_schema().outputs), 2)
        self.assertTrue(chat.DirectorChat.validate_inputs(skill="Bible Builder"))  # an old workflow still runs

    def test_new_pictures_are_announced_once(self):
        self.assertEqual(chat.picture_note([], ["a"]), "")  # first run: nothing to compare
        self.assertEqual(chat.picture_note(["a"], ["a"]), "")
        note = chat.picture_note(["a", "b"], ["a", "c", "b"])
        self.assertIn("<Picture 2> was just added", note)
        self.assertIn("no longer among the reference pictures", chat.picture_note(["a", "b"], ["a"]))
        self.assertIn("reordered", chat.picture_note(["a", "b"], ["b", "a"]))
        self.assertIn("changed place", chat.picture_note(["a", "b"], ["c", "b", "a"]))
        self.assertNotIn("changed place", chat.picture_note(["a", "b"], ["c", "a", "b"]))
        # restart with the user's message pending: the note rides on that message, kept in the saved chat
        llm = FakeLLM([json.dumps({"reply": "I see it", "prompts": []}), json.dumps({"reply": "ok", "prompts": []})])
        state = {"messages": [{"role": "user", "text": "hi"}, {"role": "assistant", "text": "hello"},
                              {"role": "user", "text": "look at the new one"}], "seen": ["a"]}
        result = {}

        def worker():
            result["out"] = chat.run_chat("14", chat._state(json.dumps(state)), llm, {"system": "S"}, [], 500,
                                          poll=0.02, hashes=["a", "b"])
        thread = threading.Thread(target=worker)
        thread.start()
        for _ in range(300):
            if llm.payloads and chat.session_state("14")["status"] == "waiting":
                break
            time.sleep(0.01)
        chat.post_action("14", "send", "and now?")
        for _ in range(300):
            if len(llm.payloads) == 2 and chat.session_state("14")["status"] == "waiting":
                break
            time.sleep(0.01)
        chat.post_action("14", "use", "P")
        thread.join(5)
        _, messages, _ = result["out"]
        sent = llm.payloads[0]["messages"][-1]["content"]
        self.assertTrue(sent.startswith("[Note from the node: <Picture 2> was just added"))
        self.assertTrue(sent.endswith("look at the new one"))
        self.assertEqual(messages[2]["text"], "look at the new one")  # the chat shows the user's words only
        self.assertIn("note", chat._state(json.dumps({"messages": messages}))["messages"][2])
        self.assertNotIn("note", messages[4])  # announced once

    def test_picture_hashes(self):
        import torch
        a = torch.zeros(1, 64, 64, 3)
        b = torch.ones(1, 64, 64, 3)
        ha, hb = chat.picture_hashes([a, b])
        self.assertNotEqual(ha, hb)
        self.assertEqual(chat.picture_hashes([a.clone()])[0], ha)

    def test_attachments_sent_with_their_message_and_only_recent_ones_shown(self):
        original = chat.attachment_url
        chat.attachment_url = lambda name, subfolder=None: None if name == "gone.png" else f"data:image/jpeg;base64,{name}"
        try:
            messages = [{"role": "user", "text": f"m{n}", "images": [{"name": f"a{n}.png", "subfolder": "director_chat"}]}
                        for n in range(1, 5)]
            messages.append({"role": "user", "text": "", "images": [{"name": "gone.png", "subfolder": "director_chat"}]})
            pictures = [{"type": "text", "text": "<Picture 1>:"}, {"type": "image_url", "image_url": {"url": "ref"}}]
            llm = FakeLLM([json.dumps({"reply": "ok", "prompts": []})])
            chat.answer(llm, "S", messages, pictures, 500)
            sent = llm.payloads[0]["messages"][1:]
            urls = [[p["image_url"]["url"] for p in m["content"] if p.get("type") == "image_url"] for m in sent]
            self.assertEqual(urls[0], ["ref"])  # message 1: reference pictures only, its image is older than 3
            self.assertIn("no longer displayed", json.dumps(sent[0]["content"]))
            self.assertEqual(urls[1], ["ref"][:0])  # message 2: also too old
            self.assertEqual(urls[2], ["data:image/jpeg;base64,a3.png"])
            self.assertEqual(urls[3], ["data:image/jpeg;base64,a4.png"])
            self.assertIn("<Attachment 4>", json.dumps(sent[3]["content"]))
            self.assertIn("not a reference picture", json.dumps(sent[3]["content"]))
            self.assertIn("no longer available", json.dumps(sent[4]["content"]))
            self.assertIn("(see the image)", json.dumps(sent[4]["content"]))
        finally:
            chat.attachment_url = original
        state = chat._state(json.dumps({"messages": [{"role": "user", "text": "x", "images": [
            {"name": "../../secret.png"}, {"name": "a.exe"}, {"name": "ok.webp", "subfolder": "elsewhere"}]}]}))
        self.assertEqual(state["messages"][0]["images"], [{"name": "secret.png", "subfolder": "director_chat"},
                                                          {"name": "ok.webp", "subfolder": "director_chat"}])

    def test_send_from_clip_frames(self):
        import tempfile
        import av
        import numpy as np
        root = tempfile.mkdtemp()
        self.assertIsNone(chat.newest_bin_clip("My Studio/Bin", root))
        clips = os.path.join(root, "My Studio", "Bin", "clips")
        os.makedirs(clips)
        for name, shade in (("c1.mp4", 40), ("c2.mp4", 200)):
            with av.open(os.path.join(clips, name), "w") as out:
                stream = out.add_stream("libx264", rate=24)
                stream.width, stream.height, stream.pix_fmt = 640, 360, "yuv420p"
                for index in range(48):
                    pixels = np.full((360, 640, 3), shade, np.uint8)
                    pixels[:, :index * 10] = 255  # a bar grows: the last frame is the widest
                    for packet in stream.encode(av.VideoFrame.from_ndarray(pixels, format="rgb24")):
                        out.mux(packet)
                for packet in stream.encode():
                    out.mux(packet)
        with open(os.path.join(root, "My Studio", "Bin", "bin.json"), "w") as handle:
            json.dump({"clips": [{"file": "c1.mp4"}, {"file": "c2.mp4"}, {"file": "deleted.mp4"}]}, handle)
        path = chat.newest_bin_clip("My Studio/Bin", root)
        self.assertEqual(os.path.basename(path), "c2.mp4")  # deleted clips are skipped, as Previous Clip does
        self.assertIsNone(chat.newest_bin_clip("../..", root))  # cleaned to a folder inside output
        folder = os.path.join(root, "frames")
        names, times = chat.clip_frames(path, folder)
        self.assertEqual(len(names), 5)
        self.assertEqual(times[0], 0.0)
        self.assertAlmostEqual(times[-1], 47 / 24, places=1)
        from PIL import Image
        with Image.open(os.path.join(folder, names[0])) as first, Image.open(os.path.join(folder, names[-1])) as last:
            self.assertEqual(first.size, (640, 360))  # each frame its own picture, up to 768 (here the clip's size)
            self.assertEqual(last.size, (640, 360))
            self.assertGreater(last.convert("L").getpixel((400, 100)), 240)  # really the end of the clip
        # the marker survives saving; bad markers are dropped
        images = [{"name": "mine.png"}] + [{"name": name} for name in names]
        marker = {"clip": "c2.mp4", "times": times}
        state = chat._state(json.dumps({"messages": [
            {"role": "user", "text": "go", "images": images, "frames": marker},
            {"role": "user", "text": "x", "images": [{"name": "a.png"}], "frames": {"times": [1, 2]}},
            {"role": "assistant", "text": "ok", "prompts": ["P"]}]}))
        self.assertEqual(state["messages"][0]["frames"], marker)
        self.assertNotIn("frames", state["messages"][1])
        # the LLM is told what the frames are, and that they are context, not an order to continue
        original = chat.attachment_url
        chat.attachment_url = lambda name, subfolder=None: f"data:image/jpeg;base64,{name}"
        try:
            llm = FakeLLM([json.dumps({"reply": "ok", "prompts": []})])
            chat.answer(llm, "S", state["messages"][:1], [], 500)
            sent = json.dumps(llm.payloads[0]["messages"][1]["content"], ensure_ascii=False)
            self.assertIn("<Attachment 1>: an image the user attached", sent)
            self.assertIn("<Attachment 2>: frame of the last clip at 0s", sent)
            self.assertIn("<Attachment 6>: LAST FRAME of the last clip", sent)
            self.assertIn("visual context for you only", sent)
            self.assertIn("decided by the user's message", sent)
            self.assertIn("c2.mp4", sent)
            self.assertEqual(sent.count("\"url\""), 6)
            llm = FakeLLM([json.dumps({"reply": "ok", "prompts": []})])
            chat.answer(llm, "S", [state["messages"][0], state["messages"][2], state["messages"][0]], [], 500)
            first, last = (json.dumps(llm.payloads[0]["messages"][n]["content"]) for n in (1, 3))
            self.assertEqual(first.count("\"url\""), 1)  # older frames are only mentioned
            self.assertNotIn("Send", first)
            self.assertEqual(last.count("\"url\""), 6)
        finally:
            chat.attachment_url = original
        # live: the frames reach the message; Continue is not pushed by them
        llm = FakeLLM([json.dumps({"reply": "next", "prompts": ["P"]})])
        out = self.drive("31", [("send", "sigue", {}, [{"name": n} for n in names], marker), ("use", "P")], llm=llm)
        messages = out["out"][1]
        self.assertEqual(messages[0]["frames"]["times"], times)
        self.assertFalse(messages[1].get("continuous"))

    @staticmethod
    def make_clip(path, frames=24):
        import av
        import numpy as np
        with av.open(path, "w") as out:
            stream = out.add_stream("libx264", rate=24)
            stream.width, stream.height, stream.pix_fmt = 320, 192, "yuv420p"
            for index in range(frames):
                pixels = np.full((192, 320, 3), index * 5, np.uint8)
                for packet in stream.encode(av.VideoFrame.from_ndarray(pixels, format="rgb24")):
                    out.mux(packet)
            for packet in stream.encode():
                out.mux(packet)

    def test_auto_mode(self):
        import tempfile
        import folder_paths
        root = tempfile.mkdtemp()
        bin_dir = os.path.join(root, "out", "B")
        os.makedirs(os.path.join(bin_dir, "clips"))
        files = []

        def add(name):
            self.make_clip(os.path.join(bin_dir, "clips", name))
            files.append({"file": name})
            with open(os.path.join(bin_dir, "bin.json"), "w") as handle:
                json.dump({"clips": files, "finals": [], "next": 9}, handle)

        old = folder_paths.get_output_directory, chat._input_root
        folder_paths.get_output_directory = lambda: os.path.join(root, "out")
        chat._input_root = lambda: os.path.join(root, "in")
        llm = FakeLLM([])

        def turn(script, messages, verdict, prompts, clips, carry, problem=""):
            llm.replies = [json.dumps({"reply": "visto", "prompts": prompts, "prompt_clips": clips, "script": None,
                                       "breakdown": None, "verdict": verdict, "problem": problem,
                                       "continue": carry})]
            settings = {"system": "S", "seconds": 10.0, "script": script, "references": []}
            result = {}

            def worker():
                try:
                    result["out"] = chat.run_chat("A1", chat._state(json.dumps({"messages": messages})), llm,
                                                  settings, [], 500, poll=0.02)
                except BaseException as error:  # noqa: BLE001
                    result["error"] = error
            thread = threading.Thread(target=worker)
            thread.start()
            thread.join(3)
            if thread.is_alive():  # the auto mode stopped: the chat waits for the user
                result["waited"] = True
                self.assertEqual(chat.post_action("A1", "stop"), "")
                thread.join(3)
                result["messages"] = messages
            return settings, result

        try:
            script = chat.clean_script({"text": "t", "based_on": "t", "clips": [
                {"summary": "uno"}, {"summary": "dos"}, {"summary": "tres"}],
                "auto": {"on": True, "bin": "B"}})
            # 1: empty bin, nothing to review: clip 1 as a new scene
            settings, result = turn(script, [], "none", ["P1"], [1], True)
            prompt, messages, _ = result["out"]
            self.assertEqual(prompt, "P1")
            self.assertFalse(settings["continue"])  # nothing to continue
            self.assertEqual(settings["script"]["auto"]["waiting"], {"clip": 1, "after": ""})
            self.assertIn("Auto: write Clip 1", messages[0]["text"])
            self.assertTrue(messages[0]["auto"])
            sent = llm.payloads[-1]
            self.assertIn("AUTO MODE", sent["messages"][0]["content"])
            self.assertIn("verdict", json.dumps(sent["response_format"]))
            # 2: clip 1 arrived with an error: rejected, written again
            add("c1.mp4")
            settings, result = turn(settings["script"], messages, "error", ["P1b"], [1], False, "face changed")
            prompt, messages, _ = result["out"]
            self.assertEqual(prompt, "P1b")
            self.assertTrue(os.path.isfile(os.path.join(bin_dir, "rejected", "c1.mp4")))
            with open(os.path.join(bin_dir, "rejected", "c1.txt")) as handle:
                self.assertIn("face changed", handle.read())
            with open(os.path.join(bin_dir, "bin.json")) as handle:
                self.assertEqual(json.load(handle)["clips"], [])
            self.assertEqual(settings["script"]["auto"]["retries"], {"1": 1})
            self.assertEqual(len(messages[-2]["images"]), 8)  # 8 frames to review
            self.assertIn("✗ Clip 1: face changed", messages[-1]["text"])
            files.clear()
            # 3: the retry is fine: clip 1 done, clip 2 continues it
            add("c2.mp4")
            settings, result = turn(settings["script"], messages, "ok", ["P2"], [2], True)
            prompt, messages, _ = result["out"]
            self.assertEqual(prompt, "P2")
            self.assertTrue(settings["continue"])
            self.assertEqual([c["done"] for c in settings["script"]["clips"]], [True, False, False])
            self.assertEqual(settings["script"]["auto"]["waiting"], {"clip": 2, "after": "c2.mp4"})
            self.assertIn("✓ Clip 1 → Clip 2 (Continue", messages[-1]["text"])
            # 4: no new clip reached the bin: the auto mode stops and waits
            settings, result = turn(settings["script"], messages, "ok", ["P3"], [3], True)
            self.assertTrue(result.get("waited"))
            self.assertFalse(settings["script"]["auto"]["on"])
            # 5: too many failures: stops, the clip stays in the bin
            script = dict(settings["script"], auto={"on": True, "bin": "B", "retries": {"2": 2},
                                                    "waiting": {"clip": 2, "after": "c2.mp4"}})
            add("c3.mp4")
            settings, result = turn(chat.clean_script(script), messages, "error", ["P2c"], [2], True, "hands")
            self.assertTrue(result.get("waited"))
            self.assertTrue(os.path.isfile(os.path.join(bin_dir, "clips", "c3.mp4")))
            self.assertFalse(settings["script"]["auto"]["on"])
            # 6: the last clip is fine: everything done, stops
            script = chat.clean_script(dict(settings["script"], clips=[
                {"summary": "uno", "done": True}, {"summary": "dos", "done": True}, {"summary": "tres"}],
                auto={"on": True, "bin": "B", "waiting": {"clip": 3, "after": "c2.mp4"}}))
            settings, result = turn(script, messages, "ok", [], [], False)
            self.assertTrue(result.get("waited"))
            self.assertEqual([c["done"] for c in settings["script"]["clips"]], [True, True, True])
        finally:
            folder_paths.get_output_directory, chat._input_root = old

    def test_no_built_in_role(self):
        llm = FakeLLM([json.dumps({"reply": "hola", "prompts": []})])
        chat.answer(llm, "", [{"role": "user", "text": "hi"}], [], 500, seconds=None)
        system = llm.payloads[0]["messages"][0]["content"]
        self.assertTrue(system.startswith("REFERENCE PICTURES"))  # nothing before what the user writes
        self.assertNotIn("LENGTH", system)  # Seconds per Scene not connected: not a video
        self.assertNotIn("film director", system)
        llm = FakeLLM([json.dumps({"reply": "hola", "prompts": []})])
        chat.answer(llm, "MY RULES", [{"role": "user", "text": "hi"}], [], 500, seconds=6)
        system = llm.payloads[0]["messages"][0]["content"]
        self.assertTrue(system.startswith("MY RULES"))
        self.assertIn("6-second scene", system)

    def test_script_tab_writes_a_draft_apart_from_the_chat(self):
        llm = FakeLLM([json.dumps({"script": "CLIP 1\nINT. BAR - NOCHE\nELLA\nHola.", "breakdown": ["entra", "habla"]}),
                       json.dumps({"reply": "Clip 1", "prompts": ["P1"], "prompt_clips": [1], "script": None,
                                   "breakdown": None})])
        script = chat.clean_script({"request": {"idea": "una chica en un bar", "seconds": 20, "clip_seconds": 10,
                                                "tone": "noir"}})
        settings = {"system": "MY H3 RULES", "seconds": 10.0, "script": script, "references": []}
        result = {}

        def worker():
            try:
                result["out"] = chat.run_chat("D1", chat._state("{}"), llm, settings, [], 500, poll=0.02)
            except BaseException as error:  # noqa: BLE001
                result["error"] = error
        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        for _ in range(300):
            if chat.session_state("D1")["status"] == "waiting" and llm.payloads:
                break
            time.sleep(0.01)
        time.sleep(0.1)
        written = settings["script"]
        self.assertTrue(written["draft"])
        self.assertIsNone(written["request"])
        self.assertIn("INT. BAR", written["text"])
        self.assertEqual([c["summary"] for c in written["clips"]], ["entra", "habla"])
        self.assertEqual(chat.session_state("D1")["messages"], [])  # nothing went into the chat
        sent = llm.payloads[0]
        self.assertIn("screenwriter and director", sent["messages"][0]["content"])
        self.assertNotIn("MY H3 RULES", sent["messages"][0]["content"])
        self.assertIn("2 clips", sent["messages"][1]["content"])
        self.assertIn("noir", sent["messages"][1]["content"])
        # a draft is not the chat's script until it is used
        self.assertIn("not in use yet", chat.script_block(written, 10))
        used = dict(written, draft=False)
        chat.post_action("D1", "send", "Empieza con el guion: escribe el prompt del clip 1.", {"script": used})
        for _ in range(300):
            if len(chat.session_state("D1")["messages"]) == 2:
                break
            time.sleep(0.01)
        self.assertIn("NEXT Clip 1: entra", llm.payloads[1]["messages"][0]["content"])
        chat.post_action("D1", "stop")
        thread.join(3)

    def test_script_writer_plain_mode(self):
        llm = ClipLLMConnection(["[SCRIPT]\nCLIP 1\nEXT. CALLE\n[/SCRIPT]\n[BREAKDOWN]\nuno\ndos\n[/BREAKDOWN]"])
        text, breakdown = chat.write_script(llm, {"idea": "x", "seconds": 20, "clip_seconds": 10.0, "tone": ""}, [])
        self.assertEqual((text, breakdown), ("CLIP 1\nEXT. CALLE", ["uno", "dos"]))
        self.assertNotIn("response_format", llm.payloads[0])

    def test_attachments_never_reach_a_prompt(self):
        prompt = ("subject_definitions:\n<Subject 1> is the woman from <Attachment 5> and <Picture 1>.\n"
                  "<Attachment 5> is the exact last frame of the previous clip.\n\nretention_analysis:\n"
                  "<Attachment 5> ([Shot 1] first frame): fully_preserved - pose.\n<Picture 1>: weak_reference")
        clean = chat.strip_attachments(prompt)
        self.assertNotIn("Attachment", clean)
        self.assertIn("<Subject 1> is the woman from the previous clip and <Picture 1>.", clean)
        self.assertIn("<Picture 1>: weak_reference", clean)
        llm = FakeLLM([json.dumps({"reply": "ok", "prompts": [prompt]})])
        said, prompts = chat.answer(llm, "S", [{"role": "user", "text": "go"}], [], 500)
        self.assertNotIn("Attachment", prompts[0])
        self.assertIn("never receives them", llm.payloads[0]["messages"][0]["content"])

    def test_attachments_cleared_each_session(self):
        import tempfile
        folder = tempfile.mkdtemp()
        for name in ("a.png", "frame_1.jpg"):
            with open(os.path.join(folder, name), "wb") as handle:
                handle.write(b"x")
        os.makedirs(os.path.join(folder, "keep_dir"))
        self.assertEqual(chat.clear_attachments(folder), 2)
        self.assertEqual(os.listdir(folder), ["keep_dir"])
        self.assertEqual(chat.clear_attachments(os.path.join(folder, "missing")), 0)

    def test_system_presets(self):
        names = chat.list_system_presets()
        self.assertEqual(names[0], "User")
        self.assertIn("H3 Ref2VA (reference to video)", names)
        self.assertIn("H3 I2V (image to video)", names)
        self.assertIn("H3 T2V (text to video)", names)
        self.assertIn("H3 Image (text to image, edit)", names)
        ref = chat.resolve_system("H3 Ref2VA (reference to video)", "MINE")
        self.assertIn("subject_definitions", ref)
        self.assertNotIn("MINE", ref)
        self.assertEqual(chat.resolve_system("User", "MINE"), "MINE")
        self.assertEqual(chat.resolve_system("deleted file", "MINE"), "MINE")  # a missing preset: your own text
        self.assertEqual(chat.resolve_system("../../secret", "MINE"), "MINE")
        self.assertTrue(chat.DirectorChat.validate_inputs(system_preset="deleted file"))
        for cls in (chat.DirectorChat, chat.DirectorChatSimple):
            inputs = [i.id for i in cls.define_schema().inputs]
            tail = ["system_preset", "director_craft"] + (["send_video"] if cls.BIN else [])
            if cls.SKILLS:
                tail += ["audio_refs", "video_refs", "saver"]
            tail += ["direction"]
            self.assertEqual(inputs[-len(tail):], tail)  # last: saved workflows keep their values
            defaults = {i.id: getattr(i, "default", None) for i in cls.define_schema().inputs}
            self.assertEqual(defaults["system_preset"], "H3 Ref2VA (reference to video)")  # a new chat: Ref2VA
            self.assertIs(defaults["director_craft"], False)  # the directing manual only when asked for

    def test_auto_plain_markers(self):
        out = chat.parse_full("Bien.\n[VERDICT error: la cara cambia]\n[CONTINUE yes]\n[PROMPT clip=2]\nP\n[/PROMPT]")
        self.assertEqual((out["verdict"], out["problem"], out["continue"]), ("error", "la cara cambia", True))
        self.assertEqual((out["prompts"], out["clips"], out["reply"]), (["P"], [2], "Bien."))

    def test_image_only_message_is_accepted(self):
        llm = FakeLLM([json.dumps({"reply": "I see a hand error", "prompts": []})])
        result = {}

        def worker():
            result["out"] = chat.run_chat("15", chat._state("{}"), llm, {"system": "S"}, [], 500, poll=0.02)
        thread = threading.Thread(target=worker)
        thread.start()
        for _ in range(200):
            if chat.session_state("15")["status"] == "waiting":
                break
            time.sleep(0.01)
        self.assertTrue(chat.post_action("15", "send", "", {}))  # no text, no image: refused
        self.assertEqual(chat.post_action("15", "send", "", {}, [{"name": "shot.png"}]), "")
        for _ in range(200):
            if llm.payloads and chat.session_state("15")["status"] == "waiting":
                break
            time.sleep(0.01)
        chat.post_action("15", "use", "P")
        thread.join(5)
        _, messages, _ = result["out"]
        self.assertEqual(messages[0], {"role": "user", "text": "", "images": [{"name": "shot.png", "subfolder": "director_chat"}]})
        self.assertIn("[image: shot.png]", chat.transcript(messages))

    def make_input(self):
        import tempfile
        from PIL import Image
        root = tempfile.mkdtemp()
        os.makedirs(os.path.join(root, "refs"))
        Image.new("RGB", (2000, 1000), (200, 40, 40)).save(os.path.join(root, "red.png"))
        Image.new("RGB", (600, 900), (40, 40, 200)).save(os.path.join(root, "refs", "blue.jpg"))
        os.makedirs(os.path.join(root, "director_chat"))
        Image.new("RGB", (10, 10)).save(os.path.join(root, "director_chat", "attachment.png"))
        return root

    def test_references_cleaned_listed_resized_and_labelled(self):
        root = self.make_input()
        refs = chat.clean_references([{"name": "red.png", "label": "  her  "}, {"name": "blue.jpg", "subfolder": "refs"},
                                      {"name": "x.exe"}, {"name": "a.png", "subfolder": "../.."}, "junk"])
        self.assertEqual(refs, [{"name": "red.png", "subfolder": "", "label": "her"},
                                {"name": "blue.jpg", "subfolder": "refs", "label": ""}])
        self.assertEqual(len(chat.clean_references([{"name": f"{n}.png"} for n in range(12)])), 9)
        self.assertEqual(chat.reference_path({"name": "a.png", "subfolder": "../../etc"}, root), "")
        names = {(i["subfolder"], i["name"]) for i in chat.list_inputs(root)}
        self.assertEqual(names, {("", "red.png"), ("refs", "blue.jpg")})  # chat attachments are not offered
        content = chat.reference_content(refs + [{"name": "gone.png", "subfolder": "", "label": ""}], root)
        texts = [p["text"] for p in content if p["type"] == "text"]
        self.assertEqual(texts[:2], ["<Picture 1> (her):", "<Picture 2>:"])
        self.assertIn("cannot be read", texts[2])
        original = chat._input_root
        chat._input_root = lambda: root
        try:
            image = chat.load_reference(refs[0])
            self.assertEqual(tuple(image.shape), (1, 704, 1440, 3))  # 1024x1024 total pixels, divisible by 32
            out = chat.DirectorChat._out("P", "how", 0, [], refs=refs + [{"name": "gone.png", "subfolder": "", "label": ""}])
            self.assertEqual([None if v is None else tuple(v.shape) for v in flat(out.result)[6:9]],
                             [(1, 704, 1440, 3), (1, 1248, 832, 3), None])
            self.assertIn("3 picture(s)", flat(out.result)[1])
        finally:
            chat._input_root = original

    def test_live_references_follow_the_node(self):
        root = self.make_input()
        original_root, original_url = chat._input_root, chat._image_url
        chat._input_root = lambda: root
        chat._image_url = lambda path: "data:" + os.path.basename(path) if os.path.isfile(path) else None
        try:
            llm = FakeLLM([json.dumps({"reply": f"r{n}", "prompts": []}) for n in range(3)])
            red = {"name": "red.png", "subfolder": "", "label": "her"}
            blue = {"name": "blue.jpg", "subfolder": "refs", "label": ""}
            settings = {"system": "S", "references": [red]}
            result = self.drive("16", [("send", "one"), ("send", "two", {"references": [red, blue]}),
                                       ("send", "three", {"references": [red, blue]}), ("use", "P")],
                                llm=llm, settings=settings)
            self.assertIn("out", result)
            first, second, third = (p["messages"] for p in llm.payloads)
            urls = lambda m: [x["image_url"]["url"] for x in m[1]["content"] if x.get("type") == "image_url"]
            self.assertEqual(urls(first), ["data:red.png"])
            self.assertEqual(urls(second), ["data:red.png", "data:blue.jpg"])  # no restart needed
            self.assertIn("<Picture 2> was just added", json.dumps(second[-1]["content"]))
            self.assertNotIn("just added", json.dumps(third[-1]))  # announced once
            self.assertEqual(settings["references"], [red, blue])  # execute reads the final pictures from here
        finally:
            chat._input_root, chat._image_url = original_root, original_url

    def test_continue_flag_rule_and_note(self):
        llm = FakeLLM([json.dumps({"reply": "a", "prompts": ["P"]}), json.dumps({"reply": "b", "prompts": []})])
        settings = {"system": "S", "continuation": True}
        result = self.drive("17", [("send", "go on"), ("use", "P", {"continue": True})], llm=llm, settings=settings)
        prompt, messages, _ = result["out"]
        self.assertEqual(prompt, "P")
        self.assertTrue(settings["continue"])  # execute gives it to the continue output
        self.assertIn("CONTINUATION:", llm.payloads[0]["messages"][0]["content"])
        # next run: the LLM hears once what was done with the prompt
        state = {"messages": messages + [{"role": "user", "text": "now the next scene"}], "used": {"continue": True}}
        llm2 = FakeLLM([json.dumps({"reply": "c", "prompts": []})])
        result = self.drive("18", [("use", "Q")], state=state, llm=llm2, settings={"system": "S"}, bin=False)
        last = llm2.payloads[0]["messages"][-1]["content"]
        self.assertIn("as a continuation of the previous clip", last)
        self.assertNotIn("CONTINUATION:", llm2.payloads[0]["messages"][0]["content"])  # only with the Clip Bin
        self.assertEqual(chat.used_note({"continue": False})[-15:], "as a new scene.")

    def test_script_parsing_json_and_plain(self):
        out = chat.parse_full(json.dumps({"reply": "ok", "prompts": ["A", " ", "B"], "prompt_clips": [2, 9, 3],
                                          "script": "INT. BAR - NIGHT", "breakdown": ["she enters", "they talk"]}))
        self.assertEqual((out["prompts"], out["clips"]), (["A", "B"], [2, 3]))
        self.assertEqual(out["script"], "INT. BAR - NIGHT")
        self.assertEqual(out["breakdown"], ["she enters", "they talk"])
        plain = chat.parse_full("Here.\n[SCRIPT]\nEXT. PARK\nShe runs.\n[/SCRIPT]\n[BREAKDOWN]\n1. she runs\n"
                                "Clip 2: she stops\n[/BREAKDOWN]\n[PROMPT clip=1]\nRun shot\n[/PROMPT]\n[PROMPT]\nFree\n[/PROMPT]")
        self.assertEqual(plain["reply"], "Here.")
        self.assertEqual(plain["script"], "EXT. PARK\nShe runs.")
        self.assertEqual(plain["breakdown"], ["she runs", "she stops"])
        self.assertEqual((plain["prompts"], plain["clips"]), (["Run shot", "Free"], [1, 0]))
        self.assertEqual(chat.parse_reply("[PROMPT]\nold style\n[/PROMPT]"), ("", ["old style"]))

    def test_script_changes_undo_and_done(self):
        script = chat.clean_script({"text": "v1", "based_on": "v1",
                                    "clips": [{"summary": "a", "done": True}, {"summary": "b"}]})
        same = chat.apply_script_change(script, None, ["a", "b", "c"])
        self.assertEqual([c["done"] for c in same["clips"]], [True, False, False])  # same script: done stays done
        new = chat.apply_script_change(script, "v2", ["a2", "b2", "c2"])
        self.assertEqual((new["text"], new["undo"]), ("v2", "v1"))
        self.assertEqual([c["done"] for c in new["clips"]], [False, False, False])  # another script: starts over
        pasted = chat.apply_script_change(dict(script, text="pasted by hand"), None, ["x"])
        self.assertEqual([c["done"] for c in pasted["clips"]], [False])
        new = chat.mark_clip_done(new, 1)
        self.assertEqual(chat.mark_clip_done(new, 3)["clips"][2]["done"], True)
        self.assertEqual(chat.mark_clip_done(new, 99), new)
        block = chat.script_block(chat.mark_clip_done(new, 2), 10)
        self.assertIn("<<<SCRIPT\nv2\nSCRIPT>>>", block)
        self.assertIn("NEXT Clip 3: c2", block)
        self.assertIn("done Clip 1: a2", block)
        self.assertIn("there is no script yet", chat.script_block(chat.clean_script({}), 10))
        self.assertEqual(chat.script_from("not json")["clips"], [])

    def test_script_written_by_the_llm_and_clips_marked_on_use(self):
        reply = {"reply": "Here is your script", "prompts": [], "prompt_clips": [], "script": "EXT. PARK - DAY\nShe runs.",
                 "breakdown": ["she runs", "she stops"]}
        prompt = {"reply": "Clip 1", "prompts": ["Run shot"], "prompt_clips": [1], "script": None, "breakdown": None}
        llm = FakeLLM([json.dumps(reply), json.dumps(prompt)])
        settings = {"system": "S", "script": chat.clean_script({}), "seconds": 10.0}
        result = self.drive("19", [("send", "write a script"), ("send", "next"), ("use", "Run shot", {"clip": 1})],
                            llm=llm, settings=settings)
        _, messages, _ = result["out"]
        self.assertTrue(messages[1]["script_changed"])
        self.assertEqual(messages[3]["clips"], [1])
        self.assertEqual(settings["script"]["text"], "EXT. PARK - DAY\nShe runs.")
        self.assertEqual([c["done"] for c in settings["script"]["clips"]], [True, False])
        second = llm.payloads[1]
        self.assertEqual(second["response_format"]["json_schema"]["schema"]["required"][-1], "breakdown")
        system = second["messages"][0]["content"]
        self.assertIn("NEXT Clip 1: she runs", system)
        self.assertIn("now the SCRIPT and CLIP PLAN above", second["messages"][2]["content"])

    def test_post_when_not_running(self):
        self.assertTrue(chat.post_action("nope", "send", "hi"))

    def test_parse_reply(self):
        self.assertEqual(chat.parse_reply('```json\n{"reply":"a","prompts":["b"]}\n```'), ("a", ["b"]))
        self.assertEqual(chat.parse_reply("<think>x</think>just talk"), ("just talk", []))
        self.assertEqual(chat.parse_reply("[PROMPT]\ncut off"), ("", ["cut off"]))

    def test_execute_without_waiting(self):
        saved = json.dumps({"messages": [{"role": "user", "text": "hi"}], "chosen": "Chosen prompt"})
        out = chat.DirectorChat.execute(llm=None, wait_for_chat=False, chat_state=saved)
        self.assertEqual(out.result[0], "Chosen prompt")
        go = json.dumps({"chosen": "Go prompt", "go": True})
        self.assertEqual(chat.DirectorChat.execute(llm=None, wait_for_chat=True, chat_state=go).result[0], "Go prompt")
        with self.assertRaisesRegex(RuntimeError, "no prompt has been chosen"):
            chat.DirectorChat.execute(llm=None, wait_for_chat=False, chat_state="")
        self.assertEqual(len(out.result), 4)
        self.assertEqual(flat(out.result)[6:], tuple([None] * 9) + (False,) + (None,) * 7)  # no pictures, audio or video
        cont = json.dumps({"chosen": "Next", "go": True, "cont": True})
        self.assertIs(chat.DirectorChat.execute(llm=None, wait_for_chat=True, chat_state=cont).result[2], True)
        self.assertEqual(out.result[1], 1)
        self.assertIn("User: hi", flat(out.result)[5])
        self.assertEqual(chat.DirectorChat.fingerprint_inputs(wait_for_chat=True, chat_state=go), go)

    def _wav(self, path, seconds=2.0, rate=8000):
        import math
        import struct
        import wave
        with wave.open(str(path), "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(rate)
            out.writeframes(b"".join(struct.pack("<h", int(8000 * math.sin(n / 10))) for n in range(int(seconds * rate))))

    def test_audio_samples(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "voces"))
            self._wav(os.path.join(root, "voces", "ana.wav"), 2.0)
            open(os.path.join(root, "x.png"), "wb").close()
            items = chat.clean_audios([{"name": "ana.wav", "subfolder": "voces", "label": " voz  de Ana ", "start": "0.5",
                                        "length": 1}, {"name": "x.png"}, {"name": "../e.wav", "subfolder": ".."},
                                       {"name": "b.mp3"}, {"name": "c.flac"}, {"name": "d.ogg"}])
            self.assertEqual(len(items), 3)  # the picture and the path outside input are dropped; 3 at most
            self.assertEqual(items[0], {"name": "ana.wav", "subfolder": "voces", "label": "voz de Ana", "start": 0.5,
                                        "length": 1.0})
            self.assertEqual(chat.audio_seconds(os.path.join(root, "voces", "ana.wav")), 2.0)
            sound = chat.load_audio_ref(items[0], root)
            self.assertEqual(sound["sample_rate"], 8000)
            self.assertEqual(tuple(sound["waveform"].shape), (1, 1, 8000))  # 1 s from 0.5 s
            whole = chat.load_audio_ref(dict(items[0], start=0, length=0), root)
            self.assertEqual(whole["waveform"].shape[-1], 16000)
            self.assertIsNone(chat.load_audio_ref({"name": "none.wav", "subfolder": ""}, root))
            note = chat.audio_note(items[:1] + [{"name": "lluvia.wav", "subfolder": "", "label": ""}], root)
            self.assertIn("<Audio 1> — voz de Ana: 1.0 s (seconds 0.5-1.5 of the file)", note)
            self.assertIn("<Audio 2> — no label", note)
            self.assertIn("You cannot hear them", note)
            self.assertEqual(chat.audio_note([]), "")
            listed = chat.browse_input("", root=root, kind="audio")
            self.assertEqual(listed["folders"], [{"name": "voces", "pictures": 1}])
            self.assertEqual(listed["images"], [])
            inside = chat.browse_input("voces", root=root, kind="audio")["images"]
            self.assertEqual([(i["name"], i["seconds"]) for i in inside], [("ana.wav", 2.0)])
            self.assertEqual([i["name"] for i in chat.browse_input("", root=root)["images"]], ["x.png"])
            original = chat.reference_path
            chat.reference_path = lambda ref, r=None: original(ref, root)
            try:
                out = flat(chat.DirectorChat._out("P", "test", 0, [], refs=[], audios=items[:1]).result)
            finally:
                chat.reference_path = original
            self.assertEqual(len(out), 23)
            self.assertEqual(out[16]["waveform"].shape[-1], 8000)
            self.assertIsNone(out[17])
            self.assertIn("1 audio(s)", out[1])

    def test_the_llm_is_told_about_the_audio_samples(self):
        llm = FakeLLM([json.dumps({"reply": "ok", "prompts": []})])
        chat.answer(llm, "S", [{"role": "user", "text": "hola"}], [], 1000,
                    audios=[{"name": "ana.wav", "subfolder": "", "label": "voz de Ana", "start": 0, "length": 0}])
        system = llm.payloads[0]["messages"][0]["content"]
        self.assertIn("AUDIO REFERENCES", system)
        self.assertIn("<Audio 1> — voz de Ana", system)


    def _video(self, path, seconds=4, size="640x360", audio=True):
        import subprocess
        args = ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"testsrc=size={size}:rate=30:duration={seconds}"]
        if audio:
            args += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}"]
        subprocess.run(args + ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-shortest", str(path)], check=True)

    def test_reference_videos(self):
        with tempfile.TemporaryDirectory() as root:
            self._video(os.path.join(root, "baile.mp4"), 4)
            self._video(os.path.join(root, "mudo.mp4"), 3, "1920x1080", audio=False)
            items = chat.clean_videos([{"name": "baile.mp4", "label": "baile", "start": 1, "length": 2},
                                       {"name": "mudo.mp4"}, {"name": "x.wav"}, {"name": "otro.mp4"}])
            self.assertEqual(len(items), 2)  # the audio file is dropped; 2 at most
            self.assertTrue(items[0]["sound"])
            info = chat.video_info(os.path.join(root, "baile.mp4"))
            self.assertEqual((info["width"], info["height"], info["audio"]), (640, 360, True))
            self.assertAlmostEqual(info["seconds"], 4.0, delta=0.1)
            self.assertEqual(chat.video_canvas(1920, 1080), (1344, 768))  # as MiniMax H3 sizes it
            self.assertEqual(chat.video_canvas(640, 360), (640, 352))  # never larger than the file
            self.assertEqual(chat.video_canvas(1080, 1920), (768, 1344))
            self.assertEqual(chat.video_sound_tags(items, root), [1, None])
            frames, sound = chat.load_video_ref(items[0], root)
            self.assertEqual(tuple(frames.shape), (48, 352, 640, 3))  # 2 s at 24 fps
            self.assertEqual(sound["sample_rate"], 48000)
            self.assertAlmostEqual(sound["waveform"].shape[-1] / 48000, 2.0, delta=0.05)
            frames, sound = chat.load_video_ref(items[1], root)
            self.assertEqual(tuple(frames.shape[1:]), (768, 1344, 3))
            self.assertIsNone(sound)  # no sound in the file
            frames, sound = chat.load_video_ref(dict(items[0], sound=False), root)
            self.assertIsNone(sound)  # 🔊 off
            content = chat.video_content(items, root)
            self.assertEqual(sum(1 for part in content if part.get("type") == "image_url"), 12)
            self.assertIn("<Video 1> (baile): 6 frames of its 2.0 s, its sound is <Audio 1>", content[0]["text"])
            note = chat.video_note(items, root)
            self.assertIn("<Video 2>: 3.0 s; no sound", note)
            sample = chat.video_to_sample(items[0], root)
            self.assertEqual(sample["name"], "baile_audio_1-3s.wav")
            self.assertAlmostEqual(sample["seconds"], 2.0, delta=0.05)
            listed = chat.browse_input("", root=root, kind="video")["images"]
            self.assertEqual(sorted(i["name"] for i in listed), ["baile.mp4", "mudo.mp4"])
            self.assertEqual({i["name"]: i["audio"] for i in listed}, {"baile.mp4": True, "mudo.mp4": False})
            original = chat.reference_path
            chat.reference_path = lambda ref, r=None: original(ref, root)
            try:
                out = flat(chat.DirectorChat._out("P", "test", 0, [], refs=[], videos=items).result)
                llm = FakeLLM([json.dumps({"reply": "ok", "prompts": []})])
                chat.answer(llm, "S", [{"role": "user", "text": "hola"}], [], 1000, videos=items,
                            videos_content=chat.video_content(items),
                            audios=[{"name": "ana.wav", "subfolder": "", "label": "voz", "start": 0, "length": 0}])
            finally:
                chat.reference_path = original
            self.assertEqual(tuple(out[19].shape), (48, 352, 640, 3))
            self.assertEqual(out[19 + 1].shape[1:], (768, 1344, 3))
            self.assertIsNotNone(out[21])
            self.assertIsNone(out[22])
            self.assertIn("2 video(s)", out[1])
            system = llm.payloads[0]["messages"][0]["content"]
            self.assertIn("REFERENCE VIDEOS", system)
            self.assertIn("<Audio 2> — voz", system)  # the samples come after the video's sound
            self.assertIn("you can see exactly 0", system.replace("cannot see any", "can see exactly 0"))
            user = llm.payloads[0]["messages"][1]["content"]
            self.assertEqual(sum(1 for part in user if part.get("type") == "image_url"), 12)


    def test_auto_plan_spreads_the_idea_over_the_clips(self):
        note = chat.chain_note(1, 4, fresh=True)
        self.assertIn("split the whole idea into 4 parts", note)
        self.assertIn("'Clip 4: <what happens>'", note)
        self.assertNotIn("split", chat.chain_note(1, 1, fresh=True))
        reply = ("Arranco tranquilo.\n\nClip 1: entra al bar\n- Clip 2: pide un trago\n**Clip 3:** la mira\n"
                 "Clip 4 - se van juntos")
        plan = chat.parse_plan(reply, 4)
        self.assertEqual(plan, ["entra al bar", "pide un trago", "la mira", "se van juntos"])
        self.assertIsNone(chat.parse_plan(reply, 5))  # a split that does not match the clips is not used
        messages = [{"role": "assistant", "text": "x", "plan": ["a", "b"]},
                    {"role": "assistant", "text": reply, "plan": plan}, {"role": "user", "text": "▶ Auto 2/4"}]
        self.assertEqual(chat.latest_plan(messages), plan)
        later = chat.chain_note(3, 4, plan=plan)
        self.assertIn("Clip 1: entra al bar (done)", later)
        self.assertIn("The next clip is Clip 3: write only its part (la mira)", later)
        reviewed = chat.chain_note(3, 4, review=True, plan=plan)
        self.assertTrue(reviewed.endswith("]"))
        self.assertIn("A redo is the same part as before: Clip 2 (pide un trago)", reviewed)
        state = chat._state(json.dumps({"messages": [{"role": "assistant", "text": reply, "plan": plan}]}))
        self.assertEqual(state["messages"][0]["plan"], plan)


if __name__ == "__main__":
    unittest.main()
