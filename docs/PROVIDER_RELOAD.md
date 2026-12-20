# Change AI settings without a restart

Edit the same `bot.env` file the bot read at startup. Save related changes together with an atomic file replacement.
On V2, edit `/srv/dame-curie/config/bot.env` on the host. The container reads it at `/config/bot.env`.

For example, change only `IMAGE_GEN_QUALITY` to change the quality of the next image after the reload.
Check the generation and state with `!debug`. Use the configured command prefix.
The bot sends no test request. A gateway can still reject or reinterpret a request.

## Settings that reload

| Profile | Fields in `bot.env` |
| --- | --- |
| Chat | `OPENAI_BASE_URL`, `OPENAI_MODEL`, `OPENAI_API_KEY`, `OPENAI_COMPAT_API_KEY`, `OPENAI_MAX_TOKENS`, `OPENAI_TEMPERATURE`, `OPENAI_TOP_P`, `OPENAI_TOP_K`, `OPENAI_EXTRA_HEADERS`, `OPENAI_EXTRA_BODY`, `OPENAI_RETRY_ATTEMPTS`, `OPENAI_EMPTY_RESPONSE_RETRIES` |
| Auxiliary and autonomy models | `AUX_BASE_URL`, `AUX_MODEL`, `AUX_API_KEY`, `AUTONOMY_BASE_URL`, `AUTONOMY_MODEL`, `AUTONOMY_API_KEY` |
| Chat input and tool calls | `ENABLE_AUDIO_INPUT`, `ENABLE_IMAGE_INPUT`, `ENABLE_VIDEO_INPUT`, `DAME_CURIE_CUSTOM_TOOL_CALLS` |
| [Images](IMAGE_GENERATION.md) | `ENABLE_IMAGE_GEN`, `IMAGE_GEN_PROTOCOL`, `IMAGE_GEN_BASE_URL`, `IMAGE_GEN_API_KEY`, `IMAGE_GEN_MODELS`, `IMAGE_GEN_MODEL`, `IMAGE_GEN_ALLOW_MODEL_SELECTION`, `IMAGE_GEN_FEATURES`, `IMAGE_GEN_SVG_MODEL`, `IMAGE_GEN_QUALITY`, `IMAGE_GEN_EXTRA_BODY`, `IMAGE_GEN_TIMEOUT` |
| [Vector memory](OPERATIONS.md#embedding-model-and-recall-cut-offs) | `ENABLE_RAG`, `RAG_WEB_STORE_ENABLED`, `DAME_CURIE_EMBED_BASE_URL`, `DAME_CURIE_EMBED_API_KEY`, `DAME_CURIE_EMBED_MODEL`, `DAME_CURIE_EMBED_DIM`, `DAME_CURIE_EMBED_REQUEST_DIMENSIONS` |
| Memory thresholds | `DAME_CURIE_RAG_FACT_MIN_SIMILARITY`, `DAME_CURIE_RAG_MESSAGE_MIN_SIMILARITY`, `DAME_CURIE_RAG_WEB_MIN_SIMILARITY`, `DAME_CURIE_RAG_NEGATIVE_SIMILARITY` |
| Embedding limits | `DAME_CURIE_RAG_QUERY_TIMEOUT_SECONDS`, `DAME_CURIE_RAG_QUERY_FAILURE_COOLDOWN_SECONDS`, `DAME_CURIE_EMBED_ENDPOINT_COOLDOWN_SECONDS`, `DAME_CURIE_EMBED_HTTP_TIMEOUT_SECONDS`, `DAME_CURIE_MAX_BACKGROUND_EMBED_TASKS` |
| Speech output | `ENABLE_TTS`, `ENABLE_TTS_VC`, `TTS_ENGINE`, `FISH_API_KEY`, `TTS_FISH_MODEL`, `TTS_FISH_REFERENCE_ID`, `TTS_FISH_FORMAT`, `TTS_LOCAL_VOICE`, `TTS_LOCAL_SPEED`, `TTS_LOCAL_PITCH` |
| Riva speech and transcription | `NVIDIA_API_KEY`, `TTS_RIVA_FUNCTION_ID`, `TTS_RIVA_VOICE`, `TTS_RIVA_LANGUAGE`, `ASR_RIVA_FUNCTION_ID`, `ASR_RIVA_LANGUAGE` |

The auxiliary and autonomy models use the same endpoint, credentials and request options as chat.
Each profile keeps its existing validation rules. Use the same model map, feature map and quality rules for image generation and editing.
The image tool uses the default model unless the operator enables model selection.
The model choices, instructions, features and SVG author change together at idle.
Existing per-user and operator tool restrictions still apply.

With `ENABLE_TTS=auto`, the selected engine needs its own key or executable.
A transcription key alone does not enable speech output.

Removing a key restores the value inherited before the first file read or its default if absent.
A blank value remains explicit. For example, a blank image API key sends no authorization header.
Variable references use the same expansion order as startup, including references to a later line in the file.
The bot includes a blank image quality as an empty string. Remove the setting to omit it.
An explicit quality in `IMAGE_GEN_EXTRA_BODY` also applies.

A change to the embedding endpoint, model or vector length selects a different vector space.
Stored text stays available. Semantic recall can miss older material until the background worker computes the new vectors.
This work can use paid requests. A change to the API key alone keeps the existing vectors.

## Direct audio in chat

The bot reads `ENABLE_AUDIO_INPUT` at startup and after each valid reload.
An explicit `process_audio` in `bot_control.json` takes precedence. Remove it to use the current environment setting again.
Set `process_audio` to `false` to disable direct audio input for every model.
To disable it for selected models, add their exact model IDs to `audio_input_disabled_models`. For example, merge these fields into the existing object.

```json
{
  "audio_input_disabled_models": ["example/vision-model"]
}
```

IDs are case-sensitive. Each provider uses its resolved model ID at creation and at control reload.
A model switch at idle uses the new ID. Unlisted models keep the existing audio setting.
Remove an ID to let that model use the setting again. The default list is empty.
An invalid list stops startup. A command that changes controls reports the cause and leaves the file unchanged.
During automatic reload, the bot keeps the last valid controls. The log and the chat prompt show the cause.

The bot tells the model whether direct audio is on and whether this request includes sound.
It checks both before each HTTP attempt, including retries. An edit cannot withdraw a request already sent.
A voice upload keeps its filename and link. Enabling audio does not fetch a recording skipped earlier.
A video can still supply frames when image and video input are enabled.
If an image URL returns a video, the image tool uses the video extractor and the same audio setting.
If it returns a recording, the image tool reports the type without attaching it as an image.
A supplied transcript remains available as text. This setting does not change voice chat transcription or speech output.

### Optional check when changing providers

The bot does not query an external catalog or send test recordings.
For an unfamiliar model, check the provider's input types or consult [models.dev](https://models.dev/).
Set `catalog_provider` and `catalog_model` to the exact catalog IDs. The following command looks them up locally.

```bash
set -o pipefail
curl --fail --silent --show-error https://models.dev/api.json |
  jq -e --arg p "$catalog_provider" --arg m "$catalog_model" \
    '.[$p].models[$m].modalities.input // "unknown"'
```

A gateway can add a prefix to a provider's model ID. Check the mapping before using the catalog entry.
Use the full configured model ID in `audio_input_disabled_models`.
If the mapping or input types are unknown, leave the model unlisted.
Unlisted models get audio when the global switch is on. A provider rejection stays visible and does not change future requests.
Image input permits video frames. It does not imply support for raw video or soundtracks.
The image switches also apply to cached images, embed icons and tool results.
Disabling video input excludes cached frames and video contact sheets. Ordinary images remain available.
YouTube captions stay available when images are off. When images are on, the bot sends each thumbnail once as media.

## When it takes effect

The bot checks at message entry and every five seconds.
A new file replaces any pending edit. The bot applies a valid edit in one step after active work ends.
This includes replies, media extraction for Discord edits, tool rounds, jobs, voice requests, autonomy, summaries and other provider calls.
An embedding edit also waits for queued writes, lookups and backfill.
A change to image quality alone can proceed during a background embedding request.
Continuous work can delay the reload. An edit does not cancel requests in progress.

The `!debug` command reports the provider generation and one of these states.

| State | Meaning |
| --- | --- |
| `pending idle` | A validated edit is waiting for work to finish. |
| `applied` | The new settings are active. The generation increased by one. |
| `unchanged` | The file resolves to the current settings. |
| `editing` | The file changed during the read. The bot will read it again. |
| `rejected` | The previous settings remain active. Correct the file and save it again. |

Rejection applies to the whole edit. The log, `!debug` and the chat prompt show the cause without configuration values.
A valid file can still specify an unavailable model or an invalid credential. The first request will report the provider error.

## Startup settings

The running process retains its original environment. The reload changes only the AI settings listed above.
Restart for changes to Discord identity, command prefix, storage paths, retention, voice connection support or other startup services.
Code changes still require a deployment. The `!version` command identifies the running image.
