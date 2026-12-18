# Open items

## Discord identity, after #72

Root, 18 December 2026: she uses root's browser token and the identity of a Chrome 152 browser on Linux that root tested on this machine. Discord accepted that login. User agent: `Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36`. The bot stays stopped until then.

- [ ] Add `bot.env` settings for the identity, and pass them to `HeadersContext` (platform `Linux`, browser `chrome`, version 152). A missing setting stops startup with its name.
- [ ] Use the curl_cffi `chrome152` fingerprint. `HeadersContext.impersonate` returns `DEFAULT_CHROME`, which is `chrome154` in curl_cffi 0.17.1, so the code must select `chrome152`.
- [ ] Root changes the account password and puts the new token in `bot.env`. Then deploy and try one login.
- [ ] If Discord revokes the token again, stop the bot and wait for new upstream fingerprints (upstream issue 951).

## GPT Image 2.6 is parked

Root, 6 November 2026: she stays on 2.5 Sunburst as the only image model, because the routing of 2.6 is not trusted yet. The code stays. See [docs/IMAGE_GENERATION.md](docs/IMAGE_GENERATION.md).

- Measured on 5 November 2026 through the local proxy: PNG and an edit returned 200. GIF returned 400 "GIF output is not enabled for this request". An SVG request returned a PNG, and the response said `output_format: png`.
- [ ] When root says: back up `bot.env`, add the 2.6 ID to `IMAGE_GEN_MODELS`, set `IMAGE_GEN_MODEL` and `IMAGE_GEN_FEATURES`, and run `instance.py dame-curie restart`.
- [ ] Test one PNG, one GIF, one SVG and one markup edit in the test channel. Check the five points where the OpenAI pages disagree. Check that one SVG and one GIF reach their public URLs.

## Dirac retirement, left for root

- [ ] Revoke the Dirac bot token, or delete the Dirac application, in the Discord developer portal. Deleting its config file on the host did not revoke the token.
- [ ] Check whether the Dirac publisher left site copies on a remote host. Not verified.

## Last pieces of the local Ollama removal (#71)

Root, 16 December 2026: remove it. The containers, the image, the model volume and the Compose services are gone. Three pieces stay for one release, because `scripts/rollback.sh` to `4434497` needs them. After the next deploy that follows #71, no rollback target needs them:

- [ ] Delete `docker/compose.embeddings-external.yaml`, and `PREVIOUS_EMBED_OVERLAY` in `scripts/instance.py` with its tests.
- [ ] Delete the line `DAME_CURIE_EMBED_MODE=external` in `/srv/dame-curie/deploy.env`. Then remove the setting from `scripts/instance.py`, its tests and the runbook.
- [ ] Remove the unused Docker networks `dame-curie_embeddings` and `dame-curie_model-download`, if they exist.

## Publisher, from #52 and #53

- [ ] The cause of the hang that began between 10 and 12 November 2026, and that root ended on 23 November, is unknown. When the watchdog fires, read the thread stacks in the journal before any change.

## Decided by root on 11 December 2026

- [ ] `send_message` fails when it cannot find its target. Today it posts in the current channel, so a private message can become public.
- [ ] Moderation tools are admin only, in code. `send_file` of shell files stays open.
- Global memory, later: one memory for DMs, groups, channels and servers. Root designs it. No change until then.

## Behaviour

- [ ] Partial batch results. When one native call in a batch fails, mark the calls that succeeded, so she does not run a live call twice. Dame Curie asked for this on 1 November 2026.
- [ ] Tool-call batching, remaining part: the Codex and Claude Code partition (read-only calls in parallel, mutating calls serial in order). Today every call in a batch starts at once, but `shell` takes one bot-wide class lock, so batched shells run serially and one long shell blocks shells in every channel.
- [ ] Recall can duplicate rows that are already in the current-channel transcript.
- [ ] The automatic web search runs on the smoke-task preamble text and stores junk web results.
- [ ] Word triggers that remain: 9 places act on words in her output and 13 on words in user input (inventory of 1 November 2026). Root decides each one. The list is in the known open items of [docs/STATUS.md](docs/STATUS.md).

## Held by root, not tasks

- Reasoning-only terminal responses stay terminal without automatic fallback.
- The mandatory tool `explanation` argument stays.
- Same-UID shell trust stays explicit; separating the control files is root's decision.
- Four filters are reserved for root: `_should_skip_plaintext_after_send`, `_prepare_tool_params`, `_TOOL_ALIASES` and `_extract_stickers_from_text`.
