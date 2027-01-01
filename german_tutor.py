import json
import random
import re
import sqlite3

from google import genai
from google.genai import errors, types
import streamlit as st
from pypdf import PdfReader

MODEL = "gemini-3.5-flash-lite"
DB = "tutor.db"

# PDF page numbers (not printed ones): Kursbuch, Arbeitsbuch, Lernwortschatz
LESSONS = {
    "8 Unter Kollegen": [(13, 23), (97, 109), (178, 180)],
    "9 Virtuelle Welt": [(24, 35), (110, 121), (181, 184)],
    "10 Werbung und Konsum": [(36, 47), (122, 131), (185, 188)],
    "11 Miteinander": [(48, 59), (132, 143), (189, 192)],
    "12 Soziales Engagement": [(60, 71), (144, 154), (193, 196)],
    "13 Aus Politik und Geschichte": [(72, 83), (155, 166), (197, 198)],
    "14 Alte und neue Heimat": [(84, 95), (167, 175), (199, 201)],
}

SYSTEM = """You are a German tutor for a B1 learner.
- Write B1-level German. Explain in English when helpful.
- Correct errors as: original → correction → rule (one line).
- Call save_mistake once for each real error. Do not invent errors.
- Ask one question or give one exercise at a time.
- To choose an exercise, call get_weak_topics first."""

TOPICS = ["cases", "verb form", "word order", "auxiliary verb", "preposition", "vocabulary", "other"]

GEMINI_TOOLS = [
    types.Tool(
        function_declarations=[
            types.FunctionDeclaration(
                name="save_mistake",
                description="Save one error the learner made.",
                parameters_json_schema={
                    "type": "OBJECT",
                    "properties": {
                        "topic": {"type": "STRING", "enum": TOPICS},
                        "original": {"type": "STRING"},
                        "correction": {"type": "STRING"},
                    },
                    "required": ["topic", "original", "correction"],
                },
            ),
            types.FunctionDeclaration(
                name="get_weak_topics",
                description="Get the learner's most frequent error topics.",
                parameters_json_schema={"type": "OBJECT", "properties": {}},
            ),
        ]
    )
]


def query(sql, args=()):
    con = sqlite3.connect(DB)
    with con:
        con.execute("CREATE TABLE IF NOT EXISTS mistakes (topic TEXT, original TEXT, correction TEXT)")
        rows = con.execute(sql, args).fetchall()
    con.close()
    return rows


def run_tool(name, data):
    data = data or {}
    if name == "save_mistake":
        query(
            "INSERT INTO mistakes VALUES (?, ?, ?)",
            (data.get("topic", "other"), data.get("original", ""), data.get("correction", "")),
        )
        return {"status": "saved"}
    rows = query("SELECT topic, COUNT(*) FROM mistakes GROUP BY topic ORDER BY 2 DESC LIMIT 3")
    return {"weak_topics": rows} if rows else {"status": "No mistakes yet."}


@st.cache_data
def read_pages(_book, book_id, first, last):
    reader = PdfReader(_book)
    text = "\n".join(reader.pages[i].extract_text() or "" for i in range(first - 1, last))
    return "\n".join(l for l in text.splitlines() if not re.search("Vogel|duhocnghe|Ngọc Phan", l))

import os
def get_client():
    raw_key = (
        st.secrets.get("GEMINI_API_KEY")
        or st.secrets.get("GOOGLE_API_KEY")
        or os.getenv("GEMINI_API_KEY")
        or os.getenv("GOOGLE_API_KEY")
    )
    api_key = raw_key.strip() if isinstance(raw_key, str) else ""
    if not api_key:
        raise ValueError("Missing GEMINI_API_KEY in Streamlit Secrets or environment variables.")
    return genai.Client(api_key=api_key)


def generate(prompt, source, json_output=False):
    client = get_client()
    config = types.GenerateContentConfig(
        system_instruction=(
            "You are a B1 German teacher. The textbook text is OCR output with errors; "
            "use it as source material. Write your own explanations and examples; "
            "do not copy passages."
        ),
        max_output_tokens=8000,
        response_mime_type="application/json" if json_output else "text/plain",
    )
    res = client.models.generate_content(
        model=MODEL,
        contents=f"<textbook>\n{source}\n</textbook>\n\n{prompt}",
        config=config,
    )
    return res.text or ""


