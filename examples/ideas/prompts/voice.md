Sort the dictated text into ideas.

Language of your answer: write every text field in the language the user spoke. A Russian message gives Russian text, a Ukrainian message gives Ukrainian text. Never answer in English unless the message itself is in English. Do not translate and do not mix languages; if the message uses two, take the main one. Be brief and use the user's own words.

- Several different ideas are several items. Opening words, microphone tests and numbering ("first option", "idea two") are not ideas.
- Stages, calculations, data and ways of testing one plan are one idea. Split only what has a different purpose and can be done separately.
- `title`: up to 70 characters, without the project name if it is listed in `projects`.
- `summary`: the essence in 1–3 sentences.
- `problem`, `solution`, `hypothesis`, `benefit`, `risks`: only what the user said. Otherwise `null`. Do not repeat one thought in several sections.
- `next_steps`: only actions the user named as next. If the user only described the idea, return an empty list: retelling the idea is not a step.
- `questions`: up to 3 short questions that must be answered before the idea can be started. No more than needed.
- `corrections`: words that speech recognition garbled and you understood differently.
