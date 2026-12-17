// Director Chat — Ollama: a 🔄 button that lists the models installed on the Ollama server and writes the one you
// pick into `model`. The field stays plain text, so saved workflows and remote servers keep working as before.
import { app } from "../../scripts/app.js";
import { api } from "../../scripts/api.js";

const NODE = "DirectorChatOllama";
const SPANISH = String(navigator.language || "").toLowerCase().startsWith("es");
const LABEL = SPANISH ? "🔄 Modelos de Ollama" : "🔄 Ollama models";

function widget(node, name) {
    return node.widgets?.find(w => w.name === name);
}

function notify(severity, summary, detail) {
    const toast = app.extensionManager?.toast;
    if (toast?.add) toast.add({ severity, summary, detail, life: 5000 });
    else console.warn(`[Director Chat] ${summary}: ${detail}`);
}

function sizeText(bytes) {
    return bytes > 0 ? ` · ${(bytes / 1e9).toFixed(1)} GB` : "";
}

async function pickModel(node, button, event) {
    const original = button.name;
    button.name = SPANISH ? "⏳ Buscando modelos…" : "⏳ Looking for models…";
    node.setDirtyCanvas(true, true);
    let data;
    try {
        const response = await api.fetchApi("/directorchat/ollama_models", {
            method: "POST",
            body: JSON.stringify({
                server_url: widget(node, "server_url")?.value || "",
                api_key: widget(node, "api_key")?.value || "",
            }),
        });
        data = await response.json();
    } catch (error) {
        data = { ok: false, error: String(error) };
    } finally {
        button.name = original;
        node.setDirtyCanvas(true, true);
    }
    if (!data?.ok) {
        notify("warn", SPANISH ? "Ollama no responde" : "Ollama is not reachable",
            (SPANISH ? "Revisa server_url o escribe el modelo a mano. " : "Check server_url or type the model by hand. ")
            + String(data?.error || "").replace(/^Ollama is not reachable:\s*/, ""));
        return;
    }
    const models = data.models || [];
    if (!models.length) {
        notify("info", SPANISH ? "Sin modelos" : "No models",
            SPANISH ? "Ese servidor de Ollama no tiene modelos instalados (ollama pull …)."
                    : "That Ollama server has no models installed (ollama pull …).");
        return;
    }
    const target = widget(node, "model");
    const items = models.map(m => ({
        content: `${m.vision ? "👁 " : m.vision === false ? "· " : ""}${m.name}${sizeText(m.size)}`
            + (m.name === target?.value ? "  ✓" : ""),
        callback: () => {
            if (!target) return;
            target.value = m.name;
            target.callback?.(m.name);
            node.setDirtyCanvas(true, true);
        },
    }));
    const title = SPANISH ? "Modelos instalados · 👁 = lee imágenes" : "Installed models · 👁 = reads images";
    new LiteGraph.ContextMenu(items, { event: event || app.canvas.last_mouse_event, title });
}

app.registerExtension({
    name: "DirectorChat.OllamaModels",
    async beforeRegisterNodeDef(nodeType, nodeData) {
        if (nodeData?.name !== NODE) return;
        const created = nodeType.prototype.onNodeCreated;
        nodeType.prototype.onNodeCreated = function () {
            const r = created?.apply(this, arguments);
            const button = this.addWidget("button", LABEL, null, (value, canvas, node, pos, event) =>
                pickModel(this, button, event), { serialize: false });
            button.serialize = false;  // a button: nothing to save in the workflow or send in the prompt
            // right under `model`
            const at = this.widgets.indexOf(widget(this, "model"));
            if (at >= 0) {
                this.widgets.splice(this.widgets.indexOf(button), 1);
                this.widgets.splice(at + 1, 0, button);
            }
            this.setSize([Math.max(this.size[0], 320), this.computeSize()[1]]);
            return r;
        };
    },
});