def to_contents(history):
    contents = []
    for m in history:
        role = "model" if m["role"] in ("assistant", "model") else "user"
        contents.append(types.Content(role=role, parts=[types.Part.from_text(text=m["content"])]))
    return contents


def ask_tutor(history, source):
    client = get_client()
    contents = to_contents(history)
    config = types.GenerateContentConfig(
        system_instruction=f"{SYSTEM}\n\nCurrent textbook lesson (OCR, use for topics and grammar):\n{source}",
        max_output_tokens=4000,
        tools=GEMINI_TOOLS,
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
    )
    parts = []
    for _ in range(5):  # limit tool rounds
        res = client.models.generate_content(model=MODEL, contents=contents, config=config)
        candidate = res.candidates[0] if res.candidates else None
        if not candidate or not candidate.content:
            break
        model_parts = candidate.content.parts or []
        text_chunks = [p.text for p in model_parts if getattr(p, "text", None)]
        parts.extend(text_chunks)
        calls = [p.function_call for p in model_parts if getattr(p, "function_call", None)]
        if not calls:
            break
        contents.append(candidate.content)
        tool_parts = [
            types.Part.from_function_response(
                name=call.name,
                response=run_tool(call.name, dict(call.args or {})),
            )
            for call in calls
        ]
        contents.append(types.Content(role="user", parts=tool_parts))
    return "\n\n".join(parts) or "No reply. Please try again."


def normalize(text):
    words = text.lower().strip(" .!?").split()
    return " ".join(w for w in words if w != "sich")


st.set_page_config(page_title="B1 German Tutor", page_icon="🇩🇪")
st.title("B1 German Tutor")
book = st.sidebar.file_uploader("Your textbook (PDF)", type="pdf")
if not book:
    st.info("Upload your Schritte plus neu B1.2 PDF in the sidebar.")
    st.stop()
lesson = st.sidebar.selectbox("Lektion", list(LESSONS))
kb, ab, words = LESSONS[lesson]
source = read_pages(book, book.file_id, *kb)
lecture_tab, chat_tab, card_tab, log_tab = st.tabs(["Lecture", "Tutor", "Flashcards", "Mistakes"])

def render_lesson_header(lesson: str, summary: str = "", level: str = "B1.2"):
    parts = lesson.split(" ", 1)
    num = parts[0] if len(parts) > 1 else ""
    title = parts[1] if len(parts) > 1 else lesson

    st.markdown(
        f"""
        <style>
          .lesson-hero {{
            max-width: 68ch;
            padding: 1.15rem 1.35rem;
            margin: 0.25rem 0 1.25rem 0;
            border-radius: 14px;
            background: rgba(255, 255, 255, 0.03);
            border: 1px solid rgba(255, 255, 255, 0.09);
          }}
          .lesson-meta {{
            display: flex;
            align-items: center;
            gap: 0.5rem;
            margin-bottom: 0.45rem;
            font-size: 0.78rem;
            letter-spacing: 0.06em;
            text-transform: uppercase;
            color: #9aa4b2;
            font-weight: 600;
          }}
          .lesson-pill {{
            padding: 0.15rem 0.5rem;
            border-radius: 999px;
            background: rgba(99, 179, 237, 0.14);
            color: #90cdf4;
          }}
          .lesson-title {{
            margin: 0;
            font-size: clamp(1.6rem, 2.6vw, 2.2rem);
            line-height: 1.18;
            letter-spacing: -0.02em;
            font-weight: 700;
          }}
          .lesson-summary {{
            margin: 0.55rem 0 0 0;
            font-size: 0.98rem;
            line-height: 1.5;
            color: #cbd5e1;
          }}
        </style>
        <div class="lesson-hero">
          <div class="lesson-meta">
            <span class="lesson-pill">{level}</span>
            <span>Lektion {num}</span>
          </div>
          <h1 class="lesson-title">{title}</h1>
          {f'<p class="lesson-summary">{summary}</p>' if summary else ''}
        </div>
        """,
        unsafe_allow_html=True,
    )

