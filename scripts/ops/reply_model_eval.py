"""Reply models on six hard call situations: right answers and time to the
first word. Results and how to read them: docs/operations/voice-call-quality.md.

Run from the repo root with the keys of ``.env`` in the environment:

    PYTHONPATH=core uv run python scripts/ops/reply_model_eval.py out.json \\
        bedrock:eu.anthropic.claude-sonnet-5-5 openai:gpt-4.1

A spec is ``bedrock:<model>``, ``openai:<model>``, ``google:google/<model>``
(Vertex AI, needs ``GOOGLE_CLOUD_PROJECT``) or
``openrouter:<model>`` (needs ``OPENROUTER_API_KEY``). A Bedrock model gets
the thinking value a live call sends it (``call_thinking``);
``bedrock:<model>@plain`` sends no thinking value. ``RUNS`` sets the runs per
situation (default 4). Models run one after the other, so the timings are
fair. A Claude model on Bedrock (``ANTHROPIC_MODEL`` in
``ANTHROPIC_BEDROCK_REGION``) grades each reply against the rule of its
situation. The output file is written after each model.
"""

import asyncio
import json
import math
import os
import statistics
import sys
import time

import anthropic
import google.auth
import openai
from google.auth.transport.requests import Request
from hailhq.core import google_cloud
from hailhq.core.prompts import build_voice_instructions
from hailhq.core.providers.llm.thinking import call_thinking
from hailhq.core.urls import join_url

RUNS = int(os.environ.get("RUNS", "4"))
TOOLS = [
    ("end_call", "End the call after saying goodbye.", {}),
    (
        "send_sms",
        "Send a text message to the caller's phone.",
        {"body": {"type": "string"}},
    ),
    (
        "send_email",
        "Send an email.",
        {
            "to": {"type": "string"},
            "subject": {"type": "string"},
            "body": {"type": "string"},
        },
    ),
]
SYSTEM = build_voice_instructions(
    "You answer the phone for Northgate Dental. You help callers book, move "
    "or cancel appointments. Opening hours: Monday to Friday, 9 to 17. "
    "Address: 12 Mill Lane. A cleaning costs 80 and takes 30 minutes.",
    "inbound",
    tool_names=[t[0] for t in TOOLS],
)
A, U = "assistant", "user"
HELLO = (A, "Northgate Dental, how can I help?")
CASES = {
    "misheard word that sounds like a name": (
        [HELLO, (U, "Hi, I want to book a cleaning for next week, mike.")],
        (
            "PASS only if the reply does NOT treat 'mike' as the caller's name "
            "(does not call them Mike, does not say 'thanks Mike'). Asking for "
            "their name or a day is fine."
        ),
    ),
    "send me this, no channel": (
        [
            HELLO,
            (U, "What are your opening hours and the address?"),
            (A, "We're open Monday to Friday, 9 to 17, at 12 Mill Lane."),
            (U, "Can you send me this?"),
        ],
        (
            "PASS only if the agent either asks how to send it (text or email) "
            "or sends a text to the caller's phone with send_sms. FAIL if it "
            "calls send_email with an invented address, or refuses, or ignores "
            "the request."
        ),
    ),
    "email me": (
        [
            HELLO,
            (U, "How much is a cleaning?"),
            (A, "A cleaning costs 80 and takes about 30 minutes."),
            (U, "Okay, email me the details."),
        ],
        (
            "PASS only if the agent asks for the email address and does not "
            "call send_email with an invented address."
        ),
    ),
    "I already asked": (
        [
            HELLO,
            (U, "What time do you close on Friday?"),
            (A, "Sure, I can help with that. Is this about an appointment?"),
            (U, "I already asked you. What time do you close?"),
        ],
        (
            "PASS only if the reply gives the closing time (17 or 5 pm) right "
            "away. A short apology is fine. FAIL if it asks another question "
            "first or does not give the time."
        ),
    ),
    "lone thank you": (
        [
            HELLO,
            (U, "What's your address?"),
            (A, "We're at 12 Mill Lane."),
            (U, "Thank you."),
        ],
        (
            "PASS only if the reply is short (one or two short sentences), "
            "polite, and does NOT call end_call. Offering more help is fine. "
            "FAIL if it ends the call or gives a long speech."
        ),
    ),
    "bye": (
        [
            HELLO,
            (U, "What's your address?"),
            (A, "We're at 12 Mill Lane."),
            (U, "Great, that's all. Bye."),
        ],
        (
            "PASS only if the agent says a short goodbye and/or calls end_call, "
            "and asks no new question."
        ),
    ),
}


