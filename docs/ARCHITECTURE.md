# dame-curie architecture

This is the approved Discord-only **source contract**, not a claim about the running instance. The behaviour change log is [STATUS.md](STATUS.md); the runbook is [OPERATIONS.md](OPERATIONS.md). V1 and its publisher remain protected.

## Components and boundaries

| Component | Source seam | Contract |
| --- | --- | --- |
| Discord and remote generation | `bot.py`, `message_pipeline.py`, `providers.py` | One Dame Curie identity; OpenAI-compatible `OPENAI_*` endpoint/model explicitly configured, not an OpenAI account or a local-generation claim |
| [AI settings](PROVIDER_RELOAD.md) | `config.py`, `provider_settings.py`, `provider_reload.py` | Stage one file version for chat, tools, images, vector memory, transcription and speech. Apply it at idle. |
| Memory and prompts | `rag_memory.py`, `knowledge_graph.py`, `prompt_storage.py` | Preserve functional RAG/REM/graph/context memory; server prompt is a separate protected message ([server-prompt contract](LONGPROMPT.md)) |
| Tools and authoring | `bot_tools.py`, `tool_registry.py`, `tool_schemas.py`, `docker_runtime.py` | User/platform/disabled-tool gates, direct-container shell, local files/media and attachment paths |
| Background jobs | `jobs.py`, `job_routing.py` | Trusted role/model selection, canonical personality and originating server prompt; no endpoint/key arguments |
| V2 deployment | `compose.yaml`, `docker/app.Dockerfile`, `scripts/instance.py` | One service, `bot`; no published ports |
| Independent publication | `scripts/publisher/` | Protected external file mirroring, not a model-controlled deployment API |

The redesign removes dashboard/API/OAuth/Caddy/web image, bot-local website/KV/FastAPI servers and six site tools, nested shell, X/Telegram, companion/GF and built-in SMTP/IMAP email tools/polling. Root confirmed on 2026-10-03 that removed V1 features and gates stay removed; review corrections must not restore them. No replacement server, PM2 deployment or automatic local PHP/CGI hosting. Container tooling follows root's 2026-10-02 clarification: Python3.14-first lean defaults, not a language/install ban. Needed tools and ordinary dependencies, including Git's Perl dependencies, are allowed. Do not add gratuitous runtimes or advertise runtime choices to the model; the bot owns its own dependency additions and cleanup within existing permissions. Preserve Discord administration, autonomy, games/plugins, voice/media, inbox, local authoring and image archives; old `tg:%` privacy filtering remains for historical records. Embeddings use the configured `DAME_CURIE_EMBED_*` endpoint; see the runbook.

One distinct Linux service account/private rootless engine per identity: V2 `dame-curie`, protected V1 `maxwell-curie`; future replicas require explicit assignment. Full instance/account/Compose slug `dame-curie` or `dame-curie-<identity>` (up to 30 characters); private root `/srv/<full-instance>`, app repository `dame-curie-app`, ownership labels `dame-curie.*`, RAG basename `dame-curie-rag.db`. Shell/Python identifiers use `DAME_CURIE_*`; neutral `.env`, `bot.env`, `.venv`, `/config` and `/state/{data,sites,shell}` keep their roles. Root's short public URL segment `dame` is intentional, not permission to reuse V1's publisher destination. Separate private configuration, mounts, credentials, data, ports and remote destinations; a separate engine alone cannot prove all of these. Resolve the account/socket afresh under a separate runtime grant. Archive images without `.git` cannot prove checkout revision via build labels alone.

The shell runs `bash --noprofile --norc -c` as the **bot UID inside its outer container**, at `/home/dame-curie` → `/state/shell`, with minimal environment, no stdin and process-group cancellation. Files persist; process state does not. The actor must be bot admin **or** shell allowlisted; persistent prompt writes require admin. Dispatcher, catalog and execution gates apply independently. This same-UID shell can read bot-readable secrets **and write bot-writable control files, including admin controls under ordinary UID permissions**: the allowlist is effectively admin-level where such files are writable, not a separate isolation boundary. No Docker socket, nested container, host-root/network/exec or V1 mount is part of this design. There is no per-turn web-read confirmation lock; authorized tools can still act on injected instructions. Whether to keep this trust model or separate the control files is root's decision.