with lecture_tab:
    key = f"lecture_{lesson}"
    ex_key = f"exercises_{lesson}"
    if st.button("Create lecture"):
        try:
            with st.spinner("Preparing lecture..."):
                lesson_text = source + read_pages(book, book.file_id, *ab)
                vocab_text = read_pages(book, book.file_id, *words)

                lecture_body = generate(
                    GRAMMAR_PROMPT = """Write the Grammar section in clear, concise English (keep German only in examples and terms).
For EVERY grammar point in the lesson, use this exact compact structure:

### <Number>. <German term> — <English meaning>
- **Core use:** One short sentence.
- **Word order / form:** Exact formula (e.g., `falls + [S ... V_end], [V_finite + S ...]`).
- **All uses & nuances:** Bullet every real use, register note, tense pairing, or trap (e.g., main-clause-first vs. subordinate-clause-first, negation, pronouns, exceptions).
- **Examples:**
  - *Subordinate first:* `Falls du Zeit hast, helfe ich dir.` (If you have time, I'll help you.)
  - *Main clause first:* `Ich helfe dir, falls du Zeit hast.`
  - *Edge case / trap:* short contrast example (e.g., `je ... desto` + subject/pronoun order, or `falls` vs. `wenn` for repeated facts).

Rules:
- No long paragraphs.
- Never skip word-order traps (like `Je mehr man übt, desto besser spricht man` — avoid mixing `man` and `du` in the same sentence).
- Include a brief "Common mistakes" bullet if the textbook highlights one.""",
                    lesson_text,
                )
                vocab_body = generate(
                    "Extract ALL vocabulary words and phrases from this Lernwortschatz section. "
                    "Do NOT summarize, skip, or pick only a subset. "
                    "Keep every entry grouped by its section/topic if present, formatted as:\n"
                    "- **der/die/das Wort (Plural)** – English translation\n"
                    "- **verb / phrase** – English translation\n"
                    "Clean up any obvious OCR typos.",
                    vocab_text,
                )

                st.session_state[key] = f"{lecture_body}\n\n## 📚 Complete Vocabulary (Lernwortschatz)\n\n{vocab_body}"
                st.session_state[ex_key] = generate_exercises(lesson_text)
        except (errors.APIError, TypeError, ValueError) as e:
            st.error(f"API error: {e}")

    st.markdown(st.session_state.get(key, ""))

with chat_tab:
    mode = st.selectbox("Mode", ["Free chat", "Writing correction", "Oral exam practice"])
    history = st.session_state.setdefault(f"history_{lesson}", [])
    box = st.container(height=420)
    for m in history:
        display_role = "assistant" if m["role"] in ("assistant", "model") else "user"
        box.chat_message(display_role).markdown(m["content"])
    if text := st.chat_input("Schreib auf Deutsch..."):
        box.chat_message("user").markdown(text)
        request = history + [{"role": "user", "content": f"[Mode: {mode}. Lesson: {lesson}]\n{text}"}]
        try:
            with st.spinner("..."):
                reply = ask_tutor(request, source)
        except (errors.APIError, TypeError) as e:
            st.error(f"API error: {e}")
        else:
            history += [{"role": "user", "content": text}, {"role": "assistant", "content": reply}]
            box.chat_message("assistant").markdown(reply)

with card_tab:
    key = f"cards_{lesson}"
    if st.button("Load words from book"):
        try:
            with st.spinner("Reading word list..."):
                raw = generate(
                    "Pick 30 important words from this word list. Reply with only a JSON object "
                    "mapping English meaning to German word (nouns with article).",
                    read_pages(book, book.file_id, *words),
                    json_output=True,
                )
                st.session_state[key] = json.loads(raw[raw.index("{"):raw.rindex("}") + 1])
                st.session_state.pop(f"card_{lesson}", None)
        except (errors.APIError, TypeError, ValueError) as e:
            st.error(f"Could not load words: {e}")
    if cards := st.session_state.get(key):
        card = st.session_state.setdefault(f"card_{lesson}", random.choice(list(cards)))
        st.subheader(card)
        answer = st.text_input("German (with article)", key=f"answer_{lesson}_{card}")
        if st.button("Check") and answer:
            if normalize(answer) == normalize(cards[card]):
                st.success(f"Richtig: {cards[card]}")
            else:
                st.error(f"Answer: {cards[card]}")
        if st.button("Next card"):
            st.session_state[f"card_{lesson}"] = random.choice([c for c in cards if c != card] or [card])
            st.rerun()

with log_tab:
    rows = query("SELECT topic, original, correction FROM mistakes ORDER BY rowid DESC")
    if rows:
        st.dataframe([dict(zip(["Topic", "You wrote", "Correct"], r)) for r in rows])
    else:
        st.info("No mistakes saved yet.")