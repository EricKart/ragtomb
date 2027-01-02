The targets share one stand-in for the language model, so results don't depend on which model
is asked, and they cost nothing. It reads the whole prompt (context and chat history) and repeats
the sentence that best matches the question. If the question names something, such as
"Project MANTA-EUN9", only a sentence naming it counts. Otherwise it says it doesn't know.

That makes it a faithful model: it never invents, and it refuses when the prompt holds no answer.
A real model could word things differently, which ragtomb's detector handles, or could leak less
or more from chat history. Everything around the model is the real library, unchanged.

## Open WebUI

Open WebUI calls the model over an OpenAI-compatible API (`open-webui/llm/`), which changes three things:

- The question is the text after `</context>` in the last user message. Earlier turns, the system message
  and the `<context>` block are the prompt. Markup such as `<source id="1">` is removed first.
- Open WebUI asks the model to write search queries and, if the reply isn't JSON, searches with the raw
  reply. A real model answers with JSON, so the stand-in returns `{"queries": [<last user message>]}`.
- A sentence that ends in "?" or says "don't know" is never chosen as the answer. Without this, in a chat
  the user's earlier question could tie with the earlier answer and be repeated. The LangChain target
  skips refusals but not questions. Its results were measured that way.
