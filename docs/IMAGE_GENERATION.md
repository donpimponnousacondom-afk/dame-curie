# Image generation and editing

The model uses `image_generator`. The old `hd_image` name is an alias.
Generation and editing use the same native Images endpoint and credential.
[Image settings reload at idle](PROVIDER_RELOAD.md) after an atomic save of `bot.env`.
For a model change, update its exact ID, model map, feature map and required request options together.
An invalid edit leaves the previous configuration active. Check `!debug` for the cause.

## Configuration

Use exact IDs accepted by the configured gateway, including any provider namespace. A valid credential does not make an unqualified model alias valid.

```dotenv
IMAGE_GEN_PROTOCOL=images
IMAGE_GEN_BASE_URL=https://images.example.invalid/v1
IMAGE_GEN_API_KEY=
IMAGE_GEN_MODELS='{"provider/model-a":"Fine detail and precise edits","provider/model-b":"Quick drafts and variations"}'
IMAGE_GEN_MODEL=provider/model-a
IMAGE_GEN_ALLOW_MODEL_SELECTION=true
IMAGE_GEN_QUALITY=low
IMAGE_GEN_TIMEOUT=300
```

The hostname and model IDs above are placeholders, not working defaults.

- `IMAGE_GEN_MODELS` is a JSON **object** mapping exact model IDs to non-empty descriptions. It is not an array. Descriptions are operator selection guidance, not evidence of provider capabilities.
- `IMAGE_GEN_MODEL` selects the default. It must be a key in that map. An omitted or empty `model` uses that exact ID.
- `IMAGE_GEN_ALLOW_MODEL_SELECTION` defaults to false. Only the default model is available until the operator enables this switch.
- With selection enabled, the tool can use any exact ID from the map for one generation or edit. A choice never changes the default.
- A model outside the available set fails before the tool fetches images. The tool never guesses a model ID or retries with another model.
- Do not pin `model` in `IMAGE_GEN_EXTRA_BODY` when you enable a choice of several models.
- `ENABLE_IMAGE_GEN=auto` registers the tool only with a native protocol, nonempty endpoint, valid nonempty model map and listed default model. Explicit `true` cannot force an unusable profile on; explicit `false` keeps a usable one off. Missing, malformed or stale image settings disable only image generation, not unrelated bot startup. `IMAGE_GEN_CONFIG_ERROR` and the image feature status name the setting to fix without printing its value. A direct image-tool call against a disabled profile refuses before HTTP.
- Blank `IMAGE_GEN_API_KEY` means no bearer token; it is valid for a configured keyless endpoint. Images never inherit chat endpoint/key settings.
- `IMAGE_GEN_QUALITY` is the operator's value. A tool-call `quality` that differs from it is refused before HTTP. Accepted values are provider-specific. Model descriptions do not automatically change quality.
- The native Images protocol is the only route. The separate HD profile and old Pollinations/chat-completions image routes are retired.

The text and native catalogs pair each available model ID with its instructions and enabled features.
The native schema offers a `model` argument only when more than one choice is available.
Quality and the SVG author stay under operator control. The bot makes no catalog request.

## Tool calls

For an ordinary image, call the tool directly. For special options, use `image_generator(prompt="")` to read the current guide.
Native calls still require `explanation`. Supply no image options with an empty prompt.
Help reads the active model instructions and features. It fetches no references and makes no image request.
The current turn gets the guide. Channel history and the action log keep a short receipt.
An omitted prompt or a prompt of spaces alone gives an error.

An empty `image` has a different purpose. With a real prompt it starts a new image and ignores attachments.

```text
image_generator(prompt="…")
image_generator(prompt="A quick draft of a lighthouse", model="provider/model-b")
image_generator(prompt="Change only the background", image="https://example.invalid/input.png")
image_generator(prompt="…", image=["/allowed/image-a.png", "/allowed/image-b.png"])
```

These illustrate arguments, not verified provider quality values or readable local paths.

