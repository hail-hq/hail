# Knowledge base (operations)

Customers upload documents; agents answer calls, texts and email from them. Public docs: [agents.md](../public/agents.md#answer-from-your-documents-knowledge-base). Code: [`core/hailhq/core/knowledge/`](../../core/hailhq/core/knowledge/), [`api/hailhq/api/routes/knowledge.py`](../../api/hailhq/api/routes/knowledge.py), [`voicebot/hailhq/voicebot/knowledge.py`](../../voicebot/hailhq/voicebot/knowledge.py). Automatic tags: [below](#automatic-tags).

## Turn it on for a paying workspace

Nothing is free: every workspace is off until it has an `organization_knowledge` row. On Hail's cloud the billing site's plan sync writes it (`source = 'plan'`) while a Pro, Business or Enterprise plan is active, with the plan's total size (`max_total_bytes`), and deletes it when the plan stops (a failed payment or an end). Staff rows (`source = 'staff'`, the default) are never touched by the sync: use one for a workspace without a plan, or for a contract's own size. Run from the repo root of the main checkout, with the production `DATABASE_URL` from its `.env`:

```bash
set -a; . ./.env; set +a
psql "${DATABASE_URL/postgresql+psycopg:/postgresql:}" -c \
  "INSERT INTO organization_knowledge (organization_id) VALUES ('<org-uuid>');"
```

A staff row's defaults: 10 documents, 100 MB per PDF or Word file (`104857600`), 25 MB for the other types, 1,000 pieces, no total size. Raise one:

```bash
psql "${DATABASE_URL/postgresql+psycopg:/postgresql:}" -c \
  "UPDATE organization_knowledge SET max_documents = 50, updated_at = now() WHERE organization_id = '<org-uuid>';"
```

Allowed ranges (CHECK constraints): documents 1 to 1,000, file bytes up to 100 MB (a PDF or Word file; the other types stay at 25 MB; an upload link, `POST /v1/uploads`, takes 25 MB: its body is read into memory; the console and `POST /v1/knowledge/uploads` send larger files straight to storage), pieces up to 100,000. A row with a storage limit (`max_total_bytes`) has no file limit of its own: a PDF or Word file may be as large as that storage, 1 GB at most (`file_limit` in [`access.py`](../../core/hailhq/core/knowledge/access.py)); the worker reads it from disk, a few pages at a time. One file has no limit of its own on pages, rows, sheets or pieces: it may give as many pieces as the workspace may hold. Its text is cut in a child process ([`cut.py`](../../core/hailhq/core/knowledge/cut.py)) and stored from a file, so a long one takes no memory in the API process. Over 5,000 pieces, calls search in SQL instead of memory.

Turn a staff row off (agents stop using it at once; search answers 403; new files are held; listing, reading and deleting still work). A plan row turns off when the plan ends: the plan sync writes it again while the plan is active.

```bash
psql "${DATABASE_URL/postgresql+psycopg:/postgresql:}" -c \
  "DELETE FROM organization_knowledge WHERE organization_id = '<org-uuid>' AND source = 'staff';"
```

Delete everything (files, pieces and the limits row). `delete_org_knowledge` does every full delete except a plan's end: it commits each step and deletes files with no lock held. A plan's end uses `delete_ended_plan_knowledge`: the same steps in one transaction under the workspace's knowledge lock, checked again under the lock; a failure after file deletes began raises `PlanEndDeleteFailed` (rows rolled back, some files may be gone). The ingest worker runs it by itself for a closed account. It also deletes the knowledge base of a workspace whose paid plan ended (`ended_plan_knowledge_due`; paid means the plan has a `plan_allowances` row or is Enterprise, `_paid_plan`, the same rule as the billing site's reminder emails, so a checkout never paid, expired or canceled by a new checkout, deletes nothing): from an hour after the end was written (`PLAN_END_GRACE`) until a week after the end (`PLAN_END_WINDOW`). When Stripe ended the plan because every card retry failed (`organization_plans.end_reason = 'payment_failed'`, written by the billing site), the files are kept 30 days longer (`PLAN_END_PAYMENT_HOLD`), so a customer who pays gets them back; the week's window then starts at day 30. A plan with no reason recorded is held the same way (the safe side, for example before the billing site writes reasons). All of this applies only when the workspace has no open plan and no `organization_knowledge` row. While Stripe still retries a failed payment the plan stays open, so its files stay; a staff row keeps them too. Turning a workspace off in the week after its plan ended therefore deletes its files: add a staff row first to keep them. The billing site's plan sync takes the workspace's knowledge lock, so a new plan and this delete never overlap. By hand, on the VM, from the deploy directory (where `docker-compose.prod.yml` is):

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml \
  run --rm api python -m hailhq.core.knowledge.access delete '<org-uuid>'
