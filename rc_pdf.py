"""Tiny dependency-free PDF writer for License Manager invoices (A4, built-in Helvetica fonts).

Only what an invoice needs: text, lines and filled boxes. No external packages, so nothing new has
to be installed on the live server.
"""

PAGE_W, PAGE_H = 595, 842          # A4 in points
LEFT, RIGHT = 50, 545


def _txt(value):
    """PDF string literal content in WinAnsi; characters outside Latin-1 become '?'."""
    s = str(value if value is not None else "")
    s = s.encode("latin-1", "replace").decode("latin-1")
    return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)").replace("\r", " ").replace("\n", " ")


class _Canvas:
    def __init__(self):
        self.ops = []

    def text(self, x, y, value, size=10, bold=False, color=(0.12, 0.13, 0.2)):
        self.ops.append("BT %.3f %.3f %.3f rg /%s %d Tf %.1f %.1f Td (%s) Tj ET"
                        % (color + ("F2" if bold else "F1", size, x, y, _txt(value))))

    def right(self, x, y, value, size=10, bold=False, color=(0.12, 0.13, 0.2)):
        # Helvetica average width is ~0.5em for digits / text; good enough to right-align short amounts.
        width = len(str(value)) * size * (0.56 if bold else 0.52)
        self.text(x - width, y, value, size, bold, color)

    def line(self, x1, y1, x2, y2, gray=0.82, width=0.8):
        self.ops.append("%.2f G %.2f w %.1f %.1f m %.1f %.1f l S" % (gray, width, x1, y1, x2, y2))

    def box(self, x, y, w, h, color):
        self.ops.append("%.3f %.3f %.3f rg %.1f %.1f %.1f %.1f re f" % (color + (x, y, w, h)))

    def image(self, index, x, y, w, h):
        self.ops.append("q %.2f 0 0 %.2f %.1f %.1f cm /Im%d Do Q" % (w, h, x, y, index))


def jpeg_size(data):
    """(width, height) from a baseline/progressive JPEG header, or None."""
    if data[0:2] != b"\xff\xd8":
        return None
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            return None
        marker, seg = data[i + 1], int.from_bytes(data[i + 2:i + 4], "big")
        if marker in (0xC0, 0xC1, 0xC2):
            return int.from_bytes(data[i + 7:i + 9], "big"), int.from_bytes(data[i + 5:i + 7], "big")
        i += 2 + seg
    return None


def _document(stream, images=()):
    data = stream.encode("latin-1")
    first_img = 7
    xobjects = " ".join("/Im%d %d 0 R" % (n, first_img + n) for n in range(len(images)))
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        ("<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %d %d] /Resources << /Font << /F1 4 0 R /F2 5 0 R >>%s >> /Contents 6 0 R >>"
         % (PAGE_W, PAGE_H, (" /XObject << %s >>" % xobjects) if images else "")).encode(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>",
        b"<< /Length %d >>\nstream\n" % len(data) + data + b"\nendstream",
    ]
    for jpg, (w, h) in images:
        objs.append(b"<< /Type /XObject /Subtype /Image /Width %d /Height %d /ColorSpace /DeviceRGB /BitsPerComponent 8 "
                    b"/Filter /DCTDecode /Length %d >>\nstream\n" % (w, h, len(jpg)) + jpg + b"\nendstream")
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    for off in offsets:
        out += b"%010d 00000 n \n" % off
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return bytes(out)


def money(value):
    return ("-$%.2f" % -value) if value < 0 else ("$%.2f" % value)


