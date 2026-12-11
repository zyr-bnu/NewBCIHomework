#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Markdown -> 版式化 HTML（business-report 模板规范）"""
import io, re, sys, os

SRC = sys.argv[1]
OUT = sys.argv[2]

FONT_HEAD = "'黑体', SimHei, sans-serif"
FONT_BODY = "'宋体', SimSun, serif"
FONT_CODE = "Consolas, 'Courier New', monospace"
C_PRIMARY = "#1565C0"
C_HEAD = "#1A237E"
C_TEXT = "#212121"
C_MUTED = "#5A5A5A"
C_LINE = "#C9D3DF"
C_HEADBG = "#E8EEF7"
C_CODEBG = "#F5F7FA"

def esc(t):
    # 文档里有大量数学/代码写法（`a < b`、`P ≥ 0.15`），直接转义成 &lt; 的话
    # Word 里会原样显示 "&lt;"。这里换成全角尖括号，视觉上等价且不会被二次转义。
    t = t.replace("<", "\uff1c").replace(">", "\uff1e")
    return t.replace("&", "&amp;")

def inline(t):
    t = esc(t)
    t = re.sub(r"`([^`]+)`", r'<strong style="font-family:%s;font-weight:700">\1</strong>' % FONT_CODE, t)
    t = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", t)
    t = re.sub(r"(?<![*\w])\*([^*\n]+)\*(?![*\w])", r"<em>\1</em>", t)
    return t

raw = io.open(SRC, encoding="utf-8").read()
lines = raw.split("\n")

# --- 归一化前置/后置章节为 h1 ---
promote = {"## 摘要", "## 阅读指南", "## 结语"}
lines = ["# " + l[3:] if l.strip() in promote else l for l in lines]

blocks = []
i = 0
n = len(lines)
title = None
seen_title = False

while i < n:
    ln = lines[i]
    s = ln.strip()

    if not s:
        i += 1
        continue

    if s == "---":
        i += 1
        continue

    m = re.match(r"^(#{1,4})\s+(.*)$", s)
    if m:
        lvl = len(m.group(1))
        txt = m.group(2).strip()
        if lvl == 1 and not seen_title:
            title = txt
            seen_title = True
        else:
            blocks.append(("h%d" % lvl, txt))
        i += 1
        continue

    if s.startswith("```"):
        i += 1
        code = []
        while i < n and not lines[i].strip().startswith("```"):
            code.append(lines[i])
            i += 1
        i += 1
        blocks.append(("code", code))
        continue

    if s.startswith("|"):
        rows = []
        while i < n and lines[i].strip().startswith("|"):
            rows.append(lines[i].strip())
            i += 1
        blocks.append(("table", rows))
        continue

    if re.match(r"^[-*]\s+", s):
        items = []
        while i < n and re.match(r"^\s*[-*]\s+", lines[i]):
            items.append(re.sub(r"^\s*[-*]\s+", "", lines[i]).rstrip())
            i += 1
        blocks.append(("ul", items))
        continue

    if re.match(r"^\d+\.\s+", s):
        items = []
        while i < n and re.match(r"^\s*\d+\.\s+", lines[i]):
            items.append(re.sub(r"^\s*\d+\.\s+", "", lines[i]).rstrip())
            i += 1
        blocks.append(("ol", items))
        continue

    blocks.append(("p", s))
    i += 1

# ---------- 渲染 ----------
P_STYLE = ('font-family:%s;font-size:12pt;line-height:1.75;color:%s;'
           'text-align:justify;text-indent:2em;margin:0 0 7pt 0;' % (FONT_BODY, C_TEXT))
LI_STYLE = ('font-family:%s;font-size:12pt;line-height:1.7;color:%s;'
            'text-align:justify;text-indent:0;margin:0 0 3pt 0;' % (FONT_BODY, C_TEXT))
TD_STYLE = ('font-family:%s;font-size:10pt;line-height:1.45;color:%s;'
            'text-align:left;text-indent:0;padding:5pt 6pt;border:0.5pt solid %s;'
            'vertical-align:top;' % (FONT_BODY, C_TEXT, C_LINE))
TH_STYLE = ('font-family:%s;font-size:10pt;line-height:1.4;color:%s;'
            'text-align:left;text-indent:0;padding:5pt 6pt;border:0.5pt solid %s;'
            'background:%s;font-weight:700;' % (FONT_HEAD, C_HEAD, C_LINE, C_HEADBG))
CODE_STYLE = ('font-family:%s;font-size:9pt;line-height:1.35;color:%s;'
              'text-align:left;text-indent:0;margin:0;' % (FONT_CODE, C_TEXT))

