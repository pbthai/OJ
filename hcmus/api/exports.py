"""CSV UTF-8 BOM và XLSX tối thiểu, chỉ dùng thư viện chuẩn."""
import csv
import io
import re
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile

from django.http import HttpResponse

XML_NS = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'


def safe_text(value):
    # CSV is opened by Excel: student names must not become spreadsheet formulas.
    text = str(value)
    if text.lstrip().startswith(('=', '+', '-', '@')) or text.startswith(('\t', '\r', '\n')):
        return "'" + text
    return text


def csv_bytes(rows):
    stream = io.StringIO(newline='')
    writer = csv.writer(stream)
    for row in rows:
        writer.writerow([safe_text(value) if isinstance(value, str) else value for value in row])
    return stream.getvalue().encode('utf-8-sig')


def column_name(number):
    name = ''
    while number:
        number, remainder = divmod(number - 1, 26)
        name = chr(65 + remainder) + name
    return name


def xlsx_bytes(rows):
    sheet = [f'<worksheet xmlns="{XML_NS}"><sheetData>']
    for index, row in enumerate(rows, 1):
        sheet.append(f'<row r="{index}">')
        for col, value in enumerate(row, 1):
            address = f'{column_name(col)}{index}'
            if value is None:
                continue
            if isinstance(value, (int, float)):
                sheet.append(f'<c r="{address}"><v>{value}</v></c>')
            else:
                value = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', '', str(value))
                sheet.append(f'<c r="{address}" t="inlineStr"><is><t xml:space="preserve">'
                             f'{escape(value)}</t></is></c>')
        sheet.append('</row>')
    sheet.append('</sheetData></worksheet>')
    output = io.BytesIO()
    with ZipFile(output, 'w', ZIP_DEFLATED) as archive:
        archive.writestr('[Content_Types].xml', """<Types
xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/xl/workbook.xml"
ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
<Override PartName="/xl/worksheets/sheet1.xml"
ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
</Types>""")
        archive.writestr('_rels/.rels', """<Relationships
xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"
Target="xl/workbook.xml"/>
</Relationships>""")
        archive.writestr('xl/workbook.xml', f"""<workbook xmlns="{XML_NS}"
xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
<sheets><sheet name="Kết quả" sheetId="1" r:id="rId1"/></sheets></workbook>""")
        archive.writestr('xl/_rels/workbook.xml.rels', """<Relationships
xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet"
Target="worksheets/sheet1.xml"/>
</Relationships>""")
        archive.writestr('xl/worksheets/sheet1.xml', ''.join(sheet))
    return output.getvalue()


def table_response(format_, name, header, rows, second_header=None):
    table = [header]
    if format_ == 'xlsx' and second_header:
        table.append(second_header)
    table.extend(rows)
    if format_ == 'csv':
        response = HttpResponse(csv_bytes(table), content_type='text/csv; charset=utf-8')
    else:
        response = HttpResponse(xlsx_bytes(table),
                                content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = f'attachment; filename="{name}.{format_}"'
    return response
