"""Director Chat: an LLM chat inside ComfyUI that writes and directs prompts, with interchangeable LLM providers.
Ready-made system prompts for MiniMax H3; any other model works with your own system prompt."""
from comfy_api.latest import ComfyExtension, io, ui

from .llm_providers import H3LLMFromCLIP, H3LLMModelAPI, H3OllamaModel, H3OpenRouterModel, H3QwenLocalModel
from .prompt_chat import DirectorChat, DirectorChatReferences, DirectorChatSimple
from .rewriter_node import H3RewriterModel
from .direction_controls import DirectorChatDirectionControls


class DirectorChatPreview(io.ComfyNode):
    """Display a prompt and pass it through unchanged."""

    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="DirectorChatPreview",
            display_name="Director Chat — Prompt Preview",
            category="Director Chat",
            search_aliases=["preview prompt", "show prompt", "show text"],
            description="Shows a prompt without saving it and passes the text through unchanged.",
            inputs=[io.String.Input("prompt", force_input=True)],
            outputs=[io.String.Output("prompt")],
            is_output_node=True,
        )

    @classmethod
    def execute(cls, prompt: str) -> io.NodeOutput:
        return io.NodeOutput(prompt, ui=ui.PreviewText(prompt))


class DirectorChatExtension(ComfyExtension):
    async def get_node_list(self) -> list[type[io.ComfyNode]]:
        return [
            DirectorChat,
            DirectorChatSimple,
            DirectorChatReferences,
            DirectorChatPreview,
            DirectorChatDirectionControls,
            H3OpenRouterModel, H3LLMModelAPI, H3OllamaModel, H3QwenLocalModel, H3LLMFromCLIP, H3RewriterModel,
        ]


async def comfy_entrypoint() -> DirectorChatExtension:
    return DirectorChatExtension()


WEB_DIRECTORY = "./web"
__all__ = ["comfy_entrypoint", "WEB_DIRECTORY"]
