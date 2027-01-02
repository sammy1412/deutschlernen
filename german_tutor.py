import html
import io
import json
import os
import random
import re
import sqlite3

from google import genai
from google.genai import errors, types
from pypdf import PdfReader, PdfWriter
import requests
import streamlit as st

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

DRIVE_PDFS = {
    "textbook": "1Rubi46P0gdl3dwn3xJ9FwD9Vm-JkcK65",
    "kb_solutions": "1-euWAoZ-GpnGPU3sE1citSZLjE5vKXZZ",
    "ab_solutions": "1ftQ6H8FGJC6ev6ZhIQuFlnVdCeCgEjvP",
    "kb_transcripts": "1URRUcINgyZ0CJcnjggHN0SMjO1s9Z2Lf",
    "ab_transcripts": "1a_EPxRTHgOzqT1U_Wb_-gp3QXmJMzV-0",
    "film_transcripts": "1c8XZjmGElagWJ2-5kdmmjrwW0PLqgwHP",
}

DRIVE_AUDIO_LINKS = [
    ("Kursbuch Audio", "https://drive.google.com/drive/folders/1LAlMfYQ3U3i2UygmN8NfKhGExE22Xl_H"),
    ("Arbeitsbuch Audio", "https://drive.google.com/drive/folders/14D7cOhQ8uUurCE7SpjV_j4wwvXcQCBza"),
]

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

GRAMMAR_PROMPT = """Write the Grammar section in clear, concise English (keep German only in examples and terms).
Do NOT include a top-level Lektion title or welcome paragraph.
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
- Include a brief "Common mistakes" bullet if the textbook highlights one."""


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


@st.cache_data(show_spinner="Downloading from Google Drive...")
def download_drive_bytes(file_id: str) -> bytes:
    url = "https://drive.google.com/uc?export=download"
    session = requests.Session()
    resp = session.get(url, params={"id": file_id}, stream=True, timeout=60)
    for k, v in resp.cookies.items():
        if k.startswith("download_warning"):
            resp = session.get(url, params={"id": file_id, "confirm": v}, stream=True, timeout=60)
            break
    resp.raise_for_status()
    data = resp.content
    if data.lstrip().startswith(b"<!DOCTYPE html") or b"<html" in data[:300].lower():
        raise ValueError("Google Drive returned HTML instead of the file (check link sharing or file size).")
    return data


@st.cache_data
def read_pages_from_bytes(pdf_bytes: bytes, first: int, last: int) -> str:
    reader = PdfReader(io.BytesIO(pdf_bytes))
    text = "\n".join(reader.pages[i].extract_text() or "" for i in range(first - 1, last))
    return "\n".join(line for line in text.splitlines() if not re.search("Vogel|duhocnghe|Ngọc Phan", line))


@st.cache_data
def extract_lesson_section_from_bytes(pdf_bytes: bytes, lesson_num: int) -> str:
    reader = PdfReader(io.BytesIO(pdf_bytes))
    full_text = "\n".join(page.extract_text() or "" for page in reader.pages)
    cleaned = "\n".join(
        line for line in full_text.splitlines() if not re.search("Vogel|duhocnghe|Ngọc Phan", line)
    )
    pattern = rf"(Lektion\s+{lesson_num}\b.*?)(?=Lektion\s+{lesson_num + 1}\b|\Z)"
    match = re.search(pattern, cleaned, flags=re.IGNORECASE | re.DOTALL)
    return match.group(1).strip() if match else cleaned


def load_pdf_bytes(key: str, uploaded_file):
    if uploaded_file is not None:
        return uploaded_file.getvalue()
    file_id = DRIVE_PDFS.get(key)
    if not file_id:
        return None
    return download_drive_bytes(file_id)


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


