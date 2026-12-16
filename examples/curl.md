# curl examples

Use the Lab API token from `.env`.

```sh
curl -fsS http://localhost:8000/sessions \
  -H "Authorization: Bearer $LAB_API_KEY" -H 'Content-Type: application/json' \
  -d '{"ttl":3600,"metadata":{"purpose":"wire comparison"}}'

curl -fsS -X PATCH "http://localhost:8000/sessions/$SESSION_ID" \
  -H "Authorization: Bearer $LAB_API_KEY" -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: example-conversation-1' \
  -d '{"revision":0,"messages":[{"role":"user","parts":[{"type":"text","text":"Hello"}]}]}'

curl -fsS http://localhost:8000/batches \
  -H "Authorization: Bearer $LAB_API_KEY" -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: example-batch-1' \
  -d '{"items":[{"id":"sse","case":"responses-openai.stream"}]}'

curl -fsS "http://localhost:8000/batches/$BATCH_ID" \
  -H "Authorization: Bearer $LAB_API_KEY"

curl -fsS -X POST "http://localhost:8000/batches/$BATCH_ID/cancel" \
  -H "Authorization: Bearer $LAB_API_KEY"

curl -fsS "http://localhost:8000/runs/$REPORT_ID/markdown" \
  -H "Authorization: Bearer $LAB_API_KEY"
```
