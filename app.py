import base64
import io
import json
import os
import pickle
import time
import uuid
from pathlib import Path

import numpy as np
import streamlit as st
from dotenv import load_dotenv
from google import genai
from google.genai import types
from pptx import Presentation
from pypdf import PdfReader

load_dotenv()
MODEL = os.getenv("GEMINI_MODEL", "gemini-3.6-flash")
EMBED_MODEL = "gemini-embedding-2"

st.set_page_config(page_title="PageTalk", page_icon='assets/icon.png', layout="centered")
BOOK = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 70" fill="#a47cfb">'
        '<path d="M14 2C30 0 42 5 48 14V60C40 52 28 50 14 52Z"/><path d="M86 2C70 0 58 5 52 14V60C60 52 72 50 86 52Z"/>'
        '<path d="M3 10H9V57C24 55 38 57 46 66C32 61 18 61 3 63Z"/><path d="M97 10H91V57C76 55 62 57 54 66C68 61 82 61 97 63Z"/></svg>')
LOGO = f"data:image/svg+xml;base64,{base64.b64encode(BOOK.encode()).decode()}"

st.markdown("""
<style>
.stApp, [data-testid="stHeader"], [data-testid="stBottom"] > div {background:#080815}
.stApp, .stApp p, .stApp li, .stApp h1, .stApp h3 {color:#eceaff}
[data-testid="stSidebar"] {background:#121226}
.brand, .hero {text-align:center}
.brand img {width:80px}
.brand b {display:block;font-size:2rem}
.hero {padding:4rem 0 2rem}
.hero img {width:160px}
.hero h1 {font-size:4.5rem;padding:0}
.brand span, .hero h1 span {color:#a47cfb}
.stApp .hero p {color:#9d9bb8;font-size:1.3rem}
[data-testid="stChatInput"] > div {background:#1d1d36;border:1px solid #45446b;border-radius:40px}
[data-testid="stChatMessage"] {background:#15152b;border-radius:16px}
[data-testid="stChatInputSubmitButton"] {background:#a47cfb;border-radius:50%}
[data-testid="stChatMessage"] p, [data-testid="stChatMessage"] li {font-size:1.08rem;line-height:1.7}
[data-testid="stChatInputSubmitButton"] {background:#7c4dff;color:#fff}
</style>
""", unsafe_allow_html=True)


@st.cache_resource
def get_client():
    return genai.Client()


def with_retry(call):
    for attempt in range(3):
        try:
            return call()
        except Exception as e:
            code = getattr(e, "code", None)
            if code not in (429, 503) or attempt == 2:
                raise
            time.sleep(60 if code == 429 else 10)


def read_pages(file):
    data = io.BytesIO(file.getvalue())
    if file.name.lower().endswith(".pdf"):
        return [("page", i, p.extract_text() or "") for i, p in enumerate(PdfReader(data).pages, 1)]
    pages = []
    for i, slide in enumerate(Presentation(data).slides, 1):
        texts = []
        for shape in slide.shapes:
            if shape.has_text_frame:
                texts.append(shape.text_frame.text)
            elif shape.has_table:
                texts += [c.text for row in shape.table.rows for c in row.cells]
        pages.append(("slide", i, "\n".join(texts)))
    return pages


def embed(texts):
    vectors = []
    for start in range(0, len(texts), 50):
        batch = [types.Content(parts=[types.Part.from_text(text=t)]) for t in texts[start:start + 50]]
        result = with_retry(lambda: get_client().models.embed_content(model=EMBED_MODEL, contents=batch))
        vectors += [e.values for e in result.embeddings]
    v = np.array(vectors, dtype="float32")
    return v / np.linalg.norm(v, axis=1, keepdims=True)


def add_file(chat, file):
    if file.name in chat["files"]:
        return
    chunks = []
    for kind, number, text in read_pages(file):
        for start in range(0, len(text), 1300):
            part = text[start:start + 1500].strip()
            if part:
                chunks.append((f"{file.name}, {kind} {number}", part))
    if not chunks:
        raise ValueError(f"No text found in {file.name}. Scanned files are not supported.")
    vectors = embed([c[1] for c in chunks])
    chat["vectors"] = vectors if chat["vectors"] is None else np.vstack([chat["vectors"], vectors])
    chat["chunks"] += chunks
    chat["files"].append(file.name)