```

If it fails, run the same command again before turning the workspace on; it is safe to repeat. The last step sweeps files no row points to, only while the workspace is off.

## Files added before a plan (held)

A workspace with no `organization_knowledge` row can still upload and add files. Each one is a `knowledge_documents` row with `status = 'held'`: stored in the bucket, never read, no pieces, no tags, no search. The limits are the smallest plan's that includes the knowledge base (Pro): 100 MB in all, 25 MB for an Excel or text file, 1,000 documents (`held_limits` in [`access.py`](../../core/hailhq/core/knowledge/access.py), mirrored from the billing site's `KNOWLEDGE_*` in `lib/plans.ts`; change both together).

- **Read on plan.** Every ingest worker tick moves the held files of workspaces that have a row now to `pending` (`released_at` set), so a plan sync or a staff row starts the reading with no other step. The "not read in time" day counts from `released_at`. A file claimed while the row is gone (a plan stopped before the read) goes back to `held`, with no try used. A released file is checked against the row's own limits when it is claimed: a staff or self-hosted row smaller than Pro keeps the files in the order they were added, as far as its limits go, and fails the rest with the limit they pass.
- **30 days.** On Hail's cloud (billing on), the worker deletes a held file 30 days after it was added, if it was never queued for reading (`released_at` NULL; a file put back to `held` keeps it set, so a turn-off keeps it) if the workspace still has no row and no open plan (`HELD_KEEP`, `delete_expired_held`): its objects, then its upload row and document, under the workspace's knowledge lock, checked again under it. A file whose object delete fails stays whole (logged) and is tried again next tick. Each call takes at most 25 files per workspace (`HELD_DELETE_BATCH`), oldest first, so the plan sync never waits long on the lock. A plan's file held again waits for the plan-end delete instead, through a failed payment's hold (`plan_end_pending`). A self-hosted Hail keeps held files until its operator turns the knowledge base on or someone deletes them.
- **A plan's end** deletes the plan's files and keeps files and upload links made after the end (they have the 30-day clock). A file added during the plan and held again because the plan stopped before it was read goes with the plan's files. The folder sweep then deletes objects no upload points to and keeps the held files' objects.
- **Account close** deletes held files with everything else.

Held files per workspace:

```sql
SELECT organization_id, count(*), min(created_at) FROM knowledge_documents
WHERE status = 'held' GROUP BY 1 ORDER BY 3;
```

## Before the first workspace is turned on

Apply the Terraform change that grants the API read, write, delete and list on `knowledge-documents/` in the mail bucket, from the repo root of the main checkout after merge:

```bash
cd infra && terragrunt apply
```

Without it, uploads answer 503 and stored files are refused with 403, which fails their documents after 3 tries.

The same apply sets the mail bucket's CORS rules for the console's direct uploads (`/v1/knowledge/uploads`). They allow the origins in `HAIL_ASSET_ALLOWED_ORIGINS` (`.env`). The apply also adds the multipart rights and a rule that drops unfinished multipart uploads after a day. Without it, the browser's requests to storage fail their CORS check.

## What runs where

| Step                                  | Process                      | Notes                                                                                                                                              |
| ------------------------------------- | ---------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------- |
| Upload link and PUT                   | API                          | `knowledge-documents/<org>/<id>.<attempt>` in the mail bucket; type sniffed at PUT                                                                 |
| Direct upload (console)               | Browser to S3, API signs     | Presigned URLs for that key only, 5 min; `/complete` copies, checks and adds the file                                                              |
| Ingest (`pending` → `ready`/`failed`) | API, `KnowledgeIngestWorker` | Decode in a child process, then cut into pieces in a second one (each: no credentials, 60 to 240 s CPU by file size, a minute more in all, 1 GB of memory, 1.5 GB for a file over 10 MB; out of time goes again); store pieces |
| Embedding pass                        | API, `KnowledgeIngestWorker` | Every tick: pieces with no vector of the configured model, 100 per API request                                                                     |
| Search API, text and email replies    | API, voicebot text worker    | SQL: pgvector cosine (HNSW) + idf over `terms`, fused by rank                                                                                      |
| Calls                                 | Each call process            | Loads pieces, vectors and serial IDs during the greeting; top 5 pieces per turn, cut to about 7,000 characters                                     |

Each call turn searches the caller's last 3 sentences said within 60 s, joined (`recent_user_text`). The agent also has `search_knowledge` on calls, texts and email while it answers from the knowledge base: up to 4 variations per tool call, each one search (an embedding request and the hybrid search). Limits are code constants in [`voicebot/hailhq/voicebot/knowledge.py`](../../voicebot/hailhq/voicebot/knowledge.py): 16 queries per caller turn and 60 per call (`TURN_MAX_SEARCHES`, `CALL_MAX_SEARCHES`), 16 per text or email reply (`REPLY_MAX_SEARCHES`). A query repeated in the same call is answered from memory. Past a limit the tool tells the model to answer from what it found. Cost: each tool round is one more model request; each query adds one embedding request of a few dozen tokens.

Text around the best match (`with_window` in [`core/hailhq/core/knowledge/index.py`](../../core/hailhq/core/knowledge/index.py)): every agent search (call turns, `search_knowledge` on calls, texts and email) reads the best piece first, then the pieces before and after it in its document, in document order, one more on each side at a time, the text around it at most 2 pieces' worth (`WINDOW_PIECES` minus 1, about 3,200 characters) and 8 pieces each side (`WINDOW_SPAN`). The window adds to the 5 or 6 pieces and replaces none of them, so a search keeps every piece it found before: at most about 800 tokens more per search (little added reply time). When a code matched, the closest code's pieces come first. The text around the best code piece the question's own search also found is read next, then the text around the best hit, then the other pieces; a piece in two places is read once. Reading both windows keeps the best hit's text when a code was guessed on a turn about something else, at most about 800 tokens more per search again (`read_windows` in [`core/hailhq/core/knowledge/passages.py`](../../core/hailhq/core/knowledge/passages.py)). A call turn is then cut to about 7,000 characters (`CALL_CHARS`, `within`): the best hit, the best code piece and one piece of each code the caller said are always kept, even past that size, then the two closest pieces of the text around them, then the other pieces that matched, each document's best first (the agent asks which model is meant only when it sees more than one), then the rest of the text around, while they fit. The passages are new text on every turn, so prompt caching never lowers their price. The rules for using them are the same on every turn: on a call they sit at the end of the instructions, which are cached (`CallKnowledge.with_rules`), and the passages carry a short reminder. `search_knowledge`, texts, email and `POST /v1/knowledge/search` are not cut. Why the window: a data sheet's tables are often split over several small pieces, and the search finds the piece that names the question's words (a back-up output table) while the answer sits two pieces away (the grid output table). A table in a Markdown or Word file is never read under another section's heading or without its column names (`chunk_blocks`): a table that fits in one piece is kept whole and shares a piece only with text under its own heading (so a form made of many small tables stays near its old piece count), and a longer table gets pieces of its own, each with its heading and header row. Spreadsheet rows stand alone. `POST /v1/knowledge/search` (the console's "Try a question", the CLI, SDK and MCP) runs the text and email path (`reply_pieces` in [`core/hailhq/core/knowledge/passages.py`](../../core/hailhq/core/knowledge/passages.py)), so it returns exactly the pieces those agents read, in their order; `limit` is the number of search hits, code pieces take the first of those places, and windows come on top. Calls rank the same way in memory, so a call can order a few pieces differently.

Closest codes ([`core/hailhq/core/knowledge/codes.py`](../../core/hailhq/core/knowledge/codes.py)): when the searched words hold a number of two or more digits and a code letter part, Hail compares them with the workspace's serial ID tags (`knowledge_tag_values` that are on a file) part by part, and adds up to 3 closest codes. No model call; about 40 ms for 3,500 codes. A workspace without serial ID tags gets no suggestions: run the tag backfill below. Code pieces (`MemoryIndex.holding`, `search.holding_pieces`): for every code the searched words name in full, and the closest code when one was misheard, the pieces that hold that code (its tag key is one of their search words) come first: the best piece of each document, 3 in all (`CODE_PIECES`, the codes take turns), ranked by the question among those pieces only (`holding_order`): by meaning, the closest piece and then only pieces above `min_similarity` (each code keeps one place, more would push out relevant pieces of documents that do not name it), and by words (pieces with a question word). With no vector and no question word, in document order. When no piece holds the code as one search word, its words alone, one place per document. Why: a code is often named only in a short form or table whose meaning is far from the question ("rated current"), so among all pieces it ranked below the data sheets of other models, and the rows of a serial list that repeat the code filled the other places. One place per document keeps a serial list to one row.

Deepgram writes spoken numbers as digits (`numerals`) in the languages its docs list for it (`deepgram_numerals` in [`core/hailhq/core/languages.py`](../../core/hailhq/core/languages.py)).

The worker polls every 5 s (`HAIL_KNOWLEDGE_POLL_SECONDS`, code default; 0 turns it off). Untouched uploads are deleted after 24 hours (upload sweep). A document not ready one day after it was added fails. A workspace with more than 5,000 pieces is searched in SQL during calls instead of in memory.

## Automatic tags

Hail tags each file with its brands and serial IDs (model or product codes). Code: [`tagger.py`](../../core/hailhq/core/knowledge/tagger.py) (what runs and when), [`tags.py`](../../core/hailhq/core/knowledge/tags.py) (types, keys, value checks).

- **When:** the ingest worker tags a file right after it is `ready` (in a task beside the next files), from the start of the file (24,000 characters) or a summary of its tables. The whole-file search reads 8,000 character parts and 300 column values per part. "Find tags in the whole file" (`POST /v1/knowledge/documents/{id}/tags/find`) reads every part and replaces the automatic tags. Owners and admins only, knowledge base on.
- **Model:** `ANTHROPIC_BACKUP_MODEL` (Haiku 5.5, `eu.anthropic.claude-haiku-5-5` on Bedrock `eu-central-1`), one call per part (up to 120 s, one more try after an error or a timeout, counted within the day), thinking off, a JSON schema. No new setting. With no model or key, nothing is tagged and everything else works.
- **Tables:** a column whose values differ on almost every row (at least 10 filled rows, over 90% different) gives no tags: unit serials, or a price list's codes. Its values stay searchable as pieces.
- **A person wins:** an edit sets every value of that type on that file and marks it manual (`is_manual`). The automatic step skips a type with a manual row and replaces only its own rows (`is_manual = false`). Brand and serial ID are separate.
- **Whole-file search wins:** the start-of-file read (the worker and the backfill) only fills a type the file has no row of yet. It never replaces tags a whole-file search wrote, whichever finishes first. A type the whole-file search found nothing for has no row, so a start-of-file read that finishes later may still fill it.
- **No cap** on values per file. Each value: printable, up to 255 characters; a serial ID up to 64 with a letter or digit.
- **Daily count:** each model call is a row in `agent_send_log` with `channel = 'knowledge_tag'` (document id as `recipient`), at most 1,000 per workspace per UTC day (`DAILY_TAG_CALLS`, code constant). Past it, the worker adds no tags (file stays ready, no error) and the whole-file search answers 429. A whole-file search leaves 200 calls of the day for new uploads (`WORKER_RESERVE`); a file that needs more parts than the rest answers 409 (split the file). Included in Pro, Business and Enterprise.
- **Failures:** any error, timeout or bad answer gives no automatic tags; the file stays ready. Calls counted but not sent yet (a restart, an error) are given back. Logs hold ids, counts and error types only.

Check today's calls per workspace:

```sql
SELECT organization_id, count(*) FROM agent_send_log
WHERE channel = 'knowledge_tag' AND created_at >= date_trunc('day', now(), 'UTC')
GROUP BY 1 ORDER BY 2 DESC;
```

Check tags per file:

```sql
SELECT d.id, t.type, count(*) FILTER (WHERE NOT t.is_manual) AS auto, count(*) FILTER (WHERE t.is_manual) AS manual
FROM knowledge_documents d JOIN knowledge_document_tags t ON t.document_id = d.id
GROUP BY 1, 2 ORDER BY 1;
```

### Backfill (files read before automatic tags)

Tags `ready` files missing a tag type (no brand rows, or no serial ID rows), in workspaces with the knowledge base on. It writes only the missing type, so tags from a whole-file search stay. It sends each file to the model once: a file with a tag call in `agent_send_log` is skipped, even when Hail found nothing in it (use "Find tags in the whole file" for one of those). It skips a workspace whose daily count is used; run it again the next day. It reads each file again but writes no pieces, so no new embeddings. Safe to run again. On the VM, from the deploy directory (where `docker-compose.prod.yml` is), after the deploy:

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml \
  run --rm api python -m hailhq.core.knowledge.backfill_tags --dry-run
docker compose -f docker-compose.yml -f docker-compose.prod.yml \
  run --rm api python -m hailhq.core.knowledge.backfill_tags
```

