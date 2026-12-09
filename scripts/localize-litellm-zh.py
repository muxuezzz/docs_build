#!/usr/bin/env python3
"""把 litellm-zh 词库的汉化层应用到已构建的 LiteLLM 文档站（静态 HTML）上。

设计取舍（对齐 litellm-zh 的做法）：
  - 译文只以「词库」（英文原文 -> 中文）的形式存在 litellm-zh 仓库里，
    本仓库不保存任何译好的 .md / .html 副本，构建时按需取用。
  - 词库按整段文本精确命中才替换，不做模糊/机器翻译：没命中的文案保持英文原样，
    并计入报告，供后续补词库。宁可留英文，也不产出半截中文。
  - 只改渲染后的文本节点和少量展示属性；<script>/<style>/<pre>/<code> 里的内容
    （命令、代码、API 字段）一律不动。

用法:
  localize-litellm-zh.py <产物目录> --dict <词库.json> [--dict <词库2.json>] \
      [--lang zh-CN] [--report <报告.json>] [--min-hits 100]

词库格式（litellm-zh 的 translations/docs-zh.json）:
  {"strings": {"<英文原文>": "<中文译文>"}}
  也接受扁平的 {"<英文原文>": "<中文译文>"}，以及带 "language" 字段的对象。
"""
import argparse
import html as html_mod
import json
import re
import sys
from collections import Counter
from pathlib import Path

# 这些元素里的文本是代码 / 机器可读内容，不参与汉化。
SKIP_TAGS = {
    "script", "style", "pre", "code", "textarea", "svg", "math",
    "kbd", "samp", "var", "template",
}
# 这些属性是给人看的界面文案，允许翻译。
TEXT_ATTRS = {"placeholder", "aria-label", "alt", "title", "content"}

TOKEN_RE = re.compile(r"<!--.*?-->|<![^>]*>|<\?.*?\?>|</?[a-zA-Z][^>]*>", re.S)
ATTR_RE = re.compile(r"([\w:.-]+)(\s*=\s*)(\"([^\"]*)\"|'([^']*)')")
TAG_NAME_RE = re.compile(r"^</?\s*([a-zA-Z][\w:-]*)")
HTML_LANG_RE = re.compile(r"(<html\b[^>]*?)\slang\s*=\s*(\"[^\"]*\"|'[^']*')", re.I)
SENTENCE_SPLIT = re.compile(r"(?<=[.!?:])\s+")
# 只有符号/单个字母/纯数字的文本节点（图标、快捷键提示、分页序号）不值得统计，
# 否则报告的 top_misses 会被 "A"、"."、"\u200b" 这类噪声占满。
WORDS_RE = re.compile(r"[A-Za-z]{2}")


def load_dict(paths):
    """多个词库按顺序合并，后面的覆盖前面的。"""
    table = {}
    for path in paths:
        if not Path(path).is_file():
            raise SystemExit(f"词库文件不存在：{path}")
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("strings"), dict):
            data = data["strings"]
        elif isinstance(data, dict) and isinstance(data.get("translations"), dict):
            data = data["translations"]
        if not isinstance(data, dict):
            raise SystemExit(f"词库格式无法识别：{path}")
        for key, value in data.items():
            if not isinstance(key, str) or not isinstance(value, str):
                continue
            key, value = key.strip(), value.strip()
            # 英文里至少要有一个字母才值得翻译（纯数字/符号的键几乎都是误命中）。
            if not key or not value or key == value or not re.search(r"[A-Za-z]", key):
                continue
            table[" ".join(key.split())] = value
    return table


def normalize(text):
    return " ".join(text.split())


def escape_text(text):
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def lookup(table, raw):
    """返回 (译文, 命中方式)；整段不中时，若每一句都命中则整段替换。"""
    core = html_mod.unescape(raw).strip()
    if not core:
        return None
    hit = table.get(normalize(core))
    if hit is not None:
        return hit
    parts = SENTENCE_SPLIT.split(core)
    if len(parts) > 1:
        translated = [table.get(normalize(part)) for part in parts]
        if all(translated):
            return "".join(translated)
    return None


def translate_tag(tag, table, stats):
    """翻译标签上的展示属性；<meta> 只处理 description / og 描述类。"""
    is_meta = tag[:5].lower() == "<meta"
    if is_meta and not re.search(r"(name|property)\s*=\s*\"[^\"]*(description|title)\"", tag, re.I):
        return tag, 0

    hits = 0

    def repl(match):
        nonlocal hits
        name = match.group(1).lower()
        if name not in TEXT_ATTRS:
            return match.group(0)
        quote = '"' if match.group(4) is not None else "'"
        value = match.group(4) if match.group(4) is not None else match.group(5)
        if not value.strip():
            return match.group(0)
        translated = lookup(table, value)
        if translated is None:
            return match.group(0)
        hits += 1
        return f"{match.group(1)}{match.group(2)}{quote}{escape_text(translated)}{quote}"

    return ATTR_RE.sub(repl, tag), hits


