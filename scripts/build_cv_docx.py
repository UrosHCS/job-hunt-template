"""Build the .docx CV that gets sent, from an ad folder's cv/.

Usage (from the repo root):
  python3 scripts/build_cv_docx.py workspace/pipeline/ads/<status dir>/<slug>/cv [--skip-fact-check] [--out FILE.docx] [--root DIR]

The folder holds cv.md and a README.md with the line "Ad title: <exact job title from the ad>".
The build refuses when
  - scripts/check_cv_facts.py finds an unsupported claim (unless --skip-fact-check), or
  - the headline, the first line under the "# Name" heading, differs from the ad title by one character.
Experience titles may differ from the ad title; the fact check covers them.
Writes "<folder>/<Name> CV.docx", the name from the cv.md "# Name" heading: Arial, no images, tables or colours, the sections Summary,
Experience, Skills and Education, and every date as "Mar 2024 – Present" or "2014 – 2017".
"""
import argparse
import os
import re
import sys
import zipfile
from xml.sax.saxutils import escape

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import check_cv_facts  # noqa: E402

REQUIRED_SECTIONS = ('Summary', 'Experience', 'Skills', 'Education')
SECTION_LABELS = {
    'summary': 'Summary', 'profile': 'Summary', 'about': 'Summary',
    'experience': 'Experience', 'work experience': 'Experience',
    'professional experience': 'Experience',
    'skills': 'Skills', 'technical skills': 'Skills',
    'education': 'Education',
    'side projects': 'Projects', 'projects': 'Projects',
    'publications': 'Publications', 'languages': 'Languages',
}
MONTHS = ('January February March April May June July August September October November '
          'December').split()
MONTH_RE = r'(?:%s)[a-z]*\.?' % '|'.join(m[:3] for m in MONTHS)
DATE_RE = r'(?:%s\s+)?(?:19|20)\d\d' % MONTH_RE
RANGE_RE = re.compile(r'(%s)\s*(?:[–—-]|\bto\b)\s*(%s|Present|Now|Current)' % (DATE_RE, DATE_RE),
                      re.I)
DURATION_RE = re.compile(r'\s*\((?:\d+\s*y)?\s*(?:\d+\s*m)?\)')


# ---- markdown -> blocks -------------------------------------------------------------------

def plain(text):
    """Inline markdown to text: links keep their label, emphasis markers and comments go."""
    text = re.sub(r'<!--.*?-->', '', text)
    text = re.sub(r'\[([^\]]+)\]\([^)]*\)', r'\1', text)
    text = text.replace('`', '')
    text = re.sub(r'(?<![\w*])_(.+?)_(?![\w*])', r'\1', text)
    return text.strip()


def norm_dates(text):
    """One date format: "Mar 2024 – Present", "2014 – 2017", "Dec 2022". Durations go."""
    def month(m):
        word = m.group(0).rstrip('.')
        return word[:3].title()
    text = DURATION_RE.sub('', text) if RANGE_RE.search(text) else text
    text = re.sub(r'\b%s(?=\s+(?:19|20)\d\d)' % MONTH_RE, month, text, flags=re.I)
    text = RANGE_RE.sub(lambda m: '%s – %s' % (m[1], m[2].title()), text)
    return text


def runs(text):
    """Text with **bold** spans -> [(text, bold)]."""
    out = []
    for i, part in enumerate(re.split(r'\*\*(.+?)\*\*', norm_dates(plain(text)))):
        if part:
            out.append((part, i % 2 == 1))
    return out


def parse(md):
    """cv.md -> (name, [blocks]). A block is (kind, payload); kinds: headline, contact, section,
    job, para, bullet."""
    lines = md.split('\n')
    name, blocks, para = None, [], []

    def flush():
        if para:
            blocks.append(('para', ' '.join(para)))
            para.clear()

    i = 0
    while i < len(lines):
        raw = lines[i]
        line = raw.strip()
        i += 1
        if not line or line == '---' or re.fullmatch(r'<!--.*-->', line):
            flush()
            continue
        if line.startswith('# '):
            name = plain(line[2:])
            continue
        if line.startswith('## '):
            flush()
            label = plain(line[3:])
            blocks.append(('section', SECTION_LABELS.get(label.lower(), label)))
            continue
        if line.startswith('### '):
            flush()
            head = plain(line[4:])
            employer, _, title = head.partition(' - ')
            meta = None
            j = i
            while j < len(lines) and not lines[j].strip():
                j += 1
            nxt = lines[j].strip() if j < len(lines) else ''
            if re.fullmatch(r'_[^_].*_', nxt):
                meta, i = nxt, j + 1
            blocks.append(('job', job_entry(employer.strip(), title.strip(), meta)))
            continue
        if re.match(r'[-*] ', line):
            flush()
            blocks.append(('bullet', line[2:]))
            continue
        if not any(k == 'section' for k, _ in blocks):
            kind = 'headline' if not any(k == 'headline' for k, _ in blocks) else 'contact'
            blocks.append((kind, line))
            continue
        para.append(line)
        if raw.endswith('  '):
            flush()
    flush()
    return name, blocks