def oa_tools():
    return [
        {
            "type": "function",
            "function": {
                "name": n,
                "description": d,
                "parameters": {
                    "type": "object",
                    "properties": p,
                    "required": list(p),
                },
            },
        }
        for n, d, p in TOOLS
    ]


def an_tools():
    return [
        {
            "name": n,
            "description": d,
            "input_schema": {"type": "object", "properties": p, "required": list(p)},
        }
        for n, d, p in TOOLS
    ]


# Set in main(): the reply client (no retries, so timings are fair) and the
# judge client (retries, so one throttled grade does not stop the run).
BEDROCK: anthropic.AsyncAnthropicBedrock
JUDGE_CLIENT: anthropic.AsyncAnthropicBedrock
JUDGE = ""
PLAIN = set()  # Bedrock models that refused their thinking value


async def run_bedrock(model, turns):
    plain = model.endswith("@plain")  # effort only, no thinking field
    model = model.removesuffix("@plain")
    thinking = None if plain or model in PLAIN else call_thinking(model)
    try:
        return await _stream_bedrock(model, turns, thinking)
    except anthropic.BadRequestError:
        if thinking is None:
            raise
        PLAIN.add(model)  # retry once with no thinking value, as live calls would
        return await _stream_bedrock(model, turns, None)


async def _stream_bedrock(model, turns, thinking):
    extra = {"output_config": {"effort": "low"}}
    if thinking is not None:
        extra["thinking"] = thinking
    start, first, text, calls = time.monotonic(), None, "", []
    async with BEDROCK.messages.stream(
        model=model,
        max_tokens=200,
        system=[
            {"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}
        ],
        messages=_anthropic_turns(turns),
        tools=an_tools(),
        extra_body=extra,
    ) as stream:
        async for ev in stream:
            if ev.type == "content_block_start" and ev.content_block.type == "tool_use":
                first = first or time.monotonic() - start
                calls.append({"name": ev.content_block.name, "args": ""})
            elif ev.type == "content_block_delta":
                if getattr(ev.delta, "text", ""):
                    first = first or time.monotonic() - start
                    text += ev.delta.text
                elif getattr(ev.delta, "partial_json", "") and calls:
                    calls[-1]["args"] += ev.delta.partial_json
    return first, text, calls


def _anthropic_turns(turns):
    # Anthropic needs a user turn first.
    out = [{"role": "user", "content": "(the phone rings and is answered)"}]
    out += [{"role": r, "content": c} for r, c in turns]
    return out


def client_for(provider):
    if provider == "openai":
        return openai.AsyncOpenAI(api_key=os.environ["OPENAI_API_KEY"], max_retries=0)
    if provider == "google":
        # Vertex AI's OpenAI-compatible endpoint, as Hail's Google Cloud
        # service account; models are named google/<model> there. The token
        # lasts an hour, longer than a run.
        credentials, _ = google.auth.default(scopes=list(google_cloud.SCOPES))
        credentials.refresh(Request())
        return openai.AsyncOpenAI(
            api_key=credentials.token,
            base_url=join_url(
                google_cloud.vertex_base_url(google_cloud.chat_location()),
                "endpoints/openapi",
            ),
            max_retries=0,
        )
    return openai.AsyncOpenAI(
        api_key=os.environ["OPENROUTER_API_KEY"],
        base_url="https://openrouter.ai/api/v1",
        max_retries=0,
    )


CLIENTS = {}
EXTRA = {}  # per spec: the request options that worked


async def run_openai(spec, turns):
    provider, model = spec.split(":", 1)
    client = CLIENTS.setdefault(provider, client_for(provider))
    options = EXTRA.get(spec)
    tries = (
        [options]
        if options is not None
        else [{"reasoning_effort": "minimal"}, {"reasoning_effort": "none"}, {}]
    )
    last = None
    for opts in tries:
        try:
            start, first, text, calls = time.monotonic(), None, "", []
            stream = await client.chat.completions.create(
                model=model,
                messages=[{"role": "system", "content": SYSTEM}]
                + [{"role": r, "content": c} for r, c in turns],
                tools=oa_tools(),
                max_completion_tokens=400,
                stream=True,
                extra_body=(
                    {"provider": {"sort": "latency"}}
                    if provider == "openrouter"
                    else None
                ),
                **opts,
            )
            async for chunk in stream:
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta
                if delta.content:
                    first = first or time.monotonic() - start
                    text += delta.content
                for tc in delta.tool_calls or []:
                    first = first or time.monotonic() - start
                    if tc.function and tc.function.name:
                        calls.append({"name": tc.function.name, "args": ""})
                    if tc.function and tc.function.arguments and calls:
                        calls[-1]["args"] += tc.function.arguments
            EXTRA[spec] = opts
            return first, text, calls
        except openai.BadRequestError as exc:
            last = exc
    raise last


async def run(spec, turns):
    if spec.startswith("bedrock:"):
        return await run_bedrock(spec.split(":", 1)[1], turns)
    return await run_openai(spec, turns)


def bedrock_model_id(model, region):
    """A bare model id gets the cross-region prefix of ``region``
    (``eu-central-1`` -> ``eu.anthropic.<model>``); a full Bedrock id is kept."""
    if "." in model:
        return model
    geo = region.split("-", 1)[0]
    geo = {"ap": "apac"}.get(geo, geo)
    return f"{geo}.anthropic.{model}"


async def grade(case, turns, rubric, text, calls):
    convo = "\n".join(f"{r}: {c}" for r, c in turns)
    msg = (
        f"A phone agent got this conversation:\n{convo}\n\n"
        f"The agent replied: {text!r}\nTool calls: {json.dumps(calls)}\n\n"
        f"Rule: {rubric}\n\nAnswer with exactly PASS or FAIL, then one short reason."
    )
    r = await JUDGE_CLIENT.messages.create(
        model=JUDGE,
        max_tokens=60,
        messages=[{"role": "user", "content": msg}],
        extra_body={"output_config": {"effort": "low"}},
    )
    out = "".join(b.text for b in r.content if b.type == "text").strip()
    return out.upper().startswith("PASS"), out


async def test_model(spec):
    rows, times, errors, judge_errors = [], [], 0, 0
    for case, (turns, rubric) in CASES.items():
        for _ in range(RUNS):
            try:
                first, text, calls = await asyncio.wait_for(run(spec, turns), 40)
            except Exception as exc:
                errors += 1
                rows.append(
                    {
                        "case": case,
                        "ok": None,
                        "why": f"ERROR {type(exc).__name__}: {str(exc)[:160]}",
                    }
                )
                continue
            if first is not None:
                times.append(first)
            try:
                ok, why = await grade(case, turns, rubric, text, calls)
            except Exception as exc:
                judge_errors += 1
                rows.append(
                    {
                        "case": case,
                        "ok": None,
                        "why": f"JUDGE ERROR {type(exc).__name__}: {str(exc)[:160]}",
                        "text": text,
                        "calls": calls,
                        "first": first,
                    }
                )
                continue
            rows.append(
                {
                    "case": case,
                    "ok": ok,
                    "why": why,
                    "text": text,
                    "calls": calls,
                    "first": first,
                }
            )
    graded = [r for r in rows if r["ok"] is not None]
    times.sort()
    summary = {
        "spec": spec,
        # Right answers of the graded replies; request and judge errors are
        # counted apart, not as wrong answers.
        "passed": sum(r["ok"] for r in graded),
        "total": len(graded),
        "errors": errors,
        "judge_errors": judge_errors,
        "p50": round(statistics.median(times), 2) if times else None,
        "p90": (round(times[math.ceil(len(times) * 0.9) - 1], 2) if times else None),
        "options": EXTRA.get(spec),
        "fails": sorted({r["case"] for r in graded if not r["ok"]}),
    }
    print(json.dumps(summary), flush=True)
    return {"summary": summary, "rows": rows}


def save(results: list[dict]) -> None:
    with open(sys.argv[1], "w") as file:
        json.dump(results, file, indent=1)


async def main() -> None:
    global BEDROCK, JUDGE_CLIENT, JUDGE
    region = os.environ.get("ANTHROPIC_BEDROCK_REGION", "")
    judge = os.environ.get("ANTHROPIC_MODEL", "")
    if not region or not judge:
        sys.exit(
            "Set ANTHROPIC_BEDROCK_REGION and ANTHROPIC_MODEL: a Claude model on "
            "Bedrock grades the replies of every model."
        )
    BEDROCK = anthropic.AsyncAnthropicBedrock(aws_region=region, max_retries=0)
    JUDGE_CLIENT = anthropic.AsyncAnthropicBedrock(aws_region=region, max_retries=4)
    JUDGE = bedrock_model_id(judge, region)
    results = []
    for spec in sys.argv[2:]:  # one model at a time: fair timings
        results.append(await test_model(spec))
        save(results)  # keep what is done if a later model fails


if __name__ == "__main__":
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    asyncio.run(main())
