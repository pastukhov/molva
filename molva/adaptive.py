"""Audit once, then buy additional evidence in isolated interview batches."""

import json
import re
from typing import Literal

from .study import Prediction, digest, save


class Finding(Prediction):
    category: Literal["defect", "ux", "need"]


class LimitReached(Exception):
    pass


class Budget:
    """Sequential admission control. Provider usage overrides local estimates."""

    def __init__(self, options, prices, usage):
        self.options = options
        self.prices = prices
        self.usage = usage
        self.tokens = 0
        self.usd = 0.0 if prices else None
        self.overrun = False

    def snapshot(self):
        return {
            "calls": len(self.usage),
            "tokens": self.tokens,
            "usd": self.usd,
            "estimate_exceeded": self.overrun,
        }

    def allow(self, system, content, output):
        opt = self.options
        # Conservative UTF-8 byte estimate; image and provider framing are configurable.
        estimate = (
            opt.overhead_tokens
            + len(system.encode())
            + sum(
                len(p["text"].encode()) if p["type"] == "text" else opt.image_tokens
                for p in content
            )
        )
        if opt.max_tokens and self.tokens + estimate + output > opt.max_tokens:
            raise LimitReached("max_tokens")
        if (
            opt.max_usd
            and self.usd + (estimate * self.prices[0] + output * self.prices[1]) / 1e6
            > opt.max_usd
        ):
            raise LimitReached("max_usd")
        return output

    def record(self, tag):
        entry = self.usage[tag]
        i, o = entry["input"], entry["output"]
        if any(type(n) is not int or n < 0 for n in (i, o)) or i + o == 0:
            raise ValueError("Adaptive mode requires token usage from the endpoint")
        self.tokens += i + o
        if self.prices:
            entry["usd"] = (i * self.prices[0] + o * self.prices[1]) / 1e6
            self.usd += entry["usd"]
        opt = self.options
        self.overrun = bool(
            (opt.max_tokens and self.tokens > opt.max_tokens)
            or (opt.max_usd and self.usd > opt.max_usd)
        )


def words(text):
    return set(re.findall(r"\w{4,}", text.casefold()))


def select(cfg, parts, background, index=0):
    """Select bounded excerpts from an explicit respondent-facing allowlist."""
    wanted = words(json.dumps(background, ensure_ascii=False))
    choices = []
    for name, p in zip(cfg.inputs, parts, strict=True):
        if name not in cfg.adaptive.interview_inputs:
            continue
        if p["type"] == "image_url":
            choices.append((len(wanted & words(name)), name, p))
            continue
        content = json.loads(p["text"])["data"]
        for pos in range(0, len(content), 1600):
            excerpt = content[pos : pos + 1600]
            ref = f"{name}@{pos}"
            part = {
                "type": "text",
                "text": json.dumps({"file": ref, "data": excerpt}, ensure_ascii=False),
            }
            choices.append((len(wanted & words(name + " " + excerpt)), ref, part))
    if not choices:
        raise ValueError("No interview material")
    ranked = sorted(choices, key=lambda item: -item[0])
    images = [item for item in ranked if item[2]["type"] == "image_url"]
    texts = [item for item in ranked if item[2]["type"] == "text"]
    slots = cfg.adaptive.excerpts
    if images and (slots >= 2 or not texts):
        # Protect one visual slot from word-count bias. Rotate equal-score ties.
        top = [item for item in images if item[0] == images[0][0]]
        chosen = [top[index % len(top)], *texts[:1]]
        chosen.extend(
            item for item in ranked if item not in chosen and len(chosen) < slots
        )
    else:
        chosen = ranked[:slots]
    return [p for _, _, p in chosen], [ref for _, ref, _ in chosen]


def identity(row):
    return " ".join(re.findall(r"\w+", row["scenario"].casefold()))


FORMAT = """Верни JSON-массив объектов {"scenario":"триггер и наблюдаемый симптом","evidence":"основание из материала","category":"defect","sources":[]}.
category — defect (возможная ошибка), ux (трение в интерфейсе) или need (неудовлетворённая потребность). Не упоминай методы, респондентов и их ID в scenario и evidence. Сортируй по убыванию проверяемости и значимости."""