def h1_html(txt, sid):
    return ('<h1 id="%s" style="font-family:%s;font-size:20pt;font-weight:700;color:%s;'
            'text-align:center;text-indent:0;line-height:1.4;margin:0 0 16pt 0;'
            'padding:0 0 8pt 0;border-bottom:1.5pt solid %s">%s</h1>'
            % (sid, FONT_HEAD, C_HEAD, C_PRIMARY, inline(txt)))

def h2_html(txt, sid):
    return ('<h2 id="%s" style="font-family:%s;font-size:15pt;font-weight:700;color:%s;'
            'text-align:left;text-indent:0;line-height:1.4;margin:16pt 0 8pt 0;'
            'padding:0 0 0 8pt;border-left:4pt solid %s">%s</h2>'
            % (sid, FONT_HEAD, C_HEAD, C_PRIMARY, inline(txt)))

def h3_html(txt):
    return ('<h3 style="font-family:%s;font-size:12.5pt;font-weight:700;color:%s;'
            'text-align:left;text-indent:0;line-height:1.45;margin:12pt 0 6pt 0">%s</h3>'
            % (FONT_HEAD, C_PRIMARY, inline(txt)))

def h4_html(txt):
    return ('<h4 style="font-family:%s;font-size:11.5pt;font-weight:700;color:%s;'
            'text-align:left;text-indent:0;line-height:1.45;margin:9pt 0 5pt 0">%s</h4>'
            % (FONT_HEAD, C_TEXT, inline(txt)))

body_parts = []
toc = []
sec_idx = 0
h1_count = 0
sections = []          # 每个 h1 一个顶层 section
cur = []

def flush_section():
    global cur
    if cur:
        sections.append(cur)
        cur = []

for b in blocks:
    kind, val = b
    if h1_count == 0 and kind != "h1":
        continue          # 跳过封面已承载的标题/副标题/文档信息表
    if kind == "h1":
        flush_section()
        h1_count += 1
        sec_idx = h1_count
        sid = "section-%d" % sec_idx
        cur.append(h1_html(val, sid))
        toc.append((sid, val, []))
    elif kind == "h2":
        if toc:
            sid = "section-%d-%d" % (h1_count, len(toc[-1][2]) + 1)
            cur.append(h2_html(val, sid))
            toc[-1][2].append((sid, val))
        else:
            cur.append(h2_html(val, "section-x"))
    elif kind == "h3":
        cur.append(h3_html(val))
    elif kind == "h4":
        cur.append(h4_html(val))
    elif kind == "p":
        cur.append('<p style="%s">%s</p>' % (P_STYLE, inline(val)))
    elif kind == "ul":
        cur.append('<ul style="margin:0 0 7pt 0;padding-left:22pt">')
        for it in val:
            cur.append('<li style="%s">%s</li>' % (LI_STYLE, inline(it)))
        cur.append("</ul>")
    elif kind == "ol":
        cur.append('<ol style="margin:0 0 7pt 0;padding-left:22pt">')
        for it in val:
            cur.append('<li style="%s">%s</li>' % (LI_STYLE, inline(it)))
        cur.append("</ol>")
    elif kind == "code":
        cell = ('background:' + C_CODEBG + ';border:0.5pt solid ' + C_LINE +
                ';padding:8pt 10pt;text-indent:0')
        cur.append('<table style="width:100%;border-collapse:collapse;margin:0 0 9pt 0">')
        cur.append('<tbody><tr><td style="' + cell + '">')
        for cl in val:
            txt = esc(cl).replace(" ", "&nbsp;")
            if not txt:
                txt = "&nbsp;"
            cur.append('<p style="%s">%s</p>' % (CODE_STYLE, txt))
        cur.append("</td></tr></tbody></table>")
    elif kind == "table":
        rows = val
        hdr = [c.strip() for c in rows[0].strip("|").split("|")]
        body_rows = rows[2:] if len(rows) > 1 and re.match(r"^[\|\s:\-]+$", rows[1]) else rows[1:]
        cur.append('<table style="width:100%;border-collapse:collapse;margin:4pt 0 10pt 0">')
        cur.append("<thead><tr>")
        for c in hdr:
            cur.append('<th style="%s">%s</th>' % (TH_STYLE, inline(c)))
        cur.append("</tr></thead>")
        cur.append("<tbody>")
        for r in body_rows:
            cells = [c.strip() for c in r.strip("|").split("|")]
            cur.append("<tr>")
            for c in cells:
                cur.append('<td style="%s">%s</td>' % (TD_STYLE, inline(c)))
            cur.append("</tr>")
        cur.append("</tbody>")
        cur.append("</table>")