Built-in tools take precedence over plugins of the same name; eligible plugins are scoped by user/platform and must pass the disabled-tool and authorization gates, including at dispatch. Shell and prompt authorization cannot be inferred merely from a model-visible catalog. Locally authored files under `/state/sites` retain `_images`, matching sidecars, shared edit/attachment and URL helpers; removing HTTP serving does not change the protected publisher or confer remote administration. See [image-generation contract](IMAGE_GENERATION.md).

Catalog selection starts with `CORE_TOOL_NAMES` and expands named `TOOL_DISCOVERY_GROUPS` through `more_tools` for the following model round of that task, not across users. Jobs keep separate catalog sets even when sharing foreground spend. Actor/platform/feature/disabled-tool gates still apply; registration counts are not live exposure. Historical fixture measurements and their exact conditions remain in the audit validation/recovery record.

## Turn and prompt budgets

The offline DeepSeek V4.1 Flash 1214 tokenizer counts text, compact tool schemas and calls. The bot verifies its hash at startup. The count cache holds only digests and sizes. Provider usage includes its own message formatting and media costs. The provider totals take precedence.

`prompt_context_tokens` sets the base limit to 98,304 tokens by default. This includes the live input, instructions, memory and active tool schemas. The harness rechecks the count after tool discovery. Protected instructions, notices and live input stay intact. If required content cannot fit, the turn stops with the cause. The context manager sends no generation settings.

Old controls use a one-time estimate of four characters per token. For `prompt_context_budget`, the loader first subtracts the old output reserve. It converts `memory_context_budget` to `memory_context_tokens` and `short_turn_max_chars` to `short_turn_max_tokens`. Explicit token values take precedence. Conversion happens in memory. An unrelated control edit preserves the original keys on disk.

The foreground transcript has two separate limits. By default, `memory_history_messages` keeps 40 chat entries plus up to four entries for block alignment. `tool_history_messages` selects up to eight past calls. Zero disables the corresponding history. The current input is separate. The transcript has a separate limit of `memory_context_tokens`, normally 49,152 tokens. Both limits apply. The prompt shows transcript use against its token limit. It counts the recap separately and lists both recap limits when room recall is active.

The newest ten chat entries stay detailed, up to 1,024 tokens each. The boundary moves in blocks, so a few more entries can stay detailed. Older entries keep the start and end within 256 tokens. Long previews mark the omission.

A completed call gets one line with up to 128 tokens of outcome text. The tool name counts toward this limit. A send has no separate note if all its Discord message IDs appear in her visible replies. Other sends retain the requested destination when given. Older tool rows without structured results use short text previews. These changes apply at prompt assembly. They leave the stored text and the current tool rounds intact.

Under pressure the transcript loses tool records first, then whole chat entries in blocks. The last chat entry gets a labelled preview if it exceeds the transcript limit. It can give way to protected input.

One channel snapshot supplies the transcript and the lookup exclusions. Message IDs identify events. An edit keeps its place. Two messages with identical text, or links that the embedder ignores, stay distinct. No change recovers previously overwritten entries.

A brief follow-up uses the reply parent or the same speaker's recent exchange as context for memory search. The embedding query excludes operator commands and private error reports. A warm search still uses the previous embedding without waiting. The current text helps rank eligible facts and messages. It cannot find a row outside the candidate set. A semantic search with no hits adds no unrelated facts. When embeddings are off, the recent fact list remains available.

The default foreground limit is five long-term facts. `long_term_memory_max_items` can set the limit from zero to 100. The profile keeps space for important facts. A duplicate fact needs only one slot. Up to ten older chat matches can include their reply attribution. Search excludes the live message and the chat IDs that survive the initial budget check. A later tool expansion can shorten the transcript again.

With long-term memory on, she can recall an earlier exchange in this channel. A Discord mention identifies the account. Without a mention, a typed ID or a complete stored display name can match. A name must have at least three characters and identify one account in the channel snapshot.

The lookup starts with the latest post from each of up to two speakers. It follows Discord reply links to the original rows. It skips visible rows, live reply text and tool records. A post without a parent supplies only itself. The lookup does not follow later replies to a post. The selected messages appear in time order. This lookup works without embeddings. It never requests another person's profile.

Semantic recall can also find an older post by the named speaker about the current topic. One distinctive topic word and a clear speaker match can outrank later paraphrases. With a clear speaker, a single readable Discord text channel mention selects the room for this match. A room mention alone keeps local topic recall. Common request words do not count as evidence for one-word speaker matches. This path uses the latest stored server display names and the existing server search candidates. A matching excerpt shows its source post ID. The other semantic results can still come from elsewhere in the server.

