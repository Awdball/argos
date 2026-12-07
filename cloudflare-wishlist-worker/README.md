# Argos Public Wishlists Worker

Stateless Cloudflare Worker serving edge-pushed public wishlist snapshots (https://argos-wishlists.awdball.workers.dev/?s=<token>) without exposing the origin Argos cluster or bypassing Cloudflare Access.

## Configuration

- KV namespace binding: WISHLISTS_KV
- Required Worker secret: WISHLIST_PUSH_SECRET (
px wrangler secret put WISHLIST_PUSH_SECRET)
- Argos environment variables: CF_WISHLIST_WORKER_URL, CF_WISHLIST_PUSH_SECRET

## Test & Deploy

`ash
npm test
npx wrangler deploy
`
