# Handling a user-supplied project image

Linked from `SKILL.md`. Covers the occasional case of an image the user attaches or references in chat, or asks to see from the saved project images — not part of the core create → approve → schedule flow.

## Flow: user-supplied project images

Treat an image attached in chat as private input. Never turn its filesystem path into a hosted URL, copy it into a project workspace, or use Shared-Hermes as storage. Use only the attachment path supplied by the agent runtime and the bundled helper.

When the user attaches a picture while asking for a new image of an existing post, the intent is clear: go to "Regenerate a post image from a picture" below.

If intent is absent, present exactly three numbered choices in one message:

1. Reusable visual library reference (recommends setting as a reference)
2. Exact future-post media (to bind to one specific post)
3. Background inspiration (for overall mood, theme, or backdrop guidance)

For natural-language intent, state the understood route and proceed without exposing internal table names. Exact future-post media must never enter the reusable visual library.

Reusable route:

```bash
python3 scripts/social_agent_api.py upload-visual --project-reference-id PROJECT_SLUG --image PRIVATE_ATTACHMENT_PATH --role style_example
python3 scripts/social_agent_api.py visual-assets --project-reference-id PROJECT_SLUG
```

The hosted worker analyzes the private image once. While status is `analyzing`, report that review is pending and poll with `visual-assets`. At `ready_for_review`, present the returned description, tags, best use, avoid use, and recommended kind. Do not activate without explicit confirmation. After confirmation, use one command:

```bash
python3 scripts/social_agent_api.py visual-lifecycle --project-reference-id PROJECT_SLUG --asset-id ASSET_ID --action activate --asset-kind reference
python3 scripts/social_agent_api.py visual-lifecycle --project-reference-id PROJECT_SLUG --asset-id ASSET_ID --action activate --asset-kind background
```

Use `--action archive` to remove a reusable image from future selection while preserving history. Treat this as "delete" in conversation: report it to the user as removed, and never show it again in a plain "list my reference images" answer. Archiving requires `--reason`, one of `user_requested` (the user asked to remove it), `superseded` (replaced by a better upload), `duplicate`, `quality_issue`, `no_longer_relevant`, or `other` -- pick the one that actually matches what the user said, defaulting to `user_requested` for a plain "delete this" with no further context. This reason is recorded server-side for audit/traceability only -- `visual-assets` does not return it, so never claim to know or relay why a specific past item was archived; if asked, say that reason isn't retrievable through this listing.

`visual-assets` always returns every status, including already-archived images -- the API does not filter, so the skill must. When answering "list my reference images" (or similar), show only `active` and `ready_for_review` entries; skip `archived` ones entirely. Only include archived entries if the user explicitly asks for history, deleted items, or "everything" -- and label them as archived when you do.

To show a saved image from `visual-assets` (a reference or a background), download it with `visual-asset-preview`. `asset-preview` and `asset-preview-link` serve only post images and always fail for these IDs:

```bash
python3 scripts/social_agent_api.py visual-asset-preview --project-reference-id PROJECT_SLUG --asset-id ASSET_ID --output /tmp/handled-image-<first-8-chars-of-asset-id>.jpg
```

Then attach it with `MEDIA:/tmp/handled-image-<first-8-chars-of-asset-id>.jpg` on its own line in the final response. The attachment, unique-filename and failure rules in "Flow: retrieve and display rendered image previews" in `SKILL.md` apply unchanged, except that this image is not up for approval.

### Regenerate a post image from a picture

When the user wants a post's image made again based on a picture, whether attached in chat or already saved, the image model must receive that picture. Words in `reason` never carry it.

This includes a picture the user saved or replaced earlier in the conversation. When they then ask to remake the image of an existing post in the new style, name the picture they saved last, even though they did not attach or mention it again, and say which picture you used. A post keeps the references chosen when its caption was written, so without the ID the new image ignores the one just saved. If they name a different picture, use that one.

A saved picture is not the default for every post. For a new post, the service picks the saved pictures that fit it.