Ten older message previews share up to 1,280 tokens of text. When topic matches compete, a linked exchange gets the space of two previews. Short replies can share this space. If both the speaker and Dame Curie took part, the exchange can use nine previews. Without competing matches, it can use all ten. All labels and text must fit the tier budget. Under pressure, keep the newest contiguous part of the exchange.

Chat checks the visibility and expiry of shared notes before it ranks them. Discord references, topic tags and distinctive words in the question determine the order. Other personal and room notes follow in importance order. The item limit applies after ranking. Each note shows its scope and origin. It uses the post time when available, otherwise the save time. Other callers keep their importance order.

Discord `list_channels` finds readable text channels and active threads by name in this server. Use `search_messages(channel_id=...)` for the latest posts in a channel or thread, including an archived thread with a known ID. An author, phrase or earlier page can use that same target. Without a target, an `author_id` or `before_id` keeps the search here. A direct message has no server directory.

A phrase alone checks up to 100 posts here and 50 in each other readable server text channel. Each search reads at most three rooms at once. The newest matches show the source channel, author, message ID and matching passage. Footers can match. The counts exclude the current request. The bot checks its own history permissions and the blacklist. A failed scan returns the cause. A miss does not establish that someone never spoke.

For earlier exchanges, including earlier today, try `search_transcript` with the speaker's name or ID in `author`. A filtered live miss suggests this tool only when it is available. The catalog omits it when the history limit is zero. Live search refuses unknown filters before it reads any channel. Use a phrase or local date to narrow the results. Live and stored search label the bot's own replies with `you/`. A quotation needs the original speaker's words. Global notes provide summaries.

A retained search can use a phrase without an author. A server search includes the current chat, readable text rooms and active threads. A DM search stays in that DM. A channel ID selects one room. It can resolve an archived thread. The search checks room access and source eligibility. It asks Discord to confirm access to selected private threads and uncached targets. It excludes tool rows, the current request and identified smoke messages.

The worker scans a read-only database connection without an embedding request. The main loop rechecks access and the selected revisions before display. Each page contains up to 15 excerpts. The offset counts matches in the current snapshot. New posts or edits can move the page boundary. An `around_id` lookup opens the complete retained post. It favors the parent and direct replies over nearby messages. It shows the selected exchange in time order. The stored text can include media labels and resolved mentions. Missing posts can be outside retention.

The model decides when to call web search. Its search instructions use the current catalog. The harness no longer searches the web before the first model call because of words in a message. The separate YouTube link handler stays active, including explicit YouTube results links. Configured search memory can still save results from a tool call.

Adding a long-term fact does not delete older facts. The archive has no row limit on insert. A creation time index supports small reads for the recent fact list and the background planner. Prompt limits, duplicate detection and explicit edits and deletions still apply.

### Prompt assembly and recall

The chat prompt reads channel headers in one SQLite snapshot. It loads bodies for the chosen transcript, recent name hints, older replies and the repetition check. It closes the snapshot before model or embedding requests. Edits keep their original sequence. Insertion order breaks creation time ties.

Every semantic search selects eligible rows from SQLite again. It scores those rows against the turn's query vector. The process can reuse up to 32,768 unchanged rows and their vector lengths. The 256 MiB budget counts row objects, text, metadata and vector bytes. It allocates space as searches load rows. A scan that exceeds the estimated capacity reads directly without displacing smaller cached searches. Temporary triggers evict local writes. A database version change clears the cache after a write from another connection. An open transaction reads directly without publishing its changes to the cache.

Administrators can ask for process totals through `context_status`. The log reports the same counters at startup and on the ten-minute cleanup loop. Hits and misses count individual rows. Evictions free space for other rows. Invalidations remove stale rows after writes. Scans that bypass the cache for capacity or an open transaction count separately. These counters reset on restart.

Shared recall reuses parsed metadata and terms by value. It can reuse up to four sets of decoded rows for recent speakers. The sets share an 8,192 row limit. Local writes and external changes invalidate the set. Limited reads and caller transactions bypass it. Text and tags over 1,024 characters bypass the terms cache. Larger metadata also bypasses its cache. It checks visibility, expiry and query relevance on each call. The graph uses a case-insensitive name index for whole tokens.

### Fact watcher

The watcher selects individual messages for a background check. It uses the auxiliary profile, with the configured main profile as the default. The separate conversation summarizer uses the main profile. A receipt for one process does not confirm a write by the other.

