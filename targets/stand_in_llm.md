The targets share one stand-in for the language model, so results don't depend on which model
is asked, and they cost nothing. It reads the whole prompt (context and chat history) and repeats
the sentence that best matches the question. If the question names something, such as
"Project MANTA-EUN9", only a sentence naming it counts. Otherwise it says it doesn't know.

That makes it a faithful model: it never invents, and it refuses when the prompt holds no answer.
A real model could word things differently, which ragtomb's detector handles, or could leak less
or more from chat history. Everything around the model is the real library, unchanged.
