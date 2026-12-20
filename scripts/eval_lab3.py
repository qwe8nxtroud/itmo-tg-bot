"""Эксперимент с реальной LLM, MCP в памяти, фиксированными часами и погодой."""

import argparse
import asyncio
import json
import os
from datetime import datetime
from pathlib import Path
from time import perf_counter

import aiohttp
from dotenv import load_dotenv

from app.agent import Agent, AgentRequest
from app.assistant import Assistant
from app.llm import LLMClient, LLMError
from app.mcp_client import McpGateway
from tests.fakes import TRUST_SECRET, Clock, FakeStorage, build_test_server

ROOT = Path(__file__).resolve().parents[1] / "docs" / "evaluation"


class Profile:
    async def get_settings(self, user_id):
        return {
            "city": {
                "name": "Санкт-Петербург",
                "country": "Россия",
                "latitude": 59.94,
                "longitude": 30.31,
            }
        }

    async def remember_private(self, user_id, chat_id):
        pass


async def run(args):
    load_dotenv()
    cases = json.loads((ROOT / "lab3-routing.json").read_text("utf8"))
    ctx = cases["evaluation_context"]
    clock = Clock(datetime.fromisoformat(ctx["now"]))
    server, _ = build_test_server(clock=clock)
    gateway = McpGateway(server, trust_secret=TRUST_SECRET)
    await gateway.start(wait=15)
    rows = []
    try:
        if not gateway.available:
            raise RuntimeError("Нет подключения к MCP")
        async with aiohttp.ClientSession() as session:
            llm = LLMClient(
                session,
                base_url=os.environ["LLM_API_BASE_URL"],
                api_key=os.getenv("LLM_API_KEY", "local"),
                model=os.environ["LLM_MODEL"],
                project=os.getenv("LLM_API_PROJECT", ""),
                timeout=60,
                max_tokens=384,
            )
            for i, case in enumerate(cases["cases"], 1):
                if args.only and case["id"] not in args.only.split(","):
                    continue
                store = FakeStorage()
                store.timezones[1] = ctx["timezone"]
                assistant = Assistant(store, llm, history_max_messages=20, history_max_chars=12000)
                agent = Agent(
                    assistant,
                    store,
                    llm,
                    gateway,
                    temperature=0.0,
                    clock=clock,
                    history_max_messages=20,
                    history_max_chars=12000,
                    notifications=Profile(),
                )
                start = perf_counter()
                try:
                    reply = await agent.reply(AgentRequest(1, 1, i, case["query"]))
                    action = "pending" if reply.action else store.events[1][-1].action
                except LLMError:
                    action = "llm_error"
                elapsed = round(1000 * (perf_counter() - start))
                trace = store.traces[-1]
                models = [s for s in trace.spans if s.model_name]

                def total(attr, models=models):
                    values = [getattr(s, attr) for s in models]
                    return sum(values) if values and None not in values else None

                row = {
                    **case,
                    "actual_target": trace.target,
                    "confidence": trace.confidence,
                    "tools": [s.tool_name for s in trace.spans if s.tool_name],
                    "resources": [
                        s.component for s in trace.spans if s.operation == "resources/read"
                    ],
                    "action": action,
                    "duration_ms": elapsed,
                    "input_tokens": total("input_tokens"),
                    "output_tokens": total("output_tokens"),
                }
                rows.append(row)
                print(case["id"], trace.target, trace.confidence, action, row["tools"], flush=True)
                if case["id"] == "knowledge_1":
                    (ROOT / "results" / f"lab3-{args.label}-trace.txt").write_text(
                        trace.render() + "\n", "utf8"
                    )
    finally:
        await gateway.close()
    if not rows:
        raise ValueError("Нет выбранных запросов")
    correct = sum(c["actual_target"] == c["expected_target"] for c in rows)
    result = {
        "model": llm.model,
        "temperature": 0.0,
        "max_tokens": 384,
        "context": ctx,
        "correct": correct,
        "total": len(rows),
        "routing_accuracy": correct / len(rows),
        "cases": rows,
    }
    (ROOT / "results" / f"lab3-{args.label}.json").write_text(
        json.dumps(result, indent=2, ensure_ascii=False) + "\n", "utf8"
    )
    print(f"{correct}/{len(rows)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--label", choices=["v1", "v2", "check"], default="check")
    parser.add_argument("--only", help="Идентификаторы через запятую")
    asyncio.run(run(parser.parse_args()))
