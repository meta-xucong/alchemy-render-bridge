# Alchemy V3 certified native canvas node

The opt-in `alchemy-exact-image` profile is an independent Bridge node executor, not
a claim that Codex native ImageGen accepts hard dimensions. It currently
supports PNG 864x1536 with zero or one reference and forwards the fixed size to
gpt-image-2 using standard JSON generation or multipart edit. The existing
`codex-image`, Midjourney and 404token configurations are unchanged.

Enable the new profile on the Bridge server and on a dedicated enrolled node.
The node reads `RENDER_BRIDGE_EXACT_IMAGE_BASE_URL` (an HTTPS /v1 base) and
`RENDER_BRIDGE_EXACT_IMAGE_API_KEY` only from its own process environment.
Do not package tokens or attach the node to an unrelated provider pool.
Use an independent state directory; a distinct worker must not reuse another
worker's enrollment or execution journal. For the first rollout, enroll on
the Alchemy Bridge pool and verify real routing before enabling the source flag.

Bridge stores native originals and re-inspects them on upload. It refuses
wrong pixels without resizing or cropping, closes decoded mismatches as
terminal failures bound to the original attempt, and does not automatically
start another upstream request after a timeout or uncertain execution. A
size or MIME failure is not evidence that zero upstream work occurred.
The source owns review, proportional exact-delivery conversion, and billing.

Release order: deploy a compatible Bridge server and node; certify the worker
with a generation and a single-reference edit; then deploy Alchemy with
`bridge_exact_profile: alchemy-exact-image` inside its existing V3 canvas policy.
That flag only affects new certified 9:16 units. Pre-submission unavailability
retains the existing certified direct API path. Unknown execution, wrong
pixels, or an already accepted call never authorizes a second execution.
To roll back, first remove the source flag, let already dispatched exact units
close, then remove the worker/profile. Do not swap out or delete a pending
ledger in order to force new routing.
