#!/usr/bin/env python3
# 把上游文档源码里的「外部地址 / 质量门禁」改成本地形态，替代这几处上的行级补丁。
#
# 为什么不用 unified diff（与 offline-config.py 是同一个理由的延伸）：
#   这些文件每个 release 都会被上游重写一遍，而且改的往往就是我们要改的那几行：
#     * v0.32 的 main.html 顶部加了 issues 浮层按钮，hunk 上下文全是新的；
#     * v0.34 的 rtd_build.sh 把 DOCS_SITE_URL 从 .../zh/latest/ 换成 .../zh-cn/latest/，
#       补丁里作为上下文的那一行直接对不上，patch -F3 也救不了（fuzz 只放宽上下文，
#       不放宽被删改的行）；
#     * v0.34 的 index.md 在 star 按钮上方插了一段 <p><strong> 标题，hunk 又要靠 fuzz 才合上。
#   只要命中一次「我们改的那行上游也改了」，整个 offline.patch 就应用失败，CI 停在第一步。
#
# 这里改成按「必须存在的锚点字符串」就地改写，只做三件事：
#   1. docs/overrides/main.html  外链 base（docs.vllm.ai/projects/ascend）-> 本地站点地址
#   2. docs/source/index.md      GitHub star/watch/fork 按钮 -> 一个指向内网仓库的按钮
#   3. tools/rtd_build.sh        DOCS_SITE_URL 改成可覆盖值、去掉 mkdocs build 的 --strict
#
# 关键性质：
#   * 幂等 —— 第二次运行输出「无需改动」
#   * 锚点消失时不失败，只报 ::warning —— 这三处都只影响观感（链接指向、warning 门禁），
#     不该因为上游重排了页面就整站构建不出来；真出问题时在 CI 摘要里能看见
#   * 只认字符串不认行号，上游在别处加段落、调顺序都不影响
#
# 用法:
#   python scripts/offline-source.py <源码目录> \
#       --site-url http://vllm-ascend/docx.cw.com/ \
#       --repo-url http://git.cw.com/ascend/vllm-ascend
import argparse
import pathlib
import re
import sys

DOCS_BASE = 'https://docs.vllm.ai/projects/ascend/'
# 横幅地址是「固定 base + 语言段 + stable 版本号」，语言段与版本号在模板里都是
# {{ ... }} 表达式。内网站点没有语言子目录、也没有按版本分目录，所以两者一起去掉，
# 只留站点根：
#   https://docs.vllm.ai/projects/ascend/<lang>/<ver>  ->  <site_url>
DOCS_BASE_RE = re.compile(
    re.escape(DOCS_BASE) + r'(?:\{\{[^}]*\}\}/)?(?:\{\{[^}]*\}\})?')
MAIN_HTML = 'docs/overrides/main.html'
INDEX_MD = 'docs/source/index.md'
RTD_BUILD = 'tools/rtd_build.sh'

SITE_URL_LINE = re.compile(r'^([ \t]*export DOCS_SITE_URL=).*$', re.M)
GH_BUTTON_SCRIPT = re.compile(
    r'^[ \t]*<script[^>]*buttons\.github\.io[^>]*>\s*</script>[ \t]*$', re.M)
GH_BUTTON = re.compile(
    r'^[ \t]*<a[^>]*class="github-button"[^>]*>(.*?)</a>[ \t]*$')


def read(path):
    # newline='' 保留文件里的原始行尾，再统一成 LF：仓库内文本文件一律 LF，
    # 顺手把 CRLF 归一化掉（本地 core.autocrlf 检出过的副本也不会带歪）
    with open(path, encoding='utf-8', newline='') as fh:
        return fh.read().replace('\r\n', '\n')


def write(path, text):
    # 必须显式 newline='\n'：文本模式默认会把 \n 翻成 os.linesep，
    # 在 Windows 上跑一次就把上游的 LF 源码改成 CRLF，CI 上 patch/校验全部对不上。
    with open(path, 'w', encoding='utf-8', newline='\n') as fh:
        fh.write(text)


def warn(message):
    # 与 offline-config.py 的错误格式一致，方便在 Actions 摘要里直接看到
    sys.stdout.write(f'::warning title=离线化跳过::{message}\n')


def localize_main_html(path, site_url):
    """把 preview 横幅指向 docs.vllm.ai 的外链换成本地站点地址。

    横幅地址是「固定 base + 语言段 + stable 版本号」，两种写法都出现过
    （`<a href>` 与 markdown 链接），所以只认 base 这个锚点，语言段和版本号
    交给模板自己渲染 —— 内网站点没有语言子目录，语言段一起吃掉。
    """
    text = read(path)
    if DOCS_BASE not in text:
        if site_url in text:
            return f'{MAIN_HTML}: 外链已指向 {site_url}'
        warn(f'{MAIN_HTML} 里找不到 {DOCS_BASE}，横幅外链可能仍是外网地址')
        return f'{MAIN_HTML}: 未找到外链锚点，跳过'
    write(path, DOCS_BASE_RE.sub(site_url, text))
    return f'{MAIN_HTML}: {DOCS_BASE}<lang>/<ver> -> {site_url}'


