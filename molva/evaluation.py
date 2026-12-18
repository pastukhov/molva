"""Blind a frozen batch, then score independently collected verdicts."""

import json
import random
from typing import Literal

from pydantic import TypeAdapter

from .study import ARCHIVE_METHODS, Prediction, Strict, Text, digest, save


class Verdict(Strict):
    status: Literal["observed", "contradicted", "unknown"]
    reason: Text
    category: Literal["defect", "ux", "need", "other"] | None = None


def read(path):
    def unique(items):
        if len(dict(items)) != len(items):
            raise ValueError("Duplicate JSON key")
        return dict(items)

    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)


def freeze(root):
    files = {
        m: digest(root / (m + ".json"))
        for m in ARCHIVE_METHODS
        if (root / (m + ".json")).is_file()
    }
    validate(root, files)
    save(root / "frozen.json", files)


def forecasts(root):
    return validate(root, read(root / "frozen.json"))


def validate(root, frozen):
    if not 2 <= len(frozen) <= len(ARCHIVE_METHODS) or not set(frozen) <= set(
        ARCHIVE_METHODS
    ):
        raise ValueError("Expected two to five methods")
    rows = {}
    sizes = set()
    for method, sha in frozen.items():
        path = root / (method + ".json")
        if digest(path) != sha:
            raise ValueError("Forecast changed")
        items = TypeAdapter(list[Prediction]).validate_python(read(path))
        sizes.add(len(items))
        for i, row in enumerate(items, 1):
            rows[f"{method}:{i}"] = row
    if len(sizes) != 1 or not min(sizes):
        raise ValueError("Unequal or empty forecasts")
    return rows


def partition(ids, path):
    remaining = dict.fromkeys(ids)
    groups = TypeAdapter(list[list[Text]]).validate_python(read(path)) if path else []
    for group in groups:
        if len(group) < 2:
            raise ValueError("Group needs at least two IDs")
        for item in group:
            if item not in remaining:
                raise ValueError("Unknown or repeated ID")
            del remaining[item]
    return groups + [[item] for item in remaining]


def blind(root, groups=None, seed=None):
    rows = forecasts(root)
    clusters = partition(rows, groups)
    # Exact carryovers share a verdict even when both controls match.
    for ref, row in rows.items():
        if not ref.startswith(("adaptive:", "combined:")):
            continue
        for origin, source in rows.items():
            if not origin.startswith(("plain:", "audit:")) or source != row:
                continue
            left = next(g for g in clusters if origin in g)
            right = next(g for g in clusters if ref in g)
            if left is not right:
                left.extend(right)
                clusters.remove(right)
    random.Random(seed).shuffle(clusters)
    cases = {}
    key = {}
    for i, group in enumerate(clusters, 1):
        if len({item.split(":")[0] for item in group}) != len(group):
            raise ValueError("Cannot count two ranks from one method as one case")
        cid = f"H{i:02}"
        key[cid] = group
        cases[cid] = rows[group[0]].model_dump(include={"scenario", "evidence"})
    save(root / "cases.json", cases)
    save(root / "key.json", key)
    save(
        root / "sealed.json",
        {
            name: digest(root / name)
            for name in ("cases.json", "key.json", "frozen.json")
        },
    )


def cost(root):
    if not (root / "plan.json").exists():
        return None
    prices = read(root / "plan.json")["config"]["usd_per_million"]
    usage = read(root / "usage.json")
    if (
        not prices
        or not usage
        or any(None in (u["input"], u["output"]) for u in usage.values())
    ):
        return None
    return (
        sum(u["input"] * prices[0] + u["output"] * prices[1] for u in usage.values())
        / 1e6
    )