def answer(chat, question, whole_document):
    total = len(chat["chunks"])
    if whole_document:
        picks = np.unique(np.linspace(0, total - 1, min(total, 24)).astype(int))
    else:
        previous = [m["text"] for m in chat["messages"] if m["role"] == "user"][-1:]
        query = embed([" ".join(previous + [question])])[0]
        picks = np.argsort(chat["vectors"] @ query)[::-1][:6]
    context = "\n\n".join(f"[{chat['chunks'][i][0]}]\n{chat['chunks'][i][1]}" for i in picks)
    history = "\n".join(f"{m['role']}: {m['text']}" for m in chat["messages"][-6:])
    prompt = (
        "Answer using only the document context. If the answer is not there, say "
        "'I could not find the answer in the document.' Mention page or slide numbers. "
        "Return JSON with keys 'answer' (markdown string) and 'followups' "
        "(2 short questions the document can answer).\n\n"
        f"Chat so far:\n{history}\n\nContext:\n{context}\n\nQuestion: {question}"
    )
    response = with_retry(lambda: get_client().models.generate_content(
        model=MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(response_mime_type="application/json"),
    ))
    data = json.loads(response.text)
    return data["answer"], data.get("followups", [])[:2]


def new_chat():
    st.session_state.chats.append(
        {"title": "New chat", "messages": [], "files": [], "chunks": [], "vectors": None, "followups": []})
    st.session_state.current = len(st.session_state.chats) - 1


def history_file():
    # Each browser link has its own id, so visitors do not see each other's chats
    try:
        user = uuid.UUID(st.query_params.get("u", "")).hex
    except ValueError:
        user = uuid.uuid4().hex
    st.query_params["u"] = user
    return Path("history_data") / f"{user}.pkl"


def save_history():
    HISTORY.parent.mkdir(exist_ok=True)
    HISTORY.write_bytes(pickle.dumps(st.session_state.chats))


HISTORY = history_file()
if "chats" not in st.session_state:
    if HISTORY.exists():
        st.session_state.chats = pickle.loads(HISTORY.read_bytes())
        st.session_state.current = len(st.session_state.chats) - 1
    else:
        st.session_state.chats = []
        new_chat()

with st.sidebar:
    st.markdown(f'<div class="brand"><img src="{LOGO}"><b>Page<span>Talk</span></b>RAG Book Assistant</div>',
                unsafe_allow_html=True)
    st.button("New chat", icon=":material/add:", on_click=new_chat, width="stretch")
    st.subheader("Chat history")
    for i in reversed(range(len(st.session_state.chats))):
        if st.button(st.session_state.chats[i]["title"], key=f"chat{i}", type="tertiary"):
            st.session_state.current = i
    st.divider()
    with st.popover("Settings", icon=":material/settings:", width="stretch"):
        if st.button("Clear all chats"):
            HISTORY.unlink(missing_ok=True)
            del st.session_state["chats"]
            st.rerun()
    with st.popover("About", icon=":material/info:", width="stretch"):
        st.write("Ask questions about your PDF or PPTX files.")

chat = st.session_state.chats[st.session_state.current]
asked = None

if not chat["messages"]:
    st.markdown(f'<div class="hero"><img src="{LOGO}"><h1>Page<span>Talk</span></h1>'
                '<p>Ask anything about your documents.</p></div>', unsafe_allow_html=True)

for message in chat["messages"]:
    with st.chat_message(message["role"]):
        st.markdown(message["text"])

for n, followup in enumerate(chat["followups"]):
    if st.button(followup, key=f"follow{n}"):
        asked = (followup, False)

if chat["files"]:
    st.caption("Using: " + ", ".join(chat["files"]))

box = st.chat_input("Ask a question...", accept_file="multiple", file_type=["pdf", "pptx"])
new_files = []
if box:
    new_files = box.files
    if box.text:
        asked = (box.text, False)
    else:
        asked = ("Summarise this document in clear bullet points.", True)

if new_files or asked:
    try:
        with st.spinner("Reading and thinking..."):
            for file in new_files:
                add_file(chat, file)
            if asked:
                question, whole = asked
                if not chat["chunks"]:
                    st.warning("Attach a PDF or PPTX first, using the box below.")
                    st.stop()
                text, followups = answer(chat, question, whole)
                if not chat["messages"]:
                    chat["title"] = question[:32]
                chat["messages"] += [{"role": "user", "text": question},
                                     {"role": "assistant", "text": text}]
                chat["followups"] = followups
    except Exception as e:
        st.error(f"Could not finish: {e}")
    else:
        save_history()
        st.rerun()