"""Local, deterministic keyword extraction and extractive summaries.

No generative API or subscriber data leaves the runner. All terms and summary
sentences derive from the actual transcript, not from a guessed video topic.
"""
from __future__ import annotations

import collections
import math
import re
import unicodedata
from functools import lru_cache

# Suppress filler, non-independent nouns and pronouns frequently produced by ASR.
STOP = set("""
こと もの ところ ため よう そう これ それ あれ どれ ここ そこ あそこ
私 わたし 僕 ぼく 俺 あなた 君 彼 彼女 人 みんな 自分 方 さん ちゃん くん
今 今日 昨日 明日 最近 時 後 前 中 最初 最後 一つ ひとつ 二つ 三つ
何 なん 何か なに どこ いつ 誰 だれ どちら わけ はず つもり
感じ 話 問題 場合 意味 方法 結果 理由 実際 本当 基本 結局 大変 一生懸命 そのもの その頃
それぞれ たくさん こちら そちら 皆さん 皆様 ちょっと すごく
です ます する いる ある なる できる いう 思う いく くる みる
こういう そういう という だから そして 例えば たとえば
captions auto generated caption transcript subtitles
""".split())
# Used solely as a fallback if the local tokenizer is unavailable; values must
# occur verbatim in the transcript. Never insert a topic not in the source.
FALLBACK_TERMS = (
    "自己肯定感", "自己価値", "自己開示", "自己否定", "心理的境界線",
    "恋愛オーダーノート", "オーダーノート", "愛着障害", "アダルトチルドレン",
    "コミュニケーション", "パートナーシップ", "人間関係", "無意識",
    "潜在意識", "思い込み", "自己責任", "引き寄せ", "価値観",
    "すれ違い", "話し合い", "不安", "安心感", "信頼感", "信頼",
    "感情", "愛情", "恋愛", "夫婦", "喧嘩", "カップル", "境界線",
    "パートナー", "メンタル", "音声データ", "文字起こし", "音声認識",
    "Googleドライブ", "テスト音声", "テスト", "幸せ",
)
WORD = re.compile(r"[一-龯々]{2,}|[ァ-ヴー]{2,}|[a-zA-Z][a-zA-Z0-9+._-]{2,}")
BOUNDARY = re.compile(r"[。！？!?]+(?:[」』】])?|\n+")
TIMESTAMP = re.compile(r"(?m)^\s*(?:\[\d{1,3}:\d\d(?::\d\d)?\]|\d{1,3}:\d\d(?::\d\d)?\s*[-–])\s*")
CAPTION_HEADER = re.compile(r"(?im)^\s*captions:\s*(?:auto-generated|manual|generated)\s*$")


def clean_text(text: str) -> str:
    # Keep semantic punctuation and newlines, remove technical subtitle headers.
    text = unicodedata.normalize("NFKC", str(text or ""))
    text = CAPTION_HEADER.sub("", text)
    text = TIMESTAMP.sub("", text)
    return re.sub(r"[ \t]+", " ", text).strip()


def valid_term(word: str) -> bool:
    key = word.casefold()
    if not 2 <= len(word) <= 18 or key in STOP:
        return False
    if word.isdigit() or re.fullmatch(r"[ぁ-んー]+", word) and not 4 <= len(word) <= 8:
        return False
    if not re.search(r"[一-龯々ァ-ヴa-zA-Zぁ-ん]", word):
        return False
    return True


@lru_cache(maxsize=1)
def tokenizer():
    try:
        from janome.tokenizer import Tokenizer
        return Tokenizer()
    except ImportError:
        return None


def fallback_candidates(text):
    # Regex-only fallback: compact single script tokens and explicit source terms.
    found = [(m.group(), m.start(), 0.6) for m in WORD.finditer(text) if valid_term(m.group())]
    for word in FALLBACK_TERMS:
        found.extend((word, m.start(), 2.25) for m in re.finditer(re.escape(word), text))
    return found


def lexical_candidates(text):
    tok = tokenizer()
    if tok is None:
        return fallback_candidates(text)
    output, chain, cursor = [], [], 0

    def flush():
        # Adjacent meaningful nouns form recognisable phrases (e.g. 音声認識).
        for start in range(len(chain)):
            for size in (2, 3):
                group = chain[start:start + size]
                if len(group) != size or any(not p[2] and len(p[0]) > 1 for p in group):
                    continue
                word = "".join(p[0] for p in group)
                if not valid_term(word) or len(word) > 14 or word not in text:
                    continue
                output.append((word, group[0][1], 1.25 if size == 2 else 1.05))
        chain.clear()

    for t in tok.tokenize(text):
        surface = t.surface
        pos = t.part_of_speech.split(",")
        index = text.find(surface, cursor)
        if index < 0:
            index = cursor
        gap = text[cursor:index]
        cursor = index + len(surface)
        if gap:
            flush()
        noun = pos[0] == "名詞" and pos[1] not in {"非自立", "代名詞", "数", "接尾", "特殊"}
        if noun and surface.casefold() not in STOP and re.search(r"[一-龯々ァ-ヴa-zA-Zぁ-ん]", surface):
            # Unrecognised long blobs from Whisper errors should not rank as
            # meaningful nouns. Preserve actual repeated or domain expressions.
            unknown = getattr(t, "node_type", "") == "UNKNOWN"
            if unknown and not re.fullmatch(r"[ァ-ヴーa-zA-Z0-9+._-]+", surface) and text.count(surface) < 2:
                flush()
                continue
            allowed = valid_term(surface)
            chain.append((surface, index, allowed))
            if allowed:
                weight = 0.55 if unknown else 1.25 if pos[1] == "固有名詞" else 1.0
                output.append((surface, index, weight))
        elif pos[0] == "名詞" and pos[1] == "接尾" and chain and surface not in STOP and re.search(r"[一-龯々ァ-ヴ]", surface):
            # Suffixes such as 感, 性, 的 can be meaningful in compound nouns,
            # but should not be standalone keywords.
            chain.append((surface, index, True))
            flush()
        else:
            flush()
        # Bound chains to avoid quadratic growth on malformed transcripts.
        if len(chain) >= 6:
            flush()
    flush()
    # Preserve exact domain phrases when the dictionary splits unusual names.
    for term in FALLBACK_TERMS:
        for m in re.finditer(re.escape(term), text):
            output.append((term, m.start(), 2.25))
    return output


