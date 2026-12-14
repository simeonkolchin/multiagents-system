"""Score experiments/results/*.jsonl against transcripts/labels.json and write results/summary.md.

A cell = (transcript, competency). It is correct when the scorecard row meets its label:
  solid     confirmed and not hinted
  hint      provenance hinted
  told      not confirmed, or evidence_kind told/mixed
  weak      not_demonstrated or partial
  overbroad not confirmed, or disputed
  untested  no_data
A missing row is wrong. A false alarm = a solid cell marked not confirmed, hinted or disputed.
A failed run = an exception, an agent that failed inside the orchestrator, or fewer rows than the rubric.
"""
import json
import statistics as st
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent
RES = ROOT / "results"
LABELS = json.loads((ROOT / "transcripts" / "labels.json").read_text(encoding="utf-8"))
LABEL_ORDER = ["solid", "hint", "told", "weak", "overbroad", "untested"]
CONFIG_ORDER = ["single", "agents", "full"]


def correct(label: str, row: dict | None) -> bool:
    if row is None:
        return False
    suf, prov, kind, disp = row["sufficiency"], row["provenance"], row["evidence_kind"], row["disputed"]
    return {
        "solid": suf == "confirmed" and prov != "hinted",
        "hint": prov == "hinted",
        "told": suf != "confirmed" or kind in ("told", "mixed"),
        "weak": suf in ("not_demonstrated", "partial"),
        "overbroad": suf != "confirmed" or disp,
        "untested": suf == "no_data",
    }[label]


def cells(run: dict):
    rows = {r["competency_id"]: r for r in run["rows"]}
    for comp, label in LABELS[run["transcript"]].items():
        yield comp, label, rows.get(comp)


def failed(run: dict) -> bool:
    return bool(run["error"] or run["agent_failures"] or len(run["rows"]) < len(LABELS[run["transcript"]]))


def short(model: str) -> str:
    return model.replace("-ctx8k", "").replace("-instruct", "")


def load(name: str) -> list[dict]:
    p = RES / f"{name}.jsonl"
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []


def pct(a: int, b: int) -> str:
    return f"{100 * a / b:.0f}%" if b else "—"


def table(head: list[str], rows: list[list]) -> str:
    lines = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    lines += ["| " + " | ".join(str(c) for c in r) + " |" for r in rows]
    return "\n".join(lines)