def score(root, results, families=None):
    rows = forecasts(root)
    if read(root / "sealed.json") != {
        name: digest(root / name) for name in ("cases.json", "key.json", "frozen.json")
    }:
        raise ValueError("Sealed files changed")
    key = read(root / "key.json")
    verdicts = TypeAdapter(dict[str, Verdict]).validate_python(read(results))
    if key.keys() != verdicts.keys():
        raise ValueError("Provide exactly one verdict per case")
    groups = partition(key, families)
    actors = {cid: {item.split(":")[0] for item in items} for cid, items in key.items()}
    observed = {cid for cid, v in verdicts.items() if v.status == "observed"}
    hits = [
        set().union(*(actors[c] for c in group if c in observed)) for group in groups
    ]
    report = {
        "cases": len(key),
        "families": len(groups),
        "usd": cost(root),
        "methods": {},
        "verdicts_sha256": digest(results),
        "groups": groups,
        "unique_cases": {
            c: key[c] for c in key if c in observed and len(actors[c]) == 1
        },
        "unique_families": [
            {"cases": g, "method": next(iter(h))}
            for g, h in zip(groups, hits)
            if len(h) == 1
        ],
    }
    lines = [
        "# Синтетические гипотезы",
        "",
        "Метод | Наблюдались | Опровергнуты | Неизвестно | Уникальные | Семейства с наблюдениями | Уникальные семейства",
        "---|---|---|---|---|---|---",
    ]
    for method in read(root / "frozen.json"):
        statuses = [v.status for c, v in verdicts.items() if method in actors[c]]
        stats = {k: statuses.count(k) for k in ("observed", "contradicted", "unknown")}
        stats.update(
            unique=sum(actors[c] == {method} for c in observed),
            families=sum(method in h for h in hits),
            unique_families=hits.count({method}),
        )
        report["methods"][method] = stats
        lines.append(" | ".join([method, *map(str, stats.values())]))
    classified = {cid: v.category for cid, v in verdicts.items() if v.category}
    if set(classified) - observed:
        raise ValueError("Classify only observed cases")
    if classified:
        report["verified_categories"] = {}
        lines.extend(
            [
                "",
                "## Оценка проверяющего",
                "",
                "Метод | Дефекты | UX | Потребности | Прочее | Без оценки | Уникальные дефекты",
                "---|---|---|---|---|---|---",
            ]
        )
        for method in report["methods"]:
            cases = [cid for cid in observed if method in actors[cid]]
            counts = {
                k: sum(classified.get(cid) == k for cid in cases)
                for k in ("defect", "ux", "need", "other")
            }
            counts["unclassified"] = sum(cid not in classified for cid in cases)
            counts["unique_defects"] = sum(
                actors[cid] == {method} and classified.get(cid) == "defect"
                for cid in cases
            )
            report["verified_categories"][method] = counts
            lines.append(" | ".join([method, *map(str, counts.values())]))
    categories = {}
    for cid, refs in key.items():
        for ref in refs:
            label = rows[ref].category
            if label:
                categories[ref] = {
                    "case": cid,
                    "category": label,
                    "status": verdicts[cid].status,
                }
    if categories:
        report["predicted_categories"] = categories
        lines.extend(
            [
                "",
                "## Предварительная классификация",
                "",
                "Прогноз | Случай | Категория | Проверка",
                "---|---|---|---",
            ]
        )
        for ref, item in sorted(categories.items()):
            lines.append(" | ".join([ref, *item.values()]))
    if (root / "progress.json").exists():
        progress = read(root / "progress.json")
        profile = progress.get("profile", "adaptive")
        if profile not in ("combined", "adaptive") or profile not in report["methods"]:
            raise ValueError("Progress does not match forecasts")
        total = report["usd"]
        audit = read(root / "usage.json")["audit"].get("usd")
        plain = (
            read(root / "usage.json")["plain"].get("usd")
            if profile == "combined"
            else 0
        )
        unique = report["methods"][profile]["unique"]
        extra = (
            total - audit - plain
            if plain is not None and total is not None and audit is not None
            else None
        )
        report[profile] = {
            "stop": progress["stop"],
            "batches": len(progress["batches"]),
            "audit_usd": audit,
            "plain_usd": plain,
            "incremental_usd": extra,
            "usd_per_unique_observation": total / unique
            if unique and total is not None
            else None,
            "incremental_usd_per_unique_observation": extra / unique
            if unique and extra is not None
            else None,
        }
        lines.extend(
            [
                "",
                "## Комбинированный режим"
                if profile == "combined"
                else "## Адаптивный режим",
                "",
                f"Завершено партий — {len(progress['batches'])}. Причина остановки — {progress['stop']}.",
            ]
        )
        if classified and set(classified) == observed and total is not None:
            defects = report["verified_categories"][profile]["unique_defects"]
            report[profile]["usd_per_unique_defect"] = (
                total / defects if defects else None
            )
            report[profile]["incremental_usd_per_unique_defect"] = (
                extra / defects if defects and extra is not None else None
            )
            if defects:
                lines.append(
                    f"На уникальный подтверждённый дефект ${total / defects:.4f}."
                )
        if extra is not None:
            lines.append(
                f"Всего ${total:.4f}, базовые запросы ${audit + plain:.4f}. Дополнительные затраты ${extra:.4f}."
            )
            if unique:
                lines.append(
                    f"На уникальное наблюдение ${total / unique:.4f}, сверх базы ${extra / unique:.4f}."
                )
    lines.extend(
        ["", "Наблюдаемое поведение само по себе не доказывает дефект или спрос."]
    )
    return report, "\n".join(lines) + "\n"