def keywords_for(text: str, limit: int = 8) -> list[str]:
    if not text:
        return []
    try:
        candidates = lexical_candidates(text)
    except Exception:
        # A malformed token must not discard a valid transcript.
        candidates = fallback_candidates(text)
    if not candidates:
        candidates = fallback_candidates(text)
    stats = {}
    for word, position, weight in candidates:
        if not valid_term(word):
            continue
        key = word.casefold()
        entry = stats.setdefault(key, {"word": word, "positions": set(), "weight": 0.0})
        entry["positions"].add(position)
        entry["weight"] = max(entry["weight"], weight)
    def score(entry):
        positions = entry["positions"]
        word = entry["word"]
        # Frequency (sublinear), domain/compound salience and an early-mention
        # bonus; don't let very long phrases dominate all concise candidates.
        return (1.6 * math.log2(len(positions) + 1) + entry["weight"] +
                min(len(word), 7) * 0.12 + 0.4 * (1 - min(1, min(positions) / max(1, len(text)))))
    ranked = sorted(stats.values(), key=lambda e: (-score(e), min(e["positions"]), e["word"]))
    chosen = []
    # Avoid reporting both near-identical overlapping lexical terms.
    for entry in ranked:
        word = entry["word"]
        if any(word in other or other in word for other in chosen):
            continue
        chosen.append(word)
        if len(chosen) >= limit:
            break
    if not chosen:
        for m in re.finditer(r"[一-龯々ァ-ヴ][一-龯々ァ-ヴー]{0,7}|[a-zA-Z][a-zA-Z0-9]{0,10}", text):
            word = m.group()
            if word.casefold() not in STOP and word not in chosen:
                chosen.append(word)
            if len(chosen) >= min(limit, 3):
                break
    return chosen


def sentence_units(text):
    # Retain punctuation, split readable lines, then split long ASR runs at the
    # nearest pause instead of discarding the latter half of a long transcript.
    result = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        start = 0
        for mark in re.finditer(r"[。！？!?]+(?:[」』】])?", line):
            unit = line[start:mark.end()].strip()
            if unit:
                result.append(unit)
            start = mark.end()
        tail = line[start:].strip()
        if tail:
            result.append(tail)
    bounded = []
    for unit in result:
        while len(unit) > 180:
            cuts = [m.end() for m in re.finditer("[、,;；]", unit[:181]) if m.end() >= 65]
            cut = max(cuts) if cuts else 180
            bounded.append(unit[:cut].strip())
            unit = unit[cut:].strip()
        if unit:
            bounded.append(unit)
    return list(dict.fromkeys(bounded))


def summary_for(text: str, keywords: list[str], limit: int = 420) -> str:
    if len(text) <= limit:
        return text
    units = sentence_units(text)
    if not units:
        return text[:limit]
    ranked = []
    for i, unit in enumerate(units):
        low = unit.casefold()
        matches = sum(1 for term in keywords if term.casefold() in low)
        score = 2.5 * matches + min(len(unit), 100) / 100 + (0.7 if i == 0 else 0)
        ranked.append((score, i, unit))
    ranked.sort(key=lambda row: (-row[0], row[1]))
    chosen, size = [], 0
    for _, i, unit in ranked:
        if len(chosen) >= 4:
            break
        if size + len(unit) + bool(chosen) > limit:
            continue
        chosen.append((i, unit))
        size += len(unit) + bool(size)
    return "\n".join(unit for _, unit in sorted(chosen)) or text[:limit]


def extract_metadata(text: str) -> tuple[str, str]:
    """Return (keywords, summary), sourced exclusively from transcript text."""
    cleaned = clean_text(text)
    if not cleaned:
        return "", ""
    keywords = keywords_for(cleaned)
    return "、".join(keywords), summary_for(cleaned, keywords)


def legacy_drive_keywords(text: str) -> str:
    """Exact legacy algorithm, only used to recognise its prior generated output."""
    clean = re.sub(r"\s+", " ", text).strip()
    words = re.findall(r"[一-龠ぁ-んァ-ヶー]{2,}", clean)
    stop = {"これ", "それ", "ため", "こと", "よう", "もの", "です", "ます", "さん", "いる", "ある", "する"}
    ranked = []
    for word in words:
        if word not in stop and word not in ranked:
            ranked.append(word)
    return "、".join(ranked[:8])
