"""Reply models on six hard call situations: right answers and time to the
first word. Results and how to read them: docs/operations/voice-call-quality.md.

Run from the repo root with the keys of ``.env`` in the environment:

    PYTHONPATH=core uv run python scripts/ops/reply_model_eval.py out.json \\
        bedrock:eu.anthropic.claude-sonnet-5-5 openai:gpt-4.1

A spec is ``bedrock:<model>``, ``openai:<model>``, ``google:<model>`` or
``openrouter:<model>`` (needs ``OPENROUTER_API_KEY``). ``bedrock:<model>@plain``
sends no thinking value. ``RUNS`` sets the runs per situation (default 4).
Models run one after the other, so the timings are fair. A Claude model on
Bedrock grades each reply against the rule of its situation.
"""

import asyncio
import json
import os
import statistics
import sys
import time

import anthropic
import openai
from hailhq.core.prompts import build_voice_instructions
from hailhq.core.providers.llm.thinking import thinking_off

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


BEDROCK = anthropic.AsyncAnthropicBedrock(
    aws_region=os.environ["ANTHROPIC_BEDROCK_REGION"], max_retries=0
)


async def run_bedrock(model, turns):
    extra = {"output_config": {"effort": "low"}}
    plain = model.endswith("@plain")  # effort only, no thinking field
    model = model.removesuffix("@plain")
    off = None if plain else thinking_off(model)
    if off is not None:
        extra["thinking"] = off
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
        return openai.AsyncOpenAI(
            api_key=os.environ["GOOGLE_API_KEY"],
            base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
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


JUDGE = os.environ["ANTHROPIC_MODEL"]


async def grade(case, turns, rubric, text, calls):
    convo = "\n".join(f"{r}: {c}" for r, c in turns)
    msg = (
        f"A phone agent got this conversation:\n{convo}\n\n"
        f"The agent replied: {text!r}\nTool calls: {json.dumps(calls)}\n\n"
        f"Rule: {rubric}\n\nAnswer with exactly PASS or FAIL, then one short reason."
    )
    r = await BEDROCK.messages.create(
        model=JUDGE if "." in JUDGE else "eu.anthropic." + JUDGE,
        max_tokens=60,
        messages=[{"role": "user", "content": msg}],
        extra_body={"output_config": {"effort": "low"}},
    )
    out = "".join(b.text for b in r.content if b.type == "text").strip()
    return out.upper().startswith("PASS"), out


async def test_model(spec):
    rows, times, errors = [], [], 0
    for case, (turns, rubric) in CASES.items():
        for _ in range(RUNS):
            try:
                first, text, calls = await asyncio.wait_for(run(spec, turns), 40)
            except Exception as exc:
                errors += 1
                rows.append(
                    {
                        "case": case,
                        "ok": False,
                        "why": f"ERROR {type(exc).__name__}: {str(exc)[:160]}",
                    }
                )
                continue
            if first is not None:
                times.append(first)
            ok, why = await grade(case, turns, rubric, text, calls)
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
    passed = sum(r["ok"] for r in rows)
    times.sort()
    summary = {
        "spec": spec,
        "passed": passed,
        "total": len(rows),
        "errors": errors,
        "p50": round(statistics.median(times), 2) if times else None,
        "p90": round(times[int(len(times) * 0.9) - 1], 2) if times else None,
        "options": EXTRA.get(spec),
        "fails": sorted({r["case"] for r in rows if not r["ok"]}),
    }
    print(json.dumps(summary), flush=True)
    return {"summary": summary, "rows": rows}


async def main() -> list[dict]:
    results = []
    for spec in sys.argv[2:]:  # one model at a time: fair timings
        results.append(await test_model(spec))
    return results


if __name__ == "__main__":
    out = asyncio.run(main())
    with open(sys.argv[1], "w") as file:
        json.dump(out, file, indent=1)
