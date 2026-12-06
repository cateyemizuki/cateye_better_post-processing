"""Read the executed reply's intent and score reusable stickers from their metadata."""

from collections.abc import Sequence
from dataclasses import dataclass
import re
import unicodedata
from typing import Any


_LABELLED_TONE = re.compile(
    r"(?:^|[\n。；;])\s*(?:本次)?(?:回复语气|表达语气|回复情绪|表达情绪|语气|情绪)\s*[：:]\s*([^\n。；;]{1,60})(?=[\n。；;]|$)"
)
_MOODS = (
    ("开心", "高兴", "喜悦", "快乐", "兴奋", "欢呼", "雀跃"),
    ("好笑", "大笑", "笑哭", "偷笑", "憋笑", "幽默", "滑稽", "调侃", "玩梗", "搞笑", "自嘲", "俏皮", "轻松"),
    ("可爱", "卖萌", "呆萌", "撒娇", "软萌"),
    ("尴尬", "害羞", "窘迫", "脸红", "羞涩", "不好意思", "社死"),
    ("无语", "吐槽", "白眼", "嫌弃", "汗颜", "无奈", "耸肩"),
    ("委屈", "难过", "伤心", "悲伤", "哭泣", "流泪", "沮丧", "失落"),
    ("生气", "愤怒", "暴怒", "气愤", "不爽", "恼火", "炸毛", "气鼓鼓"),
    ("惊讶", "惊呆", "震惊", "意外", "目瞪口呆"),
    ("疑问", "疑惑", "困惑", "不解", "迷茫", "问号"),
    ("赞同", "同意", "认可", "肯定", "点赞", "点头", "支持"),
    ("感谢", "感激", "谢谢", "致谢"),
    ("安慰", "安抚", "抱抱", "温柔", "关心", "鼓励"),
    ("疲倦", "好困", "疲劳", "犯困", "困倦", "没精神"),
    ("拒绝", "否定", "摇头", "反对"),
    ("平静", "淡定", "冷静", "从容", "沉稳"),
)
_WORDS = re.compile(r"[^\W_]+")


def reply_emoji_intent(args: Any) -> str:
    """Read an explicit emoji emotion, reply tone or labelled guidance from this reply."""
    if not isinstance(args, dict):
        return ""
    attachment = args.get("attach_emoji")
    if isinstance(attachment, dict):
        attachment = attachment.get("emotion")
    if isinstance(attachment, str) and attachment.strip():
        return attachment.strip()[:120]
    expression = args.get("expression_intent")
    tone = expression.get("tone") if isinstance(expression, dict) else None
    if isinstance(tone, str) and tone.strip():
        return tone.strip()[:120]
    guidance = args.get("reply_reference")
    labelled = _LABELLED_TONE.search(guidance) if isinstance(guidance, str) else None
    return labelled[1].strip() if labelled else ""


@dataclass(frozen=True)
class _Features:
    text: str
    moods: frozenset[int]
    pairs: frozenset[str]


def _features(value: str) -> _Features:
    text = " ".join(_WORDS.findall(unicodedata.normalize("NFKC", value).casefold()))
    moods = frozenset(index for index, words in enumerate(_MOODS) if any(word in text for word in words))
    pairs = frozenset(word[index:index + 2] for word in text.split() for index in range(len(word) - 1))
    return _Features(text, moods, pairs)


def _score(reference: _Features, candidate: _Features) -> float:
    shared_moods = reference.moods & candidate.moods
    if reference.moods and candidate.moods and not shared_moods:
        return 0.0
    if reference.text == candidate.text:
        return 1.0
    mood_score = len(shared_moods) / len(reference.moods | candidate.moods) if shared_moods else 0.0
    pair_count = len(reference.pairs) + len(candidate.pairs)
    overlap = 2 * len(reference.pairs & candidate.pairs) / pair_count if pair_count else 0.0
    if len(reference.text) >= 2 and reference.text in candidate.text:
        overlap = max(overlap, 0.75)
    return 0.7 * mood_score + (0.3 if shared_moods else 1.0) * overlap


def rank_emojis(
    references: Sequence[str],
    candidates: Sequence[tuple[str, str, str]],
    *,
    preferred: str = "",
) -> list[tuple[str, str]]:
    """Return positive matches by mean similarity to all incoming stickers or to the reply tone."""
    inputs = [features for text in references if (features := _features(text)).text]
    preferred_features = _features(preferred)
    if not inputs and not preferred_features.text:
        return []
    scored = []
    for image_hash, description, meaning in candidates:
        variants = [features for value in (description, meaning) if (features := _features(value)).text]
        if not variants:
            continue
        score = sum(max(_score(reference, candidate) for candidate in variants) for reference in inputs)
        weight = len(inputs)
        if preferred_features.text:
            score += max(_score(preferred_features, candidate) for candidate in variants) * max(1, weight)
            weight += max(1, weight)
        if score > 0:
            scored.append((score / weight, image_hash, description))
    scored.sort(key=lambda entry: entry[0], reverse=True)
    return [(image_hash, description) for _, image_hash, description in scored]