def localize_file(path, table, stats, lang, misses):
    text = path.read_text(encoding="utf-8")
    lowered = text.lower()

    pieces = []
    pos = 0

    def take_text(segment):
        """翻译一段文本节点；空白和缩进原样保留。"""
        core = segment.strip()
        if not core or not WORDS_RE.search(core):
            return segment
        stats["text_nodes"] += 1
        translated = lookup(table, core)
        if translated is None:
            misses[normalize(html_mod.unescape(core))[:160]] += 1
            return segment
        lead = segment[:len(segment) - len(segment.lstrip())]
        trail = segment[len(segment.rstrip()):]
        stats["hits"] += 1
        return lead + escape_text(translated) + trail

    while True:
        match = TOKEN_RE.search(text, pos)
        if match is None:
            pieces.append(take_text(text[pos:]))
            break

        pieces.append(take_text(text[pos:match.start()]))
        tag = match.group(0)
        pos = match.end()

        if tag.startswith("<!"):
            pieces.append(tag)
            continue
        name_match = TAG_NAME_RE.match(tag)
        if name_match is None:
            pieces.append(tag)
            continue

        name = name_match.group(1).lower()
        closing = tag.startswith("</")
        self_closing = tag.rstrip().endswith("/>")

        if name in SKIP_TAGS and not closing and not self_closing:
            # 不能靠正则逐个标签走：<script> 里的比较符（i<n）、<pre> 里的示例代码都会被
            # 当成标签吃掉，进而把真正的闭合标签一起吞掉。这里直接跳到第一个闭合标签。
            close = lowered.find(f"</{name}", pos)
            if close < 0:
                pieces.append(tag)
                pieces.append(text[pos:])
                break
            pieces.append(tag)
            pieces.append(text[pos:close])
            pos = close
            continue

        if not closing:
            tag, attr_hits = translate_tag(tag, table, stats)
            stats["hits"] += attr_hits
        pieces.append(tag)

    result = "".join(pieces)
    if lang:
        result = HTML_LANG_RE.sub(lambda m: f'{m.group(1)} lang="{lang}"', result, count=1)
    return result


def main():
    parser = argparse.ArgumentParser(description="把 litellm-zh 词库应用到 LiteLLM 文档站")
    parser.add_argument("out_dir", help="已构建的站点目录")
    parser.add_argument("--dict", action="append", default=[], help="词库 JSON，可重复")
    parser.add_argument("--lang", default="zh-CN", help="写进 <html lang> 的语言标记")
    parser.add_argument("--report", help="输出命中/未命中报告 JSON")
    parser.add_argument("--min-hits", type=int, default=0, help="命中数下限，低于则返回非 0")
    parser.add_argument("--max-miss", type=int, default=300, help="报告里保留多少条未命中样本")
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    if not out_dir.is_dir():
        raise SystemExit(f"产物目录不存在：{out_dir}")
    if not args.dict:
        raise SystemExit("没有提供词库（--dict），汉化层无法应用")

    table = load_dict(args.dict)

    stats = Counter()
    misses = Counter()
    files = sorted(out_dir.rglob("*.html"))
    for path in files:
        original = path.read_text(encoding="utf-8")
        updated = localize_file(path, table, stats, args.lang, misses)
        if updated != original:
            path.write_text(updated, encoding="utf-8", newline="\n")
            stats["changed_files"] += 1

    print(
        f"[zh] 词库 {len(table)} 条，扫描 {len(files)} 个 HTML，"
        f"文本节点 {stats['text_nodes']}，命中 {stats['hits']}，"
        f"改动 {stats['changed_files']} 个文件"
    )

    if args.report:
        report = {
            "language": args.lang,
            "dictionaries": args.dict,
            "dictionary_entries": len(table),
            "html_files": len(files),
            "changed_files": stats["changed_files"],
            "text_nodes": stats["text_nodes"],
            "hits": stats["hits"],
            "misses_total": sum(misses.values()),
            "misses_unique": len(misses),
            "top_misses": [{"text": text, "count": count} for text, count in misses.most_common(args.max_miss)],
        }
        Path(args.report).write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print(f"[zh] 报告: {args.report}")

    if not table:
        print("词库为空，检查 litellm-zh 的 translations 目录", file=sys.stderr)
        return 1
    if not stats["hits"]:
        print(
            "::error title=汉化一条都没命中::词库已加载但没有任何文本命中，"
            "检查 litellm-zh 的 translations 路径与上游文案是否对得上",
            file=sys.stderr,
        )
        return 1
    if args.min_hits and stats["hits"] < args.min_hits:
        print(
            f"::warning title=汉化命中偏少::命中 {stats['hits']} 条，低于门槛 {args.min_hits}，"
            "按报告里的 top_misses 继续补 litellm-zh 的词库",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