async def execute(cfg, out, panel, ask, interview, budget, analysis):
    opt = cfg.adaptive
    batches = []
    records = {}
    additions = []
    bases = ("plain", "audit") if cfg.profile == "combined" else ("audit",)
    forecasts = []
    reason = "batch_limit"
    quiet = 0
    try:
        for method in bases:
            instruction = (
                "Проведи продуктовый аудит путей и пограничных состояний."
                if method == "audit"
                else ""
            )
            rows = await ask(
                method,
                f"{cfg.question}\n{instruction} Ровно {cfg.count} разных гипотез, sources всегда пуст.\n"
                + FORMAT,
                list[Finding],
                output=cfg.count * 300 + 200,
            )
            keys = {identity(row) for row in rows}
            if (
                len(rows) != cfg.count
                or len(keys) != cfg.count
                or "" in keys
                or any(row["sources"] for row in rows)
            ):
                raise ValueError(f"Invalid {method} size, scenarios or attribution")
            save(out / f"{method}.json", rows)
            forecasts.append(rows)
        baseline = []
        seen = set()
        for pair in zip(*forecasts, strict=True):
            for row in pair:
                if identity(row) not in seen:
                    seen.add(identity(row))
                    baseline.append(row)
        for start in range(0, len(panel), 5):
            if batches:
                last = batches[-1]
                if opt.max_tokens and budget.tokens + last["tokens"] > opt.max_tokens:
                    reason = "max_tokens"
                    break
                if opt.max_usd and budget.usd + last["usd"] > opt.max_usd:
                    reason = "max_usd"
                    break
            before = budget.snapshot()
            batch = {}
            for pid, segment in panel[start : start + 5]:
                _, data = await interview(pid, segment)
                records[pid] = batch[pid] = data
            known = [r["scenario"] for r in baseline + additions]
            prompt = f"""{cfg.question}
Сопоставь только эту пятёрку интервью с известными гипотезами. Верни от 0 до {cfg.count} новых гипотез. Если нет новых триггеров или симптомов, верни []. Перефразирование не считается. В sources перечисли ID из этой пятёрки, у каждого вывода хотя бы одно основание. Отказ не означает спрос.
{FORMAT}
""" + json.dumps({"known": known, "interviews": batch}, ensure_ascii=False)
            proposed = await ask(
                f"batch-{len(batches) + 1}",
                prompt,
                list[Finding],
                subset=analysis,
                output=cfg.count * 300 + 200,
            )
            if len(proposed) > cfg.count:
                raise ValueError("Too many proposals")
            fresh = []
            for row in proposed:
                if (
                    not row["sources"]
                    or not set(row["sources"]) <= batch.keys()
                    or not identity(row)
                ):
                    raise ValueError("Invalid scenario or batch attribution")
                if identity(row) not in seen:
                    fresh.append(row)
                    seen.add(identity(row))
            additions.extend(fresh)
            spend = budget.usd - before["usd"] if budget.prices else None
            unit = spend / len(fresh) if fresh and spend is not None else None
            batches.append(
                {
                    "participants": list(batch),
                    "new": fresh,
                    "tokens": budget.tokens - before["tokens"],
                    "usd": spend,
                    "usd_per_new": unit,
                }
            )
            quiet = 0 if fresh else quiet + 1
            if quiet >= opt.patience:
                reason = "saturation"
                break
            if opt.max_usd_per_new and (unit is None or unit > opt.max_usd_per_new):
                reason = "max_usd_per_new"
                break
            if len(additions) >= cfg.count:
                reason = "list_full"
                break
    except LimitReached as exc:
        reason = str(exc)
    if budget.overrun:
        reason = "budget_overrun"
    save(out / "interviews.json", records)
    save(
        out / "progress.json",
        {
            "stop": reason,
            "batches": batches,
            "total": budget.snapshot(),
            "audit_included": True,
            "profile": cfg.profile,
        },
    )
    if not batches:
        raise ValueError(
            "Budget exhausted before first complete batch; see progress.json"
        )
    # Keep novel findings first. The interleaved baseline supplies remaining ranks.
    ranked = (additions + baseline)[: cfg.count]
    save(out / f"{cfg.profile}.json", ranked)
    save(
        out / "frozen.json",
        {m: digest(out / (m + ".json")) for m in (*bases, cfg.profile)},
    )