flush_section()

# TOC
toc_html = ['<nav class="doc-toc" aria-label="文档目录">',
            '<p class="toc-title">目　　录</p>',
            '<ol class="toc-list">']
for sid, txt, subs in toc:
    toc_html.append('<li><a href="#%s">%s</a>' % (sid, esc(txt)))
    if subs:
        toc_html.append('<ol class="toc-list">')
        for ssid, stxt in subs:
            toc_html.append('<li><a href="#%s">%s</a></li>' % (ssid, esc(stxt)))
        toc_html.append("</ol>")
    toc_html.append("</li>")
toc_html.append("</ol></nav>")
toc_html = "\n".join(toc_html)

CSS = """
@page { @bottom-center { content: counter(page); } }
@page cover { @bottom-center { content: none; } }
section[role="cover"] { page: cover; }

:root { --page-content-width: 15.6cm; }

* { box-sizing: border-box; margin: 0; padding: 0; }
body {
  font-family: "宋体", SimSun, serif;
  font-size: 12pt;
  line-height: 1.75;
  color: #212121;
  background: #ffffff;
  max-width: var(--page-content-width);
  margin-left: auto;
  margin-right: auto;
}
.cover-page { padding-top: 3.2cm; }
.toc-page { padding-top: 1.2cm; }
.doc-toc { padding: 0; }
.toc-title {
  font-family: "黑体", SimHei, sans-serif;
  font-size: 16pt; font-weight: 700; color: #1A237E;
  text-align: center; text-indent: 0; letter-spacing: 0.3em;
  margin: 0 0 14pt 0;
}
.toc-list, .toc-list ol, .toc-list ul { list-style: none; list-style-type: none; }
.toc-list { padding-left: 4pt; }
.toc-list ol { padding-left: 16pt; }
.toc-list li {
  font-family: "宋体", SimSun, serif;
  font-size: 10.5pt; line-height: 1.9; color: #212121;
  text-indent: 0; margin: 0;
}
.toc-list a { color: #212121; text-decoration: none; }
.cover-category {
  font-family: "黑体", SimHei, sans-serif; font-size: 12pt; font-weight: 700;
  color: #1565C0; letter-spacing: 0.16em; text-align: center; text-indent: 0;
  margin: 0 0 20pt 0;
}
.cover-title {
  font-family: "黑体", SimHei, sans-serif; font-size: 30pt; font-weight: 700;
  color: #1A237E; text-align: center; text-indent: 0; line-height: 1.35;
  margin: 0 0 14pt 0;
}
.cover-subtitle {
  font-family: "宋体", SimSun, serif; font-size: 14pt; color: #5A5A5A;
  text-align: center; text-indent: 0; line-height: 1.7; margin: 0 0 46pt 0;
}
.cover-info { width: 62%; margin: 0 auto; border-collapse: collapse; }
.cover-info td {
  font-family: "宋体", SimSun, serif; font-size: 11pt; color: #212121;
  text-indent: 0; padding: 7pt 6pt; border-bottom: 0.5pt solid #D6DEE8;
  text-align: left;
}
.cover-info td.k {
  font-family: "黑体", SimHei, sans-serif; font-weight: 700; color: #1565C0;
  width: 32%; letter-spacing: 0.06em;
}
.cover-foot {
  font-family: "宋体", SimSun, serif; font-size: 11pt; color: #5A5A5A;
  text-align: center; text-indent: 0; margin: 54pt 0 0 0;
}
"""