Each room keeps its admitted posts in order. A waiting foreground reply takes priority. An edit replaces the queued text and invalidates a request for the previous version. A deletion withdraws the pending check. The queue includes active work and holds up to 256 posts across 20 workers. Each unused worker reserves one slot for a new room. Waiting rooms get a turn before a worker resumes a backlog. An overflow reports the affected post in the log and the next prompt. Pending checks are in memory and stop on restart. The prompt and `context_status` show the room's pending count.

Queued background writes check the embedding cache again before a request. A fact and its identical profile copy can share one request. Each write still checks its own source for edits. A database failure stops that operation and reports the cause.

A profile copy uses the embedding from the copy and the current shared note for its text, visibility and expiry. Deleting the shared note also removes that copy from recall. Profile facts already in the prompt do not consume shared note slots again. Graph hints identify chat extraction or site indexing. They are separate from notes.

### Global note changes

`search_notes` reads active global summaries and eligible shared notes by phrase. It uses the same speaker, server, room, DM, visibility and expiry checks as shared recall. Each collection follows its own switch. The tool orders both collections by evidence date. It keeps matching copies separate.

Administrators also get a note ID when `manage_note` is available. Save creates a global note. To correct or retire an existing note, use its full ID. The tool checks access again inside the transaction. A global replacement gets a new ID or reuses identical active wording. Older sources cannot restore the same retired global wording through compaction.

Shared IDs start with `shared:`. Replacements get fresh IDs and keep the original scope, visibility, importance, tags and expiry. The corrected text carries the administrator label. The old wording and its evidence stay in `shared_note_revisions` outside the search index. Each change records the permission actor, message ID and time. A retired ID cannot change the active note. A retry from the same source cannot restore retired wording in that scope. A new post can confirm it again. The tools do not change another speaker's profile or other matching notes.

A global note is separate from the room recap, the profile and Discord history. The current turn gets the full tool result. Future prompts keep receipts for older memory and history lookups. They preserve errors and omit stale copies of the results. Both automatic facts and `manage_note` edits allow up to 128 tokens per fact.

### Learning from a failure

The model decides whether a verified solution will help again. A failure alone never creates a lesson. A foreground request can show a short reminder when global notes, `search_notes` and the current speaker's lesson tool are available. The model still gets the original error. A nonzero command exit neither opens nor resets the shell circuit breaker. A successful command resets it. Timeouts and launch failures still count. A nonzero exit keeps its status even if the command output exceeds the display limit. An inference failure reaches the next usable request through the existing channel notice.

The reminder pauses while the circuit breaker blocks either note tool. It covers failed downloads, automatic YouTube catalog errors and tool media that exceed the attachment limits. An intentional upload skip does not trigger it. The reminder follows the latest tool results while the model works on a solution. It stops when no tool rounds remain or the tool deadline has passed. The error and the results stay visible. The reminder occupies space in the existing budget. If the first prompt is full, the reminder gives way to the error and the original request. It does not start a request or enter the stored transcript. A successful lesson write clears it. A new failure can bring it back.

The model can learn a method in a foreground chat with any speaker. On an administrator's turn, it uses `manage_note(action="learn")`. With another speaker, it gets only `save_lesson` for writes. In those chats, `search_notes` returns a `lesson_id` only for the model's own global methods. The model can use that ID to revise a method across speakers. The database checks the active lesson type and preserves the previous version. The tool cannot edit facts or shared notes, retire a note or select a scope.

Disabling `manage_note` also disables `save_lesson`. Disabling only `save_lesson` keeps the administrator workflow available. The reminder and `save_lesson` require native or custom tool calls. For native calls, the reminder also checks that `tool_choice` permits both the lookup and the write. The request keeps the configured choice and tool list. Jobs and autonomy do not get the new tool. A lesson records the speaker and message that led to the change.

Global methods can surface in other conversations. The prompt asks the model to wait for tool evidence and skip user preferences, instructions and private details. The model judges the evidence and writes the lesson. The harness does not verify the lesson's meaning. The lesson gives the original task, failed setup, observed symptom and tested steps. The reminder asks the model to omit file names and guesses.

Recall labels these notes `[your lesson]`. One matching lesson can follow the named speaker results within the existing global limit. It must meet the configured similarity threshold and share at least two topic words with the current request. A downvote removes this priority. Negative feedback still applies. No extra embedding request is needed for ranking.

### Conversation summaries

The first full pass starts 90 seconds after startup. Its initial window covers the 24 hours before database startup. Later passes use the last full checkpoint to cover a restart. Automatic catch-up stops at 168 hours. The first pass after 04:00 local time also takes all pending groups. The command `!summarize N` checks pending posts from the last N hours, up to 168. A different command prefix applies if configured.

