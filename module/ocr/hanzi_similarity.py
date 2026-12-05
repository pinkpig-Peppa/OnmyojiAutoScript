# This Python file uses the following encoding: utf-8
"""Zero-dependency Chinese character visual/structural similarity for brush-font OCR.

Onmyoji uses stylized calligraphy / brush fonts where PaddleOCR frequently confuses
visually similar glyphs (e.g. 第/名/书, 章/早, 十/千/干, 八/人, 骨/胃, 针/计, 阎/阁, 日/目).
At the same time, distinct numerals (七 vs 八, 1 vs 2) must NEVER fuzzy-match each
other so chapter numbers, preset slots, and team indices remain unambiguous.
"""
from __future__ import annotations

from collections import defaultdict


_STRICT_DIGITS: frozenset[str] = frozenset(
    '0123456789零一二三四五六七八九壹贰叁肆伍陆柒捌玖'
)

# High-frequency visual confusable clusters observed in Onmyoji UI & brush fonts
_CONFUSABLE_CLUSTERS: tuple[str, ...] = (
    '第名书弟茅笛',
    '章早音草童障',
    '十千干士土+',
    '八人入乂',
    '一—ˉ-_',
    '二工=',
    '三王丰',
    '四皿西回田',
    '五丑正',
    '六穴立兴',
    '七匕弋',
    '九丸凡久几',
    '零〇O0o',
    '日曰目白自旧旦田口',
    '月用甩同周丹',
    '拥用佣',
    '阎阁闾阔',
    '度渡席庶',
    '玉王主玊',
    '狂往旺任',
    '骨胃肯育青',
    '破坡被披跛',
    '势执热挚垫',
    '针计汁什讨',
    '女汝母文',
    '歌哥歇',
    '伎技枝妓仗',
    '荒谎慌茫',
    '骷枯姑估古',
    '髅楼搂篓',
    '蜘知痴',
    '蛛株珠殊朱',
    '海悔梅每',
    '火大犬太灭',
    '道逍造通遗',
    '馆倌官管倍',
    '突实灾买',
    '逢缝峰锋烽',
    '魔魇摩磨麾',
    '预顶硕项领颖',
    '设没投役股',
    '确硝碑碘角',
    '定淀绽室完宝',
    '挑桃跳逃兆',
    '战浅贱残钱',
    '准淮难谁推维',
    '备各条务',
    '退追返腿',
    '出山击茁',
    '刷剧刚刮',
    '新薪亲析斤',
    '探深琛染',
    '索素紧紫累',
    '御卸衔迎',
    '魂魄瑰鬼云',
    '觉党赏受宽',
    '醒醋醇酷配',
    '鬼兔龟曳',
    '夜液掖腋',
    '行衍街衡',
    '悬县昙',
    '赏裳常堂掌',
    '封对村射时',
    '印卯即却叩',
    '寮僚寥察寨',
    '结洁桔吉诘',
    '界思男胃累',
    '个介竹',
)

# Common CJK radical groups for mild structural similarity in longer phrases/quizzes
_RADICAL_CLUSTERS: tuple[str, ...] = (
    '江河湖海波浪流深浅清混渡满源溪池汁液酒泣泪洞洲',
    '打扫把拉推拥抱挑振捉捕指按挂持拾抬投技披抚护拭',
    '吃喝吹呼喊叫吐吸唱叹吵味咬吞吟鸣唯嘴咐',
    '林森树枝株梅桃柳松柏桥村材枯根格框桶楼樱',
    '花草茶药荷莲落菜蓝藏荒茫茅茵菌菊菩萌萤',
    '铁铜银针钟钢钱铃铅锋错镜镇锁锻铠铭铮',
    '说话语词读课谁调谈论识设记诉评证试诗诚该详',
    '他你作住位低体何余佛依侠侣侦侧侮倍倌僚',
    '快慢忙怕怜悔恨恼悄悟惊惧惨惰愧慈慎慌慕',
    '红绿线织细终经结统继绩维绵绸缎缚缝缠缩',
    '远近进退送迷追逃选通速造逢连迹迫述迷途遗逍',
    '烧烤烟灯炎炉炮烂烈烛烦烘熄熊熏燃爆焰煌',
    '地场城坛坡坤坦坪垂型埋培基堂堆堕堡塔塞境墓壁',
    '砍研砖碎碗碟碧碳碰确碑磁磨磷磺礁',
)


