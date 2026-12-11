"""Classic RAG: one search, then one answer. Used for whole-file overviews and
as the fallback when the agent cannot run."""
import clients
import settings
from retrieval import prompts
from retrieval.intent import is_location_question, is_overview_question, is_search_query
from retrieval.paths import find_matching_paths
from retrieval.search import fetch_all_file_chunks, search


def _chat(messages, temperature):
    response = clients.get_openai().chat.completions.create(
        model=settings.ANSWER_MODEL,
        messages=messages,
        temperature=temperature
    )
    return response.choices[0].message.content


def rewrite_query(question, history):
    """Rewrite a follow-up as a standalone search query, using recent turns."""
    if not history:
        return question
    recent = history[-4:]
    history_text = "\n".join([f"{m.role}: {m.content}" for m in recent])
    return _chat([{"role": "user", "content": prompts.rewrite_prompt(history_text, question)}], 0).strip()


def _result(answer, search_query, sources=None, retrieved_chunks=None):
    return {
        "answer": answer,
        "sources": sources or [],
        "rewritten_query": search_query,
        "retrieved_chunks": retrieved_chunks or [],
        "model": settings.ANSWER_MODEL
    }


def classic_answer(query_text, folder_path=None, selected_file=None, history=None):
    if history is None:
        history = []

    # The UI sends the question being asked as the last history item too. Drop
    # it so the query rewriter and the model don't see the same question twice.
    if history and history[-1].role == "user" and history[-1].content.strip() in query_text:
        history = history[:-1]

    search_query = query_text

    if not is_search_query(query_text):
        answer = _chat([{"role": "user", "content": prompts.small_talk_prompt(query_text)}], 0.7)
        return _result(answer, search_query)

    # Use full-file retrieval for overview questions.
    overview_mode = bool(selected_file and is_overview_question(query_text))
    if overview_mode:
        results = fetch_all_file_chunks(selected_file, folder_path)
        print(f"Overview mode: fetched {len(results)} chunks from {selected_file}")
    else:
        search_query = rewrite_query(query_text, history) if history else query_text
        results = search(search_query, folder_path, selected_file)

    if not results:
        return _result(prompts.NO_RESULTS_MESSAGE, search_query)

    context = ""
    sources = []
    retrieved_chunks = []
    seen_files = set()
    i = 0

    for r in results:
        chunk_text = r.payload.get("text", "")
        filename = r.payload.get("filename", "unknown")
        folder = r.payload.get("folder_path", "")
        chunk_index = r.payload.get("chunk_index")
        file_id = r.payload.get("file_id")
        # Every chunk now starts with its file name and page, so two different
        # chunks can share their first words. Compare the whole text.
        file_key = (filename, chunk_text)

        if file_key in seen_files:
            continue
        seen_files.add(file_key)

        i += 1
        # Tell the model where each source lives, so it can answer "where is..."
        page = r.payload.get("page_start")
        location = f"{folder}/{filename}" + (f", page/slide {page}" if page else "")
        context += f"\n[{i}] Location: {location}\n{chunk_text}\n"
        sources.append({
            "index": i,
            "filename": filename,
            "folder_path": folder
        })
        retrieved_chunks.append({
            "rank": i,
            "filename": filename,
            "folder_path": folder,
            "file_id": file_id,
            "chunk_index": chunk_index,
            # Scroll results used for overview mode do not have similarity scores.
            "score": getattr(r, "score", None),
            "text": chunk_text
        })

    messages = []
    for m in history[-6:]:
        messages.append({"role": m.role, "content": m.content})

    if overview_mode:
        instruction = prompts.overview_instruction(selected_file)
    else:
        instruction = prompts.answer_instruction()

    path_matches = ""
    if not overview_mode and is_location_question(query_text):
        path_matches = find_matching_paths(search_query, folder_path)

    messages.append({
        "role": "user",
        "content": prompts.final_prompt(instruction, path_matches, context, query_text)
    })

    return _result(_chat(messages, 0), search_query, sources, retrieved_chunks)
