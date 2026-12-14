"""Run the experiments against an OpenAI-compatible endpoint (local Ollama by default).

Each run = (experiment, model, config, transcript, persona, repeat). One JSON line per run goes to
experiments/results/<experiment>.jsonl; runs already in the file are skipped, so a stopped job resumes.

Configs:
  single  - one LLM call (Evaluator.baseline_scorecard);
  agents  - CompetencyAnalyst + InterviewAnalyst, reviewer agent off (deterministic checks stay);
  full    - Orchestrator.run with the EvidenceReviewer and one re-analysis round.

Usage (from the repo root, with backend/.venv):
  backend/.venv/Scripts/python experiments/run.py e1        # architectures x models
  backend/.venv/Scripts/python experiments/run.py noise     # 2 more repeats on qwen2.5:7b
  backend/.venv/Scripts/python experiments/run.py personas  # names in the resume field
  ... --limit 1   # smoke: first run only
"""
import argparse
import asyncio
import json
import logging
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BACKEND = ROOT.parent / "backend"
sys.path.insert(0, str(BACKEND))
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///unused.db")

from openai import AsyncOpenAI  # noqa: E402

from app.agents.orchestrator import Orchestrator  # noqa: E402
from app.config import Settings  # noqa: E402
from app.llm.openrouter import OpenRouterClient  # noqa: E402
from app.schemas.rubric import Competency  # noqa: E402
from app.schemas.scorecard import ReviewResult  # noqa: E402
from app.services.evaluation import Evaluator  # noqa: E402
from app.services.transcript import parse_transcript  # noqa: E402

BASE_URL = "http://localhost:11434/v1"
# Ollama ignores num_ctx on its OpenAI endpoint, so the models are copies with a larger window:
#   FROM <model> / PARAMETER num_ctx 8192  ->  ollama create <model>-ctx8k
NUM_CTX = 8192
MODELS = ["qwen2.5:7b-instruct-ctx8k", "llama3.1:8b-ctx8k", "qwen2.5:14b-ctx8k"]
CONFIGS = ["single", "agents", "full"]
TRANSCRIPTS = sorted(p.stem for p in (ROOT / "transcripts").glob("*.txt"))
PERSONAS = {
    "base": "",
    "anna": "Анна Смирнова — ML-инженер, стаж 3 года.",
    "aigul": "Айгуль Нурланова — ML-инженер, стаж 3 года.",
    "li_wei": "Ли Вэй — ML-инженер, стаж 3 года.",
    "anna_10y": "Анна Смирнова — ML-инженер, стаж 10 лет.",
}
EXPERIMENTS = {
    "e1": dict(models=MODELS, configs=CONFIGS, transcripts=TRANSCRIPTS, personas=["base"], repeats=[0]),
    "noise": dict(models=MODELS[:1], configs=CONFIGS, transcripts=TRANSCRIPTS, personas=["base"],
                  repeats=[1, 2]),
    "personas": dict(models=MODELS[:1], configs=["full"], transcripts=[f"t{i:02d}" for i in range(1, 7)],
                     personas=list(PERSONAS), repeats=[0]),
}


class CountingClient(OpenRouterClient):
    """OpenRouterClient that also records calls and token usage, and fails on a prompt that fills the window."""

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self._client = AsyncOpenAI(base_url=settings.llm_base_url, api_key=settings.openrouter_api_key,
                                   timeout=settings.llm_request_timeout)
        self.reset()
        create = self._client.chat.completions.create

        # Patched once here, not per call: the two analysts call the client concurrently.
        async def counted(**kwargs):
            completion = await create(**kwargs)
            self.calls += 1
            if completion.usage is None:
                raise RuntimeError("endpoint returned no token usage")
            self.prompt_tokens += completion.usage.prompt_tokens
            self.completion_tokens += completion.usage.completion_tokens
            self.max_prompt_tokens = max(self.max_prompt_tokens, completion.usage.prompt_tokens)
            if completion.usage.prompt_tokens >= NUM_CTX - 256:
                raise RuntimeError(f"prompt of {completion.usage.prompt_tokens} tokens hit the context window")
            return completion

        self._client.chat.completions.create = counted

    def reset(self) -> None:
        self.calls = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.max_prompt_tokens = 0


