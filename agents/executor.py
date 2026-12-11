"""Runs the tools the model asks for.

One ToolExecutor is created per question. It applies the sidebar scope to
every call, gives each distinct chunk a single source number for the whole
turn, and keeps the record that goes into the conversation log.
"""
import settings
from agents import tools
from retrieval.paths import find_matching_paths, resolve_file, resolve_folder
from retrieval.scoping import in_folder
from retrieval.search import diverse_search, fetch_all_file_chunks


class ToolExecutor:
    def __init__(self, query_text, folder_path=None, selected_file=None):
        self.query_text = query_text
        self.folder_path = folder_path          # chosen in the sidebar; always applies
        self.selected_file = selected_file      # chosen in the sidebar; always applies
        self.sources = []
        self.retrieved_chunks = []
        self.queries = []
        self._numbers = {}

    # ── Source numbering ──────────────────────────────────
    def register(self, r):
        """Gives each distinct chunk one source number for the whole conversation turn."""
        key = (r.payload.get("file_id"), r.payload.get("chunk_index"), r.payload.get("text", "")[:80])
        if key not in self._numbers:
            self._numbers[key] = len(self._numbers) + 1
            filename = r.payload.get("filename", "unknown")
            folder = r.payload.get("folder_path", "")
            self.sources.append({"index": self._numbers[key], "filename": filename, "folder_path": folder})
            self.retrieved_chunks.append({
                "rank": self._numbers[key],
                "filename": filename,
                "folder_path": folder,
                "file_id": r.payload.get("file_id"),
                "chunk_index": r.payload.get("chunk_index"),
                "page": r.payload.get("page_start"),
                "score": getattr(r, "score", None),
                "text": r.payload.get("text", "")
            })
        return self._numbers[key]

    def show(self, points):
        """The text the model reads: numbered passages with their locations."""
        blocks = []
        for r in points:
            n = self.register(r)
            page = r.payload.get("page_start")
            location = f"{r.payload.get('folder_path', '')}/{r.payload.get('filename', 'unknown')}"
            if page:
                location += f", page/slide {page}"
            blocks.append(f"[{n}] Location: {location}\n{r.payload.get('text', '')}")
        return "\n\n".join(blocks)

    # ── Dispatch ──────────────────────────────────────────
    def run(self, name, args):
        if name == tools.SEARCH_DOCUMENTS:
            return self.search_documents(args)
        if name == tools.FIND_FILES:
            return self.find_files(args)
        if name == tools.READ_FILE:
            return self.read_file(args)
        return f"Unknown tool: {name}"

    # ── The three tools ───────────────────────────────────
    def scoped_search(self, query, folder=None, file_name=None, kind="any"):
        """Returns (points, note). The model may narrow the search, but never
        beyond the folder and file chosen in the sidebar."""
        notes = []
        target_folder = self.folder_path
        if folder:
            resolved = resolve_folder(folder)
            if resolved and (not self.folder_path or in_folder(resolved, self.folder_path)):
                target_folder = resolved
            else:
                notes.append(f"Folder '{folder}' was not found, so the search was not narrowed to it.")
        target_file = self.selected_file
        if file_name and not self.selected_file:
            resolved = resolve_file(file_name)
            if resolved:
                target_file = resolved
            else:
                notes.append(f"File '{file_name}' was not found, so the search was not narrowed to it.")
        return diverse_search(query, target_folder, target_file, kind), " ".join(notes)

    def search_documents(self, args):
        query = (args.get("query") or "").strip() or self.query_text
        self.queries.append(query)
        points, note = self.scoped_search(query, args.get("folder"), args.get("file_name"), args.get("kind") or "any")
        if not points:
            return (note + " " if note else "") + "No matching passages. Try different wording, or remove the folder or file limit."
        return (note + "\n\n" if note else "") + self.show(points)

    def find_files(self, args):
        self.queries.append(f"[file names] {args.get('words', '')}")
        found = find_matching_paths(args.get("words", ""), self.folder_path, min_hits=1)
        return found.strip() or "No folder or file name matches those words."

    def read_file(self, args):
        filename = self.selected_file or resolve_file(args.get("file_name"))
        if not filename:
            return f"No file named '{args.get('file_name')}' was found. Use find_files to check the name."
        self.queries.append(f"[read] {filename}")
        points = fetch_all_file_chunks(filename, self.folder_path)
        if not points:
            return f"'{filename}' has no readable text in the index."
        shown = points[:settings.AGENT_READ_FILE_PARTS]
        text = self.show(shown)
        if len(points) > len(shown):
            text += f"\n\n(Only the first {len(shown)} parts of this file are shown. Use search_documents with file_name to look for something specific in the rest.)"
        return text