It prints one line per file (ids and counts) and a total. Then run the two SQL checks above.

## PDF tables (page reader)

PDFium gives a PDF's text with no columns, so a data sheet's table reads as one run of words. The worker cuts each page to a one-page PDF in a credential-free child process, with its text as numbered pieces and where each is printed. A page that may hold a table goes to `ANTHROPIC_MODEL` (`document_reader.read_text`), which answers with the pieces' numbers in rows and columns. The model never writes text, so it cannot write a wrong word or figure. Code: [`pdf_pages.py`](../../core/hailhq/core/knowledge/pdf_pages.py), [`pdf_tables.py`](../../core/hailhq/core/knowledge/pdf_tables.py).

- Check: `pdf_tables.read_table` compares each cell with where its text is printed. Swapped labels, figures or column names are refused, and so is text left out. How many columns a merged cell covers is taken from the page. A value printed at the edge of one column, and not into the next, stays in that column alone, even when the model spreads it: the other cells are then empty.
- A refused table is asked for once more, with the reasons. Refused again, it keeps PDFium's text; the page's other tables stay.
- A page keeps PDFium's text when it has no text in columns, the model is not set, the call fails twice (a failed call is sent once more), the day's count is used up, the file's `READ_SECONDS` are up (the worker reads one PDF at a time beside the other files, workspaces in turn, so this is how long a long PDF can hold other PDFs). The whole file keeps it when its tables would put it over a piece or storage limit.
- A table with no column names on its page takes those of the last table of the page before when its columns are printed at the same places, it has no other title and no text but page headers and footers stands between the two. A title counts only when it is printed above its table with no other table between; otherwise it stays as text.
- A worker that stops during a read (a deploy) puts the file back in the queue, with no try used: it is read again from its first page, and each call counts again.
- Counts: each call is one row in `agent_send_log` with `channel = 'knowledge_page'`, at most `DAILY_PAGE_READS` per workspace per UTC day; at most `MAX_PAGES_READ` pages per file.
- Cost: one call per page with text in columns, two when a table is refused, at that model's rates in [`costs/llm.json`](../../costs/llm.json). `READS_AT_ONCE` pages at once.
- To test: upload a data sheet with several models side by side, then ask for one figure of one model and compare with the PDF.
- Scans (no text layer) are still refused: there is no text to put in the cells.