def generate_exercises(source):
    prompt = (
        "Create 3 B1-level interactive exercises based on this lesson. "
        "Include a mix of:\n"
        "- 'choice' (dropdown fill-in-the-blank with options)\n"
        "- 'input' (text input fill-in-the-blank)\n\n"
        "Return ONLY valid JSON matching this schema:\n"
        "{\n"
        '  "exercises": [\n'
        "    {\n"
        '      "title": "Exercise 1: Conjunctions",\n'
        '      "instruction": "Fill in the correct conjunction.",\n'
        '      "type": "choice",\n'
        '      "options": ["während", "bevor", "nachdem"],\n'
        '      "items": [\n'
        '        {"prompt": "___ ich den Computer ausgeschaltet hatte, ging ich nach Hause.", '
        '"answer": "nachdem", "explanation": "Earlier past action uses nachdem."}\n'
        "      ]\n"
        "    }\n"
        "  ]\n"
        "}"
    )
    raw = generate(prompt, source, json_output=True)
    return json.loads(raw[raw.index("{"):raw.rindex("}") + 1])


def extract_vocab(pdf_bytes, first, last):
    client = get_client()
    reader = PdfReader(io.BytesIO(pdf_bytes))
    results = []
    for i in range(first - 1, last):
        writer = PdfWriter()
        writer.add_page(reader.pages[i])
        page = io.BytesIO()
        writer.write(page)
        res = client.models.generate_content(
            model=MODEL,
            contents=[
                types.Part.from_bytes(data=page.getvalue(), mime_type="application/pdf"),
                "Extract ALL vocabulary words and phrases on this Lernwortschatz page, column by column. "
                "Do NOT summarize or skip any. Add a '### heading' only where a section heading is printed. Format:\n"
                "- **der/die/das Wort (Plural)** – English translation\n"
                "- **verb / phrase** – English translation\n"
                "Reply with the list only.",
            ],
            config=types.GenerateContentConfig(max_output_tokens=8000),
        )
        if not res.text or res.candidates[0].finish_reason == types.FinishReason.MAX_TOKENS:
            raise ValueError(f"Incomplete vocabulary on PDF page {i + 1}. Please retry.")
        results.append(res.text)
    return "\n".join(results)


def cards_from_vocab(vocab):
    cards = {}
    for german, english in re.findall(r"^\s*[-*]\s+\*\*(.+?)\*\*\s*[–—:-]\s*(.+?)\s*$", vocab, flags=re.MULTILINE):
        key, n = english, 2
        while key in cards and cards[key] != german:
            key, n = f"{english} ({n})", n + 1
        cards[key] = german
    return cards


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


def strip_plural(word):
    # nouns: "der Einfluss, -e" -> "der Einfluss"
    if re.match(r"(der|die|das)\s", word, flags=re.IGNORECASE):
        return re.split(r"\s*[,(]", word)[0]
    return word


def make_options(cards, card):
    correct = cards[card]
    is_noun = strip_plural(correct) != correct or correct.startswith(("der ", "die ", "das "))
    others = list({w for w in cards.values() if w != correct})
    same = [w for w in others if w.startswith(("der ", "die ", "das ")) == is_noun]
    pool = same if len(same) >= 3 else others
    options = random.sample(pool, min(3, len(pool))) + [correct]
    random.shuffle(options)
    return options


def strip_duplicate_lesson_header(markdown_text: str) -> str:
    lines = markdown_text.splitlines()
    if lines and re.match(r"^\s*#{1,3}\s*Lektion\s+\d+", lines[0], flags=re.IGNORECASE):
        lines = lines[1:]
        while lines and not lines[0].strip():
            lines.pop(0)
    return "\n".join(lines).strip()


WORD_RE = r"[A-Za-zÄÖÜäöüß]{4,}"


@st.cache_data(show_spinner="Finding dialogues...")
def find_dialogues(script: str):
    lines = [line.strip() for line in script.splitlines() if line.strip()]
    numbered = "\n".join(f"{i}: {line}" for i, line in enumerate(lines))
    client = get_client()  # keep a reference so the client is not closed mid-request
    res = client.models.generate_content(
        model=MODEL,
        contents=(
            "These are numbered lines of a German listening transcript. Find each separate dialogue or audio text. "
            'Reply only with JSON: [{"title": "short title with track number", "start": 0, "end": 5}] '
            "where start and end are line numbers (inclusive).\n\n" + numbered
        ),
        config=types.GenerateContentConfig(response_mime_type="application/json", max_output_tokens=4000),
    )
    dialogues = []
    for d in json.loads(res.text or "[]"):
        text = "\n".join(lines[int(d["start"]) : int(d["end"]) + 1])
        if len(blank_candidates(text)) >= 10:
            dialogues.append((d["title"], text))
    return dialogues