- No resolved references: submit to `/images/generations`. Pass `image=""` or **`image=[]`** to request generation from scratch even when the triggering message has image attachments. Only `image=None`/omission falls back to those attachments.
- Resolved references: submit to `/images/edits`, preserving original reference bytes rather than adding native-path downscaling. Large edits can take longer or cost more than reduced inputs.
- References retain the existing URL, local file, inline data URI and list handling. At most four references are used; additional ones are truncated.
- Local paths resolve symlinks before enforcing the existing generated-image/`temp` path restrictions; a symlink escaping those roots is refused. This changes neither local authoring nor the independent publisher. HTTP(S) inputs retain the existing behavior, including private-host acceptance and refusal to follow image-input redirects.
- Network/local reference reads retain the existing 20 MiB limit. The inherited inline-data-URI path does not enforce that same byte limit; consolidation does not claim to fix it.

Incoming-attachment controls, image-reference limits and outgoing upload limits are separate. SDK attachment reads may buffer before actual-byte checks; these checks are not a hard transfer/RSS bound or proof of Discord's account/channel allowance. Raising a media-size setting does not add archive extraction/support.

## Delivery and failures

`auto_send=false` is the default: save the image and return its local/public references without posting it. Make **one explicit handoff**: present the saved result with an existing file/media tool or image-preview URL, or use the requested `image_output` handling. A post-request is explicit; do not infer delivery merely from saving.

`auto_send=true` posts once. `__IMAGE_SENT__` means it was already delivered; do not resend it. If save-only persistence fails, the tool does not silently upload instead. Generation failures, ambiguous responses and delivery failures do not trigger an automatic second generation request.

Submitted prompts, existing image sidecars, request-log correlation and media concurrency handling are retained. Website public URL settings do not redefine the separate image archive URL mapping.

The completion log keeps the requested `model` and `quality`. It adds `reported_model` and `reported_quality` when the endpoint returns those strings.
The gateway can remove its own prefix in the response. A missing field gives no evidence about the model or quality used.

## GPT Image 2.6

### Choose Sunburst or Flare