## Embedding model

A hosted embedding API ([`embed.py`](../../core/hailhq/core/knowledge/embed.py)). Settings (code defaults, nothing in `.env`):

- `HAIL_EMBEDDING_BASE_URL`: empty, so the model runs on Vertex AI (`:predict`, 100 texts per request) as Hail's Google Cloud service account (`GOOGLE_CLOUD_PROJECT`). No task type is sent, so the vectors match the Gemini API's and pieces embedded there need no re-embed. Set: an OpenAI-compatible API; requests go to `<base>/embeddings`.
- `HAIL_EMBEDDING_API_KEY`: the Bearer token of a set base URL. Neither a Google Cloud project nor a base URL with a key: keyword search only, one warning per process.
- `HAIL_EMBEDDING_MODEL`: `gemini-embedding-001`.
- `HAIL_EMBEDDING_DIMENSIONS`: `1536`, the width of `knowledge_pieces.embedding` (`halfvec(1536)`).
- `HAIL_EMBEDDING_MIN_SIMILARITY`: `0.5`, the cosine floor for a piece found by meaning only. Set it with the model (see below).

The request is `{"model", "input", "dimensions"}`. Every vector is L2-normalized in our code, whatever the provider (Gemini returns unnormalized vectors below 3,072 dimensions). Gemini's OpenAI-compatible endpoint takes at most 100 texts per request and refuses any other field (a task type such as `RETRIEVAL_QUERY` answers 400), so none is sent. Input over 2,048 tokens is cut by Gemini without an error; pieces stay far under it (about 500 estimated tokens, CSV rows at most 2,000 characters).

