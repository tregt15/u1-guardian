# AI token use

This page is only about online AI services (OpenAI-compatible or Claude) that you pay for with an API key.
Local AI through Ollama is free to run, so none of this applies to it.

Online services charge by the token. Text costs tokens, and pictures cost a lot of them. A print check asks
often, so small savings on each check add up over a long print.

## Token saver

The setting is `ai.save_tokens` ("Save tokens" on the Settings page). It is on by default. It does these things:

1. **Smaller pictures.** The camera picture is 1920x1080. Guardian shrinks it to 768x432 with FFmpeg before it
   sends it. On Claude that is about 440 tokens instead of about 1,800. If FFmpeg cannot shrink a picture, the
   full picture is sent.
2. **Fewer print checks.** A print check runs at most every 3 minutes, even if "Check every" is set lower.
   When the AI sees a failure, it still looks again after 45 seconds, and needs 3 failures in a row as before.
   So a real failure is reported in about the same time.
3. **Fewer compare checks.** The compare check sends two pictures (the camera and the drawing from the print
   file). It only records what it sees and never pauses a print. With the saver on, it runs on every 5th print
   check, and not while a failure is being confirmed.
4. **Less thinking.** Newer Claude models (4.6 and later) think before they answer, and thinking is billed as
   output. Guardian asks them for low effort. The answers are short JSON, so they do not need much thought.
5. **Answer limit.** One check may use at most 800 output tokens. The diagnosis after an incident may use 2,048.

What the saver does not change:

- The plate check when a print starts.
- The two looks at the plate before Guardian starts a print from the dashboard. That is a safety check.
- The diagnosis after an incident. Its pictures are smaller, but it still gets the full timeline and logs.

## Rough numbers

These are estimates for Claude, made from Anthropic's picture token rule (width x height / 750). They are not
measured on a real bill yet.

| | Before | With the saver |
|---|---|---|
| One print check | about 2,300 tokens in | about 900 tokens in |
| One compare check | about 3,000 tokens in | about 1,300 tokens in |
| One hour of printing | about 320,000 tokens in | about 23,000 tokens in |

That is more than 10 times fewer tokens per hour. The exact count depends on the model and the service.

## Daily token limit

The setting is `ai.daily_token_limit`. 0 (the default) means no limit. When the limit is used up, Guardian stops
asking the AI until midnight UTC. Each skipped check shows "daily token limit" on the dashboard, so you can see
the AI is not watching. The count is kept in `ai_usage.json` in the data folder, so a restart does not reset it.

The Settings page shows the tokens used today and in total. The numbers come from the service's own answers.

## Picking a model

- Pick a small, cheap model that can see pictures. Big models cost more and are not much better at "is this
  spaghetti".
- With an OpenAI-compatible service, a model that does not reason (for example gpt-4o-mini) is cheaper. Reasoning
  models bill their hidden thinking as output.
- With Claude, the Haiku models are the cheapest.

## Things that did not help

- **Prompt caching.** The fixed text in each check is a few hundred tokens. Services only cache much longer text
  (1,000 or more tokens), so there is nothing to cache.
- **Skipping a check when the picture did not change.** The toolhead moves all the time during a print, so the
  picture always changes.