def localize_index(path, repo_url):
    """首页的 GitHub star/watch/fork 按钮换成单个内网仓库按钮。

    buttons.github.io 的脚本离线加载不出来，三个按钮会退化成指向 github.com 的死链。
    逐行处理：第一个按钮原位替换，其余删掉，<p> 包裹和其它内容一律不动。
    """
    text = read(path)
    out = []
    count = 0
    lines = text.split('\n')
    i = 0
    while i < len(lines):
        line = lines[i]
        if GH_BUTTON_SCRIPT.match(line):
            # 连同紧跟的空行一起去掉，别在 <p> 里留一行空白
            i += 1
            while i < len(lines) and lines[i].strip() == '':
                i += 1
            continue
        m = GH_BUTTON.match(line)
        if m is None:
            out.append(line)
        else:
            count += 1
            if count == 1:
                out.append(f'<a class="md-button" href="{repo_url}">{m.group(1)}</a>')
        i += 1
    if count == 0:
        # 上游某天把按钮换成 markdown 链接、或者干脆删了，都不该让构建失败
        return f'{INDEX_MD}: 没有 github-button 按钮（已改写或上游已移除）'
    write(path, '\n'.join(out))
    return f'{INDEX_MD}: {count} 个 github 按钮 -> 1 个内网按钮'


def strip_strict(text):
    """去掉 mkdocs build 的 --strict（整行形式或行内形式都会命中）。"""
    lines = text.split('\n')
    kept = []
    changed = False
    for line in lines:
        if line.strip().rstrip('\\').strip() == '--strict':
            # 整行只有 --strict：上一行末尾的续行符也要一并去掉，否则留下悬挂的 \
            if kept and kept[-1].rstrip().endswith('\\'):
                kept[-1] = kept[-1].rstrip()[:-1].rstrip()
            changed = True
            continue
        if ' --strict' in line:
            line = line.replace(' --strict', '')
            changed = True
        kept.append(line)
    return '\n'.join(kept), changed


def localize_rtd_build(path, site_url):
    """rtd_build.sh 两处改动：中文分支的 site_url 变成可覆盖值、构建去掉 --strict。

    --strict 会让「nav 引用了不存在的页面」这类上游 warning 直接中止整站构建，
    而离线产物不需要这道质量门禁；链接问题交给构建后的 audit-offline.py。
    """
    text = read(path)
    report = []

    new_text, n = SITE_URL_LINE.subn(lambda m: f'{m.group(1)}"{site_url}"', text, count=1)
    if n:
        report.append(f'{RTD_BUILD}: DOCS_SITE_URL -> {site_url}')
        text = new_text
    else:
        warn(f'{RTD_BUILD} 里找不到 DOCS_SITE_URL 行，中文站点地址可能仍是外网值')

    if '--strict' not in text:
        report.append(f'{RTD_BUILD}: 已无 --strict')
    else:
        text, changed = strip_strict(text)
        if changed:
            report.append(f'{RTD_BUILD}: 去掉 mkdocs build 的 --strict')
        if '--strict' in text:
            warn(f'{RTD_BUILD} 里仍有 --strict，构建可能被上游 warning 中止')

    if report:
        write(path, text)
    return report


def main():
    ap = argparse.ArgumentParser(description='把上游文档源码的离线化改动从补丁改为锚点改写')
    ap.add_argument('src', help='上游源码目录')
    ap.add_argument('--site-url', default='http://vllm-ascend/docx.cw.com/',
                    help='离线站点根地址（写进横幅与 DOCS_SITE_URL）')
    ap.add_argument('--repo-url', default='http://git.cw.com/ascend/vllm-ascend',
                    help='内网仓库地址（首页按钮指向它）')
    args = ap.parse_args()

    root = pathlib.Path(args.src)
    if not root.is_dir():
        sys.stderr.write(f'::error title=源码目录不存在::{root}\n')
        return 1
    site_url = args.site_url if args.site_url.endswith('/') else args.site_url + '/'

    report = []
    if (root / MAIN_HTML).exists():
        report.append(localize_main_html(root / MAIN_HTML, site_url))
    else:
        warn(f'缺少 {MAIN_HTML}，横幅外链未改写')

    if (root / INDEX_MD).exists():
        report.append(localize_index(root / INDEX_MD, args.repo_url))
    else:
        warn(f'缺少 {INDEX_MD}，首页按钮未改写')

    if (root / RTD_BUILD).exists():
        report.extend(localize_rtd_build(root / RTD_BUILD, site_url))
    else:
        warn(f'缺少 {RTD_BUILD}，站点地址与 --strict 未改写')

    for line in report:
        print(f'  - {line}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