def blank_candidates(text):
    # skip speaker labels such as "Frau Maier:" at the start of a line
    labels = [m.span() for m in re.finditer(r"^[^:\n]{1,30}:", text, flags=re.MULTILINE)]
    return [m for m in re.finditer(WORD_RE, text) if not any(a <= m.start() < b for a, b in labels)]


@st.cache_data(show_spinner="Choosing B1 words and sentences...")
def hard_targets(text: str):
    client = get_client()
    res = client.models.generate_content(
        model=MODEL,
        contents=(
            "From this German dialogue, choose about 30 listening gap items for a B1 learner: "
            "about 20 single words at B1 level or higher, and about 10 phrases or short sentences (3-8 words). "
            "No A1/A2 words (such as heute, gut, immer, kommen, Arbeit), no names, no speaker labels, no headings. "
            "Copy each item exactly as it appears, within one line. Reply with a JSON array of strings only.\n\n" + text
        ),
        config=types.GenerateContentConfig(response_mime_type="application/json", max_output_tokens=4000),
    )
    return [t.strip(" .,!?…:;") for t in json.loads(res.text or "[]") if isinstance(t, str)]


def make_blanks(text, targets, count):
    labels = [
        m.span()
        for m in re.finditer(r"^(?:(?:Lektion|Folge|Bild|Track)\b.*|[^:\n]{1,30}:)", text, flags=re.MULTILINE)
    ]
    picked = []
    for target in random.sample(targets, len(targets)):
        if len(picked) == count:
            break
        for m in re.finditer(rf"(?<!\w){re.escape(target)}(?!\w)", text) if target else []:
            if not any(a < m.end() and m.start() < b for a, b in labels + picked):
                picked.append(m.span())
                break
    return sorted(picked)


def gap_html(text, spans, uid):
    parts, last = [], 0
    for n, (a, b) in enumerate(spans, 1):
        answer = text[a:b]
        width = min(len(answer) + 3, 45)
        parts.append(html.escape(text[last:a]))
        parts.append(f'<input data-a="{html.escape(answer)}" size="{width}" placeholder="({n})" autocomplete="off">')
        last = b
    parts.append(html.escape(text[last:]))
    body = "".join(parts).replace("\n", "<br>")
    return f"""
<style>
  #{uid} {{ line-height: 2.6; }}
  #{uid} input {{ max-width: 100%; font: inherit; color: inherit; background: rgba(128,128,128,.15);
    border: none; border-bottom: 2px solid #5ea3ff; border-radius: 4px; padding: 0 .4rem; }}
  #{uid} button {{ font: inherit; color: white; background: #d04350; border: none;
    border-radius: 8px; padding: .2rem 1.2rem; cursor: pointer; }}
  #{uid} b {{ color: #74d6a8; margin-left: .3rem; }}
</style>
<div id="{uid}">{body}<br><button type="button">Score</button> <strong></strong></div>
<script>
(() => {{
  const root = document.getElementById("{uid}");
  const clean = s => s.toLowerCase().replace(/[^a-zäöüß0-9 ]/g, "").replace(/\\s+/g, " ").trim();
  root.querySelector("button").onclick = () => {{
    const inputs = root.querySelectorAll("input");
    let right = 0;
    root.querySelectorAll("b").forEach(e => e.remove());
    inputs.forEach(i => {{
      const ok = clean(i.value) === clean(i.dataset.a);
      right += ok;
      i.style.borderBottomColor = ok ? "#74d6a8" : "#f78ca2";
      if (!ok) {{ const b = document.createElement("b"); b.textContent = i.dataset.a; i.after(b); }}
    }});
    root.querySelector("strong").textContent = `Score: ${{right}} / ${{inputs.length}}`;
  }};
}})();
</script>
"""