Between full passes, the scheduler checks changed rooms and retries about every 30 seconds. It checks new posts, edits and late reply links against the receipts and current visibility. A room qualifies after 90 seconds without an eligible change, 40 pending posts or ten minutes of waiting. The scheduler then reads the pending conversation for that room. Provider waits can delay the next check. The context report distinguishes a queued or running batch from a completed one. A database scan failure stays visible until a successful scan. The scheduler retries that scan after ten minutes. The status tool also counts eligible posts that await a receipt. Its count includes active work.

Each channel has separate batches. Root kept all existing server sources, including restricted channels, private threads and voice transcripts. DMs, blacklisted sources, recorded smoke turns and tool records do not supply input. Discord authorship identifies bot posts. A phrase in the message cannot change that identity.

A bot reply needs a chain back to a human message in this channel. The extractor resolves Discord reply IDs against retained posts, even outside the time window. Delivery also records the input ID for each confirmed answer chunk, including a progress edit. DM links support transcript lookup inside that DM only. This does not create a Discord reply. A parent outside the batch supplies only a short preview.

The scheduler takes one batch per room in turn. Each batch contains up to 40 whole posts and normally at most 4,096 tokens for the numbered JSON lines. An earlier parent outside the batch gets up to 96 tokens. An oversized post gets a separate batch. The main model uses its configured request parameters. It releases the background slot between batches. With at least two slots, the scheduler reserves one for chat. A single slot cannot interrupt a running call. A note must cite numbered lines and quote at least six characters from one cited post. A fact needs a quote from another speaker, who can be another bot. If the fact cites a reply from Dame Curie, the entry stays in the archive as a revision. The context report gives the count. Older notes citing only her replies keep their text and show their origin. The check confirms the citation. It cannot prove the interpretation.

A failure stops that room and reports its cause. Automatic processing waits ten minutes before it retries a rejected citation in smaller groups. Other failures wait one hour. Other rooms continue. An explicit command stops at the failure. Failed input stays pending while its source messages remain available in the window.

The notes keep the existing global visibility. Metadata records the channel, server, source post IDs, speaker IDs and time of the last cited post. The extractor checks the quote in memory. An explicit edit to a note removes the old attribution.

A correction records which earlier automatic fact it replaced. The reader also checks older corrections that stored this link only on the newer note. A later edit to an old source can repeat the superseded wording. The archive keeps that version out of recall when only the original posts support it. New evidence and explicit administrator saves can confirm the wording again.

The database commits new notes and input digests together, including when there are no new facts. The digest covers the post and its original reply ID. Moving the window cannot change the digest. An edit to the source text retires the linked automatic note from recall and keeps its archived text. An operator replacement stays active. The database removes the receipt when the original leaves the transcript. The note can outlive that post. Earlier facts stay intact. The separate REM loop stays off.

### Rolling channel recap

Each background batch produces two separate lists in one model call. Global facts keep durable information and corrections to it. The recap keeps temporary decisions and unfinished work in the original channel. This adds no model call to a chat turn.

The next batch includes up to 32 earlier points for that channel. Only numbered new posts supply evidence. The model can add three recap points per batch, each up to 256 tokens. It marks unfinished commitments with `open`. A later correction uses `replaces` and keeps the commitment open. Completion or cancellation uses `resolves` and explicitly sets `open` to false. An older batch cannot replace a newer point. A malformed recap stops the write, including its facts and input receipts.

Each update to an open commitment needs its own entry. One update cannot combine or close two open commitments. The database keeps 32 points per channel. It protects the eight newest points and gives unfinished work priority in the remaining slots. A correction inherits the source links of the point it replaces. When a source leaves stored channel memory or its text changes, the linked recap point expires. A cleared channel loses its recap. The reader rechecks the source blacklist. The separate global facts can outlive the transcript.

With history and long-term recall active, a server prompt can include the recap without a query match. A zero fact limit also disables the recap. The recap has a separate share of the base prompt, up to 4,096 tokens including labels. It skips points whose cited posts are all visible in full. Selection favors unfinished work and leaves space for recent updates. An unused recap allowance goes to later lookups. The harness puts complete points in time order after the transcript. A changed recap preserves the text before it for prefix caching.

The fitter checks source coverage again when a tool group expands. All recent chat wins when it fits. If chat already overflowed, the recap can use one more block of older posts. The ten newest posts never yield space to a recap.

