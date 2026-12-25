#!/usr/bin/env python3
"""
keil-log-analyzer.py — Keil UV4 编译日志自动化解析工具

功能:
  1. 解析 UV4.exe 编译输出 (stdout/stderr / log file)
  2. 提取 errors / warnings / fatal / info
  3. 按文件分组错误位置
  4. 统计错误类别 (语法/链接/声明/类型)
  5. 输出结构化的 Markdown / JSON / 摘要报告
  6. 与上次编译对比差异

用法:
    # 从文件解析
    python keil-log-analyzer.py build.log

    # 从标准输入
    UV4.exe -b project.uvprojx -j0 2>&1 | python keil-log-analyzer.py -

    # 只看摘要
    python keil-log-analyzer.py build.log --summary

    # JSON 输出
    python keil-log-analyzer.py build.log --json

    # 与上次对比 (增量分析)
    python keil-log-analyzer.py build.log --diff previous.log

    # 持续监控 (tail 模式)
    python keil-log-analyzer.py --watch build.log
"""

import sys
import os
import re
import json
import time
from datetime import datetime
from collections import Counter, defaultdict

# ═════════════════════════════════════════════════════
# 1. 解析规则 (Keil UV4 + ARMCC 常见格式)
# ═════════════════════════════════════════════════════

# 通用错误: "file.c(line): error:  #20: identifier x is undefined"
RE_ERROR = re.compile(
    r'^(?:\.?[/\\]?)?'                     # optional leading path
    r'([^:]+?)'                             # filename (group 1)
    r'(?:\((\d+)\))?'                       # optional line number (group 2)
    r'\s*:\s*'
    r'(error|warning|fatal|note|info)'      # severity (group 3)
    r'(\s*#[^:]+)?'                         # optional error code #20 (group 4)
    r':\s*(.+)',                            # message (group 5)
    re.IGNORECASE
)

# 链接器错误: ".\Objects\firmware.axf: Error: L6218E: Undefined symbol xxx"
RE_LINKER = re.compile(
    r'([^:]+\.(?:axf|elf|out))\s*:\s*'
    r'(error|warning|fatal)'
    r'(:?\s*L\d+E)?'
    r':\s*(.+)',
    re.IGNORECASE
)

# 编译摘要: "0 Error(s), 0 Warning(s)" / "0 Errors, 0 Warnings"
# 注意: 原写法 (\d+)\s*Error[s]? 里的 [s]? 只匹配字母 s，而 Keil 实际输出是
# "Error(s)"（带括号），导致摘要行永远匹配不到、summary 恒为空。改用 (?:\(s\)|s)? 。
RE_SUMMARY = re.compile(
    r'(\d+)\s*Error(?:\(s\)|s)?\s*[,;]?\s*(\d+)\s*Warning(?:\(s\)|s)?',
    re.IGNORECASE
)

# ARMClang/AC6 格式: "firmware.c:42:5: error: expected ';'"
RE_AC6 = re.compile(
    r'^([^:]+):(\d+):(\d+):\s*(error|warning|fatal|note):\s*(.+)',
    re.IGNORECASE
)

# 工程统计: "Build Time: 00:00:05" 之类
RE_BUILD_TIME = re.compile(
    r'Build\s*[Tt]ime\s*:\s*([\d:]+)',
    re.IGNORECASE
)

# 内存占用: "Program Size: Code=1234 RO-data=567 RW-data=89 ZI-data=12345"
RE_MEMORY = re.compile(
    r'Program\s*Size\s*:\s*'
    r'Code\s*=\s*(\d+)'
    r'(?:\s+RO-data\s*=\s*(\d+))?'
    r'(?:\s+RW-data\s*=\s*(\d+))?'
    r'(?:\s+ZI-data\s*=\s*(\d+))?',
    re.IGNORECASE
)


# ═════════════════════════════════════════════════════
# 2. 错误分类
# ═════════════════════════════════════════════════════

ERROR_CATEGORIES = {
    'syntax':     ['expected', 'syntax', 'missing', 'unexpected', ';', '}'],
    'type':       ['incompatible', 'implicit', 'conflicting', 'type', 'cast'],
    'undefined':  ['undefined', 'undeclared', 'unresolved', 'unknown identifier'],
    'linker':     ['L6000', 'L6200', 'L6218', 'L6300', 'L6305', 'L6320',
                   'undefined symbol', 'multiply defined'],
    'include':    ['#include', 'no such file', 'cannot open', 'file not found'],
    'memory':     'out of memory|region|overflow|spilling',
    'warning':    ['warning', '#1-D', '#177', '#223', '#225', '#301', '#381', '#550', '#870'],
}

