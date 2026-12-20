# Open items

## Discord identity

Root, 18 December 2026: she uses root's browser token and the identity of a Chrome 152 browser on Linux that root tested on this machine. Discord accepted that login. User agent: `Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36`.

- [x] #73: `DISCORD_CLIENT_PLATFORM` and `DISCORD_CLIENT_CHROME_VERSION` select the identity and the TLS fingerprint. A missing setting stops startup with its name.
- [x] 18 December 2026: `bot.env` has the two settings and root's new token. Deploy `87c8be0` logged in with the Chrome 152 Linux user agent and `chrome152`.
- [ ] If Discord revokes the token again, stop the bot and wait for new upstream fingerprints (upstream issue 951).

## GPT Image 2.6

Root, 20 December 2026. Enable Sunburst and Flare selection, SVG and GIF output. See the [image configuration](docs/IMAGE_GENERATION.md).

- Measured on 5 November 2026 through the local proxy: PNG and an edit returned 200. GIF returned 400 "GIF output is not enabled for this request". An SVG request returned a PNG, and the response said `output_format: png`.
- [x] On 20 December 2026 both 2.6 models returned SVG through the direct OpenAI route on the proxy. The project requires `svg.model`.
- [x] On 20 December 2026 both models returned animated GIFs through the same route at high quality.
  At 512 by 512, text requests returned 9 frames at 200 ms. Still images produced 12 frames at the requested 100 ms.
  Isolated tests cover saving and Discord delivery. Maximum dimensions and live Discord upload limits were not measured.
- [ ] Before enabling markup, test its availability, size limits and delivery on this route.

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
- [x] #77 and #79 exclude visible message IDs from older chat recall.
- [x] #80 removes the automatic web search that stored results from the smoke task preamble.
- [ ] Root decides each remaining word trigger. See the inventory in [docs/STATUS.md](docs/STATUS.md).

## Held by root, not tasks

- Reasoning-only terminal responses stay terminal without automatic fallback.
- The mandatory tool `explanation` argument stays.
- Same-UID shell trust stays explicit; separating the control files is root's decision.
- Four filters are reserved for root: `_should_skip_plaintext_after_send`, `_prepare_tool_params`, `_TOOL_ALIASES` and `_extract_stickers_from_text`.