cover = """
<section role="cover" class="cover-page">
  <p class="cover-category" style="font-family:%(fh)s;font-size:12pt;font-weight:700;color:%(cp)s;letter-spacing:0.16em;text-align:center;text-indent:0;margin:0 0 20pt 0">脑机接口课程 · 期末设计作业</p>
  <p class="cover-title" style="font-family:%(fh)s;font-size:30pt;font-weight:700;color:%(ch)s;text-align:center;text-indent:0;line-height:1.35;margin:0 0 10pt 0">专注力大富翁</p>
  <p class="cover-subtitle" style="font-family:%(fb)s;font-size:14pt;color:%(cm)s;text-align:center;text-indent:0;line-height:1.7;margin:0 0 2pt 0">脑机接口交互游戏设计说明书</p>
  <p class="cover-subtitle" style="font-family:%(fb)s;font-size:13pt;color:%(cm)s;text-align:center;text-indent:0;line-height:1.7;margin:0 0 44pt 0">—— 设计细化 · 需求文档 · 技术路线 ——</p>
  <table class="cover-info">
    <tbody>
    <tr><td class="k" style="font-family:%(fh)s;font-size:11pt;font-weight:700;color:%(cp)s;text-align:left;text-indent:0;padding:7pt 6pt;border-bottom:0.5pt solid #D6DEE8">作品名称</td><td style="font-family:%(fb)s;font-size:11pt;color:%(ct)s;text-align:left;text-indent:0;padding:7pt 6pt;border-bottom:0.5pt solid #D6DEE8">专注力大富翁（Focus Monopoly）</td></tr>
    <tr><td class="k" style="font-family:%(fh)s;font-size:11pt;font-weight:700;color:%(cp)s;text-align:left;text-indent:0;padding:7pt 6pt;border-bottom:0.5pt solid #D6DEE8">课程</td><td style="font-family:%(fb)s;font-size:11pt;color:%(ct)s;text-align:left;text-indent:0;padding:7pt 6pt;border-bottom:0.5pt solid #D6DEE8">脑机接口（Brain-Computer Interface）</td></tr>
    <tr><td class="k" style="font-family:%(fh)s;font-size:11pt;font-weight:700;color:%(cp)s;text-align:left;text-indent:0;padding:7pt 6pt;border-bottom:0.5pt solid #D6DEE8">文档构成</td><td style="font-family:%(fb)s;font-size:11pt;color:%(ct)s;text-align:left;text-indent:0;padding:7pt 6pt;border-bottom:0.5pt solid #D6DEE8">第一篇 设计细化 · 第二篇 需求文档 · 第三篇 技术路线</td></tr>
    <tr><td class="k" style="font-family:%(fh)s;font-size:11pt;font-weight:700;color:%(cp)s;text-align:left;text-indent:0;padding:7pt 6pt;border-bottom:0.5pt solid #D6DEE8">核心技术</td><td style="font-family:%(fb)s;font-size:11pt;color:%(ct)s;text-align:left;text-indent:0;padding:7pt 6pt;border-bottom:0.5pt solid #D6DEE8">注意力脑电采集 · 双阈值迟滞状态机 · 多维专注力计分模型</td></tr>
    <tr><td class="k" style="font-family:%(fh)s;font-size:11pt;font-weight:700;color:%(cp)s;text-align:left;text-indent:0;padding:7pt 6pt;border-bottom:0.5pt solid #D6DEE8">文档版本</td><td style="font-family:%(fb)s;font-size:11pt;color:%(ct)s;text-align:left;text-indent:0;padding:7pt 6pt;border-bottom:0.5pt solid #D6DEE8">v1.5（事件节奏修订）</td></tr>
    <tr><td class="k" style="font-family:%(fh)s;font-size:11pt;font-weight:700;color:%(cp)s;text-align:left;text-indent:0;padding:7pt 6pt;border-bottom:0.5pt solid #D6DEE8">日期</td><td style="font-family:%(fb)s;font-size:11pt;color:%(ct)s;text-align:left;text-indent:0;padding:7pt 6pt;border-bottom:0.5pt solid #D6DEE8">2026 年 11 月</td></tr>
  </tbody></table>
  <p class="cover-foot" style="font-family:%(fb)s;font-size:10.5pt;color:%(cm)s;text-align:center;text-indent:0;margin:52pt 0 0 0">本系统为课程教学演示作品，不构成任何医疗或健康评估结论</p>
</section>
""" % dict(fh=FONT_HEAD, fb=FONT_BODY, cp=C_PRIMARY, ch=C_HEAD, ct=C_TEXT, cm=C_MUTED)

out = []
out.append('<!DOCTYPE html>')
out.append('<html lang="zh-CN">')
out.append('<head>')
out.append('<meta charset="UTF-8">')
out.append('<meta name="docx-page-size" content="A4">')
out.append('<title>%s</title>' % esc(title or "设计说明书"))
out.append('<style>%s</style>' % CSS)
out.append('</head>')
out.append('<body>')
out.append(cover)
out.append('<section role="cover" class="toc-page">')
out.append(toc_html)
out.append('</section>')

for idx, sec in enumerate(sections):
    attr = ' data-page-restart="1"' if idx == 0 else ''
    out.append('<section role="body"%s>' % attr)
    out.extend(sec)
    out.append('</section>')

out.append('</body>')
out.append('</html>')

io.open(OUT, "w", encoding="utf-8", newline="\n").write("\n".join(out))
print("written:", OUT, "sections:", len(sections), "h1:", h1_count, "toc:", len(toc))