def blanks_exercise(lesson_num, sources):
    st.subheader("Fill in the blanks")
    label = st.radio("Transcript", list(sources), horizontal=True, key=f"gap_src_{lesson_num}")
    key = f"gap_{lesson_num}_{label}"

    if st.button("Load dialogues", key=f"{key}_load"):
        file_key, upload, use = sources[label]
        try:
            pdf = load_pdf_bytes(file_key, upload) if use or upload else None
            if not pdf:
                st.warning("Enable Drive loading or upload this transcript PDF.")
                return
            st.session_state[key] = find_dialogues(extract_lesson_section_from_bytes(pdf, lesson_num))
        except (errors.APIError, requests.RequestException, TypeError, KeyError, ValueError) as e:
            st.error(f"Could not load dialogues: {e}")

    if key not in st.session_state:
        return
    dialogues = st.session_state[key]
    if not dialogues:
        st.warning("No dialogue with at least 10 words found.")
        return

    i = st.selectbox("Dialogue", range(len(dialogues)), format_func=lambda n: dialogues[n][0], key=f"{key}_pick")
    count = st.slider("Number of blanks", 10, 20, 10, key=f"{key}_count")
    text = dialogues[i][1]
    round_key = f"{key}_{i}_{count}"
    if round_key not in st.session_state:
        try:
            spans = make_blanks(text, hard_targets(text), count)
        except (errors.APIError, TypeError, ValueError) as e:
            st.error(f"Could not create blanks: {e}")
            return
        st.session_state[round_key] = (random.randrange(10**9), spans)
    round_id, spans = st.session_state[round_key]

    if len(spans) < count:
        st.caption(f"Only {len(spans)} suitable blanks in this dialogue.")
    st.html(gap_html(text, spans, f"gap{round_id}"), unsafe_allow_javascript=True)

    if st.button("Try again with new blanks", key=f"{key}_again"):
        del st.session_state[round_key]
        st.rerun()


def apply_ai_design_ui():
    st.markdown(
        """
        <style>
          :root {
            --bg-surface: rgba(255, 255, 255, 0.025);
            --border-subtle: rgba(255, 255, 255, 0.09);
            --accent: #5ea3ff;
            --der: #7cc4fa;
            --die: #f78ca2;
            --das: #74d6a8;
          }
          .block-container {
            max-width: 960px;
            padding-top: 1.75rem;
            padding-bottom: 3rem;
          }
          [data-testid="stSidebar"] {
            border-right: 1px solid var(--border-subtle);
          }
          .stTabs [data-baseweb="tab-list"] {
            gap: 0.5rem;
            border-bottom: 1px solid var(--border-subtle);
          }
          .stTabs [data-baseweb="tab"] {
            padding: 0.55rem 0.9rem;
            border-radius: 8px 8px 0 0;
            font-weight: 500;
          }
          .lesson-hero {
            max-width: 72ch;
            padding: 1.25rem 1.45rem;
            margin: 0.5rem 0 1.25rem 0;
            border-radius: 14px;
            background: linear-gradient(180deg, rgba(94, 163, 255, 0.07), var(--bg-surface));
            border: 1px solid var(--border-subtle);
          }
          .lesson-meta {
            display: flex;
            align-items: center;
            gap: 0.5rem;
            margin-bottom: 0.45rem;
            font-size: 0.78rem;
            letter-spacing: 0.06em;
            text-transform: uppercase;
            color: #9aa4b2;
            font-weight: 600;
          }
          .lesson-pill {
            padding: 0.15rem 0.5rem;
            border-radius: 999px;
            background: rgba(94, 163, 255, 0.16);
            color: #9ecaff;
          }
          .lesson-title {
            margin: 0;
            font-size: clamp(1.6rem, 2.6vw, 2.2rem);
            line-height: 1.18;
            letter-spacing: -0.02em;
            font-weight: 700;
          }
          .lesson-summary {
            margin: 0.55rem 0 0 0;
            font-size: 0.98rem;
            line-height: 1.5;
            color: #cbd5e1;
          }
          .study-card {
            max-width: 72ch;
            background: var(--bg-surface);
            border: 1px solid var(--border-subtle);
            border-left: 3px solid var(--accent);
            border-radius: 12px;
            padding: 1.1rem 1.35rem;
            margin: 0.75rem 0;
          }
          .gender-legend {
            display: flex;
            gap: 1rem;
            font-size: 0.85rem;
            color: #9aa4b2;
            margin-bottom: 0.6rem;
          }
          .gender-der { color: var(--der); font-weight: 600; }
          .gender-die { color: var(--die); font-weight: 600; }
          .gender-das { color: var(--das); font-weight: 600; }
        </style>
        """,
        unsafe_allow_html=True,
    )