def _build_pair_map(clusters: tuple[str, ...]) -> dict[str, set[str]]:
    mapping: dict[str, set[str]] = defaultdict(set)
    for group in clusters:
        chars = set(group)
        for ch in chars:
            mapping[ch].update(chars - {ch})
    return dict(mapping)


_CONFUSABLE_MAP: dict[str, set[str]] = _build_pair_map(_CONFUSABLE_CLUSTERS)
_RADICAL_MAP: dict[str, set[str]] = _build_pair_map(_RADICAL_CLUSTERS)


def is_cjk(text: str) -> bool:
    return any('\u4e00' <= ch <= '\u9fff' for ch in text)


def char_similarity(a: str, b: str) -> float:
    """Return glyph-level visual similarity in [0.0, 1.0]."""
    if a == b:
        return 1.0
    if not a or not b:
        return 0.0
    if a in _STRICT_DIGITS and b in _STRICT_DIGITS:
        return 0.0
    if b in _CONFUSABLE_MAP.get(a, ()):
        return 0.88
    if b in _RADICAL_MAP.get(a, ()):
        return 0.45
    return 0.0


def text_similarity(a: str, b: str) -> float:
    """Compute glyph-aware similarity in [0.0, 1.0] with strict numeral-conflict protection."""
    if a == b:
        return 1.0
    if not a or not b:
        return 0.0

    m, n = len(a), len(b)
    # Fast guard: aligned strings with distinct strict digits (e.g. 第二十七章 vs 第二十八章)
    if m == n:
        for ca, cb in zip(a, b):
            if ca != cb and ca in _STRICT_DIGITS and cb in _STRICT_DIGITS:
                return 0.35

    digits_a = [ch for ch in a if ch in _STRICT_DIGITS]
    digits_b = [ch for ch in b if ch in _STRICT_DIGITS]
    if digits_a and digits_b and len(digits_a) == len(digits_b) and digits_a != digits_b:
        return 0.35

    # Weighted Levenshtein DP where visual confusables cost 0.12 and strict digit edits cost >1
    prev = [0.0] * (n + 1)
    for j in range(1, n + 1):
        prev[j] = prev[j - 1] + (1.55 if b[j - 1] in _STRICT_DIGITS else 1.0)

    for i in range(1, m + 1):
        ca = a[i - 1]
        del_cost = 1.55 if ca in _STRICT_DIGITS else 1.0
        curr = [prev[0] + del_cost] + [0.0] * n
        for j in range(1, n + 1):
            cb = b[j - 1]
            ins_cost = 1.55 if cb in _STRICT_DIGITS else 1.0
            if ca == cb:
                sub_cost = 0.0
            elif ca in _STRICT_DIGITS and cb in _STRICT_DIGITS:
                sub_cost = 2.2
            else:
                sub_cost = 1.0 - char_similarity(ca, cb)
            curr[j] = min(
                prev[j] + del_cost,
                curr[j - 1] + ins_cost,
                prev[j - 1] + sub_cost,
            )
        prev = curr

    max_len = float(max(m, n))
    return max(0.0, min(1.0, 1.0 - prev[n] / max_len))


def fuzzy_substring_score(text: str, keyword: str) -> float:
    """Return the highest visual similarity of any equal-length window of *text* against *keyword*."""
    if not text or not keyword:
        return 0.0
    if keyword in text:
        return 1.0
    klen = len(keyword)
    tlen = len(text)
    if tlen < klen:
        return text_similarity(text, keyword) if klen - tlen <= 1 else 0.0
    best = 0.0
    for start in range(tlen - klen + 1):
        score = text_similarity(text[start:start + klen], keyword)
        if score > best:
            best = score
    return best


def best_fuzzy_match(
    target: str,
    candidates: list[str] | tuple[str, ...],
    threshold: float = 0.86,
) -> tuple[int | None, float]:
    """Return ``(index, score)`` of the best candidate >= *threshold*, or ``(None, 0.0)``."""
    if not target or not candidates:
        return None, 0.0
    best_idx: int | None = None
    best_score = 0.0
    second_score = 0.0
    for idx, cand in enumerate(candidates):
        score = fuzzy_substring_score(str(cand), target)
        if score > best_score:
            second_score = best_score
            best_score = score
            best_idx = idx
        elif score > second_score:
            second_score = score
    if best_idx is None or best_score < threshold:
        return None, 0.0
    # Reject ambiguous near-ties unless exact 1.0
    if best_score < 1.0 and second_score >= threshold and (best_score - second_score) < 0.04:
        return None, 0.0
    return best_idx, best_score
