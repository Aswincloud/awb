"""tests/fixtures/build_real_layout.py fails closed: only known headings survive."""
import subprocess
import sys
from pathlib import Path

import fitz

import synth

sys.path.insert(0, str(Path(__file__).parent / 'fixtures'))
import build_real_layout as B  # noqa: E402

BUILDER = Path(__file__).parent / 'fixtures' / 'build_real_layout.py'


def test_heading_only_at_span_start():
    assert B.split_heading('Order Number: 123-1234567-1234567') == ('', 'Order Number:', ' 123-1234567-1234567')
    assert B.split_heading('  Qty') == ('  ', 'Qty', '')
    assert B.split_heading('Bill Price') == ('', '', 'Bill Price')  # a name made of invoice words
    assert B.split_heading('Taxable Value')[1] == 'Taxable'  # not "Tax" + "able"


def test_faker_scrambles_names_non_latin_and_dates():
    fk = B.Faker(1, avoid=set())
    out = fk.text('Bill Price, राम कुमार, 王小明, 12/05/2026, 98765 43210, PS5-HEX-BLACK qty 2')
    assert 'Bill' not in out and 'Price' not in out
    assert out.isascii()
    assert '12/05/2026' not in out and '98765' not in out and '43210' not in out
    assert 'PS5-HEX-BLACK' in out  # variant keywords survive
    assert out.endswith(' 2')  # short numbers (qty) kept
    assert fk.text('Bill Price') == fk.text('Bill Price')  # stable mapping


def build(tmp_path, pdf):
    src, out = tmp_path / 'src.pdf', tmp_path / 'out.pdf'
    src.write_bytes(pdf)
    r = subprocess.run([sys.executable, '-I', str(BUILDER), str(src), str(out)], capture_output=True, text=True)
    return r, out


def test_builds_and_verifies_a_synthetic_source(tmp_path):
    doc = fitz.open(stream=synth.mixed_pdf(), filetype='pdf')
    synth.put(doc[2], 40, 122, 'Bill Price')  # customer whose name is invoice vocabulary
    r, out = build(tmp_path, doc.tobytes())
    assert r.returncode == 0, r.stdout + r.stderr
    text = ''.join(p.get_text() for p in fitz.open(out))
    assert 'Bill Price' not in text and synth.FK_AWB not in text and synth.AMZ_ORDER not in text
    assert 'Order Number:' in text and 'AWB No.' in text and 'Tax Invoice' in text


def test_refuses_curved_vector_paths(tmp_path):
    doc = fitz.open(stream=synth.unknown_pdf(), filetype='pdf')
    doc[0].draw_circle((100, 300), 20)  # e.g. an outlined signature
    r, out = build(tmp_path, doc.tobytes())
    assert r.returncode != 0 and 'refusing' in r.stderr and not out.exists()


def test_faker_gives_up_instead_of_looping():
    fk = B.Faker(1, avoid=set('abcdefghijklmnopqrstuvwxyz'))
    try:
        fk.text('a')
    except SystemExit as e:
        assert 'refusing' in str(e)
    else:
        raise AssertionError('expected SystemExit')
