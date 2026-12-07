import io
import subprocess
import sys
import zipfile

import pytest

from docx import Document
from docx.enum.section import WD_SECTION_START
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches
from lxml import etree
from PIL import Image, ImageDraw

import report_routes
from app import app, db, package
from reporting import TOKENS, fill_template
from test_indicators import setup


def representative_template(path, label='MARE DESIGN', *, authored_tlp=False):
    doc = Document()
    doc.settings.odd_and_even_pages_header_footer = True
    background = OxmlElement('w:background')
    background.set(qn('w:color'), 'F5F8FC')
    doc._element.insert(0, background)
    doc.settings.element.append(OxmlElement('w:displayBackgroundShape'))

    def artwork(paragraph, color, text, *, anchored=False):
        image = Image.new('RGB', (400, 44), color)
        ImageDraw.Draw(image).text((12, 12), text, fill='white')
        stream = io.BytesIO()
        image.save(stream, format='PNG')
        stream.seek(0)
        inline = paragraph.add_run().add_picture(stream, width=Inches(3))._inline
        if anchored:
            anchor = OxmlElement('wp:anchor')
            for key, value in {
                'distT': '0', 'distB': '0', 'distL': '0', 'distR': '0', 'simplePos': '0',
                'relativeHeight': '0', 'behindDoc': '1', 'locked': '0', 'layoutInCell': '1',
                'allowOverlap': '1',
            }.items():
                anchor.set(key, value)
            simple = OxmlElement('wp:simplePos')
            simple.set('x', '0')
            simple.set('y', '0')
            anchor.append(simple)
            for axis, offset in (('H', '1800000'), ('V', '5000000')):
                position = OxmlElement(f'wp:position{axis}')
                position.set('relativeFrom', 'page')
                displacement = OxmlElement('wp:posOffset')
                displacement.text = offset
                position.append(displacement)
                anchor.append(position)
            for tag in ('wp:extent', 'wp:effectExtent'):
                child = inline.find(qn(tag))
                if child is not None:
                    anchor.append(child)
            anchor.append(OxmlElement('wp:wrapNone'))
            for child in list(inline):
                anchor.append(child)
            inline.getparent().replace(inline, anchor)

    def style_section(section, number):
        section.different_first_page_header_footer = True
        section.left_margin = Inches(.85 if number == 1 else 1)
        section.top_margin = Inches(1.15)
        section.bottom_margin = Inches(1.15)
        section.page_width = Inches(8.5 if number == 1 else 8)
        borders = OxmlElement('w:pgBorders')
        borders.set(qn('w:offsetFrom'), 'page')
        for side in ('top', 'left', 'bottom', 'right'):
            border = OxmlElement(f'w:{side}')
            for key, value in {'val': 'single', 'sz': '12', 'space': '18', 'color': '275D88'}.items():
                border.set(qn(f'w:{key}'), value)
            borders.append(border)
        section._sectPr.insert_element_before(borders, 'w:cols', 'w:docGrid', 'w:titlePg')
        stories = (section.header, section.footer, section.first_page_header, section.first_page_footer,
                   section.even_page_header, section.even_page_footer)
        for index, story in enumerate(stories):
            story.is_linked_to_previous = False
            paragraph = story.paragraphs[0]
            artwork(paragraph, '#275D88' if index % 2 == 0 else '#25836A',
                    f'{label} - section {number} - {index + 1}')
            if index % 2 == 0:
                artwork(paragraph, '#8496A8', f'{label} WATERMARK', anchored=True)
        if authored_tlp:
            section.first_page_header.paragraphs[0].add_run('TLP:AMBER')
            section.footer.paragraphs[0].add_run('TLP:AMBER')

    style_section(doc.sections[0], 1)
    doc.add_heading('Executive Summary', 1)
    doc.add_paragraph('Replaceable sample prose')
    if authored_tlp:
        doc.add_paragraph('TLP:AMBER')
    artwork(doc.add_paragraph(), '#A24C2B', f'{label} BODY ART')
    second = doc.add_section(WD_SECTION_START.NEW_PAGE)
    # The new section starts with a copy of the previous page border.
    second._sectPr.remove(second._sectPr.find(qn('w:pgBorders')))
    style_section(second, 2)
    doc.add_heading(f'{label} SECOND SECTION', 1)
    for key in TOKENS:
        if key != 'executive_summary':
            doc.add_paragraph('{{ ' + key + ' }}')
    doc.save(path)


def generated_sections():
    return {key: '\n\n'.join(f'Generated {key} paragraph {index}. ' + 'Analysis findings and observations. ' * 10
                              for index in range(12 if key in ('executive_summary', 'key_findings') else 2))
            for key in TOKENS}


def assert_template_package(source, report):
    with zipfile.ZipFile(source) as template, zipfile.ZipFile(report) as generated:
        for part in template.namelist():
            if part.startswith('word/media/') or part.startswith(('word/_rels/header', 'word/_rels/footer')):
                assert generated.read(part) == template.read(part)
            if part.startswith(('word/header', 'word/footer')) and part.endswith('.xml'):
                original = etree.fromstring(template.read(part))
                output = etree.fromstring(generated.read(part))
                for tag in ('w:drawing', 'wp:anchor', 'a:blip'):
                    assert [etree.tostring(node) for node in original.iter(qn(tag))] == [
                        etree.tostring(node) for node in output.iter(qn(tag))
                    ]
        original = etree.fromstring(template.read('word/document.xml'))
        output = etree.fromstring(generated.read('word/document.xml'))
        for tag in ('w:sectPr', 'w:background', 'w:drawing'):
            expected = [etree.tostring(node) for node in original.iter(qn(tag))]
            assert expected and expected == [etree.tostring(node) for node in output.iter(qn(tag))]


