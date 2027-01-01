pip install streamlit anthropic pypdf
streamlit run german_tutor.py
import json
import random
import re
import sqlite3
from pathlib import Path

import anthropic
import streamlit as st
from pypdf import PdfReader

MODEL = "claude-sonnet-5-6"
DB = "tutor.db"
BOOK = Path(__file__).with_name("Schritte_plus_neu_B1_2.pdf")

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

TOOLS = [
    {
        "name": "save_mistake",
        "description": "Save one error the learner made.",
        "input_schema": {
            "type": "object",
            "properties": {
                "topic": {"type": "string", "enum": TOPICS},
                "original": {"type": "string"},
                "correction": {"type": "string"},
            },
            "required": ["topic", "original", "correction"],
        },
    },
    {
        "name": "get_weak_topics",
        "description": "Get the learner's most frequent error topics.",
        "input_schema": {"type": "object", "properties": {}},
    },
]


def query(sql, args=()):
    con = sqlite3.connect(DB)
    with con:
        con.execute("CREATE TABLE IF NOT EXISTS mistakes (topic TEXT, original TEXT, correction TEXT)")
        rows = con.execute(sql, args).fetchall()
    con.close()
    return rows


def run_tool(name, data):
    if name == "save_mistake":
        query("INSERT INTO mistakes VALUES (?, ?, ?)",
              (data.get("topic", "other"), data.get("original", ""), data.get("correction", "")))
        return "saved"
    rows = query("SELECT topic, COUNT(*) FROM mistakes GROUP BY topic ORDER BY 2 DESC LIMIT 3")
    return str(rows) if rows else "No mistakes yet."


@st.cache_data
def read_pages(first, last):
    reader = PdfReader(BOOK)
    text = "\n".join(reader.pages[i].extract_text() or "" for i in range(first - 1, last))
    return "\n".join(l for l in text.splitlines() if not re.search("Vogel|duhocnghe|Ngọc Phan", l))


def generate(prompt, source):
    res = anthropic.Anthropic().messages.create(
        model=MODEL, max_tokens=8000,
        system="You are a B1 German teacher. The textbook text is OCR output with errors; "
               "use it as source material. Write your own explanations and examples; "
               "do not copy passages.",
        messages=[{"role": "user", "content": f"<textbook>\n{source}\n</textbook>\n\n{prompt}"}],
    )
    return "".join(b.text for b in res.content if b.type == "text")


def ask_tutor(history, source):
    client = anthropic.Anthropic()
    messages = list(history)
    parts = []
    for _ in range(5):  # limit tool rounds
        res = client.messages.create(
            model=MODEL, max_tokens=4000, system=f"{SYSTEM}\n\nCurrent textbook lesson (OCR, use for topics and grammar):\n{source}", tools=TOOLS, messages=messages
        )
        parts += [b.text for b in res.content if b.type == "text"]
        if res.stop_reason != "tool_use":
            break
        messages.append({"role": "assistant", "content": res.content})
        messages.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": b.id, "content": run_tool(b.name, b.input)}
            for b in res.content if b.type == "tool_use"
        ]})
    return "\n\n".join(parts) or "No reply. Please try again."


def normalize(text):
    words = text.lower().strip(" .!?").split()
    return " ".join(w for w in words if w != "sich")


st.set_page_config(page_title="B1 German Tutor", page_icon="🇩🇪")
st.title("B1 German Tutor")
if not BOOK.exists():
    st.error(f"Put {BOOK.name} in the same folder as this app.")
    st.stop()
lesson = st.sidebar.selectbox("Lektion", list(LESSONS))
kb, ab, words = LESSONS[lesson]
source = read_pages(*kb)
lecture_tab, chat_tab, card_tab, log_tab = st.tabs(["Lecture", "Tutor", "Flashcards", "Mistakes"])

with lecture_tab:
    key = f"lecture_{lesson}"
    if st.button("Create lecture"):
        try:
            with st.spinner("Preparing lecture..."):
                st.session_state[key] = generate(
                    "Write a lecture for this lesson: goals, key vocabulary, each grammar point "
                    "explained in English with German examples, useful phrases, then 5 exercises "
                    "with answers at the end.", source + read_pages(*ab))
        except (anthropic.AnthropicError, TypeError) as e:
            st.error(f"API error: {e}")
    st.markdown(st.session_state.get(key, ""))

with chat_tab:
    mode = st.selectbox("Mode", ["Free chat", "Writing correction", "Oral exam practice"])
    history = st.session_state.setdefault(f"history_{lesson}", [])
    box = st.container(height=420)
    for m in history:
        box.chat_message(m["role"]).markdown(m["content"])
    if text := st.chat_input("Schreib auf Deutsch..."):
        box.chat_message("user").markdown(text)
        request = history + [{"role": "user", "content": f"[Mode: {mode}. Lesson: {lesson}]\n{text}"}]
        try:
            with st.spinner("..."):
                reply = ask_tutor(request, source)
        except (anthropic.AnthropicError, TypeError) as e:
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
                    'Pick 30 important words from this word list. Reply with only a JSON object '
                    'mapping English meaning to German word (nouns with article).', read_pages(*words))
                st.session_state[key] = json.loads(raw[raw.index("{"):raw.rindex("}") + 1])
                st.session_state.pop(f"card_{lesson}", None)
        except (anthropic.AnthropicError, TypeError, ValueError) as e:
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