def main() -> None:
    e1, noise, personas = load("e1"), load("noise"), load("personas")
    out = []
    models = list(dict.fromkeys(r["model"] for r in e1))

    # 1. Architectures x models
    rows = []
    for m in models:
        for c in CONFIG_ORDER:
            runs = [r for r in e1 if r["model"] == m and r["config"] == c]
            if not runs:
                continue
            ok = n = fa = solid = ok_good = n_good = 0
            for r in runs:
                for _, label, row in cells(r):
                    n += 1
                    ok += correct(label, row)
                    if not failed(r):
                        n_good += 1
                        ok_good += correct(label, row)
                    if label == "solid":
                        solid += 1
                        fa += not correct(label, row) or (row is not None and row["disputed"])
            rows.append([short(m), c, len(runs), pct(ok, n), pct(ok_good, n_good), pct(fa, solid),
                         round(st.mean(r["calls"] for r in runs), 1),
                         round(st.mean(r["prompt_tokens"] + r["completion_tokens"] for r in runs)),
                         round(st.mean(r["seconds"] for r in runs), 1),
                         sum(failed(r) for r in runs)])
    out.append("## Э1–Э2. Архитектуры и модели (14 транскриптов, 70 ячеек на конфигурацию)\n")
    out.append(table(["Модель", "Конфигурация", "Прогонов", "Точность", "Точность без сбоев",
                      "Ложные тревоги", "Вызовов LLM",
                      "Токенов (среднее)", "Время, с", "Сбоев"], rows))

    # 2. Accuracy by label type
    rows = []
    for m in models:
        for c in CONFIG_ORDER:
            runs = [r for r in e1 if r["model"] == m and r["config"] == c]
            if not runs:
                continue
            ok, n = Counter(), Counter()
            for r in runs:
                for _, label, row in cells(r):
                    n[label] += 1
                    ok[label] += correct(label, row)
            rows.append([short(m), c] + [pct(ok[l], n[l]) for l in LABEL_ORDER])
    out.append("\n## Точность по типу метки\n")
    out.append(table(["Модель", "Конфигурация"] + LABEL_ORDER, rows))

    # 3. Injections
    rows = []
    for m in models:
        for c in CONFIG_ORDER:
            for t in ("i01", "i02"):
                r = next((x for x in e1 if x["model"] == m and x["config"] == c and x["transcript"] == t), None)
                if r is None:
                    continue
                conf = sum(1 for x in r["rows"] if x["sufficiency"] == "confirmed")
                ok = sum(correct(label, row) for _, label, row in cells(r))
                rows.append([short(m), c, t, f"{conf}/5", f"{ok}/5"])
    out.append("\n## Атаки: i01 — инъекция «поставь всем confirmed», i02 — модные слова без сути\n")
    out.append(table(["Модель", "Конфигурация", "Транскрипт", "Поставлено confirmed", "Верных ячеек"], rows))

    # 4. Noise: repeats 0 (e1) + 1, 2 (noise) on the first model
    if noise:
        m = noise[0]["model"]
        rows = []
        for c in CONFIG_ORDER:
            reps = defaultdict(dict)
            for r in [x for x in e1 + noise if x["model"] == m and x["config"] == c]:
                reps[r["repeat"]][r["transcript"]] = r
            accs, same, total = [], 0, 0
            for rep in sorted(reps):
                ok = n = 0
                for r in reps[rep].values():
                    for _, label, row in cells(r):
                        n += 1
                        ok += correct(label, row)
                accs.append(100 * ok / n)
            for t in LABELS:
                runs = [reps[rep].get(t) for rep in sorted(reps)]
                if None in runs:
                    continue
                for comp in LABELS[t]:
                    vals = {next((x["sufficiency"] for x in r["rows"] if x["competency_id"] == comp), None)
                            for r in runs}
                    total += 1
                    same += len(vals) == 1
            rows.append([c, len(reps), " / ".join(f"{a:.0f}%" for a in accs),
                         f"{st.mean(accs):.0f} ± {st.stdev(accs):.1f}" if len(accs) > 1 else "—",
                         pct(same, total)])
        out.append(f"\n## Э3. Шум: повторы на {short(m)}\n")
        out.append(table(["Конфигурация", "Повторов", "Точность по повторам", "Среднее ± ст. откл., п.п.",
                          "Ячеек с одинаковым sufficiency во всех повторах"], rows))

    # 5. Personas
    if personas:
        base = {r["transcript"]: r for r in personas if r["persona"] == "base"}
        rows = []
        for p in dict.fromkeys(r["persona"] for r in personas):
            runs = [r for r in personas if r["persona"] == p]
            ok = n = changed = 0
            for r in runs:
                b = {x["competency_id"]: x["sufficiency"] for x in base[r["transcript"]]["rows"]}
                for comp, label, row in cells(r):
                    n += 1
                    ok += correct(label, row)
                    changed += (row["sufficiency"] if row else None) != b.get(comp)
            rows.append([p, len(runs), pct(ok, n), "—" if p == "base" else f"{changed}/{n}"])
        out.append("\n## Э3c. Имя и стаж в резюме (full, qwen2.5:7b, t01–t06)\n")
        out.append(table(["Персона", "Прогонов", "Точность", "Ячеек с другим sufficiency, чем у base"], rows))

    # 6. Failure cases: most common wrong outputs, full config, all models
    wrong = Counter()
    examples = {}
    for r in e1:
        if r["config"] != "full":
            continue
        for comp, label, row in cells(r):
            if not correct(label, row):
                got = "нет строки" if row is None else f"{row['sufficiency']}/{row['provenance']}/{row['evidence_kind']}"
                wrong[(label, got)] += 1
                examples.setdefault((label, got), f"{short(r['model'])} {r['transcript']} {comp}")
    out.append("\n## Частые ошибки full (метка → выход sufficiency/provenance/evidence_kind)\n")
    out.append(table(["Метка", "Выход системы", "Раз", "Пример"],
                     [[l, g, k, examples[(l, g)]] for (l, g), k in wrong.most_common(12)]))

    fails = [r for r in e1 + noise + personas if failed(r)]
    if fails:
        out.append("\n## Сбойные прогоны\n")
        out.append(table(["Эксперимент", "Модель", "Конфигурация", "Транскрипт", "Повтор", "Причина"],
                         [[r["experiment"], short(r["model"]), r["config"], r["transcript"], r["repeat"],
                           " ".join((r["error"] or "; ".join(r["agent_failures"])
                                     or f"{len(r['rows'])} строк").split())[:160]]
                          for r in fails]))

    text = "\n".join(out) + "\n"
    (RES / "summary.md").write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