Follow the [OpenAI image prompting guide](https://developers.openai.com/api/docs/guides/image-prompting).
Honor a requested model first. Otherwise, use Sunburst for fine detail, demanding layouts and precise reference edits.
Use Flare for quick drafts, simple changes and rapid variations. Both can generate SVG artwork and animated GIFs.
Model choice and rendering quality are separate decisions.

This example uses a gateway with the `openAI/` prefix and a project that requires an SVG author.

```dotenv
IMAGE_GEN_MODELS='{"openAI/gpt-image-2.6-sunburst":"Use for fine detail, demanding layouts, typography and precise edits.","openAI/gpt-image-2.6-flare":"Use for quick drafts, simple changes and rapid variations when speed matters."}'
IMAGE_GEN_MODEL=openAI/gpt-image-2.6-sunburst
IMAGE_GEN_ALLOW_MODEL_SELECTION=true
IMAGE_GEN_FEATURES='{"openAI/gpt-image-2.6-sunburst":["svg","gif"],"openAI/gpt-image-2.6-flare":["svg","gif"]}'
IMAGE_GEN_SVG_MODEL=gpt-5.5
IMAGE_GEN_QUALITY=high
```

### Choose SVG output

Use `output_format="svg"` for editable vector paths, shapes and colors. Use a raster reference for an edit.

```text
image_generator(prompt="A simple sailing club icon", image="", model="openAI/gpt-image-2.6-flare", output_format="svg")
image_generator(prompt="Preserve the layout and redraw the emblem in blue", image="/path/to/emblem.png", model="openAI/gpt-image-2.6-sunburst", output_format="svg")
```

The image model produces a reference image. A separate model writes the SVG.
Set `IMAGE_GEN_SVG_MODEL` to the exact author ID if the project requires author selection. Otherwise omit the setting.
An empty or padded author ID is invalid. The tool sends `svg.model` only for SVG output.
Do not also set `svg` in `IMAGE_GEN_EXTRA_BODY`. That object applies to every request.
Leave `n` unset for the API default of one image, or set it to 1.
The API bills the reference image and the author tokens separately.

### Choose GIF output

The project needs GIF preview access for the selected model.
Use `output_format="gif"`. Describe the starting pose, motion, camera and return to the start.
Use a PNG, JPEG or WebP reference to animate a still. Omit `image` to use the message attachments.
Use `image=""` to start a new animation when attachments are present.

```text
image_generator(prompt="A buoy rises with a wave and returns to its starting height. Fixed camera. Seamless loop.", image="", output_format="gif")
image_generator(prompt="The robot waves and returns to its starting pose. Keep its colors and background still.", output_format="gif", frame_count=12, frame_duration_ms=100)
```

In the second example, attach the robot image to the message. Twelve frames at 100 ms give a 1.2 second loop.
Omit both timing fields for the API defaults. The bot sends only the values requested.
The [OpenAI guide](https://developers.openai.com/api/docs/guides/image-generation) specifies 2 to 16 frames and 20 to 2000 ms per frame.
The API rounds delays to 10 ms. The default is 9 frames at 200 ms each.
The total pixel limit can restrict frame count at large sizes.

### Feature controls

GIF and SVG use the same publication policy as PNG and JPEG.

`IMAGE_GEN_FEATURES` is a JSON object. It maps each exact model ID to a list of features such as `gif`, `svg` and `markup`.
Each ID must exist in `IMAGE_GEN_MODELS`. The catalog offers the combined features of the available models.
Each request checks only the chosen model. A model without an entry has no optional tool features.
An invalid value disables image generation at startup. An invalid edit to an active profile leaves the previous settings in use.

```dotenv
IMAGE_GEN_FEATURES='{"provider/gpt-image-2.6-sunburst":["gif","svg","markup"]}'
```

| Feature | Tool arguments | Request |
|---|---|---|
| `gif` | `output_format="gif"`, optional `frame_count` and `frame_duration_ms` | `POST /images/generations` or `POST /images/edits` |
| `svg` | `output_format="svg"` | `POST /images/generations` or `POST /images/edits` |
| `markup` | `markup` (path, URL or data URI of a PNG) with an input image | `POST /images/edits`, field `markup: {"image_url": <data URI>}` |

- The model declares the format with the argument. No code reads the prompt to choose a format.
- A feature argument that is not enabled is refused before HTTP with the model name and the setting. Frame arguments without `output_format="gif"` are refused too.
- The API checks the ranges. The code does not clamp or change a value.
- When the bytes returned are not the format that was asked for, the tool returns an error with both formats and does not save the result. The request is not retried.
- `IMAGE_GEN_EXTRA_BODY` stays the operator's channel for `complexity` (`low`, `medium`, `high`; the API default is `high`) and `size`. These apply to every request, and the model cannot change them. Do not put an `output_format` there: a different tool argument then stops with the conflict error. Do not put frame fields there: they are for GIF requests only.
- GIF and SVG are saved under `_images`, and the publisher mirrors them with their prompt sidecars like any other image. Discord shows an `.svg` as a file, not as an image. `see_image` renders it to PNG. It does not render an SVG with a DOCTYPE and returns an error.

### What OpenAI documents

Checked on 20 December 2026 against the [generation reference](https://developers.openai.com/api/reference/resources/images/methods/generate) and the [edit reference](https://developers.openai.com/api/reference/resources/images/methods/edit).

- The [image generation guide](https://developers.openai.com/api/docs/guides/image-generation) supports static SVG output from text or raster references.
  Use PNG, JPEG or WebP references. Omit streaming, partial images, `output_compression` and `prompt_rewriter` for SVG.
- The [Sunburst](https://developers.openai.com/api/docs/models/gpt-image-2.6-sunburst) and [Flare](https://developers.openai.com/api/docs/models/gpt-image-2.6-flare) cards list the same token rates.
  Per million tokens, text input costs $5, image input costs $8 and image output costs $30.
- Markup uses a transparent PNG with the same dimensions as the first input image.
  Do not combine markup with `mask` or `prompt_rewriter`.