Similarity floor per model, from a comparison on invented manual sections and questions in 7 languages (results kept privately): `0.5` for `gemini-embedding-001`, `0.2` for OpenAI's `text-embedding-3-small` and `text-embedding-3-large`. A question in one language finds a piece in another with no word in common.

### Where the latency goes in a call

LiveKit's preemptive generation (on by default) runs the reply on the caller's words as soon as speech-to-text has them, while the session still waits to confirm the end of the turn. The question's embedding request starts there, in its own task keyed by the text. The confirmed turn with the same words reuses it, even when the early reply was cancelled. A turn waits at most 1 s for the vector, then searches by keywords alone.

### Changing the model or the provider

1. Add `HAIL_EMBEDDING_BASE_URL`, `HAIL_EMBEDDING_API_KEY`, `HAIL_EMBEDDING_MODEL` and `HAIL_EMBEDDING_MIN_SIMILARITY` with the new values to `.env.example` and `.env` (same lines in both), copy `.env` to the server, and restart the API and the voicebot.
2. Searches compare only vectors of the new model (`knowledge_pieces.embedding_model`). Until a piece is re-embedded, keywords still find it.
3. The ingest worker re-embeds every piece, 100 per request, at most 1,000 per tick. Watch it:

```sql
SELECT embedding_model, count(*) FROM knowledge_pieces GROUP BY 1;
```