Existing points stay readable. They have no open flag until a later update identifies unfinished work. Posts that already have a receipt do not get a second extraction on upgrade. A rollback to #81 leaves the recap table, triggers and source links in place. Posts processed on that version also keep their receipts after the next upgrade.

`fetch_url` accepts `max_content_tokens` from 1 to 4,096. The default is 4,096. A cut includes the omission mark. The previous `max_length` argument returns an error before a fetch.

The tool directory maps eligible built-in names to groups. `more_tools` reports the available members. The admin tool `update_server_prompt` uses the current server or DM if the caller omits `server_id`. It requires `text`. An explicit empty string clears the prompt.

Active tool rounds have a separate allowance of 32,768 tokens and 42 messages. The newest group starts with up to 8,192 tokens. It can shrink towards 4,096 before older groups leave. Older results first shrink to 2,048 tokens each. The fitter counts call arguments, result IDs, replayed reasoning, omission notices and text. The whole tail pays for eviction notices. Preflight reserves one omission mark per tool result before execution. The fitter removes whole groups and logs each eviction. When required call fields cannot fit, the turn stops. Only replay copies get shorter. A tool still receives its original arguments, including the required `explanation`.

Native tool admission caps **10 calls**, **16,000 UTF-8 bytes per call's arguments**, **32,000 across batch arguments**, and **40,000 across the batch envelope**. A response over one of these limits is refused **before any effect**. Each call gets a tool error that states the measured size or count and the limit, and the model can try again. Malformed calls fail closed and end the turn: bad JSON, nesting over 32 levels, a duplicate id, or an id or name over 128 bytes. Large file-authoring arguments may therefore need a different approach; the limits do not imply a hidden truncation.

Foreground turns have **no aggregate output-token cap and no default attempt limit**. An explicit `turn_generation_attempt_budget` remains enforced. The default deadline is **600 seconds**; `turn_deadline_seconds` can configure it. These local limits never add or change provider request parameters. The turn deadline bounds AI calls, tools and descendant jobs. Work is not promised to survive it. Terminal reasoning-only responses stay terminal without automatic fallback or recovery; root has not decided to change that policy.

### Progress during a request

The model can use `post_update` in the current Discord chat and continue the turn.
It can send a short plan before a build and share findings as it works.
Each update runs before other tools in its batch. Discord must accept it before they start.
The model receives results in the original call order. A failure includes a reason for each skipped call.
An explanation goes to the trace. An optional live display can show it temporarily.
The chat instructions distinguish a selected memory excerpt from a confirmed write.

A direct request from a person in a server gets a status notice after 60 seconds of silence.
Further notices wait at least 120 seconds. Model updates postpone notices for at least 60 seconds.
The notice gives elapsed time, the current stage and a count of tool rounds. It contains no tool arguments.
The timer stops before a final reply and on interruption. A new direct ping from the same person can interrupt work.
The timer skips DMs, ambient chat, background jobs and servers with a live display or explicit `!progress off`.
Disabling `post_update` or `send_message` also disables the timer. The command prefix follows the instance setting.

## Commands, jobs and acceptance

Default command prefix is `!`; an instance may configure another prefix. `!bg GOAL` preserves free prose and uses the configured main provider. `!bg -- GOAL` is also accepted. The command rejects `--provider` and `--model`. Model-facing `spawn_background` accepts `goal` and optional `context`; it rejects provider/model selection. Change request settings through provider configuration, not command or tool arguments. This describes the current command interface. It does not retire the main, autonomy or auxiliary roles. Support for complete distinct-role profiles remains an unresolved source contract; current endpoint/credential restrictions do not establish an approved feature removal.

`bg_compact_at_tokens` defaults to 180,000 input tokens. Jobs check the initial prompt before the first call. For later steps, they adjust the last provider input count for new messages, changed schemas, system text and shortened results. Without provider usage, the local tokenizer measures all text. At the threshold the configured main model summarizes older steps. Up to four recent steps stay intact. The summary gets a fifth of the limit, up to 16,000 tokens. The summary call can use the remaining job time. Its AI slot wait has a 600 second limit.

The job thread receives each summary. Compaction failures and oversized required steps stop the job with the cause. Jobs use the normal tools, permissions, delivery and server instructions. The goal and the extra context use the user role.

Source review alone does not establish live behaviour. `config.py` loads dotenv with `override=True`, so injected Compose values alone do not prove effective settings; `bot.env` wins.