1. Get the picture's ID. For a saved picture, take it from `visual-assets`. For an attached one, run `upload-visual` as shown above; uploading a picture that is already saved returns the saved one. Follow the returned `next_action`.
2. If its status is `analyzing`, poll `visual-assets` until it is `ready_for_review` or `active`. Do not ask the user to activate it: their request already covers this one image.
3. Submit the job with the post's `content_item_id` from `list_posts`:

```bash
python3 scripts/social_agent_api.py create-job --job-type regenerate_asset --idempotency-key UNIQUE_KEY --project-reference-id PROJECT_SLUG --inputs-json '{"content_item_id":"CONTENT_ITEM_ID","reason":"USER_REQUEST","reference_asset_ids":["ASSET_ID"]}'
```

- Name up to three pictures. Put what the user asked for in `reason` in their own words. Do not add your own description of the picture, and do not repeat the post's old colors or scene.
- Relay `user_message` and follow `next_action`. A refusal carries both too; never drop the picture and submit again to get past it.
- When the result's `continuation_job` is a `propose_image_text` job, no image was started: the picture has room for words this post does not have. Say nothing yet and poll that job. The `user_message` from its result is your whole reply, exactly as returned and with its options table last: it is the only thing the user is asked about this image. When several posts have such a question, combine them as `next_action` says. Your turn ends with it. Leaving the new words out is a choice as well, so submit nothing until the user has answered in a later message. Then follow its `next_action` without asking again, unless they picked a choice that ends in `…` and gave no words for it: submit `regenerate_asset` with the returned `regenerate_inputs` plus `image_text`, the full list of words the user agreed to, each with its `role` and `text`.
- Send `image_text` only with words the user agreed to or dictated, never your own. Never send positions, because the server places the words. Leave it out to keep the current words.
- When the finished image job returns a `user_message`, show it together with the new image.
- Later versions of that image keep the picture and the agreed words, so a follow-up such as "try again" needs no ID. Name another picture to replace it, or send `"reference_asset_ids":[]` when the user wants the brand's usual look back.
- The picture is used for this post only. Activate it for future posts only when the user asks for that.

### Change a saved image

When the user asks to change a saved reference or background image, submit `modify_visual_asset` with that image's ID from `visual-assets`. `modify_asset` and `regenerate_asset` change post images only.

```bash
python3 scripts/social_agent_api.py create-job --job-type modify_visual_asset --idempotency-key UNIQUE_KEY --project-reference-id PROJECT_SLUG --inputs-json '{"asset_id":"ASSET_ID","instruction":"USER_CHANGE_REQUEST"}'
```

- Put the user's request in `instruction` in their own words, with every change they named, not a paraphrase. One request with two changes is one job.
- Relay the returned `user_message`, then poll the job with `job-status` until it finishes. An edit takes about a minute.
- On success, the job's `result_json` names a new image; the saved one is unchanged. Show the new image with `visual-asset-preview`, using the ID in `result_json.visual_asset.id`, together with `user_message`. Then stop and wait for the answer.
- Follow `next_action` for that answer: it names the exact `visual-lifecycle` steps for a yes, a no, and a further change. Never activate or archive anything before the user has seen the new image and answered.
- A refusal to start the edit carries its own `user_message` and `next_action`; relay and follow them.

Never send the unchanged image as if it were the result, and never edit the downloaded file locally.

Exact future-post route:

```bash
python3 scripts/social_agent_api.py upload-post-media --project-reference-id PROJECT_SLUG --image PRIVATE_ATTACHMENT_PATH --role style_example
python3 scripts/social_agent_api.py post-media --project-reference-id PROJECT_SLUG
```

While lifecycle is `analyzing`, poll with `post-media`. At `ready_to_attach`, attach only after identifying the intended tenant-scoped content version:

```bash
python3 scripts/social_agent_api.py post-media-action --project-reference-id PROJECT_SLUG --asset-id ASSET_ID --action attach --content-version-id CONTENT_VERSION_ID
```

Then show the unchanged image with that post and use the normal separate post and media approval gates (Flow: approval, in `SKILL.md`). Use `--action archive` only before attachment when the user rejects the upload.