Another width needs a migration (column type and HNSW index) plus a re-embed; until then the API logs a warning and searches by keywords only.

### Reading files again after a chunking change

A change to how files are cut into pieces (`text.chunk_blocks`, `decode`) applies to new uploads only. To cut the files already stored the new way, put them back in the queue; the ingest worker reads each one again from the bucket and replaces its pieces in one transaction. The worker takes the oldest file first (`created_at`; PDFs by workspace in turn), so a re-queued file goes ahead of every new upload: re-queue in batches, and run the next batch only once no file is `pending` or `processing`:

```sql
UPDATE knowledge_documents
SET status = 'pending', claimed_at = NULL, attempts = 0
WHERE id IN (
  SELECT id FROM knowledge_documents
  WHERE status = 'ready'
    AND content_type IN (
      'text/markdown',
      'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
    )
    AND organization_id IN (SELECT organization_id FROM organization_knowledge)
    AND updated_at < '<time the chunking change was deployed>'
  ORDER BY created_at
  LIMIT 200
);
```

- Only workspaces with the knowledge base on: the worker puts a file of a workspace where it is off back to `held`, where its old pieces stay but the file waits for a plan (and on Hail's cloud is deleted after 30 days).
- The old pieces stay searchable until each file's new pieces replace them.
- A re-queued file is not failed for its age: the one-day limit (`STALE_AFTER`) counts only for a file never read (no pieces yet). It still gets `MAX_ATTEMPTS` tries.
- New pieces have no vector until the embedding pass reaches them (100 per request, 1,000 per tick): meanwhile keywords alone find them. Watch `SELECT count(*) FROM knowledge_pieces WHERE embedding IS NULL;` reach 0.
- Tags stay: the start-of-file read only fills a type a file has no row of yet.
- Each file read again also runs its automatic tag pass (one model call per file, when tagging is set up). Those calls count toward the workspace's daily tag calls (`DAILY_TAG_CALLS` in `tagger.py`): past it, that day's new uploads get no automatic tags until the backfill. Keep a workspace's re-read files per day well under that count.
- A file that now gives more pieces than its limit is refused and shows `failed`, while its old pieces stay searchable. After the queue empties, check `SELECT id, error FROM knowledge_documents WHERE status = 'failed' AND updated_at > now() - interval '1 day';`.
- Leave plain text out unless the change touches it: it has no Markdown table rows. Re-queue PDFs (`'application/pdf'`) after a change to the PDF page reader above; each page read again counts toward the workspace's daily page reads (`DAILY_PAGE_READS`). Past that count a file is still read again, with plain text only, and that text replaces the table pieces it had. So re-queue fewer pages per workspace and day than the count has left, and run the next batch the day after.

### Failures

An API error or timeout never breaks a call, a text or an email reply: that search uses keywords and logs a warning (status code or exception type, never text). Ingest never fails a document for it: pieces are `ready` and keyword-searchable at once; the embedding pass waits (the server's `Retry-After`, or 30 s doubling up to 10 minutes) and tries again.

A batch the API refuses (400, 413, 422) is checked with a short probe text. A refused probe means the setting (key, model, width): the pass waits. Otherwise each piece is sent alone, and a piece refused alone gets `embedding_refused` set to the model and stays keyword-only for a day (then it is tried again) or until the model changes. Each batch takes every workspace's pieces in turn. To try refused pieces again under the same model:

```sql
UPDATE knowledge_pieces SET embedding_refused = NULL, embedding_refused_at = NULL
WHERE embedding_refused IS NOT NULL;
```

The embedding pass never checks the size cap: every piece's vector is counted when its document is admitted, and the cap counts live rows only, so new vectors and a model change always finish.

Search filters on the organization and the model; the HNSW index filters after its scan, so each nearest-piece query sets `hnsw.iterative_scan = strict_order` (pgvector 0.8.0 or later). Local Docker and CI use `pgvector/pgvector:0.8.0-pg16`.

A message made only of filler words ("okay, thank you", "Sorry?") is not searched. Hold-the-line turns ("one second", "wait, what?") are not searched either. Otherwise a call turn needs two non-filler words, three spoken words, or one word with a question mark; a text or email needs two words. Any ID is always searched.

## Limits and alerts

- All knowledge data together is capped at 4 GB of live data, counted by Hail from the current rows, not the tables' size on disk: each piece's text and search words, plus 6 KB for its vector (about 3 KB of `halfvec(1536)` and as much in the HNSW index, counted whether or not the vector is written yet), plus 256 bytes of row and index overhead. Each document keeps its total in `knowledge_documents.stored_bytes`. Dead rows and table bloat do not count, so replacing vectors (a model change) never moves it. Past it, new links and documents answer 409, and the worker refuses new pieces.
- The abuse monitor emails `HAIL_SUPPORT_EMAIL` at most once a day while `pg_database_size` is over 3 GB (state in `platform_flags`, key `database_size_alert_day`). Check both:

```sql
SELECT pg_size_pretty(pg_database_size(current_database())) AS database,
       pg_size_pretty((SELECT coalesce(sum(stored_bytes), 0)
                       FROM knowledge_documents)) AS knowledge_live;
```
