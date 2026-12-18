# Other System One APIs through `--api gateway`

`gateway` is the catalog entry for any server that takes the System One request body
(`{model, state, questions}`) and answers with `{answers, usage}`: a proxy in front of TypeSafe, or
another vendor's model behind the same protocol. Every tool that lists it accepts `--api gateway`
or `JEV_API=gateway`.

```bash
export JEV_GATEWAY_URL=https://gateway.example.com/v1/systemone   # or ~/.config/jev/gateway.url
export JEV_GATEWAY_API_KEY=...                                    # or ~/.config/jev/gateway.key
jgrep --api gateway "a stack trace" build.log
```

The catalog assumes the gateway serves hosted Jev. For a server that serves another model, set what
the catalog would otherwise guess:

| Setting | Default for `gateway` | Set it when |
| --- | --- | --- |
| `--model` or `JEV_MODEL` | `jev-1.13.0` | the server serves another model, or rejects that name |
| `JEV_MAX_REQUEST_TOKENS` | 64,000 | the model reads more (or less) than Jev in one request |
| `JEV_MAX_READ_TOKENS` | 32,000 | the state plus its longest question can be longer (or must be shorter) |
| `JEV_PRICE_PER_MTOK` | 0.042 | the server reports no `usage.cost`, so tokens are priced at this rate |

The two limits decide how many records a packed request carries and which requests the runtime
refuses before sending, so raising them is what lets a long passage go as one call (for example
`jgrep --chunks 400000`, or `--whole --max-chars 400000`; jgrep reads 8,000 characters by default).
They apply to whichever provider the run uses, so set them for the gateway run only. The model name
is part of every answer's cache key, so answers from one model are never served for another.

Errors come back in one line whatever shape the server uses: FastAPI's `{"detail": [...]}`, an
`{"error": "..."}` string, or an `{"error": {"message", "issues"}}` object, whose issues are listed as
`path: message` after the message. Keys a server adds to an answer, such as a score's `legend`, are
kept in the cache and otherwise ignored.

## Example: Drex

[Drex](https://github.com/keltokhy/jgrep/issues/19) by Nace.AI is said to take the same body, with a
131,072-token context. Not yet run against JevKit, so treat this as a starting point:

```bash
export JEV_GATEWAY_URL=https://console.nace.ai/v1/systemone
export JEV_GATEWAY_API_KEY=nace_sk_...
export JEV_MODEL=drex-latest            # Drex rejects jev-1.13.0 and jev-latest
export JEV_MAX_REQUEST_TOKENS=131072 JEV_MAX_READ_TOKENS=131072
jgrep --api gateway --stats "a stack trace" build.log
```

`drex-latest` is an alias, so pin a concrete release once one is published if you cache answers
across runs; `--stats` and `--record` name the model that actually answered.