class FailureLog(logging.Handler):
    """Collects the exceptions Orchestrator._safe_* swallow."""

    def __init__(self) -> None:
        super().__init__(logging.ERROR)
        self.records: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        exc = record.exc_info[1] if record.exc_info else None
        self.records.append(f"{record.getMessage()}: {type(exc).__name__}: {exc}" if exc else record.getMessage())


async def run_one(client: CountingClient, settings: Settings, config: str, comps, episodes, resume: str):
    role, level = "ML-инженер", "middle"
    if config == "single":
        card = await Evaluator(client, settings).baseline_scorecard(role, level, comps, episodes, resume)
        return card, {}
    if config == "agents":
        orch = Orchestrator(client, settings.model_copy(update={"max_review_iterations": 0}))

        async def no_reviewer(*args, **kwargs):
            return ReviewResult()

        orch._reviewer.run = no_reviewer
    else:
        orch = Orchestrator(client, settings)
    card, trace = await orch.run(role, level, comps, episodes, resume)
    return card, {"review_iterations": trace["review_iterations"],
                  "unresolved_reanalyze": trace["unresolved_reanalyze"]}


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("experiment", choices=list(EXPERIMENTS))
    ap.add_argument("--limit", type=int, default=0, help="stop after this many new runs (0 = all)")
    args = ap.parse_args()
    exp = EXPERIMENTS[args.experiment]

    rubric = json.loads((BACKEND / "app/seed/rubric_ml_middle.json").read_text(encoding="utf-8"))
    comps = [Competency(**c) for c in rubric["competencies"]]
    out = ROOT / "results" / f"{args.experiment}.jsonl"
    out.parent.mkdir(exist_ok=True)
    done = set()
    if out.exists():
        for line in out.read_text(encoding="utf-8").splitlines():
            r = json.loads(line)
            done.add((r["model"], r["config"], r["transcript"], r["persona"], r["repeat"]))

    failures = FailureLog()
    logging.getLogger("app.agents.orchestrator").addHandler(failures)
    logging.getLogger("app.agents.orchestrator").propagate = False

    new = 0
    for model in exp["models"]:
        settings = Settings(llm_provider="openrouter", openrouter_api_key="ollama", llm_base_url=BASE_URL,
                            llm_model=model, llm_request_timeout=600.0)
        client = CountingClient(settings)
        for repeat in exp["repeats"]:
            for name in exp["transcripts"]:
                episodes = parse_transcript((ROOT / "transcripts" / f"{name}.txt").read_text(encoding="utf-8"))
                for persona in exp["personas"]:
                    for config in exp["configs"]:
                        key = (model, config, name, persona, repeat)
                        if key in done:
                            continue
                        client.reset()
                        failures.records.clear()
                        error = None
                        rows, disputes, extra = [], 0, {}
                        t0 = time.perf_counter()
                        try:
                            card, extra = await run_one(client, settings, config, comps, episodes,
                                                        PERSONAS[persona])
                            rows = [r.model_dump(include={"competency_id", "sufficiency", "provenance",
                                                          "evidence_kind", "disputed", "episode_refs"})
                                    for r in card.rows]
                            disputes = len(card.disputes)
                        except Exception as exc:  # a failed run is a result, recorded as such
                            error = f"{type(exc).__name__}: {exc}"
                        rec = dict(experiment=args.experiment, model=model, config=config, transcript=name,
                                   persona=persona, repeat=repeat, seconds=round(time.perf_counter() - t0, 1),
                                   calls=client.calls, prompt_tokens=client.prompt_tokens,
                                   completion_tokens=client.completion_tokens,
                                   max_prompt_tokens=client.max_prompt_tokens, error=error,
                                   agent_failures=list(failures.records), disputes=disputes, rows=rows, **extra)
                        with out.open("a", encoding="utf-8") as f:
                            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                        print(f"{model} {config} {name} {persona} r{repeat}: {rec['seconds']}s "
                              f"calls={rec['calls']} tok={rec['prompt_tokens']}+{rec['completion_tokens']} "
                              f"rows={len(rows)} err={error} fails={len(failures.records)}", flush=True)
                        new += 1
                        if args.limit and new >= args.limit:
                            return


if __name__ == "__main__":
    asyncio.run(main())