def render_lesson_header(lesson: str, summary: str = "", level: str = "B1.2"):
    parts = lesson.split(" ", 1)
    num = parts[0] if len(parts) > 1 else ""
    title = parts[1] if len(parts) > 1 else lesson

    st.markdown(
        f"""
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


st.set_page_config(page_title="B1 German Tutor", page_icon="🇩🇪", layout="wide")
apply_ai_design_ui()
st.title("B1 German Tutor")

use_drive = st.sidebar.toggle("Load PDFs directly from Google Drive", value=True)
book_upload = st.sidebar.file_uploader("Fallback textbook PDF (if Drive fails)", type="pdf")

try:
    book_bytes = load_pdf_bytes("textbook", book_upload) if use_drive or book_upload else None
except (requests.RequestException, ValueError) as e:
    st.sidebar.warning(f"Drive textbook download failed: {e}")
    book_bytes = book_upload.getvalue() if book_upload else None

if not book_bytes:
    st.info("Enable Google Drive loading or upload your Schritte plus neu B1.2 PDF in the sidebar.")
    st.stop()

lesson = st.sidebar.selectbox("Lektion", list(LESSONS))
lesson_num = int(lesson.split()[0])
kb, ab, words = LESSONS[lesson]
source = read_pages_from_bytes(book_bytes, *kb)

with st.sidebar.expander("Fallback uploads (optional)"):
    audio_files = st.file_uploader("Audio tracks (MP3/M4A)", type=["mp3", "m4a"], accept_multiple_files=True)
    kb_solutions_up = st.file_uploader("Lösungen KB (PDF)", type="pdf")
    ab_solutions_up = st.file_uploader("Lösungen AB (PDF)", type="pdf")
    kb_transcripts_up = st.file_uploader("Transkripte KB (PDF)", type="pdf")
    ab_transcripts_up = st.file_uploader("Transkripte AB (PDF)", type="pdf")
    film_transcripts_up = st.file_uploader("Transkripte Filme (PDF)", type="pdf")

lecture_tab, chat_tab, card_tab, listen_tab, log_tab = st.tabs(
    ["Lecture", "Tutor", "Flashcards", "Listening & Lösungen", "Mistakes"]
)

with lecture_tab:
    render_lesson_header(lesson, summary=st.session_state.get(f"hook_{lesson}", ""))
    lecture_key = f"lecture_{lesson}"
    vocab_key = f"vocab_{lesson}"
    ex_key = f"exercises_{lesson}"

    action_col, status_col = st.columns([1, 3], vertical_alignment="center")
    if action_col.button("Create lecture", type="primary"):
        try:
            with st.spinner("Preparing lecture..."):
                lesson_text = source + read_pages_from_bytes(book_bytes, *ab)

                lecture_body = generate(
                    "Write a lecture for this lesson: a 1-sentence focus hook on the first line, "
                    "learning goals, useful phrases, and the grammar section below.\n\n"
                    + GRAMMAR_PROMPT,
                    lesson_text,
                    json_output=False,
                )
                vocab_body = extract_vocab(book_bytes, *words)

                lines = lecture_body.splitlines()
                first_line = lines[0].strip("#* ") if lines else ""
                body_without_hook = "\n".join(lines[1:]).strip() if len(lines) > 1 else lecture_body
                st.session_state[f"hook_{lesson}"] = first_line[:180]
                st.session_state[lecture_key] = strip_duplicate_lesson_header(body_without_hook)
                st.session_state[vocab_key] = vocab_body
                st.session_state[ex_key] = generate_exercises(lesson_text)
        except (errors.APIError, TypeError, ValueError) as e:
            st.error(f"API error: {e}")

    if lecture_key in st.session_state:
        status_col.caption("Cached for this Lektion — switch sections below without re-generating.")

    section = st.radio(
        "Section",
        ["Grammar & Notes", "Vocabulary", "Communication", "Interactive Exercises"],
        horizontal=True,
        label_visibility="collapsed",
    )

    if section == "Grammar & Notes":
        content = st.session_state.get(lecture_key, "")
        if content:
            st.markdown(f'<div class="study-card">{content}</div>' if False else "")
            st.markdown(content)
        else:
            st.info("Click **Create lecture** to generate the grammar guide, vocabulary, and exercises.")

    elif section == "Vocabulary":
        vocab = st.session_state.get(vocab_key, "")
        if vocab:
            st.markdown(
                '<div class="gender-legend">'
                '<span class="gender-der">der (masculine)</span>'
                '<span class="gender-die">die (feminine)</span>'
                '<span class="gender-das">das (neuter)</span>'
                "</div>",
                unsafe_allow_html=True,
            )
            st.markdown(vocab)
        else:
            st.info("Generate the lecture first to extract the full Lernwortschatz.")

    elif section == "Communication":
        comm_key = f"comm_{lesson}"
        if st.button("Create communication guide", key=f"btn_{comm_key}"):
            try:
                with st.spinner("Collecting dialogue themes..."):
                    text = source + read_pages_from_bytes(book_bytes, *ab)
                    try:
                        pdf = load_pdf_bytes("kb_transcripts", kb_transcripts_up) if use_drive or kb_transcripts_up else None
                        if pdf:
                            script = extract_lesson_section_from_bytes(pdf, lesson_num)
                            if script.lower().startswith("lektion"):
                                text += "\n\nDialogue transcripts:\n" + script
                    except (requests.RequestException, ValueError):
                        st.warning("Transcripts could not be loaded, so only the book pages are used.")
                    st.session_state[comm_key] = generate(
                        "List EVERY dialogue theme or everyday situation in this lesson. For each one write:\n"
                        "### <theme in German> — <English>\n"
                        "- one sentence on the situation\n"
                        "- 4-6 useful phrases for normal spoken conversation, each with English\n"
                        "- a short new example dialogue (4 lines, speakers A and B)\n"
                        "Keep it B1 level.",
                        text,
                    )
            except (errors.APIError, TypeError, ValueError) as e:
                st.error(f"API error: {e}")
        if comm_key in st.session_state:
            st.markdown(st.session_state[comm_key])

    else:
        ex_data = st.session_state.get(ex_key)
        if not ex_data:
            st.info("Generate the lecture first to load interactive exercises.")
        else:
            for i, ex in enumerate(ex_data.get("exercises", [])):
                with st.container(border=True):
                    st.subheader(ex.get("title", f"Exercise {i + 1}"))
                    st.caption(ex.get("instruction", ""))
                    for j, item in enumerate(ex.get("items", [])):
                        w_key = f"{lesson}_ex_{i}_{j}"
                        if ex.get("type") == "choice":
                            user_ans = st.selectbox(
                                item["prompt"],
                                ["— choose —"] + ex.get("options", []),
                                key=w_key,
                            )
                        else:
                            user_ans = st.text_input(item["prompt"], key=w_key)

                        if st.button("Check", key=f"btn_{w_key}"):
                            if not user_ans or user_ans == "— choose —":
                                st.warning("Please enter or choose an answer first.")
                            elif normalize(user_ans) == normalize(item["answer"]):
                                st.success(f"Richtig! {item.get('explanation', '')}")
                            else:
                                st.error(f"Correct answer: **{item['answer']}** — {item.get('explanation', '')}")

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
    if st.button("Load words from book", type="primary"):
        try:
            with st.spinner("Reading word list..."):
                vocab = st.session_state.get(f"vocab_{lesson}") or extract_vocab(book_bytes, *words)
                st.session_state[f"vocab_{lesson}"] = vocab
                st.session_state[key] = cards_from_vocab(vocab)
                st.session_state.pop(f"card_{lesson}", None)
                st.session_state.pop(f"mc_card_{lesson}", None)
        except (errors.APIError, TypeError, ValueError) as e:
            st.error(f"Could not load words: {e}")

    if cards := st.session_state.get(key):
        st.caption(f"{len(cards)} cards")
        mc_mode, type_mode = st.tabs(["1. Multiple choice", "2. Typing"])
        legend = (
            '<div class="gender-legend">'
            '<span class="gender-der">der</span>'
            '<span class="gender-die">die</span>'
            '<span class="gender-das">das</span>'
            "</div>"
        )

        with mc_mode:
            mc_key = f"mc_card_{lesson}"
            if mc_key not in st.session_state:
                first = random.choice(list(cards))
                st.session_state[mc_key] = (first, make_options(cards, first))
            card, options = st.session_state[mc_key]
            with st.container(border=True):
                st.markdown(legend, unsafe_allow_html=True)
                st.subheader(card)
                choice = st.radio("Choose the German word", options, index=None, key=f"mc_{lesson}_{card}")
                if choice == cards[card]:
                    st.success(f"Richtig: {cards[card]}")
                elif choice is not None:
                    st.error(f"Answer: {cards[card]}")
                if st.button("Next card", key=f"mc_next_{lesson}"):
                    following = random.choice([c for c in cards if c != card] or [card])
                    st.session_state[mc_key] = (following, make_options(cards, following))
                    st.session_state.pop(f"mc_{lesson}_{following}", None)
                    st.rerun()

        with type_mode:
            card = st.session_state.setdefault(f"card_{lesson}", random.choice(list(cards)))
            with st.container(border=True):
                st.markdown(legend, unsafe_allow_html=True)
                st.subheader(card)
                answer = st.text_input("German (with article)", key=f"answer_{lesson}_{card}")
                c1, c2 = st.columns(2)
                if c1.button("Check", key=f"type_check_{lesson}") and answer:
                    if normalize(strip_plural(answer)) == normalize(strip_plural(cards[card])):
                        st.success(f"Richtig: {cards[card]}")
                    else:
                        st.error(f"Answer: {cards[card]}")
                if c2.button("Next card", key=f"type_next_{lesson}"):
                    st.session_state[f"card_{lesson}"] = random.choice([c for c in cards if c != card] or [card])
                    st.rerun()

with listen_tab:
    render_lesson_header(lesson, summary="Audio folders, transcripts & answer keys (filtered to this Lektion)")

    st.subheader("Audio Folders & Tracks")
    cols = st.columns(len(DRIVE_AUDIO_LINKS))
    for col, (label, url) in zip(cols, DRIVE_AUDIO_LINKS):
        col.link_button(f"Open {label}", url, use_container_width=True)

    if audio_files:
        selected = st.selectbox("Choose uploaded track", audio_files, format_func=lambda f: f.name)
        st.audio(selected)
    else:
        st.caption("Direct MP3 listing requires Drive API credentials; use the buttons above or upload local MP3s in the sidebar fallback.")

    blanks_exercise(
        lesson_num,
        {
            "Kursbuch": ("kb_transcripts", kb_transcripts_up, use_drive),
            "Arbeitsbuch": ("ab_transcripts", ab_transcripts_up, use_drive),
        },
    )

    doc_specs = [
        ("kb_transcripts", "Kursbuch Transkripte", kb_transcripts_up),
        ("ab_transcripts", "Arbeitsbuch Transkripte", ab_transcripts_up),
        ("film_transcripts", "Filme Transkripte", film_transcripts_up),
        ("kb_solutions", "Kursbuch Lösungen", kb_solutions_up),
        ("ab_solutions", "Arbeitsbuch Lösungen", ab_solutions_up),
    ]

    for key_name, label, upload in doc_specs:
        try:
            pdf_bytes = load_pdf_bytes(key_name, upload) if use_drive or upload else None
        except (requests.RequestException, ValueError) as e:
            st.warning(f"Could not download {label}: {e}")
            continue
        if not pdf_bytes:
            continue
        with st.expander(f"{label} — Lektion {lesson_num}"):
            try:
                section = extract_lesson_section_from_bytes(pdf_bytes, lesson_num)
                st.text_area(label, section, height=300, label_visibility="collapsed")
            except (requests.RequestException, ValueError) as e:
                st.error(f"Could not load {label}: {e}")

with log_tab:
    rows = query("SELECT topic, original, correction FROM mistakes ORDER BY rowid DESC")
    if rows:
        topics = [r[0] for r in rows]
        top_topic = max(set(topics), key=topics.count)
        m1, m2, m3 = st.columns(3)
        m1.metric("Saved mistakes", len(rows))
        m2.metric("Most common topic", top_topic)
        m3.metric("Distinct topics", len(set(topics)))
        st.dataframe([dict(zip(["Topic", "You wrote", "Correct"], r)) for r in rows], use_container_width=True)
    else:
        st.info("No mistakes saved yet.")