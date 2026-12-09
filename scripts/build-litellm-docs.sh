#!/usr/bin/env bash
# 构建 LiteLLM 文档站点（Docusaurus 3.8，离线版，输出 build/）。
#
# 用法: build-litellm-docs.sh <源码目录> <输出目录> [语言] [litellm-zh 目录]
#
#   <语言>          zh（默认取 litellm-zh 的词库汉化）或 en（上游英文原文）
#   <litellm-zh>    lang=zh 时必填：litellm-zh 仓库的检出目录，读其中的 translations/
#
# 前提: 已 checkout 上游代码并应用 patches/litellm-docs/offline.patch，
#       Node >= 22.18（见 package.json engines）。
#
# 注意: 产物使用 / 开头的绝对资源路径（baseUrl: '/'），
#       不能双击 index.html 打开，需要静态服务器或部署到站点根目录。
set -euo pipefail

# 脚本自身目录。必须在 cd 进源码目录之前解析：CI 用相对路径调用
# （bash build-tools/scripts/build-litellm-docs.sh src out/x），cd 之后相对路径失效。
# 反斜杠统一成 /，兼容 Git Bash 下的 Windows 风格路径。
self_path=${BASH_SOURCE[0]//\\//}
case "$self_path" in
  */*) script_dir=$(cd "${self_path%/*}" && pwd) ;;
  *)
    resolved=$(command -v "${BASH_SOURCE[0]}" 2>/dev/null || true)
    resolved=${resolved//\\//}
    case "$resolved" in
      */*) script_dir=$(cd "${resolved%/*}" && pwd) ;;
      *)   script_dir=$PWD ;;
    esac
    ;;
esac

src=${1:?用法: build-litellm-docs.sh <源码目录> <输出目录> [语言] [litellm-zh 目录]}
out=${2:?用法: build-litellm-docs.sh <源码目录> <输出目录> [语言] [litellm-zh 目录]}
lang=${3:-en}
zh_dir=${4:-}

src=$(cd "$src" && pwd)
mkdir -p "$out"
out=$(cd "$out" && pwd)

if [ "$out" = "$src/build" ]; then
  echo "输出目录不能是源码自带的 build/ 目录，请换一个路径" >&2
  exit 1
fi

# 外链本地化要用的脚本和解释器，先确认好：npm ci + build 要半小时，
# 等到末尾才发现脚本丢了等于白跑一遍。
localize="$script_dir/localize-external-assets.py"
if [ ! -f "$localize" ]; then
  echo "::error title=缺少外链本地化脚本::${localize} 不存在，离线包会残留外链" >&2
  exit 1
fi
py=${PYTHON:-python3}
command -v "$py" >/dev/null 2>&1 || py=python

# Git Bash / MSYS 下 pwd 给的是 /d/tmp/... 形式，原生 python.exe 打不开；有 cygpath 就转。
native_path() {
  if command -v cygpath >/dev/null 2>&1; then cygpath -w "$1"; else printf '%s\n' "$1"; fi
}

# 汉化层同理提前确认：译文只存在于 litellm-zh 的 translations/，本仓库不存译好的页面副本。
zh_dicts=()
if [ "$lang" = zh ] || [ "$lang" = "zh-CN" ]; then
  if [ -z "$zh_dir" ] || [ ! -d "$zh_dir/translations" ]; then
    echo "::error title=缺少汉化词库::lang=zh 时第 4 个参数要指向 litellm-zh 检出目录（含 translations/）" >&2
    exit 1
  fi
  # 必须转成绝对路径：脚本下面会 cd 进源码目录，CI 传进来的 zh-layer 是相对路径，
  # 到时候 python 再按相对路径找词库就是 FileNotFoundError。
  zh_dir=$(cd "$zh_dir" && pwd)
  # zh-CN.json 是 litellm-zh 的界面词库，docs-zh.json 是文档站词库，后者优先覆盖前者。
  for dict in "$zh_dir/translations/zh-CN.json" "$zh_dir/translations/docs-zh.json"; do
    [ -f "$dict" ] && zh_dicts+=(--dict "$(native_path "$dict")")
  done
  if [ ${#zh_dicts[@]} -eq 0 ]; then
    echo "::error title=缺少汉化词库::${zh_dir}/translations 下没有 zh-CN.json 或 docs-zh.json" >&2
    exit 1
  fi
fi

cd "$src"

# NODE_OPTIONS 里若带着宿主注入的 --require，会让 webpack 子进程异常
unset NODE_OPTIONS

echo "[build] npm ci"
# 不能在 npm ci 之前设置 NODE_ENV=production，否则 npm 会跳过 devDependencies，
# 而 docusaurus 本体、dotenv 都在 dev 依赖里
npm ci --include=dev --no-audit --no-fund

export NODE_ENV=production
export NEXT_TELEMETRY_DISABLED=1

echo "[build] docusaurus build"
npm run build

if [ ! -f "$src/build/index.html" ]; then
  echo "docusaurus build 未生成 build/index.html" >&2
  exit 1
fi

rm -rf "$out"
mkdir -p "$out"
cp -a "$src/build/." "$out/"

# Docusaurus 没有 MkDocs 的 privacy 插件：正文里的远端图片、内嵌 iframe 会原样留在 HTML 里。
# 这里把它们抓到 assets/external/ 并改写链接，失败的保留原 URL（联网时仍能显示）。
echo "[build] 本地化外链资源"
"$py" "$(native_path "$localize")" "$(native_path "$out")" \
  --prefix assets/external --jobs 12 || true

# 汉化放在最后：改写的是渲染后的 HTML 文本节点，外链本地化已经改过一轮链接，
# 顺序反了会把刚换上的本地路径当成正文。报告写在产物目录旁边，不进 zip。
if [ ${#zh_dicts[@]} -gt 0 ]; then
  echo "[build] 应用 litellm-zh 汉化层"
  "$py" "$(native_path "$script_dir/localize-litellm-zh.py")" "$(native_path "$out")" \
    "${zh_dicts[@]}" --lang zh-CN --report "$(native_path "${out}-zh-report.json")" \
    --min-hits "${ZH_MIN_HITS:-100}"
fi

echo "[build] 完成，文件数: $(find "$out" -type f | wc -l)，体积: $(du -sh "$out" | cut -f1)"