def invoice(inv, business="", images=()):
    """inv: dict with number, issued (text), kind_label, status, items [(description, detail, amount)],
    total, balance_before, balance_after, reference (a note is not printed). images: JPEG bytes of the product logo(s)."""
    c = _Canvas()
    pics = [(j, jpeg_size(j)) for j in images if j and jpeg_size(j)]
    brand = (0.38, 0.25, 0.96)
    c.box(0, PAGE_H - 110, PAGE_W, 110, (0.96, 0.95, 1.0))
    c.text(LEFT, PAGE_H - 58, "INVOICE", 24, True, brand)
    c.text(LEFT, PAGE_H - 80, business or "License Manager", 10, False, (0.35, 0.36, 0.45))
    c.right(RIGHT, PAGE_H - 52, inv["number"], 12, True)
    c.right(RIGHT, PAGE_H - 70, "Issued: " + inv["issued"], 9)
    c.right(RIGHT, PAGE_H - 85, "Status: " + inv["status"], 9, True, (0.1, 0.55, 0.3) if inv["status"] == "Paid" else (0.75, 0.2, 0.2))

    # Product logo(s) on the right of the details block (Type / Supplier / Reference), right-aligned. The group
    # may use at most LOGO_ROOM points, and the text beside it is cut short of the logos, so the two never touch.
    sizes = [(w * min(150.0 / w, 40.0 / h), h * min(150.0 / w, 40.0 / h)) for _, (w, h) in pics]
    gap, logo_room = 10, 200.0
    total = sum(w for w, _ in sizes) + gap * max(len(sizes) - 1, 0)
    if total > logo_room:      # a bundle with several logos shrinks as a group
        k = (logo_room - gap * (len(sizes) - 1)) / sum(w for w, _ in sizes)
        sizes = [(w * k, h * k) for w, h in sizes]
        total = logo_room
    lx = RIGHT - total
    text_end = (lx - 14) if sizes else RIGHT        # details text stops here
    for n, (w, h) in enumerate(sizes):
        c.image(n, lx, PAGE_H - 182 + (40 - h) / 2, w, h)
        lx += w + gap

    def fit(value, size=10):
        value = str(value)
        width = text_end - (LEFT + 120)
        limit = max(8, int(width / (size * 0.5)))      # Helvetica averages about half the font size per character
        return value if len(value) <= limit else value[:limit - 3] + "..."

    y = PAGE_H - 145
    c.text(LEFT, y, "Type", 9, True, (0.45, 0.46, 0.55))
    c.text(LEFT + 120, y, fit(inv["kind_label"]), 10)
    y -= 18
    c.text(LEFT, y, "Supplier", 9, True, (0.45, 0.46, 0.55))
    c.text(LEFT + 120, y, fit("ResellerCenter / License.Cheap"), 10)
    if inv.get("reference"):
        y -= 18
        c.text(LEFT, y, "Reference", 9, True, (0.45, 0.46, 0.55))
        c.text(LEFT + 120, y, fit(inv["reference"]), 10)

    y -= 36
    c.box(LEFT, y - 6, RIGHT - LEFT, 22, (0.93, 0.93, 0.97))
    c.text(LEFT + 8, y, "Description", 9, True)
    c.text(LEFT + 260, y, "Details", 9, True)
    c.right(RIGHT - 8, y, "Amount", 9, True)
    y -= 26
    for desc, detail, amount in inv["items"]:
        c.text(LEFT + 8, y, str(desc)[:48], 10)
        c.right(RIGHT - 8, y, money(amount), 10)
        # details are " | " separated; one per line so long dates are never cut
        for i, part in enumerate([p for p in str(detail).split(" | ") if p][:4]):
            c.text(LEFT + 260, y - 13 * i, part[:34], 9, False, (0.35, 0.36, 0.45))
            last = i
        y -= 8 + 13 * (last if detail else 0)
        c.line(LEFT, y, RIGHT, y)
        y -= 18

    y -= 6
    c.text(LEFT + 300, y, "Total", 11, True)
    c.right(RIGHT - 8, y, money(inv["total"]), 12, True, brand)
    if inv.get("balance_before") is not None:
        y -= 22
        c.text(LEFT + 300, y, "Balance before", 9, False, (0.35, 0.36, 0.45))
        c.right(RIGHT - 8, y, money(inv["balance_before"]), 9)
    if inv.get("balance_after") is not None:
        y -= 16
        c.text(LEFT + 300, y, "Balance after", 9, False, (0.35, 0.36, 0.45))
        c.right(RIGHT - 8, y, money(inv["balance_after"]), 9)

    c.line(LEFT, 70, RIGHT, 70)
    c.text(LEFT, 54, "Generated by HostPilot License Manager. Amounts in USD. Prices as recorded at the time of the order.", 8, False, (0.5, 0.5, 0.58))
    return _document("\n".join(c.ops), pics)