@pytest.mark.parametrize('authored_tlp', [False, True])
def test_preserves_drawings_sections_and_relationships(tmp_path, authored_tlp):
    source, report = tmp_path/'source.docx', tmp_path/'report.docx'
    representative_template(source, authored_tlp=authored_tlp)
    original = source.read_bytes()
    fill_template(source, report, generated_sections(), 'MARE-1', 'Fixture')
    assert source.read_bytes() == original
    assert_template_package(source, report)
    document = Document(report)
    assert len(document.sections) == 2
    assert 'Replaceable sample prose' not in [p.text for p in document.paragraphs]
    assert any('Generated executive_summary' in p.text for p in document.paragraphs)
    with zipfile.ZipFile(source) as template, zipfile.ZipFile(report) as generated:
        for name in (name for name in template.namelist() if name.startswith(('word/header', 'word/footer'))):
            assert generated.read(name) == template.read(name)
        assert (b'TLP:AMBER' in generated.read('word/document.xml')) is authored_tlp
        assert b'TLP:RED' not in generated.read('word/document.xml')


def test_upload_replacement_generation_and_missing_template_errors(tmp_path, monkeypatch):
    class InlineWorker:
        def __init__(self, target, args, daemon):
            self.target, self.args = target, args

        def start(self):
            self.target(*self.args)

    monkeypatch.setattr(report_routes.threading, 'Thread', InlineWorker)
    client, cid, post = setup()
    for label in ('FIRST DESIGN', 'REPLACEMENT DESIGN'):
        template = tmp_path / (label + '.docx')
        representative_template(template, label)
        assert post('/account/templates', template=(io.BytesIO(template.read_bytes()), template.name)).status_code == 302
        assert post(f'/cases/{cid}/generate-report', executive_summary='Fixture output',
                    previous='overwrite', generate_pdf='0').status_code == 202
        status = client.get(f'/cases/{cid}/report-job').json
        assert status['job']['status'] == 'completed', status
        report = package(cid) / status['report_path']
        assert_template_package(template, report)
        assert any(label in p.text for p in Document(report).paragraphs)
    with app.app_context():
        row = db().execute('SELECT user_id, template_id FROM report_settings').fetchone()
        stored = package(cid).parents[2] / 'users' / str(row['user_id']) / 'templates' / (row['template_id'] + '.docx')
    original_report = report.read_bytes()
    stored.unlink()
    assert 'file cannot be read' in post(f'/cases/{cid}/generate-report', previous='overwrite').json['error']
    stored.write_bytes(b'not a DOCX')
    assert 'template is invalid' in post(f'/cases/{cid}/generate-report', previous='overwrite').json['error']
    assert report.read_bytes() == original_report


def test_fresh_process_uses_persisted_active_template(tmp_path):
    source = tmp_path/'worker-template.docx'
    representative_template(source, 'CROSS PROCESS DESIGN')
    _, cid, post = setup()
    assert post('/account/templates', template=(io.BytesIO(source.read_bytes()), source.name)).status_code == 302
    script = """
import sys
import time
from app import app, db, package
from docx import Document

cid = int(sys.argv[1])
with app.app_context():
    identity = db().execute('SELECT id, version FROM users').fetchone()
client = app.test_client()
with client.session_transaction() as session:
    session.update(uid=identity['id'], version=identity['version'], csrf='worker-fixture')
response = client.post(f'/cases/{cid}/generate-report',
                       data={'csrf': 'worker-fixture', 'executive_summary': 'Generated in another process',
                             'generate_pdf': '0'})
assert response.status_code == 202, response.get_json()
for _ in range(100):
    status = client.get(f'/cases/{cid}/report-job').json
    if status['job']['status'] in ('completed', 'failed'):
        break
    time.sleep(.05)
assert status['job']['status'] == 'completed', status
report = Document(package(cid) / status['report_path'])
assert len(report.sections) == 2
assert any('CROSS PROCESS DESIGN' in paragraph.text for paragraph in report.paragraphs)
assert any('Generated in another process' in paragraph.text for paragraph in report.paragraphs)
"""
    subprocess.run([sys.executable, '-c', script, str(cid)], check=True, capture_output=True, text=True, timeout=30)


def test_placeholder_keeps_page_break_before_generated_content(tmp_path):
    source, target = tmp_path/'page-break-template.docx', tmp_path/'report.docx'
    template = Document()
    for key in TOKENS:
        paragraph = template.add_paragraph('{{ ' + key + ' }}')
        if key == 'key_findings':
            paragraph.paragraph_format.page_break_before = True
    template.save(source)
    fill_template(source, target, {key: 'content for ' + key for key in TOKENS}, 'MARE-1', 'Fixture')
    paragraphs = Document(target).paragraphs
    boundary = next(index for index, paragraph in enumerate(paragraphs) if paragraph.paragraph_format.page_break_before)
    assert paragraphs[boundary].text == ''
    assert paragraphs[boundary + 1].text == 'content for key_findings'