def categorize_error(msg):
    """对错误消息分类"""
    msg_lower = msg.lower()

    if re.search(r'L\d+E', msg):
        return 'linker'

    for cat, patterns in ERROR_CATEGORIES.items():
        if isinstance(patterns, str):
            if re.search(patterns, msg_lower):
                return cat
        else:
            for p in patterns:
                if p.lower() in msg_lower:
                    return cat
    return 'other'


# ═════════════════════════════════════════════════════
# 3. 解析器
# ═════════════════════════════════════════════════════

class BuildLog:
    def __init__(self):
        self.entries = []       # list of dicts
        self.summary = {}       # error/warning counts
        self.memory = {}        # code/ro/rw/zi sizes
        self.build_time = ""
        self.project = ""

    def parse_line(self, line, line_no=0):
        line_s = line.rstrip('\n\r')

        # Summary 必须先判: "0 Error(s), 0 Warning(s)" 形如 "xx Error: ..." 会被 RE_ERROR 误吃
        m = RE_SUMMARY.search(line_s)
        if m:
            self.summary = {
                'errors': int(m.group(1)),
                'warnings': int(m.group(2)),
            }
            return

        # Try AC6 format first
        m = RE_AC6.match(line_s)
        if m:
            self.entries.append({
                'type': 'diagnostic',
                'file': m.group(1),
                'line': int(m.group(2)),
                'col': int(m.group(3)),
                'severity': m.group(4).lower(),
                'code': '',
                'message': m.group(5),
                'raw': line_s,
                'category': categorize_error(m.group(5)),
            })
            return

        # Try standard Keil format
        m = RE_ERROR.match(line_s)
        if m:
            self.entries.append({
                'type': 'diagnostic',
                'file': m.group(1),
                'line': int(m.group(2)) if m.group(2) else 0,
                'col': 0,
                'severity': m.group(3).lower(),
                'code': (m.group(4) or '').strip(),
                'message': m.group(5),
                'raw': line_s,
                'category': categorize_error(f"{m.group(4) or ''} {m.group(5)}"),
            })
            return

        # Linker errors
        m = RE_LINKER.match(line_s)
        if m:
            self.entries.append({
                'type': 'diagnostic',
                'file': m.group(1),
                'line': 0,
                'col': 0,
                'severity': m.group(2).lower(),
                'code': m.group(3) or '',
                'message': m.group(4),
                'raw': line_s,
                'category': 'linker',
            })
            return

        # Summary 已在上方优先判定
        # Memory info
        m = RE_MEMORY.match(line_s)
        if m:
            self.memory = {
                'code': int(m.group(1)),
                'ro_data': int(m.group(2)) if m.group(2) else 0,
                'rw_data': int(m.group(3)) if m.group(3) else 0,
                'zi_data': int(m.group(4)) if m.group(4) else 0,
            }
            return

        # Build time
        m = RE_BUILD_TIME.match(line_s)
        if m:
            self.build_time = m.group(1)
            return

    def parse_file(self, path):
        """从文件解析"""
        try:
            with open(path, 'r', encoding='utf-8', errors='replace') as f:
                for i, line in enumerate(f, 1):
                    self.parse_line(line, i)
        except OSError as e:
            print(f"[!] 无法读取日志文件 {path}: {e}")
            sys.exit(1)
        return self

    def parse_text(self, text):
        """从文本解析"""
        for i, line in enumerate(text.split('\n'), 1):
            self.parse_line(line, i)
        return self

    @property
    def errors(self):
        return [e for e in self.entries if e['severity'] in ('error', 'fatal')]

    @property
    def warnings(self):
        return [e for e in self.entries if e['severity'] == 'warning']

    @property
    def error_count(self):
        # 摘要统计全工程、逐行解析可能只捕获部分，取较大值避免"摘要说 0 却列出错误详情"的自相矛盾
        return max(self.summary.get('errors', 0), len(self.errors))

    @property
    def warning_count(self):
        return max(self.summary.get('warnings', 0), len(self.warnings))

    def by_file(self):
        """按文件分组"""
        groups = defaultdict(list)
        for e in self.errors + self.warnings:
            groups[e['file']].append(e)
        return dict(groups)

    def by_category(self):
        """按错误类别统计"""
        return dict(Counter(e['category'] for e in self.errors))

    def report_text(self):
        """生成文本报告"""
        lines = []
        lines.append("=" * 60)
        lines.append(f"Keil Build Analysis  |  {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        lines.append("=" * 60)
        lines.append("")

        # Summary
        lines.append(f"📊 Summary:  {self.error_count} Error(s), {self.warning_count} Warning(s)")
        if self.build_time:
            lines.append(f"⏱  Build Time: {self.build_time}")
        if self.memory:
            m = self.memory
            flash = m['code'] + m['ro_data']
            ram = m['rw_data'] + m['zi_data']
            lines.append(
                f"💾 Flash: {flash} B  |  RAM: {ram} B  |  Total: {flash + ram} B")
        lines.append("")

        if not self.errors and not self.warnings:
            lines.append("✅ Build successful! No errors, no warnings.")
            return '\n'.join(lines)

        # Errors by category
        if self.errors:
            cat_counts = self.by_category()
            lines.append(f"❌ Errors ({len(self.errors)}) by category:")
            for cat, cnt in sorted(cat_counts.items(), key=lambda x: -x[1]):
                lines.append(f"   {cat}: {cnt}")
            lines.append("")

        # Error details
        if self.errors:
            lines.append("─" * 60)
            lines.append("Error Details:")
            lines.append("─" * 60)
            for e in self.errors[:30]:  # cap at 30
                loc = f"{e['file']}:{e['line']}" if e['line'] else e['file']
                code = f" [{e['code']}]" if e['code'] else ""
                lines.append(f"  ❌ {loc}{code}")
                lines.append(f"     {e['message'][:120]}")
            if len(self.errors) > 30:
                lines.append(f"  ... and {len(self.errors) - 30} more errors")
            lines.append("")

        # Warning details
        if self.warnings:
            lines.append("─" * 60)
            lines.append(f"Warning Details (showing first 20):")
            lines.append("─" * 60)
            for e in self.warnings[:20]:
                loc = f"{e['file']}:{e['line']}" if e['line'] else e['file']
                lines.append(f"  ⚠ {loc}: {e['message'][:100]}")
            if len(self.warnings) > 20:
                lines.append(f"  ... and {len(self.warnings) - 20} more warnings")
            lines.append("")

        # Most common errors
        if self.errors:
            common = Counter(e['message'] for e in self.errors).most_common(5)
            lines.append("📌 Most Common Errors:")
            for msg, cnt in common:
                lines.append(f"   [{cnt}x] {msg[:80]}")
            lines.append("")

        lines.append("=" * 60)
        return '\n'.join(lines)

    def report_json(self):
        """生成 JSON 报告"""
        return json.dumps({
            'summary': {
                'errors': self.error_count,
                'warnings': self.warning_count,
                'build_time': self.build_time,
                'memory': self.memory,
            },
            'errors': [{
                'file': e['file'],
                'line': e['line'],
                'severity': e['severity'],
                'code': e['code'],
                'message': e['message'],
                'category': e['category'],
            } for e in self.errors],
            'warnings': [{
                'file': e['file'],
                'line': e['line'],
                'message': e['message'],
            } for e in self.warnings],
            'by_file': {k: len(v) for k, v in self.by_file().items()},
            'by_category': self.by_category(),
        }, ensure_ascii=False, indent=2)


# ═════════════════════════════════════════════════════
# 4. 差异比较
# ═════════════════════════════════════════════════════

def diff_logs(old_path, new_path):
    """比较两次编译的差异"""
    old = BuildLog().parse_file(old_path)
    new = BuildLog().parse_file(new_path)

    old_errors = {(e['file'], e['line'], e['message']) for e in old.errors}
    new_errors = {(e['file'], e['line'], e['message']) for e in new.errors}

    fixed = old_errors - new_errors
    added = new_errors - old_errors

    lines = []
    lines.append("=" * 60)
    lines.append("Build Diff Report")
    lines.append(
        f"  Old: {old.error_count}E/{old.warning_count}W -> "
        f"New: {new.error_count}E/{new.warning_count}W")
    lines.append("=" * 60)

    if fixed:
        lines.append(f"\n✅ Fixed ({len(fixed)}):")
        for f in sorted(fixed)[:15]:
            lines.append(f"  ✗ {f[0]}:{f[1]}  {f[2][:80]}")

    if added:
        lines.append(f"\n❌ New ({len(added)}):")
        for a in sorted(added)[:15]:
            lines.append(f"  + {a[0]}:{a[1]}  {a[2][:80]}")

    if not fixed and not added:
        lines.append("\n  No change in error set.")

    return '\n'.join(lines)


# ═════════════════════════════════════════════════════
# 5. 持续监控 (tail 模式)
# ═════════════════════════════════════════════════════

def watch_log(path):
    """实时监控编译日志文件变化"""
    # 父目录不存在时文件永远不会出现，原实现会静默死循环（看起来像卡死）
    parent = os.path.dirname(os.path.abspath(path))
    if not os.path.isdir(parent):
        print(f"[!] 父目录不存在: {parent}\n    请检查路径，或先创建目录后重试")
        sys.exit(1)

    # watch 是长期运行模式，必须 flush，否则管道/重定向下看不到任何实时输出
    print(f"[*] Watching: {path}", flush=True)
    if not os.path.exists(path):
        print("[*] 文件尚不存在，等待创建...", flush=True)
    print("[*] Press Ctrl+C to stop", flush=True)
    log = BuildLog()
    last_size = 0
    try:
        while True:
            try:
                with open(path, 'r', encoding='utf-8', errors='replace') as f:
                    # 重新编译会 truncate 日志；文件变小说明是新一轮，需从头读
                    if os.fstat(f.fileno()).st_size < last_size:
                        print("[*] 检测到日志被重写，从头开始读取", flush=True)
                        last_size, log = 0, BuildLog()
                    f.seek(last_size)
                    new_lines = f.readlines()
                    last_size = f.tell()

                for line in new_lines:
                    log.parse_line(line)
                    # Print real-time errors
                    if 'error:' in line.lower():
                        print(f"  [{datetime.now():%H:%M:%S}] {line.rstrip()}", flush=True)

                time.sleep(0.5)
            except FileNotFoundError:
                time.sleep(1)
            except OSError as e:
                # 目录路径或无读权限等错误不能静默重试，直接给出明确提示
                print(f"[!] 无法读取日志 {path}: {e}", flush=True)
                sys.exit(1)
    except KeyboardInterrupt:
        print("\n\nFinal Report:")
        print(log.report_text())
        sys.exit(0)


# ═════════════════════════════════════════════════════
# 6. 主入口
# ═════════════════════════════════════════════════════

def main():
    if "--help" in sys.argv or "-h" in sys.argv:
        print(__doc__)
        return

    if "--watch" in sys.argv:
        idx = sys.argv.index("--watch") + 1
        # 后面跟的若是另一个 flag（如 --watch --json），原实现会把它当路径而静默死循环
        if idx < len(sys.argv) and not sys.argv[idx].startswith("--"):
            watch_log(sys.argv[idx])
        else:
            print("[!] --watch 需要一个日志文件路径")
            print("    用法: python keil-log-analyzer.py --watch build.log")
        return

    # 取日志源 (文件 或 stdin)
    log_sources = [a for a in sys.argv[1:] if not a.startswith('--')]

    # 差异比较：需要两个日志文件
    if "--diff" in sys.argv:
        idx = sys.argv.index("--diff") + 1
        # log_sources 会把 --diff 后面的文件名也算进来，故这里排除该值再判断是否只有一个源
        diff_target = sys.argv[idx] if idx < len(sys.argv) else None
        others = [s for s in log_sources if s != diff_target]
        # 只给了一个文件时会把该文件与自身对比并输出"无变化"，具有误导性；
        # diff_target 若以 -- 开头说明是 flag 被误当成路径（如 --diff --json）
        if not diff_target or diff_target.startswith("--") or len(others) != 1:
            print("[!] --diff 需要两个日志文件")
            print("    用法: python keil-log-analyzer.py build.log --diff previous.log")
            return
        print(diff_logs(diff_target, others[0]))
        return

    if not log_sources:
        # Read from stdin
        text = sys.stdin.read()
        log = BuildLog().parse_text(text)
    else:
        log = BuildLog().parse_file(log_sources[0])

    # 输出
    if "--json" in sys.argv:
        print(log.report_json())
    elif "--summary" in sys.argv:
        print(f"Errors: {log.error_count}  Warnings: {log.warning_count}")
        if log.build_time:
            print(f"Time: {log.build_time}")
        if log.memory:
            m = log.memory
            print(f"Code: {m['code']}B  RO: {m['ro_data']}B  "
                  f"RW: {m['rw_data']}B  ZI: {m['zi_data']}B")
    else:
        print(log.report_text())

    # 退出码
    if log.error_count > 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
