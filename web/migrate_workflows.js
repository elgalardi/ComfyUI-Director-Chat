import { app } from "../../scripts/app.js";

// Workflows made with ComfyUI-VisionPromptAssistant open with Director Chat's nodes: same inputs, same order,
// only the names changed (so both packs can be installed together without clashing).
const RENAMED = {
    H3PromptChat: "DirectorChat",
    H3PromptChatSimple: "DirectorChatSimple",
    PreviewVisionPrompt: "DirectorChatPreview",
    H3OpenRouterModel: "DirectorChatOpenRouter",
    H3LLMModelAPI: "DirectorChatLLMAPI",
    H3OllamaModel: "DirectorChatOllama",
    H3QwenLocalModel: "DirectorChatQwenLocal",
    H3LLMFromCLIP: "DirectorChatLLMFromCLIP",
};

function rename(nodes) {
    for (const node of nodes ?? []) {
        const now = RENAMED[node?.type];
        if (!now) continue;
        node.type = now;
        if (node.properties?.["Node name for S&R"] && RENAMED[node.properties["Node name for S&R"]]) {
            node.properties["Node name for S&R"] = now;
        }
    }
}

app.registerExtension({
    name: "DirectorChat.MigrateWorkflows",
    beforeConfigureGraph(graphData) {
        rename(graphData?.nodes);
        for (const subgraph of graphData?.definitions?.subgraphs ?? []) rename(subgraph?.nodes);
    },
});