def job_entry(employer, title, meta):
    """Split an entry's italic line ("Title · Mar 2024 – Present · [site](url)") into parts."""
    dates, extra = '', []
    for piece in (meta.strip('_').split(' · ') if meta else []):
        text = plain(piece)
        if re.search(r'(?:19|20)\d\d', text) and not dates:
            dates = norm_dates(text)
        elif re.fullmatch(r'\S+\.\w{2,}(/\S*)?', text) or re.match(r'\[.*\]\(', piece.strip()):
            continue  # company website
        elif not title:
            title = text
        else:
            extra.append(text)
    return {'employer': employer, 'title': title, 'dates': dates, 'extra': extra}


def headline(blocks):
    """The headline as the .docx prints it, or None."""
    return next((''.join(t for t, _ in runs(b)) for k, b in blocks if k == 'headline'), None)


# ---- blocks -> docx -----------------------------------------------------------------------

def run_xml(text, bold=False, size=21):
    """One run. Font, size and weight sit on the run itself, because some readers (macOS
    textutil, several ATS parsers) ignore styles.xml. size is in half-points."""
    props = ARIAL + ('<w:b/><w:bCs/>' if bold else '') + '<w:sz w:val="%d"/><w:szCs w:val="%d"/>' % (
        size, size)
    return '<w:r><w:rPr>%s</w:rPr><w:t xml:space="preserve">%s</w:t></w:r>' % (props, escape(text))


def para_xml(content, style=None, bullet=False, space_after=None, keep_next=False):
    props = ''
    if style:
        props += '<w:pStyle w:val="%s"/>' % style
    if keep_next:
        props += '<w:keepNext/>'
    if bullet:
        props += '<w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr>'
    if space_after is not None:
        props += '<w:spacing w:after="%d"/>' % space_after
    return '<w:p>%s%s</w:p>' % ('<w:pPr>%s</w:pPr>' % props if props else '', content)


def body_xml(name, blocks):
    out = [para_xml(run_xml(name or '', bold=True, size=32), space_after=60)]
    for kind, b in blocks:
        if kind == 'headline':
            out.append(para_xml(''.join(run_xml(t, bold) for t, bold in runs(b)), space_after=60))
        elif kind == 'contact':
            out.append(para_xml(''.join(run_xml(t, bold) for t, bold in runs(b)), space_after=0))
        elif kind == 'section':
            out.append(para_xml(run_xml(b, bold=True, size=26), style='Heading1'))
        elif kind == 'job':
            heading = b['title'] or b['employer']
            out.append(para_xml(run_xml(heading, bold=True, size=22), style='Heading2'))
            line = [b['employer']] if b['title'] else []
            line += [b['dates']] if b['dates'] else []
            line += b['extra']
            if line:
                out.append(para_xml(run_xml(' | '.join(x for x in line if x)), keep_next=True))
        elif kind == 'bullet':
            out.append(para_xml(''.join(run_xml(t, bold) for t, bold in runs(b)), bullet=True,
                                space_after=40))
        else:
            out.append(para_xml(''.join(run_xml(t, bold) for t, bold in runs(b))))
    return ''.join(out)


W_NS = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
ARIAL = '<w:rFonts w:ascii="Arial" w:hAnsi="Arial" w:cs="Arial" w:eastAsia="Arial"/>'

PARTS = {
    '[Content_Types].xml': (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
        '<Override PartName="/word/numbering.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.numbering+xml"/>'
        '</Types>'),
    '_rels/.rels': (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        '</Relationships>'),
    'word/_rels/document.xml.rels': (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/numbering" Target="numbering.xml"/>'
        '</Relationships>'),
    'word/styles.xml': (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:styles %s>'
        '<w:docDefaults><w:rPrDefault><w:rPr>%s<w:sz w:val="21"/><w:szCs w:val="21"/>'
        '<w:lang w:val="en-US"/></w:rPr></w:rPrDefault>'
        '<w:pPrDefault><w:pPr><w:spacing w:after="100" w:line="264" w:lineRule="auto"/></w:pPr>'
        '</w:pPrDefault></w:docDefaults>'
        '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/>'
        '<w:qFormat/></w:style>'
        '<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/>'
        '<w:basedOn w:val="Normal"/><w:next w:val="Normal"/><w:qFormat/>'
        '<w:pPr><w:keepNext/><w:spacing w:before="280" w:after="100"/><w:outlineLvl w:val="0"/></w:pPr>'
        '<w:rPr>%s<w:b/><w:bCs/><w:sz w:val="26"/><w:szCs w:val="26"/></w:rPr></w:style>'
        '<w:style w:type="paragraph" w:styleId="Heading2"><w:name w:val="heading 2"/>'
        '<w:basedOn w:val="Normal"/><w:next w:val="Normal"/><w:qFormat/>'
        '<w:pPr><w:keepNext/><w:spacing w:before="180" w:after="20"/><w:outlineLvl w:val="1"/></w:pPr>'
        '<w:rPr>%s<w:b/><w:bCs/><w:sz w:val="22"/><w:szCs w:val="22"/></w:rPr></w:style>'
        '</w:styles>') % (W_NS, ARIAL, ARIAL, ARIAL),
    'word/numbering.xml': (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:numbering %s>'
        '<w:abstractNum w:abstractNumId="0"><w:multiLevelType w:val="singleLevel"/>'
        '<w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="bullet"/><w:lvlText w:val="•"/>'
        '<w:lvlJc w:val="left"/><w:pPr><w:ind w:left="360" w:hanging="360"/></w:pPr>'
        '<w:rPr>%s</w:rPr></w:lvl></w:abstractNum>'
        '<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>'
        '</w:numbering>') % (W_NS, ARIAL),
}

DOCUMENT = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<w:document %s><w:body>%s'
    '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/>'
    '<w:pgMar w:top="1021" w:right="1021" w:bottom="1021" w:left="1021" w:header="567" '
    'w:footer="567" w:gutter="0"/></w:sectPr>'
    '</w:body></w:document>')


def write_docx(path, name, blocks):
    stamp = (2026, 1, 1, 0, 0, 0)  # fixed, so the same cv.md gives the same bytes
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as z:
        parts = dict(PARTS, **{'word/document.xml': DOCUMENT % (W_NS, body_xml(name, blocks))})
        for part, xml in parts.items():
            z.writestr(zipfile.ZipInfo(part, stamp), xml)


# ---- command ------------------------------------------------------------------------------

def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    p.add_argument('dir', help="an ad folder's cv/, with cv.md and README.md")
    p.add_argument('--skip-fact-check', action='store_true')
    p.add_argument('--out', help='output .docx (default: <dir>/<Name> CV.docx)')
    p.add_argument('--root', default=check_cv_facts.ROOT,
                   help='workspace root holding the fact sources (default: workspace/ in this repo)')
    args = p.parse_args(argv)

    cv_dir = os.path.abspath(args.dir)
    md_path = os.path.join(cv_dir, 'cv.md')
    if not os.path.exists(md_path):
        print('No cv.md in %s' % cv_dir, file=sys.stderr)
        return 2
    ad_title = check_cv_facts.ad_title_of(cv_dir)
    if not ad_title:
        print('%s has no "Ad title: <exact title>" line. Every sent CV is adapted to one ad.'
              % os.path.join(args.dir, 'README.md'), file=sys.stderr)
        return 1

    if args.skip_fact_check:
        print('Skipping the fact check (--skip-fact-check).', file=sys.stderr)
    elif check_cv_facts.main([md_path, '--root', args.root]) != 0:
        print('Refusing to build: fix the claims above per AGENTS.md.', file=sys.stderr)
        return 1

    with open(md_path, encoding='utf-8') as f:
        name, blocks = parse(f.read())
    if not name:
        print('Refusing to build: cv.md has no "# Name" heading.', file=sys.stderr)
        return 1
    head = headline(blocks)
    if head != ad_title:
        print('Refusing to build: the headline under "# %s" must equal the ad title exactly.\n'
              '  ad title: %s\n  headline: %s' % (name, ad_title, head), file=sys.stderr)
        return 1
    sections = [b for k, b in blocks if k == 'section']
    missing = [s for s in REQUIRED_SECTIONS if s not in sections]
    if missing:
        print('Refusing to build: cv.md lacks the section(s) %s.' % ', '.join(missing),
              file=sys.stderr)
        return 1

    out = os.path.abspath(args.out) if args.out else os.path.join(cv_dir, '%s CV.docx' % name)
    write_docx(out, name, blocks)
    print('Headline "%s" matches the ad title.' % ad_title)
    print('Wrote %s (%d bytes)' % (check_cv_facts.shown(out), os.path.getsize(out)))
    return 0


if __name__ == '__main__':
    sys.exit(main())
